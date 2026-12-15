"""Multi-repository mode: at most ONE bot-authored maintenance update per day
in ONE explicitly allowlisted target repository.

Durable state lives in the controller repository (this GitStreak repo) at
``multi_repository.state_path`` and is updated with fast-forward-only pushes
(compare-and-swap). Order of operations for a day:

1. reserve   - record {date, target alias, operation ID, status=reserved}
2. recheck   - activity and local date again, immediately before the write
3. write     - one Contents API PUT with the file's blob SHA
4. verify    - commit is on the target branch and touched only that file
5. complete  - status=completed and rotation advances

A crash or lost response between steps is recovered on the next run: the
reserved target is checked for the operation ID and the same operation is
completed or resumed. A second target is never selected for the same date.
Cross-repository writes are not atomic; whenever the target's state cannot
be established, the run ends UNCERTAIN and nothing else is attempted.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .activity_checker import ActivityChecker, ActivityReport, CheckStatus
from .commit_manager import CommitManager, GitError, PushRejectedError
from .config import Config, MultiRepoConfig, RuntimeSettings, TargetConfig
from .github_service import AccessDeniedError, AmbiguousWriteError, AuthenticationError, GitHubError
from .logger import get_logger
from .target_writer import (
    MaintenanceError,
    TargetAPI,
    build_maintenance_file,
    readme_block_line,
    replace_managed_block,
    validate_change,
)
from .time_utils import local_date

STATE_RETENTION_DAYS = 45
TOKEN_PREFIX = {"fine_grained_pat": "github_pat_", "github_app_installation": "ghs_"}

Result = Tuple[str, str]  # (Outcome value, message)


def operation_id(controller: str, day: date) -> str:
    """Stable for a controller and date, so reruns reconcile the same operation."""
    digest = hashlib.sha256(f"{controller.lower()}|{day.isoformat()}".encode("utf-8")).hexdigest()[:10]
    return f"gs-{day.isoformat()}-{digest}"


# --------------------------------------------------------------------------
# Eligibility and selection
# --------------------------------------------------------------------------


@dataclass
class TargetInfo:
    config: TargetConfig
    eligible: bool
    reason: str = ""
    branch: str = ""
    private: bool = True

    @property
    def alias(self) -> str:
        return self.config.safe_alias

    @property
    def display(self) -> str:
        # Private names never reach logs, summaries or state.
        return self.alias if self.private else self.config.repository

    def to_dict(self) -> Dict[str, Any]:
        return {"target": self.display, "alias": self.alias, "eligible": self.eligible,
                "reason": self.reason, "branch": self.branch if not self.private else "<redacted>"}


def evaluate_target(api: TargetAPI, target: TargetConfig, username: str, mr: MultiRepoConfig) -> TargetInfo:
    info = TargetInfo(target, eligible=False)
    try:
        repo = api.get_repo(target.repository)
    except AccessDeniedError:
        info.reason = "not accessible with the write token (not authorized or does not exist)"
        return info
    info.private = bool(repo.get("private", True))
    owner = str((repo.get("owner") or {}).get("login") or "").lower()
    if str(repo.get("full_name") or "").lower() != target.repository.lower():
        info.reason = "repository was renamed or redirected; update the allowlist with the exact name"
    elif owner != username.lower() and owner not in mr.allowed_owners:
        info.reason = "owner is neither you nor listed in allowed_owners (third-party repository)"
    elif repo.get("fork"):
        info.reason = "forks are never maintained"
    elif repo.get("archived") or repo.get("disabled"):
        info.reason = "repository is archived or disabled"
    elif isinstance(repo.get("permissions"), dict) and repo["permissions"].get("push") is False:
        info.reason = "no push permission"
    else:
        info.branch = target.branch or str(repo.get("default_branch") or "")
        if not info.branch:
            info.reason = "default branch unknown"
            return info
        try:
            branch = api.get_branch(target.repository, info.branch)
        except AccessDeniedError:
            info.reason = "branch not found"
            return info
        if branch.get("protected"):
            info.reason = "branch is protected; GitStreak never bypasses branch protection"
        else:
            info.eligible = True
    return info


def select_target(infos: List[TargetInfo], mr: MultiRepoConfig, state: Dict[str, Any], op_id: str) -> Optional[TargetInfo]:
    eligible = [i for i in infos if i.eligible]
    if not eligible:
        return None
    rotation = state.get("rotation", {})
    if mr.selection == "random":
        return random.Random(op_id).choice(eligible)  # deterministic per day (dry run == real run)
    if mr.selection == "least_recently_maintained":
        last = rotation.get("last_maintained", {})
        order = {i.alias: n for n, i in enumerate(infos)}
        return min(eligible, key=lambda i: (last.get(i.alias, ""), order[i.alias]))
    aliases = [i.alias for i in infos]  # round_robin, in allowlist order
    by_alias = {i.alias: i for i in eligible}
    start = aliases.index(rotation.get("last_alias")) if rotation.get("last_alias") in aliases else -1
    for k in range(1, len(aliases) + 1):
        candidate = by_alias.get(aliases[(start + k) % len(aliases)])
        if candidate:
            return candidate
    return None


# --------------------------------------------------------------------------
# Controller state (compare-and-swap via fast-forward pushes)
# --------------------------------------------------------------------------


class StateConflict(Exception):
    pass


class ControllerState:
    def __init__(self, commits: CommitManager, branch: str, path: str):
        self.commits = commits
        self.branch = branch
        self.path = path

    def load(self) -> Dict[str, Any]:
        text = self.commits.read_remote_file(self.branch, self.path)
        if text is None:
            return {"schema_version": 1, "rotation": {"last_alias": None, "last_maintained": {}}, "operations": {}}
        try:
            state = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GitError(f"{self.path} is not valid JSON; fix or remove it") from exc
        if not isinstance(state, dict) or not isinstance(state.get("operations"), dict):
            raise GitError(f"{self.path} has an unexpected structure")
        state.setdefault("rotation", {"last_alias": None, "last_maintained": {}})
        return state

    def update(self, mutate: Callable[[Dict[str, Any]], Optional[str]], today: date) -> Dict[str, Any]:
        """Load, mutate, commit and fast-forward push. Retries once if the
        remote moved. ``mutate`` returns the commit subject, or raises."""
        for attempt in (1, 2):
            state = self.load()
            subject = mutate(state)
            cutoff = (today - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
            state["operations"] = {d: o for d, o in state["operations"].items() if d >= cutoff}
            state["note"] = ("Administrative GitStreak state (bot). Targets are identified by alias only; "
                             "this is not a maintenance target.")
            content = json.dumps(state, indent=2, sort_keys=True) + "\n"
            commit = self.commits.commit_managed_file(
                self.path, content, subject or "chore(gitstreak): update controller state",
                "Administrative state update by GitStreak (bot).")
            try:
                self.commits.push(self.branch)
            except PushRejectedError as exc:
                self.commits.rollback_managed(commit)
                if exc.reason != "non_fast_forward" or attempt == 2:
                    raise GitError(f"Controller state push failed: {exc}") from exc
                self.commits.sync(self.branch)
                continue
            if not self.commits.verify_push(self.branch, commit.sha):
                raise GitError("Controller state push could not be verified")
            return state
        raise StateConflict("controller state kept changing")  # pragma: no cover


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


class MultiRepoRun:
    def __init__(self, config: Config, settings: RuntimeSettings, checker: ActivityChecker,
                 commits: CommitManager, api: Optional[TargetAPI], now: Callable[[], datetime],
                 details: Dict[str, Any]):
        self.config = config
        self.mr = config.multi_repository
        self.settings = settings
        self.checker = checker
        self.commits = commits
        self.api = api
        self.now = now
        self.details = details
        self.log = get_logger("multi")
        self.writes = (not settings.dry_run) and settings.allow_cross_repo_writes
        # Facts about a VERIFIED target update, for e-mail notification only.
        # Kept in memory (never in the run log) because they may name a
        # private repository.
        self.notification: Optional[Dict[str, Any]] = None

    # -- entry -------------------------------------------------------------

    def run(self, day: date) -> Result:
        d = self.details
        d["mode"] = "multi_repository"
        d["cross_repo_writes_enabled"] = self.writes
        if not self.settings.dry_run and not self.settings.allow_cross_repo_writes:
            d["notice"] = "Cross-repository writes are not opted in (GITSTREAK_ALLOW_CROSS_REPO_WRITES); dry run only."
        controller = (self.settings.repository or "local").lower()
        if any(t.repository.lower() == controller for t in self.mr.targets):
            return "FAILED", "The controller repository cannot be a maintenance target."
        if self.api is None:
            return "FAILED", "No API client available for target repositories."
        if self.writes:
            token = self.settings.write_token
            if not token:
                return "FAILED", "GITSTREAK_WRITE_TOKEN is not set; cross-repository writes need it. Nothing was written."
            if not token.startswith(TOKEN_PREFIX[self.mr.write_token_type]):
                return "FAILED", (f"GITSTREAK_WRITE_TOKEN does not look like a {self.mr.write_token_type} token; "
                                  "check multi_repository.write_token_type.")
        elif not self.settings.write_token:
            d["write_token_note"] = "GITSTREAK_WRITE_TOKEN not set: target checks used the read token."

        try:
            self.branch = self.commits.resolve_branch()
            self.commits.sync(self.branch, allow_fast_forward=self.writes)
            self.store = ControllerState(self.commits, self.branch, self.mr.state_path)
            state = self.store.load()
        except GitError as exc:
            return "FAILED", f"Controller repository is not ready, nothing written: {exc}"

        self.day = day
        self.op_id = operation_id(controller, day)
        op = state["operations"].get(day.isoformat())
        if op:
            return self._resume(op)
        return self._fresh(state)

    # -- new day -----------------------------------------------------------

    def _check(self) -> Tuple[Optional[Result], Optional[ActivityReport]]:
        report = self.checker.check(self.day, self.now())
        self.details["activity"] = report.to_dict()
        if report.status is CheckStatus.PUSH_DETECTED:
            return ("SKIPPED", f"Personal push detected ({report.personal_push_count} today)."), report
        if report.status is CheckStatus.FAILED:
            return ("FAILED", f"Activity could not be verified. Nothing written. {report.reason}"), report
        if report.status is not CheckStatus.NO_PUSH_VERIFIED:
            # best_effort negatives are never enough for a cross-repository write
            return ("INCONCLUSIVE", f"Scoped evidence insufficient for a cross-repository write. {report.reason}"), report
        return None, report

    def _fresh(self, state: Dict[str, Any]) -> Result:
        stop, report = self._check()
        if stop:
            return stop
        assert report is not None and report.username
        self.report = report
        try:
            infos = [evaluate_target(self.api, t, report.username, self.mr) for t in self.mr.targets]
        except (AuthenticationError, GitHubError) as exc:
            return "FAILED", f"Could not evaluate target repositories, nothing written: {exc}"
        self.details["targets"] = [i.to_dict() for i in infos]
        chosen = select_target(infos, self.mr, state, self.op_id)
        if chosen is None:
            return "FAILED", "No eligible target repository (see the targets table). Nothing written."
        self._describe(chosen)

        try:  # prepare before reserving: a bad target fails without burning state
            self._prepare(chosen)
        except MaintenanceError as exc:
            return "FAILED", f"{exc} (target {chosen.display}). Nothing written."
        except GitHubError as exc:
            return "FAILED", f"Could not read the target file, nothing written: {exc}"

        if not self.writes:
            return "DRY_RUN", (f"Would update {self.details['proposed_change']['path']} in {chosen.display} "
                               f"on {chosen.branch if not chosen.private else '<redacted>'} "
                               f"(operation {self.op_id}). No remote state changed.")

        reserved: Dict[str, Any] = {}

        def reserve(st: Dict[str, Any]) -> str:
            existing = st["operations"].get(self.day.isoformat())
            if existing:
                reserved.update(existing)
                raise StateConflict()
            st["operations"][self.day.isoformat()] = {
                "operation_id": self.op_id, "target_alias": chosen.alias, "status": "reserved",
                "reserved_at_utc": self.now().astimezone(timezone.utc).isoformat(timespec="seconds"),
            }
            return f"chore(gitstreak): reserve maintenance operation [{self.day.isoformat()}]"

        try:
            self.store.update(reserve, self.day)
        except StateConflict:
            self.log.info("Another run reserved today's operation; reconciling it instead")
            return self._resume(reserved)
        except GitError as exc:
            return "FAILED", f"Could not reserve today's operation, nothing written: {exc}"
        return self._write(chosen, recheck=True)

    # -- existing reservation ----------------------------------------------

    def _resume(self, op: Dict[str, Any]) -> Result:
        status = op.get("status")
        self.op_id = str(op.get("operation_id") or self.op_id)
        self.details["operation"] = {k: op.get(k) for k in ("operation_id", "target_alias", "status")}
        if status == "completed":
            return "SKIPPED", "Daily automation already completed."
        if status == "skipped":
            return "SKIPPED", f"Today's operation was already skipped: {op.get('reason', '')}"
        target = next((t for t in self.mr.targets if t.safe_alias == op.get("target_alias")), None)
        if target is None:
            return "FAILED", ("Today's reserved target is no longer in the allowlist. GitStreak never selects a "
                              "second target for the same date; restore it or wait for tomorrow.")
        try:
            report_user = self.checker_username()
            info = evaluate_target(self.api, target, report_user, self.mr)
        except (AuthenticationError, GitHubError) as exc:
            return "FAILED", f"Could not re-evaluate the reserved target: {exc}"
        self._describe(info)
        if not info.eligible:
            return "FAILED", f"Reserved target {info.display} is no longer eligible ({info.reason}). No other target is tried."
        try:
            current = self.api.get_file(target.repository, self.mr.path_for(target), info.branch)
        except (MaintenanceError, GitHubError) as exc:
            return "UNCERTAIN", f"Could not read the reserved target to reconcile: {exc}"
        if current.text is not None and self.op_id in current.text:
            if not self.writes:
                return "DRY_RUN", "Reserved operation already landed on the target; a real run would record completion."
            return self._complete(info, commit_sha=None, recovered=True)
        if not self.writes:
            return "DRY_RUN", f"Would resume reserved operation {self.op_id} on {info.display}. No remote state changed."
        return self._write(info, recheck=True)

    def checker_username(self) -> str:
        if getattr(self, "report", None) is not None:
            return self.report.username
        report = self.checker.check(self.day, self.now())
        self.details["activity"] = report.to_dict()
        if not report.username:
            raise GitHubError(f"Could not identify the authenticated user: {report.reason}")
        self.report = report
        return report.username

    # -- write path --------------------------------------------------------

    def _describe(self, info: TargetInfo) -> None:
        self.details["proposed_change"] = {
            "target": info.display, "branch": info.branch if not info.private else "<redacted>",
            "method": self.mr.method_for(info.config), "path": self.mr.path_for(info.config),
            "operation_id": self.op_id, "allowed_files": [self.mr.path_for(info.config)],
        }

    def _prepare(self, info: TargetInfo) -> Tuple[str, Optional[str], Optional[str]]:
        """Read the latest file and build the new content. Returns (new, old, sha)."""
        t = info.config
        current = self.api.get_file(t.repository, self.mr.path_for(t), info.branch)
        report = getattr(self, "report", None)
        status = report.status.value if report else "no_push_verified"
        checks = [n for n, s in (report.sources.items() if report else []) if s.enabled and s.ok]
        if self.mr.method_for(t) == "readme":
            if current.text is None:
                raise MaintenanceError("README not found; GitStreak only edits an existing managed block")
            new = replace_managed_block(current.text, readme_block_line(self.day, self.config.timezone, self.op_id, status))
        else:
            new = build_maintenance_file(self.day, self.config.timezone, self.op_id, status, checks, self.now())
        validate_change(self.mr.method_for(t), current.text, new)
        return new, current.text, current.sha

    def _mark(self, status: str, reason: str) -> None:
        def mutate(st: Dict[str, Any]) -> str:
            op = st["operations"].setdefault(self.day.isoformat(), {"operation_id": self.op_id})
            op.update({"status": status, "reason": reason})
            return f"chore(gitstreak): mark maintenance operation {status} [{self.day.isoformat()}]"
        try:
            self.store.update(mutate, self.day)
        except GitError as exc:
            self.log.warning("Could not record status %s: %s", status, exc)

    def _write(self, info: TargetInfo, recheck: bool) -> Result:
        t = info.config
        path = self.mr.path_for(t)
        if recheck:
            if local_date(self.now(), self.config.tz) != self.day:
                self._mark("skipped", "local midnight passed before the write")
                return "SKIPPED", "Local midnight passed before the write; nothing written (no backdating)."
            self.report = None
            stop, report = self._check()
            if stop:
                if stop[0] == "SKIPPED":
                    self._mark("skipped", "personal push detected on final recheck")
                return stop[0], stop[1] + " (final recheck before write)"
            self.report = report

        message = self.mr.commit_message_template.format(date=self.day.isoformat())
        body = (f"Automated repository maintenance by GitStreak (bot). Not manual developer activity.\n"
                f"Operation-Id: {self.op_id}" + ("\n[skip ci]" if self.mr.skip_ci else ""))
        commit_sha = ""
        for attempt in (1, 2):
            try:
                new, _old, sha = self._prepare(info)
            except MaintenanceError as exc:
                self._mark("failed", str(exc))
                return "FAILED", f"{exc} (target {info.display}). Nothing written."
            except GitHubError as exc:
                return "UNCERTAIN", f"Could not read the target before writing: {exc}. Rerun to reconcile."
            try:
                commit_sha = self.api.put_file(t.repository, path, info.branch, new, f"{message}\n\n{body}", sha)
                break
            except AmbiguousWriteError as exc:
                return self._reconcile_ambiguous(info, str(exc))
            except AuthenticationError as exc:
                self._mark("failed", "write token rejected")
                return "FAILED", f"Write token rejected; nothing written: {exc}"
            except GitHubError as exc:
                if exc.status in (409, 422) and attempt == 1 and not self._landed(info):
                    self.log.warning("Target file changed concurrently (HTTP %s); re-reading once", exc.status)
                    continue
                if self._landed(info):
                    break
                self._mark("failed", f"write refused (HTTP {exc.status})")
                return "FAILED", f"Write refused by GitHub, nothing written (no other target tried): {exc}"
        return self._verify_and_complete(info, commit_sha)

    def _landed(self, info: TargetInfo) -> bool:
        try:
            current = self.api.get_file(info.config.repository, self.mr.path_for(info.config), info.branch)
        except (MaintenanceError, GitHubError):
            return False
        return current.text is not None and self.op_id in current.text

    def _reconcile_ambiguous(self, info: TargetInfo, why: str) -> Result:
        if self._landed(info):
            return self._verify_and_complete(info, "")
        self._mark("uncertain", "write outcome unknown")
        return "UNCERTAIN", (f"Write outcome unknown ({why}) and the change is not visible yet. The reservation is "
                             "kept; the next run reconciles the same target. No other target is tried.")

    def _verify_and_complete(self, info: TargetInfo, commit_sha: str) -> Result:
        if commit_sha:
            try:
                on_branch = self.api.commit_on_branch(info.config.repository, info.branch, commit_sha)
                files = self.api.commit_files(info.config.repository, commit_sha)
            except GitHubError as exc:
                self._mark("uncertain", "verification failed")
                return "UNCERTAIN", f"Target write sent but could not be verified: {exc}. Rerun to reconcile."
            if not on_branch or files != [self.mr.path_for(info.config)]:
                self._mark("uncertain", "verification mismatch")
                return "UNCERTAIN", "Target commit is not on the branch or changed unexpected files. Check the target."
        return self._complete(info, commit_sha or None, recovered=not commit_sha)

    def _complete(self, info: TargetInfo, commit_sha: Optional[str], recovered: bool) -> Result:
        def mutate(st: Dict[str, Any]) -> str:
            op = st["operations"].setdefault(self.day.isoformat(), {"operation_id": self.op_id, "target_alias": info.alias})
            op.update({"status": "completed", "target_alias": info.alias,
                       "completed_at_utc": self.now().astimezone(timezone.utc).isoformat(timespec="seconds")})
            if commit_sha and not info.private:
                op["commit_sha"] = commit_sha
            rot = st.setdefault("rotation", {"last_alias": None, "last_maintained": {}})
            rot["last_alias"] = info.alias
            rot.setdefault("last_maintained", {})[info.alias] = self.day.isoformat()
            return f"chore(gitstreak): record completed maintenance [{self.day.isoformat()}]"
        if commit_sha:
            self.details["target_commit"] = commit_sha if not info.private else "<redacted>"
        report = getattr(self, "report", None)
        facts = {
            "mode": "multi_repository", "repository": info.config.repository, "alias": info.alias,
            "private": info.private, "branch": info.branch, "path": self.mr.path_for(info.config),
            "commit_sha": commit_sha,  # None when recovered: never fabricated
            "operation_id": self.op_id, "selection": self.mr.selection,
            "personal_push_count": report.personal_push_count if report else None,
            "verified_at_utc": self.now().astimezone(timezone.utc).isoformat(timespec="seconds"),
        }
        try:
            self.store.update(mutate, self.day)
        except GitError as exc:
            self.notification = dict(facts, kind="bookkeeping_warning")
            return "FAILED", (f"Target {info.display} was updated and verified, but completion could not be recorded "
                              f"({exc}). Rerun: it will reconcile and record it without writing again.")
        # Only the run that records completion (a unique, fast-forward-only
        # controller commit) gets here, so reruns never e-mail twice.
        self.notification = dict(facts, kind="recovered" if recovered else "success")
        word = "recovered and recorded" if recovered else "pushed and verified"
        return "SUCCESS", f"Maintenance update for {info.display} {word} (operation {self.op_id})."

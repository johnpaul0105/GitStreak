"""GitStreak entry point and decision engine.

Run with ``python -m src.main`` from the repository root.

Outcomes and exit codes:

==============  =========  ===================================================
Outcome         Exit code  Meaning
==============  =========  ===================================================
SUCCESS         0          Maintenance commit pushed and verified on the remote
SKIPPED         0          Personal push found / already done / missed window
DRY_RUN         0          Dry run: would have created the maintenance commit
INCONCLUSIVE    2 (or 0)   Coverage too weak to prove "no push"; nothing pushed
FAILED          1          An error stopped the run safely; nothing pushed
UNCERTAIN       3          A target write may or may not have landed; the next
                           run reconciles the same target (multi-repo mode)
==============  =========  ===================================================

``INCONCLUSIVE`` exits with 2 when ``fail_on_inconclusive`` is true (default),
so GitHub marks the run as failed and e-mails you.
"""

from __future__ import annotations

import argparse
import enum
import json
import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import __version__
from .activity_checker import ActivityChecker, ActivityReport, CheckStatus
from .commit_manager import CommitManager, CommitResult, GitError, PushRejectedError
from .config import Config, ConfigError, RuntimeSettings, load_config, load_runtime_settings, read_dotenv
from .github_service import GitHubClient
from .email_notifier import write_payload
from .multi_repo import MultiRepoRun
from .target_writer import TargetAPI
from .logger import actions_annotation, get_logger, redact, register_secret, setup_logging
from .time_utils import local_date, now_utc, resolve_target_day, to_local


class Outcome(str, enum.Enum):
    SUCCESS = "SUCCESS"
    SKIPPED = "SKIPPED"
    DRY_RUN = "DRY_RUN"
    INCONCLUSIVE = "INCONCLUSIVE"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"


@dataclass
class RunResult:
    outcome: Outcome
    message: str
    execution_id: str
    trigger: str
    dry_run: bool
    started_at_utc: str
    target_date: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)
    # Verified-update facts for e-mail; deliberately excluded from to_dict()
    # so private names never reach run logs or artifacts.
    notification: Optional[Dict[str, Any]] = None

    def exit_code(self, fail_on_inconclusive: bool) -> int:
        if self.outcome is Outcome.FAILED:
            return 1
        if self.outcome is Outcome.UNCERTAIN:
            return 3
        if self.outcome is Outcome.INCONCLUSIVE:
            return 2 if fail_on_inconclusive else 0
        return 0

    @property
    def headline(self) -> str:
        prefix = "[DRY RUN] " if self.dry_run else ""
        return f"{prefix}{self.outcome.value} - {self.message}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "message": self.message,
            "execution_id": self.execution_id,
            "trigger": self.trigger,
            "dry_run": self.dry_run,
            "started_at_utc": self.started_at_utc,
            "target_date": self.target_date,
            "details": self.details,
            "gitstreak_version": __version__,
        }


def build_execution_id(settings: RuntimeSettings, now: datetime) -> str:
    suffix = uuid.uuid4().hex[:8]
    if settings.run_id:
        return f"gh-{settings.run_id}-{settings.run_attempt or '1'}-{suffix}"
    return f"local-{now.strftime('%Y%m%dT%H%M%SZ')}-{suffix}"


def build_daily_record(
    config: Config, settings: RuntimeSettings, report: ActivityReport, execution_id: str, created_at: datetime
) -> Dict[str, Any]:
    """The JSON file committed to the repository.

    Contains no repository names (private names must not leak into a
    possibly public repository) and no secrets.
    """
    local = to_local(created_at, config.tz)
    return {
        "schema_version": 1,
        "generated_by": "GitStreak automation - bot-generated maintenance record, not manual developer activity",
        "date": report.target_date.isoformat(),
        "time": local.strftime("%H:%M:%S"),
        "timezone": config.timezone,
        "utc_offset": local.strftime("%z"),
        "created_at_utc": created_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "github_user": report.username,
        "detected_personal_push_count": report.personal_push_count,
        "activity_check_status": report.status.value,
        "activity_check_reason": report.reason,
        "monitoring_policy": config.monitoring.policy,
        "automation_execution_status": "commit_created_pending_push_verification",
        "automation_status_note": "The verified push result is recorded in the workflow run summary and run log.",
        "execution_id": execution_id,
        "trigger": settings.trigger,
        "workflow_run_id": settings.run_id,
    }


def build_commit_body(report: ActivityReport, execution_id: str) -> str:
    return (
        "Automated maintenance commit generated by GitStreak (bot).\n"
        "This is not manual developer activity.\n\n"
        f"Activity check: {report.status.value} ({report.personal_push_count} personal pushes detected)\n"
        f"Execution-Id: {execution_id}\n"
        "Generated-By: GitStreak"
    )


# --------------------------------------------------------------------------
# Decision engine
# --------------------------------------------------------------------------


def run(
    config: Config,
    settings: RuntimeSettings,
    checker: ActivityChecker,
    commits: CommitManager,
    now: Callable[[], datetime] = now_utc,
    execution_id: Optional[str] = None,
    target_api: Optional[TargetAPI] = None,
) -> RunResult:
    log = get_logger("main")
    started = now()
    tz = config.tz
    result = RunResult(
        outcome=Outcome.FAILED,
        message="",
        execution_id=execution_id or build_execution_id(settings, started),
        trigger=settings.trigger,
        dry_run=settings.dry_run,
        started_at_utc=started.isoformat(timespec="seconds"),
    )

    def finish(outcome: Outcome, message: str) -> RunResult:
        result.outcome = outcome
        result.message = message
        return result

    # 1. Which day is this run for? (handles late scheduled runs / midnight)
    target = resolve_target_day(started, tz, settings.trigger, config.schedule)
    day = target.day
    result.target_date = day.isoformat()
    result.details["local_start_time"] = to_local(started, tz).isoformat(timespec="seconds")
    if target.missed_window:
        return finish(Outcome.SKIPPED, target.reason)

    if config.multi_repository.enabled:
        multi = MultiRepoRun(config, settings, checker, commits, target_api, now, result.details)
        outcome, message = multi.run(day)
        result.notification = multi.notification
        return finish(Outcome(outcome), message)

    # 2. Repository ready and up to date with the remote?
    try:
        branch = commits.resolve_branch()
        commits.sync(branch, allow_fast_forward=not settings.dry_run)
    except GitError as exc:
        return finish(Outcome.FAILED, f"Repository is not ready, no automatic push performed: {exc}")
    result.details["branch"] = branch
    message = config.commit_message(day.isoformat())

    # 3. Idempotency: already done today?
    if commits.automation_exists(day, branch, message):
        return finish(Outcome.SKIPPED, "Daily automation already completed.")

    # 4. Activity check
    report = checker.check(day, now())
    result.details["activity"] = report.to_dict()
    log.info("Activity check: %s - %s", report.status.value, report.reason)

    if report.status is CheckStatus.PUSH_DETECTED:
        return finish(Outcome.SKIPPED, f"Personal push detected ({report.personal_push_count} today).")
    if report.status is CheckStatus.FAILED:
        return finish(Outcome.FAILED, f"Activity could not be verified. No automatic push performed. {report.reason}")
    if report.status is CheckStatus.INCONCLUSIVE:
        return finish(Outcome.INCONCLUSIVE, f"No automatic push performed. {report.reason}")

    # 5. No personal push established: create the maintenance commit.
    best_effort = report.status is CheckStatus.NO_PUSH_BEST_EFFORT
    if best_effort:
        result.details["warning"] = "Negative decision made under the best-effort monitoring policy"
    if settings.dry_run:
        return finish(
            Outcome.DRY_RUN,
            f"No personal push found ({report.status.value}). Would create and push "
            f"'{message}' to {branch}. Repository not modified.",
        )

    # Recheck immediately before the remote write to narrow the race window.
    recheck = checker.check(day, now())
    if recheck.status is CheckStatus.PUSH_DETECTED:
        return finish(Outcome.SKIPPED, f"Personal push detected on the final recheck ({recheck.personal_push_count}).")
    if recheck.status not in (CheckStatus.NO_PUSH_VERIFIED, CheckStatus.NO_PUSH_BEST_EFFORT):
        outcome = Outcome.FAILED if recheck.status is CheckStatus.FAILED else Outcome.INCONCLUSIVE
        return finish(outcome, f"Final recheck before the push did not confirm the result. {recheck.reason}")

    return _commit_and_push(config, settings, commits, report, branch, message, result, now, log)


def _commit_and_push(config, settings, commits, report, branch, message, result, now, log) -> RunResult:
    tz = config.tz
    day = report.target_date

    def finish(outcome: Outcome, msg: str) -> RunResult:
        result.outcome = outcome
        result.message = msg
        return result

    def make_commit() -> CommitResult:
        created = now()
        if local_date(created, tz) != day:
            raise _MidnightPassed()
        record = build_daily_record(config, settings, report, result.execution_id, created)
        return commits.create_commit(day, record, message, build_commit_body(report, result.execution_id))

    try:
        commit = make_commit()
    except _MidnightPassed:
        return finish(Outcome.SKIPPED, "Local midnight passed during the run; no commit created (no backdating).")
    except GitError as exc:
        return finish(Outcome.FAILED, f"Could not create the maintenance commit: {exc}")

    for attempt in (1, 2):
        try:
            commits.push(branch)
            break
        except PushRejectedError as exc:
            commits.rollback(commit)
            if exc.reason != "non_fast_forward" or attempt == 2:
                return finish(
                    Outcome.FAILED,
                    f"Push failed ({exc.reason}); local commit rolled back, nothing force-pushed. {exc}",
                )
            log.warning("Remote branch moved during the run; re-syncing and retrying once")
            try:
                commits.sync(branch)
            except GitError as sync_exc:
                return finish(Outcome.FAILED, f"Re-sync after a rejected push failed: {sync_exc}")
            if commits.automation_exists(day, branch, message):
                return finish(Outcome.SKIPPED, "Daily automation already completed (by a concurrent run).")
            try:
                commit = make_commit()
            except _MidnightPassed:
                return finish(Outcome.SKIPPED, "Local midnight passed during the run; no commit created.")
            except GitError as exc2:
                return finish(Outcome.FAILED, f"Could not recreate the maintenance commit: {exc2}")

    result.details["commit_sha"] = commit.sha
    result.details["record_path"] = commit.record_path
    if not commits.verify_push(branch, commit.sha):
        return finish(
            Outcome.FAILED,
            f"Push of {commit.sha[:10]} could not be verified on {commits.remote}/{branch}. Check the repository.",
        )
    result.details["push_verified"] = True
    result.notification = {
        "kind": "success", "mode": "single_repository", "repository": settings.repository or "(local repository)",
        "alias": None, "private": False, "branch": branch, "path": commit.record_path, "commit_sha": commit.sha,
        "operation_id": result.execution_id, "selection": None,
        "personal_push_count": report.personal_push_count,
        "verified_at_utc": now().astimezone(timezone.utc).isoformat(timespec="seconds"),
    }
    return finish(Outcome.SUCCESS, f"Automated maintenance commit {commit.sha[:10]} pushed to {branch} and verified.")


class _MidnightPassed(Exception):
    pass


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def write_run_log(result: RunResult, runs_dir: Path) -> Optional[Path]:
    try:
        runs_dir.mkdir(parents=True, exist_ok=True)
        path = runs_dir / f"{result.execution_id}.json"
        path.write_text(redact(json.dumps(result.to_dict(), indent=2, default=str)) + "\n", encoding="utf-8")
        return path
    except OSError:
        return None


def render_summary(result: RunResult) -> str:
    lines: List[str] = [
        "## GitStreak daily run",
        "",
        f"**Result:** {result.headline}",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Target date | {result.target_date or '-'} |",
        f"| Started (local) | {result.details.get('local_start_time', '-')} |",
        f"| Trigger | {result.trigger} |",
        f"| Dry run | {'yes' if result.dry_run else 'no'} |",
        f"| Execution ID | `{result.execution_id}` |",
    ]
    activity = result.details.get("activity")
    if activity:
        lines += [
            f"| Activity check | {activity['status']} |",
            f"| Personal pushes detected | {activity['personal_push_count']} |",
            f"| Monitoring policy | {activity['monitoring_policy']} |",
        ]
        for name, src in activity["sources"].items():
            state = "disabled" if not src["enabled"] else ("error" if src["error"] else ("complete" if src["complete"] else "partial"))
            lines.append(f"| Source `{name}` | {state} |")
    proposed = result.details.get("proposed_change")
    if proposed:
        lines += [
            f"| Mode | multi-repository (cross-repo writes {'ENABLED' if result.details.get('cross_repo_writes_enabled') else 'disabled'}) |",
            f"| Target | {proposed['target']} ({proposed['branch']}) |",
            f"| Allowed file change | `{proposed['path']}` ({proposed['method']}) |",
            f"| Operation ID | `{proposed['operation_id']}` |",
        ]
    if "commit_sha" in result.details:
        lines.append(f"| Commit | `{result.details['commit_sha']}` |")
        lines.append(f"| Push verified | {'yes' if result.details.get('push_verified') else 'NO'} |")
    targets = result.details.get("targets")
    if targets:
        lines += ["", "**Targets**", "", "| Target | Eligible | Reason |", "| --- | --- | --- |"]
        lines += [f"| {t['target']} | {'yes' if t['eligible'] else 'no'} | {t['reason'] or '-'} |" for t in targets]
    for key in ("notice", "write_token_note"):
        if result.details.get(key):
            lines += ["", f"> {result.details[key]}"]
    if activity and activity["sources"]:
        notes = [n for s in activity["sources"].values() for n in s["notes"]]
        if notes:
            lines += ["", "**Coverage notes**", ""] + [f"- {n}" for n in notes]
    return redact("\n".join(lines)) + "\n"


def emit_outputs(result: RunResult, settings: Optional[RuntimeSettings], runs_dir: Path,
                 config: Optional[Config] = None) -> None:
    log = get_logger("main")
    path = write_run_log(result, runs_dir)
    if path:
        log.info("Run log written to %s", path)
    payload_path = os.environ.get("GITSTREAK_NOTIFICATION_FILE")
    if payload_path and config is not None:
        # Hand-off file for the separate notification step (not uploaded).
        try:
            write_payload(Path(payload_path), result.to_dict(), result.notification, config, os.environ)
        except OSError as exc:
            log.warning("Could not write the notification hand-off file: %s", exc.__class__.__name__)
    if settings and settings.step_summary_path:
        try:
            with open(settings.step_summary_path, "a", encoding="utf-8") as fh:
                fh.write(render_summary(result))
        except OSError as exc:
            log.warning("Could not write the step summary: %s", exc)
    if settings and settings.in_github_actions:
        level = {
            Outcome.FAILED: "error",
            Outcome.UNCERTAIN: "error",
            Outcome.INCONCLUSIVE: "warning",
        }.get(result.outcome, "notice")
        print(actions_annotation(level, result.headline))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="gitstreak", description="GitStreak daily push guard")
    parser.add_argument("--repo", default=".", help="Path to the GitStreak repository checkout (default: .)")
    parser.add_argument("--config", default=None, help="Path to config.json (default: <repo>/config.json)")
    parser.add_argument("--dry-run", action="store_true", help="Show the decision without committing or pushing")
    parser.add_argument("--runs-dir", default=None, help="Where run logs go (default: <repo>/logs/runs)")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    log = setup_logging(args.log_level)
    repo = Path(args.repo).resolve()
    config_path = Path(args.config) if args.config else repo / "config.json"
    runs_dir = Path(args.runs_dir) if args.runs_dir else repo / "logs" / "runs"
    started = now_utc()

    settings: Optional[RuntimeSettings] = None
    try:
        config = load_config(config_path)
        env = dict(os.environ)
        if not env.get("GITHUB_ACTIONS"):
            # Local convenience: values from <repo>/.env, real env vars win.
            env = {**read_dotenv(repo / ".env"), **env}
        settings = load_runtime_settings(env, dry_run_override=True if args.dry_run else None)
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        result = RunResult(Outcome.FAILED, f"Configuration error: {exc}", f"config-{uuid.uuid4().hex[:8]}",
                           "unknown", bool(args.dry_run), started.isoformat(timespec="seconds"))
        emit_outputs(result, settings, runs_dir)
        print(result.headline)
        return 1

    register_secret(settings.read_token)
    if settings.write_token:
        register_secret(settings.write_token)
    log.info("GitStreak %s | trigger=%s | dry_run=%s | timezone=%s | policy=%s",
             __version__, settings.trigger, settings.dry_run, config.timezone, config.monitoring.policy)

    try:
        client = GitHubClient(settings.read_token, config.retry, api_url=config.api_url)
        checker = ActivityChecker(client, config)
        commits = CommitManager(repo, config.commit)
        target_api = None
        if config.multi_repository.enabled:
            # The write token only ever reaches target-repository API calls.
            target_api = TargetAPI(GitHubClient(settings.write_token or settings.read_token, config.retry,
                                                api_url=config.api_url))
        result = run(config, settings, checker, commits, target_api=target_api)
    except Exception as exc:  # last-resort safety net: never crash without a report
        log.exception("Unexpected error")
        result = RunResult(Outcome.FAILED, f"Unexpected error, no automatic push performed: {redact(str(exc))}",
                           build_execution_id(settings, started), settings.trigger, settings.dry_run,
                           started.isoformat(timespec="seconds"))

    emit_outputs(result, settings, runs_dir, config)
    log.info("%s", result.headline)
    print(result.headline)
    return result.exit_code(config.fail_on_inconclusive)


if __name__ == "__main__":
    sys.exit(main())

"""Daily personal-push detection.

Two independent sources are consulted:

1. **Events API** (``GET /users/{username}/events``) - account-wide, includes
   private events for the token owner, but GitHub documents a latency of 30
   seconds to 6 hours. It can *prove* a push happened; it can never prove that
   no push happened.

2. **Repository scan** (``GET /user/repos`` sorted by ``pushed_at`` plus
   ``GET /repos/{owner}/{repo}/activity`` for each repository pushed today) -
   covers every repository the read token can see, with push timestamps and
   actors taken from the repository's own push log. When the scan completes
   without errors it supports a *verified* negative for those repositories.

Push timestamps always come from the event / activity record, never from
commit author or committer dates (which can be days older than the push).

Decision order (``CheckStatus``):

* any personal push found by either source  -> PUSH_DETECTED
* otherwise, any source failed (API error)   -> FAILED
* otherwise, repository scan complete        -> NO_PUSH_VERIFIED
* otherwise, policy == best_effort           -> NO_PUSH_BEST_EFFORT
* otherwise                                  -> INCONCLUSIVE
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Protocol, Tuple

from .config import Config
from .github_service import AccessDeniedError, AuthenticationError, GitHubError, Page
from .logger import get_logger
from .time_utils import day_window_utc, parse_github_timestamp

UNMONITORED_NOTES = (
    "Repositories the read token cannot access (other owners' private repositories, organizations "
    "that have not approved the token) are only covered by the Events API, with its 30s-6h delay.",
    "Pushes made with your own credentials by scripts or CI cannot be told apart from manual pushes.",
    "Pushes by bots (logins ending in [bot]) and by other users are ignored.",
    "Events older than 30 days or beyond the latest 300 events are not returned by GitHub.",
)


class CheckStatus(str, enum.Enum):
    PUSH_DETECTED = "push_detected"
    NO_PUSH_VERIFIED = "no_push_verified"
    NO_PUSH_BEST_EFFORT = "no_push_best_effort"
    INCONCLUSIVE = "inconclusive"
    FAILED = "failed"


@dataclass(frozen=True)
class PushRecord:
    source: str  # "events_api" | "repository_activity"
    repository: str
    private: bool
    ref: str
    head_sha: str
    pushed_at: datetime  # aware UTC, time of the push itself
    actor: str
    activity_type: str = "push"

    @property
    def key(self) -> Tuple[str, str, str]:
        # Same SHA pushed to two refs = two pushes; only the same ref+SHA
        # seen by both sources is treated as one push (see merge_pushes).
        return (self.repository.lower(), self.ref, self.head_sha or f"{self.source}:{self.pushed_at.isoformat()}")

    @property
    def display_repository(self) -> str:
        # Never write private repository names to logs or commits.
        return "<private repository>" if self.private else self.repository

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "repository": self.display_repository,
            "ref": self.ref if not self.private else "<redacted>",
            "pushed_at_utc": self.pushed_at.isoformat(),
            "activity_type": self.activity_type,
        }


@dataclass
class SourceResult:
    name: str
    enabled: bool = True
    ok: bool = False
    complete: bool = False
    error: Optional[str] = None
    pushes: List[PushRecord] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    stats: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "ok": self.ok,
            "complete": self.complete,
            "error": self.error,
            "personal_pushes": len(self.pushes),
            "stats": dict(self.stats),
            "notes": list(self.notes),
        }


@dataclass
class ActivityReport:
    target_date: date
    timezone: str
    policy: str
    window_start_utc: datetime
    window_end_utc: datetime
    status: CheckStatus
    username: Optional[str] = None
    reason: str = ""
    pushes: List[PushRecord] = field(default_factory=list)
    sources: Dict[str, SourceResult] = field(default_factory=dict)

    @property
    def personal_push_count(self) -> int:
        return len(self.pushes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_date": self.target_date.isoformat(),
            "timezone": self.timezone,
            "monitoring_policy": self.policy,
            "window_start_utc": self.window_start_utc.isoformat(),
            "window_end_utc": self.window_end_utc.isoformat(),
            "status": self.status.value,
            "reason": self.reason,
            "personal_push_count": self.personal_push_count,
            "pushes": [p.to_dict() for p in self.pushes],
            "sources": {k: v.to_dict() for k, v in self.sources.items()},
            "not_monitored": list(UNMONITORED_NOTES),
        }


class ActivityClient(Protocol):
    def get_authenticated_user(self) -> Dict[str, Any]: ...
    def user_event_pages(self, username: str, max_pages: int) -> Iterable[Page]: ...
    def user_repo_pages(self, max_pages: int) -> Iterable[Page]: ...
    def repo_activity_pages(self, full_name: str, actor: str, time_period: str, max_pages: int) -> Iterable[Page]: ...


class MalformedDataError(ValueError):
    """GitHub returned data GitStreak cannot interpret safely (fail closed)."""


def _ts(value: Any, what: str) -> datetime:
    try:
        dt = parse_github_timestamp(value) if isinstance(value, str) else None
    except ValueError:
        dt = None
    if dt is None:
        raise MalformedDataError(f"malformed or missing timestamp in {what}")
    return dt


def merge_pushes(pushes: Iterable[PushRecord]) -> List[PushRecord]:
    """De-duplicate across sources without merging distinct pushes.

    Pushes are grouped by (repository, ref, head SHA). Within a group the
    source that saw the most pushes wins, so N distinct pushes stay N even
    if the other source saw some of them too."""
    groups: Dict[Tuple[str, str, str], Dict[str, List[PushRecord]]] = {}
    for push in pushes:
        groups.setdefault(push.key, {}).setdefault(push.source, []).append(push)
    merged: List[PushRecord] = []
    for per_source in groups.values():
        merged.extend(max(per_source.values(), key=len))
    return sorted(merged, key=lambda p: p.pushed_at)


def _login(obj: Any) -> str:
    if isinstance(obj, dict):
        return str(obj.get("login") or "")
    return ""


class ActivityChecker:
    def __init__(self, client: ActivityClient, config: Config):
        self._client = client
        self._config = config
        self._mon = config.monitoring
        self._log = get_logger("activity")

    # -- helpers -----------------------------------------------------------

    def _is_bot(self, login: str) -> bool:
        lower = login.lower()
        return any(lower.endswith(s) for s in self._mon.bot_login_suffixes)

    def _is_excluded(self, repo_full_name: str) -> bool:
        return repo_full_name.lower() in self._mon.excluded_repositories

    def _is_personal(self, actor: str, username: str) -> bool:
        return bool(actor) and actor.lower() == username.lower() and not self._is_bot(actor)

    # -- public ------------------------------------------------------------

    def check(self, target_date: date, now: datetime) -> ActivityReport:
        tz = self._config.tz
        start, end = day_window_utc(target_date, tz)
        report = ActivityReport(
            target_date=target_date,
            timezone=self._config.timezone,
            policy=self._mon.policy,
            window_start_utc=start,
            window_end_utc=end,
            status=CheckStatus.FAILED,
        )

        try:
            user = self._client.get_authenticated_user()
        except AuthenticationError as exc:
            report.reason = f"Authentication failed: {exc}"
            return report
        except GitHubError as exc:
            report.reason = f"Could not identify the authenticated user: {exc}"
            return report
        username = str(user["login"])
        report.username = username
        self._log.info("Authenticated as %s; checking %s (%s)", username, target_date.isoformat(), tz.key)

        events = self._check_events(username, start, end)
        report.sources["events_api"] = events
        if isinstance(events.error, str) and events.error.startswith("auth:"):
            report.reason = f"Authentication failed: {events.error[5:]}"
            return report

        if self._mon.repository_scan:
            repos = self._scan_repositories(username, start, end, now)
        else:
            repos = SourceResult("repository_scan", enabled=False, notes=["Disabled in config.json"])
        report.sources["repository_scan"] = repos

        report.pushes = merge_pushes(events.pushes + repos.pushes)

        report.status, report.reason = self._decide(report)
        return report

    def _decide(self, report: ActivityReport) -> Tuple[CheckStatus, str]:
        events = report.sources["events_api"]
        repos = report.sources["repository_scan"]
        if report.pushes:
            return CheckStatus.PUSH_DETECTED, f"{len(report.pushes)} personal push(es) detected"

        errors = [f"{s.name}: {s.error}" for s in (events, repos) if s.enabled and s.error]
        if errors:
            return CheckStatus.FAILED, "Activity retrieval failed - " + "; ".join(errors)

        if repos.enabled and repos.ok and repos.complete:
            return (
                CheckStatus.NO_PUSH_VERIFIED,
                "No personal push found: every accessible repository was checked against its push log "
                "and the Events API showed no push",
            )

        gaps = [n for s in (events, repos) for n in s.notes if s.enabled]
        if self._mon.policy == "best_effort" and events.ok:
            return (
                CheckStatus.NO_PUSH_BEST_EFFORT,
                "No personal push found (best-effort policy accepts incomplete coverage: " + "; ".join(gaps) + ")",
            )
        return (
            CheckStatus.INCONCLUSIVE,
            "No push found, but coverage is incomplete so absence cannot be proven: " + "; ".join(gaps or ["unknown"]),
        )

    # -- source 1: Events API ---------------------------------------------

    def _check_events(self, username: str, start: datetime, end: datetime) -> SourceResult:
        result = SourceResult("events_api")
        stats = {"pages": 0, "events": 0, "push_events_in_window": 0, "ignored_bot_or_other_actor": 0, "ignored_excluded_repo": 0}
        reached_older = False
        has_more = False
        try:
            for page in self._client.user_event_pages(username, self._mon.max_event_pages):
                stats["pages"] += 1
                has_more = page.has_next
                for event in page.items:
                    stats["events"] += 1
                    if not isinstance(event, dict):
                        raise MalformedDataError("event is not an object")
                    created = _ts(event.get("created_at"), "event")
                    if created < start:
                        reached_older = True
                        continue
                    if created >= end or event.get("type") != "PushEvent":
                        continue
                    stats["push_events_in_window"] += 1
                    actor = _login(event.get("actor"))
                    repo_name = str((event.get("repo") or {}).get("name") or "")
                    payload = event.get("payload")
                    if not actor or not repo_name or not isinstance(payload, dict):
                        raise MalformedDataError("PushEvent without actor, repository or payload")
                    if not self._is_personal(actor, username):
                        stats["ignored_bot_or_other_actor"] += 1
                        continue
                    if self._is_excluded(repo_name):
                        stats["ignored_excluded_repo"] += 1
                        continue
                    result.pushes.append(
                        PushRecord(
                            source="events_api",
                            repository=repo_name,
                            private=event.get("public") is False,
                            ref=str(payload.get("ref") or ""),
                            head_sha=str(payload.get("head") or ""),
                            pushed_at=created,
                            actor=actor,
                        )
                    )
                if reached_older:
                    break
        except AuthenticationError as exc:
            result.error = f"auth:{exc}"
            return result
        except AccessDeniedError as exc:
            result.error = f"events not accessible: {exc}"
            return result
        except GitHubError as exc:
            result.error = str(exc)
            return result
        except MalformedDataError as exc:
            result.error = f"malformed Events API data: {exc}"
            return result
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            result.error = f"unexpected event data: {exc.__class__.__name__}"
            return result

        result.ok = True
        result.stats = stats
        # Even a fully paged timeline is only "complete" for what GitHub has
        # already published; the documented 30s-6h latency means recent
        # pushes may still be missing.
        result.complete = reached_older or not has_more
        if not result.complete:
            result.notes.append("Events timeline truncated (300-event limit) before the start of the day")
        result.notes.append("Events API latency is 30s-6h, so very recent pushes may be missing")
        return result

    # -- source 2: repository scan ----------------------------------------

    def _scan_repositories(self, username: str, start: datetime, end: datetime, now: datetime) -> SourceResult:
        result = SourceResult("repository_scan")
        stats = {"repositories_listed": 0, "pushed_in_window": 0, "checked": 0, "inaccessible": 0, "excluded": 0}
        candidates: List[Dict[str, Any]] = []
        listing_complete = False
        previous: Optional[datetime] = None
        try:
            for page in self._client.user_repo_pages(self._mon.max_repository_pages):
                older_seen = False
                # Read the whole page (not just up to the first old repo) so the
                # "sorted by pushed_at" assumption is checked, not trusted.
                for repo in page.items:
                    stats["repositories_listed"] += 1
                    if not isinstance(repo, dict) or not repo.get("full_name") or "pushed_at" not in repo:
                        raise MalformedDataError("repository entry without full_name or pushed_at")
                    if repo["pushed_at"] is None:
                        continue  # never pushed
                    pushed_at = _ts(repo["pushed_at"], "repository listing")
                    if previous is not None and pushed_at > previous:
                        raise MalformedDataError("repository listing is not sorted by push time; inventory unreliable")
                    previous = pushed_at
                    if pushed_at < start:
                        older_seen = True
                        continue
                    candidates.append(repo)
                if older_seen or not page.has_next:
                    listing_complete = True
                    break
        except MalformedDataError as exc:
            result.error = f"repository inventory unusable: {exc}"
            return result
        except AuthenticationError as exc:
            result.error = f"authentication failed listing repositories: {exc}"
            return result
        except AccessDeniedError as exc:
            result.error = f"repository listing not accessible (token needs Metadata: read): {exc}"
            return result
        except GitHubError as exc:
            result.error = f"repository listing failed: {exc}"
            return result

        if not listing_complete:
            result.notes.append(
                f"More than {self._mon.max_repository_pages * 100} repositories were pushed today or the "
                "listing was cut short; raise monitoring.max_repository_pages"
            )

        stats["pushed_in_window"] = len(candidates)
        span = now - start
        time_period = "day" if span <= timedelta(hours=23, minutes=55) else "week" if span <= timedelta(days=6) else "month"
        types = set(self._mon.qualifying_activity_types)
        all_checked = True

        for repo in candidates:
            full_name = str(repo.get("full_name") or "")
            private = bool(repo.get("private", True))
            label = "<private repository>" if private else full_name
            if not full_name:
                all_checked = False
                continue
            if self._is_excluded(full_name):
                stats["excluded"] += 1
                continue
            try:
                found, complete = self._repo_pushes(full_name, private, username, start, end, time_period, types)
            except AuthenticationError as exc:
                result.error = f"authentication failed reading activity: {exc}"
                return result
            except MalformedDataError as exc:
                result.error = f"push log of {label} unusable: {exc}"
                return result
            except AccessDeniedError:
                stats["inaccessible"] += 1
                all_checked = False
                result.notes.append(
                    f"Push log of {label} not readable (token needs Contents: read-only on it)"
                )
                continue
            except GitHubError as exc:
                result.error = f"activity check failed for {label}: {exc}"
                return result
            stats["checked"] += 1
            if not complete:
                all_checked = False
                result.notes.append(f"Push log of {label} was truncated; raise monitoring.max_activity_pages")
            result.pushes.extend(found)

        result.ok = True
        result.stats = stats
        result.complete = listing_complete and all_checked
        self._log.info(
            "Repository scan: %d listed, %d pushed today, %d checked, %d inaccessible",
            stats["repositories_listed"], stats["pushed_in_window"], stats["checked"], stats["inaccessible"],
        )
        return result

    def _repo_pushes(
        self, full_name: str, private: bool, username: str, start: datetime, end: datetime, time_period: str, types: set
    ) -> Tuple[List[PushRecord], bool]:
        pushes: List[PushRecord] = []
        reached_older = False
        has_more = False
        for page in self._client.repo_activity_pages(full_name, username, time_period, self._mon.max_activity_pages):
            has_more = page.has_next
            for item in page.items:
                if not isinstance(item, dict):
                    raise MalformedDataError("activity entry is not an object")
                ts = _ts(item.get("timestamp"), "repository activity")
                if ts < start:
                    reached_older = True
                    continue
                if ts >= end:
                    continue
                if item.get("activity_type") not in types:
                    continue
                actor = _login(item.get("actor"))
                if not self._is_personal(actor, username):
                    continue
                pushes.append(
                    PushRecord(
                        source="repository_activity",
                        repository=full_name,
                        private=private,
                        ref=str(item.get("ref") or ""),
                        head_sha=str(item.get("after") or ""),
                        pushed_at=ts,
                        actor=actor,
                        activity_type=str(item.get("activity_type")),
                    )
                )
            if reached_older:
                break
        return pushes, (reached_older or not has_more)

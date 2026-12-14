"""Configuration loading and validation.

Two kinds of settings exist:

* ``Config``: non-secret behaviour, read from ``config.json`` and committed to
  the repository. Every value is validated and unknown keys are rejected so a
  typo cannot silently change behaviour.
* ``RuntimeSettings``: per-run values from environment variables (the read
  token, dry-run flag, GitHub Actions metadata). Secrets only ever come from
  here, never from ``config.json``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    """Raised when configuration or environment values are invalid."""


POLICIES = ("conservative", "best_effort")
ACTIVITY_TYPES = (
    "push",
    "force_push",
    "branch_creation",
    "branch_deletion",
    "pr_merge",
    "merge_queue_merge",
)
TRIGGERS = ("schedule", "workflow_dispatch", "local")

_BRANCH_RE = re.compile(r"^(?!/)(?!.*//)(?!.*\.\.)(?!.*@\{)[A-Za-z0-9._/\-]{1,200}(?<![/.])$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+$")
_NAME_RE = re.compile(r"^[^<>\n\r]{1,100}$")


@dataclass(frozen=True)
class ScheduleConfig:
    """When the scheduled run is expected (in the configured timezone).

    Must match the cron expression in the workflow file.
    """

    hour: int = 23
    minute: int = 30
    # A scheduled run that starts this long *before* the slot still counts as
    # today's run. Anything earlier in the day is treated as yesterday's run
    # arriving late (after midnight), which is refused instead of backdated.
    early_tolerance_minutes: int = 120


@dataclass(frozen=True)
class MonitoringConfig:
    policy: str = "conservative"
    repository_scan: bool = True
    max_event_pages: int = 3
    max_repository_pages: int = 10
    max_activity_pages: int = 3
    qualifying_activity_types: Tuple[str, ...] = ("push", "force_push", "branch_creation", "pr_merge")
    excluded_repositories: Tuple[str, ...] = ()
    bot_login_suffixes: Tuple[str, ...] = ("[bot]",)


@dataclass(frozen=True)
class CommitConfig:
    branch: str = ""  # empty: use the branch that is checked out
    remote: str = "origin"
    record_directory: str = "logs/daily"
    message_template: str = "chore: automated daily maintenance [{date}]"
    author_name: str = "github-actions[bot]"
    author_email: str = "41898282+github-actions[bot]@users.noreply.github.com"
    committer_name: str = "github-actions[bot]"
    committer_email: str = "41898282+github-actions[bot]@users.noreply.github.com"


@dataclass(frozen=True)
class RetryConfig:
    max_attempts: int = 4
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 60.0
    request_timeout_seconds: float = 20.0


@dataclass(frozen=True)
class Config:
    timezone: str = "Asia/Manila"
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    commit: CommitConfig = field(default_factory=CommitConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)
    fail_on_inconclusive: bool = True
    api_url: str = "https://api.github.com"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def commit_message(self, date_iso: str) -> str:
        return self.commit.message_template.format(date=date_iso)


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


def _check_keys(section: str, data: Mapping[str, Any], allowed: Tuple[str, ...]) -> None:
    if not isinstance(data, Mapping):
        raise ConfigError(f"'{section}' must be a JSON object")
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ConfigError(f"Unknown key(s) in '{section}': {', '.join(unknown)}")


def _int(section: str, key: str, value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"'{section}.{key}' must be an integer")
    if not lo <= value <= hi:
        raise ConfigError(f"'{section}.{key}' must be between {lo} and {hi}")
    return value


def _float(section: str, key: str, value: Any, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{section}.{key}' must be a number")
    if not lo <= float(value) <= hi:
        raise ConfigError(f"'{section}.{key}' must be between {lo} and {hi}")
    return float(value)


def _bool(section: str, key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"'{section}.{key}' must be true or false")
    return value


def _str(section: str, key: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"'{section}.{key}' must be a string")
    return value


def _str_list(section: str, key: str, value: Any) -> Tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"'{section}.{key}' must be a list of strings")
    return tuple(value)


def validate_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(
            f"Unknown timezone '{name}'. Use an IANA name such as 'Asia/Manila' "
            "(on Windows, install the 'tzdata' package)."
        ) from exc
    return name


def _parse_schedule(data: Mapping[str, Any]) -> ScheduleConfig:
    _check_keys("schedule", data, ("hour", "minute", "early_tolerance_minutes"))
    d = ScheduleConfig()
    return ScheduleConfig(
        hour=_int("schedule", "hour", data.get("hour", d.hour), 0, 23),
        minute=_int("schedule", "minute", data.get("minute", d.minute), 0, 59),
        early_tolerance_minutes=_int(
            "schedule", "early_tolerance_minutes",
            data.get("early_tolerance_minutes", d.early_tolerance_minutes), 0, 720,
        ),
    )


def _parse_monitoring(data: Mapping[str, Any]) -> MonitoringConfig:
    _check_keys("monitoring", data, tuple(MonitoringConfig.__dataclass_fields__))
    d = MonitoringConfig()
    policy = _str("monitoring", "policy", data.get("policy", d.policy))
    if policy not in POLICIES:
        raise ConfigError(f"'monitoring.policy' must be one of: {', '.join(POLICIES)}")
    types = _str_list(
        "monitoring", "qualifying_activity_types",
        data.get("qualifying_activity_types", list(d.qualifying_activity_types)),
    )
    bad = [t for t in types if t not in ACTIVITY_TYPES]
    if bad or not types:
        raise ConfigError(
            "'monitoring.qualifying_activity_types' must be a non-empty subset of: "
            + ", ".join(ACTIVITY_TYPES)
        )
    excluded = _str_list(
        "monitoring", "excluded_repositories",
        data.get("excluded_repositories", list(d.excluded_repositories)),
    )
    for repo in excluded:
        if not _REPO_RE.match(repo):
            raise ConfigError(f"Excluded repository '{repo}' must look like 'owner/name'")
    suffixes = _str_list(
        "monitoring", "bot_login_suffixes", data.get("bot_login_suffixes", list(d.bot_login_suffixes))
    )
    if any(not s for s in suffixes):
        raise ConfigError("'monitoring.bot_login_suffixes' must not contain empty strings")
    return MonitoringConfig(
        policy=policy,
        repository_scan=_bool("monitoring", "repository_scan", data.get("repository_scan", d.repository_scan)),
        max_event_pages=_int("monitoring", "max_event_pages", data.get("max_event_pages", d.max_event_pages), 1, 3),
        max_repository_pages=_int(
            "monitoring", "max_repository_pages", data.get("max_repository_pages", d.max_repository_pages), 1, 50
        ),
        max_activity_pages=_int(
            "monitoring", "max_activity_pages", data.get("max_activity_pages", d.max_activity_pages), 1, 20
        ),
        qualifying_activity_types=types,
        excluded_repositories=tuple(r.lower() for r in excluded),
        bot_login_suffixes=tuple(s.lower() for s in suffixes),
    )


def _parse_commit(data: Mapping[str, Any]) -> CommitConfig:
    _check_keys("commit", data, tuple(CommitConfig.__dataclass_fields__))
    d = CommitConfig()
    branch = _str("commit", "branch", data.get("branch", d.branch))
    if branch and not _BRANCH_RE.match(branch):
        raise ConfigError(f"'commit.branch' is not a valid branch name: '{branch}'")
    remote = _str("commit", "remote", data.get("remote", d.remote))
    if not re.match(r"^[A-Za-z0-9_.\-]{1,100}$", remote):
        raise ConfigError("'commit.remote' must be a simple remote name such as 'origin'")

    record_dir = _str("commit", "record_directory", data.get("record_directory", d.record_directory))
    rd = record_dir.replace("\\", "/").strip("/")
    if not rd or rd.startswith(".git") or any(p in ("", ".", "..") for p in rd.split("/")) or ":" in rd:
        raise ConfigError("'commit.record_directory' must be a relative path inside the repository")

    template = _str("commit", "message_template", data.get("message_template", d.message_template))
    if "{date}" not in template or "\n" in template:
        raise ConfigError("'commit.message_template' must be one line and contain '{date}'")
    try:
        template.format(date="2000-01-01")
    except (KeyError, IndexError, ValueError) as exc:
        raise ConfigError("'commit.message_template' may only use the '{date}' placeholder") from exc

    values = {}
    for key in ("author_name", "committer_name"):
        v = _str("commit", key, data.get(key, getattr(d, key)))
        if not _NAME_RE.match(v):
            raise ConfigError(f"'commit.{key}' is invalid")
        values[key] = v
    for key in ("author_email", "committer_email"):
        v = _str("commit", key, data.get(key, getattr(d, key)))
        if not _EMAIL_RE.match(v):
            raise ConfigError(f"'commit.{key}' is not a valid email address")
        values[key] = v

    return CommitConfig(
        branch=branch, remote=remote, record_directory=rd, message_template=template, **values
    )


def _parse_retry(data: Mapping[str, Any]) -> RetryConfig:
    _check_keys("retry", data, tuple(RetryConfig.__dataclass_fields__))
    d = RetryConfig()
    return RetryConfig(
        max_attempts=_int("retry", "max_attempts", data.get("max_attempts", d.max_attempts), 1, 10),
        base_delay_seconds=_float(
            "retry", "base_delay_seconds", data.get("base_delay_seconds", d.base_delay_seconds), 0, 60
        ),
        max_delay_seconds=_float(
            "retry", "max_delay_seconds", data.get("max_delay_seconds", d.max_delay_seconds), 0, 900
        ),
        request_timeout_seconds=_float(
            "retry", "request_timeout_seconds",
            data.get("request_timeout_seconds", d.request_timeout_seconds), 1, 120,
        ),
    )


def parse_config(data: Mapping[str, Any]) -> Config:
    """Validate a decoded ``config.json`` mapping and build a :class:`Config`."""
    _check_keys(
        "config", data,
        ("$comment", "timezone", "schedule", "monitoring", "commit", "retry", "fail_on_inconclusive", "api_url"),
    )
    d = Config()
    tz = validate_timezone(_str("config", "timezone", data.get("timezone", d.timezone)))
    api_url = _str("config", "api_url", data.get("api_url", d.api_url)).rstrip("/")
    if not api_url.startswith("https://"):
        raise ConfigError("'api_url' must use https://")
    return Config(
        timezone=tz,
        schedule=_parse_schedule(data.get("schedule", {})),
        monitoring=_parse_monitoring(data.get("monitoring", {})),
        commit=_parse_commit(data.get("commit", {})),
        retry=_parse_retry(data.get("retry", {})),
        fail_on_inconclusive=_bool(
            "config", "fail_on_inconclusive", data.get("fail_on_inconclusive", d.fail_on_inconclusive)
        ),
        api_url=api_url,
    )


def load_config(path: Path) -> Config:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file not found: {path}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Configuration file is not valid JSON: {exc}") from exc
    return parse_config(data)


# --------------------------------------------------------------------------
# Runtime settings (environment)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeSettings:
    read_token: str
    dry_run: bool
    trigger: str
    run_id: Optional[str]
    run_attempt: Optional[str]
    repository: Optional[str]
    step_summary_path: Optional[str]
    in_github_actions: bool


def parse_bool(name: str, value: Optional[str], default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"Environment variable {name} must be true or false, got '{value}'")


def read_dotenv(path: Path) -> dict:
    """Parse a simple ``KEY=VALUE`` .env file (local runs only; no expansion)."""
    values: dict = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_runtime_settings(env: Mapping[str, str] = os.environ, dry_run_override: Optional[bool] = None) -> RuntimeSettings:
    token = (env.get("GITSTREAK_READ_TOKEN") or "").strip()
    if not token:
        raise ConfigError(
            "GITSTREAK_READ_TOKEN is not set. Add it as a GitHub Actions secret "
            "(or export it locally) - see README 'Create the read token'."
        )
    if any(c.isspace() for c in token):
        raise ConfigError("GITSTREAK_READ_TOKEN contains whitespace; re-copy the token")

    in_actions = parse_bool("GITHUB_ACTIONS", env.get("GITHUB_ACTIONS"))
    event = (env.get("GITHUB_EVENT_NAME") or "").strip()
    if not in_actions:
        trigger = "local"
    elif event in ("schedule", "workflow_dispatch"):
        trigger = event
    else:
        raise ConfigError(f"Unsupported trigger event '{event}' (expected schedule or workflow_dispatch)")

    dry_run = parse_bool("GITSTREAK_DRY_RUN", env.get("GITSTREAK_DRY_RUN"))
    if dry_run_override is not None:
        dry_run = dry_run or dry_run_override

    repository = env.get("GITHUB_REPOSITORY") or None
    if repository and not _REPO_RE.match(repository):
        raise ConfigError("GITHUB_REPOSITORY has an unexpected format")

    return RuntimeSettings(
        read_token=token,
        dry_run=dry_run,
        trigger=trigger,
        run_id=env.get("GITHUB_RUN_ID") or None,
        run_attempt=env.get("GITHUB_RUN_ATTEMPT") or None,
        repository=repository,
        step_summary_path=env.get("GITHUB_STEP_SUMMARY") or None,
        in_github_actions=in_actions,
    )

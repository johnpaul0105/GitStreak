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

import hashlib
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
UPDATE_METHODS = ("maintenance_file", "readme")
SELECTIONS = ("round_robin", "random", "least_recently_maintained")
WRITE_TOKEN_TYPES = ("fine_grained_pat", "github_app_installation")
_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")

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
    qualifying_activity_types: Tuple[str, ...] = ("push", "force_push")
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


def default_alias(repository: str) -> str:
    """Stable, non-reversible-looking alias used instead of the repo name in
    state files, logs and summaries."""
    return "t-" + hashlib.sha256(repository.lower().encode("utf-8")).hexdigest()[:10]


@dataclass(frozen=True)
class TargetConfig:
    repository: str
    branch: str = ""  # empty: discover the repository's default branch
    alias: str = ""
    update_method: str = ""  # empty: use MultiRepoConfig.update_method

    @property
    def safe_alias(self) -> str:
        return self.alias or default_alias(self.repository)


@dataclass(frozen=True)
class MultiRepoConfig:
    enabled: bool = False
    selection: str = "round_robin"
    update_method: str = "maintenance_file"
    write_token_type: str = "fine_grained_pat"
    allowed_owners: Tuple[str, ...] = ()  # extra owners besides the authenticated user
    targets: Tuple[TargetConfig, ...] = ()
    state_path: str = ".gitstreak/controller-state.json"
    maintenance_path: str = ".gitstreak/maintenance.json"
    readme_path: str = "README.md"
    commit_message_template: str = "chore: automated repository maintenance [{date}]"
    skip_ci: bool = True

    def method_for(self, target: TargetConfig) -> str:
        return target.update_method or self.update_method

    def path_for(self, target: TargetConfig) -> str:
        return self.readme_path if self.method_for(target) == "readme" else self.maintenance_path


@dataclass(frozen=True)
class EmailConfig:
    """Optional e-mail notifications. Addresses and the SMTP app password are
    never configured here: they come from GitHub Actions secrets."""

    enabled: bool = False
    notify_on_success: bool = True
    notify_on_failure: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465  # implicit TLS (SMTP over SSL)
    timeout_seconds: int = 20
    include_private_details: bool = False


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
    multi_repository: MultiRepoConfig = field(default_factory=MultiRepoConfig)
    email_notifications: EmailConfig = field(default_factory=EmailConfig)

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


def _rel_path(section: str, key: str, value: Any) -> str:
    rd = _str(section, key, value).replace("\\", "/").strip("/")
    parts = rd.split("/")
    if not rd or parts[0] == ".git" or any(p in ("", ".", "..") for p in parts) or ":" in rd:
        raise ConfigError(f"'{section}.{key}' must be a relative path inside the repository")
    return rd


def _message_template(section: str, key: str, template: Any) -> str:
    template = _str(section, key, template)
    if "{date}" not in template or "\n" in template:
        raise ConfigError(f"'{section}.{key}' must be one line and contain '{{date}}'")
    try:
        template.format(date="2000-01-01")
    except (KeyError, IndexError, ValueError) as exc:
        raise ConfigError(f"'{section}.{key}' may only use the '{{date}}' placeholder") from exc
    return template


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

    rd = _rel_path("commit", "record_directory", data.get("record_directory", d.record_directory))
    template = _message_template("commit", "message_template", data.get("message_template", d.message_template))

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


def _parse_multi(data: Mapping[str, Any]) -> MultiRepoConfig:
    sec = "multi_repository"
    _check_keys(sec, data, tuple(MultiRepoConfig.__dataclass_fields__))
    d = MultiRepoConfig()

    def choice(key: str, options: Tuple[str, ...]) -> str:
        v = _str(sec, key, data.get(key, getattr(d, key)))
        if v not in options:
            raise ConfigError(f"'{sec}.{key}' must be one of: {', '.join(options)}")
        return v

    enabled = _bool(sec, "enabled", data.get("enabled", d.enabled))
    update_method = choice("update_method", UPDATE_METHODS)
    owners = _str_list(sec, "allowed_owners", data.get("allowed_owners", []))
    for o in owners:
        if not _OWNER_RE.match(o):
            raise ConfigError(f"'{sec}.allowed_owners' entry '{o}' is not a valid owner name")

    raw_targets = data.get("targets", [])
    if not isinstance(raw_targets, list):
        raise ConfigError(f"'{sec}.targets' must be a list")
    targets = []
    seen_repos, seen_aliases = set(), set()
    for i, t in enumerate(raw_targets):
        where = f"{sec}.targets[{i}]"
        if isinstance(t, str):
            t = {"repository": t}
        _check_keys(where, t, tuple(TargetConfig.__dataclass_fields__))
        repo = _str(where, "repository", t.get("repository", ""))
        if not _REPO_RE.match(repo) or repo.endswith((".", ".git")):
            raise ConfigError(f"'{where}.repository' must be an exact 'owner/name' identifier")
        branch = _str(where, "branch", t.get("branch", ""))
        if branch and not _BRANCH_RE.match(branch):
            raise ConfigError(f"'{where}.branch' is not a valid branch name")
        alias = _str(where, "alias", t.get("alias", ""))
        if alias and not _ALIAS_RE.match(alias):
            raise ConfigError(f"'{where}.alias' must be lowercase letters, digits and dashes (max 40)")
        method = _str(where, "update_method", t.get("update_method", ""))
        if method and method not in UPDATE_METHODS:
            raise ConfigError(f"'{where}.update_method' must be one of: {', '.join(UPDATE_METHODS)}")
        target = TargetConfig(repository=repo, branch=branch, alias=alias, update_method=method)
        if repo.lower() in seen_repos or target.safe_alias in seen_aliases:
            raise ConfigError(f"'{where}' duplicates another target or alias")
        seen_repos.add(repo.lower())
        seen_aliases.add(target.safe_alias)
        targets.append(target)
    if enabled and not targets:
        raise ConfigError(f"'{sec}.enabled' is true but 'targets' is empty: list each repository explicitly")

    return MultiRepoConfig(
        enabled=enabled,
        selection=choice("selection", SELECTIONS),
        update_method=update_method,
        write_token_type=choice("write_token_type", WRITE_TOKEN_TYPES),
        allowed_owners=tuple(o.lower() for o in owners),
        targets=tuple(targets),
        state_path=_rel_path(sec, "state_path", data.get("state_path", d.state_path)),
        maintenance_path=_rel_path(sec, "maintenance_path", data.get("maintenance_path", d.maintenance_path)),
        readme_path=_rel_path(sec, "readme_path", data.get("readme_path", d.readme_path)),
        commit_message_template=_message_template(
            sec, "commit_message_template", data.get("commit_message_template", d.commit_message_template)
        ),
        skip_ci=_bool(sec, "skip_ci", data.get("skip_ci", d.skip_ci)),
    )


def _parse_email(data: Mapping[str, Any]) -> EmailConfig:
    sec = "email_notifications"
    _check_keys(sec, data, tuple(EmailConfig.__dataclass_fields__))
    d = EmailConfig()
    host = _str(sec, "smtp_host", data.get("smtp_host", d.smtp_host)).strip().lower()
    if not re.match(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", host):
        raise ConfigError(f"'{sec}.smtp_host' must be a host name such as smtp.gmail.com")
    return EmailConfig(
        enabled=_bool(sec, "enabled", data.get("enabled", d.enabled)),
        notify_on_success=_bool(sec, "notify_on_success", data.get("notify_on_success", d.notify_on_success)),
        notify_on_failure=_bool(sec, "notify_on_failure", data.get("notify_on_failure", d.notify_on_failure)),
        smtp_host=host,
        smtp_port=_int(sec, "smtp_port", data.get("smtp_port", d.smtp_port), 1, 65535),
        timeout_seconds=_int(sec, "timeout_seconds", data.get("timeout_seconds", d.timeout_seconds), 1, 120),
        include_private_details=_bool(
            sec, "include_private_details", data.get("include_private_details", d.include_private_details)
        ),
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
        ("$comment", "timezone", "schedule", "monitoring", "commit", "retry", "fail_on_inconclusive", "api_url",
         "multi_repository", "email_notifications"),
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
        multi_repository=_parse_multi(data.get("multi_repository", {})),
        email_notifications=_parse_email(data.get("email_notifications", {})),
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
    write_token: Optional[str] = None  # GITSTREAK_WRITE_TOKEN: target repositories only
    allow_cross_repo_writes: bool = False  # explicit opt-in (GITSTREAK_ALLOW_CROSS_REPO_WRITES)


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

    write_token = (env.get("GITSTREAK_WRITE_TOKEN") or "").strip() or None
    if write_token and any(c.isspace() for c in write_token):
        raise ConfigError("GITSTREAK_WRITE_TOKEN contains whitespace; re-copy the token")
    if write_token and write_token == token:
        raise ConfigError("GITSTREAK_WRITE_TOKEN must be a different token from GITSTREAK_READ_TOKEN")
    allow_writes = parse_bool("GITSTREAK_ALLOW_CROSS_REPO_WRITES", env.get("GITSTREAK_ALLOW_CROSS_REPO_WRITES"))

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
        write_token=write_token,
        allow_cross_repo_writes=allow_writes,
    )

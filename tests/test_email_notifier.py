"""E-mail notifications. SMTP is a fake, GitHub is mocked (FakeClient /
FakeTargetAPI) and Git uses local temporary repositories: no real mail is
sent and nothing is pushed anywhere."""

import json
import smtplib
import socket
from pathlib import Path

import pytest

from src import email_notifier as en
from src.activity_checker import ActivityChecker
from src.commit_manager import CommitManager
from src.config import ConfigError, parse_config
from src.github_service import AmbiguousWriteError
from src.main import Outcome, emit_outputs, run

from conftest import RUN_TIME, FakeClient, make_settings, push_event
from test_multi_repo import FailingCompletion, FakeTargetAPI, api3, meta, settings as multi_settings

CREDS = {"GITSTREAK_EMAIL_FROM": "notifier@example.com", "GITSTREAK_EMAIL_TO": "me@example.com, team@example.com",
         "GITSTREAK_EMAIL_APP_PASSWORD": "abcd efgh ijkl mnop"}
ENV = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "octocat/gitstreak", "GITHUB_RUN_ID": "987", **CREDS}
RUN_LINK = "https://github.com/octocat/gitstreak/actions/runs/987"


class FakeSMTP:
    """Records connections; ``fail`` = (stage, exception) raises at that stage."""
    instances = []

    def __init__(self, host, port, context=None, timeout=None, fail=None):
        self.host, self.port, self.context, self.timeout, self.fail = host, port, context, timeout, fail
        self.sent, self.logged_in, self.send_calls = [], None, 0
        FakeSMTP.instances.append(self)
        self._maybe("connect")

    def _maybe(self, stage):
        if self.fail and self.fail[0] == stage:
            raise self.fail[1]

    def login(self, user, password):
        self._maybe("login")
        self.logged_in = (user, password)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.send_calls += 1
        self._maybe("send")
        self.sent.append((msg, from_addr, to_addrs))
        return {}

    def quit(self):
        self._maybe("quit")


def factory(fail=None):
    FakeSMTP.instances = []
    return lambda host, port, context=None, timeout=None: FakeSMTP(host, port, context, timeout, fail)


def email_config(multi=None, **email):
    data = {"email_notifications": {"enabled": True, **email}}
    if multi:
        data["multi_repository"] = {"enabled": True, **multi}
    return parse_config(data)


def deliver(result, config, env=ENV, fail=None):
    payload = en.build_payload(result.to_dict(), result.notification, config.email_notifications, env)
    status = en.notify_from_payload(payload, config, env, factory(fail))
    return status, payload


def bodies(msg):
    return msg.get_body(("plain",)).get_content(), msg.get_body(("html",)).get_content()


def single_run(git_repos, config, client=None, **kw):
    return run(config, make_settings(**kw), ActivityChecker(client or FakeClient(), config),
               CommitManager(git_repos["work"], config.commit), now=lambda: RUN_TIME, execution_id="exec-1")


def multi_run(git_repos, config, api, client=None, commits=None, st=None):
    commits = commits or CommitManager(git_repos["work"], config.commit)
    return run(config, st or multi_settings(), ActivityChecker(client or FakeClient(), config), commits,
               now=lambda: RUN_TIME, execution_id="exec-1", target_api=api)


# -- success ------------------------------------------------------------------------------


def test_single_repo_success_email(git_repos):
    config = email_config()
    result = single_run(git_repos, config)
    assert result.outcome is Outcome.SUCCESS
    status, payload = deliver(result, config)
    assert status.status == "sent"
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port, smtp.timeout) == ("smtp.gmail.com", 465, 20)
    assert smtp.context.verify_mode.name == "CERT_REQUIRED" and smtp.context.check_hostname
    assert smtp.logged_in == ("notifier@example.com", "abcdefghijklmnop")
    msg, _, to = smtp.sent[0]
    assert to == ["me@example.com", "team@example.com"]
    assert msg["Subject"] == "[GitStreak] Maintenance update verified - 2026-12-14"
    assert msg["Auto-Submitted"] == "auto-generated"
    text, html = bodies(msg)
    sha = result.details["commit_sha"]
    for needle in ("2026-12-14 23:30:00 Asia/Manila (UTC+08:00)", "octocat/gitstreak", "Branch: main",
                   "logs/daily/2026/2026-12-14.json", "Personal pushes detected: 0", sha, "exec-1", RUN_LINK,
                   "github-actions[bot]"):
        assert needle in text
    assert f'href="https://github.com/octocat/gitstreak/commit/{sha}"' in html
    assert "Selection strategy" not in text  # single-repo mode


def test_multi_repo_success_email(git_repos):
    config = email_config(multi={"targets": ["octocat/a", "octocat/b", "octocat/c"]})
    result = multi_run(git_repos, config, api3())
    assert result.outcome is Outcome.SUCCESS
    status, payload = deliver(result, config)
    assert status.status == "sent"
    text, html = bodies(FakeSMTP.instances[0].sent[0][0])
    assert "Repository: octocat/a" in text and "Selection strategy: round_robin" in text
    assert "Updated file: .gitstreak/maintenance.json" in text
    assert payload["facts"]["operation_id"].startswith("gs-2026-12-14-")
    assert "https://github.com/octocat/a/commit/" in html


# -- no success mail ------------------------------------------------------------------------


def test_dry_run_never_sends(git_repos):
    config = email_config(notify_on_failure=True)
    result = single_run(git_repos, config, dry_run=True)
    status, payload = deliver(result, config)
    assert payload["kind"] is None and status.status == "skipped"
    assert FakeSMTP.instances == []


def test_personal_push_skip_never_sends(git_repos):
    config = email_config(notify_on_failure=True)
    result = single_run(git_repos, config, client=FakeClient(events=[[push_event("2026-12-14T01:00:00")]]))
    assert result.outcome is Outcome.SKIPPED
    status, _ = deliver(result, config)
    assert status.status == "skipped" and FakeSMTP.instances == []


def test_inconclusive_sends_only_failure_mail_when_enabled(git_repos):
    from conftest import with_monitoring
    config = with_monitoring(email_config(), repository_scan=False)
    result = single_run(git_repos, config)
    assert result.outcome is Outcome.INCONCLUSIVE
    assert deliver(result, config)[0].status == "skipped"  # notify_on_failure defaults to off


def test_failed_run_failure_mail_is_opt_in(git_repos):
    from src.github_service import TransientError
    client = FakeClient(user_error=TransientError("GitHub API unreachable"))
    off = email_config()
    result = single_run(git_repos, off, client=client)
    assert result.outcome is Outcome.FAILED
    assert deliver(result, off)[0].status == "skipped"
    on = email_config(notify_on_failure=True)
    status, _ = deliver(result, on)
    msg = FakeSMTP.instances[0].sent[0][0]
    assert status.status == "sent" and msg["Subject"] == "[GitStreak] Run FAILED - 2026-12-14"
    assert "verified" not in bodies(msg)[0].split("\n")[0]


def test_unverified_write_never_claims_success(git_repos):
    config = email_config(multi={"targets": ["octocat/a"]}, notify_on_failure=True)
    api = FakeTargetAPI([meta("octocat/a")])
    api.fail_next = [AmbiguousWriteError("timeout", None)]
    result = multi_run(git_repos, config, api)
    assert result.outcome is Outcome.UNCERTAIN and result.notification is None
    status, payload = deliver(result, config)
    assert payload["kind"] == "failure"
    assert "UNCERTAIN" in FakeSMTP.instances[0].sent[0][0]["Subject"]


def test_success_facts_with_non_success_outcome_are_ignored():
    payload = en.build_payload({"outcome": "FAILED", "dry_run": False},
                               {"kind": "success", "repository": "o/r"}, email_config().email_notifications, ENV)
    assert payload["kind"] is None


# -- bookkeeping warning, recovery and duplicates --------------------------------------------------


def test_bookkeeping_failure_is_a_warning_then_recovery_mails_once(git_repos):
    config = email_config(multi={"targets": ["octocat/a", "octocat/b", "octocat/c"]}, notify_on_failure=True)
    api = api3()
    first = multi_run(git_repos, config, api, commits=FailingCompletion(git_repos["work"], config.commit))
    assert first.outcome is Outcome.FAILED and first.notification["kind"] == "bookkeeping_warning"
    status, _ = deliver(first, config)
    warn = FakeSMTP.instances[0].sent[0][0]
    assert status.status == "sent" and warn["Subject"].startswith("[GitStreak] Warning: update verified")
    assert "not a full success" in bodies(warn)[0]

    second = multi_run(git_repos, config, api)
    assert second.outcome is Outcome.SUCCESS and second.notification["kind"] == "recovered"
    status, payload = deliver(second, config)
    text = bodies(FakeSMTP.instances[0].sent[0][0])[0]
    assert payload["facts"]["commit_sha"] is None and "Commit: not available" in text  # never fabricated

    third = multi_run(git_repos, config, api)  # duplicate rerun: already completed
    assert third.outcome is Outcome.SKIPPED and third.notification is None
    assert deliver(third, config)[0].status == "skipped" and FakeSMTP.instances == []
    assert len(api.writes) == 1


def test_bookkeeping_warning_respects_notify_on_failure(git_repos):
    config = email_config(multi={"targets": ["octocat/a"]})
    result = multi_run(git_repos, config, FakeTargetAPI([meta("octocat/a")]),
                       commits=FailingCompletion(git_repos["work"], config.commit))
    assert deliver(result, config)[0].status == "skipped"


def test_single_repo_rerun_does_not_mail_twice(git_repos):
    config = email_config()
    assert deliver(single_run(git_repos, config), config)[0].status == "sent"
    again = single_run(git_repos, config)
    assert again.outcome is Outcome.SKIPPED
    assert deliver(again, config)[0].status == "skipped" and FakeSMTP.instances == []


# -- credentials and SMTP failures ---------------------------------------------------------------


def test_missing_credentials_do_not_change_outcome(git_repos):
    config = email_config()
    result = single_run(git_repos, config)
    status, _ = deliver(result, config, env={k: v for k, v in ENV.items() if k != "GITSTREAK_EMAIL_APP_PASSWORD"})
    assert status.status == "not_configured" and "GITSTREAK_EMAIL_APP_PASSWORD" in status.detail
    assert result.outcome is Outcome.SUCCESS and FakeSMTP.instances == []


@pytest.mark.parametrize("env_change, problem", [
    ({"GITSTREAK_EMAIL_APP_PASSWORD": "MyNormalPassword123"}, "app password"),
    ({"GITSTREAK_EMAIL_FROM": "a@example.com, b@example.com"}, "single valid"),
    ({"GITSTREAK_EMAIL_TO": "me@example.com\r\nBcc: x@evil.com"}, "valid addresses"),
])
def test_invalid_credentials_refused(env_change, problem):
    creds, why = en.load_credentials({**CREDS, **env_change}, "smtp.gmail.com")
    assert creds is None and problem in why


@pytest.mark.parametrize("fail, expected", [
    (("login", smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")), "failed"),
    (("connect", OSError("unreachable")), "failed"),
    (("send", smtplib.SMTPServerDisconnected("lost")), "uncertain"),
    (("send", socket.timeout("timed out")), "uncertain"),
    (("send", smtplib.SMTPRecipientsRefused({"me@example.com": (550, b"no")})), "failed"),
    (("quit", smtplib.SMTPServerDisconnected("bye")), "sent"),
])
def test_smtp_outcomes_are_classified_and_never_retried(git_repos, fail, expected):
    config = email_config()
    result = single_run(git_repos, config)
    status, _ = deliver(result, config, fail=fail)
    assert status.status == expected
    assert len(FakeSMTP.instances) == 1 and FakeSMTP.instances[0].send_calls <= 1
    assert result.outcome is Outcome.SUCCESS  # mail problems never alter the run
    assert "abcdefghijklmnop" not in json.dumps(status.to_dict()) and "me@example.com" not in status.detail


# -- privacy and escaping --------------------------------------------------------------------------


def test_private_target_redacted_unless_explicitly_enabled(git_repos):
    multi = {"targets": ["octocat/top-secret"]}
    api = FakeTargetAPI([meta("octocat/top-secret", private=True)])
    config = email_config(multi=multi)
    result = multi_run(git_repos, config, api)
    assert result.outcome is Outcome.SUCCESS
    assert "top-secret" not in json.dumps(result.to_dict())  # run log / artifact
    status, payload = deliver(result, config)
    text, html = bodies(FakeSMTP.instances[0].sent[0][0])
    assert "top-secret" not in json.dumps(payload) + text + html
    assert payload["facts"]["commit_url"] is None and "redacted" in text

    opted_in = email_config(multi=multi, include_private_details=True)
    _, payload2 = deliver(result, opted_in)
    assert payload2["facts"]["repository"] == "octocat/top-secret" and payload2["facts"]["commit_url"]


def test_html_is_escaped_and_links_validated():
    facts = {"kind": "success", "repository": "<script>alert(1)</script>", "branch": "main",
             "path": "a&b", "commit_sha": "deadbeef", "operation_id": "op", "private": False}
    payload = en.build_payload({"outcome": "SUCCESS", "dry_run": False, "target_date": "2026-12-14"},
                               facts, email_config().email_notifications, ENV)
    assert payload["facts"]["commit_url"] is None  # repo name is not a valid owner/name
    creds, _ = en.load_credentials(CREDS, "smtp.gmail.com")
    _, html = bodies(en.build_message(payload, creds, email_config()))
    assert "<script>" not in html and "&lt;script&gt;" in html and "a&amp;b" in html


@pytest.mark.parametrize("url, ok", [
    ("https://github.com/o/r/commit/abc", True),
    ("http://github.com/o/r", False),
    ("javascript:alert(1)", False),
    ("https://evil.example.com/o/r", False),
    ("https://user@github.com/o/r", False),
    ("https://github.com/o/r?x=1", False),
])
def test_safe_link(url, ok):
    assert (en.safe_link(url) is not None) is ok


# -- hand-off file, test mode, CLI, config, workflow ------------------------------------------------


def test_handoff_file_written_by_main(git_repos, tmp_path, monkeypatch):
    config = email_config(multi={"targets": ["octocat/top-secret"]})
    result = multi_run(git_repos, config, FakeTargetAPI([meta("octocat/top-secret", private=True)]))
    path = tmp_path / "notify.json"
    monkeypatch.setenv("GITSTREAK_NOTIFICATION_FILE", str(path))
    emit_outputs(result, make_settings(), tmp_path / "runs", config)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["kind"] == "success" and "top-secret" not in path.read_text(encoding="utf-8")
    run_log = next((tmp_path / "runs").glob("*.json")).read_text(encoding="utf-8")
    assert "top-secret" not in run_log and "notification" not in json.loads(run_log)


def _write_config(tmp_path, **email):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"email_notifications": email}), encoding="utf-8")
    return str(p)


def test_test_mode_sends_only_a_labelled_test_message(tmp_path):
    code = en.main(["--test", "--config", _write_config(tmp_path)], env=ENV, smtp_factory=factory())
    msg = FakeSMTP.instances[0].sent[0][0]
    assert code == 0 and msg["Subject"].startswith("[GitStreak TEST]")
    assert "no commits or pushes were made" in bodies(msg)[0]


def test_test_mode_without_credentials_fails_cleanly(tmp_path):
    code = en.main(["--test", "--config", _write_config(tmp_path)], env={}, smtp_factory=factory())
    assert code == 1 and FakeSMTP.instances == []


def test_payload_cli_always_exits_zero(tmp_path):
    cfg = _write_config(tmp_path, enabled=True)
    missing = en.main(["--payload", str(tmp_path / "none.json"), "--config", cfg], env=ENV, smtp_factory=factory())
    assert missing == 0 and FakeSMTP.instances == []
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    assert en.main(["--payload", str(bad), "--config", cfg], env=ENV, smtp_factory=factory()) == 0


def test_disabled_by_default(git_repos):
    config = parse_config({})
    assert config.email_notifications.enabled is False
    result = single_run(git_repos, config)
    assert deliver(result, config)[0].detail.startswith("e-mail notifications are disabled")


@pytest.mark.parametrize("data, match", [
    ({"smtp_host": "not a host"}, "smtp_host"),
    ({"smtp_port": 0}, "smtp_port"),
    ({"enabled": "yes"}, "true or false"),
    ({"password": "x"}, "Unknown key"),
])
def test_email_config_validation(data, match):
    with pytest.raises(ConfigError, match=match):
        parse_config({"email_notifications": data})


def test_workflow_gives_email_secrets_only_to_notifier_steps():
    text = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "daily-auto-push.yml").read_text(encoding="utf-8")
    steps = text.split("      - name: ")
    for step in steps:
        if "GITSTREAK_EMAIL_APP_PASSWORD" in step:
            assert "src.email_notifier" in step and "src.main" not in step
    run_step = next(s for s in steps if s.startswith("Run GitStreak"))
    assert "secrets.GITSTREAK_EMAIL" not in run_step
    assert "contents: write" in text and "pull_request" not in text

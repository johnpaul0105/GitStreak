"""End-to-end decision tests: real ActivityChecker + FakeClient (no network)
and real Git against a local bare remote (no GitHub)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.activity_checker import ActivityChecker
from src.commit_manager import CommitManager, PushRejectedError
from src.config import ConfigError, load_runtime_settings, parse_config
from src.github_service import AuthenticationError, TransientError
from src.main import Outcome, main, render_summary, run

from conftest import RUN_TIME, FakeClient, activity, clone, git, make_settings, push_event, repo, with_monitoring

MESSAGE = "chore: automated daily maintenance [2026-12-14]"


def execute(git_repos, client, config=None, dry_run=False, trigger="schedule", now=RUN_TIME, commits=None):
    config = config or parse_config({})
    settings = make_settings(dry_run=dry_run, trigger=trigger)
    commits = commits or CommitManager(git_repos["work"], config.commit)
    return run(config, settings, ActivityChecker(client, config), commits, now=lambda: now, execution_id="test-1")


def remote_subject(git_repos):
    return git(git_repos["remote"], "log", "-1", "--format=%s")


# Scenario 1
def test_scenario_personal_push_skips(git_repos):
    client = FakeClient(events=[[push_event("2026-12-14T01:00:00")]])  # 09:00 Manila
    result = execute(git_repos, client)
    assert result.outcome is Outcome.SKIPPED
    assert "Personal push detected" in result.message
    assert remote_subject(git_repos) == "initial commit"


# Scenario 2 (verified negative)
def test_scenario_no_push_creates_verified_commit(git_repos):
    result = execute(git_repos, FakeClient())
    assert result.outcome is Outcome.SUCCESS, result.message
    assert result.details["push_verified"] is True
    assert remote_subject(git_repos) == MESSAGE
    record = json.loads(git(git_repos["remote"], "show", "main:logs/daily/2026/2026-12-14.json"))
    assert record["date"] == "2026-12-14"
    assert record["time"] == "23:30:00"
    assert record["timezone"] == "Asia/Manila"
    assert record["detected_personal_push_count"] == 0
    assert record["activity_check_status"] == "no_push_verified"
    assert record["execution_id"] == "test-1"
    assert record["automation_execution_status"] == "commit_created_pending_push_verification"
    assert "bot-generated" in record["generated_by"]
    assert result.exit_code(True) == 0


# Scenario 2 (coverage too weak)
def test_scenario_no_push_but_inconclusive(git_repos):
    config = with_monitoring(parse_config({}), repository_scan=False)
    result = execute(git_repos, FakeClient(), config=config)
    assert result.outcome is Outcome.INCONCLUSIVE
    assert result.exit_code(True) == 2 and result.exit_code(False) == 0
    assert remote_subject(git_repos) == "initial commit"


# Scenario 3
def test_scenario_api_unavailable_fails_safely(git_repos):
    client = FakeClient(user_error=TransientError("GitHub API unreachable after 4 attempts"))
    result = execute(git_repos, client)
    assert result.outcome is Outcome.FAILED
    assert "Activity could not be verified" in result.message
    assert result.exit_code(True) == 1
    assert remote_subject(git_repos) == "initial commit"


# Scenario 4
def test_scenario_duplicate_execution_skips(git_repos):
    first = execute(git_repos, FakeClient())
    assert first.outcome is Outcome.SUCCESS
    client = FakeClient()
    second = execute(git_repos, client)
    assert second.outcome is Outcome.SKIPPED
    assert second.message == "Daily automation already completed."
    assert client.calls == []  # no API calls needed
    assert git(git_repos["remote"], "rev-list", "--count", "main") == "2"


def test_duplicate_detected_from_a_fresh_checkout(git_repos):
    execute(git_repos, FakeClient())
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    config = parse_config({})
    result = execute(git_repos, FakeClient(), commits=CommitManager(other, config.commit))
    assert result.outcome is Outcome.SKIPPED


# Scenario 5
def test_scenario_dry_run_does_not_modify_repository(git_repos):
    head_before = git(git_repos["remote"], "rev-parse", "main")
    result = execute(git_repos, FakeClient(), dry_run=True, trigger="workflow_dispatch")
    assert result.outcome is Outcome.DRY_RUN
    assert "Would create and push" in result.message
    assert git(git_repos["remote"], "rev-parse", "main") == head_before
    assert git(git_repos["work"], "status", "--porcelain") == ""
    assert result.headline.startswith("[DRY RUN]")


def test_dry_run_reports_skip_decision(git_repos):
    client = FakeClient(events=[[push_event("2026-12-14T01:00:00")]])
    result = execute(git_repos, client, dry_run=True)
    assert result.outcome is Outcome.SKIPPED and result.dry_run


def test_invalid_token_fails(git_repos):
    client = FakeClient(user_error=AuthenticationError("GitHub rejected the read token (401)", 401))
    result = execute(git_repos, client)
    assert result.outcome is Outcome.FAILED
    assert "Authentication failed" in result.message


def test_late_scheduled_run_after_midnight_is_skipped(git_repos):
    late = RUN_TIME + timedelta(hours=1, minutes=15)  # 00:45 Manila next day
    client = FakeClient()
    result = execute(git_repos, client, now=late)
    assert result.outcome is Outcome.SKIPPED
    assert "never backdates" in result.message
    assert client.calls == []
    assert remote_subject(git_repos) == "initial commit"


def test_midnight_passing_during_run_creates_no_commit(git_repos):
    # start, activity check, final recheck, then the clock passes midnight before the commit
    times = iter([RUN_TIME.replace(minute=59, second=50), RUN_TIME.replace(minute=59, second=55),
                  RUN_TIME.replace(minute=59, second=57), RUN_TIME + timedelta(minutes=31)])
    config = parse_config({})
    result = run(config, make_settings(), ActivityChecker(FakeClient(), config),
                 CommitManager(git_repos["work"], config.commit), now=lambda: next(times), execution_id="t")
    assert result.outcome is Outcome.SKIPPED
    assert "midnight" in result.message
    assert remote_subject(git_repos) == "initial commit"


def test_failed_git_push_reports_failure(git_repos):
    config = parse_config({})

    class RejectingManager(CommitManager):
        def push(self, branch):
            raise PushRejectedError("protected branch hook declined", "protected_branch")

    cm = RejectingManager(git_repos["work"], config.commit)
    result = execute(git_repos, FakeClient(), commits=cm)
    assert result.outcome is Outcome.FAILED
    assert "protected_branch" in result.message and "nothing force-pushed" in result.message
    assert remote_subject(git_repos) == "initial commit"
    assert git(git_repos["work"], "status", "--porcelain") == ""


def test_concurrent_remote_update_is_retried_once(git_repos):
    config = parse_config({})
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")

    class RacingManager(CommitManager):
        raced = False

        def push(self, branch):
            if not RacingManager.raced:
                RacingManager.raced = True
                (other / "race.txt").write_text("x\n", encoding="utf-8")
                git(other, "add", "race.txt")
                git(other, "commit", "-m", "manual change")
                git(other, "push", "origin", "main")
            super().push(branch)

    result = execute(git_repos, FakeClient(), commits=RacingManager(git_repos["work"], config.commit))
    assert result.outcome is Outcome.SUCCESS, result.message
    assert git(git_repos["remote"], "log", "-2", "--format=%s").splitlines() == [MESSAGE, "manual change"]


def test_unverifiable_push_is_failure(git_repos):
    config = parse_config({})

    class NoVerify(CommitManager):
        def verify_push(self, branch, sha):
            return False

    result = execute(git_repos, FakeClient(), commits=NoVerify(git_repos["work"], config.commit))
    assert result.outcome is Outcome.FAILED
    assert "could not be verified" in result.message


def test_summary_has_no_private_repo_names(git_repos):
    client = FakeClient(repos=[[repo("octocat/top-secret", "2026-12-14T02:00:00", private=True)]],
                        activity={"octocat/top-secret": [[activity("2026-12-14T02:00:00")]]})
    result = execute(git_repos, client)
    assert result.outcome is Outcome.SKIPPED
    text = render_summary(result) + json.dumps(result.to_dict())
    assert "top-secret" not in text


# --------------------------------------------------------------------------
# Runtime settings / CLI
# --------------------------------------------------------------------------


def test_runtime_settings_validation():
    with pytest.raises(ConfigError, match="GITSTREAK_READ_TOKEN"):
        load_runtime_settings({})
    with pytest.raises(ConfigError, match="GITSTREAK_DRY_RUN"):
        load_runtime_settings({"GITSTREAK_READ_TOKEN": "abc", "GITSTREAK_DRY_RUN": "maybe"})
    with pytest.raises(ConfigError, match="Unsupported trigger"):
        load_runtime_settings({"GITSTREAK_READ_TOKEN": "abc", "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "push"})
    s = load_runtime_settings({"GITSTREAK_READ_TOKEN": "abc", "GITHUB_ACTIONS": "true",
                               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITSTREAK_DRY_RUN": "true"})
    assert s.dry_run and s.trigger == "workflow_dispatch"
    assert load_runtime_settings({"GITSTREAK_READ_TOKEN": "abc"}, dry_run_override=True).dry_run


def test_cli_without_token_fails_cleanly(git_repos, monkeypatch, capsys):
    monkeypatch.delenv("GITSTREAK_READ_TOKEN", raising=False)
    (git_repos["work"] / "config.json").write_text("{}", encoding="utf-8")
    code = main(["--repo", str(git_repos["work"]), "--runs-dir", str(git_repos["tmp"] / "runs")])
    assert code == 1
    assert "GITSTREAK_READ_TOKEN is not set" in capsys.readouterr().out
    assert list((git_repos["tmp"] / "runs").glob("*.json"))


def test_cli_invalid_config_fails(git_repos, monkeypatch, capsys):
    monkeypatch.setenv("GITSTREAK_READ_TOKEN", "abc")
    (git_repos["work"] / "config.json").write_text('{"timezone": "Mars/Base"}', encoding="utf-8")
    code = main(["--repo", str(git_repos["work"]), "--runs-dir", str(git_repos["tmp"] / "runs")])
    assert code == 1
    assert "Unknown timezone" in capsys.readouterr().out

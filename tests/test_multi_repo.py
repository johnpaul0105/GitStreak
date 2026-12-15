"""Multi-repository mode. Targets are an in-memory fake of the Contents API;
the controller is a real Git repository with a local bare remote. Nothing
touches GitHub."""

import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta

import pytest

from src.activity_checker import ActivityChecker
from src.commit_manager import CommitManager, PushRejectedError
from src.config import ConfigError, parse_config
from src.github_service import AccessDeniedError, AmbiguousWriteError, GitHubError
from src.main import Outcome, render_summary, run
from src.multi_repo import operation_id, select_target, TargetInfo
from src.target_writer import FileState, MarkerError, MARK_END, MARK_START, replace_managed_block, validate_change

from conftest import RUN_TIME, FakeClient, clone, git, make_settings, push_event, with_monitoring

STATE = ".gitstreak/controller-state.json"
MFILE = ".gitstreak/maintenance.json"
WRITE_TOKEN = "github_pat_WRITETOKEN000000000000000"


def meta(name, owner="octocat", private=False, fork=False, archived=False, default_branch="main"):
    return {"full_name": name, "owner": {"login": owner}, "private": private, "fork": fork,
            "archived": archived, "disabled": False, "default_branch": default_branch,
            "permissions": {"push": True}}


class FakeTargetAPI:
    def __init__(self, repos, files=None, protected=()):
        self.repos = {r["full_name"].lower(): r for r in repos}
        self.files = dict(files or {})  # (repo, path) -> text
        self.protected = set(protected)  # (repo, branch)
        self.writes = []  # (repo, path, branch, message)
        self.commits = {}
        self.fail_next = []  # exceptions (or "land_then_ambiguous") for the next put_file calls

    def get_repo(self, name):
        if name.lower() not in self.repos:
            raise AccessDeniedError("HTTP 404", 404)
        return self.repos[name.lower()]

    def get_branch(self, name, branch):
        return {"name": branch, "protected": (name, branch) in self.protected}

    def get_file(self, name, path, ref):
        text = self.files.get((name, path))
        return FileState(text, hashlib.sha1(text.encode()).hexdigest() if text is not None else None)

    def _store(self, name, path, branch, text, message):
        self.files[(name, path)] = text
        sha = hashlib.sha1(f"{name}{path}{text}".encode()).hexdigest()
        self.commits[sha] = path
        self.writes.append((name, path, branch, message))
        return sha

    def put_file(self, name, path, branch, text, message, sha):
        if self.fail_next:
            action = self.fail_next.pop(0)
            if action == "land_then_ambiguous":
                self._store(name, path, branch, text, message)
                raise AmbiguousWriteError("timeout; outcome unknown")
            raise action
        current = self.get_file(name, path, branch)
        if current.sha != sha:
            raise GitHubError("sha mismatch", 409)
        return self._store(name, path, branch, text, message)

    def commit_on_branch(self, name, branch, commit_sha):
        return commit_sha in self.commits

    def commit_files(self, name, commit_sha):
        return [self.commits[commit_sha]]


def multi_config(targets=("octocat/a", "octocat/b", "octocat/c"), **mr):
    data = {"multi_repository": {"enabled": True, "targets": list(targets), **mr}}
    return parse_config(data)


def settings(dry_run=False, allow=True, write_token=WRITE_TOKEN, trigger="schedule"):
    return replace(make_settings(dry_run=dry_run, trigger=trigger), write_token=write_token,
                   allow_cross_repo_writes=allow)


def execute(git_repos, api, config=None, client=None, now=RUN_TIME, st=None, commits=None):
    config = config or multi_config()
    commits = commits or CommitManager(git_repos["work"], config.commit)
    return run(config, st or settings(), ActivityChecker(client or FakeClient(), config), commits,
               now=lambda: now, execution_id="test", target_api=api)


def remote_state(git_repos):
    try:
        return json.loads(git(git_repos["remote"], "show", f"main:{STATE}"))
    except RuntimeError:
        return None


def api3(**kw):
    return FakeTargetAPI([meta("octocat/a"), meta("octocat/b"), meta("octocat/c")], **kw)


# -- happy path, rotation, global idempotency ------------------------------------


def test_success_writes_one_bot_file_and_records_state(git_repos):
    api = api3()
    result = execute(git_repos, api)
    assert result.outcome is Outcome.SUCCESS, result.message
    assert len(api.writes) == 1
    repo_name, path, branch, message = api.writes[0]
    assert (repo_name, path, branch) == ("octocat/a", MFILE, "main")
    assert message.startswith("chore: automated repository maintenance [2026-12-14]")
    assert "[skip ci]" in message and "Not manual developer activity" in message
    record = json.loads(api.files[("octocat/a", MFILE)])
    assert record["activity_check_status"] == "no_push_verified"
    assert record["checks_performed"] == ["events_api", "repository_scan"]
    assert record["operation_id"] == operation_id("octocat/gitstreak", date(2026, 12, 14))
    state = remote_state(git_repos)
    op = state["operations"]["2026-12-14"]
    assert op["status"] == "completed" and op["target_alias"].startswith("t-")
    assert "octocat/a" not in json.dumps(state)  # aliases only
    assert git(git_repos["remote"], "log", "-1", "--format=%an").startswith("github-actions[bot]")


def test_round_robin_rotates_across_days(git_repos):
    api = api3()
    for offset in range(4):
        r = execute(git_repos, api, now=RUN_TIME + timedelta(days=offset))
        assert r.outcome is Outcome.SUCCESS, r.message
    assert [w[0] for w in api.writes] == ["octocat/a", "octocat/b", "octocat/c", "octocat/a"]


def test_duplicate_run_same_day_writes_once(git_repos):
    api = api3()
    assert execute(git_repos, api).outcome is Outcome.SUCCESS
    client = FakeClient()
    second = execute(git_repos, api, client=client)
    assert second.outcome is Outcome.SKIPPED and "already completed" in second.message
    assert client.calls == [] and len(api.writes) == 1
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    config = multi_config()
    third = execute(git_repos, api, commits=CommitManager(other, config.commit))
    assert third.outcome is Outcome.SKIPPED and len(api.writes) == 1


def _infos(aliases_eligible):
    from src.config import TargetConfig
    return [TargetInfo(TargetConfig(f"o/{a}", alias=a), eligible=e, branch="main") for a, e in aliases_eligible]


def test_selection_strategies():
    infos = _infos([("a", True), ("b", False), ("c", True)])
    mr = multi_config().multi_repository
    assert select_target(infos, mr, {"rotation": {"last_alias": "a"}}, "op").alias == "c"  # skips ineligible b
    assert select_target(infos, mr, {"rotation": {"last_alias": "c"}}, "op").alias == "a"
    lrm = replace(mr, selection="least_recently_maintained")
    state = {"rotation": {"last_maintained": {"a": "2026-12-10", "c": "2026-12-01"}}}
    assert select_target(infos, lrm, state, "op").alias == "c"
    rnd = replace(mr, selection="random")
    picks = {select_target(infos, rnd, {}, "gs-2026-12-14-x").alias for _ in range(5)}
    assert len(picks) == 1 and picks <= {"a", "c"}  # deterministic per operation
    assert select_target(_infos([("a", False)]), mr, {}, "op") is None


# -- allowlist, eligibility, default branch ----------------------------------------


def test_ineligible_targets_are_never_written(git_repos):
    api = FakeTargetAPI([meta("octocat/a", fork=True), meta("octocat/b", archived=True),
                         meta("someone/c", owner="someone"), meta("octocat/d")], protected={("octocat/d", "main")})
    config = multi_config(targets=("octocat/a", "octocat/b", "someone/c", "octocat/d", "octocat/missing"))
    result = execute(git_repos, api, config=config)
    assert result.outcome is Outcome.FAILED and "No eligible target" in result.message
    reasons = " ".join(t["reason"] for t in result.details["targets"])
    for needle in ("fork", "archived", "third-party", "protected", "not accessible"):
        assert needle in reasons
    assert api.writes == [] and remote_state(git_repos) is None


def test_allowed_owner_and_default_branch_discovery(git_repos):
    api = FakeTargetAPI([meta("myorg/site", owner="myorg", default_branch="trunk")])
    config = multi_config(targets=[{"repository": "myorg/site"}], allowed_owners=["myorg"])
    result = execute(git_repos, api, config=config)
    assert result.outcome is Outcome.SUCCESS, result.message
    assert api.writes[0][2] == "trunk"


def test_explicit_target_branch_is_used(git_repos):
    api = FakeTargetAPI([meta("octocat/a")])
    config = multi_config(targets=[{"repository": "octocat/a", "branch": "maintenance"}])
    assert execute(git_repos, api, config=config).outcome is Outcome.SUCCESS
    assert api.writes[0][2] == "maintenance"


def test_protected_branch_not_written(git_repos):
    api = FakeTargetAPI([meta("octocat/a")], protected={("octocat/a", "main")})
    result = execute(git_repos, api, config=multi_config(targets=["octocat/a"]))
    assert result.outcome is Outcome.FAILED and api.writes == []


@pytest.mark.parametrize("data, match", [
    ({"enabled": True, "targets": []}, "targets"),
    ({"targets": ["not-a-repo"]}, "owner/name"),
    ({"targets": ["octocat/a", "OctoCat/A"]}, "duplicates"),
    ({"selection": "first"}, "selection"),
    ({"update_method": "source"}, "update_method"),
    ({"targets": [{"repository": "octocat/a", "alias": "Bad Alias"}]}, "alias"),
    ({"state_path": "../escape.json"}, "relative path"),
])
def test_multi_repository_config_validation(data, match):
    with pytest.raises(ConfigError, match=match):
        parse_config({"multi_repository": data})


def test_controller_cannot_be_a_target(git_repos):
    result = execute(git_repos, api3(), config=multi_config(targets=["octocat/gitstreak"]))
    assert result.outcome is Outcome.FAILED and "controller" in result.message


# -- tokens, opt-in, dry run --------------------------------------------------------


def test_missing_write_token_fails_without_reserving(git_repos):
    api = api3()
    result = execute(git_repos, api, st=settings(write_token=None))
    assert result.outcome is Outcome.FAILED and "GITSTREAK_WRITE_TOKEN" in result.message
    assert api.writes == [] and remote_state(git_repos) is None


def test_write_token_type_mismatch_fails(git_repos):
    result = execute(git_repos, api3(), st=settings(write_token="ghp_classic000000000000000000"))
    assert result.outcome is Outcome.FAILED and "fine_grained_pat" in result.message


def test_manual_dry_run_shows_proposal_without_mutation(git_repos):
    api = api3()
    head = git(git_repos["remote"], "rev-parse", "main")
    result = execute(git_repos, api, st=settings(dry_run=True, trigger="workflow_dispatch"))
    assert result.outcome is Outcome.DRY_RUN
    proposal = result.details["proposed_change"]
    assert proposal["target"] == "octocat/a" and proposal["allowed_files"] == [MFILE]
    assert api.writes == [] and git(git_repos["remote"], "rev-parse", "main") == head
    assert "Allowed file change" in render_summary(result)


def test_scheduled_run_without_opt_in_is_dry_run(git_repos):
    api = api3()
    result = execute(git_repos, api, st=settings(allow=False))
    assert result.outcome is Outcome.DRY_RUN and "not opted in" in result.details["notice"]
    assert api.writes == [] and remote_state(git_repos) is None


# -- activity gates ------------------------------------------------------------------


def test_personal_push_skips_without_reservation(git_repos):
    api = api3()
    result = execute(git_repos, api, client=FakeClient(events=[[push_event("2026-12-14T01:00:00")]]))
    assert result.outcome is Outcome.SKIPPED and api.writes == [] and remote_state(git_repos) is None


def test_inconclusive_and_best_effort_never_write(git_repos):
    api = api3()
    for cfg in (with_monitoring(multi_config(), repository_scan=False),
                with_monitoring(multi_config(), repository_scan=False, policy="best_effort")):
        result = execute(git_repos, api, config=cfg)
        assert result.outcome is Outcome.INCONCLUSIVE
    assert api.writes == []


class PushOnSecondCheck(FakeClient):
    def user_event_pages(self, username, max_pages):
        if self.calls.count("events") >= 1:
            self.events = [[push_event("2026-12-14T15:29:00")]]
        return super().user_event_pages(username, max_pages)


def test_push_during_run_cancels_reserved_write(git_repos):
    api = api3()
    result = execute(git_repos, api, client=PushOnSecondCheck())
    assert result.outcome is Outcome.SKIPPED and "final recheck" in result.message
    assert api.writes == []
    assert remote_state(git_repos)["operations"]["2026-12-14"]["status"] == "skipped"


def test_midnight_before_write_skips(git_repos):
    api = api3()
    times = iter([RUN_TIME.replace(minute=59), RUN_TIME.replace(minute=59), RUN_TIME.replace(minute=59)]
                 + [RUN_TIME + timedelta(minutes=31)] * 10)
    config = multi_config()
    result = run(config, settings(), ActivityChecker(FakeClient(), config),
                 CommitManager(git_repos["work"], config.commit), now=lambda: next(times),
                 execution_id="t", target_api=api)
    assert result.outcome is Outcome.SKIPPED and "midnight" in result.message
    assert api.writes == []


# -- crash recovery, races, ambiguous writes -------------------------------------------


class FailingCompletion(CommitManager):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pushes = 0  # per instance, so tests cannot leak state into each other

    def push(self, branch):
        self.pushes += 1
        if self.pushes == 2:  # 1 = reservation, 2 = completion
            raise PushRejectedError("network went away", "other")
        super().push(branch)


def test_crash_between_target_write_and_completion_recovers(git_repos):
    api = api3()
    config = multi_config()
    first = execute(git_repos, api, commits=FailingCompletion(git_repos["work"], config.commit))
    assert first.outcome is Outcome.FAILED and "could not be recorded" in first.message
    assert len(api.writes) == 1
    assert remote_state(git_repos)["operations"]["2026-12-14"]["status"] == "reserved"

    second = execute(git_repos, api)
    assert second.outcome is Outcome.SUCCESS and "recovered" in second.message
    assert len(api.writes) == 1  # no second write, no second target
    assert remote_state(git_repos)["operations"]["2026-12-14"]["status"] == "completed"


def test_competing_run_reservation_is_honoured(git_repos):
    """Another run reserves target c while this run (which would pick a) is
    preparing; this run must finish c, never a."""
    api = api3()
    config = multi_config()
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    alias_c = config.multi_repository.targets[2].safe_alias

    class Racing(CommitManager):
        raced = False

        def push(self, branch):
            if not Racing.raced:
                Racing.raced = True
                state = {"schema_version": 1, "rotation": {"last_alias": None, "last_maintained": {}},
                         "operations": {"2026-12-14": {"operation_id": operation_id("octocat/gitstreak", date(2026, 12, 14)),
                                                       "target_alias": alias_c, "status": "reserved"}}}
                (other / ".gitstreak").mkdir(exist_ok=True)
                (other / STATE).write_text(json.dumps(state), encoding="utf-8")
                git(other, "add", STATE)
                git(other, "commit", "-m", "competing reservation")
                git(other, "push", "origin", "main")
            super().push(branch)

    result = execute(git_repos, api, commits=Racing(git_repos["work"], config.commit))
    assert result.outcome is Outcome.SUCCESS, result.message
    assert [w[0] for w in api.writes] == ["octocat/c"]


def test_ambiguous_write_is_uncertain_then_reconciled(git_repos):
    api = api3()
    api.fail_next = [AmbiguousWriteError("HTTP 502; outcome unknown", 502)]
    first = execute(git_repos, api)
    assert first.outcome is Outcome.UNCERTAIN and first.exit_code(True) == 3
    assert remote_state(git_repos)["operations"]["2026-12-14"]["status"] == "uncertain"
    second = execute(git_repos, api)
    assert second.outcome is Outcome.SUCCESS
    assert [w[0] for w in api.writes] == ["octocat/a"]  # same target, never a second one


def test_ambiguous_write_that_landed_is_success(git_repos):
    api = api3()
    api.fail_next = ["land_then_ambiguous"]
    result = execute(git_repos, api)
    assert result.outcome is Outcome.SUCCESS and len(api.writes) == 1


def test_concurrent_file_change_retries_once(git_repos):
    api = api3()
    api.fail_next = [GitHubError("sha mismatch", 409)]
    assert execute(git_repos, api).outcome is Outcome.SUCCESS
    assert len(api.writes) == 1


def test_definite_refusal_fails_without_fallback(git_repos):
    api = api3()
    api.fail_next = [GitHubError("Resource not accessible by personal access token", 403)]
    result = execute(git_repos, api)
    assert result.outcome is Outcome.FAILED and api.writes == []
    assert remote_state(git_repos)["operations"]["2026-12-14"]["status"] == "failed"
    retry = execute(git_repos, api)  # rerun retries the SAME reserved target
    assert retry.outcome is Outcome.SUCCESS and [w[0] for w in api.writes] == ["octocat/a"]


def test_reserved_target_removed_from_allowlist_is_not_replaced(git_repos):
    api = api3()
    api.fail_next = [AmbiguousWriteError("timeout", None)]
    execute(git_repos, api)
    result = execute(git_repos, api, config=multi_config(targets=("octocat/b", "octocat/c")))
    assert result.outcome is Outcome.FAILED and "never selects a second target" in result.message
    assert api.writes == []


# -- README managed block -----------------------------------------------------------------


README = f"# Project\r\n\r\nIntro text.\r\n{MARK_START}\r\nold line\r\n{MARK_END}\r\nFooter\r\n"


def test_readme_block_replacement_preserves_everything_else():
    new = replace_managed_block(README, "new line")
    assert new == f"# Project\r\n\r\nIntro text.\r\n{MARK_START}\r\nnew line\r\n{MARK_END}\r\nFooter\r\n"
    validate_change("readme", README, new)


@pytest.mark.parametrize("text", [
    "# No markers\n",
    f"{MARK_START}\n{MARK_START}\n{MARK_END}\n",
    f"{MARK_END}\nx\n{MARK_START}\n",
    f"{MARK_START}\nonly start\n",
])
def test_malformed_readme_markers_refused(text):
    with pytest.raises(MarkerError):
        replace_managed_block(text, "line")


def test_readme_mode_end_to_end_and_malformed_marker_safety(git_repos):
    api = FakeTargetAPI([meta("octocat/a"), meta("octocat/b")],
                        files={("octocat/a", "README.md"): README, ("octocat/b", "README.md"): "# no markers\n"})
    ok = execute(git_repos, api, config=multi_config(targets=["octocat/a"], update_method="readme"))
    assert ok.outcome is Outcome.SUCCESS, ok.message
    text = api.files[("octocat/a", "README.md")]
    assert text.startswith("# Project\r\n\r\nIntro text.\r\n") and text.endswith(f"{MARK_END}\r\nFooter\r\n")
    assert "Automated maintenance by GitStreak (bot) on 2026-12-14" in text

    bad = execute(git_repos, api, config=multi_config(targets=["octocat/b"], update_method="readme"),
                  now=RUN_TIME + timedelta(days=1))
    assert bad.outcome is Outcome.FAILED and "marker" in bad.message
    assert len(api.writes) == 1  # nothing written to b
    assert "2026-12-15" not in remote_state(git_repos)["operations"]  # nothing reserved


# -- privacy --------------------------------------------------------------------------------


def test_private_target_name_never_in_outputs_or_state(git_repos):
    api = FakeTargetAPI([meta("octocat/top-secret", private=True)])
    config = multi_config(targets=["octocat/top-secret"])
    result = execute(git_repos, api, config=config)
    assert result.outcome is Outcome.SUCCESS
    blob = render_summary(result) + json.dumps(result.to_dict()) + json.dumps(remote_state(git_repos))
    assert "top-secret" not in blob
    assert config.multi_repository.targets[0].safe_alias in blob

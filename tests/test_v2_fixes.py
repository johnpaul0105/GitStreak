"""Phase 1 reliability fixes: malformed data, inventory safety, push
de-duplication, redirect security, safe writes, ancestry verification and
the final recheck before a push."""

import json
import urllib.error
from datetime import date

import pytest

from src.activity_checker import ActivityChecker, CheckStatus, PushRecord, merge_pushes
from src.commit_manager import CommitManager
from src.config import RetryConfig, parse_config
from src.github_service import AmbiguousWriteError, GitHubClient, GitHubError, HttpResponse
from src.main import Outcome, run

from conftest import RUN_TIME, FakeClient, activity, clone, git, make_settings, push_event, repo
from test_github_service import TOKEN, FakeTransport, resp

DAY = date(2026, 12, 14)


def check(config, client):
    return ActivityChecker(client, config).check(DAY, RUN_TIME)


# -- malformed data fails closed ----------------------------------------------


@pytest.mark.parametrize("bad", [
    {"type": "PushEvent", "created_at": "not-a-date", "actor": {"login": "octocat"}},
    {"type": "PushEvent", "actor": {"login": "octocat"}},
    "not-an-object",
])
def test_malformed_events_fail_closed(config, bad):
    report = check(config, FakeClient(events=[[bad]]))
    assert report.status is CheckStatus.FAILED
    assert "malformed" in report.reason


def test_push_event_without_payload_fails_closed(config):
    event = push_event("2026-12-14T01:00:00")
    del event["payload"]
    assert check(config, FakeClient(events=[[event]])).status is CheckStatus.FAILED


def test_repository_entry_without_pushed_at_fails_closed(config):
    report = check(config, FakeClient(repos=[[{"full_name": "octocat/app", "private": False}]]))
    assert report.status is CheckStatus.FAILED
    assert "inventory" in report.reason


def test_unsorted_repository_listing_fails_closed(config):
    repos = [[repo("octocat/a", "2026-12-10T00:00:00"), repo("octocat/b", "2026-12-14T05:00:00")]]
    report = check(config, FakeClient(repos=repos))
    assert report.status is CheckStatus.FAILED
    assert "not sorted" in report.reason


def test_never_pushed_repository_is_fine(config):
    report = check(config, FakeClient(repos=[[repo("octocat/empty", None)]]))
    assert report.status is CheckStatus.NO_PUSH_VERIFIED


def test_malformed_activity_timestamp_fails_closed(config):
    bad = activity("2026-12-14T02:00:00")
    bad["timestamp"] = "yesterday"
    client = FakeClient(repos=[[repo("octocat/app", "2026-12-14T02:00:00")]], activity={"octocat/app": [[bad]]})
    assert check(config, client).status is CheckStatus.FAILED


def test_branch_creation_not_counted_by_default(config):
    client = FakeClient(repos=[[repo("octocat/app", "2026-12-14T02:00:00")]],
                        activity={"octocat/app": [[activity("2026-12-14T02:00:00", activity_type="branch_creation")]]})
    assert check(config, client).status is CheckStatus.NO_PUSH_VERIFIED


# -- de-duplication -------------------------------------------------------------


def _push(source, ref, sha="abc", minute=0):
    from datetime import datetime, timezone
    return PushRecord(source, "octocat/app", False, ref, sha, datetime(2026, 12, 14, 1, minute, tzinfo=timezone.utc), "octocat")


def test_same_sha_on_two_refs_is_two_pushes():
    merged = merge_pushes([_push("events_api", "refs/heads/main"), _push("events_api", "refs/heads/release")])
    assert len(merged) == 2


def test_same_push_seen_by_both_sources_counts_once():
    merged = merge_pushes([_push("events_api", "refs/heads/main"), _push("repository_activity", "refs/heads/main", minute=1)])
    assert len(merged) == 1


def test_distinct_pushes_of_same_sha_and_ref_are_kept():
    merged = merge_pushes([_push("repository_activity", "refs/heads/main"),
                           _push("repository_activity", "refs/heads/main", minute=5),
                           _push("events_api", "refs/heads/main")])
    assert len(merged) == 2


# -- redirects and writes ---------------------------------------------------------


def client_with(responses):
    t = FakeTransport(responses)
    return GitHubClient(TOKEN, RetryConfig(max_attempts=2, base_delay_seconds=0), transport=t,
                        sleep=lambda s: None, jitter=lambda d: 0), t


def test_same_host_redirect_is_followed():
    c, t = client_with([resp(301, {}, {"Location": "https://api.github.com/repositories/42"}),
                        resp(body={"full_name": "octocat/renamed"})])
    assert c.get_json("/repos/octocat/old")["full_name"] == "octocat/renamed"
    assert t.calls[1][1] == "https://api.github.com/repositories/42"


@pytest.mark.parametrize("location", ["https://evil.example.com/x", "http://api.github.com/x"])
def test_unsafe_redirect_refused_and_token_not_forwarded(location):
    c, t = client_with([resp(302, {}, {"Location": location})])
    with pytest.raises(GitHubError):
        c.get_json("/user")
    assert len(t.calls) == 1


def test_redirect_loop_is_bounded():
    loop = resp(307, {}, {"Location": "https://api.github.com/user"})
    c, t = client_with([loop] * 10)
    with pytest.raises(GitHubError, match="Unfollowable redirect"):
        c.get_json("/user")
    assert len(t.calls) == 4


class BodyTransport(FakeTransport):
    def __call__(self, method, url, headers, timeout, body=None):
        self.calls.append((method, url, dict(headers), body))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.parametrize("response", [resp(502), urllib.error.URLError("reset")])
def test_write_with_unknown_outcome_is_ambiguous_and_not_retried(response):
    t = BodyTransport([response, resp(200)])
    c = GitHubClient(TOKEN, RetryConfig(), transport=t, sleep=lambda s: None)
    with pytest.raises(AmbiguousWriteError):
        c.write("PUT", "/repos/o/r/contents/x", {"message": "m"})
    assert len(t.calls) == 1


def test_write_refusal_carries_status():
    t = BodyTransport([resp(409, {"message": "sha does not match"})])
    c = GitHubClient(TOKEN, RetryConfig(), transport=t)
    with pytest.raises(GitHubError) as info:
        c.write("PUT", "/repos/o/r/contents/x", {"message": "m"})
    assert info.value.status == 409 and not isinstance(info.value, AmbiguousWriteError)
    assert json.loads(t.calls[0][3])["message"] == "m"


# -- ancestry verification and final recheck -----------------------------------------


def test_verify_push_accepts_commit_that_was_built_upon(git_repos):
    cm = CommitManager(git_repos["work"], parse_config({}).commit)
    cm.sync("main")
    commit = cm.create_commit(DAY, {}, "chore: x [2026-12-14]", "body")
    cm.push("main")
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    (other / "later.txt").write_text("x\n", encoding="utf-8")
    git(other, "add", "later.txt")
    git(other, "commit", "-m", "later work")
    git(other, "push", "origin", "main")
    assert cm.verify_push("main", commit.sha)


class PushAppearsOnRecheck(FakeClient):
    def user_event_pages(self, username, max_pages):
        n = self.calls.count("events")
        if n >= 1:  # second check: the user just pushed
            self.events = [[push_event("2026-12-14T15:29:00")]]
        return super().user_event_pages(username, max_pages)


def test_single_repo_recheck_skips_when_push_appears(git_repos):
    config = parse_config({})
    result = run(config, make_settings(), ActivityChecker(PushAppearsOnRecheck(), config),
                 CommitManager(git_repos["work"], config.commit), now=lambda: RUN_TIME, execution_id="t")
    assert result.outcome is Outcome.SKIPPED
    assert "final recheck" in result.message
    assert git(git_repos["remote"], "log", "-1", "--format=%s") == "initial commit"

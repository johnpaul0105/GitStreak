from datetime import date

from src.activity_checker import ActivityChecker, CheckStatus
from src.github_service import AccessDeniedError, AuthenticationError, TransientError

from conftest import RUN_TIME, USER, FakeClient, activity, push_event, repo, with_monitoring

DAY = date(2026, 12, 14)  # Manila day = 2026-12-13T16:00Z .. 2026-12-14T16:00Z


def check(config, client):
    return ActivityChecker(client, config).check(DAY, RUN_TIME)


def test_personal_push_detected_today(config):
    client = FakeClient(events=[[push_event("2026-12-14T01:00:00")]])  # 09:00 Manila
    report = check(config, client)
    assert report.status is CheckStatus.PUSH_DETECTED
    assert report.personal_push_count == 1


def test_no_push_verified_when_scan_complete(config):
    client = FakeClient(
        events=[[push_event("2026-12-10T01:00:00")]],
        repos=[[repo("octocat/app", "2026-12-10T01:00:00")]],
    )
    report = check(config, client)
    assert report.status is CheckStatus.NO_PUSH_VERIFIED
    assert report.personal_push_count == 0
    assert report.sources["repository_scan"].complete


def test_events_only_is_inconclusive_under_conservative_policy(config):
    cfg = with_monitoring(config, repository_scan=False)
    report = check(cfg, FakeClient(events=[[]]))
    assert report.status is CheckStatus.INCONCLUSIVE
    assert "latency" in report.reason


def test_events_only_best_effort_policy_allows_negative(config):
    cfg = with_monitoring(config, repository_scan=False, policy="best_effort")
    report = check(cfg, FakeClient(events=[[]]))
    assert report.status is CheckStatus.NO_PUSH_BEST_EFFORT


def test_previous_day_push_not_counted(config):
    # 23:59 Manila on the 13th
    client = FakeClient(events=[[push_event("2026-12-13T15:59:00")]],
                        repos=[[repo("octocat/app", "2026-12-13T15:59:00")]])
    report = check(config, client)
    assert report.status is CheckStatus.NO_PUSH_VERIFIED


def test_push_just_after_local_midnight_counts(config):
    client = FakeClient(events=[[push_event("2026-12-13T16:00:30")]])  # 00:00:30 Manila
    assert check(config, client).status is CheckStatus.PUSH_DETECTED


def test_multiple_pushes_deduplicated_across_sources(config):
    client = FakeClient(
        events=[[push_event("2026-12-14T05:00:00", head="h2"), push_event("2026-12-14T01:00:00", head="h1")]],
        repos=[[repo("octocat/app", "2026-12-14T05:00:00"), repo("octocat/lib", "2026-12-14T03:00:00"),
                repo("octocat/old", "2026-11-01T00:00:00")]],
        activity={
            "octocat/app": [[activity("2026-12-14T05:00:00", after="h2"), activity("2026-12-14T01:00:00", after="h1")]],
            "octocat/lib": [[activity("2026-12-14T03:00:00", after="h3")]],
        },
    )
    report = check(config, client)
    assert report.status is CheckStatus.PUSH_DETECTED
    assert report.personal_push_count == 3  # h1, h2 seen twice, h3 once
    assert "activity:octocat/old:day" not in client.calls  # older repos never queried


def test_private_repository_push_detected_and_name_redacted(config):
    client = FakeClient(
        events=[[]],  # not yet visible in the Events API (latency)
        repos=[[repo("octocat/secret-project", "2026-12-14T10:00:00", private=True)]],
        activity={"octocat/secret-project": [[activity("2026-12-14T10:00:00")]]},
    )
    report = check(config, client)
    assert report.status is CheckStatus.PUSH_DETECTED
    data = report.to_dict()
    assert "secret-project" not in str(data)
    assert data["pushes"][0]["repository"] == "<private repository>"


def test_bot_and_other_user_activity_ignored(config):
    client = FakeClient(
        events=[[push_event("2026-12-14T02:00:00", actor="dependabot[bot]"),
                 push_event("2026-12-14T03:00:00", actor="someone-else")]],
        repos=[[repo("octocat/app", "2026-12-14T04:00:00")]],
        activity={"octocat/app": [[activity("2026-12-14T04:00:00", actor="github-actions[bot]"),
                                   activity("2026-12-14T03:30:00", actor="someone-else")]]},
    )
    report = check(config, client)
    assert report.status is CheckStatus.NO_PUSH_VERIFIED
    assert report.sources["events_api"].stats["ignored_bot_or_other_actor"] == 2


def test_non_push_events_ignored(config):
    client = FakeClient(events=[[push_event("2026-12-14T02:00:00", event_type="WatchEvent")]])
    assert check(config, client).status is CheckStatus.NO_PUSH_VERIFIED


def test_excluded_repository_ignored(config):
    cfg = with_monitoring(config, excluded_repositories=("octocat/app",))
    client = FakeClient(events=[[push_event("2026-12-14T02:00:00")]],
                        repos=[[repo("octocat/app", "2026-12-14T02:00:00")]])
    report = check(cfg, client)
    assert report.status is CheckStatus.NO_PUSH_VERIFIED
    assert not any(c.startswith("activity:") for c in client.calls)


def test_inaccessible_repo_makes_result_inconclusive(config):
    client = FakeClient(
        repos=[[repo("octocat/app", "2026-12-14T02:00:00", private=True)]],
        activity={"octocat/app": AccessDeniedError("HTTP 403", 403)},
    )
    report = check(config, client)
    assert report.status is CheckStatus.INCONCLUSIVE
    assert "Contents: read-only" in report.reason


def test_api_failure_without_evidence_fails(config):
    client = FakeClient(events=TransientError("HTTP 503 after 4 attempts", 503))
    report = check(config, client)
    assert report.status is CheckStatus.FAILED
    assert "503" in report.reason


def test_api_failure_mid_pagination_fails(config):
    client = FakeClient(events=[[push_event("2026-12-14T15:00:00", actor="x")] * 100, TransientError("boom")])
    assert check(config, client).status is CheckStatus.FAILED


def test_repo_scan_failure_fails_even_if_events_empty(config):
    client = FakeClient(events=[[]], repos=TransientError("network down"))
    assert check(config, client).status is CheckStatus.FAILED


def test_positive_evidence_wins_over_partial_failure(config):
    client = FakeClient(events=TransientError("events down"),
                        repos=[[repo("octocat/app", "2026-12-14T02:00:00")]],
                        activity={"octocat/app": [[activity("2026-12-14T02:00:00")]]})
    assert check(config, client).status is CheckStatus.PUSH_DETECTED


def test_invalid_token_fails(config):
    client = FakeClient(user_error=AuthenticationError("GitHub rejected the read token (401)", 401))
    report = check(config, client)
    assert report.status is CheckStatus.FAILED
    assert "Authentication failed" in report.reason
    assert client.calls == ["user"]


def test_truncated_event_timeline_noted(config):
    cfg = with_monitoring(config, repository_scan=False, policy="best_effort")
    page = [push_event("2026-12-14T10:00:00", actor="bot[bot]")] * 100
    client = FakeClient(events=[page, page, page, page])
    report = check(cfg, client)
    assert not report.sources["events_api"].complete
    assert any("truncated" in n for n in report.sources["events_api"].notes)


def test_username_match_is_case_insensitive(config):
    client = FakeClient(login="OctoCat", events=[[push_event("2026-12-14T01:00:00", actor="octocat")]])
    assert check(config, client).status is CheckStatus.PUSH_DETECTED


def test_push_time_uses_event_timestamp_not_commit_date(config):
    # The event was created today even though nothing in it says when the
    # commits were authored; an old repo pushed_at must not hide it.
    client = FakeClient(events=[[push_event("2026-12-14T12:00:00")]],
                        repos=[[repo("octocat/app", "2026-12-01T00:00:00")]])
    report = check(config, client)
    assert report.status is CheckStatus.PUSH_DETECTED
    assert report.pushes[0].pushed_at.isoformat().startswith("2026-12-14T12:00")

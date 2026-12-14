import json
import logging
import urllib.error

import pytest

from src.config import RetryConfig
from src.github_service import (
    AccessDeniedError,
    AuthenticationError,
    GitHubClient,
    GitHubError,
    HttpResponse,
    RateLimitError,
    TransientError,
    parse_link_header,
)
from src.logger import RedactingFilter, register_secret

TOKEN = "github_pat_SECRETVALUE1234567890abcdef"
RETRY = RetryConfig(max_attempts=4, base_delay_seconds=1, max_delay_seconds=30)


def resp(status=200, body=None, headers=None):
    return HttpResponse(status, {k.lower(): v for k, v in (headers or {}).items()},
                        json.dumps(body if body is not None else {}).encode())


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, timeout):
        self.calls.append((method, url, dict(headers)))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def client(responses, clock=lambda: 1000.0):
    transport = FakeTransport(responses)
    sleeps = []
    c = GitHubClient(TOKEN, RETRY, transport=transport, sleep=sleeps.append, clock=clock, jitter=lambda d: 0)
    return c, transport, sleeps


def test_sends_auth_and_version_headers():
    c, t, _ = client([resp(body={"login": "octocat"})])
    assert c.get_authenticated_user()["login"] == "octocat"
    _, url, headers = t.calls[0]
    assert url == "https://api.github.com/user"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"


def test_retries_server_errors_with_exponential_backoff():
    c, t, sleeps = client([resp(502), resp(503), resp(body={"login": "x"})])
    assert c.get_authenticated_user()["login"] == "x"
    assert sleeps == [1, 2]


def test_server_error_persisting_raises_transient():
    c, _, sleeps = client([resp(500)] * 4)
    with pytest.raises(TransientError):
        c.get_json("/user")
    assert sleeps == [1, 2, 4]


def test_network_failure_retried_then_raised():
    err = urllib.error.URLError("connection refused")
    c, _, sleeps = client([err, err, err, err])
    with pytest.raises(TransientError, match="unreachable"):
        c.get_json("/user")
    assert len(sleeps) == 3


def test_invalid_token_not_retried():
    c, t, sleeps = client([resp(401, {"message": "Bad credentials"})])
    with pytest.raises(AuthenticationError):
        c.get_json("/user")
    assert len(t.calls) == 1 and sleeps == []


def test_primary_rate_limit_waits_for_reset_when_short():
    limited = resp(403, {"message": "API rate limit exceeded"},
                   {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1010"})
    c, _, sleeps = client([limited, resp(body={"login": "x"})], clock=lambda: 1000.0)
    c.get_json("/user")
    assert sleeps == [11.0]


def test_primary_rate_limit_too_long_raises():
    limited = resp(403, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "5000"})
    c, _, _ = client([limited], clock=lambda: 1000.0)
    with pytest.raises(RateLimitError):
        c.get_json("/user")


def test_secondary_rate_limit_honours_retry_after():
    c, _, sleeps = client([resp(429, {}, {"Retry-After": "7"}), resp(body={"login": "x"})])
    c.get_json("/user")
    assert sleeps == [7.0]


def test_forbidden_without_rate_limit_is_access_denied():
    c, _, _ = client([resp(403, {"message": "Resource not accessible by personal access token"})])
    with pytest.raises(AccessDeniedError):
        c.get_json("/repos/o/r/activity")


def test_not_found_is_access_denied():
    c, _, _ = client([resp(404, {"message": "Not Found"})])
    with pytest.raises(AccessDeniedError):
        c.get_json("/repos/o/r/activity")


def test_pagination_follows_next_link():
    link = '<https://api.github.com/user/repos?page=2>; rel="next", <https://api.github.com/user/repos?page=2>; rel="last"'
    c, t, _ = client([resp(body=[{"a": 1}], headers={"Link": link}), resp(body=[{"a": 2}])])
    pages = list(c.user_repo_pages(max_pages=5))
    assert [p.items for p in pages] == [[{"a": 1}], [{"a": 2}]]
    assert pages[0].has_next and not pages[1].has_next
    assert "sort=pushed" in t.calls[0][1] and t.calls[1][1].endswith("page=2")


def test_pagination_respects_max_pages():
    link = '<https://api.github.com/x?page=2>; rel="next"'
    c, t, _ = client([resp(body=[1], headers={"Link": link})] * 3)
    pages = list(c.pages("/x", {}, max_pages=2))
    assert len(pages) == 2 and pages[-1].has_next


def test_refuses_to_follow_link_to_other_host():
    link = '<https://evil.example.com/steal?page=2>; rel="next"'
    c, t, _ = client([resp(body=[1], headers={"Link": link})])
    with pytest.raises(GitHubError, match="unexpected host"):
        list(c.pages("/x", {}, max_pages=3))
    assert len(t.calls) == 1


def test_parse_link_header():
    assert parse_link_header('<https://a/1>; rel="next", <https://a/9>; rel="last"') == {
        "next": "https://a/1", "last": "https://a/9"}
    assert parse_link_header(None) == {}


def test_token_never_appears_in_errors_or_logs(caplog):
    register_secret(TOKEN)
    err = GitHubError(f"failure with Authorization: Bearer {TOKEN}")
    assert TOKEN not in str(err)

    record = logging.LogRecord("gitstreak", logging.ERROR, __file__, 1, "token=%s", (TOKEN,), None)
    RedactingFilter().filter(record)
    assert TOKEN not in record.getMessage()

    record2 = logging.LogRecord("gitstreak", logging.ERROR, __file__, 1, "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 leaked", (), None)
    RedactingFilter().filter(record2)
    assert "ghp_" not in record2.getMessage()

"""Minimal GitHub REST API client (standard library only).

Responsibilities:

* authenticated GET requests with the *read-only* token;
* retries with exponential backoff and jitter for network errors, 5xx
  responses and rate limits (honouring ``Retry-After`` and
  ``X-RateLimit-Reset`` when the wait is acceptable);
* pagination through ``Link: <...>; rel="next"`` headers, refusing to follow a
  link to any host other than the configured API host (so the token is never
  sent elsewhere);
* typed exceptions so callers can tell an invalid token from an outage from a
  repository the token simply cannot see.

The transport is injectable so tests never touch the network.
"""

from __future__ import annotations

import http.client
import json
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional

from .config import RetryConfig
from .logger import get_logger, redact

API_VERSION = "2022-11-28"
USER_AGENT = "GitStreak/1.0"


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class GitHubError(Exception):
    """Base class. ``status`` is the HTTP status when one was received."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(redact(message))
        self.status = status


class AuthenticationError(GitHubError):
    """401: token missing, invalid, expired or revoked."""


class AccessDeniedError(GitHubError):
    """403 (not rate limiting) or 404: the token cannot see this resource."""


class RateLimitError(GitHubError):
    """Rate limited and the reset is too far away to wait for."""


class TransientError(GitHubError):
    """Network failure or 5xx that persisted through every retry."""


class AmbiguousWriteError(GitHubError):
    """A write request may or may not have been applied (timeout, network
    error or 5xx). Never retried blindly: the caller must reconcile."""


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str]  # lower-cased keys
    body: bytes

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


Transport = Callable[..., HttpResponse]  # (method, url, headers, timeout[, body])

NETWORK_ERRORS = (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would follow redirects to ANY host and copy the Authorization
    header along. Redirects are returned to the client instead, which only
    follows them to the configured API host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
REDIRECT_CODES = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 3


def urllib_transport(
    method: str, url: str, headers: Mapping[str, str], timeout: float, body: Optional[bytes] = None
) -> HttpResponse:
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with _OPENER.open(request, timeout=timeout) as response:  # noqa: S310 (https only)
            return HttpResponse(
                response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
            )
    except urllib.error.HTTPError as exc:  # non-2xx still carries a useful response
        body = exc.read() if exc.fp else b""
        return HttpResponse(exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body)


_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="([^"]+)"')


def parse_link_header(value: Optional[str]) -> Dict[str, str]:
    if not value:
        return {}
    return {rel: url for url, rel in _LINK_RE.findall(value)}


@dataclass
class Page:
    items: List[Any]
    has_next: bool


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class GitHubClient:
    def __init__(
        self,
        token: str,
        retry: RetryConfig,
        api_url: str = "https://api.github.com",
        transport: Optional[Transport] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        jitter: Callable[[float], float] = lambda d: random.uniform(0, d * 0.25),
    ):
        if not token:
            raise AuthenticationError("No GitHub token provided")
        self._token = token
        self._retry = retry
        self._api_url = api_url.rstrip("/")
        self._api_host = urllib.parse.urlsplit(self._api_url).netloc
        self._transport = transport or urllib_transport
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter
        self._log = get_logger("github")
        self.request_count = 0

    # -- low level ---------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        }

    def _url(self, path_or_url: str, params: Optional[Mapping[str, Any]] = None) -> str:
        if "://" in path_or_url:
            url = path_or_url
            if not url.startswith("https://"):
                raise GitHubError(f"Refusing non-HTTPS URL: {url.split('?')[0]}")
        else:
            url = f"{self._api_url}/{path_or_url.lstrip('/')}"
        if urllib.parse.urlsplit(url).netloc != self._api_host:
            raise GitHubError(f"Refusing to send credentials to unexpected host in URL: {url}")
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(params)}"
        return url

    def _backoff(self, attempt: int) -> float:
        base = self._retry.base_delay_seconds * (2 ** (attempt - 1))
        delay = min(self._retry.max_delay_seconds, base)
        return delay + self._jitter(delay)

    def _rate_limit_wait(self, response: HttpResponse) -> Optional[float]:
        """Seconds to wait if this response is a rate-limit response, else None."""
        headers = response.headers
        if response.status not in (403, 429):
            return None
        retry_after = headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                return self._retry.max_delay_seconds
        if headers.get("x-ratelimit-remaining") == "0":
            try:
                reset = float(headers.get("x-ratelimit-reset", "0"))
            except ValueError:
                reset = 0.0
            return max(0.0, reset - self._clock()) + 1.0
        if response.status == 429:
            return -1.0  # rate limited without guidance: use normal backoff
        body = response.body.decode("utf-8", "replace").lower()
        if "rate limit" in body:
            return -1.0
        return None

    def _redirect_target(self, response: HttpResponse, url: str, hops: int) -> str:
        location = response.headers.get("location")
        if not location or hops >= MAX_REDIRECTS:
            raise GitHubError(f"Unfollowable redirect (HTTP {response.status}) from {url.split('?')[0]}", response.status)
        target = urllib.parse.urljoin(url, location)
        self._url(target)  # raises unless https and the configured API host
        return target

    def request(self, path_or_url: str, params: Optional[Mapping[str, Any]] = None, _hops: int = 0) -> HttpResponse:
        url = self._url(path_or_url, params)
        display = url.split("?")[0]
        attempts = self._retry.max_attempts
        last_error = ""
        for attempt in range(1, attempts + 1):
            self.request_count += 1
            try:
                response = self._transport("GET", url, self._headers(), self._retry.request_timeout_seconds)
            except NETWORK_ERRORS as exc:
                last_error = f"network error: {exc.__class__.__name__}: {exc}"
                self._log.warning("GET %s failed (%s), attempt %d/%d", display, last_error, attempt, attempts)
                if attempt < attempts:
                    self._sleep(self._backoff(attempt))
                    continue
                raise TransientError(f"GitHub API unreachable after {attempts} attempts ({last_error})") from exc

            status = response.status
            if 200 <= status < 300:
                return response
            if status in REDIRECT_CODES:
                return self.request(self._redirect_target(response, url, _hops), None, _hops + 1)
            if status == 401:
                raise AuthenticationError(
                    "GitHub rejected the token (401). It is invalid, expired or revoked.", status
                )

            wait = self._rate_limit_wait(response)
            if wait is not None:
                if wait < 0:
                    wait = self._backoff(attempt)
                if wait > self._retry.max_delay_seconds:
                    raise RateLimitError(
                        f"GitHub API rate limit reached; reset in {int(wait)}s which exceeds the "
                        f"{int(self._retry.max_delay_seconds)}s limit", status
                    )
                last_error = f"rate limited (HTTP {status})"
                self._log.warning("GET %s rate limited, waiting %.0fs (attempt %d/%d)", display, wait, attempt, attempts)
                if attempt < attempts:
                    self._sleep(wait)
                    continue
                raise RateLimitError(f"GitHub API still rate limited after {attempts} attempts", status)

            if status in (403, 404):
                raise AccessDeniedError(f"HTTP {status} for {display}: resource not accessible with this token", status)

            if status >= 500 or status in (408,):
                last_error = f"HTTP {status}"
                self._log.warning("GET %s returned HTTP %d, attempt %d/%d", display, status, attempt, attempts)
                if attempt < attempts:
                    self._sleep(self._backoff(attempt))
                    continue
                raise TransientError(f"GitHub API error HTTP {status} after {attempts} attempts", status)

            raise GitHubError(f"Unexpected HTTP {status} for {display}", status)
        raise TransientError(f"GitHub request failed ({last_error})")  # pragma: no cover

    def write(self, method: str, path: str, payload: Mapping[str, Any]) -> HttpResponse:
        """Send a single non-idempotent request. No automatic retry, no
        redirect following. Raises AmbiguousWriteError when the outcome is
        unknown and GitHubError (with status) when GitHub definitely refused."""
        url = self._url(path)
        display = url.split("?")[0]
        headers = dict(self._headers(), **{"Content-Type": "application/json"})
        body = json.dumps(payload).encode("utf-8")
        self.request_count += 1
        try:
            response = self._transport(method, url, headers, self._retry.request_timeout_seconds, body)
        except NETWORK_ERRORS as exc:
            raise AmbiguousWriteError(f"{method} {display}: no response ({exc.__class__.__name__}); outcome unknown") from exc
        status = response.status
        if 200 <= status < 300:
            return response
        if status == 401:
            raise AuthenticationError("GitHub rejected the write token (401).", status)
        if status >= 500 or status == 408:
            raise AmbiguousWriteError(f"{method} {display}: HTTP {status}; outcome unknown", status)
        message = ""
        try:
            message = str((response.json() or {}).get("message", ""))[:200]
        except (ValueError, AttributeError, UnicodeDecodeError):
            pass
        raise GitHubError(f"{method} {display} refused with HTTP {status}: {message}", status)

    def get_json(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        response = self.request(path, params)
        try:
            return response.json()
        except (ValueError, UnicodeDecodeError) as exc:
            raise TransientError(f"GitHub returned invalid JSON for {path}") from exc

    def pages(self, path: str, params: Mapping[str, Any], max_pages: int) -> Iterator[Page]:
        """Yield up to ``max_pages`` pages, following ``rel="next"`` links."""
        url: Optional[str] = path
        query: Optional[Mapping[str, Any]] = params
        for _ in range(max_pages):
            assert url is not None
            response = self.request(url, query)
            try:
                items = response.json()
            except (ValueError, UnicodeDecodeError) as exc:
                raise TransientError(f"GitHub returned invalid JSON for {path}") from exc
            if not isinstance(items, list):
                raise GitHubError(f"Expected a list from {path}")
            next_url = parse_link_header(response.headers.get("link")).get("next")
            yield Page(items, has_next=next_url is not None)
            if not next_url:
                return
            url, query = next_url, None  # the next link already carries the query

    # -- endpoints ---------------------------------------------------------

    def get_authenticated_user(self) -> Dict[str, Any]:
        data = self.get_json("/user")
        if not isinstance(data, dict) or not data.get("login"):
            raise GitHubError("GET /user did not return a login")
        return data

    def user_event_pages(self, username: str, max_pages: int) -> Iterator[Page]:
        """``GET /users/{username}/events`` (includes private events when the
        token belongs to that user and has the Events read permission)."""
        return self.pages(f"/users/{urllib.parse.quote(username)}/events", {"per_page": 100}, max_pages)

    def user_repo_pages(self, max_pages: int) -> Iterator[Page]:
        """``GET /user/repos`` sorted by most recent push."""
        params = {
            "affiliation": "owner,collaborator,organization_member",
            "sort": "pushed",
            "direction": "desc",
            "per_page": 100,
        }
        return self.pages("/user/repos", params, max_pages)

    def repo_activity_pages(self, full_name: str, actor: str, time_period: str, max_pages: int) -> Iterator[Page]:
        """``GET /repos/{owner}/{repo}/activity`` filtered to one actor."""
        owner, _, name = full_name.partition("/")
        path = f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}/activity"
        params = {"actor": actor, "time_period": time_period, "direction": "desc", "per_page": 100}
        return self.pages(path, params, max_pages)

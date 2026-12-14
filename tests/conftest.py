"""Shared fixtures. No test touches the network or a real GitHub repository:
the GitHub API is replaced by ``FakeClient`` and Git remotes are local bare
repositories in temporary directories."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import Config, MonitoringConfig, RuntimeSettings, parse_config  # noqa: E402
from src.github_service import Page  # noqa: E402

USER = "octocat"
# 2026-12-14 23:30 in Manila == 15:30 UTC
RUN_TIME = datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc)
TODAY_ISO = "2026-12-14"


def utc(text: str) -> str:
    """Shorthand for GitHub-style timestamps."""
    return text if text.endswith("Z") else text + "Z"


def push_event(created_at: str, repo: str = "octocat/app", actor: str = USER, head: str = "a1",
               public: bool = True, event_type: str = "PushEvent") -> Dict[str, Any]:
    return {
        "id": f"{repo}-{created_at}-{head}",
        "type": event_type,
        "actor": {"login": actor},
        "repo": {"name": repo},
        "public": public,
        "created_at": utc(created_at),
        "payload": {"repository_id": 1, "push_id": 99, "ref": "refs/heads/main", "head": head, "before": "0"},
    }


def repo(full_name: str, pushed_at: Optional[str], private: bool = False) -> Dict[str, Any]:
    return {"full_name": full_name, "private": private, "pushed_at": utc(pushed_at) if pushed_at else None}


def activity(timestamp: str, actor: str = USER, after: str = "a1", activity_type: str = "push") -> Dict[str, Any]:
    return {
        "id": 1, "before": "0", "after": after, "ref": "refs/heads/main",
        "timestamp": utc(timestamp), "activity_type": activity_type, "actor": {"login": actor},
    }


class FakeClient:
    """Stands in for GitHubClient. Pages are lists of item lists; any value
    may be an Exception instance, which is raised when reached."""

    def __init__(self, login: str = USER, events: Optional[List[Any]] = None, repos: Optional[List[Any]] = None,
                 activity: Optional[Dict[str, Any]] = None, user_error: Optional[Exception] = None):
        self.login = login
        self.events = events if events is not None else [[]]
        self.repos = repos if repos is not None else [[]]
        self.activity = activity or {}
        self.user_error = user_error
        self.calls: List[str] = []

    @staticmethod
    def _pages(pages: Any, max_pages: int):
        if isinstance(pages, Exception):
            raise pages
        for i, items in enumerate(pages[:max_pages]):
            if isinstance(items, Exception):
                raise items
            yield Page(list(items), has_next=i < len(pages) - 1)

    def get_authenticated_user(self):
        self.calls.append("user")
        if self.user_error:
            raise self.user_error
        return {"login": self.login}

    def user_event_pages(self, username, max_pages):
        self.calls.append("events")
        return self._pages(self.events, max_pages)

    def user_repo_pages(self, max_pages):
        self.calls.append("repos")
        return self._pages(self.repos, max_pages)

    def repo_activity_pages(self, full_name, actor, time_period, max_pages):
        self.calls.append(f"activity:{full_name}:{time_period}")
        return self._pages(self.activity.get(full_name, [[]]), max_pages)


@pytest.fixture
def config() -> Config:
    return parse_config({})


def with_monitoring(config: Config, **changes) -> Config:
    return replace(config, monitoring=replace(config.monitoring, **changes))


def make_settings(dry_run: bool = False, trigger: str = "schedule") -> RuntimeSettings:
    return RuntimeSettings(
        read_token="github_pat_TESTTOKEN0000000000000000",
        dry_run=dry_run, trigger=trigger, run_id="123", run_attempt="1",
        repository="octocat/gitstreak", step_summary_path=None, in_github_actions=trigger != "local",
    )


# --------------------------------------------------------------------------
# Git fixtures (local only)
# --------------------------------------------------------------------------

GIT = shutil.which("git")
requires_git = pytest.mark.skipif(GIT is None, reason="git is not installed")

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test User", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(GIT_ENV)
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


@pytest.fixture
def git_repos(tmp_path: Path, monkeypatch):
    """A bare 'remote' plus a working clone with one commit on main."""
    if GIT is None:
        pytest.skip("git is not installed")
    # Isolate from the developer's global git config (signing, hooks, etc.).
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))

    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    work = tmp_path / "work"
    git(tmp_path, "clone", str(remote), str(work))
    git(work, "checkout", "-B", "main")
    (work / "README.md").write_text("GitStreak test repo\n", encoding="utf-8")
    git(work, "add", "README.md")
    git(work, "commit", "-m", "initial commit")
    git(work, "push", "-u", "origin", "main")
    return {"remote": remote, "work": work, "tmp": tmp_path}


def clone(remote: Path, dest: Path) -> Path:
    git(dest.parent, "clone", str(remote), str(dest))
    return dest

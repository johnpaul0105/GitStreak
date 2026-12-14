"""Git operations for the daily maintenance record.

Safety rules enforced here:

* only one new file is ever written (``<record_directory>/<YYYY>/<YYYY-MM-DD>.json``),
  created with exclusive mode so an existing file is never overwritten;
* the commit contains that path only (``git commit --only``);
* the local branch must equal or fast-forward to the remote branch - local
  unpushed commits or tracked changes stop the run rather than being pushed;
* pushes never use ``--force``; a rejected push is classified
  (non-fast-forward, protected branch, authentication) and reported;
* a push is only considered successful once ``git ls-remote`` shows the
  remote branch at the new commit.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from .config import CommitConfig
from .logger import get_logger, redact


class GitError(Exception):
    def __init__(self, message: str):
        super().__init__(redact(message))


class PushRejectedError(GitError):
    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason  # non_fast_forward | protected_branch | authentication | other


def classify_push_failure(stderr: str) -> str:
    text = stderr.lower()
    if "protected branch" in text or "gh006" in text or "gh013" in text or "pre-receive hook declined" in text:
        return "protected_branch"
    if (
        "non-fast-forward" in text
        or "fetch first" in text
        or "[rejected]" in text
        or "stale info" in text
        or "cannot lock ref" in text
    ):
        return "non_fast_forward"
    if (
        "authentication failed" in text
        or "permission to" in text and "denied" in text
        or "could not read username" in text
        or "403" in text
        or "write access to repository not granted" in text
    ):
        return "authentication"
    return "other"


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass
class CommitResult:
    sha: str
    record_path: str
    message: str


class CommitManager:
    def __init__(self, repo_path: Path, config: CommitConfig, runner: Runner = subprocess.run):
        self.repo_path = Path(repo_path).resolve()
        self.config = config
        self._run = runner
        self._log = get_logger("git")
        self.remote = config.remote

    # -- plumbing ----------------------------------------------------------

    def _git(self, *args: str, check: bool = True, env: Optional[Mapping[str, str]] = None) -> "subprocess.CompletedProcess[str]":
        full_env = dict(os.environ)
        full_env["GIT_TERMINAL_PROMPT"] = "0"  # never hang waiting for credentials
        full_env["LC_ALL"] = "C"  # stable, English error messages for classification
        if env:
            full_env.update(env)
        proc = self._run(
            ["git", *args],
            cwd=str(self.repo_path),
            capture_output=True,
            text=True,
            env=full_env,
            check=False,
        )
        if check and proc.returncode != 0:
            raise GitError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()}")
        return proc

    def _remote_ref(self, branch: str) -> str:
        return f"refs/remotes/{self.remote}/{branch}"

    # -- repository state --------------------------------------------------

    def ensure_repository(self) -> None:
        proc = self._git("rev-parse", "--is-inside-work-tree", check=False)
        if proc.returncode != 0 or proc.stdout.strip() != "true":
            raise GitError(f"{self.repo_path} is not a Git working tree")
        remotes = self._git("remote").stdout.split()
        if self.remote not in remotes:
            raise GitError(f"Git remote '{self.remote}' is not configured")

    def resolve_branch(self) -> str:
        if self.config.branch:
            return self.config.branch
        name = self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not name or name == "HEAD":
            raise GitError("HEAD is detached; set commit.branch in config.json")
        return name

    def sync(self, branch: str, allow_fast_forward: bool = True) -> None:
        """Fetch the remote branch and make sure local HEAD matches it.

        With ``allow_fast_forward=False`` (dry runs) a local branch that is
        merely behind is left untouched; only the remote-tracking ref moves.
        """
        self.ensure_repository()
        current = self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if current != branch:
            raise GitError(f"Checked-out branch is '{current}' but the target branch is '{branch}'")

        fetch = self._git("fetch", "--no-tags", "--prune", self.remote, f"+refs/heads/{branch}:{self._remote_ref(branch)}", check=False)
        if fetch.returncode != 0:
            raise GitError(f"git fetch failed: {fetch.stderr.strip()}")

        dirty = self._git("status", "--porcelain", "--untracked-files=no").stdout.strip()
        if dirty:
            raise GitError("Tracked files have uncommitted changes; refusing to commit on top of them")

        head = self._git("rev-parse", "HEAD").stdout.strip()
        remote_head = self._git("rev-parse", self._remote_ref(branch)).stdout.strip()
        if head == remote_head:
            return
        if self._is_ancestor(head, remote_head):
            if not allow_fast_forward:
                self._log.info("Local %s is behind %s/%s (not updated in dry run)", branch, self.remote, branch)
                return
            self._log.info("Fast-forwarding local %s to %s", branch, remote_head[:10])
            self._git("merge", "--ff-only", "--quiet", self._remote_ref(branch))
            return
        raise GitError(
            f"Local branch '{branch}' has commits that are not on {self.remote}/{branch}; "
            "refusing to push them. Push or reset them manually first."
        )

    def _is_ancestor(self, a: str, b: str) -> bool:
        return self._git("merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    # -- idempotency -------------------------------------------------------

    def record_relpath(self, day: date) -> str:
        return f"{self.config.record_directory}/{day.year:04d}/{day.isoformat()}.json"

    def automation_exists(self, day: date, branch: str, message: str) -> bool:
        """True if today's record or commit is already on the remote branch."""
        ref = self._remote_ref(branch)
        if self._git("cat-file", "-e", f"{ref}:{self.record_relpath(day)}", check=False).returncode == 0:
            return True
        log = self._git(
            "log", ref, "--since=40 days ago", "--fixed-strings", f"--grep={message}", "--format=%H", "-n", "1",
            check=False,
        )
        return log.returncode == 0 and bool(log.stdout.strip())

    # -- commit / push -----------------------------------------------------

    def create_commit(self, day: date, record: Dict[str, Any], message: str, body: str) -> CommitResult:
        relpath = self.record_relpath(day)
        path = self.repo_path / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "x", encoding="utf-8", newline="\n") as fh:  # never overwrite
                json.dump(record, fh, indent=2, sort_keys=False)
                fh.write("\n")
        except FileExistsError as exc:
            raise GitError(f"{relpath} already exists; refusing to overwrite it") from exc

        env = {
            "GIT_AUTHOR_NAME": self.config.author_name,
            "GIT_AUTHOR_EMAIL": self.config.author_email,
            "GIT_COMMITTER_NAME": self.config.committer_name,
            "GIT_COMMITTER_EMAIL": self.config.committer_email,
        }
        try:
            self._git("add", "--", relpath)
            self._git("commit", "--quiet", "--only", "-m", message, "-m", body, "--", relpath, env=env)
        except GitError:
            self._discard_file(relpath)
            raise
        sha = self._git("rev-parse", "HEAD").stdout.strip()
        self._log.info("Created commit %s (%s)", sha[:10], relpath)
        return CommitResult(sha=sha, record_path=relpath, message=message)

    def push(self, branch: str) -> None:
        proc = self._git("push", "--porcelain", self.remote, f"HEAD:refs/heads/{branch}", check=False)
        if proc.returncode != 0:
            detail = (proc.stderr + "\n" + proc.stdout).strip()
            reason = classify_push_failure(detail)
            raise PushRejectedError(f"git push was rejected ({reason}): {detail}", reason)

    def verify_push(self, branch: str, sha: str) -> bool:
        """True if the remote branch is at ``sha`` or contains it (another
        commit may legitimately land on top between our push and this check)."""
        proc = self._git("ls-remote", "--heads", self.remote, f"refs/heads/{branch}", check=False)
        if proc.returncode != 0:
            return False
        remote_head = ""
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == f"refs/heads/{branch}":
                remote_head = parts[0]
        if not remote_head:
            return False
        if remote_head == sha:
            return True
        fetch = self._git("fetch", "--no-tags", self.remote, f"+refs/heads/{branch}:{self._remote_ref(branch)}", check=False)
        if fetch.returncode != 0:
            return False
        return self._is_ancestor(sha, self._remote_ref(branch))

    # -- managed files (controller state) ---------------------------------

    def read_remote_file(self, branch: str, relpath: str) -> Optional[str]:
        """Content of ``relpath`` on the fetched remote branch, or None if absent."""
        spec = f"{self._remote_ref(branch)}:{relpath}"
        if self._git("cat-file", "-e", spec, check=False).returncode != 0:
            return None
        return self._git("show", spec).stdout

    def commit_managed_file(self, relpath: str, content: str, message: str, body: str) -> CommitResult:
        """Create or replace a file GitStreak owns (never a project file) and
        commit only that path. Refuses to create an empty commit."""
        path = self.repo_path / relpath
        old = path.read_text(encoding="utf-8") if path.exists() else None
        if old == content:
            raise GitError(f"{relpath} is unchanged; refusing to create an empty commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        env = {
            "GIT_AUTHOR_NAME": self.config.author_name,
            "GIT_AUTHOR_EMAIL": self.config.author_email,
            "GIT_COMMITTER_NAME": self.config.committer_name,
            "GIT_COMMITTER_EMAIL": self.config.committer_email,
        }
        tracked = self._git("ls-files", "--error-unmatch", "--", relpath, check=False).returncode == 0
        try:
            self._git("add", "--", relpath)
            self._git("commit", "--quiet", "--only", "-m", message, "-m", body, "--", relpath, env=env)
        except GitError:
            self._restore(relpath, tracked)
            raise
        sha = self._git("rev-parse", "HEAD").stdout.strip()
        return CommitResult(sha=sha, record_path=relpath, message=message)

    def rollback_managed(self, commit: CommitResult) -> None:
        head = self._git("rev-parse", "HEAD", check=False).stdout.strip()
        if head == commit.sha:
            self._git("reset", "--quiet", "--mixed", "HEAD~1", check=False)
        tracked = self._git("cat-file", "-e", f"HEAD:{commit.record_path}", check=False).returncode == 0
        self._restore(commit.record_path, tracked)

    def _restore(self, relpath: str, tracked: bool) -> None:
        self._git("reset", "--quiet", "--", relpath, check=False)
        if tracked:
            self._git("checkout", "--quiet", "HEAD", "--", relpath, check=False)
        else:
            try:
                (self.repo_path / relpath).unlink()
            except FileNotFoundError:
                pass

    def rollback(self, commit: CommitResult) -> None:
        """Undo our own unpushed commit (only if HEAD is still that commit)."""
        head = self._git("rev-parse", "HEAD", check=False).stdout.strip()
        if head == commit.sha:
            self._git("reset", "--quiet", "--mixed", "HEAD~1", check=False)
        self._discard_file(commit.record_path)
        self._log.info("Rolled back local commit %s", commit.sha[:10])

    def _discard_file(self, relpath: str) -> None:
        self._git("reset", "--quiet", "--", relpath, check=False)
        try:
            (self.repo_path / relpath).unlink()
        except FileNotFoundError:
            pass

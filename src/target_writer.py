"""Maintenance changes in *target* repositories via the GitHub Contents API.

Nothing is cloned: no target code, hooks or submodules ever run on the
runner. Each write is one ``PUT /repos/{owner}/{repo}/contents/{path}`` that
carries the blob SHA read just before (compare-and-swap: GitHub refuses the
write if the file changed in between). Writes are never retried blindly; an
unknown outcome is reconciled by reading the file back and looking for the
day's operation ID.
"""

from __future__ import annotations

import base64
import binascii
import json
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from .github_service import AccessDeniedError, GitHubClient, GitHubError

MARK_START = "<!-- GITSTREAK:START -->"
MARK_END = "<!-- GITSTREAK:END -->"
MAX_FILE_BYTES = 1_000_000  # Contents API serves base64 content up to 1 MB

# Target commits are always bot-authored, whatever commit.author_* says for
# the controller repository: GitStreak never claims personal credit there.
BOT_IDENTITY = {"name": "github-actions[bot]", "email": "41898282+github-actions[bot]@users.noreply.github.com"}


class MaintenanceError(Exception):
    """The change is not legitimate or not safe to make. Nothing was written."""


class MarkerError(MaintenanceError):
    """README managed-block markers are missing, duplicated or out of order."""


# --------------------------------------------------------------------------
# Content builders (pure functions)
# --------------------------------------------------------------------------


def build_maintenance_file(
    day: date, tz_name: str, operation_id: str, check_status: str, checks: Sequence[str], now: datetime
) -> str:
    record = {
        "schema_version": 1,
        "managed_by": "GitStreak - automated, bot-authored maintenance record; not manual developer activity",
        "date": day.isoformat(),
        "timezone": tz_name,
        "updated_at_utc": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "operation_id": operation_id,
        "activity_check_status": check_status,
        "checks_performed": list(checks),
        "automation_identity": f"{BOT_IDENTITY['name']} via GitStreak",
    }
    return json.dumps(record, indent=2) + "\n"


def readme_block_line(day: date, tz_name: str, operation_id: str, check_status: str) -> str:
    return (
        f"_Automated maintenance by GitStreak (bot) on {day.isoformat()} ({tz_name}). "
        f"Activity check: {check_status}. Operation: {operation_id}._"
    )


def replace_managed_block(text: str, line: str) -> str:
    """Replace only what lies between the two markers. Everything else,
    including line endings, is preserved byte for byte."""
    if text.count(MARK_START) != 1 or text.count(MARK_END) != 1:
        raise MarkerError(
            f"README must contain exactly one '{MARK_START}' and one '{MARK_END}' marker; refusing to edit"
        )
    i = text.index(MARK_START) + len(MARK_START)
    j = text.index(MARK_END)
    if j < i:
        raise MarkerError("README markers are in the wrong order; refusing to edit")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text[:i] + newline + line + newline + text[j:]


def validate_change(method: str, old: Optional[str], new: str) -> None:
    """The diff may touch exactly one file, and for README only the block."""
    if old == new:
        raise MaintenanceError("No legitimate change to make (content unchanged); skipping")
    if method == "readme":
        if old is None:
            raise MarkerError("README not found; GitStreak only edits an existing managed block")
        a, b = old.index(MARK_START), old.index(MARK_END) + len(MARK_END)
        na, nb = new.index(MARK_START), new.index(MARK_END) + len(MARK_END)
        if old[:a] != new[:na] or old[b:] != new[nb:]:
            raise MaintenanceError("README change would touch text outside the managed block; refusing")
    if len(new.encode("utf-8")) > MAX_FILE_BYTES:
        raise MaintenanceError("Maintenance file would exceed 1 MB; refusing")


# --------------------------------------------------------------------------
# Contents API wrapper
# --------------------------------------------------------------------------


@dataclass
class FileState:
    text: Optional[str]  # None: file does not exist
    sha: Optional[str]


def _q(full_name: str) -> str:
    owner, _, name = full_name.partition("/")
    return f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"


class TargetAPI:
    def __init__(self, client: GitHubClient):
        self._client = client

    def get_repo(self, full_name: str) -> Dict[str, Any]:
        data = self._client.get_json(f"/repos/{_q(full_name)}")
        if not isinstance(data, dict):
            raise GitHubError("Unexpected repository response")
        return data

    def get_branch(self, full_name: str, branch: str) -> Dict[str, Any]:
        data = self._client.get_json(f"/repos/{_q(full_name)}/branches/{urllib.parse.quote(branch, safe='')}")
        if not isinstance(data, dict):
            raise GitHubError("Unexpected branch response")
        return data

    def get_file(self, full_name: str, path: str, ref: str) -> FileState:
        try:
            data = self._client.get_json(
                f"/repos/{_q(full_name)}/contents/{urllib.parse.quote(path, safe='/')}", {"ref": ref}
            )
        except AccessDeniedError as exc:
            if exc.status == 404:  # repository access was already confirmed
                return FileState(None, None)
            raise
        if not isinstance(data, dict) or data.get("type") != "file":
            raise MaintenanceError(f"{path} exists but is not a regular file; refusing")
        if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
            raise MaintenanceError(f"{path} is too large or not served as base64; refusing")
        try:
            raw = base64.b64decode(data["content"], validate=False)
            text = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise MaintenanceError(f"{path} is not valid UTF-8 text; refusing") from exc
        return FileState(text, str(data.get("sha") or ""))

    def put_file(
        self, full_name: str, path: str, branch: str, text: str, message: str, sha: Optional[str]
    ) -> str:
        payload: Dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": branch,
            "committer": dict(BOT_IDENTITY),
            "author": dict(BOT_IDENTITY),
        }
        if sha:
            payload["sha"] = sha
        response = self._client.write("PUT", f"/repos/{_q(full_name)}/contents/{urllib.parse.quote(path, safe='/')}", payload)
        commit_sha = str(((response.json() or {}).get("commit") or {}).get("sha") or "")
        return commit_sha

    def commit_on_branch(self, full_name: str, branch: str, commit_sha: str) -> bool:
        """True if ``commit_sha`` is the branch head or one of its ancestors."""
        data = self._client.get_json(
            f"/repos/{_q(full_name)}/compare/{commit_sha}...{urllib.parse.quote(branch, safe='')}"
        )
        return (
            isinstance(data, dict)
            and data.get("status") in ("identical", "ahead")
            and int(data.get("behind_by", 1)) == 0
        )

    def commit_files(self, full_name: str, commit_sha: str) -> List[str]:
        data = self._client.get_json(f"/repos/{_q(full_name)}/commits/{commit_sha}")
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list):
            raise GitHubError("Commit response without a file list")
        return [str(f.get("filename")) for f in files if isinstance(f, dict)]

"""Commit manager tests against local temporary repositories only."""

import json
from datetime import date

import pytest

from src.commit_manager import CommitManager, GitError, PushRejectedError, classify_push_failure
from src.config import parse_config

from conftest import clone, git

DAY = date(2026, 12, 14)
MESSAGE = "chore: automated daily maintenance [2026-12-14]"


def manager(path):
    return CommitManager(path, parse_config({}).commit)


def test_commit_push_and_verify(git_repos):
    cm = manager(git_repos["work"])
    branch = cm.resolve_branch()
    assert branch == "main"
    cm.sync(branch)
    assert not cm.automation_exists(DAY, branch, MESSAGE)

    result = cm.create_commit(DAY, {"date": "2026-12-14"}, MESSAGE, "Automated by GitStreak (bot).")
    assert result.record_path == "logs/daily/2026/2026-12-14.json"
    cm.push(branch)
    assert cm.verify_push(branch, result.sha)

    remote = git_repos["remote"]
    assert git(remote, "log", "-1", "--format=%s") == MESSAGE
    assert git(remote, "log", "-1", "--format=%an|%cn") == "github-actions[bot]|github-actions[bot]"
    assert json.loads(git(remote, "show", f"main:{result.record_path}")) == {"date": "2026-12-14"}
    # Only the record file changed in the commit.
    assert git(remote, "show", "--name-only", "--format=", "main") == result.record_path


def test_duplicate_detected_after_push(git_repos):
    cm = manager(git_repos["work"])
    cm.sync("main")
    cm.create_commit(DAY, {}, MESSAGE, "body")
    cm.push("main")

    other = manager(clone(git_repos["remote"], git_repos["tmp"] / "other"))
    other.sync("main")
    assert other.automation_exists(DAY, "main", MESSAGE)


def test_existing_record_is_never_overwritten(git_repos):
    work = git_repos["work"]
    cm = manager(work)
    target = work / cm.record_relpath(DAY)
    target.parent.mkdir(parents=True)
    target.write_text("hand-written\n", encoding="utf-8")
    with pytest.raises(GitError, match="refusing to overwrite"):
        cm.create_commit(DAY, {}, MESSAGE, "body")
    assert target.read_text(encoding="utf-8") == "hand-written\n"


def test_sync_fast_forwards_when_remote_is_ahead(git_repos):
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    (other / "notes.txt").write_text("x\n", encoding="utf-8")
    git(other, "add", "notes.txt")
    git(other, "commit", "-m", "manual work")
    git(other, "push", "origin", "main")

    cm = manager(git_repos["work"])
    cm.sync("main")
    assert (git_repos["work"] / "notes.txt").exists()


def test_sync_without_fast_forward_leaves_checkout_alone(git_repos):
    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    (other / "notes.txt").write_text("x\n", encoding="utf-8")
    git(other, "add", "notes.txt")
    git(other, "commit", "-m", "manual work")
    git(other, "push", "origin", "main")

    cm = manager(git_repos["work"])
    cm.sync("main", allow_fast_forward=False)
    assert not (git_repos["work"] / "notes.txt").exists()


def test_sync_refuses_local_unpushed_commits(git_repos):
    work = git_repos["work"]
    (work / "local.txt").write_text("x\n", encoding="utf-8")
    git(work, "add", "local.txt")
    git(work, "commit", "-m", "local only")
    with pytest.raises(GitError, match="refusing to push them"):
        manager(work).sync("main")


def test_sync_refuses_dirty_tracked_files(git_repos):
    (git_repos["work"] / "README.md").write_text("edited\n", encoding="utf-8")
    with pytest.raises(GitError, match="uncommitted changes"):
        manager(git_repos["work"]).sync("main")


def test_sync_rejects_wrong_branch(git_repos):
    with pytest.raises(GitError, match="target branch is 'release'"):
        manager(git_repos["work"]).sync("release")


def test_failed_push_is_reported_and_rolled_back(git_repos):
    cm = manager(git_repos["work"])
    cm.sync("main")
    before = git(git_repos["work"], "rev-parse", "HEAD")
    commit = cm.create_commit(DAY, {}, MESSAGE, "body")
    # Remote becomes unreachable -> push fails.
    git(git_repos["work"], "remote", "set-url", "origin", str(git_repos["tmp"] / "missing.git"))
    with pytest.raises(PushRejectedError):
        cm.push("main")
    cm.rollback(commit)
    assert git(git_repos["work"], "rev-parse", "HEAD") == before
    assert not (git_repos["work"] / commit.record_path).exists()
    assert git(git_repos["work"], "status", "--porcelain") == ""


def test_concurrent_update_rejected_as_non_fast_forward(git_repos):
    cm = manager(git_repos["work"])
    cm.sync("main")
    cm.create_commit(DAY, {}, MESSAGE, "body")

    other = clone(git_repos["remote"], git_repos["tmp"] / "other")
    (other / "race.txt").write_text("x\n", encoding="utf-8")
    git(other, "add", "race.txt")
    git(other, "commit", "-m", "racing commit")
    git(other, "push", "origin", "main")

    with pytest.raises(PushRejectedError) as info:
        cm.push("main")
    assert info.value.reason == "non_fast_forward"
    # Remote history untouched (no force push).
    assert git(git_repos["remote"], "log", "-1", "--format=%s") == "racing commit"


def test_verify_push_false_when_remote_differs(git_repos):
    cm = manager(git_repos["work"])
    cm.sync("main")
    commit = cm.create_commit(DAY, {}, MESSAGE, "body")
    assert not cm.verify_push("main", commit.sha)  # not pushed yet


@pytest.mark.parametrize(
    "stderr, reason",
    [
        (" ! [remote rejected] main -> main (protected branch hook declined)", "protected_branch"),
        ("remote: error: GH006: Protected branch update failed for refs/heads/main.", "protected_branch"),
        (" ! [rejected]        main -> main (fetch first)", "non_fast_forward"),
        ("Updates were rejected because the tip of your current branch is behind (non-fast-forward)", "non_fast_forward"),
        ("remote: Permission to octo/repo.git denied to github-actions[bot].", "authentication"),
        ("fatal: Authentication failed for 'https://github.com/octo/repo.git/'", "authentication"),
        ("fatal: unable to access: The requested URL returned error: 403", "authentication"),
        ("fatal: something odd", "other"),
    ],
)
def test_classify_push_failure(stderr, reason):
    assert classify_push_failure(stderr) == reason

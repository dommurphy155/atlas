"""Checkpoint/rollback transaction tests on scratch repos (§2.15),
incl. uncommitted-work preservation and the non-git manifest
fallback."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from dashboard.api.services.room import checkpoints as cp


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t",
                        "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("one\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/b.txt").write_text("bee\n")
    (tmp_path / ".gitignore").write_text("ignored.log\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "initial")
    return tmp_path


def test_checkpoint_captures_uncommitted_without_touching_branch(repo):
    head_before = cp.head_commit(str(repo))
    (repo / "a.txt").write_text("one edited\n")          # unstaged
    (repo / "new.txt").write_text("untracked\n")          # untracked
    (repo / "sub/b.txt").unlink()                         # deleted
    (repo / "ignored.log").write_text("noise\n")          # ignored
    (repo / "staged.txt").write_text("staged\n")
    _git(repo, "add", "staged.txt")

    point = cp.create_checkpoint(str(repo), label="task done",
                                 room_id="r1", task_id="t_1",
                                 agent="claude")
    assert point.kind == "git"
    assert point.ref.startswith("refs/atlas/room/r1/")
    # Branch/HEAD/index/worktree untouched by checkpointing.
    assert cp.head_commit(str(repo)) == head_before
    assert (repo / "a.txt").read_text() == "one edited\n"
    status = subprocess.run(["git", "-C", str(repo), "status",
                             "--porcelain"], capture_output=True,
                            text=True).stdout
    assert "staged.txt" in status and "new.txt" in status

    # Snapshot export proves capture: edited + untracked + staged in,
    # deleted + ignored out.
    snap = repo.parent / "snap1"
    cp.materialize_readonly(point, str(snap))
    try:
        assert (snap / "a.txt").read_text() == "one edited\n"
        assert (snap / "new.txt").read_text() == "untracked\n"
        assert (snap / "staged.txt").read_text() == "staged\n"
        assert not (snap / "sub/b.txt").exists()
        assert not (snap / "ignored.log").exists()
        # Read-only bits (§2.1.1 snapshot); mode bits, not os.access
        # (root passes W_OK regardless).
        import stat
        assert not (snap / "a.txt").stat().st_mode & stat.S_IWUSR
    finally:
        cp.remove_snapshot(str(snap))
    assert not snap.exists()


def test_compare_checkpoints_and_worktree(repo):
    first = cp.create_checkpoint(str(repo), room_id="r1")
    (repo / "a.txt").write_text("two\n")
    (repo / "c.txt").write_text("see\n")
    second = cp.create_checkpoint(str(repo), room_id="r1")
    diff = cp.compare(first, second)
    paths = {f["path"]: f["status"] for f in diff["files"]}
    assert paths == {"a.txt": "M", "c.txt": "A"}
    assert diff["stats"]["files_changed"] == 2
    (repo / "a.txt").write_text("three\n")
    live = cp.compare(second)
    assert live["to"] == "worktree"
    assert {f["path"] for f in live["files"]} == {"a.txt"}


def test_transactional_rollback_preserves_uncommitted(repo):
    (repo / "a.txt").write_text("checkpoint state\n")
    target = cp.create_checkpoint(str(repo), room_id="r1",
                                  label="good")
    # Later work, incl. uncommitted + untracked, that rollback displaces.
    (repo / "a.txt").write_text("later edit\n")
    (repo / "later.txt").write_text("later untracked\n")
    (repo / "ignored.log").write_text("keep me\n")

    plan = cp.prepare_rollback(str(repo), target, room_id="r1")
    assert plan.approval_required is True
    assert plan.uncommitted_displaced is True
    changed = {f["path"] for f in plan.files_to_change}
    assert changed == {"a.txt", "later.txt"}
    card = plan.to_card()
    assert card["pre_rollback_checkpoint"] == plan.pre_rollback.id

    # No approval / wrong token: refused, tree untouched.
    with pytest.raises(cp.CheckpointError):
        cp.execute_rollback(plan, approved=False,
                            approval_token=plan.approval_token)
    with pytest.raises(cp.CheckpointError):
        cp.execute_rollback(plan, approved=True,
                            approval_token="wrong")
    assert (repo / "a.txt").read_text() == "later edit\n"

    result = cp.execute_rollback(plan, approved=True,
                                 approval_token=plan.approval_token)
    assert result["ok"] and result["verified"]
    assert (repo / "a.txt").read_text() == "checkpoint state\n"
    assert not (repo / "later.txt").exists()       # exact tree
    assert (repo / "ignored.log").read_text() == "keep me\n"
    assert cp.tree_fingerprint(str(repo)) == target.tree

    # Rollback is reversible: restore the pre-rollback checkpoint,
    # uncommitted work comes back byte-identical.
    back = cp.prepare_rollback(str(repo), plan.pre_rollback,
                               room_id="r1")
    result2 = cp.execute_rollback(back, approved=True,
                                  approval_token=back.approval_token)
    assert result2["verified"]
    assert (repo / "a.txt").read_text() == "later edit\n"
    assert (repo / "later.txt").read_text() == "later untracked\n"


def test_rollback_refused_while_agent_holds_floor(repo):
    target = cp.create_checkpoint(str(repo), room_id="r1")
    with pytest.raises(cp.CheckpointError, match="floor"):
        cp.prepare_rollback(str(repo), target, active_run=True)


def test_rollback_plan_stale_tree_refused(repo):
    target = cp.create_checkpoint(str(repo), room_id="r1")
    (repo / "a.txt").write_text("v2\n")
    plan = cp.prepare_rollback(str(repo), target, room_id="r1")
    (repo / "a.txt").write_text("v3 sneaky\n")
    with pytest.raises(cp.CheckpointError, match="changed since"):
        cp.execute_rollback(plan, approved=True,
                            approval_token=plan.approval_token)


def test_checkpoint_empty_repo_no_head(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "x.txt").write_text("x\n")
    point = cp.create_checkpoint(str(tmp_path), room_id="r1")
    assert point.base == "" and point.tree
    (tmp_path / "x.txt").write_text("y\n")
    plan = cp.prepare_rollback(str(tmp_path), point, room_id="r1")
    assert cp.execute_rollback(
        plan, approved=True,
        approval_token=plan.approval_token)["verified"]
    assert (tmp_path / "x.txt").read_text() == "x\n"


def test_materialize_refuses_live_tree(repo):
    point = cp.create_checkpoint(str(repo), room_id="r1")
    with pytest.raises(cp.CheckpointError):
        cp.materialize_readonly(point, str(repo))


def test_non_git_snapshot_fallback(tmp_path):
    work = tmp_path / "plain"
    work.mkdir()
    (work / "a.txt").write_text("one\n")
    store = tmp_path / "store"
    with pytest.raises(cp.CheckpointError, match="store_dir"):
        cp.create_checkpoint(str(work))
    target = cp.create_checkpoint(str(work), room_id="r1",
                                  store_dir=str(store))
    assert target.kind == "snapshot"
    (work / "a.txt").write_text("two\n")
    (work / "b.txt").write_text("new\n")
    diff = cp.compare(target)
    assert {f["path"]: f["status"] for f in diff["files"]} == {
        "a.txt": "M", "b.txt": "A"}
    plan = cp.prepare_rollback(str(work), target, room_id="r1",
                               store_dir=str(store))
    result = cp.execute_rollback(plan, approved=True,
                                 approval_token=plan.approval_token)
    assert result["verified"]
    assert (work / "a.txt").read_text() == "one\n"
    assert not (work / "b.txt").exists()
    # And back again (pre-rollback snapshot preserved the later state).
    back = cp.prepare_rollback(str(work), plan.pre_rollback,
                               room_id="r1", store_dir=str(store))
    cp.execute_rollback(back, approved=True,
                        approval_token=back.approval_token)
    assert (work / "a.txt").read_text() == "two\n"
    assert (work / "b.txt").read_text() == "new\n"

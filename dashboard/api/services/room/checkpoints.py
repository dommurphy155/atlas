"""Checkpoints & transactional rollback (§2.15).

Git rooms: a checkpoint captures the *entire* working tree — committed,
staged, unstaged and untracked (``.gitignore`` respected) — as a tree
object via a throwaway index, then a commit object parented on HEAD
pointed to by ``refs/atlas/room/<room>/<id>``. The user's branch,
HEAD, real index and working tree are never touched by checkpointing;
nothing is committed to their history silently. Rollback restores the
tree exactly (including deleting files added since) only after the
§2.15 procedure: verify, pre-rollback checkpoint, file list, Dominic's
approval, execute, verify hash, restore offer.

Non-git folders: snapshot manifest fallback — files copied aside under
``store_dir`` with a sha256 manifest, same compare/rollback shape,
honestly labelled ``kind="snapshot"``.

Codex's immutable review snapshot (§2.1.1) is
:func:`materialize_readonly`: a checkpoint exported to a throwaway
directory with write bits removed, never Claude's live tree.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GIT_TIMEOUT = 120
_SNAPSHOT_MAX_FILES = 5000
_SNAPSHOT_MAX_BYTES = 200 * 1024 * 1024
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
              ".atlas-room", ".cache", ".local", ".npm", ".cargo"}


class CheckpointError(RuntimeError):
    pass


@dataclass
class Checkpoint:
    id: str
    kind: str                    # git | snapshot
    cwd: str
    label: str = ""
    room_id: str = ""
    task_id: str = ""
    agent: str = ""
    ref: str = ""                # git: refs/atlas/room/...
    tree: str = ""               # git tree hash / snapshot manifest hash
    commit: str = ""             # git commit object (not on any branch)
    base: str = ""               # HEAD at capture (may be "")
    created_at: float = field(default_factory=time.time)
    stats: dict[str, Any] = field(default_factory=dict)
    store_path: str = ""         # snapshot dir (non-git)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Checkpoint":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in raw.items() if k in known})


def _git(cwd: str, *args: str, env_extra: dict[str, str] | None = None,
         check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({"GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Atlas Room",
                "GIT_AUTHOR_EMAIL": "atlas-room@localhost",
                "GIT_COMMITTER_NAME": "Atlas Room",
                "GIT_COMMITTER_EMAIL": "atlas-room@localhost"})
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(["git", "-C", cwd, *args],
                          capture_output=True, text=True,
                          timeout=GIT_TIMEOUT, env=env)
    if check and proc.returncode != 0:
        raise CheckpointError(
            f"git {' '.join(args[:3])} failed: "
            f"{(proc.stderr or proc.stdout).strip()[:400]}")
    return proc


def is_git_repo(cwd: str) -> bool:
    if not os.path.isdir(cwd):
        return False
    proc = _git(cwd, "rev-parse", "--is-inside-work-tree", check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def repo_root(cwd: str) -> str:
    proc = _git(cwd, "rev-parse", "--show-toplevel", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else cwd


def head_commit(cwd: str) -> str:
    proc = _git(cwd, "rev-parse", "--verify", "HEAD", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def capture_tree(cwd: str) -> str:
    """Tree hash of the full working tree (incl. uncommitted +
    untracked, .gitignore respected) without touching the real index,
    HEAD or worktree."""
    root = repo_root(cwd)
    with tempfile.TemporaryDirectory(prefix="atlas-room-index-") as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        _git(root, "add", "-A", env_extra=env)
        proc = _git(root, "write-tree", env_extra=env)
        return proc.stdout.strip()


def _diff_stats(cwd: str, base_tree: str, tree: str) -> dict[str, Any]:
    if not base_tree or base_tree == tree:
        return {"files_changed": 0, "insertions": 0, "deletions": 0,
                "files": []}
    proc = _git(cwd, "diff", "--numstat", base_tree, tree, check=False)
    files, ins, dels = [], 0, 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files.append(parts[2])
        ins += int(parts[0]) if parts[0].isdigit() else 0
        dels += int(parts[1]) if parts[1].isdigit() else 0
    return {"files_changed": len(files), "insertions": ins,
            "deletions": dels, "files": files[:200]}


def _name_status(cwd: str, from_tree: str, to_tree: str) -> list[dict]:
    if from_tree == to_tree:
        return []
    proc = _git(cwd, "diff", "--name-status", from_tree, to_tree,
                check=False)
    out = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            out.append({"status": parts[0], "path": parts[-1]})
    return out


# ---------------------------------------------------------------------------
# Non-git snapshot manifest
# ---------------------------------------------------------------------------
def _snapshot_manifest(cwd: str) -> dict[str, dict[str, Any]]:
    # Defence in depth behind the router check: never snapshot home/root
    # even if a legacy room row points there.
    from .safeguards import broad_folder_reason
    reason = broad_folder_reason(cwd)
    if reason:
        raise CheckpointError(reason)
    root = Path(cwd)
    manifest: dict[str, dict[str, Any]] = {}
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                manifest[rel] = {"type": "symlink",
                                 "target": os.readlink(path)}
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            total += len(data)
            if len(manifest) >= _SNAPSHOT_MAX_FILES \
                    or total > _SNAPSHOT_MAX_BYTES:
                raise CheckpointError(
                    "folder too large for snapshot checkpoint "
                    f"(>{_SNAPSHOT_MAX_FILES} files or "
                    f">{_SNAPSHOT_MAX_BYTES // (1024 * 1024)}MB); "
                    "initialise git for checkpoints here")
            manifest[rel] = {"type": "file", "size": len(data),
                             "sha256": hashlib.sha256(data).hexdigest()}
    return manifest


def _manifest_hash(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        manifest, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Create / compare / materialise
# ---------------------------------------------------------------------------
def create_checkpoint(cwd: str, *, label: str = "", room_id: str = "",
                      task_id: str = "", agent: str = "",
                      store_dir: str | None = None) -> Checkpoint:
    """Checkpoint the current tree. Git: ref under refs/atlas/room/.
    Non-git: snapshot under ``store_dir`` (required there)."""
    if not os.path.isdir(cwd):
        raise CheckpointError(f"checkpoint cwd does not exist: {cwd}")
    cp_id = "cp_" + uuid.uuid4().hex[:16]
    if is_git_repo(cwd):
        root = repo_root(cwd)
        tree = capture_tree(root)
        base = head_commit(root)
        message = (f"atlas room checkpoint {cp_id}\n\n"
                   f"room: {room_id}\ntask: {task_id}\nagent: {agent}\n"
                   f"label: {label}\n")
        args = ["commit-tree", tree]
        if base:
            args += ["-p", base]
        commit = _git(root, *args, "-m", message).stdout.strip()
        safe_room = "".join(c if c.isalnum() or c in "-_" else "-"
                            for c in (room_id or "room"))[:64]
        ref = f"refs/atlas/room/{safe_room}/{cp_id}"
        _git(root, "update-ref", ref, commit)
        base_tree = ""
        if base:
            base_tree = _git(root, "rev-parse",
                             f"{base}^{{tree}}").stdout.strip()
        return Checkpoint(
            id=cp_id, kind="git", cwd=root, label=label,
            room_id=room_id, task_id=task_id, agent=agent, ref=ref,
            tree=tree, commit=commit, base=base,
            stats=_diff_stats(root, base_tree, tree))
    if not store_dir:
        raise CheckpointError(
            "non-git folder checkpoint needs store_dir for the "
            "snapshot manifest fallback")
    manifest = _snapshot_manifest(cwd)
    dest = Path(store_dir) / cp_id
    (dest / "files").mkdir(parents=True, exist_ok=True)
    for rel, entry in manifest.items():
        if entry["type"] != "file":
            continue
        target = dest / "files" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(cwd) / rel, target)
    (dest / "manifest.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    return Checkpoint(
        id=cp_id, kind="snapshot", cwd=cwd, label=label,
        room_id=room_id, task_id=task_id, agent=agent,
        tree=_manifest_hash(manifest), store_path=str(dest),
        stats={"files_changed": len(manifest), "insertions": 0,
               "deletions": 0, "files": sorted(manifest)[:200]})


def compare(a: Checkpoint, b: Checkpoint | None = None) -> dict[str, Any]:
    """Diff a -> b (or a -> current working tree when b is None)."""
    if a.kind == "git":
        root = a.cwd
        to_tree = b.tree if b else capture_tree(root)
        return {"from": a.id, "to": b.id if b else "worktree",
                "files": _name_status(root, a.tree, to_tree),
                "stats": _diff_stats(root, a.tree, to_tree)}
    manifest_a = _load_manifest(a)
    manifest_b = _load_manifest(b) if b else _snapshot_manifest(a.cwd)
    files = []
    for rel in sorted(set(manifest_a) | set(manifest_b)):
        if rel not in manifest_a:
            files.append({"status": "A", "path": rel})
        elif rel not in manifest_b:
            files.append({"status": "D", "path": rel})
        elif manifest_a[rel] != manifest_b[rel]:
            files.append({"status": "M", "path": rel})
    return {"from": a.id, "to": b.id if b else "worktree",
            "files": files,
            "stats": {"files_changed": len(files), "insertions": 0,
                      "deletions": 0,
                      "files": [f["path"] for f in files[:200]]}}


def _load_manifest(cp: Checkpoint) -> dict[str, Any]:
    path = Path(cp.store_path) / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def materialize_readonly(cp: Checkpoint, dest: str) -> str:
    """Export a checkpoint to ``dest`` with write bits removed — the
    immutable snapshot Codex reviews (§2.1.1). Refuses to export over
    the live tree."""
    dest_path = Path(dest)
    if dest_path.resolve() == Path(cp.cwd).resolve():
        raise CheckpointError("snapshot destination must not be the "
                              "live working tree")
    if dest_path.exists() and any(dest_path.iterdir()):
        raise CheckpointError(f"snapshot destination not empty: {dest}")
    dest_path.mkdir(parents=True, exist_ok=True)
    if cp.kind == "git":
        proc = subprocess.run(
            ["git", "-C", cp.cwd, "archive", cp.tree],
            capture_output=True, timeout=GIT_TIMEOUT)
        if proc.returncode != 0:
            raise CheckpointError("git archive failed: "
                                  + proc.stderr.decode(
                                      "utf-8", "replace")[:300])
        import io
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
            tar.extractall(dest_path, filter="data")
    else:
        manifest = _load_manifest(cp)
        for rel, entry in manifest.items():
            target = dest_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry["type"] == "symlink":
                target.symlink_to(entry["target"])
            else:
                shutil.copy2(Path(cp.store_path) / "files" / rel, target)
    # Read-only: files r--, dirs r-x (owner). Root can still write;
    # the sandbox policy is the other half of enforcement (§2.1.1).
    for dirpath, dirnames, filenames in os.walk(dest_path):
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                p.chmod(0o444)
        Path(dirpath).chmod(0o555)
    return str(dest_path)


def remove_snapshot(dest: str) -> None:
    """Remove a materialised read-only snapshot (restore write bits)."""
    path = Path(dest)
    if not path.exists():
        return
    for dirpath, dirnames, filenames in os.walk(path):
        Path(dirpath).chmod(0o755)
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                try:
                    p.chmod(0o644)
                except OSError:
                    pass
    shutil.rmtree(path, ignore_errors=True)


def tree_fingerprint(cwd: str, store_dir: str | None = None) -> str:
    """Current tree identity (git tree hash / manifest hash) — used to
    prove a read-only agent changed nothing."""
    if is_git_repo(cwd):
        return capture_tree(repo_root(cwd))
    return _manifest_hash(_snapshot_manifest(cwd))


# ---------------------------------------------------------------------------
# Transactional rollback (§2.15)
# ---------------------------------------------------------------------------
@dataclass
class RollbackPlan:
    cwd: str
    target: Checkpoint
    pre_rollback: Checkpoint
    files_to_change: list[dict[str, Any]]
    uncommitted_displaced: bool
    current_tree: str
    approval_required: bool = True   # always; no mode overrides (§2.9)
    approval_token: str = ""
    active_run: bool = False

    def to_card(self) -> dict[str, Any]:
        return {
            "kind": "approval",
            "subtype": "rollback",
            "title": f"Rollback to checkpoint {self.target.id}",
            "cwd": self.cwd,
            "target_checkpoint": self.target.id,
            "pre_rollback_checkpoint": self.pre_rollback.id,
            "files_to_change": self.files_to_change,
            "uncommitted_displaced": self.uncommitted_displaced,
            "approval_required": True,
            "approval_token": self.approval_token,
            "body": ("Rollback restores the exact checkpoint tree. "
                     "Current state (incl. uncommitted work) is saved "
                     f"in pre-rollback checkpoint "
                     f"{self.pre_rollback.id} and can be restored."),
        }


def prepare_rollback(cwd: str, target: Checkpoint, *,
                     room_id: str = "", store_dir: str | None = None,
                     active_run: bool = False) -> RollbackPlan:
    """§2.15 steps 1-3: verify tree, save pre-rollback checkpoint,
    list exactly which files will change. Refused while an agent
    holds the floor."""
    if active_run:
        raise CheckpointError(
            "rollback refused while an agent holds the floor; "
            "interrupt first (§2.5.2)")
    if Path(target.cwd).resolve() != Path(
            repo_root(cwd) if is_git_repo(cwd) else cwd).resolve():
        raise CheckpointError("checkpoint belongs to a different folder")
    pre = create_checkpoint(cwd, label=f"pre-rollback to {target.id}",
                            room_id=room_id, agent="system",
                            store_dir=store_dir)
    if target.kind == "git":
        root = target.cwd
        files = _name_status(root, pre.tree, target.tree)
        base_tree = ""
        if pre.base:
            base_tree = _git(root, "rev-parse",
                             f"{pre.base}^{{tree}}").stdout.strip()
        uncommitted = bool(base_tree) and pre.tree != base_tree
        current = pre.tree
    else:
        diff = compare(pre, target)
        files = diff["files"]
        uncommitted = True  # no HEAD concept; flag honestly
        current = pre.tree
    token = hashlib.sha256(
        f"{current}:{target.tree}:{pre.id}".encode()).hexdigest()[:32]
    return RollbackPlan(cwd=target.cwd, target=target, pre_rollback=pre,
                        files_to_change=files,
                        uncommitted_displaced=uncommitted,
                        current_tree=current, approval_token=token)


def execute_rollback(plan: RollbackPlan, *, approved: bool,
                     approval_token: str) -> dict[str, Any]:
    """§2.15 steps 4-5: Dominic's approval (token-bound to the exact
    plan), execute, verify resulting tree hash. Mismatch surfaces with
    a restore offer; nothing is force-pushed or history-rewritten."""
    if not approved or approval_token != plan.approval_token:
        raise CheckpointError(
            "rollback requires Dominic's approval bound to this exact "
            "plan (approval token mismatch); no agent/mode/remembered "
            "approval can authorise it (§2.9)")
    target = plan.target
    # Tree must not have moved since the plan was approved.
    now = tree_fingerprint(plan.cwd)
    if now != plan.current_tree:
        raise CheckpointError(
            "working tree changed since the rollback plan was made; "
            "re-prepare the plan so the file list Dominic approved "
            "is the file list that executes")
    if target.kind == "git":
        _execute_git_rollback(plan)
    else:
        _execute_snapshot_rollback(plan)
    after = tree_fingerprint(plan.cwd)
    verified = after == target.tree
    return {
        "ok": verified,
        "target_checkpoint": target.id,
        "pre_rollback_checkpoint": plan.pre_rollback.id,
        "tree_before": plan.current_tree,
        "tree_after": after,
        "verified": verified,
        "restore_offer": (
            None if verified else
            f"tree mismatch after rollback; restore from "
            f"pre-rollback checkpoint {plan.pre_rollback.id}"),
        "restore_checkpoint_id": plan.pre_rollback.id,
    }


def _execute_git_rollback(plan: RollbackPlan) -> None:
    root, target = plan.cwd, plan.target
    # Delete captured files that do not exist in the target tree
    # (ignored files are in neither tree and are left alone).
    current_files = set(_git(root, "ls-tree", "-r", "--name-only",
                             plan.current_tree).stdout.splitlines())
    target_files = set(_git(root, "ls-tree", "-r", "--name-only",
                            target.tree).stdout.splitlines())
    for rel in sorted(current_files - target_files):
        path = Path(root) / rel
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        # Prune now-empty parent dirs (not the root).
        parent = path.parent
        while parent != Path(root) and parent.is_dir() \
                and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    # Materialise target tree over the worktree via a throwaway index,
    # then set the real index to the target tree so status is honest
    # (HEAD/branch untouched; staged work lives in pre-rollback cp).
    with tempfile.TemporaryDirectory(prefix="atlas-room-index-") as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        _git(root, "read-tree", target.tree, env_extra=env)
        _git(root, "checkout-index", "-f", "-a", env_extra=env)
    _git(root, "read-tree", target.tree)


def _execute_snapshot_rollback(plan: RollbackPlan) -> None:
    target = plan.target
    manifest = _load_manifest(target)
    current = _snapshot_manifest(plan.cwd)
    root = Path(plan.cwd)
    for rel in sorted(set(current) - set(manifest)):
        try:
            (root / rel).unlink()
        except FileNotFoundError:
            pass
    for rel, entry in manifest.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if entry["type"] == "symlink":
            if dest.exists() or dest.is_symlink():
                dest.unlink()
            dest.symlink_to(entry["target"])
        else:
            shutil.copy2(Path(target.store_path) / "files" / rel, dest)

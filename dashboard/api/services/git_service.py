"""Git panel backend: real git, argv arrays only, bounded everything.

Security posture (this surface can commit and push, so it is treated
like the terminal, not like a read-only widget):

* Every git invocation is an argv array via subprocess — never a shell,
  never string interpolation into a command line.
* The repo path is canonicalised through the folder picker's validator
  (symlinks/``..`` resolved, must be an existing directory) and must be
  inside a git worktree; all operations then run at the worktree root
  git itself reports, not at the client-supplied path.
* File arguments are repo-relative paths validated lexically (no
  absolute paths, no ``..`` segments, no NUL) and passed after ``--``
  with ``:(literal)`` pathspec magic, so a file named ``-rf`` or
  ``:(exclude)x`` is data, not an option or a pathspec expression.
* Output is byte-capped while reading (a huge diff cannot exhaust
  memory), every call has a timeout, and ``GIT_TERMINAL_PROMPT=0``
  means a push needing credentials fails fast with git's own message
  instead of hanging on a prompt nobody can see.
* Read operations run with ``GIT_OPTIONAL_LOCKS=0`` so merely viewing
  status never writes the index (no opportunistic refresh) — viewing
  a repo is genuinely read-only.

Honest states, not invented ones: not-a-repo, detached HEAD, unborn
branch (no commits yet), no upstream, no remotes, merge/rebase in
progress and unmerged (conflicted) paths are all reported as data.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

from .chat import folders

# Caps. Status of a huge dirty tree, a giant diff and a chatty push all
# stay bounded; `truncated` flags tell the UI the truth about it.
_STATUS_MAX_BYTES = 2_000_000
_DIFF_MAX_BYTES = 400_000
_LOG_MAX_BYTES = 512_000
_OUTPUT_MAX_BYTES = 64_000
_FILES_RETURNED = 500
_LOG_DEFAULT = 30
_LOG_MAX = 100

_READ_TIMEOUT = 15
_WRITE_TIMEOUT = 30
_REMOTE_TIMEOUT = 60

_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class GitError(Exception):
    """An error the API layer should surface verbatim (status + detail)."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _env(*, write: bool) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    # Never let a pager or editor block a request.
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_EDITOR"] = "true"
    env["EDITOR"] = "true"
    if not write:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run(cwd: str, args: list[str], *, timeout: int = _READ_TIMEOUT,
         max_bytes: int = _OUTPUT_MAX_BYTES,
         write: bool = False) -> tuple[int, bytes, bytes, bool]:
    """Run ``git -C cwd <args>``; return (rc, stdout, stderr, truncated).

    stdout/stderr are drained on threads and capped while reading: once
    the cap is passed the process is killed rather than letting it
    produce unbounded output into memory.
    """
    argv = ["git", "-C", cwd, *args]
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, env=_env(write=write))
    except FileNotFoundError:
        raise GitError(500, "git is not installed on this machine") from None
    except OSError as exc:
        raise GitError(500, f"could not run git: {exc.strerror or exc}") from None

    bufs: dict[str, bytearray] = {"out": bytearray(), "err": bytearray()}
    truncated = {"hit": False}

    def drain(stream, key: str, cap: int) -> None:
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                room = cap - len(bufs[key])
                if room > 0:
                    bufs[key].extend(chunk[:room])
                if len(chunk) > room:
                    truncated["hit"] = True
                    proc.kill()
                    break
        except (OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=drain, args=(proc.stdout, "out", max_bytes),
                         daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, "err",
                                             _OUTPUT_MAX_BYTES),
                         daemon=True),
    ]
    for t in threads:
        t.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise GitError(504, f"git {' '.join(args[:1])} timed out "
                            f"after {timeout}s") from None
    for t in threads:
        t.join(timeout=2)
    return rc, bytes(bufs["out"]), bytes(bufs["err"]), truncated["hit"]


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _tail(raw: bytes, limit: int = 4000) -> str:
    """Last lines of git output for display (push/pull/commit results)."""
    s = _text(raw).strip()
    return s[-limit:] if len(s) > limit else s


# ---------------------------------------------------------------------------
# Repo resolution / validation
# ---------------------------------------------------------------------------

def resolve_repo(raw_path: str) -> dict[str, Any]:
    """Validate a client path and describe its repo (or honest non-repo).

    Returns {is_repo: False, path, display, name} for a real folder that
    is not inside a worktree; raises GitError(400) for a path that does
    not exist / is not a folder.
    """
    try:
        path = folders.validate_folder(raw_path)
    except ValueError as exc:
        raise GitError(400, str(exc)) from None
    rc, out, _err, _t = _run(
        path, ["rev-parse", "--show-toplevel", "--is-inside-work-tree",
               "--git-dir"])
    info: dict[str, Any] = {
        "path": path,
        "name": os.path.basename(path) or path,
        "display": folders.display_path(path),
        "is_repo": False,
    }
    if rc != 0:
        return info
    lines = _text(out).strip().splitlines()
    if len(lines) < 2 or lines[1].strip() != "true":
        # Bare repo or inside .git itself: not a worktree we can panel.
        return info
    toplevel = lines[0].strip()
    try:
        toplevel = str(Path(toplevel).resolve(strict=True))
    except OSError:
        return info
    info.update({
        "is_repo": True,
        "root": toplevel,
        "root_name": os.path.basename(toplevel) or toplevel,
        "root_display": folders.display_path(toplevel),
    })
    return info


def require_repo(raw_path: str) -> str:
    """Worktree root for a mutating/diff/log call, or raise."""
    info = resolve_repo(raw_path)
    if not info["is_repo"]:
        raise GitError(400, f"not a git repository: {info['display']}")
    return info["root"]


def _validate_files(root: str, files: list[str]) -> list[str]:
    """Repo-relative file paths, lexically contained in the worktree."""
    if not files:
        raise GitError(400, "no files given")
    if len(files) > 500:
        raise GitError(400, "too many files in one request (max 500)")
    out: list[str] = []
    for raw in files:
        f = (raw or "").strip()
        if (not f or len(f) > 4096 or "\x00" in f or os.path.isabs(f)
                or f.startswith("~")):
            raise GitError(400, f"invalid file path: {raw!r}")
        parts = f.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise GitError(400, f"invalid file path: {raw!r}")
        # Lexical containment (not realpath: a tracked symlink may point
        # outside the tree and staging the link itself is legitimate).
        joined = os.path.normpath(os.path.join(root, f))
        if joined != root and not joined.startswith(root.rstrip("/") + "/"):
            raise GitError(400, f"file path escapes the repository: {raw!r}")
        if f not in out:
            out.append(f)
    return out


def _literal(files: list[str]) -> list[str]:
    return [f":(literal){f}" for f in files]


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

def _parse_status(raw: bytes) -> dict[str, Any]:
    """Parse `git status --porcelain=v2 --branch -z` output."""
    branch: dict[str, Any] = {
        "head": None, "oid": None, "upstream": None,
        "ahead": None, "behind": None, "detached": False, "unborn": False,
    }
    entries: list[dict[str, Any]] = []
    fields = raw.split(b"\x00")
    i = 0
    while i < len(fields):
        rec = fields[i].decode("utf-8", errors="replace")
        i += 1
        if not rec:
            continue
        if rec.startswith("# "):
            key, _, value = rec[2:].partition(" ")
            value = value.strip()
            if key == "branch.oid":
                branch["oid"] = None if value == "(initial)" else value
                branch["unborn"] = value == "(initial)"
            elif key == "branch.head":
                if value.startswith("(detached"):
                    branch["detached"] = True
                    branch["head"] = None
                else:
                    branch["head"] = value
            elif key == "branch.upstream":
                branch["upstream"] = value or None
            elif key == "branch.ab":
                m = re.match(r"\+(\d+) -(\d+)", value)
                if m:
                    branch["ahead"] = int(m.group(1))
                    branch["behind"] = int(m.group(2))
            continue
        kind = rec[0]
        if kind in ("1", "2"):
            # 1 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <path>
            # 2 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <score> <path> NUL <orig>
            parts = rec.split(" ", 8 if kind == "1" else 9)
            if len(parts) < (9 if kind == "1" else 10):
                continue
            xy = parts[1]
            path = parts[8] if kind == "1" else parts[9]
            entry: dict[str, Any] = {
                "path": path, "index": xy[0], "worktree": xy[1],
                "orig_path": None, "conflict": False, "untracked": False,
            }
            if kind == "2" and i < len(fields):
                entry["orig_path"] = fields[i].decode(
                    "utf-8", errors="replace")
                i += 1
            entries.append(entry)
        elif kind == "u":
            # u <XY> <sub> <m1> <m2> <m3> <h1> <h2> <h3> <path>
            parts = rec.split(" ", 10)
            if len(parts) < 11:
                continue
            entries.append({
                "path": parts[10], "index": parts[1][0],
                "worktree": parts[1][1], "orig_path": None,
                "conflict": True, "untracked": False,
            })
        elif kind == "?":
            entries.append({
                "path": rec[2:], "index": "?", "worktree": "?",
                "orig_path": None, "conflict": False, "untracked": True,
            })
        # "!" ignored entries are never requested.
    return {"branch": branch, "entries": entries}


def _counts(entries: list[dict[str, Any]]) -> dict[str, int]:
    staged = sum(1 for e in entries
                 if not e["untracked"] and not e["conflict"]
                 and e["index"] not in (".", "?", " "))
    unstaged = sum(1 for e in entries
                   if not e["untracked"] and not e["conflict"]
                   and e["worktree"] not in (".", "?", " "))
    untracked = sum(1 for e in entries if e["untracked"])
    conflicts = sum(1 for e in entries if e["conflict"])
    return {
        "staged": staged, "unstaged": unstaged, "untracked": untracked,
        "conflicts": conflicts, "total": len(entries),
        "dirty": len(entries) > 0,
    }


def _operation_state(root: str) -> str | None:
    """merge/rebase/cherry-pick in progress, from the git dir markers."""
    rc, out, _e, _t = _run(root, ["rev-parse", "--git-dir"])
    if rc != 0:
        return None
    git_dir = _text(out).strip()
    if not os.path.isabs(git_dir):
        git_dir = os.path.join(root, git_dir)
    for marker, label in (("MERGE_HEAD", "merge"),
                          ("rebase-merge", "rebase"),
                          ("rebase-apply", "rebase"),
                          ("CHERRY_PICK_HEAD", "cherry-pick"),
                          ("REVERT_HEAD", "revert")):
        if os.path.exists(os.path.join(git_dir, marker)):
            return label
    return None


def _remotes(root: str) -> list[str]:
    rc, out, _e, _t = _run(root, ["remote"])
    if rc != 0:
        return []
    return [ln.strip() for ln in _text(out).splitlines() if ln.strip()][:20]


def status(raw_path: str) -> dict[str, Any]:
    """Full panel status; a non-repo folder is data, not an error."""
    info = resolve_repo(raw_path)
    if not info["is_repo"]:
        return {**info, "branch": None, "files": [], "counts": None,
                "remotes": [], "operation": None, "truncated": False}
    root = info["root"]
    rc, out, err, truncated = _run(
        root, ["status", "--porcelain=v2", "--branch", "-z",
               "--untracked-files=normal"],
        max_bytes=_STATUS_MAX_BYTES)
    if rc != 0 and not out:
        raise GitError(500, _tail(err) or "git status failed")
    parsed = _parse_status(out)
    entries = parsed["entries"]
    counts = _counts(entries)
    return {
        **info,
        "branch": parsed["branch"],
        "files": entries[:_FILES_RETURNED],
        "files_truncated": truncated or len(entries) > _FILES_RETURNED,
        "counts": counts,
        "remotes": _remotes(root),
        "operation": _operation_state(root),
        "truncated": truncated,
    }


def summary(raw_path: str) -> dict[str, Any]:
    """Lite status for repo pickers / the Overview git card."""
    try:
        st = status(raw_path)
    except GitError:
        info = {"path": raw_path, "is_repo": False}
        try:
            info = resolve_repo(raw_path)
        except GitError:
            pass
        return {**info, "branch": None, "counts": None}
    return {
        "path": st["path"], "name": st["name"], "display": st["display"],
        "is_repo": st["is_repo"],
        "root": st.get("root"), "root_name": st.get("root_name"),
        "root_display": st.get("root_display"),
        "branch": st["branch"], "counts": st["counts"],
        "operation": st["operation"],
    }


# ---------------------------------------------------------------------------
# Log / diff
# ---------------------------------------------------------------------------

def log(raw_path: str, limit: int = _LOG_DEFAULT) -> dict[str, Any]:
    root = require_repo(raw_path)
    limit = max(1, min(int(limit or _LOG_DEFAULT), _LOG_MAX))
    fmt = "%H%x1f%h%x1f%s%x1f%an%x1f%aI%x1e"
    rc, out, err, truncated = _run(
        root, ["log", f"-n{limit}", f"--format={fmt}"],
        max_bytes=_LOG_MAX_BYTES)
    if rc != 0:
        # Unborn branch: no commits yet is a state, not a failure.
        if "does not have any commits" in _text(err) or \
                "bad default revision" in _text(err) or \
                "unknown revision" in _text(err):
            return {"commits": [], "unborn": True, "truncated": False}
        raise GitError(500, _tail(err) or "git log failed")
    commits = []
    for rec in _text(out).split("\x1e"):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        parts = rec.split("\x1f")
        if len(parts) != 5:
            continue
        commits.append({
            "hash": parts[0], "short": parts[1], "subject": parts[2],
            "author": parts[3], "date": parts[4],
        })
    return {"commits": commits, "unborn": False, "truncated": truncated}


def diff(raw_path: str, file: str, *, staged: bool) -> dict[str, Any]:
    root = require_repo(raw_path)
    rel = _validate_files(root, [file.rstrip("/")])[0]
    if os.path.isdir(os.path.join(root, rel)):
        # Untracked directories collapse to one status entry; there is
        # no single-file diff for them. Say so instead of erroring.
        return {"path": rel, "staged": staged, "tracked": False,
                "diff": "", "binary": False, "truncated": False,
                "note": "Untracked directory — stage it to include its "
                        "files, or pick a file inside it."}
    # Untracked files have no index entry to diff against: --no-index
    # against /dev/null renders the whole file as an addition.
    rc, out, _e, _t = _run(
        root, ["ls-files", "--error-unmatch", "--", *_literal([rel])])
    tracked = rc == 0
    if not tracked and not staged:
        rc, out, err, truncated = _run(
            root, ["diff", "--no-index", "--", "/dev/null", rel],
            max_bytes=_DIFF_MAX_BYTES)
        # --no-index exits 1 when files differ: that is the diff.
        if rc not in (0, 1):
            raise GitError(400, _tail(err) or "could not diff that file")
    else:
        args = ["diff", "--no-color"]
        if staged:
            args.append("--cached")
        # Include a rename's origin path so git renders the rename
        # instead of a delete plus an unrelated new file.
        targets = [rel]
        for e in status(root)["files"]:
            if e["path"] == rel and e.get("orig_path"):
                targets.append(e["orig_path"])
                break
        args += ["--", *_literal(targets)]
        rc, out, err, truncated = _run(root, args,
                                       max_bytes=_DIFF_MAX_BYTES)
        if rc != 0:
            raise GitError(500, _tail(err) or "git diff failed")
    text = _text(out)
    return {
        "path": rel, "staged": staged, "tracked": tracked,
        "diff": text, "binary": "Binary files" in text,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Mutations
# ---------------------------------------------------------------------------

def _mutate(root: str, args: list[str], *, timeout: int = _WRITE_TIMEOUT,
            what: str) -> str:
    rc, out, err, _t = _run(root, args, timeout=timeout,
                            max_bytes=_OUTPUT_MAX_BYTES, write=True)
    if rc != 0:
        detail = _tail(err) or _tail(out) or f"git {what} failed"
        raise GitError(400, detail)
    return _tail(out) or _tail(err)


def stage(raw_path: str, files: list[str] | None, *, all: bool) -> dict:
    root = require_repo(raw_path)
    if all:
        _mutate(root, ["add", "-A", "--", "."], what="add")
        return {"ok": True, "staged": "all"}
    rels = _validate_files(root, files or [])
    # Renames: staging the new path alone leaves the old path's deletion
    # unstaged, so include orig paths the status reports for these files.
    st = status(root)
    extra = [e["orig_path"] for e in st["files"]
             if e["path"] in rels and e.get("orig_path")]
    targets = rels + [p for p in extra if p not in rels]
    _mutate(root, ["add", "--", *_literal(targets)], what="add")
    return {"ok": True, "staged": rels}


def unstage(raw_path: str, files: list[str] | None, *, all: bool) -> dict:
    root = require_repo(raw_path)
    st = status(root)
    unborn = bool(st["branch"] and st["branch"]["unborn"])
    if all:
        if unborn:
            _mutate(root, ["rm", "-r", "--cached", "-q", "--", "."],
                    what="rm --cached")
        else:
            _mutate(root, ["restore", "--staged", "--", "."],
                    what="restore")
        return {"ok": True, "unstaged": "all"}
    rels = _validate_files(root, files or [])
    extra = [e["orig_path"] for e in st["files"]
             if e["path"] in rels and e.get("orig_path")]
    targets = rels + [p for p in extra if p not in rels]
    if unborn:
        _mutate(root, ["rm", "--cached", "-q", "--", *_literal(targets)],
                what="rm --cached")
    else:
        _mutate(root, ["restore", "--staged", "--", *_literal(targets)],
                what="restore")
    return {"ok": True, "unstaged": rels}


def commit(raw_path: str, message: str) -> dict:
    root = require_repo(raw_path)
    msg = (message or "").strip()
    if not msg:
        raise GitError(400, "commit message is empty")
    if len(msg) > 4000 or "\x00" in msg:
        raise GitError(400, "commit message is too long")
    st = status(root)
    counts = st["counts"] or {}
    if counts.get("conflicts"):
        raise GitError(400, "unresolved merge conflicts — resolve them "
                            "before committing")
    if not counts.get("staged"):
        raise GitError(400, "nothing staged to commit")
    output = _mutate(root, ["commit", "-m", msg], what="commit")
    rc, out, _e, _t = _run(root, ["rev-parse", "--short", "HEAD"])
    return {"ok": True, "output": output,
            "hash": _text(out).strip() if rc == 0 else None}


def push(raw_path: str, *, confirm: bool, set_upstream: bool) -> dict:
    root = require_repo(raw_path)
    if not confirm:
        raise GitError(400, "push requires explicit confirmation")
    st = status(root)
    branch = st["branch"] or {}
    if branch.get("detached"):
        raise GitError(400, "detached HEAD — check out a branch before "
                            "pushing")
    if branch.get("unborn"):
        raise GitError(400, "no commits yet — commit before pushing")
    head = branch.get("head") or ""
    if not _BRANCH_RE.match(head):
        raise GitError(400, f"refusing to push unusual branch name: {head!r}")
    if branch.get("upstream"):
        args = ["push"]
    elif set_upstream:
        remotes = st["remotes"]
        if not remotes:
            raise GitError(400, "no remotes configured — add a remote "
                                "before pushing")
        remote = "origin" if "origin" in remotes else remotes[0]
        args = ["push", "-u", remote, head]
    else:
        raise GitError(400, f"branch '{head}' has no upstream — confirm "
                            "with set-upstream to push it to a remote")
    output = _mutate(root, args, timeout=_REMOTE_TIMEOUT, what="push")
    return {"ok": True, "output": output or "push complete",
            "branch": head, "upstream": branch.get("upstream")}


def pull(raw_path: str) -> dict:
    root = require_repo(raw_path)
    st = status(root)
    branch = st["branch"] or {}
    if branch.get("detached"):
        raise GitError(400, "detached HEAD — check out a branch before "
                            "pulling")
    if not branch.get("upstream"):
        raise GitError(400, "branch has no upstream to pull from")
    if st["operation"]:
        raise GitError(400, f"a {st['operation']} is already in progress")
    # Fast-forward only: a dashboard pull must never silently create a
    # merge commit or drop the user into conflict resolution. Diverged
    # branches get git's honest refusal, surfaced verbatim.
    output = _mutate(root, ["pull", "--ff-only"],
                     timeout=_REMOTE_TIMEOUT, what="pull")
    return {"ok": True, "output": output or "already up to date"}

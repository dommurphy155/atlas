"""`atlas resume` / `atlas --resume` — find and resume agent sessions.

Why this exists: sessions started from the Atlas dashboard are invisible
in the harnesses' own resume pickers, even in the folder they started
in. They are not saved elsewhere — each harness writes its normal
native store — but the pickers filter out non-interactive sessions:

* Claude Code: dashboard turns run ``claude -p --input-format
  stream-json``, so transcripts in ``~/.claude/projects/<cwd-slug>/``
  carry ``entrypoint: "sdk-cli"`` (interactive ones say ``"cli"``) and
  the ``claude --resume`` picker hides them. ``claude --resume <id>``
  still works when you know the id.
* Codex: dashboard turns run ``codex app-server`` / ``codex exec``;
  ``codex resume`` hides non-interactive sessions unless
  ``--include-non-interactive`` is passed.
* Hermes: dashboard turns run ACP / ``chat -q`` (source ``oneshot``)
  and live in ``~/.hermes/state.db``; Atlas discovery only scanned
  ``~/.hermes/sessions/*.json`` request dumps, so they never listed.
* OpenCode / Pi: sessions are in the native DB / per-cwd slug dirs,
  but their pickers are scoped to the current project/folder slug, so
  a session whose folder moved (or that Atlas relocated) disappears.

So Atlas scans every store itself, read-only, merges in the
dashboard's own ``chat_session`` rows (agent + agent_ref + cwd +
title — the authoritative record of dashboard-created sessions), and
launches the harness's native resume-by-id command in the session's
folder. Nothing is written, moved or deleted: no data loss, and the
native transcript stays the single copy.

Usage:
    atlas --resume                 picker for sessions in this folder
    atlas resume [agent]           same, optionally one agent
    atlas resume --all             every folder, newest first
    atlas resume --list [--json]   list only (scriptable)
    atlas resume <id-or-prefix>     resume that session directly
    atlas resume <id> --print      print the launch command, don't run
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

AGENTS = ("claude", "codex", "hermes", "opencode", "pi")
_HEAD_LINES = 400
_TITLE_MAX = 72


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _truncate(text: str, limit: int = _TITLE_MAX) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in (
                    "text", "input_text", "output_text"):
                piece = block.get("text")
                if isinstance(piece, str):
                    parts.append(piece)
        return "\n".join(p for p in parts if p)
    return ""


def _is_real_prompt(text: str) -> bool:
    text = text.strip()
    if not text:
        return False
    # Harness-injected preambles are not the user's first prompt.
    return not text.startswith(("<", "[Workspace::", "Caveat:", "# AGENTS",
                                "# CLAUDE", "You are "))


def _head_records(path: Path, budget: int = _HEAD_LINES):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for index, line in enumerate(fh):
                if index >= budget:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


def _mtime(path: Path) -> int:
    try:
        return int(path.stat().st_mtime)
    except OSError:
        return 0


def _session(agent: str, sid: str, *, title: str = "", cwd: str = "",
             updated_at: int = 0, source: str = "native",
             path: str = "") -> dict[str, Any]:
    return {"agent": agent, "id": sid, "title": _truncate(title) or sid,
            "cwd": cwd or "", "updated_at": int(updated_at or 0),
            "source": source, "path": path}


def _ro_db(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _env_path(env: dict[str, str], name: str) -> Path | None:
    value = (env.get(name) or "").strip()
    return Path(value).expanduser() if value else None


# ---------------------------------------------------------------------------
# native stores (read-only; env overrides honoured exactly as the
# harnesses themselves honour them, so a relocated store still scans)
# ---------------------------------------------------------------------------

def _claude_sessions(home: Path, env: dict[str, str]) -> list[dict]:
    base = _env_path(env, "CLAUDE_CONFIG_DIR") or home / ".claude"
    root = base / "projects"
    out = []
    try:
        project_dirs = [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return out
    for pdir in project_dirs:
        try:
            files = [f for f in pdir.iterdir() if f.suffix == ".jsonl"]
        except OSError:
            continue
        for path in files:
            cwd = title = ""
            for record in _head_records(path):
                if not cwd and isinstance(record.get("cwd"), str):
                    cwd = record["cwd"]
                if title or record.get("type") != "user" \
                        or record.get("isSidechain"):
                    continue
                message = record.get("message") or {}
                if message.get("role") != "user":
                    continue
                text = _text_of(message.get("content")).strip()
                if _is_real_prompt(text):
                    title = text
                if title and cwd:
                    break
            out.append(_session("claude", path.stem, title=title, cwd=cwd,
                                updated_at=_mtime(path), path=str(path)))
    return out


def _codex_sessions(home: Path, env: dict[str, str]) -> list[dict]:
    base = _env_path(env, "CODEX_HOME") or home / ".codex"
    root = base / "sessions"
    titles: dict[str, str] = {}
    index = base / "session_index.jsonl"
    if index.is_file():
        for record in _head_records(index, budget=100_000):
            sid = record.get("id") or record.get("session_id")
            name = record.get("thread_name") or record.get("title")
            if isinstance(sid, str) and isinstance(name, str) and name.strip():
                titles[sid] = name
    out = []
    try:
        files = list(root.rglob("rollout-*.jsonl"))
    except OSError:
        return out
    for path in files:
        sid = cwd = title = ""
        for record in _head_records(path):
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if not sid:
                value = payload.get("session_id") or payload.get("id")
                if isinstance(value, str) and value:
                    sid = value
            if not cwd and isinstance(payload.get("cwd"), str):
                cwd = payload["cwd"]
            if title:
                continue
            if payload.get("type") == "message" \
                    and payload.get("role") == "user":
                text = _text_of(payload.get("content")).strip()
                if _is_real_prompt(text):
                    title = text
            elif payload.get("type") == "user_message":
                text = str(payload.get("message") or "").strip()
                if _is_real_prompt(text):
                    title = text
            if sid and cwd and title:
                break
        sid = sid or path.stem
        out.append(_session("codex", sid, title=titles.get(sid) or title,
                            cwd=cwd, updated_at=_mtime(path),
                            path=str(path)))
    return out


def _hermes_sessions(home: Path, env: dict[str, str]) -> list[dict]:
    base = _env_path(env, "HERMES_HOME") or home / ".hermes"
    out: dict[str, dict] = {}
    # The real store: state.db `sessions` (CLI, ACP, oneshot, gateway…).
    conn = _ro_db(base / "state.db")
    if conn is not None:
        try:
            cols = _columns(conn, "sessions")
            if {"id", "cwd"} <= cols:
                title_col = "title" if "title" in cols else "''"
                started = "started_at" if "started_at" in cols else "0"
                activity = ("last_activity_at"
                            if "last_activity_at" in cols else "NULL")
                where = []
                if "hidden" in cols:
                    where.append("COALESCE(hidden,0)=0")
                if "archived" in cols:
                    where.append("COALESCE(archived,0)=0")
                sql = (f"SELECT id, {title_col}, cwd, {started}, {activity} "
                       f"FROM sessions"
                       + (" WHERE " + " AND ".join(where) if where else "")
                       + " ORDER BY COALESCE(last_activity_at, started_at) "
                         "DESC LIMIT 1000"
                       if "last_activity_at" in cols and "started_at" in cols
                       else f"SELECT id, {title_col}, cwd, {started}, "
                            f"{activity} FROM sessions LIMIT 1000")
                for sid, title, cwd, started_at, last in conn.execute(sql):
                    if not sid:
                        continue
                    updated = int(last or started_at or 0)
                    out[str(sid)] = _session(
                        "hermes", str(sid), title=str(title or ""),
                        cwd=str(cwd or ""), updated_at=updated,
                        path=str(base / "state.db"))
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    # Legacy request dumps beside it (pre-state.db sessions); never let a
    # dump shadow the live row for the same id.
    dumps = base / "sessions"
    try:
        files = [p for p in dumps.glob("*.json")
                 if p.name not in ("sessions.json", "index.json")]
    except OSError:
        files = []
    for path in files:
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                continue
            data = json.loads(path.read_text(encoding="utf-8",
                                             errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        sid = data.get("session_id")
        sid = sid if isinstance(sid, str) and sid else path.stem
        if sid in out:
            continue
        out[sid] = _session("hermes", sid, updated_at=_mtime(path),
                            path=str(path))
    return list(out.values())


def _opencode_sessions(home: Path, env: dict[str, str]) -> list[dict]:
    xdg = _env_path(env, "XDG_DATA_HOME") or home / ".local" / "share"
    conn = _ro_db(xdg / "opencode" / "opencode.db")
    if conn is None:
        return []
    found: dict[str, dict] = {}
    try:
        tables = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        # v2 first (live store on a migrated DB), then v1 rows the
        # dashboard's `opencode run` may have written — either way the
        # session must list; dedupe keeps the v2 copy.
        for table in ("session_v2", "session"):
            if table not in tables:
                continue
            cols = _columns(conn, table)
            if not {"id", "directory"} <= cols:
                continue
            where = ["parent_id IS NULL"] if "parent_id" in cols else []
            if "time_archived" in cols:
                where.append("time_archived IS NULL")
            sql = (f"SELECT id, directory, title, time_updated FROM {table}"
                   + (" WHERE " + " AND ".join(where) if where else "")
                   + " ORDER BY time_updated DESC LIMIT 1000")
            try:
                rows = conn.execute(sql).fetchall()
            except sqlite3.Error:
                continue
            for sid, directory, title, updated in rows:
                if sid and str(sid) not in found:
                    found[str(sid)] = _session(
                        "opencode", str(sid), title=str(title or ""),
                        cwd=str(directory or ""),
                        updated_at=int((updated or 0) / 1000),
                        path=str(xdg / "opencode" / "opencode.db"))
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return list(found.values())


def _pi_sessions(home: Path, env: dict[str, str]) -> list[dict]:
    base = _env_path(env, "PI_CODING_AGENT_DIR") or home / ".pi" / "agent"
    root = base / "sessions"
    out = []
    try:
        files = [p for p in root.glob("*/*.jsonl") if p.is_file()]
    except OSError:
        return out
    for path in files:
        sid = cwd = title = ""
        for record in _head_records(path):
            if record.get("type") == "session":
                sid = str(record.get("id") or sid)
                cwd = str(record.get("cwd") or cwd)
            elif record.get("type") == "message" and not title:
                message = record.get("message") or {}
                if message.get("role") == "user":
                    text = _text_of(message.get("content")).strip()
                    if _is_real_prompt(text):
                        title = text
            if sid and title:
                break
        if sid:
            out.append(_session("pi", sid, title=title, cwd=cwd,
                                updated_at=_mtime(path), path=str(path)))
    return out


_NATIVE = {"claude": _claude_sessions, "codex": _codex_sessions,
           "hermes": _hermes_sessions, "opencode": _opencode_sessions,
           "pi": _pi_sessions}


# ---------------------------------------------------------------------------
# dashboard rows — authoritative for dashboard-created sessions, including
# ones whose native picker entry is filtered or whose folder moved
# ---------------------------------------------------------------------------

def dashboard_db_path(repo_root: Path | None,
                      env: dict[str, str]) -> Path | None:
    explicit = _env_path(env, "DASHBOARD_DB")
    if explicit:
        return explicit
    data = _env_path(env, "DASHBOARD_DATA_DIR")
    if data:
        return data / "atlas.db"
    atlas_data = _env_path(env, "ATLAS_DATA_DIR")
    if atlas_data:
        return atlas_data / "dashboard" / "atlas.db"
    if repo_root is not None:
        return repo_root / "data" / "dashboard" / "atlas.db"
    return None


def _dashboard_sessions(repo_root: Path | None,
                        env: dict[str, str]) -> list[dict]:
    path = dashboard_db_path(repo_root, env)
    if path is None:
        return []
    conn = _ro_db(path)
    if conn is None:
        return []
    out = []
    try:
        cols = _columns(conn, "chat_session")
        if not {"agent", "agent_ref", "cwd"} <= cols:
            return []
        title = "title" if "title" in cols else "''"
        updated = "updated_at" if "updated_at" in cols else "0"
        rows = conn.execute(
            f"SELECT agent, agent_ref, {title}, cwd, {updated} "
            "FROM chat_session WHERE agent_ref IS NOT NULL "
            "AND agent_ref != ''").fetchall()
        for agent, ref, title_text, cwd, updated_at in rows:
            agent = str(agent or "").strip().lower()
            if agent not in AGENTS or not ref:
                continue
            out.append(_session(agent, str(ref),
                                title=str(title_text or ""),
                                cwd=str(cwd or ""),
                                updated_at=int(updated_at or 0),
                                source="dashboard"))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return out


def discover_sessions(home: Path | None = None,
                      repo_root: Path | None = None,
                      env: dict[str, str] | None = None,
                      agent: str = "") -> list[dict]:
    """All resumable sessions, newest first, deduped by (agent, id).

    Dashboard rows win title/cwd (the folder Atlas last ran the session
    in); the native record contributes its file path (Pi needs the
    exact file) and whichever fields the dashboard row lacks.
    """
    home = home or Path.home()
    env = dict(os.environ if env is None else env)
    if repo_root is None:
        # atlas/bin/resume_cli.py -> repo root, when run from a checkout.
        candidate = Path(__file__).resolve().parents[2]
        repo_root = candidate if (candidate / "proxy").is_dir() else None
    merged: dict[tuple[str, str], dict] = {}
    agents = (agent,) if agent in AGENTS else AGENTS
    for name in agents:
        try:
            native = _NATIVE[name](home, env)
        except Exception:  # noqa: BLE001 — one broken store, not the list
            native = []
        for sess in native:
            merged[(name, sess["id"])] = sess
    for sess in _dashboard_sessions(repo_root, env):
        if agent and sess["agent"] != agent:
            continue
        key = (sess["agent"], sess["id"])
        native = merged.get(key)
        if native is None:
            merged[key] = sess
            continue
        merged[key] = {
            **native,
            "title": sess["title"] if sess["title"] != sess["id"]
                     else native["title"],
            "cwd": sess["cwd"] or native["cwd"],
            "updated_at": max(sess["updated_at"], native["updated_at"]),
            "source": "dashboard+native",
        }
    return sorted(merged.values(),
                  key=lambda s: s["updated_at"], reverse=True)


# ---------------------------------------------------------------------------
# launch
# ---------------------------------------------------------------------------

def find_binary(agent: str, home: Path | None = None,
                which=shutil.which) -> str | None:
    found = which(agent)
    if found:
        return found
    home = home or Path.home()
    for directory in (home / ".local" / "bin", home / ".opencode" / "bin",
                      home / ".npm-global" / "bin"):
        candidate = directory / agent
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def resume_argv(session: dict, binary: str) -> list[str]:
    """Native resume-by-id argv (bypasses every picker filter)."""
    agent, sid = session["agent"], session["id"]
    if agent == "claude":
        return [binary, "--resume", sid]
    if agent == "codex":
        # Dashboard threads are non-interactive; without this flag the
        # picker/--last hide them (by-id resume accepts it too).
        return [binary, "resume", "--include-non-interactive", sid]
    if agent == "hermes":
        return [binary, "--resume", sid]
    if agent == "opencode":
        return [binary, "--session", sid]
    if agent == "pi":
        # --session-id only searches the current folder's slug; the
        # exact file resumes from anywhere (folder may have moved).
        if session.get("path") and os.path.isfile(session["path"]):
            return [binary, "--session", session["path"]]
        return [binary, "--session-id", sid]
    raise ValueError(f"unknown agent {agent!r}")


def _launch(session: dict, *, print_only: bool = False,
            home: Path | None = None, stdout=None) -> int:
    binary = find_binary(session["agent"], home)
    if not binary:
        print(f"atlas resume: {session['agent']} binary not found on PATH "
              f"or in ~/.local/bin — install it or run "
              f"`atlas setup {session['agent']}` first", file=sys.stderr)
        return 1
    argv = resume_argv(session, binary)
    cwd = session.get("cwd") or ""
    if print_only:
        print(json.dumps({"argv": argv, "cwd": cwd or str(Path.cwd())}),
              file=stdout or sys.stdout)
        return 0
    if cwd and os.path.isdir(cwd):
        os.chdir(cwd)
    env = dict(os.environ)
    local_bin = str((home or Path.home()) / ".local" / "bin")
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
    os.execvpe(argv[0], argv, env)
    return 1  # unreachable; exec either replaces us or raises


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_USAGE = """usage: atlas resume [agent] [options]   (alias: atlas --resume)

List and resume Claude/Codex/Hermes/OpenCode/Pi sessions — including
dashboard-created ones the native pickers hide — newest first.

  agent            claude | codex | hermes | opencode | pi (default: all)
  <id-or-prefix>   resume that session directly
  --all            every folder (default: sessions started in this folder)
  --cwd DIR        sessions started in DIR instead of the current folder
  --list           list only, never launch
  --json           machine-readable list (implies --list)
  --print          with an id: print the launch command as JSON, don't run
  --limit N        show at most N sessions (default 30)
"""


def _format(session: dict, index: int) -> str:
    when = (time.strftime("%Y-%m-%d %H:%M",
                          time.localtime(session["updated_at"]))
            if session["updated_at"] else "unknown time")
    origin = "dashboard" if session["source"].startswith("dashboard") \
        else "native"
    return (f"{index:>3}. [{session['agent']}] {session['title']}\n"
            f"     {when} · {origin} · {session['cwd'] or '(no folder)'}"
            f" · {session['id']}")


def dispatch(args, *, home: Path | None = None,
             repo_root: Path | None = None,
             env: dict[str, str] | None = None,
             stdin=None, stdout=None) -> int:
    """`atlas resume` entry point; args is the remainder list."""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    argv = list(args or [])
    agent = ""
    wanted_id = ""
    show_all = list_only = as_json = print_only = False
    cwd_filter: str | None = None
    limit = 30
    index = 0
    while index < len(argv):
        arg = argv[index]
        index += 1
        if arg in ("-h", "--help", "help"):
            print(_USAGE, file=stdout)
            return 0
        elif arg == "--all":
            show_all = True
        elif arg == "--list":
            list_only = True
        elif arg == "--json":
            as_json = list_only = True
        elif arg == "--print":
            print_only = True
        elif arg == "--cwd" and index < len(argv):
            cwd_filter = argv[index]
            index += 1
        elif arg.startswith("--cwd="):
            cwd_filter = arg.split("=", 1)[1]
        elif arg == "--limit" and index < len(argv):
            try:
                limit = max(1, int(argv[index]))
            except ValueError:
                print("atlas resume: --limit needs a number",
                      file=sys.stderr)
                return 2
            index += 1
        elif arg.startswith("--limit="):
            try:
                limit = max(1, int(arg.split("=", 1)[1]))
            except ValueError:
                print("atlas resume: --limit needs a number",
                      file=sys.stderr)
                return 2
        elif arg in AGENTS and not agent:
            agent = arg
        elif not arg.startswith("-") and not wanted_id:
            wanted_id = arg
        else:
            print(f"atlas resume: unknown argument {arg!r}\n{_USAGE}",
                  file=sys.stderr)
            return 2

    sessions = discover_sessions(home=home, repo_root=repo_root, env=env,
                                 agent=agent)

    if wanted_id:
        matches = [s for s in sessions if s["id"] == wanted_id] or \
                  [s for s in sessions if s["id"].startswith(wanted_id)]
        if not matches:
            print(f"atlas resume: no session matching {wanted_id!r} "
                  f"(searched dashboard + native stores"
                  f"{' for ' + agent if agent else ''})", file=sys.stderr)
            return 1
        if len(matches) > 1:
            print(f"atlas resume: {wanted_id!r} matches "
                  f"{len(matches)} sessions — use a longer id:",
                  file=sys.stderr)
            for i, sess in enumerate(matches, 1):
                print(_format(sess, i), file=sys.stderr)
            return 1
        if list_only and not print_only:
            matches = matches[:limit]
        else:
            return _launch(matches[0], print_only=print_only, home=home,
                           stdout=stdout)
    else:
        if not show_all:
            target = os.path.realpath(cwd_filter or os.getcwd())
            matches = [s for s in sessions
                       if s["cwd"] and os.path.realpath(s["cwd"]) == target]
            if not matches and not list_only:
                # Folder-scoped picker would be empty; say so and show
                # the all-folders list rather than dead-ending (the
                # exact confusion this command exists to fix).
                print(f"No sessions started in {target}. "
                      f"Showing all folders (atlas resume --all):",
                      file=stdout)
                matches = sessions
        else:
            matches = sessions
        matches = matches[:limit]

    if as_json:
        print(json.dumps(matches, indent=2), file=stdout)
        return 0
    if not matches:
        print("No resumable sessions found in the dashboard or native "
              "stores.", file=stdout)
        return 1
    for i, sess in enumerate(matches, 1):
        print(_format(sess, i), file=stdout)
    if list_only:
        return 0
    if not stdin.isatty():
        print("\nRe-run in a terminal to pick one, or resume directly: "
              "atlas resume <id>", file=stdout)
        return 0
    try:
        choice = input("\nResume which? [number, Enter to cancel] ").strip()
    except (EOFError, KeyboardInterrupt):
        print(file=stdout)
        return 130
    if not choice:
        return 0
    try:
        picked = matches[int(choice) - 1]
    except (ValueError, IndexError):
        print(f"atlas resume: {choice!r} is not a listed number",
              file=sys.stderr)
        return 2
    return _launch(picked, print_only=print_only, home=home,
                   stdout=stdout)

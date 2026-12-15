"""Git panel backend + Overview harness usage.

All mutation mechanics (stage/commit/push/pull/conflicts) run only in
scratch repos under tmp_path with a local bare remote — never against
the Atlas tree itself.
"""
from __future__ import annotations

import json
import subprocess

import pytest
from _chat_helpers import signed_in_client


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


@pytest.fixture()
def authed(store_env):
    return signed_in_client("pw-Git-Test123!", step_up=True)


def git(cwd, *args, check=True):
    r = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.email=t@example.com",
         "-c", "user.name=Test User", *args],
        capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError(f"git {args} failed: {r.stderr}")
    return r


def make_repo(path, *, commit=True):
    path.mkdir(parents=True)
    git(path, "init", "-b", "main")
    (path / "README.md").write_text("hello\n")
    if commit:
        git(path, "add", "-A")
        git(path, "commit", "-m", "initial commit")
    return path


def status(client, path):
    r = client.get("/api/git/status", params={"path": str(path)})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Status states
# ---------------------------------------------------------------------------

def test_status_not_a_repo_and_missing(authed, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    body = status(authed, plain)
    assert body["is_repo"] is False
    assert body["branch"] is None and body["counts"] is None
    r = authed.get("/api/git/status", params={"path": str(tmp_path / "nope")})
    assert r.status_code == 400
    # Mutations against a non-repo are refused, not improvised.
    r = authed.post("/api/git/stage",
                    json={"path": str(plain), "all": True})
    assert r.status_code == 400
    assert "not a git repository" in r.json()["error"]["detail"]


def test_status_unborn_dirty_staged_untracked(authed, tmp_path):
    repo = make_repo(tmp_path / "repo", commit=False)
    body = status(authed, repo)
    assert body["is_repo"] is True
    assert body["branch"]["head"] == "main"
    assert body["branch"]["unborn"] is True
    assert body["branch"]["upstream"] is None
    assert body["counts"]["untracked"] == 1
    # Log on an unborn branch is an empty state, not an error.
    r = authed.get("/api/git/log", params={"path": str(repo)})
    assert r.status_code == 200 and r.json()["unborn"] is True

    # Stage via endpoint, then commit via endpoint (unborn -> born).
    r = authed.post("/api/git/stage",
                    json={"path": str(repo), "files": ["README.md"]})
    assert r.status_code == 200, r.text
    assert status(authed, repo)["counts"]["staged"] == 1
    # Unstage on unborn HEAD works too (rm --cached path).
    r = authed.post("/api/git/unstage",
                    json={"path": str(repo), "files": ["README.md"]})
    assert r.status_code == 200, r.text
    assert status(authed, repo)["counts"]["staged"] == 0
    authed.post("/api/git/stage", json={"path": str(repo), "all": True})
    # Identity for the endpoint commit comes from repo config.
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "Test User")
    r = authed.post("/api/git/commit",
                    json={"path": str(repo), "message": "first"})
    assert r.status_code == 200, r.text
    assert r.json()["hash"]
    body = status(authed, repo)
    assert body["branch"]["unborn"] is False
    assert body["counts"]["dirty"] is False


def test_stage_unstage_diff_commit_flow(authed, tmp_path):
    repo = make_repo(tmp_path / "repo")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\nworld\n")
    (repo / "new.txt").write_text("brand new\n")
    (repo / "-dash.txt").write_text("option-like name\n")

    body = status(authed, repo)
    by_path = {f["path"]: f for f in body["files"]}
    assert by_path["README.md"]["worktree"] == "M"
    assert by_path["new.txt"]["untracked"] is True
    assert body["counts"] == {"staged": 0, "unstaged": 1, "untracked": 2,
                              "conflicts": 0, "total": 3, "dirty": True}

    # Unstaged + untracked diffs.
    r = authed.get("/api/git/diff", params={
        "path": str(repo), "file": "README.md", "staged": False})
    assert "+world" in r.json()["diff"]
    r = authed.get("/api/git/diff", params={
        "path": str(repo), "file": "new.txt", "staged": False})
    assert "+brand new" in r.json()["diff"]
    assert r.json()["tracked"] is False

    # Per-file stage, including the option-like filename (literal pathspec).
    r = authed.post("/api/git/stage", json={
        "path": str(repo), "files": ["README.md", "-dash.txt"]})
    assert r.status_code == 200, r.text
    assert status(authed, repo)["counts"]["staged"] == 2
    r = authed.get("/api/git/diff", params={
        "path": str(repo), "file": "README.md", "staged": True})
    assert "+world" in r.json()["diff"]

    # Commit guards: empty message, then a real commit.
    r = authed.post("/api/git/commit",
                    json={"path": str(repo), "message": "  "})
    assert r.status_code == 400
    r = authed.post("/api/git/commit",
                    json={"path": str(repo), "message": "add world"})
    assert r.status_code == 200, r.text
    # Nothing staged now (new.txt still untracked).
    r = authed.post("/api/git/commit",
                    json={"path": str(repo), "message": "again"})
    assert r.status_code == 400
    assert "nothing staged" in r.json()["error"]["detail"]

    # Log: hash, subject, author, date.
    r = authed.get("/api/git/log", params={"path": str(repo), "limit": 5})
    commits = r.json()["commits"]
    assert [c["subject"] for c in commits] == ["add world",
                                               "initial commit"]
    assert commits[0]["author"] == "Test User"
    assert len(commits[0]["hash"]) == 40 and commits[0]["date"]

    # Stage all / unstage all round-trip.
    authed.post("/api/git/stage", json={"path": str(repo), "all": True})
    assert status(authed, repo)["counts"]["staged"] == 1
    authed.post("/api/git/unstage", json={"path": str(repo), "all": True})
    body = status(authed, repo)
    assert body["counts"]["staged"] == 0
    assert body["counts"]["untracked"] == 1


def test_rename_unstage_and_path_validation(authed, tmp_path):
    repo = make_repo(tmp_path / "repo")
    git(repo, "mv", "README.md", "RENAMED.md")
    body = status(authed, repo)
    entry = next(f for f in body["files"] if f["path"] == "RENAMED.md")
    assert entry["orig_path"] == "README.md"
    assert entry["index"] == "R"
    r = authed.post("/api/git/unstage",
                    json={"path": str(repo), "files": ["RENAMED.md"]})
    assert r.status_code == 200, r.text
    assert status(authed, repo)["counts"]["staged"] == 0

    # Path escapes / absolutes / pathspec magic are refused as data.
    for bad in ("../outside.txt", "/etc/passwd", "a/../../b", ""):
        r = authed.post("/api/git/stage",
                        json={"path": str(repo), "files": [bad]})
        assert r.status_code == 400, (bad, r.text)
    r = authed.get("/api/git/diff", params={
        "path": str(repo), "file": "../outside", "staged": False})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Push / pull against a local bare remote
# ---------------------------------------------------------------------------

@pytest.fixture()
def remote_pair(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)],
                   check=True, capture_output=True)
    repo = make_repo(tmp_path / "repo")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "Test User")
    git(repo, "remote", "add", "origin", str(bare))
    return repo, bare


def test_push_confirm_upstream_and_pull(authed, remote_pair, tmp_path):
    repo, bare = remote_pair
    body = status(authed, repo)
    assert body["branch"]["upstream"] is None
    assert body["remotes"] == ["origin"]

    # No confirm -> refused before git runs.
    r = authed.post("/api/git/push", json={"path": str(repo)})
    assert r.status_code == 400
    assert "confirmation" in r.json()["error"]["detail"]
    # Confirm but no upstream and no set-upstream -> honest refusal.
    r = authed.post("/api/git/push",
                    json={"path": str(repo), "confirm": True})
    assert r.status_code == 400
    assert "no upstream" in r.json()["error"]["detail"]
    # Confirm + set upstream -> real push to the bare remote.
    r = authed.post("/api/git/push", json={
        "path": str(repo), "confirm": True, "set_upstream": True})
    assert r.status_code == 200, r.text
    body = status(authed, repo)
    assert body["branch"]["upstream"] == "origin/main"
    assert body["branch"]["ahead"] == 0 and body["branch"]["behind"] == 0

    # Ahead: local commit not yet pushed.
    (repo / "a.txt").write_text("a\n")
    authed.post("/api/git/stage", json={"path": str(repo), "all": True})
    authed.post("/api/git/commit",
                json={"path": str(repo), "message": "add a"})
    assert status(authed, repo)["branch"]["ahead"] == 1
    r = authed.post("/api/git/push",
                    json={"path": str(repo), "confirm": True})
    assert r.status_code == 200, r.text
    assert status(authed, repo)["branch"]["ahead"] == 0

    # Behind + pull (fast-forward): advance the remote from a clone.
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(bare), str(clone)],
                   check=True, capture_output=True)
    git(clone, "config", "user.email", "t@example.com")
    git(clone, "config", "user.name", "Test User")
    (clone / "b.txt").write_text("b\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-m", "add b")
    git(clone, "push")
    git(repo, "fetch")
    assert status(authed, repo)["branch"]["behind"] == 1
    r = authed.post("/api/git/pull", json={"path": str(repo)})
    assert r.status_code == 200, r.text
    assert (repo / "b.txt").exists()
    assert status(authed, repo)["branch"]["behind"] == 0


def test_pull_diverged_is_honest_refusal(authed, remote_pair, tmp_path):
    repo, bare = remote_pair
    authed.post("/api/git/push", json={
        "path": str(repo), "confirm": True, "set_upstream": True})
    clone = tmp_path / "clone2"
    subprocess.run(["git", "clone", str(bare), str(clone)],
                   check=True, capture_output=True)
    git(clone, "config", "user.email", "t@example.com")
    git(clone, "config", "user.name", "Test User")
    (clone / "remote.txt").write_text("r\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-m", "remote work")
    git(clone, "push")
    (repo / "local.txt").write_text("l\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "local work")
    git(repo, "fetch")
    body = status(authed, repo)
    assert body["branch"]["ahead"] == 1 and body["branch"]["behind"] == 1
    r = authed.post("/api/git/pull", json={"path": str(repo)})
    assert r.status_code == 400  # ff-only refusal, surfaced verbatim
    assert r.json()["error"]["detail"]


def test_detached_head_and_conflicts(authed, tmp_path):
    repo = make_repo(tmp_path / "repo")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "Test User")
    (repo / "f.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    git(repo, "checkout", "--detach", "HEAD")
    body = status(authed, repo)
    assert body["branch"]["detached"] is True
    assert body["branch"]["head"] is None
    r = authed.post("/api/git/push",
                    json={"path": str(repo), "confirm": True})
    assert r.status_code == 400
    assert "detached" in r.json()["error"]["detail"]
    git(repo, "checkout", "main")

    # Merge conflict: honest operation + conflict counts, commit blocked.
    git(repo, "checkout", "-b", "side")
    (repo / "f.txt").write_text("side\n")
    git(repo, "commit", "-am", "side change")
    git(repo, "checkout", "main")
    (repo / "f.txt").write_text("main\n")
    git(repo, "commit", "-am", "main change")
    git(repo, "merge", "side", check=False)
    body = status(authed, repo)
    assert body["operation"] == "merge"
    assert body["counts"]["conflicts"] == 1
    conflict = next(f for f in body["files"] if f["conflict"])
    assert conflict["path"] == "f.txt"
    r = authed.post("/api/git/commit",
                    json={"path": str(repo), "message": "merge"})
    assert r.status_code == 400
    assert "conflict" in r.json()["error"]["detail"]


# ---------------------------------------------------------------------------
# Repo picker + auth
# ---------------------------------------------------------------------------

def test_repos_default_fallback_and_search(authed, tmp_path):
    repo = make_repo(tmp_path / "myrepo")
    plain = tmp_path / "plainfolder"
    plain.mkdir()
    # Last chat folder is the plain folder (picked most recently);
    # the panel default falls back to the most recent actual repo.
    authed.post("/api/git/repos/recent", json={"path": str(repo)})
    authed.post("/api/git/repos/recent", json={"path": str(plain)})
    r = authed.get("/api/git/repos")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["default_source"] == "recent-repo"
    assert body["default"]["root"] == str(repo.resolve())
    assert body["default"]["branch"]["head"] == "main"
    recents = {x["path"]: x for x in body["recents"]}
    assert recents[str(plain.resolve())]["is_repo"] is False
    assert recents[str(repo.resolve())]["is_repo"] is True

    r = authed.get("/api/git/repos/search",
                   params={"q": str(tmp_path) + "/myr"})
    hits = r.json()["results"]
    assert hits and hits[0]["root"] == str(repo.resolve())


def test_git_endpoints_require_auth_and_csrf(authed, tmp_path):
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    repo = make_repo(tmp_path / "repo")
    anon = TestClient(app)
    assert anon.get("/api/git/repos").status_code == 401
    assert anon.get("/api/git/status",
                    params={"path": str(repo)}).status_code == 401
    assert anon.post("/api/git/stage",
                     json={"path": str(repo), "all": True}).status_code == 401
    # Session without the CSRF header cannot mutate.
    no_csrf = TestClient(app)
    no_csrf.cookies.update(authed.cookies)
    r = no_csrf.post("/api/git/stage", json={"path": str(repo), "all": True})
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# Overview harness usage
# ---------------------------------------------------------------------------

def test_harness_usage_aggregation(authed, store_env):
    owner = store_env.owner_key()
    a = store_env.create_session("claude", "A", "", "/tmp", owner=owner)
    store_env.add_message(a["id"], "user", "one")
    store_env.add_message(a["id"], "user", "two")
    store_env.add_message(a["id"], "assistant", "reply")
    store_env.add_event(a["id"], "done", status="done", meta=json.dumps({
        "usage": {"input_tokens": 1000, "output_tokens": 200,
                  "cache_read_tokens": 800, "cache_creation_tokens": 50},
        "cost_usd": 0.02}))
    b = store_env.create_session("codex", "B", "", "/tmp", owner=owner,
                                 )
    store_env.add_message(b["id"], "user", "hi")
    # Discovered-but-not-adopted hermes session counts as a session,
    # with honest null tokens (no stored usage).
    from dashboard.api import db
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO chat_discovered (agent, agent_ref, title, cwd, "
            "project, resumable, updated_at) VALUES "
            "('hermes', 'ref-1', 'old', '/tmp', '', 1, 123)")

    r = authed.get("/api/analytics/harness-usage")
    assert r.status_code == 200, r.text
    by_agent = {h["agent"]: h for h in r.json()["harnesses"]}
    claude = by_agent["claude"]
    assert claude["sessions"] == 1 and claude["requests"] == 2
    assert claude["total_tokens"] == 1200 and claude["has_usage"] is True
    assert claude["cost_usd"] == pytest.approx(0.02)
    codex = by_agent["codex"]
    assert codex["sessions"] == 1 and codex["requests"] == 1
    assert codex["has_usage"] is False and codex["total_tokens"] is None
    hermes = by_agent["hermes"]
    assert hermes["sessions"] == 1
    assert hermes["discovered_sessions"] == 1
    assert hermes["requests"] == 0 and hermes["total_tokens"] is None

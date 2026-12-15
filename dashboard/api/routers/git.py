"""Git panel routes — repo picker, status/log/diff, stage/commit/push/pull.

Every route requires a session; mutations additionally require the CSRF
double-submit token and are audit-logged. Push additionally requires an
explicit ``confirm: true`` in the body, so no client bug (or stray
replay) can push without the confirm step the UI shows. All git work
lives in services/git_service (argv arrays, bounded output, timeouts).
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import security
from ..deps import client_ip, rate_limit, require_csrf, require_session
from ..services import git_service
from ..services.chat import folders
from .chat_pkg.sessions import _owner_of

router = APIRouter(prefix="/api/git", tags=["git"])


class PickRepo(BaseModel):
    path: str = Field(max_length=4096)


class StageBody(BaseModel):
    path: str = Field(max_length=4096)
    files: list[str] = Field(default_factory=list, max_length=500)
    all: bool = False


class CommitBody(BaseModel):
    path: str = Field(max_length=4096)
    message: str = Field(max_length=4000)


class PushBody(BaseModel):
    path: str = Field(max_length=4096)
    confirm: bool = False
    set_upstream: bool = False


class PullBody(BaseModel):
    path: str = Field(max_length=4096)


def _raise(exc: git_service.GitError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


def _repos_payload(owner: str) -> dict:
    """Picker data: recents annotated with repo state + the default.

    The default is the last chat folder when it is inside a repo;
    otherwise the most recent folder that is a repo (so the panel opens
    on something useful), else the last chat folder itself, which the
    panel renders as an honest not-a-repo state.
    """
    recents = folders.recent_folders(owner, limit=10)
    default_folder = folders.default_folder(owner)
    seen_roots: set[str] = set()
    annotated = []
    for path in recents:
        info = git_service.summary(path)
        root = info.get("root")
        if root and root in seen_roots:
            continue
        if root:
            seen_roots.add(root)
        annotated.append(info)
    default_info = git_service.summary(default_folder)
    if default_info["is_repo"]:
        default, source = default_info, "chat-folder"
    else:
        first_repo = next((r for r in annotated if r["is_repo"]), None)
        if first_repo is not None:
            default, source = first_repo, "recent-repo"
        else:
            default, source = default_info, "chat-folder"
    return {
        "username": folders.username(),
        "home": folders.home_dir(),
        "default": default,
        "default_source": source,
        "recents": annotated,
    }


@router.get("/repos")
async def repos(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    owner = _owner_of(request)
    # Status probes shell out to git per recent: off the event loop.
    return await asyncio.to_thread(_repos_payload, owner)


@router.get("/repos/search")
async def repos_search(request: Request, q: str = "") -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    if len(q) > 512:
        raise HTTPException(400, "query too long")
    owner = _owner_of(request)

    def work() -> dict:
        hits = folders.search_folders(owner, q)
        return {"results": [git_service.summary(p) for p in hits]}

    return await asyncio.to_thread(work)


@router.post("/repos/recent")
def pick_repo(body: PickRepo, request: Request) -> dict:
    """Remember a picked repo folder (shared recents with the chat
    folder picker, so the two surfaces agree on 'where I work')."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    try:
        path = folders.validate_folder(body.path)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    owner = _owner_of(request)
    folders.record_recent(owner, path)
    return _repos_payload(owner)


@router.get("/status")
async def git_status(request: Request, path: str = "") -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    if not path or len(path) > 4096:
        raise HTTPException(400, "path is required")
    try:
        return await asyncio.to_thread(git_service.status, path)
    except git_service.GitError as exc:
        raise _raise(exc) from None


@router.get("/log")
async def git_log(request: Request, path: str = "",
                  limit: int = 30) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    if not path or len(path) > 4096:
        raise HTTPException(400, "path is required")
    try:
        return await asyncio.to_thread(git_service.log, path, limit)
    except git_service.GitError as exc:
        raise _raise(exc) from None


@router.get("/diff")
async def git_diff(request: Request, path: str = "", file: str = "",
                   staged: bool = False) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    if not path or len(path) > 4096 or not file or len(file) > 4096:
        raise HTTPException(400, "path and file are required")
    try:
        return await asyncio.to_thread(
            git_service.diff, path, file, staged=staged)
    except git_service.GitError as exc:
        raise _raise(exc) from None


async def _mutation(request: Request, event: str, detail: str, fn, *args,
                    **kwargs) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    try:
        result = await asyncio.to_thread(fn, *args, **kwargs)
    except git_service.GitError as exc:
        security.audit(f"{event}_failed", "", client_ip(request),
                       f"{detail} :: {exc.detail[:200]}")
        raise _raise(exc) from None
    security.audit(event, "", client_ip(request), detail)
    return result


@router.post("/stage")
async def git_stage(body: StageBody, request: Request) -> dict:
    return await _mutation(
        request, "git_stage",
        f"path={body.path} files={'all' if body.all else len(body.files)}",
        git_service.stage, body.path, body.files, all=body.all)


@router.post("/unstage")
async def git_unstage(body: StageBody, request: Request) -> dict:
    return await _mutation(
        request, "git_unstage",
        f"path={body.path} files={'all' if body.all else len(body.files)}",
        git_service.unstage, body.path, body.files, all=body.all)


@router.post("/commit")
async def git_commit(body: CommitBody, request: Request) -> dict:
    return await _mutation(
        request, "git_commit", f"path={body.path}",
        git_service.commit, body.path, body.message)


@router.post("/push")
async def git_push(body: PushBody, request: Request) -> dict:
    return await _mutation(
        request, "git_push",
        f"path={body.path} set_upstream={body.set_upstream}",
        git_service.push, body.path, confirm=body.confirm,
        set_upstream=body.set_upstream)


@router.post("/pull")
async def git_pull(body: PullBody, request: Request) -> dict:
    return await _mutation(
        request, "git_pull", f"path={body.path}",
        git_service.pull, body.path)

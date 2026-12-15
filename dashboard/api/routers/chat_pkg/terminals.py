"""Chat terminal routes + shell allowlist resolution."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ...deps import (
    rate_limit,
    require_csrf,
    require_reauth,
    require_reauth_strict,
    require_session,
)
from ...services.chat import folders, store
from ...services.chat import terminal as term_svc
from ...services.chat.platform import get_platform
from .sessions import _owner_of

REVALIDATE_SECONDS = 30
RUNNABLE_AGENTS = ("claude", "codex", "hermes")



router = APIRouter(prefix="/api/chat", tags=["chat-terminals"])


class DeleteBody(BaseModel):
    password: str = ""


class NewTerminal(BaseModel):
    cwd: str = ""
    shell: str = ""
    password: str = ""


def _resolve_shell(requested: str) -> str:
    """Resolve a requested shell to an absolute path in the platform's
    resolved candidate set. Returns "" when unsupported/unavailable.

    Basename comparison let `zsh` pass validation on boxes without zsh
    (then fail at spawn) and accepted any path whose basename matched.
    Resolution is now exact against `shutil.which`-resolved candidates.
    """
    if not requested:
        return ""
    import shutil as _shutil
    from pathlib import Path as _Path
    candidates = get_platform().shell_candidates()
    # Accept a bare name ("bash"), a resolved path, or a path whose
    # canonical resolution lands in the candidate set (/bin/sh == /usr/bin/sh).
    if requested.startswith(("/", "~")):
        resolved = str(_Path(requested).expanduser())
    else:
        resolved = _shutil.which(requested) or ""
    if resolved:
        import os as _os
        canon = _os.path.realpath(resolved)
        if canon in candidates:
            return canon
    return ""


# ---------------------------------------------------------------------------
# Terminals
# ---------------------------------------------------------------------------
@router.post("/terminals")
async def new_terminal(body: NewTerminal, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    try:
        # Fail closed: an unreadable settings row must not silently open a root
        # shell. The flag defaults to True and only an explicit "false" disables.
        require_reauth_flag = store.get_settings().get("terminal_require_reauth",
                                                       "true") != "false"
    except Exception:  # noqa: BLE001
        require_reauth_flag = True
    # Fresh password required (strict): a login-minted 15-min window must
    # never be sufficient to spawn a shell — that was the audit finding.
    if require_reauth_flag and not require_reauth_strict(request, body.password):
        raise HTTPException(403, "password confirmation required")
    try:
        default_shell = store.get_settings().get("terminal_shell", "")
    except Exception:  # noqa: BLE001
        default_shell = ""
    rate_limit(request, 20, window=60)
    # Shell allowlist (same rule /settings enforces): the requested shell
    # must RESOLVE to a platform candidate path, never an arbitrary
    # executable and never a name that does not exist on this box.
    requested_shell = body.shell or default_shell
    if requested_shell:
        resolved_shell = _resolve_shell(requested_shell)
        if not resolved_shell:
            raise HTTPException(400, "unsupported shell")
        requested_shell = resolved_shell
    # A terminal tied to a chat opens in that chat's folder; an explicit
    # cwd must be a real directory (canonicalised), never silently home.
    cwd = ""
    if body.cwd.strip():
        try:
            cwd = folders.validate_folder(body.cwd)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
    res = term_svc.create(cwd=cwd, shell=requested_shell,
                          owner=_owner_of(request))
    if not res.get("ok"):
        status = 403 if res.get("code") == "shell_unsupported" else 400
        detail = res.get("error", "terminal failed")
        if res.get("code") in ("owner_limit", "global_limit"):
            status = 409
            detail = (f"You already have {res.get('owned', 0)} open terminals "
                      f"(limit {res.get('limit', '?')}). Close one to open another.")
        raise HTTPException(status, detail)
    return res


@router.get("/terminals")
def list_terminals(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    return {"terminals": term_svc.list_terminals(
        owner=_owner_of(request))}


@router.delete("/terminals/{tid}")
async def delete_terminal(tid: str, request: Request,
                          body: DeleteBody | None = None) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    password = (body.password if body else "") or ""
    # Closing a terminal is not a step-up operation: the session is the proof.
    if not require_reauth(request, password, allow_window=True):
        raise HTTPException(403, "password confirmation required")
    if not term_svc.owned_by(tid, _owner_of(request)):
        raise HTTPException(404, "unknown terminal")
    return {"ok": term_svc.kill(tid)}



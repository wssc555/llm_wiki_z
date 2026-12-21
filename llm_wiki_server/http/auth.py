"""Password-gate endpoints: ``/api/v1/auth/{status,setup,login,logout}``.

All four routes are exempt from the token middleware (see ``app.py``), otherwise
the browser could never reach the setup/login screens. The endpoints protect
themselves: setup is loopback-only, login runs the per-IP lockout state machine
and scrypt verifies in a worker thread (sync ``def`` routes — scrypt is
CPU-bound and must not block the event loop).

Token returned by ``setup``/``login`` is a stateless signed session token
(7-day expiry, see :mod:`llm_wiki_server.auth`); callers send it like any other
credential (``X-LLM-Wiki-Token``, ``Authorization: Bearer`` or ``?token=``).
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from .. import auth, config
from ..errors import ApiError
from . import security

API_PREFIX = "/api/v1"

router = APIRouter()


class PasswordBody(BaseModel):
    password: str = ""


def _lockout(request: Request) -> auth.LoginLockout:
    return request.app.state.auth_lockout


def _session_response(session_key_hex: str) -> dict:
    token, expires_at = auth.create_session_token(session_key_hex)
    return {"ok": True, "token": token, "expiresAt": expires_at}


@router.get(f"{API_PREFIX}/auth/status")
async def auth_status(request: Request) -> dict:
    """Public probe used by the gate: no hashes or keys ever leave the server."""
    settings = request.app.state.settings
    state = config.load_auth_state(settings)
    configured = state is not None
    authenticated = False
    if state is not None:
        for token in security.request_tokens(request):
            if auth.verify_session_token(token, state["sessionKey"]) is not None:
                authenticated = True
                break
    locked, retry_after = _lockout(request).status(security.client_host(request))
    return {
        "ok": True,
        "configured": configured,
        "authenticated": authenticated,
        "locked": locked,
        "retryAfter": retry_after,
    }


@router.post(f"{API_PREFIX}/auth/setup")
def auth_setup(body: PasswordBody, request: Request) -> dict:
    """First-run password setup. Loopback only: a LAN peer must not be able to
    seize an unconfigured install while ``allowLanAccess`` is on."""
    if not security.client_is_loopback(request):
        raise ApiError(403, "Password setup is only allowed from the local machine")
    settings = request.app.state.settings
    if config.auth_state_path(settings) is None:
        raise ApiError(
            400,
            "App data directory is unavailable; cannot store auth.json "
            "(set LLM_WIKI_DATA_DIR or provide APPDATA)",
        )
    state = auth.setup_password(settings, body.password)
    return _session_response(state["sessionKey"])


@router.post(f"{API_PREFIX}/auth/login")
def auth_login(body: PasswordBody, request: Request) -> dict:
    settings = request.app.state.settings
    state = config.load_auth_state(settings)
    if state is None:
        raise ApiError(409, "Password is not configured")
    lockout = _lockout(request)
    ip = security.client_host(request)
    # Lockout wins before any password work: while locked, even a correct (or
    # malformed) password gets 429 instead of leaking verification behaviour.
    retry_after = lockout.retry_after(ip)
    if retry_after > 0:
        raise ApiError(
            429,
            "Too many failed attempts. Try again later.",
            {"retryAfter": retry_after},
        )
    # Validate shape before touching the failure counter: empty/short input is
    # a 400 validation error, not a login attempt.
    auth.validate_password(body.password)
    if auth.verify_password(body.password, state["salt"], state["hash"]):
        if not lockout.record_success(ip):
            # A concurrent failure locked the IP while scrypt was running.
            raise ApiError(
                429,
                "Too many failed attempts. Try again later.",
                {"retryAfter": lockout.retry_after(ip) or int(auth.LOCKOUT_SECONDS)},
            )
        return _session_response(state["sessionKey"])
    remaining, retry_after = lockout.record_failure(ip)
    if retry_after > 0:
        raise ApiError(
            429,
            "Too many failed attempts. Try again later.",
            {"retryAfter": retry_after},
        )
    raise ApiError(401, "Incorrect password", {"remaining": remaining})


@router.post(f"{API_PREFIX}/auth/logout")
async def auth_logout() -> dict:
    """No-op placeholder: session tokens are stateless, the frontend drops its
    copy from localStorage. Kept so future revocation has a stable endpoint."""
    return {"ok": True}

"""The admin dashboard: one read-only page and the two JSON endpoints behind it.

The port is reachable from the whole home network and these pages describe who
came and went, so everything here needs the password. With no password
configured the dashboard does not exist: every route is a 404, not an
invitation to guess.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
from pathlib import Path
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from hermes_home.api.deps import AppState, get_state
from hermes_home.api.health import readiness_checks
from hermes_home.services.dashboard_service import (
    build_camera_events,
    build_history,
    build_summary,
)
from hermes_home.storage.engine import session_scope

logger = structlog.get_logger(__name__)

USERNAME = "admin"
STATIC_DIR = Path(__file__).resolve().parent.parent / "dashboard"

#: Every file the dashboard serves. A fixed list, so no request path ever
#: reaches the filesystem.
STATIC_FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}

HEADERS = {
    # The page describes household activity: keep it out of browser caches.
    "Cache-Control": "no-store",
    # Only our own files, and nothing may frame the page. No inline script, so
    # even a scene description containing markup has no way to run.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

FAILED_SIGN_IN_DELAY_SECONDS = 1.0

#: Failed attempts wait their turn here, so guessing in parallel is no faster.
#: A correct password never touches it.
_failed_sign_ins = asyncio.Lock()


def _credentials(header: str | None) -> tuple[bytes, bytes] | None:
    scheme, _, encoded = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError):
        return b"", b""
    user, _, password = decoded.partition(b":")
    return user, password


async def _require_sign_in(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = state.settings.dashboard_password
    if not expected:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    given = _credentials(authorization)
    if given is not None:
        user, password = given
        # Both compared every time, in constant time.
        user_ok = hmac.compare_digest(user, USERNAME.encode())
        password_ok = hmac.compare_digest(password, expected.encode())
        if user_ok and password_ok:
            return
        # Never the attempt itself: a near miss is nearly the password.
        logger.warning(
            "dashboard.sign_in_failed", client=request.client.host if request.client else None
        )
        async with _failed_sign_ins:
            await asyncio.sleep(FAILED_SIGN_IN_DELAY_SECONDS)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="sign in required",
        headers={
            "WWW-Authenticate": 'Basic realm="hermes-home", charset="UTF-8"',
            "Cache-Control": "no-store",
        },
    )


router = APIRouter(
    tags=["dashboard"], dependencies=[Depends(_require_sign_in)], include_in_schema=False
)


def _file(name: str, media_type: str) -> Response:
    return Response((STATIC_DIR / name).read_bytes(), media_type=media_type, headers=HEADERS)


@router.get("/dashboard")
async def page() -> Response:
    return _file("index.html", "text/html; charset=utf-8")


@router.get("/dashboard/{name}")
async def static_file(name: str) -> Response:
    media_type = STATIC_FILES.get(name)
    if media_type is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return _file(name, media_type)


@router.get("/api/v1/dashboard/summary")
async def summary(state: Annotated[AppState, Depends(get_state)]) -> JSONResponse:
    checks = await readiness_checks(state)
    return _json(await build_summary(state, checks))


@router.get("/api/v1/dashboard/history")
async def history(
    state: Annotated[AppState, Depends(get_state)],
    range: Literal["7d", "30d", "all"] = "30d",
) -> JSONResponse:
    async with session_scope(state.session_factory) as session:
        return _json(await build_history(session, state.settings, range))


@router.get("/api/v1/dashboard/events")
async def camera_events(
    state: Annotated[AppState, Depends(get_state)], camera: str
) -> JSONResponse:
    if camera not in state.cameras.cameras:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such camera")
    return _json(await build_camera_events(state, camera))


def _json(content: dict[str, Any]) -> JSONResponse:
    return JSONResponse(content, headers=HEADERS)

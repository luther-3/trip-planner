from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import secrets

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from ...config import valid_access_password
from ..dependencies import COOKIE_NAME, hash_token, require_session

router = APIRouter(prefix="/auth", tags=["认证"])
WINDOW = timedelta(minutes=15)
MAX_FAILURES = 5


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def password_matches(candidate: str, expected: str) -> bool:
    """Compare UTF-8 password bytes in constant time, including Unicode input."""
    return valid_access_password(expected) and secrets.compare_digest(
        candidate.encode("utf-8"), expected.encode("utf-8")
    )


def _failed_attempts(request: Request) -> deque[datetime]:
    attempts: dict[str, deque[datetime]] = request.app.state.login_failures
    key = _client_ip(request)
    now = datetime.now(timezone.utc)
    queue = attempts[key]
    while queue and now - queue[0] >= WINDOW:
        queue.popleft()
    return queue


def login_attempts_limited(request: Request) -> bool:
    return len(_failed_attempts(request)) >= MAX_FAILURES


def record_login_failure(request: Request) -> None:
    _failed_attempts(request).append(datetime.now(timezone.utc))


def clear_login_failures(request: Request) -> None:
    _failed_attempts(request).clear()


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, bool]:
    if login_attempts_limited(request):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="登录尝试过多")
    settings = request.app.state.settings
    if not password_matches(payload.password, settings.app_access_password):
        record_login_failure(request)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="密码错误")
    clear_login_failures(request)
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    request.app.state.session_repository.create(
        hash_token(raw_token), now, now + timedelta(days=settings.app_session_days)
    )
    response.set_cookie(
        COOKIE_NAME,
        raw_token,
        max_age=settings.app_session_days * 86400,
        httponly=True,
        secure=settings.app_cookie_secure,
        samesite="strict",
        path="/",
    )
    return {"authenticated": True}


@router.post("/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    raw_token = require_session(request)
    request.app.state.session_repository.revoke(hash_token(raw_token))
    response.delete_cookie(COOKIE_NAME, path="/", samesite="strict")
    return {"authenticated": False}


@router.get("/session")
def session(request: Request) -> dict[str, bool]:
    require_session(request)
    return {"authenticated": True}

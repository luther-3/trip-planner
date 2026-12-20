"""Authentication and same-origin dependencies."""

from datetime import datetime, timezone
import hashlib
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status

COOKIE_NAME = "trip_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _verify_same_origin(request: Request) -> None:
    if request.method in SAFE_METHODS:
        return
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="缺少同源请求信息")
    parsed = urlparse(source)
    if parsed.netloc.lower() != request.headers.get("host", "").lower():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="拒绝跨站写请求")


def require_session(request: Request) -> str:
    _verify_same_origin(request)
    raw_token = request.cookies.get(COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="需要登录")
    session = request.app.state.session_repository.get_valid(
        hash_token(raw_token), datetime.now(timezone.utc)
    )
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="会话无效或已过期")
    return raw_token

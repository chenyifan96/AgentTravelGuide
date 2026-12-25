"""会话鉴权依赖：从 Cookie 里认用户、校验行程归属。

Cookie 里只放随机令牌，库里存它的 SHA-256 摘要——库被拖走也拿不到可用令牌。
会话有效期 30 天，使用中剩余不足 15 天时滑动续期。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request, Response

from travel_guard import runtime

COOKIE_NAME = "tg_session"
SESSION_DAYS = 30
RENEW_BELOW_DAYS = 15


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def set_session_cookie(response: Response, token: str,
                       request: Request | None = None) -> None:
    """写会话 Cookie。Secure 三种模式：配置强制 true/false；默认 auto——按请求是否
    HTTPS（含反代的 X-Forwarded-Proto）自动判断，本地 http 不加。"""
    secure = False
    cfg = getattr(runtime.CTX, "cfg", None)
    forced = getattr(cfg, "cookie_secure", "auto") if cfg else "auto"
    if str(forced).lower() == "true":
        secure = True
    elif str(forced).lower() == "false":
        secure = False
    elif request is not None:
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        secure = proto == "https" or request.url.scheme == "https"
    response.set_cookie(
        COOKIE_NAME, token, max_age=SESSION_DAYS * 24 * 3600,
        httponly=True, samesite="lax", secure=secure, path="/")


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


async def current_user(
    request: Request, response: Response,
) -> dict:
    """鉴权依赖：校验会话 Cookie，返回当前用户信息；顺手做滑动续期。

    续期写在依赖注入的 Response 上；对话接口返回的是流式响应，那一次续不了，
    但页面其余接口高频命中，不影响续期效果。
    """
    token = request.cookies.get(COOKIE_NAME)
    row = await runtime.CTX.repo.get_session(_digest(token)) if token else None
    if not row or row["expires_at"] <= utcnow():
        raise HTTPException(401, "请先登录")
    left = row["expires_at"] - utcnow()
    if left < timedelta(days=RENEW_BELOW_DAYS):
        await runtime.CTX.repo.touch_session(
            row["id"], utcnow() + timedelta(days=SESSION_DAYS))
        set_session_cookie(response, token, request)
    return {"user_id": row["user_id"], "session_id": row["id"],
            "session_digest": row["id"]}


async def owned_trip(trip_id: str, user: dict = Depends(current_user)) -> dict:
    """行程归属校验：不是自己的按不存在处理（404），不暴露行程是否存在。"""
    trip = await runtime.CTX.repo.get_trip(trip_id, user_id=user["user_id"])
    if not trip:
        raise HTTPException(404, "行程不存在")
    return trip


async def owned_trip_of_version(version_id: str, user: dict = Depends(current_user)) -> dict:
    """版本类接口的归属校验：先查版本，再校验它挂的行程属于当前用户。"""
    repo = runtime.CTX.repo
    version = await repo.get_version(version_id)
    if not version:
        raise HTTPException(404, "版本不存在")
    trip = await repo.get_trip(version["trip_id"], user_id=user["user_id"])
    if not trip:
        raise HTTPException(404, "版本不存在")
    return {"version": version, "trip": trip, **user}

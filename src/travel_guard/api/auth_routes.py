"""账号接口：注册、登录、退出、改密码、注销、健康检查（设计文档 3.4 节）。"""

from __future__ import annotations

import asyncio
import hashlib
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field

from travel_guard import runtime
from travel_guard.auth import throttle
from travel_guard.auth.deps import (
    SESSION_DAYS, clear_session_cookie, current_user, new_token,
    set_session_cookie,
)
from travel_guard.auth.password import dummy_verify, hash_password, verify_password
from travel_guard.storage.db import utcnow

from datetime import timedelta

log = logging.getLogger(__name__)

# register/login 不需要登录，其余账号接口各自挂 current_user 拿用户信息
public = APIRouter(prefix="/api")
protected = APIRouter(prefix="/api")


def _client_ip(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else "")


def _me_view(user: dict) -> dict:
    return {"user_id": user["id"], "email": user["email"],
            "display_name": user.get("display_name") or ""}


async def _start_session(user: dict, request: Request, response: Response) -> str:
    """发新令牌：库里存摘要，Cookie 里放原文。返回令牌（登录/注册共用）。"""
    token = new_token()
    await runtime.CTX.repo.create_session(
        user["id"], hashlib.sha256(token.encode()).hexdigest(),
        utcnow() + timedelta(days=SESSION_DAYS),
        request.headers.get("user-agent") or "")
    set_session_cookie(response, token, request)
    return token


class AuthIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RegisterIn(AuthIn):
    display_name: str = Field(default="", max_length=40)


@public.get("/health")
async def health():
    """探针：查一次数据库，能查就 200。"""
    from fastapi.responses import JSONResponse
    try:
        await runtime.CTX.repo._one("SELECT 1")
        return {"ok": True}
    except Exception:
        return JSONResponse({"ok": False}, status_code=503)


@public.post("/auth/register")
async def register(body: RegisterIn, request: Request, response: Response):
    """注册并直接登录。邮箱不分大小写（统一转小写存）。"""
    if len(body.password) < 8:
        raise HTTPException(400, "密码至少 8 位")
    email = body.email.lower()
    if await runtime.CTX.repo.get_user_by_email(email):
        raise HTTPException(409, "这个邮箱已经注册过了")
    password_hash = await asyncio.to_thread(hash_password, body.password)
    user_id = await runtime.CTX.repo.create_user(
        email, password_hash, body.display_name.strip())
    user = await runtime.CTX.repo.get_user(user_id)
    await _start_session(user, request, response)
    log.info("新注册：%s", email)
    return _me_view(user)


@public.post("/auth/login")
async def login(body: AuthIn, request: Request, response: Response):
    """登录。失败统一同一句话，邮箱不存在时也跑一次哈希拉平耗时。"""
    key = (body.email.lower(), _client_ip(request))
    left = throttle.is_locked(key)
    if left:
        raise HTTPException(429, f"失败次数太多，已锁定，请 {max(1, left // 60)} 分钟后再试")
    user = await runtime.CTX.repo.get_user_by_email(body.email)
    if user is None:
        await asyncio.to_thread(dummy_verify)       # 拉平响应时间
        throttle.record_failure(key)
        raise HTTPException(401, "邮箱或密码不对")
    ok = await asyncio.to_thread(verify_password, body.password, user["password_hash"])
    if not ok:
        throttle.record_failure(key)
        raise HTTPException(401, "邮箱或密码不对")
    throttle.reset(key)
    await _start_session(user, request, response)
    return _me_view(user)


@protected.post("/auth/logout")
async def logout(request: Request, response: Response,
                 user: dict = Depends(current_user)):
    await runtime.CTX.repo.delete_session(user["session_id"])
    clear_session_cookie(response)
    return {"ok": True}


@protected.get("/auth/me")
async def me(user: dict = Depends(current_user)):
    row = await runtime.CTX.repo.get_user(user["user_id"])
    if not row:
        raise HTTPException(401, "请先登录")
    return _me_view(row)


class PasswordChange(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


@protected.post("/auth/password")
async def change_password(body: PasswordChange, request: Request, response: Response,
                          user: dict = Depends(current_user)):
    """改密码：验证旧密码；成功后其它设备的会话全部失效。"""
    row = await runtime.CTX.repo.get_user(user["user_id"])
    if not row:
        raise HTTPException(401, "请先登录")
    ok = await asyncio.to_thread(verify_password, body.old_password, row["password_hash"])
    if not ok:
        raise HTTPException(401, "旧密码不对")
    password_hash = await asyncio.to_thread(hash_password, body.new_password)
    await runtime.CTX.repo.update_user_password(user["user_id"], password_hash)
    await runtime.CTX.repo.delete_other_sessions(user["user_id"], user["session_id"])
    await _start_session(row, request, response)     # 当前设备换新令牌
    return {"ok": True}


class AccountDelete(BaseModel):
    password: str = Field(min_length=1, max_length=128)


@protected.delete("/account")
async def delete_account(body: AccountDelete, response: Response,
                         user: dict = Depends(current_user)):
    """注销：验证密码后删用户，行程/图片/画像/会话级联全清；对话检查点单独删。"""
    row = await runtime.CTX.repo.get_user(user["user_id"])
    if not row:
        raise HTTPException(401, "请先登录")
    ok = await asyncio.to_thread(verify_password, body.password, row["password_hash"])
    if not ok:
        raise HTTPException(401, "密码不对")
    for trip_id in await runtime.CTX.repo.list_user_trip_ids(user["user_id"]):
        try:
            await runtime.CTX.checkpointer.delete_thread(trip_id)
        except Exception:
            log.warning("注销时删行程 %s 的对话检查点失败", trip_id, exc_info=True)
    await runtime.CTX.repo.delete_user(user["user_id"])
    clear_session_cookie(response)
    log.info("注销：%s", row["email"])
    return {"ok": True}

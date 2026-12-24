"""账号体系用例：哈希、注册/登录/退出/改密码流程、归属校验、限流、同源校验（设计 3.8 节）。

用只挂了账号路由和行程路由的小应用配合真库夹具（db），不跑完整 lifespan
（那要连模型和地图）。runtime.CTX 是全局的，夹具里换上测试仓库，结束恢复。
"""

from __future__ import annotations

import io

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from PIL import Image

from travel_guard import runtime
from travel_guard.api import auth_routes
from travel_guard.api.routes import public as biz_public
from travel_guard.api.routes import router as biz_router
from travel_guard.auth import password as pwmod, throttle

# ---------------------------------------------------------------- 哈希（纯函数，不需要库）
def test_hash_roundtrip():
    h = pwmod.hash_password("正确密码123")
    assert h.startswith("scrypt$")
    assert pwmod.verify_password("正确密码123", h)


def test_hash_rejects_wrong_password():
    h = pwmod.hash_password("正确密码123")
    assert not pwmod.verify_password("错误密码456", h)


def test_hash_rejects_corrupted_stored():
    h = pwmod.hash_password("正确密码123")
    assert not pwmod.verify_password("正确密码123", h.replace("8", "9", 1))
    assert not pwmod.verify_password("正确密码123", "乱七八糟")


# ---------------------------------------------------------------- 小应用夹具
class _DummyCheckpointer:
    async def delete_thread(self, thread_id):
        self.deleted = getattr(self, "deleted", []) + [thread_id]


@pytest_asyncio.fixture
async def client(db):
    from types import SimpleNamespace

    old = (runtime.CTX.repo, runtime.CTX.cfg, runtime.CTX.checkpointer)
    runtime.CTX.repo = db
    runtime.CTX.cfg = SimpleNamespace(
        map_provider="baidu", baidu_web_ak="", cron_token="tok-test",
        has_map=False, amap_maps_web_key="", amap_maps_web_key_encrypt="")
    runtime.CTX.checkpointer = _DummyCheckpointer()
    throttle._fails.clear()

    from travel_guard.main import same_origin_writes
    app = FastAPI()
    app.include_router(auth_routes.public)
    app.include_router(auth_routes.protected)
    app.include_router(biz_public)
    app.include_router(biz_router)
    app.middleware("http")(same_origin_writes)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        c.app_ref = app                # 需要第二个客户端（模拟另一台设备）时用
        yield c

    (runtime.CTX.repo, runtime.CTX.cfg, runtime.CTX.checkpointer) = old
    throttle._fails.clear()


async def _register(client: httpx.AsyncClient, email="a@t.cn", password="pass-1234"):
    r = await client.post("/api/auth/register",
                          json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def _tiny_png() -> bytes:
    img = Image.new("RGB", (4, 4), (200, 100, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- 注册 / 登录 / 退出
async def test_register_login_logout_me(client):
    me = await _register(client)
    assert me["email"] == "a@t.cn"
    # 注册即登录：me 能取到
    r = await client.get("/api/auth/me")
    assert r.status_code == 200 and r.json()["email"] == "a@t.cn"
    # 重复邮箱 409
    r = await client.post("/api/auth/register",
                          json={"email": "A@T.CN", "password": "pass-5678"})
    assert r.status_code == 409          # 邮箱不分大小写
    # 退出后 me 401
    r = await client.post("/api/auth/logout")
    assert r.status_code == 200
    r = await client.get("/api/auth/me")
    assert r.status_code == 401
    # 再登录回来
    r = await client.post("/api/auth/login",
                          json={"email": "a@t.cn", "password": "pass-1234"})
    assert r.status_code == 200
    assert (await client.get("/api/auth/me")).status_code == 200


async def test_login_wrong_password_same_message(client):
    await _register(client)
    r = await client.post("/api/auth/login",
                          json={"email": "a@t.cn", "password": "wrong-pass"})
    assert r.status_code == 401 and "邮箱或密码不对" in r.json()["detail"]
    # 不存在的邮箱：同样的 401 和同一句话
    r = await client.post("/api/auth/login",
                          json={"email": "nobody@t.cn", "password": "wrong-pass"})
    assert r.status_code == 401 and "邮箱或密码不对" in r.json()["detail"]


async def test_change_password_kicks_other_sessions(client):
    await _register(client, "b@t.cn", "pass-1111")
    # 第二台设备另开一个客户端登录
    transport = httpx.ASGITransport(app=client.app_ref)
    other = httpx.AsyncClient(transport=transport, base_url="http://t")
    r = await other.post("/api/auth/login",
                         json={"email": "b@t.cn", "password": "pass-1111"})
    assert r.status_code == 200
    # 本设备改密码：其它会话失效
    r = await client.post("/api/auth/password",
                          json={"old_password": "pass-1111", "new_password": "pass-2222"})
    assert r.status_code == 200
    r = await other.get("/api/auth/me")
    await other.aclose()
    assert r.status_code == 401
    # 旧密码登录不了，新密码可以
    r = await client.post("/api/auth/login",
                          json={"email": "b@t.cn", "password": "pass-1111"})
    assert r.status_code == 401


# ---------------------------------------------------------------- 归属校验
async def test_unauthenticated_requests_are_401(client):
    for method, url in [("GET", "/api/trips"), ("POST", "/api/trips"),
                        ("GET", "/api/config"), ("GET", "/api/auth/me")]:
        r = await client.request(method, url, json={"title": "x"} if method == "POST" else None)
        assert r.status_code == 401, (method, url, r.status_code)


async def test_other_users_trip_and_version_are_404(client, db):
    await _register(client, "c1@t.cn")
    trip_id = (await client.post("/api/trips", json={"title": "甲的"})).json()["trip_id"]
    user_c1 = await db.get_user_by_email("c1@t.cn")
    vid = await db.save_version(trip_id, {"days": []}, "标签", "user")
    # 换成另一个账号
    client.cookies.clear()
    await _register(client, "c2@t.cn")
    assert (await client.get(f"/api/trips/{trip_id}")).status_code == 404
    assert (await client.delete(f"/api/trips/{trip_id}")).status_code == 404
    assert (await client.patch(f"/api/versions/{vid}/label",
                               json={"label": "偷改"})).status_code == 404
    assert (await client.get(f"/api/trips/{trip_id}/messages")).status_code == 404
    # 列表里也看不见别人的
    titles = [t["title"] for t in (await client.get("/api/trips")).json()]
    assert "甲的" not in titles


async def test_image_belongs_to_owner(client):
    await _register(client, "i1@t.cn")
    r = await client.post("/api/images",
                          files={"file": ("a.png", _tiny_png(), "image/png")})
    assert r.status_code == 200
    image_id = r.json()["image_id"]
    # 换人后引用这张图：先建自己的行程（不然 404 先拦），发消息带别人的图 → 400
    client.cookies.clear()
    await _register(client, "i2@t.cn")
    trip_id = (await client.post("/api/trips", json={"title": "乙的"})).json()["trip_id"]
    r = await client.post(f"/api/trips/{trip_id}/chat",
                          json={"text": "", "image_ids": [image_id]})
    assert r.status_code == 400


# ---------------------------------------------------------------- 限流 / 同源 / 内部令牌 / 注销
async def test_login_lockout_after_5_failures(client):
    await _register(client, "l@t.cn")
    for _ in range(5):
        r = await client.post("/api/auth/login",
                              json={"email": "l@t.cn", "password": "bad-pass"})
        assert r.status_code == 401
    r = await client.post("/api/auth/login",
                          json={"email": "l@t.cn", "password": "pass-1234"})
    assert r.status_code == 429        # 正确的密码也被锁，防止撞库试出真密码


async def test_cross_origin_writes_are_403(client):
    r = await client.post("/api/auth/login", json={"email": "x@t.cn", "password": "pass-1234"},
                          headers={"Origin": "http://evil.example", "Host": "t"})
    assert r.status_code == 403
    # 不带 Origin 的请求不拦（同源 curl 场景）
    r = await client.post("/api/auth/login", json={"email": "x@t.cn", "password": "pass-1234"})
    assert r.status_code != 403


async def test_recheck_due_needs_cron_token(client):
    r = await client.get("/api/recheck/due", headers={"X-Cron-Token": "wrong"})
    assert r.status_code == 403
    r = await client.get("/api/recheck/due", headers={"X-Cron-Token": "tok-test"})
    assert r.status_code == 200


async def test_account_deletion_cascades(client, db):
    await _register(client, "d@t.cn")
    trip_id = (await client.post("/api/trips", json={"title": "要删的"})).json()["trip_id"]
    r = await client.request("DELETE", "/api/account", json={"password": "pass-1234"})
    assert r.status_code == 200
    assert await db.get_trip(trip_id) is None          # 行程级联删除
    user = await db.get_user_by_email("d@t.cn")
    assert user is None
    r = await client.get("/api/auth/me")
    assert r.status_code == 401                        # 会话也没了

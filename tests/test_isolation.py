"""
双端隔离与可观测性基础测试：401/403、角色隔离、X-Request-Id 透传。
"""
from __future__ import annotations

import re

from app.observability import mask_phone
from app.security import COOKIE_NAME, create_access_token

REQ_ID_RE = re.compile(r"^req_[0-9a-f]{16}$")

PROTECTED_PATHS = [
    "/api/auth/me",
    "/api/chat/customer/ping",
    "/api/chat/admin/ping",
    "/api/admin/ping",
]


def _cookie_header(token: str) -> dict:
    return {"Cookie": f"{COOKIE_NAME}={token}"}


def _login(client, username: str) -> None:
    resp = client.post("/api/auth/login", json={"username": username, "password": "Demo@123456"})
    assert resp.status_code == 200


def test_unauthenticated_requests_return_401(client):
    # 未登录一律 401（先认证，再谈授权），不能是 403
    for path in PROTECTED_PATHS:
        assert client.get(path).status_code == 401, path
    # 健康检查是公开接口
    assert client.get("/health").status_code == 200


def test_customer_can_only_access_customer_routes(client):
    _login(client, "user001")
    ok = client.get("/api/chat/customer/ping")
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "scope": "customer", "user_id": "U003"}
    # C 端访问任意管理端接口 → 403
    assert client.get("/api/chat/admin/ping").status_code == 403
    assert client.get("/api/admin/ping").status_code == 403


def test_admin_can_only_access_admin_routes(client):
    _login(client, "admin01")
    chat = client.get("/api/chat/admin/ping")
    assert chat.status_code == 200
    assert chat.json()["scope"] == "admin"
    assert client.get("/api/admin/ping").status_code == 200
    # 反向隔离：管理端也不能访问 C 端对话接口
    assert client.get("/api/chat/customer/ping").status_code == 403


def test_invalid_cookie_returns_401_not_403(client):
    # 过期 token 访问管理端接口：身份不成立 → 401，而不是 403
    expired = create_access_token("U003", "customer", "C00001", expire_minutes=-1)
    assert client.get("/api/admin/ping", headers=_cookie_header(expired)).status_code == 401
    # 乱串 Cookie 同样 401
    bad = {"Cookie": f"{COOKIE_NAME}=not-a-jwt"}
    assert client.get("/api/auth/me", headers=bad).status_code == 401


def test_request_id_generated_when_missing(client):
    rid = client.get("/health").headers.get("x-request-id", "")
    assert REQ_ID_RE.match(rid)


def test_request_id_passthrough_when_valid(client):
    resp = client.get("/health", headers={"X-Request-Id": "trace-abc_123"})
    assert resp.headers["x-request-id"] == "trace-abc_123"


def test_request_id_length_boundary(client):
    # 64 字符整：透传
    ok_id = "a" * 64
    assert client.get("/health", headers={"X-Request-Id": ok_id}).headers["x-request-id"] == ok_id
    # 65 字符：超长，服务端重新生成
    too_long = "a" * 65
    rid = client.get("/health", headers={"X-Request-Id": too_long}).headers["x-request-id"]
    assert rid != too_long
    assert REQ_ID_RE.match(rid)


def test_request_id_invalid_value_replaced(client):
    # 空格 / 特殊符号 / 空值都不透传，防日志注入
    for bad in ("has space", "semi;colon", "<script>", ""):
        rid = client.get("/health", headers={"X-Request-Id": bad}).headers.get("x-request-id", "")
        assert rid != bad
        assert REQ_ID_RE.match(rid), (bad, rid)


def test_request_id_consistent_between_header_and_caller_context(client):
    _login(client, "user001")
    resp = client.get("/api/auth/me", headers={"X-Request-Id": "req-from-client-01"})
    assert resp.status_code == 200
    # 响应头与 CallerContext.request_id（/me返回体）保持一致
    assert resp.headers["x-request-id"] == "req-from-client-01"
    assert resp.json()["request_id"] == "req-from-client-01"


def test_mask_phone():
    assert mask_phone("13812341234") == "138****1234"
    assert mask_phone(None) is None
    assert mask_phone("12345") == "****"

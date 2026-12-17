"""
认证测试：登录/登出/me、口令哈希与 JWT 校验（离线运行，不依赖 .env）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import jwt
import pytest

from app.security import (
    COOKIE_NAME, InvalidTokenError,
    create_access_token, decode_access_token,
    hash_password, verify_password,
)


def _auth_header(token: str) -> dict:
    return {"Cookie": f"{COOKIE_NAME}={token}"}


def _claims(exp_offset: int = 600) -> dict:
    now = int(datetime.now(timezone.utc).timestamp())
    return {
        "sub": "U003",
        "role": "customer",
        "cid": "C00001",
        "iat": now,
        "exp": now + exp_offset,
        "jti": "test-jti",
    }


def test_password_hash_and_verify():
    hashed = hash_password("Secret@123")
    assert hashed != "Secret@123"
    assert hashed.startswith("$2")
    assert verify_password("Secret@123", hashed) is True
    assert verify_password("wrong", hashed) is False
    # 损坏的哈希不抛异常，直接 False
    assert verify_password("Secret@123", "not-a-bcrypt-hash") is False


def test_login_success_sets_httponly_cookie(client):
    resp = client.post("/api/auth/login", json={"username": "user001", "password": "Demo@123456"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["user"]["user_id"] == "U003"
    assert data["user"]["username"] == "user001"
    assert data["user"]["role"] == "customer"
    assert data["user"]["customer_id"] == "C00001"
    assert "password_hash" not in data["user"]

    set_cookie = resp.headers["set-cookie"].lower()
    assert f"{COOKIE_NAME}=" in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie
    assert "path=/" in set_cookie
    assert "; secure" not in set_cookie  # 测试环境非 production，不加 Secure

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    body = me.json()
    assert body["user_id"] == "U003"
    assert body["role"] == "customer"
    assert body["customer_id"] == "C00001"
    assert body["request_id"] and body["request_id"] != "-"


def test_admin_login_returns_admin_role(client):
    resp = client.post("/api/auth/login", json={"username": "admin01", "password": "Demo@123456"})
    assert resp.status_code == 200
    user = resp.json()["user"]
    assert user["role"] == "admin"
    assert user["customer_id"] is None

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["role"] == "admin"


def test_login_rejects_wrong_password_and_unknown_user(client):
    bad_pw = client.post("/api/auth/login", json={"username": "user001", "password": "Wrong@123"})
    unknown = client.post("/api/auth/login", json={"username": "no_such_user", "password": "Demo@123456"})
    assert bad_pw.status_code == 401
    assert unknown.status_code == 401
    # 两种失败返回同一提示，避免枚举账号
    assert bad_pw.json()["detail"] == unknown.json()["detail"]
    assert "access_token" not in bad_pw.cookies


def test_logout_clears_cookie(client):
    client.post("/api/auth/login", json={"username": "user001", "password": "Demo@123456"})
    assert client.get("/api/auth/me").status_code == 200

    resp = client.post("/api/auth/logout")
    assert resp.status_code == 200
    assert "max-age=0" in resp.headers["set-cookie"].lower()
    # Cookie 被浏览器/客户端清掉后，/me 回到 401
    assert client.get("/api/auth/me").status_code == 401


def test_create_access_token_claims_and_unique_jti(test_settings):
    token = create_access_token("U003", "customer", "C00001")
    payload = decode_access_token(token)
    assert payload["sub"] == "U003"
    assert payload["role"] == "customer"
    assert payload["cid"] == "C00001"
    assert payload["exp"] - payload["iat"] == test_settings.jwt_expire_minutes * 60
    assert payload["jti"]

    # 每次签发的 jti 必须唯一
    other = decode_access_token(create_access_token("U003", "customer", "C00001"))
    assert other["jti"] != payload["jti"]


def test_expired_token_rejected(client):
    expired = create_access_token("U003", "customer", "C00001", expire_minutes=-1)
    resp = client.get("/api/auth/me", headers=_auth_header(expired))
    assert resp.status_code == 401


def test_tampered_token_rejected(client):
    token = create_access_token("U003", "customer", "C00001")
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    resp = client.get("/api/auth/me", headers=_auth_header(tampered))
    assert resp.status_code == 401


def test_alg_none_token_rejected(client):
    # 攻击者把 header 的 alg 改成 none 并去掉签名，伪造任意身份
    forged = jwt.encode(_claims(), key="", algorithm="none")
    resp = client.get("/api/auth/me", headers=_auth_header(forged))
    assert resp.status_code == 401


def test_wrong_secret_token_rejected(client):
    # 用错误密钥签名，签名合法格式但验签失败
    forged = jwt.encode(_claims(), key="wrong-secret", algorithm="HS256")
    resp = client.get("/api/auth/me", headers=_auth_header(forged))
    assert resp.status_code == 401


def test_invalid_claims_rejected(test_settings):
    secret = test_settings.jwt_secret

    # 1) C 端 token 缺 cid 绑定（即使签名正确也拒绝）
    no_cid = _claims()
    no_cid.pop("cid")
    with pytest.raises(InvalidTokenError):
        decode_access_token(jwt.encode(no_cid, secret, algorithm="HS256"))

    # 2) 非法角色名
    bad_role = _claims()
    bad_role["role"] = "superadmin"
    with pytest.raises(InvalidTokenError):
        decode_access_token(jwt.encode(bad_role, secret, algorithm="HS256"))

    # 3) 缺少必需 claim（jti）
    no_jti = _claims()
    no_jti.pop("jti")
    with pytest.raises(InvalidTokenError):
        decode_access_token(jwt.encode(no_jti, secret, algorithm="HS256"))


def test_token_role_or_cid_mismatch_rejected(client):
    # token 签名没问题，但与数据库里的 user 不一致：同样 401
    # 1) user001 是客户 C00001，token 里 cid 改成 C00002
    bad_cid = create_access_token("U003", "customer", "C00002")
    assert client.get("/api/auth/me", headers=_auth_header(bad_cid)).status_code == 401
    # 2) user001 其实是 customer，token 里冒充 admin
    wrong_role = create_access_token("U003", "admin", None)
    assert client.get("/api/auth/me", headers=_auth_header(wrong_role)).status_code == 401


def test_deactivated_user_rejected_immediately(client, test_settings):
    resp = client.post("/api/auth/login", json={"username": "user002", "password": "Demo@123456"})
    assert resp.status_code == 200
    assert client.get("/api/auth/me").status_code == 200

    conn = sqlite3.connect(test_settings.db_path)
    try:
        conn.execute("UPDATE users SET is_active = 0 WHERE username = ?", ("user002",))
        conn.commit()
        # 旧 token 还没过期，但每次请求都会回库校验 is_active → 立即 401
        assert client.get("/api/auth/me").status_code == 401
    finally:
        conn.execute("UPDATE users SET is_active = 1 WHERE username = ?", ("user002",))
        conn.commit()
        conn.close()

"""认证服务：校验账号密码并签发 token。"""
from __future__ import annotations

from app.db import get_connection
from app.security import create_access_token, verify_password


def authenticate(username: str, password: str) -> dict | None:
    """
    校验用户名密码。
    账号不存在 / 密码错误 / 已停用统一返回 None，不向外泄露具体原因。
    """
    conn = get_connection(readonly=True)
    try:
        row = conn.execute(
            "SELECT user_id, username, password_hash, role, customer_id, display_name, is_active "
            "FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    finally:
        conn.close()

    if row is None or row["is_active"] != 1:
        return None
    if not verify_password(password, row["password_hash"]):
        return None

    # 只返回安全字段，绝不把 password_hash 带出服务层
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "role": row["role"],
        "customer_id": row["customer_id"],
        "display_name": row["display_name"],
    }


def issue_token(user: dict) -> str:
    """按用户信息签发 JWT"""
    return create_access_token(user["user_id"], user["role"], user["customer_id"])

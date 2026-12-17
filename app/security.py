"""密码哈希与 JWT 签发/校验。"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from app.config import settings

ALGORITHM = "HS256"
COOKIE_NAME = "access_token"


class InvalidTokenError(Exception):
    """Token 缺失 / 过期 / 篡改 / 算法不符，统一抛这个异常"""


def hash_password(password: str) -> str:
    """bcrypt 哈希（与数据生成脚本 rounds=10 保持一致）"""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """校验明文与哈希；坏格式哈希直接返回 False，不向上抛"""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def _secret() -> str:
    if not settings.jwt_secret:
        raise RuntimeError("JWT_SECRET 未配置，请在.env 中设置")
    return settings.jwt_secret


def create_access_token(user_id: str, role: str, customer_id: str | None, expire_minutes: int | None = None) -> str:
    """签发 HS256 JWT：sub/role/cid/iat/exp/jti"""
    now = datetime.now(timezone.utc)
    minutes = expire_minutes if expire_minutes is not None else settings.jwt_expire_minutes
    payload = {
        "sub": user_id,
        "role": role,
        "cid": customer_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=minutes)).timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, _secret(), algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    """校验并解析 JWT；任何异常都转成 InvalidTokenError"""
    if not token:
        raise InvalidTokenError("missing token")
    try:
        # algorithms 白名单固定 HS256：拒绝 alg = none 和其他算法伪造
        payload = jwt.decode(
            token,
            _secret(),
            algorithms=[ALGORITHM],
            options={"require": ["sub", "role", "iat", "exp", "jti"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidTokenError(str(exc)) from exc

    # claims 形态校验：角色合法；C 端必须有 customer_id 绑定
    role = payload.get("role")
    if role not in ("customer", "admin") or not isinstance(payload.get("sub"), str):
        raise InvalidTokenError("invalid claims")
    if role == "customer" and not payload.get("cid"):
        raise InvalidTokenError("customer token missing cid")
    return payload

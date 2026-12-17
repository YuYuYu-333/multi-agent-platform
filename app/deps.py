"""
认证依赖：解析 Cookie 中的 JWT → 回数据库复核 → 构造 CallerContext.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from fastapi import Depends, HTTPException, Request, status

from app.db import get_connection
from app.observability import get_request_id
from app.security import COOKIE_NAME, InvalidTokenError, decode_access_token


@dataclass(frozen=True)
class CallerContext:
    """已认证调用方上下文：工具层只信这个对象，绝不信请求体或 LLM 传入的 id/角色"""
    user_id: str
    role: str
    customer_id: str | None
    display_name: str
    request_id: str
    is_internal: bool = False


def current_user(request: Request) -> CallerContext:
    """从 Cookie 取 JWT，校验签名后回 DB 复核用户是否仍存在且启用"""
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="未登录")

    try:
        payload = decode_access_token(token)
    except InvalidTokenError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="登录已失效，请重新登录") from None

    # 每次请求都回数据库复核：不盲信 token 内的状态（停用 / 删除立即失效）
    conn = get_connection(readonly=True)
    try:
        row = conn.execute(
            "SELECT user_id, username, role, customer_id, display_name, is_active "
            "FROM users WHERE user_id = ? ",
            (payload["sub"],),
        ).fetchone()
    finally:
        conn.close()

    if row is None or row["is_active"] != 1:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="账号不存在或已停用")

    # token 里的角色 / 客户绑定必须与数据库一致，防止旧 token 越权
    if row["role"] != payload["role"] or row["customer_id"] != payload.get("cid"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="登录信息异常，请重新登录")

    return CallerContext(
        user_id=row["user_id"],
        role=row["role"],
        customer_id=row["customer_id"],
        display_name=row["display_name"],
        request_id=get_request_id(),
    )


def require_role(role: str) -> Callable:
    """角色依赖工厂：角色不符统一 403"""

    def _checker(caller: CallerContext = Depends(current_user)) -> CallerContext:
        if caller.role != role:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="无权访问该资源")
        return caller

    return _checker


require_customer = require_role("customer")
require_admin = require_role("admin")

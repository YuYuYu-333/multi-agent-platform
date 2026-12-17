"""
双端对话路由骨架：角色隔离由路由级依赖保证。
customer 路由仅 role=customer；admin 路由仅 role=admin。
M2/M4 起在各自前缀下扩展会话与流式对话接口。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from app.deps import CallerContext, require_admin, require_customer

customer_router = APIRouter(
    prefix="/api/chat/customer",
    tags=["chat-customer"],
    dependencies=[Depends(require_customer)],
)

admin_router = APIRouter(
    prefix="/api/chat/admin",
    tags=["chat-admin"],
    dependencies=[Depends(require_admin)],
)


@customer_router.get("/ping")
def customer_ping(caller: CallerContext = Depends(require_customer)) -> dict:
    """占位连通性接口，用于验证 C 端隔离"""
    return {"ok": True, "scope": "customer", "user_id": caller.user_id}


@admin_router.get("/ping")
def admin_chat_ping(caller: CallerContext = Depends(require_admin)) -> dict:
    """占位连通性接口，用于验证管理端隔离"""
    return {"ok": True, "scope": "admin", "user_id": caller.user_id}

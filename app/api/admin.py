"""
管理后台路由骨架：整个 /api/admin 前缀仅 role=admin 可访问。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from app.deps import CallerContext, require_admin

router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


@router.get("/ping")
def admin_ping(caller: CallerContext = Depends(require_admin)) -> dict:
    """占位连通性接口，用于验证管理后台隔离"""
    return {"ok": True, "scope": "admin", "user_id": caller.user_id}

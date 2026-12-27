"""
管理端调用追踪 API：请求列表（按角色/是否降级筛选）+ 单次请求详情（request_logs + trace_events 时间线）。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.deps import CallerContext, require_admin
from app.services.tracing import get_request_detail, list_request_logs

router = APIRouter(
    prefix="/api/admin/traces",
    tags=["admin-traces"],
    dependencies=[Depends(require_admin)],
)

AdminCaller = Annotated[CallerContext, Depends(require_admin)]


@router.get("")
def traces_list(
    caller: AdminCaller,
    role: str = "",
    degraded: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """请求日志列表（按时间倒序）；role=cus
    tomer/admin，degraded=0/1。"""
    if role and role not in ("customer", "admin", "api_key", "api_key_unknown"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="role 只能是 customer/admin/api_key/api_key_unknown"
        )
    if degraded and degraded not in ("0", "1"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="degraded 只能是 0/1")
    result = list_request_logs(role=role, degraded=degraded, limit=limit, offset=offset)
    return {"ok": True, **result}


@router.get("/{request_id}")
def trace_detail(request_id: str, caller: AdminCaller) -> dict:
    """单次请求详情：摘要 +
    完整事件时间线。"""
    detail = get_request_detail(request_id)
    if detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="请求记录不存在")
    return {"ok": True, **detail}

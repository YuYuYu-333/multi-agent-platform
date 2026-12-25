"""
管理端审批 API：提案列表 / 详情 / 批准 / 拒绝 / 审计记录。
仅 admin 可访问；Agent 不能调用这些接口。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status
from pydantic import BaseModel, Field

from app.deps import CallerContext, require_admin
from app.services.approval import (
    STATUSES,
    approve_action,
    get_action,
    list_action_audits,
    list_actions,
    reject_action,
)

router = APIRouter(
    prefix="/api/admin/actions",
    tags=["admin-actions"],
    dependencies=[Depends(require_admin)],
)

AdminCaller = Annotated[CallerContext, Depends(require_admin)]


class RejectRequest(BaseModel):
    reason: str = Field(default="", max_length=500)


def _raise_for_failure(result: dict) -> None:
    if result.get("ok"):
        return
    code = result.get("code", "")
    if code == "not_found":
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, detail=result["error"])
    if code == "forbidden":
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, detail=result["error"])
    raise HTTPException(http_status.HTTP_409_CONFLICT, detail=result["error"])


@router.get("")
def actions_list(
    caller: AdminCaller,
    status: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """提案列表（顺带把过期 pending 置为 expired）；可按状态过滤。"""
    if status and status not in STATUSES:
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST,
            detail=f"status 只能是: {'/'.join(STATUSES)}",
        )
    return {"ok": True, **list_actions(status=status, limit=limit, offset=offset)}


@router.get("/{action_id}")
def action_detail(action_id: str, caller: AdminCaller) -> dict:
    """提案详情 + 审计记录。"""
    action = get_action(action_id)
    if action is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, detail="提案不存在")
    return {"ok": True, "action": action, "audits": list_action_audits(action_id)}


@router.post("/{action_id}/approve")
def action_approve(action_id: str, caller: AdminCaller) -> dict:
    """批准并执行提案（复验 + 乐观锁，幂等）。"""
    result = approve_action(action_id, caller)
    _raise_for_failure(result)
    return result


@router.post("/{action_id}/reject")
def action_reject(
    action_id: str,
    caller: AdminCaller,
    body: RejectRequest | None = None,
) -> dict:
    """拒绝提案（只改状态写审计，不动业务数据）。"""
    reason = body.reason if body is not None else ""
    result = reject_action(action_id, caller, reason)
    _raise_for_failure(result)
    return result

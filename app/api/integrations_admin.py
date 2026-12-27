"""
管理端接入 API（M5.5）：交付记录列表/详情/手动重试、入站 webhook 事件、连接器概览。
仅admin。
"""

from __future__ import annotations

from contextlib import closing
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status

from app.db import get_connection
from app.deps import CallerContext, require_admin
from app.integrations.config import public_connectors
from app.integrations.delivery_service import (
    get_delivery,
    list_deliveries,
    retry_delivery,
)
from app.services.inbound_webhooks import list_webhook_events

router = APIRouter(
    prefix="/api/admin/integrations",
    tags=["admin-integrations"],
    dependencies=[Depends(require_admin)],
)

AdminCaller = Annotated[CallerContext, Depends(require_admin)]

DELIVERY_STATUSES = ("queued", "delivering", "delivered", "failed")


def _attach_request_info(items: list[dict]) -> list[dict]:
    """给交付记录附带触发请求的模型/角色信息（request_logs 关联）；查不到为 None。"""
    request_ids = sorted(
        {item["request_id"] for item in items if item.get("request_id")}
    )
    info: dict[str, dict] = {}
    if request_ids:
        placeholders = ",".join("?" for _ in request_ids)
        try:
            with closing(get_connection(readonly=True)) as conn:
                rows = conn.execute(
                    f"SELECT request_id, model, role, endpoint, status FROM request_logs "
                    f"WHERE request_id IN ({placeholders})",
                    tuple(request_ids),
                ).fetchall()
            info = {row["request_id"]: dict(row) for row in rows}
        except Exception:  # noqa: BLE001 —— 关联日志缺失不影响列表
            info = {}
    for item in items:
        meta = info.get(item.get("request_id", ""))
        item["request_log"] = (
            {
                "model": meta.get("model") or "",
                "role": meta.get("role") or "",
                "endpoint": meta.get("endpoint") or "",
                "status": meta.get("status") or "",
            }
            if meta
            else None
        )
    return items


@router.get("/deliveries")
def integrations_deliveries(
    caller: AdminCaller,
    status: str = "",
    artifact_type: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """交付记录列表（可按状态/产物类型过滤），附带触发请求的模型与角色。"""
    if status and status not in DELIVERY_STATUSES:
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST,
            detail=f"status 只能是: {'/'.join(DELIVERY_STATUSES)}",
        )
    result = list_deliveries(
        status=status, artifact_type=artifact_type, limit=limit, offset=offset
    )
    _attach_request_info(result["items"])
    return {"ok": True, **result}


@router.get("/deliveries/{delivery_id}")
def integrations_delivery_detail(delivery_id: str, caller: AdminCaller) -> dict:
    """单条交付记录详情。"""
    row = get_delivery(delivery_id)
    if row is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, detail="交付记录不存在")
    _attach_request_info([row])
    return {"ok": True, "delivery": row}


@router.post("/deliveries/{delivery_id}/retry")
def integrations_delivery_retry(delivery_id: str, caller: AdminCaller) -> dict:
    """手动重试一条未成功交付的记录（已 delivered 直接幂等返回）。"""
    result = retry_delivery(delivery_id)
    if not result.get("ok") and result.get("code") == "not_found":
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, detail="交付记录不存在")
    return result


@router.get("/webhook-events")
def integrations_webhook_events(
    caller: AdminCaller,
    source: str = "",
    signature_ok: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """入站 webhook 事件列表（含被拒记录：signature_ok=false）。"""
    if signature_ok and signature_ok not in ("0", "1"):
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST, detail="signature_ok 只能是 0/1"
        )
    result = list_webhook_events(
        source=source, signature_ok=signature_ok, limit=limit, offset=offset
    )
    return {"ok": True, **result}


@router.get("/connectors")
def integrations_connectors(caller: AdminCaller) -> dict:
    """连接器概览：只含名称/类型/启用状态/产物类型，不含 URL 或密钥。"""
    return {"ok": True, "connectors": public_connectors()}

"""
外部只读 API（M5.5）：仅 X-API-Key + scope，独立于 Cookie / JWT。
- POST /api/integration/v1/kb/search 需要 kb:read → public+admin 知识库检索
- POST /api/integration/v1/data/query 需要 data:read → 只读工具子集（search_kb / search_schema / run_sql / 后勤只读）
- GET  /api/integration/v1/deliveries/{id}需要 deliveries:read → 交付回执调用方身份只来自 API Key；路由不与 /api/chat/**、/api/admin/** 混用。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import status as http_status
from pydantic import BaseModel, Field

from app.agents.data_ops.tools import execute_tool as data_ops_execute_tool
from app.deps import CallerContext
from app.integrations import delivery_service
from app.integrations.api_key_auth import (
    ApiKeyContext,
    log_api_call,
    require_api_key,
)
from app.rag.service import search_knowledge
from app.tools.registry import ROLE_ADMIN, assert_api_key_tool_allowed

router = APIRouter(prefix="/api/integration/v1", tags=["integration-v1"])

KbCaller = Annotated[ApiKeyContext, Depends(require_api_key("kb:read"))]
DataCaller = Annotated[ApiKeyContext, Depends(require_api_key("data:read"))]
DeliveryCaller = Annotated[ApiKeyContext, Depends(require_api_key("deliveries:read"))]


class KbSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=10)


class DataQueryRequest(BaseModel):
    tool: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/kb/search")
def kb_search(body: KbSearchRequest, request: Request, ctx: KbCaller) -> dict:
    """只读知识库检索（public + admin
    范围）。"""
    result = search_knowledge(body.query, scope="admin", top_k=body.top_k)
    log_api_call(ctx, request, tool_calls=1)
    return {
        "ok": True,
        "query": result.query,
        "route": result.route,
        "degraded": result.degraded,
        "degraded_reason": result.degraded_reason,
        "hits": result.hits,
    }


@router.post("/data/query")
def data_query(body: DataQueryRequest, request: Request, ctx: DataCaller) -> dict:
    """只读工具子集：注册表白名单裁决，绝不允许 propose_action / 内部能力 / C 端工具。"""
    tool_name = body.tool.strip()
    try:
        spec = assert_api_key_tool_allowed(tool_name)
    except PermissionError as exc:
        log_api_call(ctx, request, status_text="forbidden", error=str(exc))
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    if "data:read" not in spec.api_scopes:
        log_api_call(
            ctx, request, status_text="forbidden", error="工具不在data:read 范围"
        )
        raise HTTPException(
            http_status.HTTP_403_FORBIDDEN,
            detail=f"工具 {tool_name} 不在 data:read 授权范围",
        )
    # 身份只来自 API Key：构造内部 admin 上下文执行只读工具，不接受任何请求体身份字段
    caller = CallerContext(
        user_id=f"apikey:{ctx.key_id}",
        role=ROLE_ADMIN,
        customer_id=None,
        display_name=f"API Key:{ctx.name}",
        request_id=ctx.request_id,
        is_internal=True,
    )
    result = data_ops_execute_tool(tool_name, body.arguments, caller)
    ok = bool(result.get("ok"))
    log_api_call(
        ctx,
        request,
        tool_calls=1,
        status_text="ok" if ok else "error",
        error="" if ok else str(result.get("error") or "")[:200],
    )
    return {"tool": tool_name, **result}


@router.get("/deliveries/{delivery_id}")
def get_delivery_receipt(
    delivery_id: str, request: Request, ctx: DeliveryCaller
) -> dict:
    """按 delivery_id 查询交付回执（不含内部载荷与密钥）。"""
    row = delivery_service.get_delivery(delivery_id)
    if row is None:
        log_api_call(ctx, request, status_text="not_found", error="delivery not found")
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, detail="交付记录不存在")
    log_api_call(ctx, request)
    receipt = {
        "delivery_id": row["delivery_id"],
        "artifact_type": row["artifact_type"],
        "source_type": row["source_type"],
        "source_id": row["source_id"],
        "connector": row["connector"],
        "status": row["status"],
        "attempts": row["attempts"],
        "last_error": row["last_error"],
        "latency_ms": row["latency_ms"],
        "created_at": row["created_at"],
        "delivered_at": row["delivered_at"],
    }
    return {"ok": True, "delivery": receipt}

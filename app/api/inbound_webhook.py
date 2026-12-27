"""
入站 webhook 端点：POST /api/integrations/webhook/{source}。
不走 Cookie 鉴权，只靠 HMAC 签名；只收事件落库，不触发任何 Agent 或业务写入。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.observability import get_request_id
from app.services.inbound_webhooks import MAX_BODY_BYTES, receive_webhook

router = APIRouter(prefix="/api/integrations", tags=["integrations"])


@router.post("/webhook/{source}")
async def inbound_webhook(source: str, request: Request) -> JSONResponse:
    # 读原始字节（验签必须基于原始体）；最多读到 MAX+1 字节，超出交给服务层按超限拒绝
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        chunks.append(chunk)
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            break
    raw_body = b"".join(chunks)[: MAX_BODY_BYTES + 1]
    headers = {key.lower(): value for key, value in request.headers.items()}
    status_code, body = receive_webhook(source, headers, raw_body, get_request_id())
    return JSONResponse(status_code=status_code, content=body)

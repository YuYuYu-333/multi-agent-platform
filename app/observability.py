"""
可观测性基础：request_id 透传/上下文 +日志脱敏工具。
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar

_request_id_var: ContextVar[str] = ContextVar("request_id", default="")


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:16]}"


def get_request_id() -> str:
    """当前请求的 request_id；不在请求上下文时返回'-'"""
    return _request_id_var.get() or "-"


def mask_phone(phone: str | None) -> str | None:
    """手机号脱敏：138****1234"""
    if not phone:
        return phone
    if len(phone) < 7:
        return "****"
    return f"{phone[:3]}****{phone[-4:]}"


class RequestIdMiddleware:
    """
    纯 ASGI 中间件（不用 BaseHTTPMiddleware，避免影响后续 SSE 流式响应）。
    读取或生成 X-Request-Id，写入 contextvar、scope['state'] 和响应头。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"x-request-id":
                incoming = value.decode("latin-1").strip()
                break

        # 只透传长度和字符集合理的 id，防日志注入；否则自己生成
        if 1 <= len(incoming) <= 64 and all(c.isalnum() or c in "-_" for c in incoming):
            rid = incoming
        else:
            rid = new_request_id()

        token = _request_id_var.set(rid)
        scope.setdefault("state", {})["request_id"] = rid

        async def send_with_header(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", rid.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            _request_id_var.reset(token)

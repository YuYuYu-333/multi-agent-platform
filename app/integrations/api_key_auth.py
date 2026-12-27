"""
外部只读 API Key 鉴权依赖（独立于 JWT Cookie 角色）：
- require_api_key(scope)：校验 X-API-Key → 按 key 限流 → 校验 scope，成功返回 ApiKeyContext
- 每次调用（含被拒的 401/403/429）都写 request_logs（role=api_key / api_key_unknown）
- 限流：按 key_id 进程内滑动窗口（60 秒）；超限返回 429 + Retry-After
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request, status

from app.observability import get_request_id
from app.services.api_keys import authenticate_api_key, touch_last_used
from app.services.tracing import finish_request_log

RATE_WINDOW_SECONDS = 60.0

_lock = threading.Lock()
_hits: dict[str, deque[float]] = {}


@dataclass(frozen=True)
class ApiKeyContext:
    """外部 API Key 调用方上下文：与 JWT 的 customer/admin 角色完全分离。"""

    key_id: str
    name: str
    scopes: tuple[str, ...]
    rate_limit_rpm: int
    request_id: str

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


def reset_rate_limits() -> None:
    """清空进程内限流计数（测试用）。"""
    with _lock:
        _hits.clear()


def check_rate_limit(
    key_id: str, rpm: int, *, now: float | None = None
) -> tuple[bool, int]:
    """滑动窗口限流；返回 (allowed, retry_after_seconds)。"""
    current = time.time() if now is None else now
    limit = max(1, int(rpm))
    with _lock:
        window = _hits.setdefault(key_id, deque())
        cutoff = current - RATE_WINDOW_SECONDS
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= limit:
            wait = RATE_WINDOW_SECONDS - (current - window[0])
            return False, max(1, int(wait) + 1)
        window.append(current)
        return True, 0


def log_api_call(
    ctx: ApiKeyContext,
    request: Request,
    *,
    tool_calls: int = 0,
    status_text: str = "ok",
    error: str = "",
) -> None:
    """有效调用结束后写一条 request_logs（role=api_key）。"""
    started = getattr(request.state, "api_started", None)
    latency_ms = int((time.perf_counter() - started) * 1000) if started else 0
    finish_request_log(
        ctx.request_id,
        user_id=ctx.key_id,
        role="api_key",
        endpoint=request.url.path,
        tool_calls=tool_calls,
        latency_ms=max(0, latency_ms),
        status=status_text,
        error=error,
    )


def require_api_key(scope: str) -> Callable:
    """API Key 依赖工厂：缺少 scope
    403，key 无效/吊销 401，超限 429。"""

    def _checker(request: Request) -> ApiKeyContext:
        started = time.perf_counter()
        request.state.api_started = started
        request_id = get_request_id()
        endpoint = request.url.path

        def _deny(
            status_code: int,
            detail: str,
            *,
            role: str,
            key_id: str,
            log_status: str,
            www_auth: bool = False,
            retry_after: int = 0,
        ) -> HTTPException:
            headers: dict[str, str] = {}
            if www_auth:
                headers["WWW-Authenticate"] = "ApiKey"
            if retry_after > 0:
                headers["Retry-After"] = str(retry_after)
            finish_request_log(
                request_id,
                user_id=key_id,
                role=role,
                endpoint=endpoint,
                latency_ms=int((time.perf_counter() - started) * 1000),
                status=log_status,
                error=detail,
            )
            return HTTPException(status_code, detail=detail, headers=headers or None)

        raw_key = (request.headers.get("x-api-key") or "").strip()
        key = authenticate_api_key(raw_key) if raw_key else None
        if key is None:
            raise _deny(
                status.HTTP_401_UNAUTHORIZED,
                "API Key 无效",
                role="api_key_unknown",
                key_id="",
                log_status="unauthorized",
                www_auth=True,
            )
        if not key["is_active"]:
            raise _deny(
                status.HTTP_401_UNAUTHORIZED,
                "API Key 已失效",
                role="api_key",
                key_id=str(key["key_id"]),
                log_status="unauthorized",
                www_auth=True,
            )
        allowed, retry_after = check_rate_limit(
            str(key["key_id"]), int(key["rate_limit_rpm"])
        )
        if not allowed:
            raise _deny(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "请求过于频繁，请稍后重试",
                role="api_key",
                key_id=str(key["key_id"]),
                log_status="rate_limited",
                retry_after=retry_after,
            )
        if scope not in key["scopes"]:
            raise _deny(
                status.HTTP_403_FORBIDDEN,
                f"缺少 scope: {scope}",
                role="api_key",
                key_id=str(key["key_id"]),
                log_status="forbidden",
            )
        touch_last_used(str(key["key_id"]))
        return ApiKeyContext(
            key_id=str(key["key_id"]),
            name=str(key["name"]),
            scopes=tuple(key["scopes"]),
            rate_limit_rpm=int(key["rate_limit_rpm"]),
            request_id=request_id,
        )

    return _checker

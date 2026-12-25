"""
模型路由：按角色实时读当前档位 → 主档位调用（失败重试 1 次）→ fallback 档位 → 结构化降级。

- 每次调用实时读取 model_settings（切换档位下一次请求即生效）
- 熔断：主档位连续失败 N 次后冷却 T 秒内直接走备用，避免每次都等超时
- fallback 档位未配置/不可用自动跳过；全部失败抛 LLMError，由 Agent 转成友好提示（不裸 500）
- 暴露 degraded / degrade_reason / last_profile / attempts，供 tracing 与 request_logs 记录
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from app.llm.base import BaseLLM, LLMError
from app.llm.openai_client import OpenAICompatLLM
from app.llm.profiles import resolve_profile
from app.services.model_config import get_current_profiles

CB_FAILURE_THRESHOLD = 3
CB_COOLDOWN_SECONDS = 60.0
PRIMARY_MAX_ATTEMPTS = 2  # 首次 + 重试 1 次

_cb_lock = threading.Lock()
_cb_failures: dict[str, int] = {}
_cb_open_until: dict[str, float] = {}


def reset_circuit_breaker() -> None:
    """清空熔断状态（测试/运维用）。"""
    with _cb_lock:
        _cb_failures.clear()
        _cb_open_until.clear()


def circuit_state() -> dict[str, dict[str, Any]]:
    """当前熔断状态快照（后台/测试可读）。"""
    now = time.monotonic()
    with _cb_lock:
        out: dict[str, dict[str, Any]] = {}
        for profile in set(_cb_failures) | set(_cb_open_until):
            until = _cb_open_until.get(profile, 0.0)
            open_now = bool(until and now < until)
            out[profile] = {
                "failures": _cb_failures.get(profile, 0),
                "open": open_now,
                "remaining_seconds": (round(until - now, 1) if open_now else 0.0),
            }
        return out


def _is_open(profile: str, now: float | None = None) -> bool:
    current = now if now is not None else time.monotonic()
    with _cb_lock:
        until = _cb_open_until.get(profile, 0.0)
        if not until:
            return False
        if current < until:
            return True
        # 冷却结束：半开，清空计数让下一次请求再试主档位
        _cb_open_until.pop(profile, None)
        _cb_failures.pop(profile, None)
        return False


def _record_failure(profile: str) -> None:
    with _cb_lock:
        count = _cb_failures.get(profile, 0) + 1
        if count >= CB_FAILURE_THRESHOLD:
            _cb_open_until[profile] = time.monotonic() + CB_COOLDOWN_SECONDS
            _cb_failures[profile] = 0
        else:
            _cb_failures[profile] = count


def _record_success(profile: str) -> None:
    with _cb_lock:
        _cb_failures.pop(profile, None)
        _cb_open_until.pop(profile, None)


def _build_client(profile_name: str) -> BaseLLM:
    resolved = resolve_profile(profile_name)
    return OpenAICompatLLM(
        model=resolved["model"],
        api_key=resolved["api_key"],
        base_url=resolved["base_url"],
    )


class ResilientLLM:
    """按角色封装「主档位重试 → fallback → 抛 LLMError」的流式客户端。"""

    def __init__(
        self,
        role: str = "customer",
        *,
        profiles: dict[str, str] | None = None,
        client_factory: Callable[[str], BaseLLM] | None = None,
    ) -> None:
        self.role = role if role in ("customer", "admin") else "customer"
        self.profiles = dict(profiles or get_current_profiles())
        self.primary_profile = self.profiles.get(self.role, "")
        self.fallback_profile = self.profiles.get("fallback", "")
        self._client_factory = client_factory or _build_client
        self._clients: dict[str, BaseLLM] = {}
        self.model = self._guess_model()
        self.last_profile = ""
        self.last_model = ""
        self.degraded = False
        self.degrade_reason = ""
        self.stream_interrupted = False
        self.attempts: list[str] = []

    def _guess_model(self) -> str:
        for name in (self.primary_profile, self.fallback_profile):
            if not name:
                model = _safe_model(name)
                if model:
                    return model
        return ""

    def _client(self, profile: str) -> BaseLLM:
        client = self._clients.get(profile)
        if client is None:
            client = self._client_factory(profile)
            self._clients[profile] = client
        return client

    def _stream_once(
        self,
        profile: str,
        messages: list[dict],
        tools: list[dict] | None,
        state: dict[str, bool],
    ) -> Iterator[dict]:
        client = self._client(profile)
        self.last_profile = profile
        self.last_model = getattr(client, "model", "") or ""
        for event in client.stream_chat(messages, tools=tools):
            if event.get("type") == "token":
                state["emitted"] = True
            yield event

    def _call_with_retries(
        self,
        profile: str,
        messages: list[dict],
        tools: list[dict] | None,
    ) -> Iterator[dict]:
        """调用指定档位最多 PRIMARY_MAX_ATTEMPTS 次；已吐 token 后再失败不重试，直接上抛。"""
        state = {"emitted": False}
        for _ in range(PRIMARY_MAX_ATTEMPTS):
            self.attempts.append(profile)
            try:
                yield from self._stream_once(profile, messages, tools, state)
                _record_success(profile)
                return
            except LLMError:
                _record_failure(profile)
                if state["emitted"]:
                    self.stream_interrupted = True
                    raise
        raise LLMError(f"档位 {profile} 调用失败")

    def stream_chat(
        self, messages: list[dict], tools: list[dict] | None = None
    ) -> Iterator[dict]:
        self.degraded = False
        self.degrade_reason = ""
        self.stream_interrupted = False
        self.last_profile = ""
        self.last_model = ""
        self.attempts = []
        primary = self.primary_profile
        fallback = self.fallback_profile

        # 1) 主档位（熔断打开则跳过直接走备用）
        if not primary:
            self.degraded = True
            self.degrade_reason = "no_primary_profile"
        elif _is_open(primary):
            self.degraded = True
            self.degrade_reason = f"circuit_open:{primary}"
            self.attempts.append(f"{primary}:circuit_open")
        else:
            try:
                yield from self._call_with_retries(primary, messages, tools)
                return
            except LLMError:
                if self.stream_interrupted:
                    self.degraded = True
                    self.degrade_reason = f"stream_interrupted:{primary}"
                    raise
                self.degraded = True
                self.degrade_reason = f"primary_failed:{primary}"

        # 2) fallback 档位（须已定义/已配置；配置缺失或失败自动落到第 3 层）
        if fallback and fallback != primary:
            try:
                yield from self._call_with_retries(fallback, messages, tools)
                self.degraded = True
                if not self.degrade_reason:
                    self.degrade_reason = f"fallback_used:{fallback}"
                return
            except LLMError:
                if self.stream_interrupted:
                    self.degraded = True
                    self.degrade_reason = f"stream_interrupted:{fallback}"
                    raise

        # 3) 全部失败：抛 LLMError，由上层 Agent 转成结构化降级提示
        if not self.degrade_reason:
            self.degrade_reason = f"all_profiles_failed:{primary or 'none'}"
        self.degraded = True
        raise LLMError("模型服务暂不可用")


def build_llm_for(
    role: str = "customer",
    *,
    client_factory: Callable[[str], BaseLLM] | None = None,
) -> ResilientLLM:
    """按角色实时读取档位，返回带重试/fallb
    ack/熔断的 LLM 客户端。"""
    return ResilientLLM(role=role, client_factory=client_factory)


def _safe_model(profile_name: str) -> str:
    try:
        return resolve_profile(profile_name)["model"]
    except Exception:  # noqa: BLE001 —— 仅用于展示名，解析失败不影响路由
        return ""

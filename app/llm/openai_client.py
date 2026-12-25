"""
OpenAI 兼容 LLM 客户端（DeepSeek / Ollama 等），支持流式文本与流式工具调用聚合。
只负责"一次模型调用怎么发、流式怎么解析"；档位解析与降级重试在 app/llm/router.py。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from openai import OpenAI, OpenAIError

from app.llm.base import LLMError, LLMTurn, ToolCall


class OpenAICompatLLM:
    def __init__(
        self, model: str, api_key: str, base_url: str, timeout: float = 30.0
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        # max_retries=0：重试/降级统一交给上层（M5），这里不悄悄重试
        self._client = OpenAI(
            api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0
        )

    def stream_chat(
        self, messages: list[dict], tools: list[dict] | None = None
    ) -> Iterator[dict]:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},  # 流末尾带 token 用量
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        try:
            stream = self._client.chat.completions.create(**kwargs)
        except OpenAIError as exc:
            # 只暴露异常类型，避免把含 Key 的请求细节带进错误信息
            raise LLMError(f"模型调用失败:{type(exc).__name__}") from None

        content_parts: list[str] = []
        # 流式工具调用是按 index 分片回来的：id/name/arguments 都要按 index 累加
        tool_slots: dict[int, dict[str, str]] = {}
        finish_reason = "stop"
        prompt_tokens = 0
        completion_tokens = 0

        try:
            for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    prompt_tokens = (
                        getattr(usage, "prompt_tokens", None) or prompt_tokens
                    )
                    completion_tokens = (
                        getattr(usage, "completion_tokens", None) or completion_tokens
                    )
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                delta = choice.delta
                if delta is not None:
                    if delta.content:
                        content_parts.append(delta.content)
                        yield {"type": "token", "delta": delta.content}
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            idx = tc.index if tc.index is not None else 0
                            slot = tool_slots.setdefault(
                                idx, {"id": "", "name": "", "arguments": ""}
                            )
                            if tc.id:
                                slot["id"] = tc.id
                            fn = tc.function
                            if fn is not None:
                                if fn.name:
                                    slot["name"] += fn.name
                                if fn.arguments:
                                    slot["arguments"] += fn.arguments
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
        except OpenAIError as exc:
            raise LLMError(f"模型流式输出中断: {type(exc).__name__}") from None

        tool_calls = [
            ToolCall(
                id=slot["id"] or f"call_{idx}",
                name=slot["name"],
                arguments=slot["arguments"] or "{}",
            )
            for idx, slot in sorted(tool_slots.items())
            if slot["name"]
        ]
        turn = LLMTurn(
            content="".join(content_parts),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            model=self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        yield {"type": "turn_end", "turn": turn}

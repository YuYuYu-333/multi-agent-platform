"""
LLM 客户端公共契约：流式事件、工具调用、 回合结果与统一异常。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Protocol


class LLMError(RuntimeError):
    """模型调用失败（网络、鉴权、超时、流式中断等）。"""


@dataclass
class ToolCall:
    id: str  # 模型给出的调用 id，回填 tool 消息时必须原样带回
    name: str
    arguments: str  # 模型输出的 JSON 字符串（原样保存，执行前再解析校验）


@dataclass
class LLMTurn:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


class BaseLLM(Protocol):
    """真实客户端与假客户端都实现同一流式接口。
    stream_chat 是生成器，依次产出：
    - {"type": "token", "delta": "..."} 文本增量（0 条或多条）
    - {"type": "turn_end", "turn": LLMTurn} 本回合结束（恰好一条，且在最后）
    """

    model: str

    def stream_chat(
        self, messages: list[dict], tools: list[dict] | None = None
    ) -> Iterator[dict]: ...

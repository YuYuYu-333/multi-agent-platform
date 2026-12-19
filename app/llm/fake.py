"""
测试用假 LLM：按脚本依次吐出预设回合，不发任何网络请求。"""

from __future__ import annotations

import copy
from collections.abc import Iterator

from app.llm.base import LLMTurn


class FakeLLM:
    def __init__(
        self, script: list[LLMTurn], model: str = "fake-llm", chunk_size: int = 8
    ) -> None:
        self.model = model
        self.chunk_size = max(1, chunk_size)
        self._script = list(script)
        # 记录每次收到的 messages/tools 快照，测试里断言"工具结果有没有回填"等
        self.calls: list[dict] = []

    def stream_chat(
        self, messages: list[dict], tools: list[dict] | None = None
    ) -> Iterator[dict]:
        self.calls.append(
            {"messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)}
        )
        if self._script:
            turn = self._script.pop(0)
        else:
            turn = LLMTurn(content="（假模型脚本已用完）", model=self.model)
        if not turn.model:
            turn.model = self.model
        content = turn.content or ""
        for i in range(0, len(content), self.chunk_size):
            yield {"type": "token", "delta": content[i : i + self.chunk_size]}
        yield {"type": "turn_end", "turn": turn}

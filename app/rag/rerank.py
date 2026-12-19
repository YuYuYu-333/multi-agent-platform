"""
重排客户端：SiliconFlow/rerank（bge-reranker-v2-m3）。
不可用/失败抛 RerankError，由调用方决定降级（退回 RRF 顺序）。
"""
from __future__ import annotations

from typing import Protocol

import httpx

from app.config import settings

RERANK_MODEL = "BAAI/bge-reranker-v2-m3"


class RerankError(RuntimeError):
    """重排服务不可用或返回异常。"""


class Reranker(Protocol):
    """reranker 的鸭子类型接口：测试里可传假实现。"""
    model: str

    @property
    def available(self) -> bool: ...

    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]: ...


class SiliconFlowReranker:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = RERANK_MODEL,
        timeout: float = 15.0,
    ) -> None:
        self.api_key = settings.siliconflow_api_key if api_key is None else api_key
        self.base_url = (base_url or settings.siliconflow_base_url).rstrip("/")
        self.model = model
        self.timeout = timeout


    @property
    def available(self) -> bool:
        return bool(self.api_key)


    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        """返回 [(documents 中的下标, 相关性分数), ...]，按分数降序，最多 top_k 条。"""
        if not documents or top_k <= 0:
            return []
        if not self.api_key:
            raise RerankError("SILICONFLOW_API_KEY 未配置")

        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    f"{self.base_url}/rerank",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json = {
                        "model": self.model,
                        "query": query,
                        "documents": documents,
                        "top_n": min(top_k, len(documents)),
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            # 只带异常类型和状态码，不泄露请求头（含 Key）
            status = getattr(getattr(exc, "response", None), "status_code", None)
            raise RerankError(f"重排请求失败: {type(exc).__name__} status = {status}") from None

        results = payload.get("results")
        if not isinstance(results, list):
            raise RerankError("重排返回格式异常")

        ranked: list[tuple[int, float]] = []
        for item in results:
            idx = item.get("index")
            score = item.get("relevance_score")
            if not isinstance(idx, int) or not (0 <= idx < len(documents)):
                raise RerankError("重排返回的下标非法")
            if not isinstance(score, (int, float)):
                raise RerankError("重排返回的分数非法")
            ranked.append((idx, float(score)))

        ranked.sort(key=lambda pair: pair[1], reverse=True)
        return ranked[:top_k]

"""
向量化客户端：SiliconFlow OpenAI 兼容 /embeddings（bge-m3），批量调用。
调用方用 embedder.available 判断是否可用；失败抛 EmbeddingError，
由索引构建方决定降级（跳过向量，只建 BM25 索引）。
"""
from __future__ import annotations

from typing import Protocol

import httpx

from app.config import settings

EMBEDDING_MODEL = "BAAI/bge-m3"
BATCH_SIZE = 16


class EmbeddingError(RuntimeError):
    """向量化服务不可用或返回异常。"""


class Embedder(Protocol):
    """embedder 的鸭子类型接口：测试里可传假实现，不调真实 API。"""
    model: str

    @property
    def available(self) -> bool: ...

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class SiliconFlowEmbedder:
    def __init__(
            self,
            api_key: str | None = None,
            base_url: str | None = None,
            model: str = EMBEDDING_MODEL,
            batch_size: int = BATCH_SIZE,
            timeout: float = 30.0,
    ) -> None:
        # api_key 为 None 时从统一配置读取；显式传 "" 可强制模拟未配置
        self.api_key = settings.siliconflow_api_key if api_key is None else api_key
        self.base_url = (base_url or settings.siliconflow_base_url).rstrip("/")
        self.model = model
        self.batch_size = batch_size
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if not self.api_key:
            raise EmbeddingError("SILICONFLOW_API_KEY 未配置")

        vectors: list[list[float]] = []
        with httpx.Client(timeout=self.timeout) as client:
            for start in range(0, len(texts), self.batch_size):
                batch = texts[start:start + self.batch_size]
                vectors.extend(self._embed_batch(client, batch))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]

    def _embed_batch(self, client: httpx.Client, batch: list[str]) -> list[list[float]]:
        try:
            resp = client.post(
                f"{self.base_url}/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": batch, "encoding_format": "float"},
            )
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            # 错误信息只保留类型与状态码，绝不把含 Key 的请求头带进日志 / 异常
            status = getattr(getattr(exc, "response", None), "status_code", None)
            raise EmbeddingError(f"向量化请求失败: {type(exc).__name__} status = {status}") from None

        data = payload.get("data")
        if not isinstance(data, list) or len(data) != len(batch):
            raise EmbeddingError("向量化返回数量与输入不一致")
        data = sorted(data, key=lambda item: item.get("index", 0))
        vectors = [item.get("embedding") for item in data]
        if any(not isinstance(v, list) or not v for v in vectors):
            raise EmbeddingError("向量化返回格式异常")
        return vectors

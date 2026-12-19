"""
检索引擎：四路候选（vector / bm25 / rrf / hybrid_rerank）+ 统一 ACL 过滤。
- 所有路线都只对 index.chunks_for(visibilities) 的候选池打分，越权文档不进候选集
- BM25 按可见性子集单独建索引并缓存（同一子集复用）
- RRF 去重键用 chunk_id（不是文本，重复文本块不会被合并）
- 路线不可用时按降级链回退，并在结果里标记 degraded
"""
from __future__ import annotations

import math
import threading
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from app.rag.bm25 import BM25Index
from app.rag.embeddings import Embedder, EmbeddingError, SiliconFlowEmbedder
from app.rag.index import KnowledgeIndex
from app.rag.loader import Chunk
from app.rag.rerank import Reranker, RerankError, SiliconFlowReranker

ROUTES = ("vector", "bm25", "rrf", "hybrid_rerank")
RRF_K = 60  # RRF 平滑常数
RRF_POOL = 20  # 融合/重排前的候选池大小


class RouteUnavailable(RuntimeError):
    """某条检索路线当前不可用（无向量、无 embedding Key、rerank 失败等）。"""


@dataclass(frozen=True)
class RetrievedChunk:
    chunk: Chunk
    score: float

    def to_hit(self) -> dict[str, Any]:
        c = self.chunk
        return {
            "chunk_id": c.chunk_id,
            "citation": f"kb:{c.chunk_id}",
            "source": c.source,
            "title": c.title,
            "heading": c.heading,
            "visibility": c.visibility,
            "text": c.text,
            "score": round(self.score, 4),
        }


@dataclass
class RouteResult:
    requested_route: str  # 调用方要求走的路线
    route: str  # 实际走的路线（降级后可能不同）
    results: list[RetrievedChunk]
    degraded: bool = False
    degraded_reason: str = ""


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


class RetrievalEngine:
    def __init__(self, embedder: Embedder | None = None, reranker: Reranker | None = None) -> None:
        self.embedder = embedder if embedder is not None else SiliconFlowEmbedder()
        self.reranker = reranker if reranker is not None else SiliconFlowReranker()
        self._lock = threading.Lock()
        # key: (id(index), 排序后的可见性元组) → (index 引用, BM25Index)
        self._bm25_cache: dict[tuple[int, tuple[str, ...]], tuple[KnowledgeIndex, BM25Index]] = {}

    # ---------- BM25 子集缓存 ----------
    def _bm25(self, index: KnowledgeIndex, visibilities: tuple[str, ...]) -> BM25Index:
        key = (id(index), tuple(sorted(set(visibilities))))
        with self._lock:
            cached = self._bm25_cache.get(key)
        # 校验 index 是同一个对象，防止 id 复用导致命中旧缓存
        if cached is not None and cached[0] is index:
            return cached[1]
        bm25 = BM25Index(index.chunks_for(visibilities))
        with self._lock:
            self._bm25_cache[key] = (index, bm25)
        return bm25

    # ---------- 单路实现 ----------
    def _vector(
            self,
            index: KnowledgeIndex,
            query: str,
            visibilities: tuple[str, ...],
            top_k: int
    ) -> list[RetrievedChunk]:
        if not index.has_vectors:
            raise RouteUnavailable("索引没有向量（纯 BM25 降级索引）")
        if not self.embedder.available:
            raise RouteUnavailable("embedding 服务未配置（SILICONFLOW_API_KEY 为空）")
        try:
            q_vec = self.embedder.embed_texts([query])[0]
        except EmbeddingError as exc:
            raise RouteUnavailable(f"查询向量化失败: {exc}") from None
        if not any(q_vec):
            raise RouteUnavailable("查询向量为零向量")

        scored: list[tuple[Chunk, float]] = []
        # ACL：只对当前 scope 可见的块打分
        for chunk in index.chunks_for(visibilities):
            vec = index.vectors.get(chunk.chunk_id)
            if not vec or len(vec) != len(q_vec):
                continue
            scored.append((chunk, _cosine(q_vec, vec)))
        scored.sort(key=lambda pair: (-pair[1], pair[0].chunk_id))
        return [RetrievedChunk(chunk, score) for chunk, score in scored[:top_k]]

    def _bm25_search(
            self,
            index: KnowledgeIndex,
            query: str,
            visibilities: tuple[str, ...],
            top_k: int
    ) -> list[RetrievedChunk]:
        bm25 = self._bm25(index, visibilities)
        return [RetrievedChunk(chunk, score) for chunk, score in bm25.search(query, top_k)]

    def _rrf(
            self,
            index: KnowledgeIndex,
            query: str,
            visibilities: tuple[str, ...],
            top_k: int
    ) -> list[RetrievedChunk]:
        pool_k = max(top_k, RRF_POOL)
        vector_hits = self._vector(index, query, visibilities, pool_k)
        bm25_hits = self._bm25_search(index, query, visibilities, pool_k)
        scores: dict[str, float] = defaultdict(float)
        chunks: dict[str, Chunk] = {}
        for hits in (vector_hits, bm25_hits):
            for rank, item in enumerate(hits, start=1):
                cid = item.chunk.chunk_id
                scores[cid] += 1.0 / (RRF_K + rank)  # RRF：两路名次越靠前加分越多
                chunks[cid] = item.chunk
        ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:top_k]
        return [RetrievedChunk(chunks[cid], score) for cid, score in ordered]

    def _hybrid_rerank(
            self,
            index: KnowledgeIndex,
            query: str,
            visibilities: tuple[str, ...],
            top_k: int
    ) -> list[RetrievedChunk]:
        pool = self._rrf(index, query, visibilities, max(top_k, RRF_POOL))
        if not pool:
            return []
        if not self.reranker.available:
            raise RouteUnavailable("rerank 服务未配置（SILICONFLOW_API_KEY 为空）")
        documents = [item.chunk.text for item in pool]
        try:
            ranked = self.reranker.rerank(query, documents, top_k)
        except RerankError as exc:
            raise RouteUnavailable(f"rerank 调用失败: {exc}") from None
        return [RetrievedChunk(pool[idx].chunk, score) for idx, score in ranked]

    def _run_one(self, index, query, visibilities, top_k, route) -> list[RetrievedChunk]:
        if route == "vector":
            return self._vector(index, query, visibilities, top_k)
        if route == "bm25":
            return self._bm25_search(index, query, visibilities, top_k)
        if route == "rrf":
            return self._rrf(index, query, visibilities, top_k)
        if route == "hybrid_rerank":
            return self._hybrid_rerank(index, query, visibilities, top_k)
        raise ValueError(f"未知检索路线: {route}")

    # ---------- 统一入口 ----------
    def run(
            self,
            index: KnowledgeIndex,
            query: str,
            visibilities: tuple[str, ...],
            top_k: int = 5,
            route: str = "bm25",
            *,
            allow_fallback: bool = True,
    ) -> RouteResult:
        """
        执行指定路线；allow_fallback=False 时不可用直接抛RouteUnavailable（评测脚本用）。
        """
        if route not in ROUTES:
            raise ValueError(f"未知检索路线: {route}")
        try:
            results = self._run_one(index, query, visibilities, top_k, route)
            return RouteResult(requested_route=route, route=route, results=results)
        except RouteUnavailable as exc:
            if not allow_fallback:
                raise
            # 降级链：hybrid_rerank → rrf → bm25；vector / rrf → bm25
            if route == "hybrid_rerank":
                try:
                    results = self._run_one(index, query, visibilities, top_k, "rrf")
                    return RouteResult(
                        requested_route=route, route="rrf",
                        results=results,
                        degraded=True,
                        degraded_reason=str(exc),
                    )
                except RouteUnavailable as exc_rrf:
                    exc = exc_rrf
            results = self._run_one(index, query, visibilities, top_k, "bm25")
            return RouteResult(
                requested_route=route,
                route="bm25", results=results,
                degraded=True,
                degraded_reason=str(exc),
            )

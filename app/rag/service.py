"""
知识库检索服务：热重载索引 + scope ACL + 主路线检索，返回统一命中结构。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.rag.embeddings import Embedder
from app.rag.index import DEFAULT_INDEX_PATH, IndexManager, KnowledgeIndex
from app.rag.rerank import Reranker
from app.rag.retrievers import RetrievalEngine, RouteResult, RouteUnavailable
from app.rag.scopes import allowed_visibilities

# 主链路只接实测最优的一路；4 路实验报告产出后按结果更新这里
PRIMARY_ROUTE = "hybrid_rerank"


@dataclass(frozen=True)
class KBSearchResult:
    query: str
    scope: str
    requested_route: str
    route: str
    degraded: bool
    degraded_reason: str
    hits: list[dict[str, Any]]


_lock = threading.Lock()
_manager: IndexManager | None = None
_engine: RetrievalEngine | None = None


def configure(
        *,
        index_path: Path | None = None,
        embedder: Embedder | None = None,
        reranker: Reranker | None = None,
) -> None:
    """测试/脚本可注入索引路径与假 embedder/reranker；生产默认用 data/kb_index.json。"""
    global _manager, _engine
    with _lock:
        _manager = IndexManager(index_path or DEFAULT_INDEX_PATH)
        _engine = RetrievalEngine(embedder=embedder, reranker=reranker)


def _state() -> tuple[IndexManager, RetrievalEngine]:
    global _manager, _engine
    if _manager is None or _engine is None:
        configure()
    return _manager, _engine  # type: ignore[return -value]


def reload_index() -> KnowledgeIndex:
    """强制重读索引文件（管理端重新索引后可调用）。"""
    manager, _ = _state()
    return manager.reload()


def search_knowledge(
        query: str,
        scope: str,
        top_k: int = 5,
        *,
        route: str | None = None,
) -> KBSearchResult:
    """检索入口。scope='customer' → public+customer；'admin'/'internal' → public+admin。"""
    chosen = route or PRIMARY_ROUTE
    visibilities = allowed_visibilities(scope)  # 未知 scope 直接抛 ValueError，绝不放开
    if not query or not query.strip():
        return KBSearchResult(
            query=query,
            scope=scope,
            requested_route=chosen,
            route=chosen,
            degraded=False,
            degraded_reason="",
            hits=[],
        )

    manager, engine = _state()
    index = manager.get()
    result: RouteResult = engine.run(index, query, visibilities, top_k=top_k, route=chosen)
    return KBSearchResult(
        query=query,
        scope=scope,
        requested_route=result.requested_route,
        route=result.route,
        degraded=result.degraded,
        degraded_reason=result.degraded_reason,
        hits=[item.to_hit() for item in result.results],
    )


def run_route_raw(query: str, scope: str, route: str, top_k: int = 5) -> RouteResult:
    """评测脚本用：指定路线跑一次，不降级（不可用直接抛 RouteUnavailable）。"""
    visibilities = allowed_visibilities(scope)
    manager, engine = _state()
    return engine.run(manager.get(), query, visibilities, top_k=top_k, route=route, allow_fallback=False)

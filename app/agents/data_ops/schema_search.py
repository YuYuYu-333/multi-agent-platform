"""
Schema 混合检索：把 12 张业务表转成“表卡”， 按自然语言问题检索最相关的表与字段。
- 路线：BM25 + 向量 → RRF 融合；embedding 未配置/调用失败时降级为纯 BM25（结果标记 degraded）
- schema 来自 describe_schema()（只看白名单业务表），中文说明来自 schema_docs
- 表卡向量按 embedder 对象缓存，同一进程内只向量化一次
"""

from __future__ import annotations

import math
import threading
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.agents.data_ops.schema_docs import (
    COLUMN_DESCRIPTIONS,
    RELATIONS,
    TABLE_DESCRIPTIONS,
)
from app.rag.bm25 import BM25Index
from app.rag.embeddings import Embedder, EmbeddingError, SiliconFlowEmbedder
from app.rag.loader import Chunk
from app.services.sql_guard import describe_schema

RRF_K = 60
POOL_SIZE = 12  # 一共 12 张业务表，候选池取全集

_default_embedder: Embedder | None = None
_default_lock = threading.Lock()
_cache_lock = threading.Lock()
_vectors_cache: dict[int, tuple[Embedder, tuple[str, ...], dict[str, list[float]]]] = {}


@dataclass(frozen=True)
class SchemaSearchResult:
    query: str
    route: str  # "rrf"（混合）或 "bm25"（降级）
    degraded: bool
    degraded_reason: str
    hits: list[dict[str, Any]]


def _card_text(table: str, columns: list[dict[str, Any]]) -> str:
    """把一张表拼成检索用文本：表名 + 中文说明 + 全部字段及说明 + 关联关系。"""
    notes = COLUMN_DESCRIPTIONS.get(table, {})
    col_parts = []
    for col in columns:
        note = notes.get(col["name"], "")

    col_parts.append(f"{col['name']}({note})" if note else col["name"])
    parts = [
        f"{table}：{TABLE_DESCRIPTIONS.get(table, '')}",
        "字段：" + " ".join(col_parts),
    ]
    relations = RELATIONS.get(table, ())
    if relations:
        parts.append("关联：" + "；".join(relations))
    return "\n".join(parts)


def enrich_columns(table: str, columns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给字段补上中文说明，返回新列表（不改入参）。"""
    notes = COLUMN_DESCRIPTIONS.get(table, {})
    return [{**col, "description": notes.get(col["name"], "")} for col in columns]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _get_default_embedder() -> Embedder:
    global _default_embedder
    with _default_lock:
        if _default_embedder is None:
            _default_embedder = SiliconFlowEmbedder()
        return _default_embedder


def _table_vectors(
    embedder: Embedder, tables: list[str], cards: dict[str, str]
) -> dict[str, list[float]]:
    """表卡向量（一次批量向量化 12 张表，之后按 embedder 对象缓存复用）。"""
    texts = tuple(cards[table] for table in tables)
    key = id(embedder)
    with _cache_lock:
        cached = _vectors_cache.get(key)
    # 校验是同一个 embedder 对象且表卡文本未变，防止 id 复用命中旧缓存
    if cached is not None and cached[0] is embedder and cached[1] == texts:
        return cached[2]
    vectors = embedder.embed_texts(list(texts))
    if len(vectors) != len(tables):
        raise EmbeddingError("表结构向量数量与表数量不一致")
    mapping = dict(zip(tables, vectors, strict=True))
    with _cache_lock:
        _vectors_cache[key] = (embedder, texts, mapping)
    return mapping


def search_schema(
    query: str,
    top_k: int = 3,
    *,
    db_path: Path | None = None,
    embedder: Embedder | None = None,
) -> SchemaSearchResult:
    """按问题检索最相关的业务表；embedder 为空时用默认 SiliconFlow 配置。"""
    text_query = (query or "").strip()
    if not text_query or top_k <= 0:
        return SchemaSearchResult(
            query=text_query, route="bm25", degraded=False, degraded_reason="", hits=[]
        )

    schema = describe_schema(db_path=db_path)
    tables = sorted(schema)
    cards = {table: _card_text(table, schema[table]) for table in tables}

    chunks = [
        Chunk(
            chunk_id=table,
            source="schema",
            title=table,
            visibility="admin",
            heading=table,
            text=cards[table],
            content_hash="",
            updated="",
            tags=(),
        )
        for table in tables
    ]
    bm25_hits = [
        (chunk.chunk_id, score)
        for chunk, score in BM25Index(chunks).search(text_query, POOL_SIZE)
    ]

    engine_embedder = embedder if embedder is not None else _get_default_embedder()
    degraded = False
    degraded_reason = ""
    route = "rrf"
    vector_hits: list[tuple[str, float]] = []
    try:
        if not engine_embedder.available:
            raise EmbeddingError("embedding 服务未配置（SILICONFLOW_API_KEY 为空）")
        vectors = _table_vectors(engine_embedder, tables, cards)
        q_vecs = engine_embedder.embed_texts([text_query])
        if not q_vecs or not any(q_vecs[0]):
            raise EmbeddingError("查询向量化结果为空")
        q_vec = q_vecs[0]
        scored = [(table, _cosine(q_vec, vectors[table])) for table in tables]
        scored.sort(key=lambda item: (-item[1], item[0]))
        vector_hits = scored[:POOL_SIZE]
    except EmbeddingError as exc:
        degraded = True
        route = "bm25"
        degraded_reason = f"向量检索降级为 BM25: {exc}"

    if degraded:
        ordered = bm25_hits[:top_k]
    else:
        fused: dict[str, float] = defaultdict(float)
        for hits in (vector_hits, bm25_hits):
            for rank, (table, _score) in enumerate(hits, start=1):
                fused[table] += 1.0 / (RRF_K + rank)
        ordered = sorted(fused.items(), key=lambda item: (-item[1], item[0]))[:top_k]

    hits = [
        {
            "table": table,
            "score": round(score, 4),
            "description": TABLE_DESCRIPTIONS.get(table, ""),
            "columns": enrich_columns(table, schema[table]),
        }
        for table, score in ordered
    ]
    return SchemaSearchResult(
        query=text_query,
        route=route,
        degraded=degraded,
        degraded_reason=degraded_reason,
        hits=hits,
    )

"""
知识库索引：加载 Chunk + 向量 → data/kb_index.json；支持增量复用与热重载。
索引文件结构：
    {
        "version": 1,
        "built_at": "...",
        "embedding_model": "BAAI/bge-m3" | null,
        # null 表示纯 BM25 降级索引
        "chunks": [ {chunk 各字段...}, ... ],
        "vectors": { chunk_id: [float, ...] }
    }
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from app.rag.embeddings import EmbeddingError, Embedder, SiliconFlowEmbedder
from app.rag.loader import Chunk, load_knowledge

logger = logging.getLogger(__name__)

INDEX_VERSION = 1
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KNOWLEDGE_DIR = ROOT / "knowledge"
DEFAULT_INDEX_PATH = ROOT / "data" / "kb_index.json"


@dataclass
class KnowledgeIndex:
    chunks: list[Chunk]
    vectors: dict[str, list[float]] = field(default_factory=dict)
    embedding_model: str | None = None
    built_at: str = ""
    by_id: dict[str, Chunk] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.by_id = {chunk.chunk_id: chunk for chunk in self.chunks}

    @property
    def has_vectors(self) -> bool:
        """只有模型名存在且每块都有向量时才认为可走向量检索。"""
        return (
                self.embedding_model is not None
                and bool(self.chunks)
                and len(self.vectors) == len(self.chunks)
        )

    def chunks_for(self, visibilities: tuple[str, ...] | list[str] | set[str]) -> list[Chunk]:
        """ACL：先按可见性过滤候选池，再做任何打分。"""
        allowed = set(visibilities)
        return [chunk for chunk in self.chunks if chunk.visibility in allowed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": INDEX_VERSION,
            "built_at": self.built_at,
            "embedding_model": self.embedding_model,
            "chunks": [chunk.to_dict() for chunk in self.chunks],
            "vectors": self.vectors,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "KnowledgeIndex":
        if data.get("version") != INDEX_VERSION:
            raise ValueError(f"不支持的索引版本: {data.get('version')}")
        chunks: list[Chunk] = []
        for item in data.get("chunks", []):
            item = dict(item)
            item["tags"] = tuple(item.get("tags") or ())
            chunks.append(Chunk(**item))
        return cls(
            chunks=chunks,
            vectors=data.get("vectors") or {},
            embedding_model=data.get("embedding_model"),
            built_at=data.get("built_at", ""),
        )


@dataclass
class BuildStats:
    doc_count: int
    chunk_count: int
    embedded: int  # 本次实际调用向量化接口的块数
    reused: int  # 复用旧向量的块数
    embedding_model: str | None
    degraded: bool
    degraded_reason: str = ""
    index_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def save_index(index: KnowledgeIndex, index_path: Path = DEFAULT_INDEX_PATH) -> None:
    """原子写盘：先写临时文件再 os.replace，读方永远看到完整 JSON。"""
    index_path = Path(index_path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = index_path.with_suffix(index_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(index.to_dict(), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, index_path)


def load_index(index_path: Path = DEFAULT_INDEX_PATH) -> KnowledgeIndex:
    data = json.loads(Path(index_path).read_text(encoding="utf-8"))
    return KnowledgeIndex.from_dict(data)


def build_index(
        knowledge_dir: Path = DEFAULT_KNOWLEDGE_DIR,
        index_path: Path = DEFAULT_INDEX_PATH,
        embedder: Embedder | None = None,
        *,
        force: bool = False,
        now: datetime | None = None,
) -> BuildStats:
    """
    构建索引：文本没变的块按 content_hash 复用旧向量，只对新文本调用 embedding。
    force=True 忽略旧索引缓存全量重算；embedding 未配置/失败时整份索引降级为纯 BM25。
    """
    knowledge_dir = Path(knowledge_dir)
    index_path = Path(index_path)
    chunks = load_knowledge(knowledge_dir)
    if embedder is None:
        embedder = SiliconFlowEmbedder()

    # 1) 收集旧索引里可复用的向量（按文本 hash，同模型才算数）
    reusable: dict[str, list[float]] = {}
    if not force and index_path.exists():
        try:
            old = load_index(index_path)
            if old.embedding_model == embedder.model:
                for old_chunk in old.chunks:
                    vec = old.vectors.get(old_chunk.chunk_id)
                    if isinstance(vec, list) and vec:
                        reusable[old_chunk.content_hash] = vec
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            logger.warning("旧索引不可用，将全量重建: %s", exc)

    # 2) 当前块按 content_hash 去重（相同文本只嵌入一次）
    hash_to_text: dict[str, str] = {}
    for chunk in chunks:
        hash_to_text.setdefault(chunk.content_hash, chunk.text)
    cached = {h: reusable[h] for h in hash_to_text if h in reusable}
    missing = [h for h in hash_to_text if h not in cached]

    vectors: dict[str, list[float]] = {}
    model: str | None = None
    degraded = False
    degraded_reason = ""

    if not chunks:
        model = None
    elif not missing:
        # 所有文本都在旧索引里，即使现在没配 Key 也能保持向量索引
        model = embedder.model
    elif not embedder.available:
        degraded = True
        degraded_reason = "embedding 服务未配置（SILICONFLOW_API_KEY 为空），降级为纯 BM25"
    else:
        try:
            new_vectors = embedder.embed_texts([hash_to_text[h] for h in missing])
            if len(new_vectors) != len(missing):
                raise EmbeddingError("向量数量与待嵌入文本数量不一致")
            embedded_hash_count = len(missing)
            for content_hash, vec in zip(missing, new_vectors):
                cached[content_hash] = vec
            model = embedder.model
        except EmbeddingError as exc:
            # 失败时整份索引不带向量，避免出现“一半有向量一半没有”的状态
            cached.clear()
            degraded = True
            degraded_reason = f"embedding 调用失败，降级为纯 BM25: {exc}"

    if model is not None:
        vectors = {
            chunk.chunk_id: cached[chunk.content_hash]
            for chunk in chunks
            if chunk.content_hash in cached
        }
        if len(vectors) != len(chunks):
            # 防御性兜底：向量与块对不上就整体降级
            vectors, model = {}, None
            degraded = True
            degraded_reason = "向量与块数量不一致，降级为纯 BM25"

    if model is not None:
        missing_set = set(missing)
        embedded_chunks = sum(1 for c in chunks if c.content_hash in set(missing))
        reused_chunks = len(chunks) - embedded_chunks
    else:
        embedded_chunks = 0
        reused_chunks = 0

    index = KnowledgeIndex(
        chunks=chunks,
        vectors=vectors,
        embedding_model=model,
        built_at=(now or datetime.now()).isoformat(timespec="seconds"),
    )
    save_index(index, index_path)

    return BuildStats(
        doc_count=len({c.source for c in chunks}),
        chunk_count=len(chunks),
        embedded=embedded_chunks,
        reused=reused_chunks,
        embedding_model=model,
        degraded=degraded,
        degraded_reason=degraded_reason,
        index_path=str(index_path),
    )


class IndexManager:
    """持有当前索引，按索引文件 mtime 判断是否变化，实现运行时热重载（无需重启）。"""

    def __init__(self, index_path: Path = DEFAULT_INDEX_PATH) -> None:
        self.index_path = Path(index_path)
        self._lock = threading.Lock()
        self._index: KnowledgeIndex | None = None
        self._mtime_ns: int | None = None

    def get(self) -> KnowledgeIndex:
        with self._lock:
            try:
                mtime_ns = self.index_path.stat().st_mtime_ns
            except FileNotFoundError:
                raise RuntimeError("知识库索引不存在，请先运行 scripts / build_kb.py") from None
            if self._index is None or mtime_ns != self._mtime_ns:
                self._index = load_index(self.index_path)
                self._mtime_ns = mtime_ns
            return self._index

    def reload(self) -> KnowledgeIndex:
        """强制丢弃缓存重新读取（管理端“重新索引”后调用）。"""
        with self._lock:
            self._index = None
            self._mtime_ns = None
        return self.get()

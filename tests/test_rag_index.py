"""
RAG 索引测试：chunk_id 去重、增量重建、热重载、embedding 降级、检索降级链。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.rag.embeddings import EmbeddingError
from app.rag.index import IndexManager, build_index, load_index
from app.rag.retrievers import RetrievalEngine, RouteUnavailable


class FakeEmbedder:
    def __init__(
        self,
        model: str = "fake-embed",
        *,
        available: bool = True,
        fail: bool = False,
    ) -> None:
        self.model = model
        self._available = available
        self.fail = fail
        self.calls: list[list[str]] = []

    @property
    def available(self) -> bool:
        return self._available

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail:
            raise EmbeddingError("boom")
        return [[float(len(t)) + 1.0, 1.0] for t in texts]


class FakeReranker:
    model = "fake-rerank"

    def __init__(self, *, available: bool = True) -> None:
        self._available = available

    @property
    def available(self) -> bool:
        return self._available

    def rerank(
        self, query: str, documents: list[str], top_k: int
    ) -> list[tuple[int, float]]:
        return [(i, 1.0 - i * 0.01) for i in range(min(top_k, len(documents)))]


def _write_doc(path: Path, title: str, visibility: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"title: {title}\n"
        f"visibility: {visibility}\n"
        "tags: [测试]\n"
        "updated: 2026-11-20\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )


@pytest.fixture()
def kb_dir(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    _write_doc(
        root / "public" / "a.md",
        "文档A",
        "public",
        "## 营业时间\n青禾便利店每天 8 点到 22 点营业。\n"
        "## 重复说明\n本段为重复文本内容。",
    )
    _write_doc(
        root / "customer" / "b.md",
        "文档B",
        "customer",
        "## 退货政策\n顾客可以申请七天无理由退货。\n## 重复说明\n本段为重复文本内容。",
    )
    _write_doc(
        root / "admin" / "c.md",
        "文档C",
        "admin",
        "## 排班制度\n员工排班由店长统一安排。",
    )
    return root


def _build_single_doc_index(tmp_path: Path, *, with_vectors: bool) -> Path:
    kb = tmp_path / "kb-single"
    _write_doc(
        kb / "public" / "p.md",
        "公开",
        "public",
        "## 退货\n青禾支持七天无理由退货。",
    )
    index_path = tmp_path / "kb_index.json"
    build_index(kb, index_path, embedder=FakeEmbedder(available=with_vectors))
    return index_path


# ---------------------------------------------------------------------------
# 切块/向量去重与增量重建
# ---------------------------------------------------------------------------


def test_chunk_ids_unique_and_duplicate_text_dedup_embedding(
    kb_dir: Path, tmp_path: Path
):
    index_path = tmp_path / "index.json"
    embedder = FakeEmbedder()
    stats = build_index(kb_dir, index_path, embedder=embedder)

    index = load_index(index_path)
    ids = [c.chunk_id for c in index.chunks]
    assert len(ids) == len(set(ids)) == 5

    by_hash: dict[str, list[str]] = {}
    for chunk in index.chunks:
        by_hash.setdefault(chunk.content_hash, []).append(chunk.chunk_id)
    dup_groups = [v for v in by_hash.values() if len(v) > 1]
    assert len(dup_groups) == 1
    assert len(dup_groups[0]) == 2

    # 相同文本只嵌入一次（5 块里只有 4 段不同文本）
    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 4
    assert stats.chunk_count == 5
    assert stats.embedded == 5
    assert stats.reused == 0
    assert index.has_vectors is True

    dup_ids = dup_groups[0]
    assert index.vectors[dup_ids[0]] == index.vectors[dup_ids[1]]


def test_incremental_rebuild_reuses_unchanged_vectors(kb_dir: Path, tmp_path: Path):
    index_path = tmp_path / "index.json"
    build_index(kb_dir, index_path, embedder=FakeEmbedder())

    # 只改一个文档的一个章节
    _write_doc(
        kb_dir / "customer" / "b.md",
        "文档B",
        "customer",
        "## 退货政策\n顾客可以申请七天无理由退货，生鲜除外。\n"
        "## 重复说明\n本段为重复文本内容。",
    )
    second = FakeEmbedder()
    stats = build_index(kb_dir, index_path, embedder=second)

    assert stats.embedded == 1
    assert stats.reused == 4
    assert len(second.calls) == 1
    assert len(second.calls[0]) == 1
    assert "生鲜除外" in second.calls[0][0]

    index = load_index(index_path)
    assert index.has_vectors is True
    assert len(index.vectors) == 5


def test_force_and_model_change_reembed_all(kb_dir: Path, tmp_path: Path):
    index_path = tmp_path / "index.json"
    build_index(kb_dir, index_path, embedder=FakeEmbedder(model="embed-v1"))

    same_model_force = FakeEmbedder(model="embed-v1")
    stats_force = build_index(kb_dir, index_path, embedder=same_model_force, force=True)
    assert stats_force.embedded == 5
    assert stats_force.reused == 0
    assert len(same_model_force.calls[0]) == 4  # 仍按 hash 去重

    other_model = FakeEmbedder(model="embed-v2")
    stats_model = build_index(kb_dir, index_path, embedder=other_model)
    assert stats_model.embedded == 5
    assert stats_model.reused == 0
    assert stats_model.embedding_model == "embed-v2"
    assert len(other_model.calls[0]) == 4


# ---------------------------------------------------------------------------
# 降级
# ---------------------------------------------------------------------------


def test_embedding_unavailable_degrades_to_bm25(kb_dir: Path, tmp_path: Path):
    index_path = tmp_path / "index.json"
    stats = build_index(kb_dir, index_path, embedder=FakeEmbedder(available=False))
    assert stats.degraded is True
    assert stats.embedding_model is None
    assert "降级" in stats.degraded_reason

    index = load_index(index_path)
    assert index.has_vectors is False
    assert index.vectors == {}
    assert index.embedding_model is None


def test_embedding_failure_degrades_whole_index(kb_dir: Path, tmp_path: Path):
    index_path = tmp_path / "index.json"
    stats = build_index(kb_dir, index_path, embedder=FakeEmbedder(fail=True))
    assert stats.degraded is True
    assert stats.embedding_model is None
    assert "embedding 调用失败" in stats.degraded_reason

    index = load_index(index_path)
    assert index.has_vectors is False
    assert index.vectors == {}


def test_degraded_index_falls_back_to_bm25(tmp_path: Path):
    index = load_index(_build_single_doc_index(tmp_path, with_vectors=False))
    engine = RetrievalEngine(embedder=FakeEmbedder(), reranker=FakeReranker())

    res = engine.run(
        index, "七天无理由退货", ("public", "customer"), top_k=5, route="vector"
    )
    assert res.requested_route == "vector"
    assert res.route == "bm25"
    assert res.degraded is True
    assert res.results

    res_hybrid = engine.run(
        index,
        "七天无理由退货",
        ("public", "customer"),
        top_k=5,
        route="hybrid_rerank",
    )
    assert res_hybrid.route == "bm25"
    assert res_hybrid.degraded is True

    with pytest.raises(RouteUnavailable):
        engine.run(
            index,
            "退货",
            ("public", "customer"),
            route="vector",
            allow_fallback=False,
        )


def test_hybrid_rerank_without_reranker_falls_back_to_rrf(tmp_path: Path):
    index = load_index(_build_single_doc_index(tmp_path, with_vectors=True))
    engine = RetrievalEngine(
        embedder=FakeEmbedder(), reranker=FakeReranker(available=False)
    )
    res = engine.run(
        index,
        "七天无理由退货",
        ("public", "customer"),
        top_k=5,
        route="hybrid_rerank",
    )
    assert res.requested_route == "hybrid_rerank"
    assert res.route == "rrf"
    assert res.degraded is True
    assert res.results


# ---------------------------------------------------------------------------
# 热重载与损坏索引兜底
# ---------------------------------------------------------------------------


def test_index_manager_hot_reload_on_mtime_change(kb_dir: Path, tmp_path: Path):
    index_path = tmp_path / "index.json"
    build_index(kb_dir, index_path, embedder=FakeEmbedder())
    manager = IndexManager(index_path)

    first = manager.get()
    assert first is manager.get()  # 未变化时命中缓存
    first_texts = {c.chunk_id: c.text for c in first.chunks}

    _write_doc(
        kb_dir / "public" / "a.md",
        "文档A",
        "public",
        "## 营业时间\n青禾便利店每天 7 点到 23 点营业。\n"
        "## 重复说明\n本段为重复文本内容。",
    )
    build_index(kb_dir, index_path, embedder=FakeEmbedder())
    # 文件系统 mtime 精度可能不够，显式拨动一下确保触发重载
    stat = index_path.stat()
    os.utime(index_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    second = manager.get()
    assert second is not first
    assert {c.chunk_id: c.text for c in second.chunks} != first_texts
    assert any("7 点" in c.text for c in second.chunks)

    third = manager.reload()
    assert third is not second


def test_corrupt_old_index_falls_back_to_full_rebuild(kb_dir: Path, tmp_path: Path):
    index_path = tmp_path / "index.json"
    index_path.write_text("{not valid json", encoding="utf-8")
    embedder = FakeEmbedder()
    stats = build_index(kb_dir, index_path, embedder=embedder)

    assert stats.degraded is False
    assert stats.embedded == 5
    assert len(embedder.calls[0]) == 4
    assert load_index(index_path).has_vectors is True


def test_load_index_rejects_unknown_version(tmp_path: Path):
    path = tmp_path / "index.json"
    path.write_text(json.dumps({"version": 999, "chunks": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="不支持的索引版本"):
        load_index(path)

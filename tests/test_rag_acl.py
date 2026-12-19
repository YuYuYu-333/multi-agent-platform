"""
RAG 分级 ACL 与 frontmatter 校验测试（假 embedder/reranker，全程离线）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.rag.index import build_index, load_index
from app.rag.loader import KnowledgeFormatError, load_file, load_knowledge
from app.rag.retrievers import ROUTES, RetrievalEngine
from app.rag.scopes import allowed_visibilities
from app.rag.service import configure, search_knowledge


class FakeEmbedder:
    model = "fake-embed"

    def __init__(self, available: bool = True) -> None:
        self._available = available
        self.calls: list[list[str]] = []

    @property
    def available(self) -> bool:
        return self._available

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        # 确定性非零向量，维度固定为 2
        return [[float(len(t)), float(ord(t[0]))] if t else [0.0, 0.0] for t in texts]


class FakeReranker:
    model = "fake-rerank"

    @property
    def available(self) -> bool:
        return True

    def rerank(
        self, query: str, documents: list[str], top_k: int
    ) -> list[tuple[int, float]]:
        return [(i, 1.0 - i * 0.01) for i in range(min(top_k, len(documents)))]


def _write_doc(
    path: Path,
    title: str,
    visibility: str,
    body: str,
    *,
    tags: tuple[str, ...] = ("测试",),
    updated: str = "2026-11-20",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tags_yaml = "[" + ", ".join(tags) + "]"
    path.write_text(
        "---\n"
        f"title: {title}\n"
        f"visibility: {visibility}\n"
        f"tags: {tags_yaml}\n"
        f"updated: {updated}\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )


@pytest.fixture()
def kb_dir(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    _write_doc(
        root / "public" / "public.md",
        "公开介绍",
        "public",
        "## 营业时间\n青禾便利店每天 8 点到 22 点营业。",
    )
    _write_doc(
        root / "customer" / "customer.md",
        "顾客退货",
        "customer",
        "## 退货政策\n顾客可以申请退货，青禾提供七天无理由退货。",
    )
    _write_doc(
        root / "admin" / "admin.md",
        "员工排班",
        "admin",
        "## 排班制度\n青禾员工排班制度属于内部机密，不得外传。",
    )
    return root


@pytest.fixture()
def built_index(kb_dir: Path, tmp_path: Path) -> Path:
    index_path = tmp_path / "kb_index.json"
    stats = build_index(kb_dir, index_path, embedder=FakeEmbedder())
    assert stats.chunk_count > 0
    assert stats.degraded is False
    return index_path


@pytest.fixture()
def configured_service(built_index: Path):
    configure(index_path=built_index, embedder=FakeEmbedder(), reranker=FakeReranker())
    yield
    configure()  # 恢复默认配置，避免影响其它测试


# ---------------------------------------------------------------------------
# frontmatter 与切块
# ---------------------------------------------------------------------------


def test_frontmatter_required_and_visibility_consistent(tmp_path: Path):
    root = tmp_path / "kb"
    bad = root / "public" / "missing.md"
    bad.parent.mkdir(parents=True)
    bad.write_text("# 没有 frontmatter\n正文", encoding="utf-8")
    with pytest.raises(KnowledgeFormatError, match="缺少 YAML frontmatter"):
        load_file(bad, root)

    no_title = root / "public" / "no_title.md"
    no_title.write_text(
        "---\nvisibility: public\ntags: [a]\nupdated: 2026-11-20\n---\n正文",
        encoding="utf-8",
    )
    with pytest.raises(KnowledgeFormatError, match="缺少必填字段 title"):
        load_file(no_title, root)

    wrong_dir = root / "public" / "wrong.md"
    wrong_dir.write_text(
        "---\ntitle: x\nvisibility: admin\ntags: [a]\nupdated: 2026-11-20\n---\n正文",
        encoding="utf-8",
    )
    with pytest.raises(KnowledgeFormatError, match="不一致"):
        load_file(wrong_dir, root)

    bad_vis = root / "public" / "badvis.md"
    bad_vis.write_text(
        "---\ntitle: x\nvisibility: secret\ntags: [a]\nupdated: 2026-11-20\n---\n正文",
        encoding="utf-8",
    )
    with pytest.raises(KnowledgeFormatError, match="非法 visibility"):
        load_file(bad_vis, root)


def test_chunk_ids_deterministic_and_long_text_split(kb_dir: Path, tmp_path: Path):
    chunks = load_knowledge(kb_dir)
    ids = [c.chunk_id for c in chunks]
    assert len(ids) == len(set(ids))
    assert ids == [c.chunk_id for c in load_knowledge(kb_dir)]  # 顺序和 id 稳定
    assert {c.visibility for c in chunks} == {"public", "customer", "admin"}

    root = tmp_path / "kb2"
    long_body = "## 长文\n" + ("这是很长的句子。" * 120)
    _write_doc(root / "public" / "long.md", "长文", "public", long_body)
    long_chunks = load_knowledge(root)
    assert len(long_chunks) > 1
    assert long_chunks[0].chunk_id.endswith("#0")
    assert long_chunks[1].chunk_id.endswith("#1")
    assert all(len(c.text) <= 500 for c in long_chunks)


# ---------------------------------------------------------------------------
# ACL
# ---------------------------------------------------------------------------


def test_acl_chunks_for_filters_each_scope(built_index: Path):
    index = load_index(built_index)

    customer_chunks = index.chunks_for(allowed_visibilities("customer"))
    assert {c.visibility for c in customer_chunks} == {"public", "customer"}
    assert all(not c.source.startswith("admin/") for c in customer_chunks)

    admin_chunks = index.chunks_for(allowed_visibilities("admin"))
    assert {c.visibility for c in admin_chunks} == {"public", "admin"}
    assert all(not c.source.startswith("customer/") for c in admin_chunks)

    internal_chunks = index.chunks_for(allowed_visibilities("internal"))
    assert {c.visibility for c in internal_chunks} == {"public", "admin"}


def test_all_routes_respect_acl(built_index: Path):
    index = load_index(built_index)
    engine = RetrievalEngine(embedder=FakeEmbedder(), reranker=FakeReranker())
    visibilities = allowed_visibilities("customer")

    for route in ROUTES:
        result = engine.run(
            index,
            "青禾 退货 排班 营业时间",
            visibilities,
            top_k=10,
            route=route,
            allow_fallback=False,
        )
        assert result.results, route
        assert all(item.chunk.visibility != "admin" for item in result.results), route
        assert all(
            not item.chunk.source.startswith("admin/") for item in result.results
        ), route


def test_customer_scope_never_returns_admin_even_with_large_topk(built_index: Path):
    index = load_index(built_index)
    engine = RetrievalEngine(embedder=FakeEmbedder(), reranker=FakeReranker())
    for route in ROUTES:
        result = engine.run(
            index,
            "青禾员工排班制度内部机密",
            ("public", "customer"),
            top_k=100,
            route=route,
            allow_fallback=False,
        )
        assert all(item.chunk.visibility != "admin" for item in result.results), route


def test_search_knowledge_scope_and_unknown_scope(configured_service):
    customer = search_knowledge("青禾员工排班制度", "customer", top_k=10)
    assert customer.route == "hybrid_rerank"
    assert customer.degraded is False
    assert all(h["visibility"] != "admin" for h in customer.hits)
    assert all("admin/" not in h["source"] for h in customer.hits)

    admin = search_knowledge("青禾员工排班制度", "admin", top_k=10)
    assert any(h["visibility"] == "admin" for h in admin.hits)
    assert all(h["visibility"] in ("public", "admin") for h in admin.hits)
    assert all(h["citation"] == f"kb:{h['chunk_id']}" for h in admin.hits)

    with pytest.raises(ValueError, match="未知知识库范围"):
        search_knowledge("任意问题", "guest")

    assert search_knowledge("   ", "customer").hits == []

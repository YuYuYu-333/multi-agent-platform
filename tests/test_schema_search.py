"""Schema 混合检索测试：混合 RRF、embedding
不可用/失败降级 BM25、缓存复用、MCP
接入。"""

from __future__ import annotations

from app.agents.data_ops.schema_search import search_schema
from app.rag.embeddings import EmbeddingError
from app.tools.sql_tool import mcp_query_schema

_TOPIC_WORDS = (
    ("sales", ("销售", "订单", "金额", "渠道", "成交", "支付")),
    ("customer", ("客户", "会员", "复购", "注册")),
    ("stock", ("库存", "安全库存", "缺货", "预警")),
    ("shift", ("排班", "早班", "中班", "晚班", "班次", "员工", "店长")),
    ("material", ("物料", "包装", "清洁", "耗材", "盘点")),
    ("logistics", ("物流", "运单", "签收", "轨迹", "发货", "承运")),
    ("aftersale", ("售后", "退款", "退货", "换货", "工单")),
    ("product", ("商品", "品类", "标价", "规格")),
    ("store", ("门店", "大区", "城市", "开业")),
)


def _embed(text: str) -> list[float]:
    return [float(sum(text.count(word) for word in words)) for _, words in _TOPIC_WORDS]


class FakeEmbedder:
    model = "fake-embed"

    def __init__(
        self, *, available: bool = True, fail: Exception | None = None
    ) -> None:
        self._available = available
        self._fail = fail
        self.embed_calls = 0

    @property
    def available(self) -> bool:
        return self._available

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += 1
        if self._fail is not None:
            raise self._fail
        return [_embed(text) for text in texts]


def test_hybrid_finds_expected_tables(test_db_path):
    embedder = FakeEmbedder()
    cases = [
        ("各渠道有效销售额", "orders"),
        ("排班早班员工", "shifts"),
        ("库存低于安全库存预警", "inventory"),
        ("客户复购率", "customers"),
    ]
    for query, expected in cases:
        result = search_schema(query, db_path=test_db_path, embedder=embedder)
        assert result.route == "rrf"
        assert result.degraded is False
        assert result.degraded_reason == ""
        assert result.hits, query
        assert result.hits[0]["table"] == expected, (
            query,
            [h["table"] for h in result.hits],
        )


def test_hit_contains_description_and_column_notes(test_db_path):
    result = search_schema(
        "排班早班员工", db_path=test_db_path, embedder=FakeEmbedder()
    )
    hit = result.hits[0]
    assert hit["table"] == "shifts"
    assert "排班" in hit["description"]
    cols = {col["name"]: col for col in hit["columns"]}
    assert cols["version"]["description"].startswith("版本号")
    assert hit["score"] > 0


def test_degrade_to_bm25_when_embedder_unavailable(test_db_path):
    result = search_schema(
        "排班早班员工", db_path=test_db_path, embedder=FakeEmbedder(available=False)
    )
    assert result.route == "bm25"
    assert result.degraded is True
    assert "未配置" in result.degraded_reason
    assert result.hits[0]["table"] == "shifts"
    assert result.hits[0]["score"] > 0


def test_degrade_to_bm25_when_embedding_fails(test_db_path):
    embedder = FakeEmbedder(fail=EmbeddingError("boom"))
    result = search_schema("库存安全库存", db_path=test_db_path, embedder=embedder)
    assert result.route == "bm25"
    assert result.degraded is True
    assert "boom" in result.degraded_reason
    assert result.hits[0]["table"] == "inventory"


def test_degrade_when_query_vector_is_zero(test_db_path):
    result = search_schema("你好", db_path=test_db_path, embedder=FakeEmbedder())
    assert result.route == "bm25"
    assert result.degraded is True
    assert "向量" in result.degraded_reason


def test_top_k_and_empty_query(test_db_path):
    result = search_schema(
        "排班早班员工", top_k=2, db_path=test_db_path, embedder=FakeEmbedder()
    )
    assert len(result.hits) == 2

    empty = search_schema("  ", db_path=test_db_path, embedder=FakeEmbedder())
    assert empty.hits == []
    assert empty.route == "bm25"
    assert empty.degraded is False


def test_table_vectors_cached_across_queries(test_db_path):
    embedder = FakeEmbedder()
    search_schema("排班早班员工", db_path=test_db_path, embedder=embedder)
    assert embedder.embed_calls == 2  # 12 张表卡 1 次 + 查询 1 次

    search_schema("库存低于安全库存", db_path=test_db_path, embedder=embedder)
    assert embedder.embed_calls == 3  # 表卡向量复用，只向量化新查询


def test_mcp_schema_query_mode(monkeypatch, test_db_path):
    monkeypatch.setattr(
        "app.agents.data_ops.schema_search._get_default_embedder",
        lambda: FakeEmbedder(),
    )
    result = mcp_query_schema(query="排班早班员工", db_path=test_db_path)
    assert result["ok"] is True
    assert result["route"] == "rrf"
    assert result["degraded"] is False
    assert next(iter(result["tables"])) == "shifts"
    assert result["tables"]["shifts"]["columns"][0]["description"]

    monkeypatch.setattr(
        "app.agents.data_ops.schema_search._get_default_embedder",
        lambda: FakeEmbedder(available=False),
    )
    degraded = mcp_query_schema(query="库存安全库存", db_path=test_db_path)
    assert degraded["ok"] is True
    assert degraded["route"] == "bm25"
    assert degraded["degraded"] is True
    assert "未配置" in degraded["degraded_reason"]
    assert next(iter(degraded["tables"])) == "inventory"


def test_mcp_schema_single_table_has_column_description(test_db_path):
    result = mcp_query_schema("orders", db_path=test_db_path)
    assert result["ok"] is True
    cols = {col["name"]: col for col in result["tables"]["orders"]}
    assert cols["status"]["description"].startswith("状态")

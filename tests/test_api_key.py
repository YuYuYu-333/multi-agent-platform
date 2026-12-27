"""
只读 API Key 测试（离线）：明文仅创建时返回、库里只存哈希、无效/吊销 401、scope 403、无法访问 chat/admin、只读工具白名单断言、按 key 限流 429 + Retry-After、调用（含 401/403/429）全写 request_logs、最近使用时间、管理 API 与审计。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing

import pytest

from app.agents.customer_service import internal as internal_module
from app.agents.customer_service import tools as customer_tools_module
from app.agents.data_ops import tools as data_ops_tools_module
from app.db import get_connection
from app.deps import CallerContext
from app.integrations import delivery_service
from app.integrations.api_key_auth import reset_rate_limits
from app.rag.service import KBSearchResult
from app.services.api_keys import (
    create_api_key,
    hash_api_key,
    list_api_keys,
    revoke_api_key,
)
from app.tools.registry import (
    API_KEY_READONLY_TOOLS,
    ROLE_API_KEY,
    api_key_tool_allowed,
    assert_api_key_tool_allowed,
    tools_for_api_key,
    tools_for_role,
)

KB_ENDPOINT = "/api/integration/v1/kb/search"
DATA_ENDPOINT = "/api/integration/v1/data/query"


def _admin_caller() -> CallerContext:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT user_id, display_name FROM users "
            "WHERE role = 'admin' AND is_active = 1 ORDER BY user_id LIMIT 1"
        ).fetchone()
    return CallerContext(
        user_id=row["user_id"],
        role="admin",
        customer_id=None,
        display_name=row["display_name"],
        request_id="req_ak_admin",
        is_internal=True,
    )


def _create_key(scopes: list[str], rpm: int = 60, name: str = "测试 Key") -> dict:
    result = create_api_key(_admin_caller(), name, scopes, rpm)
    assert result["ok"] is True, result
    return result


def _cleanup_keys(*key_ids: str) -> None:
    with closing(get_connection()) as conn:
        for key_id in key_ids:
            conn.execute("DELETE FROM api_keys WHERE key_id = ? ", (key_id,))
            conn.execute(
                "DELETE FROM audit_logs WHERE target_type = 'api_key' AND target_id = ? ",
                (key_id,),
            )
        conn.commit()


def _clear_api_logs() -> None:
    with closing(get_connection()) as conn:
        conn.execute(
            "DELETE FROM request_logs WHERE role IN ('api_key', 'api_key_unknown')"
        )
        conn.commit()


def _cleanup_deliveries(*delivery_ids: str) -> None:
    with closing(get_connection()) as conn:
        for did in delivery_ids:
            conn.execute("DELETE FROM deliveries WHERE delivery_id = ? ", (did,))
        conn.execute("DELETE FROM audit_logs WHERE target_type = 'delivery'")
        conn.commit()


def _login(client, username: str) -> None:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": "Demo@123456"}
    )
    assert resp.status_code == 200


def _fake_search(query, scope, top_k=5, *, route=None):
    hits = [
        {
            "citation": "kb:admin/policy#1",
            "source": "admin/policy.md",
            "heading": "退换货",
            "text": "示例片段",
            "score": 0.9,
        }
    ]
    return KBSearchResult(
        query=query,
        scope=scope,
        requested_route="hybrid_rerank",
        route="bm25",
        degraded=False,
        degraded_reason="",
        hits=hits[:top_k],
    )


@pytest.fixture(autouse=True)
def _api_key_cleanup(test_settings):
    reset_rate_limits()
    _clear_api_logs()
    yield
    reset_rate_limits()
    _clear_api_logs()


def test_create_key_plaintext_once_and_hash_only(test_settings):
    created = _create_key(["kb:read"], rpm=10, name="报表 Key")
    key_id = created["key_id"]
    raw = created["api_key"]
    try:
        assert raw.startswith(f"mak_{key_id}_")
        assert created["message"]
        with closing(get_connection(readonly=True)) as conn:
            row = dict(
                conn.execute(
                    "SELECT * FROM api_keys WHERE key_id = ? ", (key_id,)
                ).fetchone()
            )
        assert row["key_hash"] == hash_api_key(raw)
        assert row["key_hash"] != raw
        assert len(row["key_hash"]) == 64
        assert row["scopes"] == "kb:read"
        assert row["rate_limit_rpm"] == 10
        assert row["is_active"] == 1
        assert row["created_by"] == _admin_caller().user_id
        assert row["last_used_at"] is None

        listed = list_api_keys()
        item = next(x for x in listed["items"] if x["key_id"] == key_id)
        assert set(item) == {
            "key_id",
            "name",
            "key_prefix",
            "scopes",
            "rate_limit_rpm",
            "is_active",
            "created_by",
            "created_at",
            "last_used_at",
            "revoked_at",
        }
        dumped = json.dumps(listed, ensure_ascii=False)
        assert raw not in dumped
        assert row["key_hash"] not in dumped

        with closing(get_connection(readonly=True)) as conn:
            audits = conn.execute(
                "SELECT * FROM audit_logs WHERE target_type = 'api_key' "
                "AND target_id = ? ",
                (key_id,),
            ).fetchall()
        assert [a["action"] for a in audits] == ["api_key_created"]
        assert raw not in (audits[0]["detail_json"] or "")
    finally:
        _cleanup_keys(key_id)


def test_create_key_validation(test_settings):
    admin = _admin_caller()
    assert create_api_key(admin, "", ["kb:read"])["code"] == "invalid_name"
    assert create_api_key(admin, "x", [])["code"] == "invalid_scopes"
    assert (
        create_api_key(admin, "x", ["kb:read", "write:all"])["code"] == "invalid_scopes"
    )
    assert create_api_key(admin, "x", ["kb:read"], 0)["code"] == "invalid_rate_limit"
    assert create_api_key(admin, "x", ["kb:read"], 601)["code"] == "invalid_rate_limit"
    customer = CallerContext("U003", "customer", "C00001", "客户", "req_x")
    assert create_api_key(customer, "x", ["kb:read"])["code"] == "forbidden"


def test_invalid_and_revoked_key_401_and_logged(client, test_settings):
    admin = _admin_caller()
    created = _create_key(["kb:read"])
    key_id = created["key_id"]
    raw = created["api_key"]
    try:
        r1 = client.post(
            KB_ENDPOINT,
            json={"query": "退货"},
            headers={
                "X-API-Key": "mak_k00000000_bogus",
                "X-Request-Id": "req-ak-invalid",
            },
        )
        assert r1.status_code == 401
        r2 = client.post(
            KB_ENDPOINT,
            json={"query": "退货"},
            headers={"X-Request-Id": "req-ak-nokey"},
        )
        assert r2.status_code == 401
        revoke_api_key(key_id, admin)
        r3 = client.post(
            KB_ENDPOINT,
            json={"query": "退货"},
            headers={"X-API-Key": raw, "X-Request-Id": "req-ak-revoked"},
        )
        assert r3.status_code == 401
        assert "失效" in r3.json()["detail"]

        ids = ("req-ak-invalid", "req-ak-nokey", "req-ak-revoked")
        with closing(get_connection(readonly=True)) as conn:
            rows = {
                row["request_id"]: dict(row)
                for row in conn.execute(
                    "SELECT * FROM request_logs WHERE request_id IN (?, ?, ?)", ids
                ).fetchall()
            }
        assert rows["req-ak-invalid"]["role"] == "api_key_unknown"
        assert rows["req-ak-invalid"]["status"] == "unauthorized"
        assert rows["req-ak-invalid"]["endpoint"] == KB_ENDPOINT
        assert rows["req-ak-nokey"]["role"] == "api_key_unknown"
        assert rows["req-ak-revoked"]["role"] == "api_key"
        assert rows["req-ak-revoked"]["user_id"] == key_id
        assert rows["req-ak-revoked"]["status"] == "unauthorized"
    finally:
        _cleanup_keys(key_id)


def test_scope_enforced_403_and_logged(client, test_settings):
    kb_only = _create_key(["kb:read"])
    deliv_only = _create_key(["deliveries:read"])
    try:
        r1 = client.post(
            DATA_ENDPOINT,
            json={"tool": "run_sql", "arguments": {"sql": "SELECT 1 AS n"}},
            headers={
                "X-API-Key": kb_only["api_key"],
                "X-Request-Id": "req-ak-noscope",
            },
        )
        assert r1.status_code == 403
        assert "data:read" in r1.json()["detail"]
        r2 = client.get(
            "/api/integration/v1/deliveries/DLV-NOPE",
            headers={"X-API-Key": kb_only["api_key"]},
        )
        assert r2.status_code == 403
        r3 = client.post(
            KB_ENDPOINT,
            json={"query": "退货"},
            headers={"X-API-Key": deliv_only["api_key"]},
        )
        assert r3.status_code == 403
        with closing(get_connection(readonly=True)) as conn:
            log = conn.execute(
                "SELECT * FROM request_logs WHERE request_id = 'req-ak-noscope'"
            ).fetchone()
        assert log["role"] == "api_key"
        assert log["user_id"] == kb_only["key_id"]
        assert log["status"] == "forbidden"
        assert log["endpoint"] == DATA_ENDPOINT
    finally:
        _cleanup_keys(kb_only["key_id"], deliv_only["key_id"])


def test_kb_search_endpoint_and_request_log(client, test_settings, monkeypatch):
    monkeypatch.setattr("app.api.integration_v1.search_knowledge", _fake_search)
    created = _create_key(["kb:read"])
    key_id = created["key_id"]
    raw = created["api_key"]
    try:
        resp = client.post(
            KB_ENDPOINT,
            json={"query": "退换货政策", "top_k": 3},
            headers={"X-API-Key": raw, "X-Request-Id": "req-ak-kb"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["query"] == "退换货政策"
        assert isinstance(body["hits"], list) and len(body["hits"]) == 1
        with closing(get_connection(readonly=True)) as conn:
            log = dict(
                conn.execute(
                    "SELECT * FROM request_logs WHERE request_id = 'req-ak-kb'"
                ).fetchone()
            )
            key_row = dict(
                conn.execute(
                    "SELECT * FROM api_keys WHERE key_id = ? ", (key_id,)
                ).fetchone()
            )
        assert log["role"] == "api_key"
        assert log["user_id"] == key_id
        assert log["endpoint"] == KB_ENDPOINT
        assert log["status"] == "ok"
        assert log["tool_calls"] == 1
        assert log["latency_ms"] >= 0
        assert key_row["last_used_at"]
    finally:
        _cleanup_keys(key_id)


def test_data_query_readonly_tools_and_blocks_high_risk(client, test_settings):
    created = _create_key(["data:read"])
    headers = {"X-API-Key": created["api_key"]}
    try:
        sql_resp = client.post(
            DATA_ENDPOINT,
            json={
                "tool": "run_sql",
                "arguments": {"sql": "SELECT COUNT(*) AS n FROM orders"},
            },
            headers=headers,
        )
        assert sql_resp.status_code == 200
        sql_body = sql_resp.json()
        assert sql_body["ok"] is True and sql_body["tool"] == "run_sql"
        assert sql_body["rows"][0]["n"] > 0

        emp = client.post(
            DATA_ENDPOINT,
            json={"tool": "query_employees", "arguments": {"limit": 2}},
            headers=headers,
        )
        assert emp.status_code == 200 and emp.json()["ok"] is True

        blocked = (
            "propose_action",
            "query_escalations",
            "query_service_stats",
            "create_escalation",
            "unknown_tool",
        )
        for tool_name in blocked:
            resp = client.post(
                DATA_ENDPOINT,
                json={"tool": tool_name, "arguments": {}},
                headers=headers,
            )
            assert resp.status_code == 403, tool_name
    finally:
        _cleanup_keys(created["key_id"])


def test_data_query_blocks_write_sql(client, test_settings):
    created = _create_key(["data:read"])
    try:
        with closing(get_connection(readonly=True)) as conn:
            before = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        resp = client.post(
            DATA_ENDPOINT,
            json={"tool": "run_sql", "arguments": {"sql": "DELETE FROM orders"}},
            headers={"X-API-Key": created["api_key"]},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is False
        with closing(get_connection(readonly=True)) as conn:
            after = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        assert after == before
    finally:
        _cleanup_keys(created["key_id"])


def test_deliveries_receipt_endpoint(client, test_settings):
    source_id = f"ESC-AK-{uuid.uuid4().hex[:8]}"
    artifacts = [("ticket", {"artifact_type": "ticket", "escalation_id": source_id})]
    ids = delivery_service.enqueue_deliveries(
        source_type="escalation",
        source_id=source_id,
        artifacts=artifacts,
        request_id="req_ak_src",
    )
    did = ids[0]
    created = _create_key(["deliveries:read"])
    try:
        resp = client.get(
            f"/api/integration/v1/deliveries/{did}",
            headers={
                "X-API-Key": created["api_key"],
                "X-Request-Id": "req-ak-receipt",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        delivery = body["delivery"]
        assert delivery["delivery_id"] == did
        assert delivery["status"] == "queued"
        assert delivery["artifact_type"] == "ticket"
        assert "payload" not in delivery

        missing = client.get(
            "/api/integration/v1/deliveries/DLV-NOPE",
            headers={
                "X-API-Key": created["api_key"],
                "X-Request-Id": "req-ak-receipt-missing",
            },
        )
        assert missing.status_code == 404
        with closing(get_connection(readonly=True)) as conn:
            log = conn.execute(
                "SELECT * FROM request_logs WHERE request_id = 'req-ak-receipt-missing'"
            ).fetchone()
        assert log["status"] == "not_found"
    finally:
        _cleanup_keys(created["key_id"])
        _cleanup_deliveries(did)


def test_api_key_cannot_access_chat_or_admin(client, test_settings):
    created = _create_key(["kb:read", "data:read", "deliveries:read"])
    headers = {"X-API-Key": created["api_key"], "X-Request-Id": "req-ak-cross"}
    try:
        assert (
            client.get("/api/chat/customer/sessions", headers=headers).status_code
            == 401
        )
        assert (
            client.get("/api/chat/admin/sessions", headers=headers).status_code == 401
        )
        assert client.get("/api/admin/traces", headers=headers).status_code == 401
        assert client.get("/api/admin/api-keys", headers=headers).status_code == 401
        assert client.get("/api/admin/models", headers=headers).status_code == 401
        resp = client.post("/api/admin/actions/ACT-NOTEXIST/approve", headers=headers)
        assert resp.status_code == 401
    finally:
        _cleanup_keys(created["key_id"])


def test_registry_whitelist_assertions(test_settings):
    expected = {
        "search_kb",
        "search_schema",
        "run_sql",
        "query_employees",
        "query_shifts",
        "query_inventory",
        "query_materials",
    }
    assert set(API_KEY_READONLY_TOOLS) == expected
    forbidden = (
        "propose_action",
        "create_escalation",
        "query_escalations",
        "query_service_stats",
        "list_products",
        "get_my_orders",
        "get_order_detail",
        "get_logistics",
        "calc_price_difference",
        "approve_action",
        "reject_action",
        "unknown_tool",
    )
    for name in forbidden:
        assert api_key_tool_allowed(name) is False
        with pytest.raises(PermissionError):
            assert_api_key_tool_allowed(name)
    for name in expected:
        spec = assert_api_key_tool_allowed(name)
        assert spec.readonly is True
        assert spec.high_risk is False
        assert ROLE_API_KEY in spec.allowed_roles

    def _schema_names(module) -> set[str]:
        return {item["function"]["name"] for item in module.TOOL_SCHEMAS}

    admin_names = {spec.name for spec in tools_for_role("admin")}
    customer_names = {spec.name for spec in tools_for_role("customer")}
    internal_names = {spec.name for spec in tools_for_role("internal")}
    assert admin_names == _schema_names(data_ops_tools_module)
    assert customer_names == _schema_names(customer_tools_module)
    assert internal_names == _schema_names(internal_module)
    assert expected == {spec.name for spec in tools_for_api_key(["data:read"])}
    assert {spec.name for spec in tools_for_api_key(["kb:read"])} == {"search_kb"}
    assert tools_for_api_key(["deliveries:read"]) == ()


def test_rate_limit_429_with_retry_after(client, test_settings, monkeypatch):
    monkeypatch.setattr("app.api.integration_v1.search_knowledge", _fake_search)
    created = _create_key(["kb:read"], rpm=2)
    headers = {"X-API-Key": created["api_key"]}
    try:
        for _ in range(2):
            resp = client.post(KB_ENDPOINT, json={"query": "退货"}, headers=headers)
            assert resp.status_code == 200
        limited = client.post(
            KB_ENDPOINT,
            json={"query": "退货"},
            headers={**headers, "X-Request-Id": "req-ak-limited"},
        )
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) >= 1
        assert "频繁" in limited.json()["detail"]
        with closing(get_connection(readonly=True)) as conn:
            log = conn.execute(
                "SELECT * FROM request_logs WHERE request_id = 'req-ak-limited'"
            ).fetchone()
        assert log["role"] == "api_key"
        assert log["user_id"] == created["key_id"]
        assert log["status"] == "rate_limited"
        assert log["endpoint"] == KB_ENDPOINT
    finally:
        _cleanup_keys(created["key_id"])


def test_admin_api_keys_endpoints(client, test_settings):
    assert (
        client.post(
            "/api/admin/api-keys", json={"name": "x", "scopes": ["kb:read"]}
        ).status_code
        == 401
    )
    _login(client, "user001")
    assert (
        client.post(
            "/api/admin/api-keys", json={"name": "x", "scopes": ["kb:read"]}
        ).status_code
        == 403
    )
    client.cookies.clear()
    _login(client, "admin01")
    created = client.post(
        "/api/admin/api-keys",
        json={"name": "外部报表", "scopes": ["kb:read"], "rate_limit_rpm": 5},
    )
    assert created.status_code == 200
    data = created.json()
    key_id = data["key_id"]
    raw = data["api_key"]
    try:
        assert raw.startswith(f"mak_{key_id}_")
        listed = client.get("/api/admin/api-keys").json()
        item = next(x for x in listed["items"] if x["key_id"] == key_id)
        assert item["name"] == "外部报表"
        assert item["scopes"] == ["kb:read"]
        assert item["rate_limit_rpm"] == 5
        assert "api_key" not in item and "key_hash" not in item
        assert raw not in json.dumps(listed, ensure_ascii=False)

        revoked = client.post(f"/api/admin/api-keys/{key_id}/revoke")
        assert revoked.status_code == 200
        assert revoked.json()["already_revoked"] is False
        again = client.post(f"/api/admin/api-keys/{key_id}/revoke")
        assert again.status_code == 200
        assert again.json()["already_revoked"] is True
        assert client.post("/api/admin/api-keys/knope/revoke").status_code == 404
        bad = client.post(
            "/api/admin/api-keys", json={"name": "bad", "scopes": ["kb:write"]}
        )
        assert bad.status_code == 400

        with closing(get_connection(readonly=True)) as conn:
            actions = [
                row["action"]
                for row in conn.execute(
                    "SELECT action FROM audit_logs WHERE target_type = 'api_key' "
                    "AND target_id = ?ORDER BY audit_id",
                    (key_id,),
                ).fetchall()
            ]
        assert actions == ["api_key_created", "api_key_revoked"]

        client.cookies.clear()
        use = client.post(
            KB_ENDPOINT, json={"query": "退货"}, headers={"X-API-Key": raw}
        )
        assert use.status_code == 401
    finally:
        client.cookies.clear()
        _cleanup_keys(key_id)

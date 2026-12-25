"""
外部交付（outbox）测试（离线）：转人工 ticket、审批 todo/table_row 映射、幂等、local_mock 落盘、webhook 签名头与重试、失败不回滚、载荷脱敏、连接器配置不外泄。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from app.agents.customer_service.tools import (
    execute_tool as customer_execute_tool,
)
from app.db import get_connection
from app.deps import CallerContext
from app.integrations import connectors, delivery_service
from app.integrations.config import public_connectors
from app.integrations.webhook_security import sign_payload
from app.services.approval import approve_action, get_action
from app.tools.ops_tools import propose_action

C1 = CallerContext("U003", "customer", "C00001", "曾桂", "req_delivery")
INV = "INV00001"


@pytest.fixture(autouse=True)
def _fast_delivery(monkeypatch):
    monkeypatch.setattr(delivery_service, "BACKOFF_SECONDS", ())
    monkeypatch.setattr(connectors, "HTTP_TRANSPORT", None)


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
        request_id="req_delivery_admin",
        is_internal=True,
    )


def _create_action(action_type: str, params: dict, reason: str = "测试原因") -> str:
    result = propose_action(action_type, params, reason, _admin_caller())
    assert result["ok"] is True, result
    return str(result["action_id"])


def _cleanup_action(action_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM pending_actions WHERE action_id = ? ", (action_id,))
        conn.execute(
            "DELETE FROM audit_logs WHERE target_type = 'pending_action' AND target_id = ? ",
            (action_id,),
        )
        conn.commit()


def _cleanup_deliveries(*delivery_ids: str) -> None:
    with closing(get_connection()) as conn:
        for did in delivery_ids:
            conn.execute("DELETE FROM deliveries WHERE delivery_id = ? ", (did,))
        conn.execute("DELETE FROM audit_logs WHERE target_type = 'delivery'")
        conn.commit()


def _deliveries_for_source(source_type: str, source_id: str) -> list[dict]:
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT * FROM deliveries WHERE source_type = ? AND source_id = ? "
            "ORDER BY artifact_type",
            (source_type, source_id),
        ).fetchall()
    return [delivery_service._row_to_delivery(row) for row in rows]


def _read_quantity() -> int:
    with closing(get_connection(readonly=True)) as conn:
        return int(
            conn.execute(
                "SELECT quantity FROM inventory WHERE inventory_id = ? ", (INV,)
            ).fetchone()["quantity"]
        )


def _restore_quantity(quantity: int) -> None:
    with closing(get_connection()) as conn:
        conn.execute(
            "UPDATE inventory SET quantity = ? WHERE inventory_id = ? ",
            (quantity, INV),
        )
        conn.commit()


def _create_session(user_id: str) -> str:
    session_id = f"TESTSESS{uuid.uuid4().hex[:10].upper()}"
    now = datetime.now().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO chat_sessions (session_id, user_id, channel, title, created_at, updated_at) "
            "VALUES (?, ?, 'customer', '交付测试会话', ?, ?) ",
            (session_id, user_id, now, now),
        )
        conn.commit()
    return session_id


def _cleanup_session(session_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM escalations WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM chat_sessions WHERE session_id = ? ", (session_id,))
        conn.commit()


def _webhook_config() -> dict:
    return {
        "type": "generic_webhook",
        "enabled": True,
        "artifact_types": ["ticket", "todo", "table_row"],
        "url_env": "INTEGRATION_WEBHOOK_URL",
        "secret_env": "INTEGRATION_WEBHOOK_SECRET",
    }


def _webhook_settings() -> SimpleNamespace:
    return SimpleNamespace(
        integration_webhook_url="https://downstream.test/hook",
        integration_webhook_secret="whsec-test",
    )


def _read_jsonl(path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_escalation_delivers_ticket_local_mock(test_settings, tmp_path, monkeypatch):
    monkeypatch.setattr(connectors, "ROOT", tmp_path)
    session_id = _create_session("U003")
    esc_id = ""
    ids: list[str] = []
    args = json.dumps(
        {"summary": "用户要求人工", "reason": "明确要求人工"}, ensure_ascii=False
    )
    try:
        res = customer_execute_tool(
            "create_escalation", args, C1, session_id=session_id
        )
        assert res["ok"] is True and res["created"] is True
        esc_id = res["escalation_id"]
        rows = _deliveries_for_source("escalation", esc_id)
        ids = [r["delivery_id"] for r in rows]
        assert len(rows) == 1
        row = rows[0]
        assert row["artifact_type"] == "ticket"
        assert row["connector"] == "local_mock"
        assert row["status"] == "delivered"
        assert row["attempts"] == 1
        assert row["request_id"] == "req_delivery"
        assert row["payload"]["escalation_id"] == esc_id
        assert row["payload"]["question_summary"] == "用户要求人工"

        path = tmp_path / "data" / "mock_downstream" / "tickets.jsonl"
        lines = _read_jsonl(path)
        mine = [x for x in lines if x["delivery_id"] == row["delivery_id"]]
        assert len(mine) == 1
        assert mine[0]["payload"]["reason"] == "明确要求人工"

        # 再次调用：同会话未关闭工单复用，不新建交付
        again = customer_execute_tool(
            "create_escalation", args, C1, session_id=session_id
        )
        assert again["created"] is False
        assert len(_deliveries_for_source("escalation", esc_id)) == 1
    finally:
        _cleanup_deliveries(*ids)
        _cleanup_session(session_id)


def test_shift_assign_approval_delivers_todo_and_table_row(
    test_settings, tmp_path, monkeypatch
):
    monkeypatch.setattr(connectors, "ROOT", tmp_path)
    caller = _admin_caller()
    with closing(get_connection()) as conn:
        shift = conn.execute(
            "SELECT * FROM shifts ORDER BY shift_id LIMIT 1"
        ).fetchone()
        emp = conn.execute(
            "SELECT employee_id, name FROM employees "
            "WHERE store_id = ? AND status = 'active' AND employee_id != ? "
            "ORDER BY employee_id LIMIT 1",
            (shift["store_id"], shift["employee_id"]),
        ).fetchone()
    sid = shift["shift_id"]
    aid = ""
    ids: list[str] = []
    try:
        aid = _create_action(
            "shift_assign", {"shift_id": sid, "employee_id": emp["employee_id"]}
        )
        assert approve_action(aid, caller)["ok"] is True
        rows = _deliveries_for_source("pending_action", aid)
        ids = [r["delivery_id"] for r in rows]
        assert sorted(r["artifact_type"] for r in rows) == ["table_row", "todo"]
        assert all(r["status"] == "delivered" for r in rows)
        todo = next(r for r in rows if r["artifact_type"] == "todo")
        assert todo["payload"]["assignee"] == emp["employee_id"]
        assert todo["payload"]["assignee_name"] == emp["name"]
        assert todo["payload"]["work_date"] == shift["work_date"]
        assert todo["payload"]["shift_type"] == shift["shift_type"]
        table_row = next(r for r in rows if r["artifact_type"] == "table_row")
        assert table_row["payload"]["table"] == "shifts"
        assert table_row["payload"]["key"] == {"shift_id": sid}
        assert table_row["payload"]["after"]["employee_id"] == emp["employee_id"]

        todo_lines = _read_jsonl(tmp_path / "data/mock_downstream/todos.jsonl")
        assert any(x["delivery_id"] == todo["delivery_id"] for x in todo_lines)
        row_lines = _read_jsonl(tmp_path / "data/mock_downstream/table_rows.jsonl")
        assert any(x["delivery_id"] == table_row["delivery_id"] for x in row_lines)
    finally:
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE shifts SET employee_id = ?, version = ? WHERE shift_id = ? ",
                (shift["employee_id"], shift["version"], sid),
            )
            conn.commit()
        _cleanup_deliveries(*ids)
        if aid:
            _cleanup_action(aid)


def test_inventory_and_material_approvals_create_table_row(
    test_settings, tmp_path, monkeypatch
):
    monkeypatch.setattr(connectors, "ROOT", tmp_path)
    caller = _admin_caller()
    orig = _read_quantity()
    with closing(get_connection(readonly=True)) as conn:
        mat = conn.execute(
            "SELECT material_id, quantity FROM materials ORDER BY material_id LIMIT 1"
        ).fetchone()
    mid = mat["material_id"]
    m_orig = int(mat["quantity"])
    aid1 = ""
    aid2 = ""
    ids: list[str] = []
    try:
        aid1 = _create_action(
            "inventory_adjust", {"inventory_id": INV, "delta": 3}, "库存"
        )
        assert approve_action(aid1, caller)["ok"] is True
        rows1 = _deliveries_for_source("pending_action", aid1)
        ids.extend(r["delivery_id"] for r in rows1)
        assert len(rows1) == 1
        assert rows1[0]["artifact_type"] == "table_row"
        assert rows1[0]["status"] == "delivered"
        assert rows1[0]["payload"]["table"] == "inventory"
        assert rows1[0]["payload"]["key"] == {"inventory_id": INV}
        assert rows1[0]["payload"]["after"]["quantity"] == orig + 3

        aid2 = _create_action(
            "material_adjust", {"material_id": mid, "delta": 2}, "物料"
        )
        assert approve_action(aid2, caller)["ok"] is True
        rows2 = _deliveries_for_source("pending_action", aid2)
        ids.extend(r["delivery_id"] for r in rows2)
        assert len(rows2) == 1
        assert rows2[0]["artifact_type"] == "table_row"
        assert rows2[0]["status"] == "delivered"
        assert rows2[0]["payload"]["table"] == "materials"
        assert rows2[0]["payload"]["key"] == {"material_id": mid}
        assert rows2[0]["payload"]["after"]["quantity"] == m_orig + 2
    finally:
        _restore_quantity(orig)
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE materials SET quantity = ? WHERE material_id = ? ",
                (m_orig, mid),
            )
            conn.commit()
        _cleanup_deliveries(*ids)
        if aid1:
            _cleanup_action(aid1)
        if aid2:
            _cleanup_action(aid2)


def test_enqueue_is_idempotent(test_settings, tmp_path, monkeypatch):
    monkeypatch.setattr(connectors, "ROOT", tmp_path)
    artifacts = [
        (
            "ticket",
            delivery_service.build_ticket_payload(
                {"escalation_id": "ESC-TEST-IDEM", "question_summary": "幂等测试"}
            ),
        )
    ]
    ids1 = delivery_service.enqueue_deliveries(
        source_type="escalation",
        source_id="ESC-TEST-IDEM",
        artifacts=artifacts,
        request_id="req_idem",
    )
    ids2 = delivery_service.enqueue_deliveries(
        source_type="escalation",
        source_id="ESC-TEST-IDEM",
        artifacts=artifacts,
        request_id="req_idem",
    )
    try:
        assert ids1 == ids2 and len(ids1) == 1
        first = delivery_service.process_delivery(ids1[0])
        second = delivery_service.process_delivery(ids1[0])
        assert first["ok"] is True and first["already_delivered"] is False
        assert second["ok"] is True and second["already_delivered"] is True
        row = delivery_service.get_delivery(ids1[0])
        assert row["attempts"] == 1 and row["status"] == "delivered"
        lines = _read_jsonl(tmp_path / "data/mock_downstream/tickets.jsonl")
        assert len([x for x in lines if x["delivery_id"] == ids1[0]]) == 1
    finally:
        _cleanup_deliveries(*ids1)


def test_payload_sanitization():
    raw = {
        "question_summary": "退货",
        "phone": "13812341234",
        "api_key": "sk-not-real",
        "nested": {"mobile": "13900001111", "token": "abc", "ok": 1},
    }
    cleaned = delivery_service._sanitize(raw)
    assert cleaned["phone"] == "138****1234"
    assert "api_key" not in cleaned
    assert cleaned["nested"] == {"mobile": "139****1111", "ok": 1}
    ticket = delivery_service.build_ticket_payload(
        {"escalation_id": "ESC-X", "question_summary": "x", "phone": "13812341234"}
    )
    assert set(ticket) == {
        "artifact_type",
        "escalation_id",
        "session_id",
        "customer_id",
        "question_summary",
        "reason",
        "status",
        "created_at",
    }


def test_generic_webhook_signs_and_delivers(test_settings, monkeypatch):
    monkeypatch.setattr("app.integrations.config.settings", _webhook_settings())
    monkeypatch.setattr(
        connectors,
        "get_connector_config",
        lambda name: _webhook_config() if name == "generic_webhook" else None,
    )
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.content
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(connectors, "HTTP_TRANSPORT", httpx.MockTransport(handler))
    artifacts = [
        (
            "ticket",
            delivery_service.build_ticket_payload(
                {"escalation_id": "ESC-WH", "question_summary": "webhook 测试"}
            ),
        )
    ]
    ids = delivery_service.enqueue_deliveries(
        source_type="escalation",
        source_id="ESC-WH",
        artifacts=artifacts,
        request_id="req_wh",
        connector_name="generic_webhook",
    )
    try:
        res = delivery_service.process_delivery(ids[0])
        assert res["ok"] is True
        row = res["delivery"]
        assert row["status"] == "delivered"
        assert row["connector"] == "generic_webhook"
        headers = captured["headers"]
        assert headers["x-event-id"] == row["delivery_id"]
        timestamp = headers["x-timestamp"]
        assert headers["x-signature"] == sign_payload(
            "whsec-test", timestamp, captured["body"]
        )
        body = json.loads(captured["body"].decode("utf-8"))
        assert body["escalation_id"] == "ESC-WH"
    finally:
        _cleanup_deliveries(*ids)


def test_webhook_failure_retries_then_manual_retry(test_settings, monkeypatch):
    monkeypatch.setattr("app.integrations.config.settings", _webhook_settings())
    monkeypatch.setattr(
        connectors,
        "get_connector_config",
        lambda name: _webhook_config() if name == "generic_webhook" else None,
    )
    calls = {"n": 0}

    def fail_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="down")

    monkeypatch.setattr(connectors, "HTTP_TRANSPORT", httpx.MockTransport(fail_handler))
    artifacts = [("todo", {"artifact_type": "todo", "title": "重试测试"})]
    ids = delivery_service.enqueue_deliveries(
        source_type="pending_action",
        source_id="ACT-RETRY",
        artifacts=artifacts,
        request_id="req_retry",
        connector_name="generic_webhook",
    )
    try:
        res = delivery_service.process_delivery(ids[0])
        assert res["ok"] is False and res["code"] == "delivery_failed"
        assert calls["n"] == delivery_service.MAX_ATTEMPTS == 3
        row = delivery_service.get_delivery(ids[0])
        assert row["status"] == "failed" and row["attempts"] == 3
        assert "HTTP 503" in row["last_error"]

        def ok_handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200)

        monkeypatch.setattr(
            connectors, "HTTP_TRANSPORT", httpx.MockTransport(ok_handler)
        )
        retried = delivery_service.retry_delivery(ids[0])
        assert retried["ok"] is True
        row2 = retried["delivery"]
        assert row2["status"] == "delivered" and row2["attempts"] == 4
        assert row2["last_error"] == ""

        before = calls["n"]
        again = delivery_service.retry_delivery(ids[0])
        assert again["ok"] is True and again["already_delivered"] is True
        assert calls["n"] == before
    finally:
        _cleanup_deliveries(*ids)


def test_delivery_failure_does_not_rollback_approval(test_settings, monkeypatch):
    caller = _admin_caller()
    orig = _read_quantity()
    aid = ""
    ids: list[str] = []
    try:

        def boom(self, delivery, payload):
            raise RuntimeError("downstreamdown")

        monkeypatch.setattr(connectors.LocalMockConnector, "deliver", boom)
        aid = _create_action(
            "inventory_adjust", {"inventory_id": INV, "delta": 4}, "交付失败测试"
        )
        res = approve_action(aid, caller)
        assert res["ok"] is True and res["status"] == "applied"
        assert _read_quantity() == orig + 4
        assert get_action(aid)["status"] == "applied"
        rows = _deliveries_for_source("pending_action", aid)
        ids = [r["delivery_id"] for r in rows]
        assert len(rows) == 1
        assert rows[0]["status"] == "failed"
        assert "连接器异常" in rows[0]["last_error"]
    finally:
        _restore_quantity(orig)
        _cleanup_deliveries(*ids)
        if aid:
            _cleanup_action(aid)


def test_disabled_connector_marks_failed(test_settings):
    artifacts = [("ticket", {"artifact_type": "ticket"})]
    ids = delivery_service.enqueue_deliveries(
        source_type="escalation",
        source_id="ESC-DISABLED",
        artifacts=artifacts,
        connector_name="generic_webhook",
    )
    try:
        res = delivery_service.process_delivery(ids[0])
        assert res["ok"] is False
        row = res["delivery"]
        assert row["status"] == "failed"
        assert row["attempts"] == 1
        assert "不存在或未启用" in row["last_error"]
    finally:
        _cleanup_deliveries(*ids)


def test_public_connectors_hide_secrets():
    items = public_connectors()
    names = {item["name"] for item in items}
    assert {"local_mock", "generic_webhook"} <= names
    for item in items:
        assert set(item) == {"name", "type", "enabled", "artifact_types"}
        text = json.dumps(item, ensure_ascii=False)
        assert "SECRET" not in text and "URL" not in text

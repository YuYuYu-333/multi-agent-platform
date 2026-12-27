"""
管理端接入 API 测试（离线）：权限隔离、交付列表/详情/手动重试、关联请求日志、webhook 事件筛选、连接器概览不外泄密钥。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing

import pytest

from app.db import get_connection
from app.integrations import connectors, delivery_service
from app.services.tracing import finish_request_log


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch):
    monkeypatch.setattr(delivery_service, "BACKOFF_SECONDS", ())


def _login(client, username: str) -> None:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": "Demo@123456"}
    )
    assert resp.status_code == 200


def _cleanup_deliveries(*delivery_ids: str) -> None:
    with closing(get_connection()) as conn:
        for did in delivery_ids:
            conn.execute("DELETE FROM deliveries WHERE delivery_id = ? ", (did,))
        conn.execute("DELETE FROM audit_logs WHERE target_type = 'delivery'")
        conn.commit()


def _cleanup_events(*event_ids: str) -> None:
    with closing(get_connection()) as conn:
        for eid in event_ids:
            conn.execute("DELETE FROM webhook_events WHERE event_id = ? ", (eid,))
        conn.commit()


def _cleanup_request_log(request_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM request_logs WHERE request_id = ? ", (request_id,))
        conn.commit()


def test_integrations_admin_requires_admin(client, test_settings):
    paths = (
        "/api/admin/integrations/deliveries",
        "/api/admin/integrations/webhook-events",
        "/api/admin/integrations/connectors",
    )
    for path in paths:
        assert client.get(path).status_code == 401
    _login(client, "user001")
    for path in paths:
        assert client.get(path).status_code == 403
    client.cookies.clear()


def test_delivery_list_detail_and_manual_retry(
    client, test_settings, tmp_path, monkeypatch
):
    monkeypatch.setattr(connectors, "ROOT", tmp_path)
    source_id = f"ESC-ADM-{uuid.uuid4().hex[:8]}"
    req_id = f"req-admin-{uuid.uuid4().hex[:8]}"
    finish_request_log(
        req_id,
        user_id="U003",
        role="customer",
        endpoint="/api/chat/customer/stream",
        model="deepseek-flash",
        status="ok",
    )
    ids = delivery_service.enqueue_deliveries(
        source_type="escalation",
        source_id=source_id,
        artifacts=[("ticket", {"artifact_type": "ticket", "escalation_id": source_id})],
        request_id=req_id,
    )
    did = ids[0]
    try:
        _login(client, "admin01")
        listed = client.get(
            "/api/admin/integrations/deliveries",
            params={"artifact_type": "ticket", "status": "queued", "limit": 100},
        )
        assert listed.status_code == 200
        items = listed.json()["items"]
        mine = next(x for x in items if x["delivery_id"] == did)
        assert mine["request_log"]["model"] == "deepseek-flash"
        assert all(x["status"] == "queued" for x in items)

        detail = client.get(f"/api/admin/integrations/deliveries/{did}")
        assert detail.status_code == 200
        assert detail.json()["delivery"]["request_log"]["role"] == "customer"

        retried = client.post(f"/api/admin/integrations/deliveries/{did}/retry")
        assert retried.status_code == 200
        body = retried.json()
        assert body["ok"] is True
        assert body["delivery"]["status"] == "delivered"

        again = client.post(f"/api/admin/integrations/deliveries/{did}/retry")
        assert again.status_code == 200
        assert again.json()["already_delivered"] is True

        missing = client.get("/api/admin/integrations/deliveries/DLV-NOPE")
        assert missing.status_code == 404
        missing_retry = client.post("/api/admin/integrations/deliveries/DLV-NOPE/retry")
        assert missing_retry.status_code == 404
        bad_status = client.get(
            "/api/admin/integrations/deliveries", params={"status": "bogus"}
        )
        assert bad_status.status_code == 400
    finally:
        client.cookies.clear()
        _cleanup_deliveries(did)
        _cleanup_request_log(req_id)


def test_webhook_events_list_and_filters(client, test_settings):
    ok_id = f"evt-admin-ok-{uuid.uuid4().hex[:6]}"
    bad_id = f"evt-admin-bad-{uuid.uuid4().hex[:6]}"
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO webhook_events(event_id, source, event_type, signature_ok, "
            "payload_json, request_id, received_at) "
            "VALUES (?, 'erp', 'order.created', 1, ?, 'req_w1', '2026-12-27T10:00:00') ",
            (ok_id, json.dumps({"type": "order.created"})),
        )
        conn.execute(
            "INSERT INTO webhook_events(event_id, source, event_type, signature_ok, "
            "payload_json, request_id, received_at) "
            "VALUES (?, 'erp', 'rejected', 0, ?, 'req_w2', '2026-12-27T10:00:01') ",
            (bad_id, json.dumps({"error": "invalid_signature"})),
        )
        conn.commit()
    try:
        _login(client, "admin01")
        rejected = client.get(
            "/api/admin/integrations/webhook-events",
            params={"source": "erp", "signature_ok": "0", "limit": 100},
        )
        assert rejected.status_code == 200
        items = rejected.json()["items"]
        event_ids = {x["event_id"] for x in items}
        assert bad_id in event_ids and ok_id not in event_ids
        assert all(x["signature_ok"] is False for x in items)

        accepted = client.get(
            "/api/admin/integrations/webhook-events",
            params={"signature_ok": "1", "limit": 100},
        )
        assert any(x["event_id"] == ok_id for x in accepted.json()["items"])
        bad_query = client.get(
            "/api/admin/integrations/webhook-events",
            params={"signature_ok": "2"},
        )
        assert bad_query.status_code == 400
    finally:
        client.cookies.clear()
        _cleanup_events(ok_id, bad_id)


def test_connectors_overview_hides_secrets(client, test_settings):
    _login(client, "admin01")
    try:
        resp = client.get("/api/admin/integrations/connectors")
        assert resp.status_code == 200
        items = resp.json()["connectors"]
        names = {x["name"] for x in items}
        assert {"local_mock", "generic_webhook"} <= names
        for item in items:
            assert set(item) == {"name", "type", "enabled", "artifact_types"}
        text = json.dumps(items, ensure_ascii=False)
        assert "SECRET" not in text
        assert "URL" not in text
        assert "output_dir" not in text
    finally:
        client.cookies.clear()

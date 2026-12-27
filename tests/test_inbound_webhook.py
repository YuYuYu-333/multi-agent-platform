"""
入站 webhook 测试（离线）：验签通过落库、X-Event-Id 幂等、签名错误/过期/缺头/未知 source/ 超限/非法 JSON 均拒绝且以 signature_ok=0 落库，且不触发任何业务写入。
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.db import get_connection
from app.integrations.webhook_security import sign_payload
from app.services.inbound_webhooks import MAX_BODY_BYTES

FAKE_SETTINGS = SimpleNamespace(
    erp_webhook_secret="erp-secret", crm_webhook_secret="crm-secret"
)


@pytest.fixture(autouse=True)
def _fake_webhook_settings(monkeypatch):
    monkeypatch.setattr("app.integrations.config.settings", FAKE_SETTINGS)


@pytest.fixture()
def event_mark(test_settings):
    with closing(get_connection()) as conn:
        mark = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM webhook_events"
        ).fetchone()["m"]
    yield mark
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM webhook_events WHERE id > ? ", (mark,))
        conn.commit()


def _new_events(mark: int) -> list[dict]:
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT * FROM webhook_events WHERE id > ? ORDER BY id", (mark,)
        ).fetchall()
    return [dict(row) for row in rows]


def _signed_post(
    client,
    source: str = "erp",
    payload=None,
    *,
    secret: str = "erp-secret",
    event_id: str | None = None,
    timestamp: str | None = None,
    signature: str | None = None,
    raw: bytes | None = None,
):
    if raw is not None:
        body = raw
    else:
        data = payload if payload is not None else {"type": "order.created", "data": {}}
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    ts = str(int(time.time())) if timestamp is None else timestamp
    headers = {
        "X-Timestamp": ts,
        "X-Signature": (
            sign_payload(secret, ts, body) if signature is None else signature
        ),
    }
    if event_id is not None:
        headers["X-Event-Id"] = event_id
    return client.post(
        f"/api/integrations/webhook/{source}", content=body, headers=headers
    )


def _count(table: str) -> int:
    with closing(get_connection(readonly=True)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"])


def test_valid_event_accepted_and_stored(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    before = {
        "escalations": _count("escalations"),
        "pending_actions": _count("pending_actions"),
        "chat_sessions": _count("chat_sessions"),
        "chat_messages": _count("chat_messages"),
    }
    resp = _signed_post(
        client,
        "erp",
        payload={"type": "order.created", "data": {"order_id": "QH1"}},
        event_id=eid,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"ok": True, "duplicate": False, "event_id": eid}
    events = _new_events(event_mark)
    assert len(events) == 1
    row = events[0]
    assert row["event_id"] == eid
    assert row["source"] == "erp"
    assert row["event_type"] == "order.created"
    assert row["signature_ok"] == 1
    assert row["request_id"] == resp.headers["x-request-id"]
    assert json.loads(row["payload_json"])["data"]["order_id"] == "QH1"
    # 只收不触发业务写入
    assert _count("escalations") == before["escalations"]
    assert _count("pending_actions") == before["pending_actions"]
    assert _count("chat_sessions") == before["chat_sessions"]
    assert _count("chat_messages") == before["chat_messages"]


def test_duplicate_event_id_is_idempotent(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    first = _signed_post(client, "erp", event_id=eid)
    second = _signed_post(client, "erp", event_id=eid)
    assert first.status_code == 200 and first.json()["duplicate"] is False
    assert second.status_code == 200 and second.json()["duplicate"] is True
    events = _new_events(event_mark)
    assert len(events) == 1
    assert events[0]["event_id"] == eid


def test_invalid_signature_rejected_and_logged(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    resp = _signed_post(client, "erp", secret="wrong-secret", event_id=eid)
    assert resp.status_code == 401
    assert resp.json()["code"] == "invalid_signature"
    events = _new_events(event_mark)
    assert len(events) == 1
    assert events[0]["signature_ok"] == 0
    assert events[0]["event_type"] == "rejected"
    assert json.loads(events[0]["payload_json"]) == {"error": "invalid_signature"}


def test_expired_timestamp_rejected(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    old_ts = str(int(time.time()) - 400)
    resp = _signed_post(client, "erp", event_id=eid, timestamp=old_ts)
    assert resp.status_code == 401
    assert resp.json()["code"] == "timestamp_expired"
    events = _new_events(event_mark)
    assert len(events) == 1 and events[0]["signature_ok"] == 0
    assert json.loads(events[0]["payload_json"]) == {"error": "timestamp_expired"}


def test_missing_headers_rejected(client, event_mark):
    resp = _signed_post(client, "erp", event_id=None)
    assert resp.status_code == 401
    assert resp.json()["code"] == "missing_headers"
    events = _new_events(event_mark)
    assert len(events) == 1 and events[0]["signature_ok"] == 0


def test_unknown_and_disabled_source_rejected(client, event_mark):
    eid1 = f"evt-test-{uuid.uuid4().hex[:8]}"
    unknown = _signed_post(client, "unknownsrc", event_id=eid1)
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "unknown_source"

    eid2 = f"evt-test-{uuid.uuid4().hex[:8]}"
    disabled = _signed_post(client, "crm", secret="crm-secret", event_id=eid2)
    assert disabled.status_code == 404
    assert disabled.json()["code"] == "disabled_source"

    events = _new_events(event_mark)
    assert len(events) == 2
    assert all(row["signature_ok"] == 0 for row in events)


def test_payload_too_large_rejected(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    raw = b'{"pad":"' + b"a" * (MAX_BODY_BYTES + 10) + b'"}'
    resp = _signed_post(client, "erp", event_id=eid, raw=raw)
    assert resp.status_code == 413
    assert resp.json()["code"] == "payload_too_large"
    events = _new_events(event_mark)
    assert len(events) == 1 and events[0]["signature_ok"] == 0
    assert json.loads(events[0]["payload_json"]) == {"error": "payload_too_large"}


def test_invalid_json_with_valid_signature_rejected(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    resp = _signed_post(client, "erp", event_id=eid, raw=b"not-a-json")
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_json"
    events = _new_events(event_mark)
    assert len(events) == 1 and events[0]["signature_ok"] == 0


def test_non_object_json_rejected(client, event_mark):
    eid = f"evt-test-{uuid.uuid4().hex[:8]}"
    resp = _signed_post(client, "erp", event_id=eid, raw=b"[1, 2, 3]")
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_json"
    events = _new_events(event_mark)
    assert len(events) == 1 and events[0]["signature_ok"] == 0

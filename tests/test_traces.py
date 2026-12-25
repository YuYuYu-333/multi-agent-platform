"""
可观测测试（离线）：流式接口落 request_logs
+ trace_events、降级标记、追踪 API
筛选与详情、/ready。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing

from app.api import chat as chat_api
from app.db import get_connection
from app.llm import router
from app.llm.base import LLMError, LLMTurn, ToolCall
from app.llm.fake import FakeLLM
from app.services.tracing import finish_request_log, record_trace

DATA_ARGS = json.dumps(
    {"sql": "SELECT COUNT(*) AS n FROM orders WHERE status = 'completed'"}
)
STATS_ARGS = json.dumps({"days": 30})


def _login(client, username: str) -> None:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": "Demo@123456"}
    )
    assert resp.status_code == 200


def _parse_sse(text: str) -> list[dict]:
    return [
        json.loads(line[len("data: ") :])
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


def _cleanup_trace(request_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM request_logs WHERE request_id = ? ", (request_id,))
        conn.execute("DELETE FROM trace_events WHERE request_id = ? ", (request_id,))
        conn.commit()


def _cleanup_session(session_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM escalations WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM chat_sessions WHERE session_id = ? ", (session_id,))
        conn.commit()


def _router_turn(
    action: str, subtasks: list[dict] | None = None, answer: str = ""
) -> LLMTurn:
    payload = {
        "action": action,
        "reason": "测试",
        "answer": answer,
        "subtasks": subtasks or [],
    }
    return LLMTurn(content=json.dumps(payload, ensure_ascii=False))


def test_customer_stream_writes_request_log_and_trace(client, monkeypatch):
    rid = f"testtrace-{uuid.uuid4().hex[:8]}"
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("call_o", "get_my_orders", "{}")]),
            LLMTurn(content="您的订单情况已查询完毕。"),
        ]
    )
    monkeypatch.setattr(chat_api, "customer_llm_factory", lambda: llm)
    _login(client, "user001")
    resp = client.post(
        "/api/chat/customer/stream",
        json={"message": "查一下我的订单"},
        headers={"X-Request-Id": rid},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    done = events[-1]
    assert done["type"] == "done"
    sid = done["session_id"]
    try:
        with closing(get_connection(readonly=True)) as conn:
            log = conn.execute(
                "SELECT * FROM request_logs WHERE request_id = ? ", (rid,)
            ).fetchone()
            traces = conn.execute(
                "SELECT * FROM trace_events WHERE request_id = ? ORDER BY seq ",
                (rid,),
            ).fetchall()
        assert log is not None
        assert log["user_id"] == "U003" and log["role"] == "customer"
        assert log["endpoint"] == "/api/chat/customer/stream"
        assert log["model"] == "fake-llm"
        assert json.loads(log["agents_used"]) == ["customer_service"]
        assert log["tool_calls"] == 1
        assert log["status"] == "ok" and log["degraded"] == 0
        assert log["latency_ms"] >= 0

        seqs = [t["seq"] for t in traces]
        assert seqs == list(range(1, len(seqs) + 1))
        types = [t["type"] for t in traces]
        assert "stage" in types and "tool" in types and "model" in types
        tool_ev = next(t for t in traces if t["type"] == "tool")
        assert tool_ev["name"] == "get_my_orders"
        assert tool_ev["agent"] == "customer_service"
        model_ev = next(t for t in traces if t["type"] == "model")
        assert model_ev["name"] == "fake-llm"
        assert "turns=2" in model_ev["summary"]
        joined = " ".join((t["summary"] or "") for t in traces).lower()
        assert "api_key" not in joined
    finally:
        _cleanup_trace(rid)
        _cleanup_session(sid)


def test_admin_stream_trace_contains_subtask_chain(client, monkeypatch):
    rid = f"testtrace-{uuid.uuid4().hex[:8]}"
    sup = FakeLLM(
        [
            _router_turn(
                "delegate",
                [
                    {
                        "agent": "data_ops",
                        "instruction": "统计完成订单数",
                        "context_ref": "",
                    },
                    {
                        "agent": "customer_service_internal",
                        "instruction": "统计最近30天客服工单量",
                        "context_ref": "",
                    },
                ],
            ),
            _router_turn("synthesize"),
            LLMTurn(content="订单 17526 单 [E1]；工单 40 件 [E2]。"),
        ]
    )

    def factory(agent: str) -> FakeLLM:
        if agent == "data_ops":
            return FakeLLM(
                [
                    LLMTurn(tool_calls=[ToolCall("c1", "run_sql", DATA_ARGS)]),
                    LLMTurn(content="完成订单 17526 单。"),
                ]
            )
        return FakeLLM(
            [
                LLMTurn(tool_calls=[ToolCall("c1", "query_service_stats", STATS_ARGS)]),
                LLMTurn(content="最近 30 天工单 40 件。"),
            ]
        )

    monkeypatch.setattr(chat_api, "admin_llm_factory", lambda: sup)
    monkeypatch.setattr(chat_api, "admin_child_llm_factory", factory)
    _login(client, "admin01")
    resp = client.post(
        "/api/chat/admin/stream",
        json={"message": "订单和工单"},
        headers={"X-Request-Id": rid},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    done = events[-1]
    assert done["type"] == "done"
    sid = done["session_id"]
    try:
        with closing(get_connection(readonly=True)) as conn:
            log = conn.execute(
                "SELECT * FROM request_logs WHERE request_id = ? ", (rid,)
            ).fetchone()
            traces = conn.execute(
                "SELECT * FROM trace_events WHERE request_id = ? ORDER BY seq ",
                (rid,),
            ).fetchall()
        assert log["role"] == "admin"
        assert log["endpoint"] == "/api/chat/admin/stream"
        assert json.loads(log["agents_used"]) == [
            "supervisor",
            "data_ops",
            "customer_service_internal",
        ]
        assert log["tool_calls"] == 2
        assert log["status"] == "ok"

        names = [t["name"] for t in traces]
        assert "route" in names
        assert names.count("subtask_start") == 2
        assert names.count("subtask_done") == 2
        agents = {t["agent"] for t in traces}
        assert {"supervisor", "data_ops", "customer_service_internal"} <= agents
        assert any(
            t["type"] == "tool" and t["agent"] == "data_ops" and t["name"] == "run_sql"
            for t in traces
        )
        assert any(
            t["type"] == "tool"
            and t["agent"] == "customer_service_internal"
            and t["name"] == "query_service_stats"
            for t in traces
        )
        assert traces[-1]["type"] == "model"
    finally:
        _cleanup_trace(rid)
        _cleanup_session(sid)


def test_fallback_degrade_recorded_in_request_log(client, monkeypatch):
    rid = f"testtrace-{uuid.uuid4().hex[:8]}"

    class Boom:
        model = "deepseek-flash"

        def stream_chat(self, messages, tools=None):
            raise LLMError("boom")
            yield {}

    def factory(profile: str):
        if profile == "fast":
            return Boom()
        return FakeLLM([LLMTurn(content="你好，我在，请告诉我需要什么帮助。")])

    router.reset_circuit_breaker()
    llm = router.ResilientLLM(
        "customer",
        profiles={"customer": "fast", "fallback": "local"},
        client_factory=factory,
    )
    monkeypatch.setattr(chat_api, "customer_llm_factory", lambda: llm)
    _login(client, "user001")
    resp = client.post(
        "/api/chat/customer/stream",
        json={"message": "你好"},
        headers={"X-Request-Id": rid},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    done = events[-1]
    assert done["type"] == "done"
    answer = "".join(e.get("delta", "") for e in events if e["type"] == "token")
    assert "我在" in answer
    try:
        with closing(get_connection(readonly=True)) as conn:
            log = conn.execute(
                "SELECT * FROM request_logs WHERE request_id = ? ", (rid,)
            ).fetchone()
        assert log["degraded"] == 1
        assert log["degrade_reason"] == "primary_failed:fast"
        assert log["status"] == "ok"
    finally:
        _cleanup_trace(rid)
        _cleanup_session(done["session_id"])
        router.reset_circuit_breaker()


def test_traces_api_list_detail_filters_and_isolation(client):
    rid_a = f"traceA-{uuid.uuid4().hex[:8]}"
    rid_b = f"traceB-{uuid.uuid4().hex[:8]}"
    finish_request_log(
        rid_a,
        user_id="U003",
        role="customer",
        endpoint="/api/chat/customer/stream",
        model="fake-llm",
        agents_used=["customer_service"],
        tool_calls=1,
        latency_ms=12,
        status="ok",
    )
    finish_request_log(
        rid_b,
        user_id="U001",
        role="admin",
        endpoint="/api/chat/admin/stream",
        model="deepseek-chat",
        agents_used=["supervisor", "data_ops"],
        tool_calls=2,
        prompt_tokens=100,
        completion_tokens=20,
        latency_ms=50,
        status="ok",
        degraded=True,
        degrade_reason="primary_failed:strong",
    )
    record_trace(rid_b, "stage", agent="supervisor", name="routing")
    record_trace(
        rid_b, "model", agent="supervisor", name="deepseek-chat", summary="turns=2"
    )
    try:
        assert client.get("/api/admin/traces").status_code == 401
        _login(client, "admin01")
        all_resp = client.get("/api/admin/traces", params={"limit": 100}).json()
        ids = [x["request_id"] for x in all_resp["items"]]
        assert rid_a in ids and rid_b in ids

        only_admin = client.get(
            "/api/admin/traces",
            params={"role": "admin", "degraded": "1", "limit": 100},
        ).json()
        admin_ids = [x["request_id"] for x in only_admin["items"]]
        assert rid_b in admin_ids
        assert rid_a not in admin_ids
        assert all(
            x["role"] == "admin" and x["degraded"] is True for x in only_admin["items"]
        )

        detail = client.get(f"/api/admin/traces/{rid_b}").json()
        assert detail["ok"] is True
        assert detail["request"]["degraded"] is True
        assert detail["request"]["agents_used"] == ["supervisor", "data_ops"]
        assert [e["seq"] for e in detail["events"]] == [1, 2]
        assert detail["events"][1]["type"] == "model"

        assert client.get("/api/admin/traces/req-not-exist").status_code == 404
        assert (
            client.get("/api/admin/traces", params={"role": "hacker"}).status_code
            == 400
        )
        assert (
            client.get("/api/admin/traces", params={"degraded": "x"}).status_code == 400
        )

        client.cookies.clear()
        _login(client, "user001")
        assert client.get("/api/admin/traces").status_code == 403
    finally:
        _cleanup_trace(rid_a)
        _cleanup_trace(rid_b)


def test_ready_endpoint(client):
    resp = client.get("/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert body["db"]["ok"] is True

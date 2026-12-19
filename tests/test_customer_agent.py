"""
客服 Agent 循环 + SSE 接口测试（FakeLLM， 全程离线，不真实调模型）。"""

from __future__ import annotations

import json
import uuid
from contextlib import closing
from datetime import datetime

import pytest

from app.agents.customer_service.agent import FALLBACK_TEXT, run_customer_agent
from app.api import chat as chat_api
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import LLMTurn, ToolCall
from app.llm.fake import FakeLLM

C1 = CallerContext("U003", "customer", "C00001", "曾桂", "req_test")
C2 = CallerContext("U004", "customer", "C00002", "朱霞刚", "req_test")
C1_ORDER = "QH2026112704664"


def _create_db_session(user_id: str, channel: str = "customer") -> str:
    session_id = f"TESTSESS{uuid.uuid4().hex[:10].upper()}"
    now = datetime.now().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO chat_sessions (session_id, user_id, channel, title, created_at, updated_at) "
            "VALUES (?, ?, ?, '测试会话', ?, ?) ",
            (session_id, user_id, channel, now, now),
        )
        conn.commit()
    return session_id


def _cleanup_session(session_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM escalations WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM chat_sessions WHERE session_id = ? ", (session_id,))
        conn.commit()


def _parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: ") :]))
    return events


def _esc_args() -> str:
    return json.dumps(
        {"summary": "用户要求人工", "reason": "明确要求人工"}, ensure_ascii=False
    )


@pytest.fixture()
def session_id(test_settings):
    sid = _create_db_session("U003")
    yield sid
    _cleanup_session(sid)


# ---------------------------------------------------------------------------
# Agent 循环
# ---------------------------------------------------------------------------


def test_agent_runs_tools_and_persists_messages(test_settings, session_id):
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("call_1", "get_my_orders", '{"limit": 5}')]),
            LLMTurn(content="您最近有若干订单，可告诉我订单号查看详情。"),
        ]
    )
    events = list(run_customer_agent(C1, session_id, "帮我查一下我的订单", llm=llm))

    assert events[0] == {"type": "stage", "stage": "thinking"}
    assert any(e["type"] == "stage" and e["stage"] == "tool" for e in events)
    assert any(e["type"] == "stage" and e["stage"] == "answering" for e in events)

    tool_events = [e for e in events if e["type"] == "tool"]
    assert len(tool_events) == 1
    assert tool_events[0]["name"] == "get_my_orders"
    assert tool_events[0]["ok"] is True
    assert "查询到" in tool_events[0]["summary"]

    final_text = "".join(e["delta"] for e in events if e["type"] == "token")
    assert final_text == "您最近有若干订单，可告诉我订单号查看详情。"

    done = events[-1]
    assert done["type"] == "done"
    assert done["turns"] == 2
    assert done["model"] == "fake-llm"
    assert done["message_id"]
    assert done["escalation_id"] is None

    # 第二次调模型：tools 声明已传入，且 assistant(tool_calls) 与 tool 结果已回填
    assert len(llm.calls) == 2
    assert llm.calls[0]["tools"]
    second_messages = llm.calls[1]["messages"]
    assistant_msg = next(m for m in second_messages if m.get("tool_calls"))
    assert assistant_msg["tool_calls"][0]["id"] == "call_1"
    tool_msg = next(m for m in second_messages if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "call_1"
    payload = json.loads(tool_msg["content"])
    assert payload["ok"] is True
    assert payload["count"] >= 1

    # 消息落库：user → tool → assistant
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT role, content, agent, model FROM chat_messages "
            "WHERE session_id = ? ORDER BY created_at, rowid ",
            (session_id,),
        ).fetchall()
    assert [r["role"] for r in rows] == ["user", "tool", "assistant"]
    assert rows[0]["content"] == "帮我查一下我的订单"
    assert rows[2]["content"] == final_text
    assert rows[2]["agent"] == "customer_service"
    assert rows[2]["model"] == "fake-llm"


def test_agent_history_excludes_tool_messages(test_settings, session_id):
    llm1 = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "get_my_orders", "{}")]),
            LLMTurn(content="第一轮回答"),
        ]
    )
    list(run_customer_agent(C1, session_id, "第一轮问题", llm=llm1))

    llm2 = FakeLLM([LLMTurn(content="第二轮回答")])
    list(run_customer_agent(C1, session_id, "第二轮问题", llm=llm2))

    messages = llm2.calls[0]["messages"]
    roles = [m["role"] for m in messages]
    assert roles == ["system", "user", "assistant", "user"]
    assert messages[1]["content"] == "第一轮问题"
    assert messages[2]["content"] == "第一轮回答"
    assert messages[3]["content"] == "第二轮问题"
    assert all(m["role"] != "tool" for m in messages)


def test_agent_creates_escalation_and_reuses_open_ticket(test_settings, session_id):
    def make_llm() -> FakeLLM:
        return FakeLLM(
            [
                LLMTurn(
                    tool_calls=[ToolCall("call_e", "create_escalation", _esc_args())]
                ),
                LLMTurn(content="已为您转接人工客服。"),
            ]
        )

    events1 = list(run_customer_agent(C1, session_id, "我要人工", llm=make_llm()))
    esc_id = events1[-1]["escalation_id"]
    assert esc_id and esc_id.startswith("ESC")

    events2 = list(run_customer_agent(C1, session_id, "人工还没来吗", llm=make_llm()))
    assert events2[-1]["escalation_id"] == esc_id

    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT escalation_id, status, customer_id, user_id FROM escalations "
            "WHERE session_id = ? ",
            (session_id,),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["escalation_id"] == esc_id
    assert rows[0]["status"] == "pending"
    assert rows[0]["customer_id"] == "C00001"
    assert rows[0]["user_id"] == "U003"


def test_agent_tool_cannot_read_other_users_order(test_settings):
    sid = _create_db_session("U004")
    try:
        llm = FakeLLM(
            [
                LLMTurn(
                    tool_calls=[
                        ToolCall(
                            "call_o",
                            "get_order_detail",
                            json.dumps({"order_no": C1_ORDER}),
                        )
                    ]
                ),
                LLMTurn(content="未找到该订单。"),
            ]
        )
        events = list(run_customer_agent(C2, sid, "查订单", llm=llm))
        tool_event = next(e for e in events if e["type"] == "tool")
        assert tool_event["ok"] is False
        assert "未找到" in tool_event["error"]

        tool_msg = next(m for m in llm.calls[1]["messages"] if m["role"] == "tool")
        payload = json.loads(tool_msg["content"])
        assert payload["ok"] is False
        assert "items" not in payload
    finally:
        _cleanup_session(sid)


def test_agent_stops_at_max_turns_with_fallback(test_settings, session_id):
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "get_my_orders", "{}")]),
            LLMTurn(tool_calls=[ToolCall("c2", "get_my_orders", "{}")]),
            LLMTurn(content="不应该走到这里"),
        ]
    )
    events = list(run_customer_agent(C1, session_id, "一直查", llm=llm, max_turns=2))

    done = events[-1]
    assert done["type"] == "done"
    assert done["turns"] == 2
    assert len(llm.calls) == 2  # 第 3 个脚本没有被调用

    tokens = "".join(e["delta"] for e in events if e["type"] == "token")
    assert tokens == FALLBACK_TEXT

    with closing(get_connection(readonly=True)) as conn:
        row = conn.execute(
            "SELECT content FROM chat_messages "
            "WHERE session_id = ? AND role = 'assistant' ",
            (session_id,),
        ).fetchone()
    assert row["content"] == FALLBACK_TEXT


def test_agent_handles_unknown_tool_and_invalid_arguments(test_settings, session_id):
    llm = FakeLLM(
        [
            LLMTurn(
                tool_calls=[
                    ToolCall("c1", "drop_database", "{}"),
                    ToolCall("c2", "get_order_detail", "not-json"),
                ]
            ),
            LLMTurn(content="工具调用失败，请稍后再试。"),
        ]
    )
    events = list(run_customer_agent(C1, session_id, "测试坏工具", llm=llm))

    tool_events = [e for e in events if e["type"] == "tool"]
    assert len(tool_events) == 2
    assert all(e["ok"] is False for e in tool_events)
    assert "未知工具" in tool_events[0]["error"]
    assert "JSON" in tool_events[1]["error"]
    assert events[-1]["type"] == "done"


# ---------------------------------------------------------------------------
# SSE 接口
# ---------------------------------------------------------------------------


def test_stream_endpoint_sse_and_auto_session(client, monkeypatch):
    login = client.post(
        "/api/auth/login", json={"username": "user001", "password": "Demo@123456"}
    )
    assert login.status_code == 200

    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("call_1", "get_my_orders", '{"limit": 3}')]),
            LLMTurn(content="已为您查到最近的订单。"),
        ]
    )
    monkeypatch.setattr(chat_api, "customer_llm_factory", lambda: llm)

    resp = client.post("/api/chat/customer/stream", json={"message": "查一下我的订单"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse(resp.text)
    assert events[0] == {"type": "stage", "stage": "thinking"}
    assert any(
        e["type"] == "tool" and e["name"] == "get_my_orders" and e["ok"] for e in events
    )
    tokens = "".join(e["delta"] for e in events if e["type"] == "token")
    assert tokens == "已为您查到最近的订单。"

    done = events[-1]
    assert done["type"] == "done"
    session_id = done["session_id"]
    assert session_id.startswith("SESS")

    try:
        sessions = client.get("/api/chat/customer/sessions").json()["sessions"]
        assert any(s["session_id"] == session_id for s in sessions)
        assert any(
            s["session_id"] == session_id and s["message_count"] == 3 for s in sessions
        )

        msgs = client.get(f"/api/chat/customer/sessions/{session_id}/messages").json()[
            "messages"
        ]
        assert [m["role"] for m in msgs] == ["user", "tool", "assistant"]
    finally:
        _cleanup_session(session_id)


def test_stream_requires_customer_and_blocks_foreign_session(client, monkeypatch):
    # 未登录
    r = client.post("/api/chat/customer/stream", json={"message": "hi"})
    assert r.status_code == 401

    # admin 不能调用 C 端接口
    client.post(
        "/api/auth/login", json={"username": "admin01", "password": "Demo@123456"}
    )
    r = client.post("/api/chat/customer/stream", json={"message": "hi"})
    assert r.status_code == 403
    client.post("/api/auth/logout")

    foreign_sid = _create_db_session("U004")
    try:
        client.post(
            "/api/auth/login", json={"username": "user001", "password": "Demo@123456"}
        )
        monkeypatch.setattr(
            chat_api, "customer_llm_factory", lambda: FakeLLM([LLMTurn(content="x")])
        )

        # 空白消息 → 400
        r = client.post("/api/chat/customer/stream", json={"message": "   "})
        assert r.status_code == 400

        # 别人的会话 → 404；也读不到别人会话消息
        r = client.post(
            "/api/chat/customer/stream",
            json={"session_id": foreign_sid, "message": "偷看"},
        )
        assert r.status_code == 404
        r = client.get(f"/api/chat/customer/sessions/{foreign_sid}/messages")
        assert r.status_code == 404
    finally:
        _cleanup_session(foreign_sid)

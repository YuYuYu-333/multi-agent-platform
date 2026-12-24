"""
数据后勤 Agent 测试（FakeLLM 离线）：工具循环、证据事件、提案不改业务表、SQL 自纠上限、会话与角色边界。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.agents.data_ops.agent import FALLBACK_TEXT, run_data_ops_agent
from app.agents.data_ops.prompts import DATA_OPS_SYSTEM_PROMPT
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import LLMTurn, ToolCall
from app.llm.fake import FakeLLM


def _admin_caller(request_id: str = "req_test") -> CallerContext:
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
        request_id=request_id,
        is_internal=True,
    )


def _create_db_session(user_id: str, channel: str = "admin") -> str:
    session_id = f"TESTSESS{uuid.uuid4().hex[:10].upper()}"
    now = datetime.now().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO chat_sessions (session_id, user_id, channel, title, created_at, updated_at) "
            "VALUES (?, ?, ?, '测试管理会话', ?, ?) ",
            (session_id, user_id, channel, now, now),
        )
        conn.commit()
    return session_id


def _cleanup_session(session_id: str) -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM pending_actions WHERE session_id = ? ", (session_id,))
        conn.execute("DELETE FROM chat_sessions WHERE session_id = ? ", (session_id,))
        conn.commit()


class _OfflineEmbedder:
    model = "offline-embed"
    available = False

    def embed_texts(self, texts):
        raise AssertionError("测试不应调用真实向量化")


@pytest.fixture(autouse=True)
def offline_schema_embedder(monkeypatch):
    monkeypatch.setattr(
        "app.agents.data_ops.schema_search._get_default_embedder",
        lambda: _OfflineEmbedder(),
    )


@pytest.fixture()
def admin_and_session(test_settings):
    caller = _admin_caller()
    session_id = _create_db_session(caller.user_id)
    yield caller, session_id
    _cleanup_session(session_id)


def test_agent_runs_schema_and_sql_tools(admin_and_session):
    caller, session_id = admin_and_session
    schema_args = json.dumps({"query": "渠道销售额"}, ensure_ascii=False)
    sql = (
        "SELECT o.channel, COUNT(DISTINCT o.order_id) AS n FROM orders o "
        "WHERE o.status = 'completed' GROUP BY o.channel ORDER BY o.channel"
    )
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("call_1", "search_schema", schema_args)]),
            LLMTurn(
                tool_calls=[
                    ToolCall(
                        "call_2",
                        "run_sql",
                        json.dumps({"sql": sql}, ensure_ascii=False),
                    )
                ]
            ),
            LLMTurn(content="各渠道完成订单数已统计，证据见 SQL 结果。"),
        ]
    )
    events = list(run_data_ops_agent(caller, session_id, "各渠道完成订单数", llm=llm))

    assert any(e["type"] == "stage" and e["stage"] == "thinking" for e in events)
    tool_events = [e for e in events if e["type"] == "tool"]
    assert [e["name"] for e in tool_events] == ["search_schema", "run_sql"]
    assert all(e["ok"] for e in tool_events)
    assert "命中表" in tool_events[0]["summary"]

    evidence = [e for e in events if e["type"] == "evidence"]
    assert len(evidence) == 1
    assert evidence[0]["kind"] == "sql"
    query_id = evidence[0]["query_id"]
    assert query_id.startswith("Q")
    assert evidence[0]["row_count"] == 5

    done = events[-1]
    assert done["type"] == "done"
    assert done["turns"] == 3
    assert done["query_ids"] == [query_id]
    assert done["action_ids"] == []
    answer = "".join(e["delta"] for e in events if e["type"] == "token")
    assert answer == "各渠道完成订单数已统计，证据见 SQL 结果。"

    tool_names = [t["function"]["name"] for t in llm.calls[0]["tools"]]
    assert len(tool_names) == 10

    last_call_messages = llm.calls[2]["messages"]
    tool_messages = [m for m in last_call_messages if m["role"] == "tool"]
    assert len(tool_messages) == 2
    assert json.loads(tool_messages[1]["content"])["query_id"] == query_id

    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT role, content, agent FROM chat_messages "
            "WHERE session_id = ? ORDER BY rowid",
            (session_id,),
        ).fetchall()
    assert [r["role"] for r in rows] == ["user", "tool", "tool", "assistant"]
    assert rows[-1]["agent"] == "data_ops"
    assert rows[-1]["content"] == answer


def test_agent_search_kb_emits_kb_evidence(monkeypatch, admin_and_session):
    caller, session_id = admin_and_session
    captured: dict = {}

    def fake_search(query, scope, top_k=5):
        captured["scope"] = scope
        captured["query"] = query
        return SimpleNamespace(
            hits=[
                {
                    "citation": "kb:admin/排班管理制度.md#调班",
                    "source": "admin/排班管理制度.md",
                    "heading": "调班",
                    "text": "调班需提前申请",
                }
            ],
            degraded=False,
            degraded_reason="",
        )

    monkeypatch.setattr("app.agents.data_ops.tools.search_knowledge", fake_search)
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "search_kb", '{"query": "调班流程"}')]),
            LLMTurn(content="调班需提前申请，见 kb:admin/排班管理制度.md#调班。"),
        ]
    )
    events = list(run_data_ops_agent(caller, session_id, "调班流程是什么", llm=llm))

    assert captured["scope"] == "admin"
    kb_events = [e for e in events if e["type"] == "evidence" and e["kind"] == "kb"]
    assert len(kb_events) == 1
    assert kb_events[0]["hits"][0]["citation"] == "kb:admin/排班管理制度.md#调班"
    assert events[-1]["type"] == "done"


def test_agent_propose_action_creates_pending_without_changing_business(
    admin_and_session,
):
    caller, session_id = admin_and_session
    with closing(get_connection()) as conn:
        before_qty = conn.execute(
            "SELECT quantity FROM inventory WHERE inventory_id = 'INV00001'"
        ).fetchone()["quantity"]

    args = json.dumps(
        {
            "action_type": "inventory_adjust",
            "params": {"inventory_id": "INV00001", "delta": 10},
            "reason": "库存低于安全库存，建议补货",
        },
        ensure_ascii=False,
    )
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "propose_action", args)]),
            LLMTurn(content="已提交补货提案，需管理员审批通过后生效。"),
        ]
    )
    events = list(
        run_data_ops_agent(caller, session_id, "把 INV00001 库存加 10", llm=llm)
    )

    done = events[-1]
    assert done["type"] == "done"
    assert len(done["action_ids"]) == 1
    action_id = done["action_ids"][0]

    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE action_id = ?", (action_id,)
        ).fetchone()
        after_qty = conn.execute(
            "SELECT quantity FROM inventory WHERE inventory_id = 'INV00001'"
        ).fetchone()["quantity"]

    assert row is not None
    assert row["status"] == "pending"
    assert row["action_type"] == "inventory_adjust"
    assert row["proposer_agent"] == "data_ops"
    assert row["created_by"] == caller.user_id
    assert row["session_id"] == session_id
    assert after_qty == before_qty
    before = json.loads(row["before_json"])
    after = json.loads(row["after_json"])
    assert after["quantity"] == before["quantity"] + 10

    tool_events = [e for e in events if e["type"] == "tool"]
    assert tool_events[0]["ok"] is True
    assert action_id in tool_events[0]["summary"]


def test_sql_self_correction_capped_at_three(admin_and_session):
    caller, session_id = admin_and_session
    bad_args = json.dumps({"sql": "SELECT * FROM users LIMIT 1"})
    script = [
        LLMTurn(tool_calls=[ToolCall(f"c{i}", "run_sql", bad_args)]) for i in range(4)
    ]
    script.append(LLMTurn(content="SQL 无法查询平台表，已停止重试并说明原因。"))
    llm = FakeLLM(script)
    events = list(run_data_ops_agent(caller, session_id, "查用户表", llm=llm))

    tool_events = [e for e in events if e["type"] == "tool"]
    assert len(tool_events) == 4
    assert all(not e["ok"] for e in tool_events)
    assert "禁止访问平台表" in tool_events[0]["error"]
    assert "失败已达上限" in tool_events[3]["error"]

    tool_messages = [
        m for call in llm.calls for m in call["messages"] if m["role"] == "tool"
    ]
    assert any("失败已达上限" in m["content"] for m in tool_messages)
    done = events[-1]
    assert done["type"] == "done" and done["query_ids"] == []


def test_max_turns_returns_fallback(admin_and_session):
    caller, session_id = admin_and_session
    llm = FakeLLM(
        [
            LLMTurn(
                tool_calls=[ToolCall("c1", "query_employees", '{"store_id": "S01"}')]
            ),
            LLMTurn(tool_calls=[ToolCall("c2", "query_shifts", '{"store_id": "S01"}')]),
            LLMTurn(content="不应该被使用"),
        ]
    )
    events = list(
        run_data_ops_agent(caller, session_id, "查一下", llm=llm, max_turns=2)
    )
    done = events[-1]
    assert done["type"] == "done" and done["turns"] == 2
    tokens = "".join(e["delta"] for e in events if e["type"] == "token")
    assert tokens == FALLBACK_TEXT
    assert len(llm.calls) == 2


def test_role_and_session_boundaries(admin_and_session):
    caller, admin_session = admin_and_session
    customer = CallerContext(
        user_id="U003",
        role="customer",
        customer_id="C00001",
        display_name="客户",
        request_id="req_test",
    )
    llm = FakeLLM([LLMTurn(content="不应该回答")])
    events = list(run_data_ops_agent(customer, admin_session, "帮我查销售", llm=llm))
    assert events == [{"type": "error", "message": "当前身份无法使用数据后勤 Agent"}]
    assert llm.calls == []

    customer_channel_sid = _create_db_session(caller.user_id, channel="customer")
    try:
        events = list(run_data_ops_agent(caller, customer_channel_sid, "hi", llm=llm))
        assert events[0]["type"] == "error"
        assert "会话不存在或无权访问" in events[0]["message"]
    finally:
        _cleanup_session(customer_channel_sid)

    events = list(run_data_ops_agent(caller, "SESS-NOT-EXIST", "hi", llm=llm))
    assert events[0]["type"] == "error"
    assert "会话不存在或无权访问" in events[0]["message"]


def test_history_excludes_tool_messages_and_prompt_has_metrics(admin_and_session):
    caller, session_id = admin_and_session
    now = datetime.now().isoformat(timespec="seconds")
    with closing(get_connection()) as conn:
        for mid, role, content in [
            ("MSG_H1_TEST", "user", "上一轮问题"),
            ("MSG_H2_TEST", "tool", '{"ok": true}'),
            ("MSG_H3_TEST", "assistant", "上一轮回答"),
        ]:
            conn.execute(
                "INSERT INTO chat_messages (message_id, session_id, role, content, agent, created_at) "
                "VALUES (?, ?, ?, ?, 'data_ops', ?) ",
                (mid, session_id, role, content, now),
            )
        conn.commit()

    llm = FakeLLM([LLMTurn(content="好的")])
    events = list(run_data_ops_agent(caller, session_id, "新问题", llm=llm))
    assert events[-1]["type"] == "done"

    sent = llm.calls[0]["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1]["content"] == "上一轮问题"
    assert sent[2]["content"] == "上一轮回答"
    system_prompt = sent[0]["content"]
    assert "有效销售额" in system_prompt
    assert "AS_OF=2026-11-30" in system_prompt
    assert "propose_action" in system_prompt
    assert caller.display_name in system_prompt
    assert "有效销售额" in DATA_OPS_SYSTEM_PROMPT

"""
Supervisor 多智能体编排测试（FakeLLM，全程离线）。

覆盖：直接回答、单/多子任务顺序调度、调度上限与预算、子 Agent 失败、引用校验与重写/降级、非法路由重试与保守路由、路由/汇总模型异常降级、角色与会话边界、管理端 SSE 与会话接口。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing
from datetime import datetime

import pytest

from app.agents.supervisor.graph import run_supervisor
from app.agents.supervisor.schemas import Evidence, verify_citations
from app.api import chat as chat_api
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import LLMError, LLMTurn, ToolCall
from app.llm.fake import FakeLLM

DATA_SQL_ARGS = json.dumps(
    {"sql": "SELECT COUNT(*) AS n FROM orders WHERE status = 'completed'"}
)
STATS_ARGS = json.dumps({"days": 30})
DELEGATE_DATA = {
    "agent": "data_ops",
    "instruction": "统计已完成订单总数",
    "context_ref": "",
}
DELEGATE_INTERNAL = {
    "agent": "customer_service_internal",
    "instruction": "统计最近 30 天客服会话与转人工工单量",
    "context_ref": "",
}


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


def _data_child_llm(answer: str = "已完成订单总数为 17526 单。") -> FakeLLM:
    return FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "run_sql", DATA_SQL_ARGS)]),
            LLMTurn(content=answer),
        ]
    )


def _internal_child_llm() -> FakeLLM:
    return FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "query_service_stats", STATS_ARGS)]),
            LLMTurn(content="最近 30 天会话 200、消息 800、转人工工单 40。"),
        ]
    )


class _BoomLLM:
    model = "boom"

    def stream_chat(self, messages, tools=None):
        raise LLMError("boom")
        yield {}  # pragma: no cover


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
def admin_ctx(test_settings):
    caller = _admin_caller()
    session_id = _create_db_session(caller.user_id)
    yield caller, session_id
    _cleanup_session(session_id)


def _answer(events: list[dict]) -> str:
    return "".join(e.get("delta", "") for e in events if e["type"] == "token")


def _routes(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] == "route"]


def test_direct_answer_persists_only_supervisor_messages(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            _router_turn(
                "direct",
                answer="你好，我是管理端主管助手，可以帮你查经营数据、客服运营和后勤事务。",
            )
        ]
    )
    events = list(run_supervisor(caller, session_id, "你好", llm=llm))
    done = events[-1]
    assert done["type"] == "done" and done["decision"] == "direct"
    assert done["degraded"] is False
    assert done["subtasks"] == [] and done["evidence"] == []
    assert "主管助手" in _answer(events)
    assert [r["action"] for r in _routes(events)] == ["direct"]
    assert len(llm.calls) == 1

    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT role, content, agent FROM chat_messages "
            "WHERE session_id = ? ORDER BY rowid",
            (session_id,),
        ).fetchall()
    assert [(r["role"], r["agent"]) for r in rows] == [
        ("user", "supervisor"),
        ("assistant", "supervisor"),
    ]
    assert rows[0]["content"] == "你好"
    assert rows[1]["content"] == _answer(events)


def test_single_dispatch_data_ops_collects_sql_evidence(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            _router_turn("delegate", [DELEGATE_DATA]),
            _router_turn("synthesize"),
            LLMTurn(content="按只读 SQL 统计，已完成订单总数为 17526 单 [E1]。"),
        ]
    )
    events = list(
        run_supervisor(
            caller,
            session_id,
            "完成订单有多少",
            llm=llm,
            child_llm_factory=lambda agent: _data_child_llm(),
        )
    )
    done = events[-1]
    assert done["type"] == "done" and done["decision"] == "synthesize"
    assert done["degraded"] is False
    assert len(done["subtasks"]) == 1 and done["subtasks"][0]["status"] == "ok"
    assert len(done["evidence"]) == 1
    assert done["evidence"][0]["id"] == "E1"
    assert done["evidence"][0]["type"] == "sql"
    assert done["evidence"][0]["source"].startswith("Q")
    assert done["citations"] == ["E1"]
    assert done["budget"]["calls_used"] == 1
    assert any(
        e["type"] == "sub_event" and e["event"]["type"] == "tool" for e in events
    )
    assert [
        e["type"] for e in events if e["type"] in ("subtask_start", "subtask_done")
    ] == [
        "subtask_start",
        "subtask_done",
    ]
    # 子 Agent persist=False，对话表只有 user + assistant（agent=supervisor）
    with closing(get_connection()) as conn:
        roles = [
            r["role"]
            for r in conn.execute(
                "SELECT role FROM chat_messages WHERE session_id = ? ORDER BY rowid",
                (session_id,),
            ).fetchall()
        ]
    assert roles == ["user", "assistant"]


def test_multi_dispatch_sequential_cross_side(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            _router_turn("delegate", [DELEGATE_DATA, DELEGATE_INTERNAL]),
            _router_turn("synthesize"),
            LLMTurn(
                content="经营侧已完成订单 17526 单 [E1]；客服侧最近 30 天会话 200、工单 40 [E2]。"
            ),
        ]
    )

    def factory(agent: str) -> FakeLLM:
        if agent == "data_ops":
            return _data_child_llm()
        return _internal_child_llm()

    events = list(
        run_supervisor(
            caller,
            session_id,
            "订单总数和最近 30 天客服运营情况",
            llm=llm,
            child_llm_factory=factory,
        )
    )
    done = events[-1]
    assert [t["agent"] for t in done["subtasks"]] == [
        "data_ops",
        "customer_service_internal",
    ]
    assert all(t["status"] == "ok" for t in done["subtasks"])
    assert [e["id"] for e in done["evidence"]] == ["E1", "E2"]
    assert [e["type"] for e in done["evidence"]] == ["sql", "tool"]
    assert done["citations"] == ["E1", "E2"]
    assert done["budget"]["calls_used"] == 2
    # 汇总提示词里同时包含两边子 Agent 的摘要与证据
    synth_prompt = llm.calls[-1]["messages"][1]["content"]
    assert "17526" in synth_prompt and "会话 200" in synth_prompt
    assert "[E1]" in synth_prompt and "[E2]" in synth_prompt


def test_budget_cap_truncates_and_forces_synthesis(admin_ctx):
    caller, session_id = admin_ctx
    subs4 = [
        {"agent": "data_ops", "instruction": f"子任务{i}", "context_ref": ""}
        for i in range(1, 5)
    ]
    llm = FakeLLM(
        [
            _router_turn("delegate", subs4),
            LLMTurn(content="前三项已查 [E1][E2][E3]。"),
        ]
    )
    calls = {"n": 0}

    def factory(agent: str) -> FakeLLM:
        calls["n"] += 1
        return _data_child_llm()

    events = list(
        run_supervisor(
            caller, session_id, "四个子任务", llm=llm, child_llm_factory=factory
        )
    )
    done = events[-1]
    assert len(done["subtasks"]) == 3 and calls["n"] == 3
    assert done["budget"]["calls_used"] == 3
    assert any(r["action"] == "delegate" and r["truncated"] for r in _routes(events))
    assert any(r["action"] == "synthesize" and r["forced"] for r in _routes(events))
    assert done["citations"] == ["E1", "E2", "E3"]
    # 只有 1 次路由 + 1 次汇总：预算耗尽后不再询问路由模型
    assert len(llm.calls) == 2


def test_child_failure_reported_truthfully(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            _router_turn("delegate", [DELEGATE_DATA]),
            _router_turn("synthesize"),
            LLMTurn(content="销售数据部分获取失败，本次没有可用结果。"),
        ]
    )
    events = list(
        run_supervisor(
            caller,
            session_id,
            "查订单",
            llm=llm,
            child_llm_factory=lambda agent: _BoomLLM(),
        )
    )
    done = events[-1]
    assert done["subtasks"][0]["status"] == "error"
    assert done["subtasks"][0]["error"]
    assert done["degraded"] is False
    assert "失败" in _answer(events)
    synth_prompt = llm.calls[-1]["messages"][1]["content"]
    assert "获取失败" in synth_prompt


def test_citation_rewrite_then_valid(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            _router_turn("delegate", [DELEGATE_DATA]),
            _router_turn("synthesize"),
            LLMTurn(content="完成订单 17526 单 [E9]。"),
            LLMTurn(content="完成订单 17526 单 [E1]。"),
        ]
    )
    events = list(
        run_supervisor(
            caller,
            session_id,
            "查订单",
            llm=llm,
            child_llm_factory=lambda agent: _data_child_llm(),
        )
    )
    done = events[-1]
    assert done["citations"] == ["E1"]
    assert done["degraded"] is False
    assert "[E1]" in _answer(events)
    assert len(llm.calls) == 4  # 路由 + 路由 + 汇总 + 重写
    rewrite_prompt = llm.calls[3]["messages"][1]["content"]
    assert "E9" in rewrite_prompt


def test_citation_rewrite_failure_marks_degraded(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            _router_turn("delegate", [DELEGATE_DATA]),
            _router_turn("synthesize"),
            LLMTurn(content="完成订单 17526 单 [E9]。"),
            LLMTurn(content="完成订单 17526 单 [E8]。"),
        ]
    )
    events = list(
        run_supervisor(
            caller,
            session_id,
            "查订单",
            llm=llm,
            child_llm_factory=lambda agent: _data_child_llm(),
        )
    )
    done = events[-1]
    assert done["degraded"] is True
    assert done["degrade_reason"] == "citation_unverified"
    assert "注：部分引用未能与证据核对" in _answer(events)


def test_invalid_route_retries_then_conservative_route(admin_ctx):
    caller, session_id = admin_ctx
    llm = FakeLLM(
        [
            LLMTurn(content="不是 JSON"),
            LLMTurn(content="还是不是 JSON"),
            LLMTurn(content="已完成统计 17526 单 [E1]。"),
        ]
    )
    events = list(
        run_supervisor(
            caller,
            session_id,
            "查订单",
            llm=llm,
            child_llm_factory=lambda agent: _data_child_llm(),
        )
    )
    done = events[-1]
    assert done["decision"] == "synthesize"
    assert done["degraded"] is False
    assert [t["agent"] for t in done["subtasks"]] == ["data_ops"]
    assert done["subtasks"][0]["status"] == "ok"
    assert done["citations"] == ["E1"]
    assert [r["reason"] for r in _routes(events)] == [
        "路由输出非法，使用保守路由（委派数据后勤 Agent）",
        "路由不可用，对已有结果走保守汇总",
    ]
    assert len(llm.calls) == 3  # 2 次路由重试 + 1 次汇总（保守路由不再问路由模型）


def test_router_llm_error_degrades(admin_ctx):
    caller, session_id = admin_ctx
    events = list(run_supervisor(caller, session_id, "查订单", llm=_BoomLLM()))
    done = events[-1]
    assert done["degraded"] is True
    assert done["degrade_reason"] == "router_llm_error"
    assert "暂时不可用" in _answer(events)
    assert any(e["type"] == "stage" and e["stage"] == "degraded" for e in events)


class _RouterOkSynthBoomLLM:
    model = "mix"

    def __init__(self) -> None:
        self._turns = [
            _router_turn("delegate", [DELEGATE_DATA]),
            _router_turn("synthesize"),
        ]

    def stream_chat(self, messages, tools=None):
        if not self._turns:
            raise LLMError("synth boom")
        turn = self._turns.pop(0)
        yield {"type": "token", "delta": turn.content}
        yield {"type": "turn_end", "turn": turn}


def test_synthesis_llm_error_degrades_with_partial_results(admin_ctx):
    caller, session_id = admin_ctx
    events = list(
        run_supervisor(
            caller,
            session_id,
            "查订单",
            llm=_RouterOkSynthBoomLLM(),
            child_llm_factory=lambda agent: _data_child_llm(),
        )
    )
    done = events[-1]
    assert done["degraded"] is True
    assert done["degrade_reason"] == "synthesis_llm_error"
    answer = _answer(events)
    assert "已获取的部分结果" in answer
    assert "17526" in answer


def test_role_and_session_boundaries(admin_ctx):
    caller, admin_session = admin_ctx
    customer = CallerContext("U003", "customer", "C00001", "客户", "req_test")
    events = list(run_supervisor(customer, admin_session, "hi", llm=FakeLLM([])))
    assert events == [{"type": "error", "message": "当前身份无法使用管理端 Supervisor"}]

    wrong_channel_sid = _create_db_session(caller.user_id, channel="customer")
    try:
        events = list(run_supervisor(caller, wrong_channel_sid, "hi", llm=FakeLLM([])))
        assert events == [{"type": "error", "message": "会话不存在或无权访问"}]
    finally:
        _cleanup_session(wrong_channel_sid)

    events = list(run_supervisor(caller, "SESS-NOT-EXIST", "hi", llm=FakeLLM([])))
    assert events == [{"type": "error", "message": "会话不存在或无权访问"}]


def test_verify_citations_rules():
    evidence = [
        Evidence(id="E1", type="sql", source="Q2BA4F2118DD8"),
        Evidence(id="E2", type="kb", source="kb:admin/排班管理制度.md#调班"),
    ]
    ok = verify_citations("共 5 条 [E1]，详见 kb:admin/排班管理制度.md#调班", evidence)
    assert ok.valid is True
    assert ok.cited == ["E1", "kb:admin/排班管理制度.md#调班"]
    assert ok.invalid == [] and ok.missing is False

    missing = verify_citations("共计 5 条但没有引用", evidence)
    assert missing.valid is False and missing.missing is True
    assert missing.invalid == []

    bad = verify_citations("见 [E9] 和 QAAAAAAAAAAAA", evidence)
    assert bad.valid is False
    assert set(bad.invalid) == {"E9", "QAAAAAAAAAAAA"}

    chat = verify_citations("你好，我可以帮你做什么？", [])
    assert chat.valid is True


# ---------------------------------------------------------------------------
# API：/api/chat/admin/stream 与管理员会话接口
# ---------------------------------------------------------------------------


def _login(client, username: str) -> None:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": "Demo@123456"}
    )
    assert resp.status_code == 200


def _parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: ") :]))
    return events


def test_admin_stream_endpoint_sse(client, monkeypatch):
    llm = FakeLLM(
        [
            _router_turn("delegate", [DELEGATE_DATA]),
            _router_turn("synthesize"),
            LLMTurn(content="已完成订单总数为 17526 单 [E1]。"),
        ]
    )
    monkeypatch.setattr(chat_api, "admin_llm_factory", lambda: llm)
    monkeypatch.setattr(
        chat_api, "admin_child_llm_factory", lambda agent: _data_child_llm()
    )
    _login(client, "admin01")

    resp = client.post("/api/chat/admin/stream", json={"message": "完成订单有多少"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(resp.text)
    types = [e["type"] for e in events]
    assert types[0] == "stage" and events[0]["stage"] == "routing"
    assert "route" in types
    assert "subtask_start" in types and "subtask_done" in types
    done = events[-1]
    assert done["type"] == "done"
    assert done["decision"] == "synthesize"
    assert done["subtasks"][0]["status"] == "ok"
    assert done["citations"] == ["E1"]
    answer = "".join(e.get("delta", "") for e in events if e["type"] == "token")
    assert "17526" in answer
    assert done["message_id"].startswith("MSG")

    session_id = done["session_id"]
    try:
        msgs = client.get(f"/api/chat/admin/sessions/{session_id}/messages")
        assert msgs.status_code == 200
        body = msgs.json()
        assert [m["role"] for m in body["messages"]] == ["user", "assistant"]
        assert body["messages"][0]["content"] == "完成订单有多少"
        assert body["messages"][1]["content"] == answer
        listed = client.get("/api/chat/admin/sessions").json()["sessions"]
        assert any(s["session_id"] == session_id for s in listed)
    finally:
        _cleanup_session(session_id)


def test_admin_sessions_and_cross_side_isolation(client):
    _login(client, "admin01")
    created = client.post("/api/chat/admin/sessions", json={"title": "经营分析"})
    assert created.status_code == 201
    session = created.json()["session"]
    assert session["channel"] == "admin"
    sid = session["session_id"]
    try:
        listed = client.get("/api/chat/admin/sessions").json()["sessions"]
        assert any(s["session_id"] == sid for s in listed)
        detail = client.get(f"/api/chat/admin/sessions/{sid}/messages")
        assert detail.status_code == 200
        assert detail.json()["messages"] == []
        missing = client.get("/api/chat/admin/sessions/SESS-NOT-EXIST/messages")
        assert missing.status_code == 404
    finally:
        _cleanup_session(sid)

    # C 端不能访问任何管理端会话/流式接口
    client.cookies.clear()
    _login(client, "user001")
    assert client.get("/api/chat/admin/sessions").status_code == 403
    assert client.post("/api/chat/admin/sessions", json={}).status_code == 403
    assert (
        client.post("/api/chat/admin/stream", json={"message": "hi"}).status_code == 403
    )
    # 反向：管理员不能访问 C 端流式接口
    client.cookies.clear()
    _login(client, "admin01")
    assert (
        client.post("/api/chat/customer/stream", json={"message": "hi"}).status_code
        == 403
    )

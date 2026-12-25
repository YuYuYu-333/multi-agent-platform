"""
管理端数据后勤 Agent：手写单 Agent 工具循环。

流程：校验会话归属 → 加载历史 → 拼 system + 历史 + 当前问题 → 流式调 LLM → 有 tool_calls 就执行并回填（SQL 失败最多自纠 3 次）→ 最多 max_turns 轮 → 无工具调用即最终回答。
对外统一产出事件 dict，由 API/编排层转 SSE： stage / tool / evidence / token / done / error
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from typing import Any

from app.agents.data_ops.prompts import build_system_prompt
from app.agents.data_ops.tools import TOOL_SCHEMAS, execute_tool
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import BaseLLM, LLMError
from app.llm.router import build_llm_for

AGENT_NAME = "data_ops"
DEFAULT_MAX_TURNS = 6
DEFAULT_HISTORY_LIMIT = 20
MAX_SQL_ERRORS = 3
FALLBACK_TEXT = (
    "抱歉，该问题我暂时无法自动完成分析，请补充更明确的时间范围、门店或指标后再试，"
    "或联系管理员人工处理。"
)


def _save_message(
    conn,
    session_id: str,
    role: str,
    content: str,
    *,
    agent: str | None = None,
    model: str | None = None,
    request_id: str | None = None,
) -> str:
    """写一条 chat_messages 并刷新会话 updated_at，返回 message_id。"""
    message_id = f"MSG{uuid.uuid4().hex[:12].upper()}"
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO chat_messages (message_id, session_id, role, content, agent, model, request_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ",
        (message_id, session_id, role, content, agent, model, request_id, now),
    )
    conn.execute(
        "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ? ",
        (now, session_id),
    )
    return message_id


def _load_history(conn, session_id: str, limit: int) -> list[dict[str, str]]:
    """取最近 limit 条 user/assistant 非空消息，按时间正序返回；tool 消息不回放。"""
    rows = conn.execute(
        "SELECT role, content FROM chat_messages "
        "WHERE session_id = ? AND role IN ('user', 'assistant') AND content != '' "
        "ORDER BY created_at DESC, rowid DESC LIMIT ? ",
        (session_id, limit),
    ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def _tool_summary(name: str, result: dict[str, Any]) -> str:
    """给前端 tool 事件的一句话结果摘要（不暴露完整原始数据）。"""
    if not result.get("ok"):
        return str(result.get("error") or "调用失败")
    if name == "search_kb":
        return f"检索到 {len(result.get('hits', []))} 条知识片段"
    if name == "search_schema":
        tables = list((result.get("tables") or {}).keys())
        text = f"命中表: {', '.join(tables)}" if tables else "未命中相关表"
        if result.get("degraded"):
            text += "（已降级 BM25）"
        return text
    if name == "run_sql":
        return (
            f"返回 {result.get('row_count', 0)} 行"
            f"（{result.get('query_id', '')}，{result.get('elapsed_ms', 0)}ms）"
        )
    if name == "query_employees":
        return f"查询到 {result.get('row_count', 0)} 名员工"
    if name == "query_shifts":
        return f"查询到 {result.get('row_count', 0)} 条排班"
    if name == "query_inventory":
        return f"查询到 {result.get('row_count', 0)} 条库存"
    if name == "query_materials":
        return f"查询到 {result.get('row_count', 0)} 条物料"
    if name == "query_escalations":
        return f"查询到 {result.get('row_count', 0)} 条工单"
    if name == "query_service_stats":
        stats = result.get("stats", {})
        return (
            f"会话 {stats.get('sessions', 0)}，消息 {stats.get('messages', 0)}，"
            f"工单 {stats.get('escalations', 0)}"
        )
    if name == "propose_action":
        suffix = "（复用已有提案）" if result.get("reused") else "（待审批）"
        return f"提案 {result.get('action_id', '')}{suffix}"
    return "已完成"


def run_data_ops_agent(
    caller: CallerContext,
    session_id: str,
    user_text: str,
    llm: BaseLLM | None = None,
    *,
    max_turns: int = DEFAULT_MAX_TURNS,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
    persist: bool = True,
) -> Iterator[dict[str, Any]]:
    """运行一次数据后勤对话，产出事件流。llm=None 时按 admin 档位构造默认客户端。"""
    request_id = caller.request_id

    if caller.role != "admin":
        yield {"type": "error", "message": "当前身份无法使用数据后勤 Agent"}
        return

    try:
        if llm is None:
            llm = build_llm_for("admin")
    except LLMError:
        yield {"type": "error", "message": "模型服务暂不可用，请稍后再试"}
        return

    model_name = getattr(llm, "model", "") or ""

    # 校验会话归属 → 读历史 → 保存用户消息
    # persist=False：由上层 Supervisor 负责持久化，子 Agent 不写对话表
    history: list[dict[str, str]] = []
    if persist:
        with closing(get_connection()) as conn:
            session = conn.execute(
                "SELECT session_id, title FROM chat_sessions "
                "WHERE session_id = ? AND user_id = ? AND channel = 'admin' ",
                (session_id, caller.user_id),
            ).fetchone()
            if session is None:
                yield {"type": "error", "message": "会话不存在或无权访问"}
                return
            history = _load_history(conn, session_id, history_limit)
            _save_message(
                conn,
                session_id,
                "user",
                user_text,
                agent=AGENT_NAME,
                request_id=request_id,
            )
            if not session["title"]:
                title = user_text.strip()[:30] or "新会话"
                conn.execute(
                    "UPDATE chat_sessions SET title = ? WHERE session_id = ? ",
                    (title, session_id),
                )
            conn.commit()

    system_prompt = build_system_prompt(caller.display_name)
    model_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt}
    ]
    model_messages.extend(history)
    model_messages.append({"role": "user", "content": user_text})

    yield {"type": "stage", "stage": "thinking"}

    final_text = ""
    turn_count = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    answering_started = False
    sql_errors = 0
    query_ids: list[str] = []
    action_ids: list[str] = []

    for _ in range(max_turns):
        turn_count += 1
        content_parts: list[str] = []
        turn = None

        # 1) 流式调模型：token 立刻转发，turn_end 拿到聚合后的 LLMTurn
        try:
            for event in llm.stream_chat(model_messages, tools=TOOL_SCHEMAS):
                if event["type"] == "token":
                    if not answering_started:
                        yield {"type": "stage", "stage": "answering"}
                        answering_started = True
                    delta = event["delta"]
                    content_parts.append(delta)
                    yield {"type": "token", "delta": delta}
                elif event["type"] == "turn_end":
                    turn = event["turn"]
        except LLMError:
            yield {"type": "error", "message": "模型服务暂时不可用，请稍后再试"}
            return

        if turn is None:
            yield {"type": "error", "message": "模型没有返回有效结果"}
            return

        total_prompt_tokens += turn.prompt_tokens
        total_completion_tokens += turn.completion_tokens

        # 2) 没有工具调用 → 本轮就是最终回答
        if not turn.tool_calls:
            final_text = turn.content or "".join(content_parts)
            break

        # 3) 有工具调用：先回填 assistant(tool_calls)，再逐个执行并回填结果
        model_messages.append(
            {
                "role": "assistant",
                "content": turn.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": tc.arguments},
                    }
                    for tc in turn.tool_calls
                ],
            }
        )
        yield {"type": "stage", "stage": "tool"}
        answering_started = False

        for tc in turn.tool_calls:
            # SQL 自纠上限：失败满 3 次后不再执行新的 run_sql
            if tc.name == "run_sql" and sql_errors >= MAX_SQL_ERRORS:
                result = {
                    "ok": False,
                    "error": f"SQL 失败已达上限（{MAX_SQL_ERRORS} 次），请停止重试并如实说明原因",
                }
            else:
                result = execute_tool(
                    tc.name, tc.arguments, caller, session_id=session_id
                )
            ok = bool(result.get("ok"))

            if tc.name == "run_sql":
                if ok:
                    if result.get("query_id"):
                        query_ids.append(str(result["query_id"]))
                else:
                    sql_errors += 1

            if tc.name == "search_kb" and ok:
                yield {"type": "evidence", "kind": "kb", "hits": result.get("hits", [])}
            if tc.name == "run_sql" and ok:
                yield {
                    "type": "evidence",
                    "kind": "sql",
                    "query_id": result.get("query_id", ""),
                    "row_count": result.get("row_count", 0),
                    "elapsed_ms": result.get("elapsed_ms", 0),
                }
            if tc.name == "propose_action" and ok and result.get("action_id"):
                action_id = str(result["action_id"])
                if action_id not in action_ids:
                    action_ids.append(action_id)
                yield {
                    "type": "approval_required",
                    "action_id": action_id,
                    "action_type": str(result.get("action_type") or ""),
                    "summary": str(result.get("summary") or ""),
                    "before": result.get("before") or {},
                    "after": result.get("after") or {},
                    "expires_at": str(result.get("expires_at") or ""),
                }

            yield {
                "type": "tool",
                "name": tc.name,
                "ok": ok,
                "error": str(result.get("error") or ""),
                "summary": _tool_summary(tc.name, result),
            }

            result_text = json.dumps(result, ensure_ascii=False)
            model_messages.append(
                {"role": "tool", "tool_call_id": tc.id, "content": result_text}
            )
            if persist:
                with closing(get_connection()) as conn:
                    _save_message(
                        conn,
                        session_id,
                        "tool",
                        result_text,
                        agent=AGENT_NAME,
                        request_id=request_id,
                    )
                    conn.commit()
    else:
        final_text = FALLBACK_TEXT
        if not answering_started:
            yield {"type": "stage", "stage": "answering"}
        yield {"type": "token", "delta": final_text}

    if not final_text:
        final_text = "抱歉，我暂时没有找到合适的答复，请换个说法再试。"
        if not answering_started:
            yield {"type": "stage", "stage": "answering"}
        yield {"type": "token", "delta": final_text}

    # 5) 保存最终 assistant 消息并结束
    final_message_id = ""
    if persist:
        with closing(get_connection()) as conn:
            final_message_id = _save_message(
                conn,
                session_id,
                "assistant",
                final_text,
                agent=AGENT_NAME,
                model=model_name,
                request_id=request_id,
            )
            conn.commit()
    yield {
        "type": "done",
        "session_id": session_id,
        "message_id": final_message_id,
        "model": model_name,
        "turns": turn_count,
        "query_ids": query_ids,
        "action_ids": action_ids,
        "usage": {
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
        },
    }

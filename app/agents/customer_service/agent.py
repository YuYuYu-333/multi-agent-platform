"""
C 端客服 Agent：手写单 Agent 工具循环（不依赖任何 Agent 框架）。

流程：加载会话历史 → 拼 system + 历史 + 当前问题 → 流式调 LLM → 有 tool_calls 就执行并把结果回填 → 最多 max_turns 轮 → 无工具调用即最终回答。
对外统一产出事件 dict，由 API 层转 SSE： stage / tool / evidence / token / done / error
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from typing import Any

from app.agents.customer_service.prompts import build_system_prompt
from app.agents.customer_service.tools import TOOL_SCHEMAS, execute_tool
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import BaseLLM, LLMError
from app.llm.openai_client import build_llm_for

AGENT_NAME = "customer_service"
DEFAULT_MAX_TURNS = 5
DEFAULT_HISTORY_LIMIT = 20
FALLBACK_TEXT = "抱歉，这个问题我暂时无法自动解决，建议您稍后再试，或联系门店店员/人工客服协助处理。"


# ---------------------------------------------------------------------------
# 持久化小工具
# ---------------------------------------------------------------------------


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
    """
    取最近 limit 条 user/assistant 消息，按时间正序返回。
    tool 消息和空的中间 assistant 消息不回放进历史，避免浪费上下文。
    """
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
    if name == "list_products":
        return f"查询到 {result.get('count', 0)} 个商品"
    if name == "get_my_orders":
        return f"查询到 {result.get('count', 0)} 个订单"
    if name == "get_order_detail":
        order = result.get("order", {})
        return f"订单 {order.get('order_no', '')}（{order.get('status_label', '')}）"
    if name == "get_logistics":
        return f"{result.get('carrier', '')} {result.get('tracking_no', '')}（{result.get('status', '')}）"
    if name == "calc_price_difference":
        if result.get("eligible"):
            return f"符合价保，差价 {result.get('total_diff_yuan', '0.00')} 元"
        return str(result.get("reason") or "不符合价保条件")
    if name == "create_escalation":
        return f"工单 {result.get('escalation_id', '')}：{result.get('message', '')}"
    return "已完成"


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------


def run_customer_agent(
    caller: CallerContext,
    session_id: str,
    user_text: str,
    llm: BaseLLM | None = None,
    *,
    max_turns: int = DEFAULT_MAX_TURNS,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
) -> Iterator[dict[str, Any]]:
    """运行一次客服对话，产出事件流。llm=None 时按配置构造默认 DeepSeek 客户端。"""
    request_id = caller.request_id

    try:
        if llm is None:
            llm = build_llm_for("customer")
    except LLMError:
        yield {"type": "error", "message": "模型服务暂不可用，请稍后再试"}
        return

    model_name = getattr(llm, "model", "") or ""

    # 校验会话归属 → 读历史 → 保存用户消息（首次对话顺便写会话标题）
    with closing(get_connection()) as conn:
        session = conn.execute(
            "SELECT session_id, title FROM chat_sessions "
            "WHERE session_id = ? AND user_id = ? ",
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
    escalation_id: str | None = None
    answering_started = False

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

        # 2) 没有工具调用 → 本轮就是最终回答，跳出循环
        if not turn.tool_calls:
            final_text = turn.content or "".join(content_parts)
            break

        # 3) 有工具调用：先把 assistant(tool_calls) 回填，再逐个执行并回填结果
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
            result = execute_tool(tc.name, tc.arguments, caller, session_id=session_id)
            ok = bool(result.get("ok"))

            if tc.name == "create_escalation" and ok and result.get("escalation_id"):
                escalation_id = str(result["escalation_id"])
            if tc.name == "search_kb" and ok:
                yield {"type": "evidence", "hits": result.get("hits", [])}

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
            # 工具结果也落库（role=tool），便于审计与回放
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
        # 4) 超过 max_turns 仍在调工具：兜底话术，不再执行更多工具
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
        "escalation_id": escalation_id,
        "usage": {
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
        },
    }

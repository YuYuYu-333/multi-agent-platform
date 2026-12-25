"""
管理端 Supervisor 多智能体编排（LangGraph主管图）。

图结构：
START → input → supervisor ──(direct)──────→ synthesize → END
                    ├─(delegate) → dispatch ─→ supervisor（多轮，受预算约束）
                    ├─(synthesize) → synthesize → END
                    └─(异常/降级) → degrade → END

- supervisor：LLM 结构化路由（direct / delegate / synthesize），非法 JSON 重试 1 次，仍失败走确定性保守路由（无结果委派 data_ops / 有结果直接汇总）；预算耗尽强制汇总
- dispatch：按序调用子 Agent（data_ops / customer_service_internal，persist=False），收集 SubResult 与 Evidence（编号 E1/E2/...），子 Agent 失败只回 status=error 的 SubResult
- synthesize：汇总 + 引用校验（不合格重写 1 次，仍不合格降级标注）
- degrade：异常路径的确定性兜底回答对外入口 run_supervisor(...) 产出与 SSE 兼容的事件流。
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime
from typing import Any

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from app.agents.customer_service.internal import run_customer_internal_agent
from app.agents.data_ops.agent import run_data_ops_agent
from app.agents.supervisor.prompts import (
    REWRITE_SYSTEM_PROMPT,
    ROUTER_SYSTEM_PROMPT,
    SYNTHESIS_SYSTEM_PROMPT,
    build_rewrite_user_message,
    build_router_user_message,
    build_synthesis_user_message,
)
from app.agents.supervisor.schemas import (
    AGENT_CUSTOMER_INTERNAL,
    AGENT_DATA_OPS,
    ALLOWED_AGENTS,
    MAX_SUBCALLS,
    AdminState,
    Budget,
    Evidence,
    SubResult,
    SubTask,
    verify_citations,
)
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import BaseLLM, LLMError
from app.llm.router import build_llm_for

SUPERVISOR_AGENT_NAME = "supervisor"
DEFAULT_HISTORY_LIMIT = 20
ANSWER_CHUNK_SIZE = 24
ROUTER_MAX_RETRIES = 1
MAX_REWRITES = 1
SNIPPET_LIMIT = 400

ChildLLMFactory = Callable[[str], BaseLLM | None]
EmitFunc = Callable[[dict[str, Any]], None]


# ---------------------------------------------------------------------------
# 持久化小工具（只由 Supervisor 在 persist=True 时写对话表）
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
        "INSERT INTO chat_messages(message_id, session_id, role, content, agent, model, request_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ",
        (message_id, session_id, role, content, agent, model, request_id, now),
    )
    conn.execute(
        "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ? ",
        (now, session_id),
    )
    return message_id


def _load_history(conn, session_id: str, limit: int) -> list[dict[str, str]]:
    """取最近 limit 条 user/assistant 非空消息，按时间正序返回。"""
    rows = conn.execute(
        "SELECT role, content FROM chat_messages "
        "WHERE session_id = ? AND role IN ('user', 'assistant') AND content != '' "
        "ORDER BY created_at DESC, rowid DESC LIMIT ? ",
        (session_id, limit),
    ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


# ---------------------------------------------------------------------------
# LLM 调用与路由 JSON 解析
# ---------------------------------------------------------------------------


def _call_llm_text(
    llm: BaseLLM, messages: list[dict[str, Any]]
) -> tuple[str, int, int]:
    """非流式收集一次模型输出，返回(content, prompt_tokens, completion_tokens)。"""
    parts: list[str] = []
    turn = None
    for event in llm.stream_chat(messages, tools=None):
        if event["type"] == "token":
            parts.append(event["delta"])
        elif event["type"] == "turn_end":
            turn = event["turn"]
    if turn is None:
        raise LLMError("模型没有返回有效结果")
    content = turn.content or "".join(parts)
    return content, int(turn.prompt_tokens or 0), int(turn.completion_tokens or 0)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """从模型输出里解析 JSON 对象（容忍 markdown 代码块与前后杂文）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    candidates: list[str] = []
    match = _JSON_FENCE_RE.search(raw)
    if match:
        candidates.append(match.group(1).strip())
    candidates.append(raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start : end + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _parse_route(
    data: dict[str, Any] | None, remaining: int
) -> tuple[str, str, str, list[dict[str, str]]] | None:
    """校验路由 JSON；合法返回 (action, reason, answer, subtasks)，非法返回 None。"""
    if not isinstance(data, dict):
        return None
    action = str(data.get("action") or "").strip().lower()
    if action not in {"direct", "delegate", "synthesize"}:
        return None
    reason = str(data.get("reason") or "").strip()[:300]
    answer = str(data.get("answer") or "").strip()
    raw_subtasks = data.get("subtasks") or []
    if not isinstance(raw_subtasks, list):
        return None
    subtasks: list[dict[str, str]] = []
    for item in raw_subtasks:
        if not isinstance(item, dict):
            return None
        agent = str(item.get("agent") or "").strip()
        instruction = str(item.get("instruction") or "").strip()
        if agent not in ALLOWED_AGENTS or not instruction:
            return None
        subtasks.append(
            {
                "agent": agent,
                "instruction": instruction[:1000],
                "context_ref": str(item.get("context_ref") or "").strip()[:64],
            }
        )
    if action == "delegate" and not subtasks:
        return None
    if action == "direct" and not answer:
        return None
    if action == "delegate" and remaining <= 0:
        return ("synthesize", reason, "", [])
    return (action, reason, answer, subtasks)


def _build_tasks(
    raw: list[dict[str, str]], start_index: int, remaining: int
) -> tuple[list[SubTask], bool]:
    """按剩余预算截断子任务，返回 (tasks, 是否被截断)。"""
    allowed = raw[: max(0, remaining)]
    tasks = [
        SubTask(
            task_id=f"T{start_index + i + 1}",
            agent=item["agent"],
            instruction=item["instruction"],
            context_ref=item.get("context_ref", ""),
        )
        for i, item in enumerate(allowed)
    ]
    return tasks, len(raw) > len(allowed)


# ---------------------------------------------------------------------------
# 子 Agent 调用包装：子 Agent 事件流 → 结构化 SubResult
# ---------------------------------------------------------------------------


def _evidence_from_child_event(event: dict[str, Any]) -> list[Evidence]:
    """把子 Agent 的 evidence 事件转成 Evidence（id 由 dispatch 统一分配）。"""
    kind = event.get("kind")
    out: list[Evidence] = []
    if kind == "kb":
        for hit in event.get("hits") or []:
            citation = str(hit.get("citation") or hit.get("source") or "")
            heading = str(hit.get("heading") or "")
            text = str(hit.get("text") or "")
            snippet = f"{heading}：{text}" if heading else text
            out.append(
                Evidence(
                    type="kb", source=citation, snippet_or_rows=snippet[:SNIPPET_LIMIT]
                )
            )
    elif kind == "sql":
        query_id = str(event.get("query_id") or "")
        out.append(
            Evidence(
                type="sql",
                source=query_id,
                snippet_or_rows=(
                    f"query_id={query_id}, rows={event.get('row_count', 0)}, "
                    f"elapsed_ms={event.get('elapsed_ms', 0)}"
                ),
            )
        )
    elif kind == "tool":
        out.append(
            Evidence(
                type="tool",
                source=str(event.get("tool") or ""),
                snippet_or_rows=str(event.get("snippet") or "")[:SNIPPET_LIMIT],
            )
        )
    return out


def _run_data_ops_child(
    task: SubTask,
    caller: CallerContext,
    session_id: str,
    llm: BaseLLM | None,
    emit: EmitFunc,
) -> SubResult:
    """调用数据后勤子 Agent（persist=False），只取摘要与证据。"""
    summary_parts: list[str] = []
    evidence: list[Evidence] = []
    query_ids: list[str] = []
    action_ids: list[str] = []
    error = ""
    turns = 0
    prompt_tokens = 0
    completion_tokens = 0
    try:
        for event in run_data_ops_agent(
            caller, session_id, task.instruction, llm=llm, persist=False
        ):
            etype = event.get("type")
            if etype == "token":
                summary_parts.append(str(event.get("delta") or ""))
            elif etype == "evidence":
                evidence.extend(_evidence_from_child_event(event))
            elif etype == "approval_required":
                emit(event)
            elif etype in {"stage", "tool"}:
                emit(
                    {
                        "type": "sub_event",
                        "task_id": task.task_id,
                        "agent": task.agent,
                        "event": event,
                    }
                )
            elif etype == "error":
                error = str(event.get("message") or "子 Agent 执行失败")
            elif etype == "done":
                turns = int(event.get("turns") or 0)
                query_ids = [str(q) for q in event.get("query_ids") or []]
                action_ids = [str(a) for a in event.get("action_ids") or []]
                usage = event.get("usage") or {}
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
    except LLMError:
        error = "子 Agent 模型服务不可用"
    except Exception:  # noqa: BLE001 —— 子 Agent 任何异常都隔离为失败结果
        error = "子 Agent 执行异常"

    summary = "".join(summary_parts).strip()
    if error:
        return SubResult(
            task_id=task.task_id,
            agent=task.agent,
            status="error",
            summary=summary,
            evidence=evidence,
            error=error,
            query_ids=query_ids,
            action_ids=action_ids,
            turns=turns,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    if turns == 0:
        return SubResult(
            task_id=task.task_id,
            agent=task.agent,
            status="error",
            summary=summary,
            evidence=evidence,
            error="子 Agent 未返回结果",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    return SubResult(
        task_id=task.task_id,
        agent=task.agent,
        status="ok",
        summary=summary,
        evidence=evidence,
        query_ids=query_ids,
        action_ids=action_ids,
        turns=turns,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _run_internal_child(
    task: SubTask,
    caller: CallerContext,
    llm: BaseLLM | None,
    emit: EmitFunc,
) -> SubResult:
    """调用客服内部子 Agent（只读、无持久化）。"""
    summary_parts: list[str] = []
    evidence: list[Evidence] = []
    error = ""
    turns = 0
    prompt_tokens = 0
    completion_tokens = 0
    try:
        for event in run_customer_internal_agent(caller, task.instruction, llm=llm):
            etype = event.get("type")
            if etype == "token":
                summary_parts.append(str(event.get("delta") or ""))
            elif etype == "evidence":
                evidence.extend(_evidence_from_child_event(event))
            elif etype in {"stage", "tool"}:
                emit(
                    {
                        "type": "sub_event",
                        "task_id": task.task_id,
                        "agent": task.agent,
                        "event": event,
                    }
                )
            elif etype == "error":
                error = str(event.get("message") or "子 Agent 执行失败")
            elif etype == "done":
                turns = int(event.get("turns") or 0)
                usage = event.get("usage") or {}
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
    except LLMError:
        error = "子 Agent 模型服务不可用"
    except Exception:  # noqa: BLE001
        error = "子 Agent 执行异常"

    summary = "".join(summary_parts).strip()
    if error or turns == 0:
        return SubResult(
            task_id=task.task_id,
            agent=task.agent,
            status="error",
            summary=summary,
            evidence=evidence,
            error=error or "子 Agent 未返回结果",
            turns=turns,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    return SubResult(
        task_id=task.task_id,
        agent=task.agent,
        status="ok",
        summary=summary,
        evidence=evidence,
        turns=turns,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _run_child(
    task: SubTask,
    caller: CallerContext,
    session_id: str,
    llm: BaseLLM | None,
    emit: EmitFunc,
) -> SubResult:
    if task.agent == AGENT_DATA_OPS:
        return _run_data_ops_child(task, caller, session_id, llm, emit)
    if task.agent == AGENT_CUSTOMER_INTERNAL:
        return _run_internal_child(task, caller, llm, emit)
    return SubResult(
        task_id=task.task_id,
        agent=task.agent,
        status="error",
        error=f"未知子 Agent: {task.agent}",
    )


# ---------------------------------------------------------------------------
# 图上下文与节点
# ---------------------------------------------------------------------------


class _RunContext:
    """单次请求内的依赖（主 LLM、子 Agent LLM 工厂、调用方）。"""

    def __init__(
        self,
        *,
        caller: CallerContext,
        session_id: str,
        llm: BaseLLM,
        child_llm_factory: ChildLLMFactory | None,
    ) -> None:
        self.caller = caller
        self.session_id = session_id
        self.llm = llm
        self.child_llm_factory = child_llm_factory


def _after_supervisor(state: AdminState) -> str:
    if state.degraded:
        return "degrade"
    if state.decision == "delegate":
        return "dispatch"
    return "synthesize"


def _compose_fallback_answer(state: AdminState, prefix: str) -> str:
    """确定性兜底回答：不调模型，只罗列已有摘要/失败原因。"""
    lines = [prefix]
    for res in state.results:
        if res.status == "ok":
            text = (res.summary or "").strip()
            lines.append(f"-{res.agent}：{text[:800] or '已完成，但无文字摘要'}")
        else:
            lines.append(
                f"- {res.agent}（{res.task_id}）：获取失败"
                f"（{res.error or '未知原因'}），该部分内容缺失"
            )
    if not state.results:
        lines.append("暂时没有可用的子任务结果，请稍后再试。")
    return "\n".join(lines)


def _conservative_delegate(
    state: AdminState,
    writer: EmitFunc,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """路由输出非法时的确定性保守路由：委派数据后勤 Agent 处理原问题。"""
    task = SubTask(
        task_id=f"T{len(state.subtasks) + 1}",
        agent=AGENT_DATA_OPS,
        instruction=state.question,
        context_ref="",
    )
    writer(
        {
            "type": "route",
            "action": "delegate",
            "reason": "路由输出非法，使用保守路由（委派数据后勤 Agent）",
            "forced": True,
            "truncated": False,
            "subtasks": [
                {
                    "task_id": task.task_id,
                    "agent": task.agent,
                    "instruction": task.instruction,
                    "context_ref": "",
                }
            ],
        }
    )
    return {
        **(base or {}),
        "decision": "delegate",
        "decision_reason": "路由输出非法，使用保守路由",
        "pending_subtasks": [task],
        "subtasks": [*state.subtasks, task],
        "router_failed": True,
    }


def _node_input(state: AdminState) -> dict[str, Any]:
    get_stream_writer()({"type": "stage", "stage": "routing"})
    return {}


def _node_supervisor(state: AdminState, ctx: _RunContext) -> dict[str, Any]:
    writer = get_stream_writer()
    budget = state.budget

    # 预算耗尽：不再调用路由模型，强制收敛到汇总
    if budget.calls_used >= budget.max_subcalls:
        writer(
            {
                "type": "route",
                "action": "synthesize",
                "reason": "已达调度上限，强制汇总",
                "forced": True,
                "truncated": False,
                "subtasks": [],
            }
        )
        return {
            "decision": "synthesize",
            "decision_reason": "已达调度上限",
            "pending_subtasks": [],
        }

    # 之前路由非法过：有结果就直接汇总，没结果走保守委派（都不再问路由模型）
    if state.router_failed:
        if state.results:
            writer(
                {
                    "type": "route",
                    "action": "synthesize",
                    "reason": "路由不可用，对已有结果走保守汇总",
                    "forced": True,
                    "truncated": False,
                    "subtasks": [],
                }
            )
            return {
                "decision": "synthesize",
                "decision_reason": "路由不可用，对已有结果走保守汇总",
                "pending_subtasks": [],
            }
        return _conservative_delegate(state, writer)

    messages = [
        {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
        {"role": "user", "content": build_router_user_message(state)},
    ]
    usage_prompt = state.usage_prompt_tokens
    usage_completion = state.usage_completion_tokens
    tokens_used = budget.tokens_used
    parsed: tuple[str, str, str, list[dict[str, str]]] | None = None
    llm_failed = False

    for _ in range(ROUTER_MAX_RETRIES + 1):
        try:
            content, p, c = _call_llm_text(ctx.llm, messages)
        except LLMError:
            llm_failed = True
            break
        usage_prompt += p
        usage_completion += c
        tokens_used += p + c
        parsed = _parse_route(_extract_json_object(content), budget.remaining)
        if parsed is not None:
            break

    updates: dict[str, Any] = {
        "usage_prompt_tokens": usage_prompt,
        "usage_completion_tokens": usage_completion,
        "budget": budget.model_copy(update={"tokens_used": tokens_used}),
    }

    if parsed is None:
        if llm_failed:
            return {**updates, "degraded": True, "degrade_reason": "router_llm_error"}
        return _conservative_delegate(state, writer, updates)

    action, reason, answer, raw_subtasks = parsed
    if action == "direct":
        writer(
            {
                "type": "route",
                "action": "direct",
                "reason": reason,
                "forced": False,
                "truncated": False,
                "subtasks": [],
            }
        )
        return {
            **updates,
            "decision": "direct",
            "decision_reason": reason,
            "final_answer": answer,
            "pending_subtasks": [],
        }

    if action == "delegate":
        tasks, truncated = _build_tasks(
            raw_subtasks, len(state.subtasks), budget.remaining
        )
        writer(
            {
                "type": "route",
                "action": "delegate",
                "reason": reason,
                "forced": False,
                "truncated": truncated,
                "subtasks": [
                    {
                        "task_id": t.task_id,
                        "agent": t.agent,
                        "instruction": t.instruction,
                        "context_ref": t.context_ref,
                    }
                    for t in tasks
                ],
            }
        )
        return {
            **updates,
            "decision": "delegate",
            "decision_reason": reason,
            "pending_subtasks": tasks,
            "subtasks": [*state.subtasks, *tasks],
        }

    writer(
        {
            "type": "route",
            "action": "synthesize",
            "reason": reason,
            "forced": False,
            "truncated": False,
            "subtasks": [],
        }
    )
    return {
        **updates,
        "decision": "synthesize",
        "decision_reason": reason,
        "pending_subtasks": [],
    }


def _node_dispatch(state: AdminState, ctx: _RunContext) -> dict[str, Any]:
    writer = get_stream_writer()
    writer({"type": "stage", "stage": "delegating"})
    budget = state.budget
    results = list(state.results)
    evidence = list(state.evidence)
    prompt_tokens = state.usage_prompt_tokens
    completion_tokens = state.usage_completion_tokens

    for task in state.pending_subtasks:
        if budget.remaining <= 0:
            break
        writer(
            {
                "type": "subtask_start",
                "task_id": task.task_id,
                "agent": task.agent,
                "instruction": task.instruction,
                "context_ref": task.context_ref,
            }
        )
        child_llm: BaseLLM | None = None
        if ctx.child_llm_factory is not None:
            try:
                child_llm = ctx.child_llm_factory(task.agent)
            except Exception:  # noqa: BLE001 —— 注入失败按默认构造处理
                child_llm = None
        sub = _run_child(task, ctx.caller, ctx.session_id, child_llm, writer)

        # 证据统一编号 E1/E2/...，并把结果挂进共享 state
        ev_ids: list[str] = []
        for ev in sub.evidence:
            ev.id = f"E{len(evidence) + 1}"
            ev_ids.append(ev.id)
            evidence.append(ev)
        results.append(sub)
        budget = budget.model_copy(
            update={
                "calls_used": budget.calls_used + 1,
                "tokens_used": (
                    budget.tokens_used + sub.prompt_tokens + sub.completion_tokens
                ),
            }
        )
        prompt_tokens += sub.prompt_tokens
        completion_tokens += sub.completion_tokens
        writer(
            {
                "type": "subtask_done",
                "task_id": task.task_id,
                "agent": task.agent,
                "status": sub.status,
                "summary": sub.summary[:300],
                "error": sub.error,
                "evidence_ids": ev_ids,
            }
        )

    return {
        "results": results,
        "evidence": evidence,
        "budget": budget,
        "pending_subtasks": [],
        "usage_prompt_tokens": prompt_tokens,
        "usage_completion_tokens": completion_tokens,
    }


def _node_synthesize(state: AdminState, ctx: _RunContext) -> dict[str, Any]:
    writer = get_stream_writer()
    writer({"type": "stage", "stage": "synthesizing"})
    prompt_tokens = state.usage_prompt_tokens
    completion_tokens = state.usage_completion_tokens
    tokens_used = state.budget.tokens_used

    def _updates(**extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "usage_prompt_tokens": prompt_tokens,
            "usage_completion_tokens": completion_tokens,
            "budget": state.budget.model_copy(update={"tokens_used": tokens_used}),
        }
        base.update(extra)
        return base

    # 1) 取候选回答：direct 用路由给的 answer，其余调汇总模型
    candidate = ""
    if state.decision == "direct" and state.final_answer.strip():
        candidate = state.final_answer.strip()
    else:
        if not state.results:
            writer({"type": "stage", "stage": "degraded"})
            return _updates(
                final_answer="抱歉，我暂时无法完成该问题的分析，请换个说法或补充信息后再试。",
                citations=[],
                degraded=True,
                degrade_reason="no_results",
            )
        messages = [
            {"role": "system", "content": SYNTHESIS_SYSTEM_PROMPT},
            {"role": "user", "content": build_synthesis_user_message(state)},
        ]
        try:
            candidate, p, c = _call_llm_text(ctx.llm, messages)
        except LLMError:
            writer({"type": "stage", "stage": "degraded"})
            return _updates(
                final_answer=_compose_fallback_answer(
                    state, "主管汇总的模型服务暂时不可用，以下是已获取的部分结果："
                ),
                citations=[],
                degraded=True,
                degrade_reason="synthesis_llm_error",
            )
        prompt_tokens += p
        completion_tokens += c
        tokens_used += p + c
        candidate = candidate.strip()

    if not candidate:
        writer({"type": "stage", "stage": "degraded"})
        return _updates(
            final_answer=_compose_fallback_answer(
                state, "主管汇总结论为空，以下是已获取的部分结果："
            ),
            citations=[],
            degraded=True,
            degrade_reason="empty_answer",
        )

    # 2) 引用校验：不合格重写最多 1 次，仍不合格降级标注
    check = verify_citations(candidate, state.evidence)
    rewrites = 0
    while not check.valid and rewrites < MAX_REWRITES:
        rewrites += 1
        rewrite_messages = [
            {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_rewrite_user_message(
                    state.question, candidate, check, state.evidence
                ),
            },
        ]
        try:
            rewritten, p, c = _call_llm_text(ctx.llm, rewrite_messages)
        except LLMError:
            break
        prompt_tokens += p
        completion_tokens += c
        tokens_used += p + c
        rewritten = rewritten.strip()
        if not rewritten:
            break
        candidate = rewritten
        check = verify_citations(candidate, state.evidence)

    degraded = False
    degrade_reason = ""
    if not check.valid:
        degraded = True
        degrade_reason = "citation_unverified"
        candidate = candidate + "\n\n（注：部分引用未能与证据核对，请以证据列表为准。）"
    return _updates(
        final_answer=candidate,
        citations=check.cited,
        degraded=degraded,
        degrade_reason=degrade_reason,
    )


def _node_degrade(state: AdminState, ctx: _RunContext) -> dict[str, Any]:
    writer = get_stream_writer()
    writer({"type": "stage", "stage": "degraded"})
    answer = state.final_answer.strip()
    if not answer:
        if state.results:
            answer = _compose_fallback_answer(
                state,
                "主管编排暂时无法完成完整汇总，以下是已获取的部分结果（结论未经汇总核对）：",
            )
        elif state.degrade_reason == "router_llm_error":
            answer = "抱歉，主管编排的模型服务暂时不可用，请稍后再试。"
        else:
            answer = "抱歉，我暂时无法完成该问题的处理，请稍后再试。"
    check = verify_citations(answer, state.evidence)
    return {
        "final_answer": answer,
        "citations": check.cited,
        "degraded": True,
        "degrade_reason": state.degrade_reason or "unknown",
    }


# ---------------------------------------------------------------------------
# 图组装与对外入口
# ---------------------------------------------------------------------------


def _build_graph(ctx: _RunContext):
    graph = StateGraph(AdminState)
    graph.add_node("input", _node_input)
    graph.add_node("supervisor", lambda state: _node_supervisor(state, ctx))
    graph.add_node("dispatch", lambda state: _node_dispatch(state, ctx))
    graph.add_node("synthesize", lambda state: _node_synthesize(state, ctx))
    graph.add_node("degrade", lambda state: _node_degrade(state, ctx))
    graph.add_edge(START, "input")
    graph.add_edge("input", "supervisor")
    graph.add_conditional_edges(
        "supervisor",
        _after_supervisor,
        {"dispatch": "dispatch", "synthesize": "synthesize", "degrade": "degrade"},
    )
    graph.add_edge("dispatch", "supervisor")
    graph.add_edge("synthesize", END)
    graph.add_edge("degrade", END)
    return graph.compile()


def _chunk_text(text: str, size: int = ANSWER_CHUNK_SIZE) -> Iterator[str]:
    for i in range(0, len(text), size):
        yield text[i : i + size]


def _state_from_snapshot(chunk: dict[str, Any]) -> AdminState | None:
    try:
        return AdminState.model_validate(chunk)
    except ValidationError:
        return None


def run_supervisor(
    caller: CallerContext,
    session_id: str,
    question: str,
    llm: BaseLLM | None = None,
    *,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
    max_subcalls: int = MAX_SUBCALLS,
    persist: bool = True,
    child_llm_factory: ChildLLMFactory | None = None,
) -> Iterator[dict[str, Any]]:
    """
    运行一次管理端主管编排，产出 SSE 兼容事件流。
    事件：stage / route / subtask_start / subtask_done / sub_event / token / done / error
    """
    request_id = caller.request_id
    if caller.role != "admin":
        yield {"type": "error", "message": "当前身份无法使用管理端 Supervisor"}
        return

    try:
        if llm is None:
            llm = build_llm_for("admin")
    except LLMError:
        yield {"type": "error", "message": "模型服务暂不可用，请稍后再试"}
        return

    model_name = getattr(llm, "model", "") or ""
    question_text = question.strip()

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
                question_text,
                agent=SUPERVISOR_AGENT_NAME,
                request_id=request_id,
            )
            if not session["title"]:
                title = question_text[:30] or "新会话"
                conn.execute(
                    "UPDATE chat_sessions SET title = ? WHERE session_id = ? ",
                    (title, session_id),
                )
            conn.commit()

    capped = max(1, min(int(max_subcalls), MAX_SUBCALLS))
    initial = AdminState(
        request_id=request_id,
        session_id=session_id,
        user_id=caller.user_id,
        question=question_text,
        history=history,
        model=model_name,
        budget=Budget(max_subcalls=capped),
    )
    ctx = _RunContext(
        caller=caller,
        session_id=session_id,
        llm=llm,
        child_llm_factory=child_llm_factory,
    )
    graph = _build_graph(ctx)
    final_state = initial

    try:
        for mode, chunk in graph.stream(
            initial,
            stream_mode=["custom", "values"],
            config={"recursion_limit": 50},
        ):
            if mode == "custom" and isinstance(chunk, dict):
                yield chunk
            elif mode == "values":
                if isinstance(chunk, AdminState):
                    final_state = chunk
                elif isinstance(chunk, dict):
                    snapshot = _state_from_snapshot(chunk)
                    if snapshot is not None:
                        final_state = snapshot
    except Exception:  # noqa: BLE001 —— 图异常兜底为降级回答
        if final_state.results:
            answer = _compose_fallback_answer(
                final_state, "主管编排出现异常，以下是已获取的部分结果："
            )
        else:
            answer = "抱歉，主管编排出现异常，请稍后再试。"
        final_state = final_state.model_copy(
            update={
                "final_answer": answer,
                "degraded": True,
                "degrade_reason": "graph_error",
            }
        )
        yield {"type": "stage", "stage": "degraded"}

    answer_text = (
        final_state.final_answer or "抱歉，我暂时没有找到合适的答复，请换个说法再试。"
    )
    yield {"type": "stage", "stage": "answering"}
    for delta in _chunk_text(answer_text):
        yield {"type": "token", "delta": delta}

    final_message_id = ""
    if persist:
        with closing(get_connection()) as conn:
            final_message_id = _save_message(
                conn,
                session_id,
                "assistant",
                answer_text,
                agent=SUPERVISOR_AGENT_NAME,
                model=model_name,
                request_id=request_id,
            )
            conn.commit()

    yield {
        "type": "done",
        "session_id": session_id,
        "message_id": final_message_id,
        "agent": SUPERVISOR_AGENT_NAME,
        "model": model_name,
        "decision": final_state.decision,
        "subtasks": [
            {
                "task_id": r.task_id,
                "agent": r.agent,
                "status": r.status,
                "error": r.error,
            }
            for r in final_state.results
        ],
        "evidence": [ev.model_dump() for ev in final_state.evidence],
        "citations": final_state.citations,
        "degraded": final_state.degraded,
        "degrade_reason": final_state.degrade_reason,
        "budget": {
            "max_subcalls": final_state.budget.max_subcalls,
            "calls_used": final_state.budget.calls_used,
            "tokens_used": final_state.budget.tokens_used,
        },
        "usage": {
            "prompt_tokens": final_state.usage_prompt_tokens,
            "completion_tokens": final_state.usage_completion_tokens,
        },
    }

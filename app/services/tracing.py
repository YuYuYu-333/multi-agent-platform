"""
请求级可观测：trace_events（细粒度时间线）+ request_logs（每次对话请求一条摘要）。
- 只落摘要，不存完整提示词、不存任何密钥
- 可观测写入失败不影响主流程（吞掉异常）
- wrap_event_stream 透传 Agent 事件，不改事件内容
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from typing import Any

from app.db import get_connection

TRACE_TYPES = ("stage", "tool", "model", "approval", "error")
SUMMARY_LIMIT = 500
ERROR_LIMIT = 500
MAX_LIST_LIMIT = 100


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def record_trace(
    request_id: str,
    trace_type: str,
    *,
    agent: str | None = None,
    name: str | None = None,
    summary: str = "",
    latency_ms: int | None = None,
) -> None:
    """追加一条 trace 事件（seq 按 request_id 递增）。"""
    if not request_id or request_id == "-":
        return
    if trace_type not in TRACE_TYPES:
        return
    try:
        with closing(get_connection()) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM trace_events WHERE request_id = ? ",
                (request_id,),
            ).fetchone()
            seq = int(row["m"]) + 1
            conn.execute(
                "INSERT INTO trace_events (request_id, seq, type, agent, name, summary, latency_ms, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ",
                (
                    request_id,
                    seq,
                    trace_type,
                    agent,
                    (name or "")[:120],
                    (summary or "")[:SUMMARY_LIMIT],
                    latency_ms,
                    _now(),
                ),
            )
            conn.commit()
    except Exception:  # noqa: BLE001 —— 可观测失败不影响主流程
        return


def finish_request_log(
    request_id: str,
    *,
    user_id: str,
    role: str,
    endpoint: str,
    model: str = "",
    agents_used: list[str] | None = None,
    tool_calls: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    status: str = "ok",
    degraded: bool = False,
    degrade_reason: str = "",
    error: str = "",
) -> None:
    """写一条 request_logs（request_id 主键，重复调用覆盖为最新状态）。"""
    if not request_id or request_id == "-":
        return
    try:
        with closing(get_connection()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO request_logs "
                "(request_id, user_id, role, endpoint, model, agents_used, tool_calls, "
                "prompt_tokens, completion_tokens, latency_ms, status, degraded, degrade_reason, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ",
                (
                    request_id,
                    user_id,
                    role,
                    endpoint,
                    model,
                    json.dumps(agents_used or [], ensure_ascii=False),
                    int(tool_calls),
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(latency_ms),
                    status,
                    1 if degraded else 0,
                    (degrade_reason or "")[:200],
                    (error or "")[:ERROR_LIMIT],
                    _now(),
                ),
            )
            conn.commit()
    except Exception:  # noqa: BLE001
        return


def _event_to_trace(
    event: dict[str, Any], agent: str
) -> tuple[str, str | None, str, str] | None:
    """把 Agent 事件映射成 (type, agent, name, summary)；无需入 trace 的返回 None。"""
    etype = event.get("type")
    if etype == "stage":
        return ("stage", agent, str(event.get("stage") or ""), "")
    if etype == "tool":
        return (
            "tool",
            agent,
            str(event.get("name") or ""),
            str(event.get("summary") or ""),
        )
    if etype == "route":
        action = str(event.get("action") or "")
        count = len(event.get("subtasks") or [])
        forced = "（强制）" if event.get("forced") else ""
        return ("stage", agent, "route", f"{action}{forced} subtasks={count}")
    if etype == "subtask_start":
        return (
            "stage",
            str(event.get("agent") or agent),
            "subtask_start",
            f"{event.get('task_id', '')} {str(event.get('instruction') or '')[:120]}",
        )
    if etype == "subtask_done":
        return (
            "stage",
            str(event.get("agent") or agent),
            "subtask_done",
            f"{event.get('task_id', '')} {event.get('status', '')}",
            f" {str(event.get('error') or '')[:120]}",
        )
    if etype == "approval_required":
        return (
            "approval",
            agent,
            str(event.get("action_type") or "proposal"),
            f"{event.get('action_id', '')} {str(event.get('summary') or '')[:100]}",
        )
    if etype == "error":
        return ("error", agent, "error", str(event.get("message") or ""))
    return None


def wrap_event_stream(
    events: Iterator[dict[str, Any]],
    *,
    request_id: str,
    user_id: str,
    role: str,
    endpoint: str,
    agent: str,
    llm: Any = None,
) -> Iterator[dict[str, Any]]:
    """透传事件流并记录 trace_events + request_logs。

    - tool 事件累计 tool_calls（含子 Agent 的 sub_event.tool）
    - done 事件取 model/usage/agents_used/degraded
    - llm 若带 degraded/degrade_reason（ResilientLLM），合并进 request_logs
    """
    started = time.monotonic()
    stats: dict[str, Any] = {
        "model": "",
        "agents_used": [agent],
        "tool_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "status": "ok",
        "degraded": False,
        "degrade_reason": "",
        "error": "",
        "done": False,
    }

    def _record_mapped(mapped: tuple[str, str | None, str, str]) -> None:
        record_trace(
            request_id,
            mapped[0],
            agent=mapped[1],
            name=mapped[2],
            summary=mapped[3],
        )

    def _finalize() -> None:
        stats["model"] = stats["model"] or str(getattr(llm, "model", "") or "")
        if llm is not None and getattr(llm, "degraded", False):
            stats["degraded"] = True
            if not stats["degrade_reason"]:
                stats["degrade_reason"] = str(
                    getattr(llm, "degrade_reason", "") or "llm_degraded"
                )
        finish_request_log(
            request_id,
            user_id=user_id,
            role=role,
            endpoint=endpoint,
            model=stats["model"],
            agents_used=stats["agents_used"],
            tool_calls=stats["tool_calls"],
            prompt_tokens=stats["prompt_tokens"],
            completion_tokens=stats["completion_tokens"],
            latency_ms=int((time.monotonic() - started) * 1000),
            status=stats["status"],
            degraded=bool(stats["degraded"]),
            degrade_reason=str(stats["degrade_reason"]),
            error=str(stats["error"]),
        )

    try:
        for event in events:
            etype = event.get("type")
            if etype == "tool":
                stats["tool_calls"] += 1
                mapped = _event_to_trace(event, agent)
                if mapped is not None:
                    _record_mapped(mapped)
            elif etype == "sub_event":
                inner = event.get("event") or {}
                if inner.get("type") == "tool":
                    stats["tool_calls"] += 1
                mapped = _event_to_trace(inner, str(event.get("agent") or agent))
                if mapped is not None:
                    _record_mapped(mapped)
            elif etype == "done":
                stats["done"] = True
                stats["model"] = str(event.get("model") or stats["model"])
                usage = event.get("usage") or {}
                stats["prompt_tokens"] = int(usage.get("prompt_tokens") or 0)
                stats["completion_tokens"] = int(usage.get("completion_tokens") or 0)
                if event.get("degraded"):
                    stats["degraded"] = True
                    if not stats["degrade_reason"]:
                        stats["degrade_reason"] = str(
                            event.get("degrade_reason") or "degraded"
                        )
                subtasks = event.get("subtasks") or []
                agents_used = [agent]
                for item in subtasks:
                    sub_agent = str(item.get("agent") or "")
                    if sub_agent and sub_agent not in agents_used:
                        agents_used.append(sub_agent)
                stats["agents_used"] = agents_used
                record_trace(
                    request_id,
                    "model",
                    agent=agent,
                    name=stats["model"],
                    summary=(
                        f"turns={event.get('turns', 0)} "
                        f"prompt_tokens={stats['prompt_tokens']} "
                        f"completion_tokens={stats['completion_tokens']}"
                    ),
                )
            else:
                mapped = _event_to_trace(event, agent)
                if mapped is not None:
                    _record_mapped(mapped)
            if etype == "error":
                stats["status"] = "error"
                stats["error"] = str(event.get("message") or "")
            yield event
        if not stats["done"]:
            stats["status"] = "error"
            stats["error"] = stats["error"] or "事件流提前结束"
    except GeneratorExit:
        stats["status"] = "cancelled"
        raise
    finally:
        _finalize()


# ---------------------------------------------------------------------------
# 查询（追踪 API 用）
# ---------------------------------------------------------------------------


def _row_to_log(row) -> dict[str, Any]:
    try:
        agents = json.loads(row["agents_used"] or "[]")
    except json.JSONDecodeError:
        agents = []
    return {
        "request_id": row["request_id"],
        "user_id": row["user_id"],
        "role": row["role"],
        "endpoint": row["endpoint"],
        "model": row["model"],
        "agents_used": agents,
        "tool_calls": row["tool_calls"],
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "latency_ms": row["latency_ms"],
        "status": row["status"],
        "degraded": bool(row["degraded"]),
        "degrade_reason": row["degrade_reason"] or "",
        "error": row["error"] or "",
        "created_at": row["created_at"],
    }


def list_request_logs(
    *,
    role: str = "",
    degraded: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """请求日志列表（按时间倒序）；degraded：''=全部 / '1'=仅降级 / '0'=仅正常。"""
    where = ["1 = 1"]
    params: list[Any] = []
    if role:
        where.append("role = ?")
        params.append(role)
    if degraded in ("0", "1"):
        where.append("degraded = ?")
        params.append(int(degraded))
    size = max(1, min(int(limit), MAX_LIST_LIMIT))
    start = max(0, int(offset))
    where_sql = " AND ".join(where)
    with closing(get_connection(readonly=True)) as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM request_logs WHERE {where_sql}",
                tuple(params),
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"SELECT * FROM request_logs WHERE {where_sql} "
            "ORDER BY created_at DESC, request_id DESC LIMIT ? OFFSET ? ",
            (*params, size, start),
        ).fetchall()
    return {
        "total": total,
        "limit": size,
        "offset": start,
        "items": [_row_to_log(r) for r in rows],
    }


def get_request_detail(request_id: str) -> dict[str, Any] | None:
    """单次请求详情：request_logs 摘要 + trace_events 时间线。"""
    with closing(get_connection(readonly=True)) as conn:
        row = conn.execute(
            "SELECT * FROM request_logs WHERE request_id = ? ", (request_id,)
        ).fetchone()
        events = conn.execute(
            "SELECT seq, type, agent, name, summary, latency_ms, created_at "
            "FROM trace_events WHERE request_id = ? ORDER BY seq ",
            (request_id,),
        ).fetchall()
    if row is None:
        return None
    return {
        "request": _row_to_log(row),
        "events": [
            {
                "seq": e["seq"],
                "type": e["type"],
                "agent": e["agent"],
                "name": e["name"],
                "summary": e["summary"],
                "latency_ms": e["latency_ms"],
                "created_at": e["created_at"],
            }
            for e in events
        ],
    }

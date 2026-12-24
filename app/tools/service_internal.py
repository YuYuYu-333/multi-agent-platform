"""
客服侧内部只读能力（数据后勤 / 管理端专用）：转人工工单查询与会话服务统计。
只读查询，不提供任何写操作；C 端 Agent 永远拿不到这两个工具。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from app.db import get_connection

MAX_ROWS = 200
AS_OF = date(2026, 11, 30)
ESCALATION_STATUSES = ("pending", "processing", "resolved")


def _limit(value: Any, default: int = 50) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, MAX_ROWS))


def query_escalations(status: str = "", limit: int = 50) -> dict[str, Any]:
    """查询转人工工单（可按 pending/processing/resolved 过滤），并附带各状态总数。"""
    params: list[Any] = []
    where = "1 = 1"
    if status:
        if status not in ESCALATION_STATUSES:
            return {
                "ok": False,
                "error": f"状态只能是: {'/'.join(ESCALATION_STATUSES)}",
            }
        where = "status = ?"
        params.append(status)
    params.append(_limit(limit))
    conn = get_connection(readonly=True)
    try:
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT escalation_id, session_id, user_id, customer_id, question_summary, "
                "reason, status, created_at, handled_at FROM escalations "
                f"WHERE {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        ]
        counts = {
            row["status"]: row["n"]
            for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM escalations GROUP BY status"
            ).fetchall()
        }
    finally:
        conn.close()
    by_status = {name: counts.get(name, 0) for name in ESCALATION_STATUSES}
    return {"ok": True, "rows": rows, "row_count": len(rows), "by_status": by_status}


def query_service_stats(days: int = 30) -> dict[str, Any]:
    """统计最近 days 天的 C 端会话/消息量与转人工工单（基准日 AS_OF=2026-11-30）。"""
    try:
        window = int(days)
    except (TypeError, ValueError):
        window = 30
    window = max(1, min(window, 365))
    end_exclusive = AS_OF + timedelta(days=1)
    start = end_exclusive - timedelta(days=window)
    start_text = f"{start.isoformat()}T00:00:00"
    end_text = f"{end_exclusive.isoformat()}T00:00:00"

    conn = get_connection(readonly=True)
    try:

        def scalar(sql: str, params: tuple[Any, ...]) -> int:
            return int(conn.execute(sql, params).fetchone()[0])

        session_count = scalar(
            "SELECT COUNT(*) FROM chat_sessions "
            "WHERE channel = 'customer' AND created_at >= ? AND created_at < ?",
            (start_text, end_text),
        )
        message_count = scalar(
            "SELECT COUNT(*) FROM chat_messages m "
            "JOIN chat_sessions s ON s.session_id = m.session_id "
            "WHERE s.channel = 'customer' AND m.created_at >= ? AND m.created_at < ?",
            (start_text, end_text),
        )
        user_message_count = scalar(
            "SELECT COUNT(*) FROM chat_messages m "
            "JOIN chat_sessions s ON s.session_id = m.session_id "
            "WHERE s.channel = 'customer' AND m.role = 'user' "
            "AND m.created_at >= ? AND m.created_at < ?",
            (start_text, end_text),
        )
        escalation_count = scalar(
            "SELECT COUNT(*) FROM escalations WHERE created_at >= ? AND created_at < ?",
            (start_text, end_text),
        )
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM escalations "
            "WHERE created_at >= ? AND created_at < ? GROUP BY status",
            (start_text, end_text),
        ).fetchall()
    finally:
        conn.close()

    by_status = {name: 0 for name in ESCALATION_STATUSES}
    for row in status_rows:
        by_status[row["status"]] = int(row["n"])
    return {
        "ok": True,
        "period": {
            "days": window,
            "start": start_text,
            "end_exclusive": end_text,
            "as_of": AS_OF.isoformat(),
        },
        "stats": {
            "sessions": session_count,
            "messages": message_count,
            "user_messages": user_message_count,
            "escalations": escalation_count,
            "escalations_by_status": by_status,
        },
    }

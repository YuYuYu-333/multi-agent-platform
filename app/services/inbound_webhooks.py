"""
入站 webhook 处理（M5.5）：source 白名单 + 原始体 HMAC 验签 + 时间戳窗口 + X-Event-Id 幂等 + 64KB 上限。
只收、只落 webhook_events，不触发任何 Agent、不写任何业务表。
验签失败 / 过期 / 超限 / 非法内容也会以 signature_ok=0 落库供审计，但不信任其内容。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any

from app.db import get_connection
from app.integrations.config import env_value, get_source_def
from app.integrations.webhook_security import (
    TIMESTAMP_WINDOW_SECONDS,
    timestamp_within_window,
    verify_signature,
)

MAX_BODY_BYTES = 64 * 1024
MAX_LIST_LIMIT = 100


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _header(headers: dict[str, str], name: str) -> str:
    return str(headers.get(name.lower()) or "").strip()


def _insert_event(
    *,
    event_id: str,
    source: str,
    event_type: str,
    signature_ok: bool,
    payload: Any,
    request_id: str,
) -> str:
    """写一条 webhook_events；返回 ok / duplicate（已存在已接受事件） / error。"""
    try:
        with closing(get_connection()) as conn:
            conn.execute(
                "INSERT INTO webhook_events(event_id, source, event_type, signature_ok, "
                "payload_json, request_id, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ",
                (
                    event_id[:128],
                    source[:64],
                    event_type[:64],
                    1 if signature_ok else 0,
                    json.dumps(payload, ensure_ascii=False)
                    if payload is not None
                    else "",
                    request_id,
                    _now(),
                ),
            )
            conn.commit()
    except sqlite3.IntegrityError:
        return "duplicate"
    except sqlite3.Error:
        return "error"
    return "ok"


def _reject(
    source: str,
    event_id: str,
    code: str,
    message: str,
    status_code: int,
    request_id: str,
) -> tuple[int, dict[str, Any]]:
    _insert_event(
        event_id=event_id,
        source=source,
        event_type="rejected",
        signature_ok=False,
        payload={"error": code},
        request_id=request_id,
    )
    return status_code, {"ok": False, "code": code, "error": message}


def receive_webhook(
    source: str, headers: dict[str, str], raw_body: bytes, request_id: str = "-"
) -> tuple[int, dict[str, Any]]:
    """校验入站 webhook 并落库；返回 (HTTP
    状态码, 响应体)。不做任何业务写入。"""
    source = (source or "").strip().lower()
    event_id = _header(headers, "x-event-id")
    timestamp = _header(headers, "x-timestamp")
    signature = _header(headers, "x-signature")

    source_def = get_source_def(source)
    if source_def is None:
        return _reject(
            source, event_id, "unknown_source", "未知的 webhook source", 404, request_id
        )
    if not source_def.get("enabled", False):
        return _reject(
            source,
            event_id,
            "disabled_source",
            "该 webhook source 未启用",
            404,
            request_id,
        )
    if len(raw_body) > MAX_BODY_BYTES:
        return _reject(
            source,
            event_id,
            "payload_too_large",
            "请求体超过 64KB 上限",
            413,
            request_id,
        )
    if not event_id or not timestamp or not signature:
        return _reject(
            source, event_id, "missing_headers", "缺少签名或事件头", 401, request_id
        )
    secret = env_value(str(source_def.get("secret_env") or ""))
    if not secret:
        return _reject(
            source,
            event_id,
            "secret_not_configured",
            "该 source 未配置签名密钥",
            401,
            request_id,
        )
    if not timestamp_within_window(timestamp, window=TIMESTAMP_WINDOW_SECONDS):
        return _reject(
            source, event_id, "timestamp_expired", "时间戳超出允许窗口", 401, request_id
        )
    if not verify_signature(secret, timestamp, raw_body, signature):
        return _reject(
            source, event_id, "invalid_signature", "签名校验失败", 401, request_id
        )
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _reject(
            source, event_id, "invalid_json", "请求体不是合法 JSON", 400, request_id
        )
    if not isinstance(payload, dict):
        return _reject(
            source, event_id, "invalid_json", "请求体必须是 JSON 对象", 400, request_id
        )

    # 幂等：相同 X-Event-Id 的已接受事件不重复入库
    with closing(get_connection(readonly=True)) as conn:
        existing = conn.execute(
            "SELECT id FROM webhook_events WHERE event_id = ? AND signature_ok = 1 ",
            (event_id,),
        ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "duplicate": True, "event_id": event_id}

    event_type = str(
        payload.get("type") or _header(headers, "x-event-type") or "unknown"
    )
    outcome = _insert_event(
        event_id=event_id,
        source=source,
        event_type=event_type,
        signature_ok=True,
        payload=payload,
        request_id=request_id,
    )
    if outcome == "duplicate":
        return 200, {"ok": True, "duplicate": True, "event_id": event_id}
    if outcome == "error":
        return 500, {"ok": False, "code": "storage_error", "error": "事件保存失败"}
    return 200, {"ok": True, "duplicate": False, "event_id": event_id}


def _row_to_event(row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"]) if row["payload_json"] else None
    except (TypeError, json.JSONDecodeError):
        payload = None
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "source": row["source"],
        "event_type": row["event_type"],
        "signature_ok": bool(row["signature_ok"]),
        "payload": payload,
        "request_id": row["request_id"] or "",
        "received_at": row["received_at"],
    }


def list_webhook_events(
    *, source: str = "", signature_ok: str = "", limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    offset = max(0, int(offset))
    where = ["1 = 1"]
    params: list[Any] = []
    if source:
        where.append("source = ?")
        params.append(source)
    if signature_ok in ("0", "1"):
        where.append("signature_ok = ?")
        params.append(int(signature_ok))
    clause = " AND ".join(where)
    with closing(get_connection(readonly=True)) as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM webhook_events WHERE {clause}", params
            ).fetchone()["c"]
        )
        rows = conn.execute(
            f"SELECT * FROM webhook_events WHERE {clause} "
            "ORDER BY id DESC LIMIT ? OFFSET ? ",
            [*params, limit, offset],
        ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_row_to_event(row) for row in rows],
    }

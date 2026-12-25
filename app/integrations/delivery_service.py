"""
外部交付 outbox：白名单映射 → 幂等入队 → 连接器投递 → 状态机 → 有限重试。
- 状态：queued → delivering → delivered / failed；失败最多 3 次尝试（指数退避），之后置 failed 等人工重试
- 幂等键：f"{source_type}:{source_id}:{artifact_type}:{connector}"，重复触发返回已有记录
- 载荷只含白名单字段并脱敏（手机号打码、密钥类字段丢弃）
- 交付失败不回滚已完成的业务写库，只影响 deliveries 状态
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from typing import Any

from app.db import get_connection
from app.integrations.config import load_integrations_config
from app.integrations.connectors import DeliveryResult, get_connector
from app.observability import mask_phone

MAX_ATTEMPTS = 3
BACKOFF_SECONDS: tuple[float, ...] = (0.2, 0.4)
MAX_LIST_LIMIT = 100

ACTION_ARTIFACTS: dict[str, tuple[str, ...]] = {
    "shift_assign": ("todo", "table_row"),
    "inventory_adjust": ("table_row",),
    "material_adjust": ("table_row",),
}

SENSITIVE_KEY_PARTS = ("secret", "token", "password", "api_key")
PHONE_KEY_PARTS = ("phone", "mobile")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return default


def _sanitize(value: Any) -> Any:
    """递归脱敏：密钥类键丢弃；手机号类键打码。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            lowered = key_text.lower()
            if any(part in lowered for part in SENSITIVE_KEY_PARTS):
                continue
            if any(part in lowered for part in PHONE_KEY_PARTS) and isinstance(
                item, str
            ):
                cleaned[key_text] = mask_phone(item)
                continue
            cleaned[key_text] = _sanitize(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    return value


def _audit(conn, action: str, delivery_id: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO audit_logs(actor_user_id, action, target_type, target_id, detail_json, created_at) "
        "VALUES (NULL, ?, 'delivery', ?, ?, ?) ",
        (action, delivery_id, json.dumps(detail, ensure_ascii=False), _now()),
    )


def _row_to_delivery(row) -> dict[str, Any]:
    return {
        "delivery_id": row["delivery_id"],
        "artifact_type": row["artifact_type"],
        "source_type": row["source_type"],
        "source_id": row["source_id"],
        "connector": row["connector"],
        "payload": _loads(row["payload_json"], {}),
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "attempts": int(row["attempts"]),
        "last_error": row["last_error"] or "",
        "latency_ms": row["latency_ms"],
        "request_id": row["request_id"] or "",
        "created_at": row["created_at"],
        "delivered_at": row["delivered_at"] or "",
    }


# ---------------------------------------------------------------------------
# 载荷（服务端白名单映射，不信任任何外部输入）
# ---------------------------------------------------------------------------


def build_ticket_payload(escalation: dict[str, Any]) -> dict[str, Any]:
    return _sanitize(
        {
            "artifact_type": "ticket",
            "escalation_id": escalation.get("escalation_id", ""),
            "session_id": escalation.get("session_id", ""),
            "customer_id": escalation.get("customer_id", ""),
            "question_summary": escalation.get("question_summary", ""),
            "reason": escalation.get("reason", ""),
            "status": escalation.get("status", "pending"),
            "created_at": escalation.get("created_at", ""),
        }
    )


def build_action_artifacts(action: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """按服务端白名单把已批准的提案映射为交付产物（todo / table_row）。"""
    action_type = str(action.get("action_type") or "")
    if action_type not in ACTION_ARTIFACTS:
        return []
    params = action.get("params") or {}
    before = action.get("before") or {}
    after = action.get("after") or {}
    base = {
        "action_id": action.get("action_id", ""),
        "action_type": action_type,
        "summary": action.get("summary", ""),
        "reason": action.get("reason", ""),
        "applied_at": action.get("applied_at", ""),
    }
    artifacts: list[tuple[str, dict[str, Any]]] = []
    if action_type == "shift_assign":
        shift_id = str(params.get("shift_id") or "")
        todo = {
            "artifact_type": "todo",
            **base,
            "title": action.get("summary") or f"排班调整 {shift_id}",
            "assignee": after.get("employee_id", ""),
            "assignee_name": after.get("employee_name", ""),
            "store_id": after.get("store_id", ""),
            "work_date": after.get("work_date", ""),
            "shift_type": after.get("shift_type", ""),
            "before": before,
            "after": after,
        }
        row = {
            "artifact_type": "table_row",
            **base,
            "table": "shifts",
            "key": {"shift_id": shift_id},
            "before": before,
            "after": after,
        }
        artifacts.append(("todo", _sanitize(todo)))
        artifacts.append(("table_row", _sanitize(row)))
        return artifacts

    if action_type == "inventory_adjust":
        table, key_name = "inventory", "inventory_id"
    else:
        table, key_name = "materials", "material_id"
    artifacts.append(
        (
            "table_row",
            _sanitize(
                {
                    "artifact_type": "table_row",
                    **base,
                    "table": table,
                    "key": {key_name: str(params.get(key_name) or "")},
                    "before": before,
                    "after": after,
                }
            ),
        )
    )
    return artifacts


# ---------------------------------------------------------------------------
# 入队 / 投递 / 重试
# ---------------------------------------------------------------------------


def enqueue_deliveries(
    *,
    source_type: str,
    source_id: str,
    artifacts: list[tuple[str, dict[str, Any]]],
    request_id: str = "",
    connector_name: str = "",
) -> list[str]:
    """幂等入队：同一 (source, artifact, connector) 只保留一条交付记录。"""
    cfg = load_integrations_config()
    chosen = connector_name or str(cfg.get("default_connector") or "local_mock")
    now = _now()
    ids: list[str] = []
    with closing(get_connection()) as conn:
        for artifact_type, payload in artifacts:
            key = f"{source_type}:{source_id}:{artifact_type}:{chosen}"
            existing = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE idempotency_key = ? ",
                (key,),
            ).fetchone()
            if existing is not None:
                ids.append(existing["delivery_id"])
                continue
            delivery_id = f"DLV-{uuid.uuid4().hex[:10].upper()}"
            cur = conn.execute(
                "INSERT OR IGNORE INTO deliveries (delivery_id, artifact_type, source_type, source_id, "
                "connector, payload_json, idempotency_key, status, attempts, request_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?) ",
                (
                    delivery_id,
                    artifact_type,
                    source_type,
                    source_id,
                    chosen,
                    json.dumps(payload, ensure_ascii=False),
                    key,
                    request_id,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE idempotency_key = ? ",
                (key,),
            ).fetchone()
            if row is None:
                continue
            ids.append(row["delivery_id"])
            if cur.rowcount == 1:
                _audit(
                    conn,
                    "delivery_queued",
                    row["delivery_id"],
                    {
                        "artifact_type": artifact_type,
                        "source_type": source_type,
                        "source_id": source_id,
                        "connector": chosen,
                    },
                )
        conn.commit()
    return ids


def process_delivery(
    delivery_id: str,
    *,
    sleep_fn: Callable[[float], None] | None = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> dict[str, Any]:
    """投递一条交付记录：最多 max_attempts 次尝试，失败按 BACKOFF_SECONDS 退避。"""
    sleep = sleep_fn or time.sleep
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id = ? ", (delivery_id,)
        ).fetchone()
        if row is None:
            return _dict_fail("not_found", "交付记录不存在")
        if row["status"] == "delivered":
            return {
                "ok": True,
                "already_delivered": True,
                "delivery": _row_to_delivery(row),
            }
        connector_name = row["connector"]
        payload = _loads(row["payload_json"], {})
        delivery_dict = _row_to_delivery(row)

    connector = get_connector(connector_name)
    last_error = ""
    last_latency: int | None = None
    last_status_code = 0
    attempts_this_call = 1 if connector is None else max(1, int(max_attempts))

    for index in range(attempts_this_call):
        if index > 0 and BACKOFF_SECONDS:
            delay = BACKOFF_SECONDS[min(index - 1, len(BACKOFF_SECONDS) - 1)]
            if delay > 0:
                sleep(delay)
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE deliveries SET status = 'delivering', attempts = attempts + 1 "
                "WHERE delivery_id = ? AND status != 'delivered' ",
                (delivery_id,),
            )
            conn.commit()
        if connector is None:
            result = DeliveryResult(False, 0, f"连接器 {connector_name} 不存在或未启用")
        else:
            try:
                result = connector.deliver(delivery_dict, payload)
            except Exception as exc:  # noqa: BLE001 —— 连接器异常统一转为失败
                result = DeliveryResult(False, 0, f"连接器异常: {type(exc).__name__}")
        last_error = result.error
        last_latency = result.latency_ms
        last_status_code = result.status_code
        if result.ok:
            with closing(get_connection()) as conn:
                conn.execute(
                    "UPDATE deliveries SET status = 'delivered', last_error = '', "
                    "latency_ms = ?, delivered_at = ? WHERE delivery_id = ? ",
                    (result.latency_ms, _now(), delivery_id),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM deliveries WHERE delivery_id = ? ", (delivery_id,)
                ).fetchone()
                _audit(
                    conn,
                    "delivery_delivered",
                    delivery_id,
                    {
                        "attempts": int(row["attempts"]),
                        "status_code": result.status_code,
                        "latency_ms": result.latency_ms,
                    },
                )
                conn.commit()
            return {
                "ok": True,
                "already_delivered": False,
                "delivery": _row_to_delivery(row),
            }
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE deliveries SET last_error = ?, latency_ms = ? WHERE delivery_id = ? ",
                (last_error[:300], result.latency_ms, delivery_id),
            )
            conn.commit()

    with closing(get_connection()) as conn:
        conn.execute(
            "UPDATE deliveries SET status = 'failed', last_error = ?, latency_ms = ? "
            "WHERE delivery_id = ? ",
            (last_error[:300], last_latency, delivery_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id = ? ", (delivery_id,)
        ).fetchone()
        _audit(
            conn,
            "delivery_failed",
            delivery_id,
            {
                "attempts": int(row["attempts"]),
                "status_code": last_status_code,
                "error": last_error[:200],
            },
        )
        conn.commit()
    return {
        "ok": False,
        "code": "delivery_failed",
        "error": last_error,
        "delivery": _row_to_delivery(row),
    }


def retry_delivery(
    delivery_id: str, *, sleep_fn: Callable[[float], None] | None = None
) -> dict[str, Any]:
    """人工重试失败/未完成的交付：重置为 queued 再走一轮投递（已 delivered 直接返回）。"""
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id = ? ", (delivery_id,)
        ).fetchone()
        if row is None:
            return _dict_fail("not_found", "交付记录不存在")
        if row["status"] == "delivered":
            return {
                "ok": True,
                "already_delivered": True,
                "delivery": _row_to_delivery(row),
            }
        conn.execute(
            "UPDATE deliveries SET status = 'queued', last_error = '' "
            "WHERE delivery_id = ? AND status != 'delivered' ",
            (delivery_id,),
        )
        _audit(
            conn,
            "delivery_retry_requested",
            delivery_id,
            {"attempts": int(row["attempts"])},
        )
        conn.commit()
    return process_delivery(delivery_id, sleep_fn=sleep_fn)


def list_deliveries(
    *, status: str = "", artifact_type: str = "", limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    offset = max(0, int(offset))
    where = ["1 = 1"]
    params: list[Any] = []
    if status:
        where.append("status = ?")
        params.append(status)
    if artifact_type:
        where.append("artifact_type = ?")
        params.append(artifact_type)
    clause = " AND ".join(where)
    with closing(get_connection(readonly=True)) as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM deliveries WHERE {clause}", params
            ).fetchone()["c"]
        )
        rows = conn.execute(
            f"SELECT * FROM deliveries WHERE {clause} "
            "ORDER BY created_at DESC, delivery_id DESC LIMIT ? OFFSET ? ",
            [*params, limit, offset],
        ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_row_to_delivery(row) for row in rows],
    }


def get_delivery(delivery_id: str) -> dict[str, Any] | None:
    with closing(get_connection(readonly=True)) as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id = ? ", (delivery_id,)
        ).fetchone()
    return _row_to_delivery(row) if row is not None else None


def _dict_fail(code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error}


# ---------------------------------------------------------------------------
# 业务 hook 入口（永不向上抛异常，交付失败不影响主流程）
# ---------------------------------------------------------------------------


def deliver_escalation(
    escalation: dict[str, Any], *, request_id: str = ""
) -> list[dict[str, Any]]:
    """转人工建单成功后生成 ticket 交付并立即投递。"""
    try:
        ids = enqueue_deliveries(
            source_type="escalation",
            source_id=str(escalation.get("escalation_id") or ""),
            artifacts=[("ticket", build_ticket_payload(escalation))],
            request_id=request_id,
        )
        return [process_delivery(delivery_id) for delivery_id in ids]
    except Exception:  # noqa: BLE001 —— 交付失败不影响业务
        return []


def deliver_action(
    action: dict[str, Any], *, request_id: str = ""
) -> list[dict[str, Any]]:
    """审批事务提交后按白名单生成 todo / table_row 交付并立即投递。"""
    try:
        artifacts = build_action_artifacts(action)
        if not artifacts:
            return []
        ids = enqueue_deliveries(
            source_type="pending_action",
            source_id=str(action.get("action_id") or ""),
            artifacts=artifacts,
            request_id=request_id,
        )
        return [process_delivery(delivery_id) for delivery_id in ids]
    except Exception:  # noqa: BLE001 —— 交付失败不影响审批结果
        return []

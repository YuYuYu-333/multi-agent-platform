"""
审批式写操作服务：管理员批准/拒绝 pending_actions 提案。

- 仅 admin
可操作；只在批准时写业务表，单事务内：
复验当前数据 → 乐观锁写业务表（shifts.version / inventory、materials 的 quantity CAS） → 更新提案状态 → 写 audit_logs
- 幂等：已批准/已应用的提案重复批准直接返回已有结果，不重复写库
- 过期 / 数据已变：标记 expired / failed 并写审计，不改业务表
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any

from app.db import get_connection
from app.deps import CallerContext

MAX_LIST_LIMIT = 100
STATUSES = ("pending", "approved", "rejected", "expired", "applied", "failed")


class _ApplyError(Exception):
    """复验失败（数据已变 / 参数失效），转成 failed 状态。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return default


def _fail(code: str, error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error, **extra}


def _audit(
    conn,
    actor_user_id: str | None,
    action: str,
    target_id: str,
    detail: dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, detail_json, created_at) "
        "VALUES (?, ?, 'pending_action', ?,?, ?) ",
        (
            actor_user_id,
            action,
            target_id,
            json.dumps(detail, ensure_ascii=False),
            now,
        ),
    )


def _row_to_action(row) -> dict[str, Any]:
    return {
        "action_id": row["action_id"],
        "request_id": row["request_id"],
        "session_id": row["session_id"],
        "proposer_agent": row["proposer_agent"],
        "action_type": row["action_type"],
        "params": _loads(row["params_json"], {}),
        "before": _loads(row["before_json"], {}),
        "after": _loads(row["after_json"], {}),
        "summary": row["summary"],
        "reason": row["reason"] or "",
        "status": row["status"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "applied_at": row["applied_at"],
        "result": _loads(row["result_json"], None),
    }


def _apply_action(
    conn,
    action_type: str,
    params: dict[str, Any],
    before: dict[str, Any],
    now: str,
) -> dict[str, Any]:
    """复验当前数据并执行乐观锁写库；失败抛 _ApplyError。"""
    if action_type == "shift_assign":
        shift_id = str(params.get("shift_id") or "")
        employee_id = str(params.get("employee_id") or "")
        shift = conn.execute(
            "SELECT * FROM shifts WHERE shift_id = ? ", (shift_id,)
        ).fetchone()
        if shift is None:
            raise _ApplyError("data_changed", "排班已不存在，提案失效")
        expected_version = int(before.get("version", -1))
        if int(shift["version"]) != expected_version or shift[
            "employee_id"
        ] != before.get("employee_id"):
            raise _ApplyError(
                "data_changed", "排班数据已变更（版本或当前员工不同），请重新生成提案"
            )
        if shift["employee_id"] == employee_id:
            raise _ApplyError("data_changed", "排班当前已是目标员工，无需调整")
        emp = conn.execute(
            "SELECT employee_id, name,store_id, status FROM employees "
            "WHERE employee_id = ? ",
            (employee_id,),
        ).fetchone()
        if emp is None or emp["status"] != "active":
            raise _ApplyError("data_changed", "目标员工不存在或已离职，提案失效")
        if emp["store_id"] != shift["store_id"]:
            raise _ApplyError("data_changed", "目标员工不属于该门店，提案失效")
        cur = conn.execute(
            "UPDATE shifts SET employee_id = ?, version = version + 1 "
            "WHERE shift_id = ? AND version = ? ",
            (employee_id, shift_id, expected_version),
        )
        if cur.rowcount != 1:
            raise _ApplyError(
                "data_changed", "排班数据已被其他操作修改，请重新生成提案"
            )
        after = {
            **before,
            "employee_id": employee_id,
            "employee_name": emp["name"],
            "version": expected_version + 1,
        }
        return {"after": after}

    if action_type in ("inventory_adjust", "material_adjust"):
        delta = params.get("delta")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0:
            raise _ApplyError("invalid_params", "delta 必须是非零整数")
        if action_type == "inventory_adjust":
            record_id = str(params.get("inventory_id") or "")
            table, key, label = "inventory", "inventory_id", "库存"
        else:
            record_id = str(params.get("material_id") or "")
            table, key, label = "materials", "material_id", "物料"
        row = conn.execute(
            f"SELECT * FROM {table} WHERE {key} = ? ", (record_id,)
        ).fetchone()
        if row is None:
            raise _ApplyError("data_changed", f"{label}记录已不存在，提案失效")
        expected_qty = before.get("quantity")
        if expected_qty is None or int(row["quantity"]) != int(expected_qty):
            raise _ApplyError("data_changed", f"{label}数量已变更，请重新生成提案")
        new_qty = int(row["quantity"]) + delta
        if new_qty < 0:
            raise _ApplyError("invalid_state", f"调整后{label}不能为负，提案失效")
        cur = conn.execute(
            f"UPDATE {table} SET quantity = ?, updated_at = ? "
            f"WHERE {key} = ? AND quantity = ? ",
            (new_qty, now, record_id, int(expected_qty)),
        )
        if cur.rowcount != 1:
            raise _ApplyError(
                "data_changed", f"{label}数量已被其他操作修改，请重新生成提案"
            )
        return {"after": {**before, "quantity": new_qty}}

    raise _ApplyError("invalid_params", f"不支持的 action_type: {action_type}")


def _deliver_approved_action(action: dict[str, Any]) -> None:
    """审批事务已提交后生成交付记录；交付失败不影响审批结果。"""
    try:
        from app.integrations.delivery_service import deliver_action

        deliver_action(action, request_id=str(action.get("request_id") or ""))
    except Exception:  # noqa: BLE001 —— 交付失败只影响交付状态
        return


def approve_action(action_id: str, caller: CallerContext) -> dict[str, Any]:
    """批准提案：复验 → 乐观锁写业务表 → 提案 applied → 审计。幂等。"""
    if caller.role != "admin":
        return _fail("forbidden", "只有管理员可以审批提案")
    now = _now()
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE action_id = ? ", (action_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return _fail("not_found", "提案不存在")
        status = row["status"]
        if status in ("approved", "applied"):
            conn.rollback()
            return {
                "ok": True,
                "already_decided": True,
                "action_id": action_id,
                "status": status,
                "result": _loads(row["result_json"], {}) or {},
                "message": "该提案已批准并生效，未重复写库",
            }
        if status == "rejected":
            conn.rollback()
            return _fail("rejected", "提案已被拒绝，不能批准")
        if status == "failed":
            conn.rollback()
            return _fail(
                "failed",
                "提案复验失败已失效，请重新生成提案",
                result=_loads(row["result_json"], {}) or {},
            )
        if status == "expired" or (status == "pending" and row["expires_at"] <= now):
            if status == "pending":
                conn.execute(
                    "UPDATE pending_actions SET status = 'expired', decided_at = ? "
                    "WHERE action_id = ? AND status = 'pending' ",
                    (now, action_id),
                )
                _audit(
                    conn,
                    caller.user_id,
                    "action_expired",
                    action_id,
                    {"action_type": row["action_type"]},
                    now,
                )
                conn.commit()
            else:
                conn.rollback()
            return _fail("expired", "提案已过期，请重新生成提案")
        if status != "pending":
            conn.rollback()
            return _fail("invalid_status", f"当前状态 {status} 不能批准")

        params = _loads(row["params_json"], {})
        before = _loads(row["before_json"], {})
        try:
            outcome = _apply_action(conn, row["action_type"], params, before, now)
        except _ApplyError as exc:
            detail = {"error": exc.message, "code": exc.code}
            conn.execute(
                "UPDATE pending_actions SET status = 'failed', decided_by = ?, "
                "decided_at = ?, result_json = ? "
                "WHERE action_id = ? AND status = 'pending' ",
                (
                    caller.user_id,
                    now,
                    json.dumps(detail, ensure_ascii=False),
                    action_id,
                ),
            )
            _audit(
                conn,
                caller.user_id,
                "action_failed",
                action_id,
                {"action_type": row["action_type"], **detail},
                now,
            )
            conn.commit()
            return _fail(exc.code, exc.message, status="failed")

        result = {
            "action_type": row["action_type"],
            "params": params,
            "before": before,
            "after": outcome["after"],
            "applied_at": now,
        }
        conn.execute(
            "UPDATE pending_actions SET status = 'applied', decided_by = ?, "
            "decided_at = ?, applied_at = ?, result_json = ? "
            "WHERE action_id = ? AND status = 'pending' ",
            (
                caller.user_id,
                now,
                now,
                json.dumps(result, ensure_ascii=False),
                action_id,
            ),
        )
        _audit(conn, caller.user_id, "action_approved", action_id, result, now)
        conn.commit()
        _deliver_approved_action(
            {
                "action_id": action_id,
                "action_type": row["action_type"],
                "params": params,
                "before": before,
                "after": outcome["after"],
                "summary": row["summary"],
                "reason": row["reason"] or "",
                "applied_at": now,
                "request_id": caller.request_id,
            }
        )
        return {
            "ok": True,
            "already_decided": False,
            "action_id": action_id,
            "status": "applied",
            "result": result,
            "message": "已批准并生效",
        }
    except sqlite3.Error:
        conn.rollback()
        return _fail("db_error", "审批执行失败，请稍后重试")
    finally:
        conn.close()


def reject_action(
    action_id: str, caller: CallerContext, reason: str = ""
) -> dict[str, Any]:
    """拒绝提案：只记录状态与审计，不改业务数据。幂等。"""
    if caller.role != "admin":
        return _fail("forbidden", "只有管理员可以审批提案")
    now = _now()
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE action_id = ? ", (action_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return _fail("not_found", "提案不存在")
        status = row["status"]
        if status in ("approved", "applied"):
            conn.rollback()
            return _fail("already_applied", "提案已批准并生效，不能拒绝")
        if status == "rejected":
            conn.rollback()
            return {
                "ok": True,
                "already_decided": True,
                "action_id": action_id,
                "status": "rejected",
                "message": "提案已被拒绝，未重复操作",
            }
        if status == "expired" or (status == "pending" and row["expires_at"] <= now):
            if status == "pending":
                conn.execute(
                    "UPDATE pending_actions SET status = 'expired', decided_at = ? "
                    "WHERE action_id = ? AND status = 'pending' ",
                    (now, action_id),
                )
                _audit(
                    conn,
                    caller.user_id,
                    "action_expired",
                    action_id,
                    {"action_type": row["action_type"]},
                    now,
                )
                conn.commit()
            else:
                conn.rollback()
            return _fail("expired", "提案已过期")
        if status != "pending":
            conn.rollback()
            return _fail("invalid_status", f"当前状态 {status} 不能拒绝")

        detail = {
            "action_type": row["action_type"],
            "reject_reason": (reason or "").strip()[:500],
        }
        conn.execute(
            "UPDATE pending_actions SET status = 'rejected', decided_by = ?, "
            "decided_at = ?, result_json = ? "
            "WHERE action_id = ? AND status = 'pending' ",
            (
                caller.user_id,
                now,
                json.dumps(detail, ensure_ascii=False),
                action_id,
            ),
        )
        _audit(conn, caller.user_id, "action_rejected", action_id, detail, now)
        conn.commit()
        return {
            "ok": True,
            "already_decided": False,
            "action_id": action_id,
            "status": "rejected",
            "message": "已拒绝，业务数据未变更",
        }
    except sqlite3.Error:
        conn.rollback()
        return _fail("db_error", "拒绝操作失败，请稍后重试")
    finally:
        conn.close()


def _expire_stale() -> None:
    """把已过期的 pending 提案置为 expired 并写审计。"""
    now = _now()
    try:
        with closing(get_connection()) as conn:
            rows = conn.execute(
                "SELECT action_id, action_type FROM pending_actions "
                "WHERE status = 'pending' AND expires_at <= ? ",
                (now,),
            ).fetchall()
            if not rows:
                return
            for row in rows:
                conn.execute(
                    "UPDATE pending_actions SET status = 'expired', decided_at = ? "
                    "WHERE action_id = ? AND status = 'pending' ",
                    (now, row["action_id"]),
                )
                _audit(
                    conn,
                    None,
                    "action_expired",
                    row["action_id"],
                    {"action_type": row["action_type"]},
                    now,
                )
            conn.commit()
    except sqlite3.Error:
        return


def list_actions(
    *, status: str = "", limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    """提案列表（顺带把过期 pending 标记为 expired）；可按状态过滤。"""
    _expire_stale()
    where = "1 = 1"
    params: list[Any] = []
    if status:
        where = "status = ?"
        params.append(status)
    size = max(1, min(int(limit), MAX_LIST_LIMIT))
    start = max(0, int(offset))
    with closing(get_connection(readonly=True)) as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM pending_actions WHERE {where}",
                tuple(params),
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"SELECT * FROM pending_actions WHERE {where} "
            "ORDER BY created_at DESC, action_id DESC LIMIT ? OFFSET ? ",
            (*params, size, start),
        ).fetchall()
    return {
        "total": total,
        "limit": size,
        "offset": start,
        "items": [_row_to_action(r) for r in rows],
    }


def get_action(action_id: str) -> dict[str, Any] | None:
    with closing(get_connection(readonly=True)) as conn:
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE action_id = ? ", (action_id,)
        ).fetchone()
    return _row_to_action(row) if row is not None else None


def list_action_audits(action_id: str) -> list[dict[str, Any]]:
    """某提案的全部审计记录（时间正序）。"""
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT audit_id, actor_user_id, action, detail_json, created_at "
            "FROM audit_logs WHERE target_type = 'pending_action' AND target_id = ? "
            "ORDER BY audit_id ",
            (action_id,),
        ).fetchall()
    return [
        {
            "audit_id": r["audit_id"],
            "actor_user_id": r["actor_user_id"],
            "action": r["action"],
            "detail": _loads(r["detail_json"], {}),
            "created_at": r["created_at"],
        }
        for r in rows
    ]

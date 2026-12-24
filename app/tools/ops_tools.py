"""
后勤数据工具（数据后勤 Agent 专用）：员工/排班/库存/物料只读查询 + 变更提案 propose_action。
- 只读工具全部使用参数化固定 SQL，不拼接用户输入
- propose_action 只写 pending_actions 提案，绝不修改 shifts / inventory / materials 等业务表
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any

from app.db import get_connection
from app.deps import CallerContext
from app.observability import mask_phone

MAX_ROWS = 200
PROPOSAL_TTL_MINUTES = 15

SHIFT_TYPES = ("早班", "中班", "晚班")
POSITIONS = ("店长", "店员", "理货", "兼职")
MATERIAL_CATEGORIES = ("包装", "清洁", "耗材")
ACTION_TYPES = ("shift_assign", "inventory_adjust", "material_adjust")


def _limit(value: Any, default: int = 50) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, MAX_ROWS))


def _query(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    conn = get_connection(readonly=True)
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def query_employees(
    store_id: str = "",
    position: str = "",
    status: str = "active",
    limit: int = 50,
) -> dict[str, Any]:
    """按门店/岗位/在职状态查询员工（手机号打码返回）。"""
    where = ["1 = 1"]
    params: list[Any] = []
    if store_id:
        where.append("e.store_id = ?")
        params.append(store_id)
    if position:
        if position not in POSITIONS:
            return {"ok": False, "error": f"岗位只能是: {'/'.join(POSITIONS)}"}
        where.append("e.position = ?")
        params.append(position)
    if status:
        if status not in ("active", "resigned"):
            return {"ok": False, "error": "状态只能是 active 或 resigned"}
        where.append("e.status = ?")
        params.append(status)
    params.append(_limit(limit))
    sql = (
        "SELECT e.employee_id, e.name, e.store_id, s.store_name, e.position, e.phone, "
        "e.hired_at, e.status FROM employees e "
        "JOIN stores s ON s.store_id = e.store_id "
        f"WHERE {' AND '.join(where)} ORDER BY e.employee_id LIMIT ?"
    )
    rows = _query(sql, tuple(params))
    for row in rows:
        row["phone"] = mask_phone(row["phone"])
    return {"ok": True, "rows": rows, "row_count": len(rows)}


def query_shifts(
    store_id: str = "",
    work_date: str = "",
    employee_id: str = "",
    shift_type: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """按门店/日期/员工/班次查询排班（带员工姓名、门店名称）。"""
    where = ["1 = 1"]
    params: list[Any] = []
    if store_id:
        where.append("sh.store_id = ?")
        params.append(store_id)
    if work_date:
        where.append("sh.work_date = ?")
        params.append(work_date)
    if employee_id:
        where.append("sh.employee_id = ?")
        params.append(employee_id)
    if shift_type:
        if shift_type not in SHIFT_TYPES:
            return {"ok": False, "error": f"班次只能是: {'/'.join(SHIFT_TYPES)}"}
        where.append("sh.shift_type = ?")
        params.append(shift_type)
    params.append(_limit(limit))
    sql = (
        "SELECT sh.shift_id, sh.store_id, s.store_name, sh.employee_id, "
        "e.name AS employee_name, sh.work_date, sh.shift_type, sh.start_time, "
        "sh.end_time, sh.version FROM shifts sh "
        "JOIN employees e ON e.employee_id = sh.employee_id "
        "JOIN stores s ON s.store_id = sh.store_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY sh.work_date, sh.store_id, sh.shift_type LIMIT ?"
    )
    rows = _query(sql, tuple(params))
    return {"ok": True, "rows": rows, "row_count": len(rows)}


def query_inventory(
    store_id: str = "",
    product_id: str = "",
    low_stock: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """按门店/商品/是否低于安全库存查询门店库存。"""
    where = ["1 = 1"]
    params: list[Any] = []
    if store_id:
        where.append("i.store_id = ?")
        params.append(store_id)
    if product_id:
        where.append("i.product_id = ?")
        params.append(product_id)
    if low_stock:
        where.append("i.quantity < i.safety_stock")
    params.append(_limit(limit))
    sql = (
        "SELECT i.inventory_id, i.store_id, s.store_name, i.product_id, "
        "p.product_name, p.category, i.quantity, i.safety_stock, i.updated_at "
        "FROM inventory i "
        "JOIN products p ON p.product_id = i.product_id "
        "JOIN stores s ON s.store_id = i.store_id "
        f"WHERE {' AND '.join(where)} ORDER BY i.store_id, i.product_id LIMIT ?"
    )
    rows = _query(sql, tuple(params))
    return {"ok": True, "rows": rows, "row_count": len(rows)}


def query_materials(
    store_id: str = "",
    category: str = "",
    low_stock: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """按门店/分类/是否低于安全库存查询门店物料。"""
    where = ["1 = 1"]
    params: list[Any] = []
    if store_id:
        where.append("m.store_id = ?")
        params.append(store_id)
    if category:
        if category not in MATERIAL_CATEGORIES:
            return {
                "ok": False,
                "error": f"物料分类只能是: {'/'.join(MATERIAL_CATEGORIES)}",
            }
        where.append("m.category = ?")
        params.append(category)
    if low_stock:
        where.append("m.quantity < m.safety_stock")
    params.append(_limit(limit))
    sql = (
        "SELECT m.material_id, m.store_id, s.store_name, m.name, m.category, "
        "m.unit, m.quantity, m.safety_stock, m.updated_at FROM materials m "
        "JOIN stores s ON s.store_id = m.store_id "
        f"WHERE {' AND '.join(where)} ORDER BY m.store_id, m.material_id LIMIT ?"
    )
    rows = _query(sql, tuple(params))
    return {"ok": True, "rows": rows, "row_count": len(rows)}


def _canonical_params(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _build_proposal(
    action_type: str, params: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """校验提案参数并生成 (clean_params, {before, after}, summary)；只读业务表，不写库。"""
    conn = get_connection(readonly=True)
    try:
        if action_type == "shift_assign":
            shift_id = str(params.get("shift_id") or "")
            employee_id = str(params.get("employee_id") or "")
            if not shift_id or not employee_id:
                raise ValueError("shift_assign 需要 shift_id 和 employee_id")
            shift = conn.execute(
                "SELECT * FROM shifts WHERE shift_id = ?", (shift_id,)
            ).fetchone()
            if shift is None:
                raise ValueError(f"未找到排班: {shift_id}")
            employee = conn.execute(
                "SELECT employee_id, name, store_id, status FROM employees WHERE employee_id = ?",
                (employee_id,),
            ).fetchone()
            if employee is None:
                raise ValueError(f"未找到员工: {employee_id}")
            if employee["status"] != "active":
                raise ValueError(f"员工 {employee_id} 已离职，不能排班")
            if employee["store_id"] != shift["store_id"]:
                raise ValueError(f"员工 {employee_id} 不属于门店 {shift['store_id']}")
            if shift["employee_id"] == employee_id:
                raise ValueError("该排班已经是此员工，无需调整")
            old = conn.execute(
                "SELECT name FROM employees WHERE employee_id = ?",
                (shift["employee_id"],),
            ).fetchone()
            old_name = old["name"] if old else shift["employee_id"]
            clean = {"shift_id": shift_id, "employee_id": employee_id}
            before = {
                "shift_id": shift["shift_id"],
                "store_id": shift["store_id"],
                "work_date": shift["work_date"],
                "shift_type": shift["shift_type"],
                "employee_id": shift["employee_id"],
                "employee_name": old_name,
                "version": shift["version"],
            }
            after = {
                **before,
                "employee_id": employee_id,
                "employee_name": employee["name"],
            }
            summary = (
                f"将排班 {shift_id}（{shift['work_date']} {shift['shift_type']}，"
                f"门店 {shift['store_id']}）由 {old_name}({shift['employee_id']}) "
                f"调整为 {employee['name']}({employee_id})"
            )
            return clean, {"before": before, "after": after}, summary

        if action_type in ("inventory_adjust", "material_adjust"):
            delta = params.get("delta")
            if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0:
                raise ValueError("delta 必须是非零整数（正数增加，负数减少）")
            sign = f"+{delta}" if delta > 0 else str(delta)

            if action_type == "inventory_adjust":
                record_id = str(params.get("inventory_id") or "")
                if not record_id:
                    raise ValueError("inventory_adjust 需要 inventory_id 和 delta")
                row = conn.execute(
                    "SELECT * FROM inventory WHERE inventory_id = ?", (record_id,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"未找到库存记录: {record_id}")
                new_qty = row["quantity"] + delta
                if new_qty < 0:
                    raise ValueError(
                        f"调整后库存不能为负（当前 {row['quantity']}，调整 {delta}）"
                    )
                clean = {"inventory_id": record_id, "delta": delta}
                before = {
                    "inventory_id": row["inventory_id"],
                    "store_id": row["store_id"],
                    "product_id": row["product_id"],
                    "quantity": row["quantity"],
                }
                after = {**before, "quantity": new_qty}
                summary = (
                    f"将门店 {row['store_id']} 商品 {row['product_id']} 库存"
                    f"由 {row['quantity']} 调整为 {new_qty}（{sign}）"
                )
                return clean, {"before": before, "after": after}, summary

            record_id = str(params.get("material_id") or "")
            if not record_id:
                raise ValueError("material_adjust 需要 material_id 和 delta")
            row = conn.execute(
                "SELECT * FROM materials WHERE material_id = ?", (record_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"未找到物料记录: {record_id}")
            new_qty = row["quantity"] + delta
            if new_qty < 0:
                raise ValueError(
                    f"调整后数量不能为负（当前 {row['quantity']}，调整 {delta}）"
                )
            clean = {"material_id": record_id, "delta": delta}
            before = {
                "material_id": row["material_id"],
                "store_id": row["store_id"],
                "name": row["name"],
                "unit": row["unit"],
                "quantity": row["quantity"],
            }
            after = {**before, "quantity": new_qty}
            summary = (
                f"将门店 {row['store_id']} 物料「{row['name']}」数量"
                f"由 {row['quantity']} 调整为 {new_qty}（{sign}）"
            )
            return clean, {"before": before, "after": after}, summary

        raise ValueError(
            f"不支持的 action_type: {action_type}（仅支持 {'/'.join(ACTION_TYPES)}）"
        )
    finally:
        conn.close()


def propose_action(
    action_type: str,
    params: dict[str, Any] | None,
    reason: str,
    caller: CallerContext,
    session_id: str | None = None,
) -> dict[str, Any]:
    """生成待审批变更提案：只写 pending_actions(status=pending)，不改任何业务表。"""
    if caller.role != "admin":
        return {"ok": False, "error": "当前身份无法提交变更提案"}
    if action_type not in ACTION_TYPES:
        return {
            "ok": False,
            "error": f"不支持的 action_type: {action_type}（仅支持 {'/'.join(ACTION_TYPES)}）",
        }
    if not isinstance(params, dict) or not params:
        return {"ok": False, "error": "params 必须是非空对象"}
    reason_text = (reason or "").strip()
    if not reason_text:
        return {"ok": False, "error": "请填写提案理由 reason"}
    if len(reason_text) > 500:
        return {"ok": False, "error": "reason 过长（最多 500 字）"}

    try:
        clean_params, snapshot, summary = _build_proposal(action_type, params)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except sqlite3.Error:
        return {"ok": False, "error": "读取业务数据失败，请稍后重试"}

    params_json = _canonical_params(clean_params)
    now = datetime.now()
    now_text = now.strftime("%Y-%m-%dT%H:%M:%S")
    expires_text = (now + timedelta(minutes=PROPOSAL_TTL_MINUTES)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )

    conn = get_connection()
    try:
        # 同一会话内相同提案的 pending 记录直接复用，避免重复建单
        existing = None
        if session_id:
            existing = conn.execute(
                "SELECT action_id, expires_at FROM pending_actions "
                "WHERE session_id = ? AND action_type = ? AND params_json = ? "
                "AND status = 'pending' AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                (session_id, action_type, params_json, now_text),
            ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "action_id": existing["action_id"],
                "action_type": action_type,
                "summary": summary,
                "status": "pending",
                "expires_at": existing["expires_at"],
                "reused": True,
                "message": "同一会话已有相同待审批提案，已复用，需管理员审批通过后生效",
            }

        action_id = f"ACT-{uuid.uuid4().hex[:10].upper()}"
        idempotency_key = f"{action_id}:{uuid.uuid4().hex[:8]}"
        conn.execute(
            "INSERT INTO pending_actions (action_id, request_id, session_id, proposer_agent, "
            "action_type, params_json, before_json, after_json, summary, reason, status, "
            "idempotency_key, created_by, created_at, expires_at) "
            "VALUES (?, ?, ?, 'data_ops', ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (
                action_id,
                caller.request_id,
                session_id,
                action_type,
                params_json,
                json.dumps(snapshot["before"], ensure_ascii=False),
                json.dumps(snapshot["after"], ensure_ascii=False),
                summary,
                reason_text,
                idempotency_key,
                caller.user_id,
                now_text,
                expires_text,
            ),
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        return {"ok": False, "error": "保存提案失败，请稍后重试"}
    finally:
        conn.close()

    return {
        "ok": True,
        "action_id": action_id,
        "action_type": action_type,
        "summary": summary,
        "before": snapshot["before"],
        "after": snapshot["after"],
        "status": "pending",
        "expires_at": expires_text,
        "reused": False,
        "message": "提案已生成，需管理员审批通过后才会生效，业务数据尚未修改",
    }

"""
客服 Agent 工具：KB 检索、商品/订单/物流查询、差价计算、转人工工单。

安全边界：
- 所有工具接收 CallerContext；用户/客户 id 只从 caller 取，绝不从模型参数取
- 订单/物流/差价查询必须带 customer_id = caller.customer_id，查不到统一返回「未找到该订单」
- 差价由工具基于数据库权威售价计算，不信任模型或用户报的价
- 转人工写 escalations 表；同一会话已有 pending/processing 工单则复用
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any

from app.db import get_connection
from app.deps import CallerContext
from app.rag.service import search_knowledge

ORDER_STATUS_LABELS = {
    "pending_payment": "待支付",
    "paid": "已支付",
    "shipped": "已发货",
    "delivered": "已签收",
    "completed": "已完成",
    "cancelled": "已取消",
    "refund_pending": "退款处理中",
    "refunded": "已退款",
}

# 价保仅适用于这些状态的订单（见 knowledge/ customer/价格保护与差价补偿规则.md）
PRICE_ELIGIBLE_STATUSES = ("paid", "shipped", "delivered", "completed")
PRICE_PROTECTION_DAYS = 7

# 暴露给 LLM 的工具声明（OpenAI function calling 格式）
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_kb",
            "description": (
                "检索青禾便利知识库（公司/门店/FAQ/会员/配送/退换货/退款/价保等政策），"
                "返回带 citation 的知识片段。回答政策、规则、FAQ 类问题前必须先调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索问题或关键词"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_products",
            "description": "查询在售商品列表，可按品类或关键词筛选，返回商品编号、名称、品类、当前售价、规格。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "品类名，如饮料/零食/鲜食/乳品/烘焙",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "商品名称或品类关键词",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_orders",
            "description": "查询当前登录用户本人的最近订单列表（最多 20 条）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数，默认 10"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_detail",
            "description": "按订单号查询当前用户本人的订单详情与商品明细；只能查自己的订单。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_no": {
                        "type": "string",
                        "description": "订单号，如 QH2026112704664",
                    },
                },
                "required": ["order_no"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_logistics",
            "description": "按订单号查询当前用户本人订单的物流承运商、 运单号与物流轨迹。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_no": {"type": "string", "description": "订单号"},
                },
                "required": ["order_no"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calc_price_difference",
            "description": (
                "计算当前用户本人订单的价保差价：工具会校验订单归属、状态、7 天价保期、是否已有差价工单，"
                "并按数据库当前官方售价计算差额（不信任任何外部报价）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_no": {"type": "string", "description": "订单号"},
                    "product_id": {
                        "type": "string",
                        "description": "可选，商品编号； 不填则计算整单所有未退款商品",
                    },
                },
                "required": ["order_no"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_escalation",
            "description": (
                "创建转人工工单。适用于：用户明确要求人工、投诉、问题超出标准政策、退款/差价需人工审核、"
                "反复咨询未解决。同一会话已有未关闭工单会复用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "问题摘要（200字以内）",
                    },
                    "reason": {
                        "type": "string",
                        "description": "转人工原因（100字以内）",
                    },
                },
                "required": ["summary"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _yuan(cents: int) -> str:
    """分 → 元字符串（两位小数）。"""
    return f"{cents / 100:.2f}"


def _clean_text(value: Any, max_len: int = 200) -> str:
    """把模型传来的值清洗成短字符串；非字符串一律当空。"""
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


def _parse_args(arguments: str | dict) -> dict | None:
    """解析工具参数：必须是 JSON 对象，否则返回 None。"""
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _require_customer(caller: CallerContext) -> tuple[str | None, dict | None]:
    """C 端订单类工具只允许 customer 角色调用，且必须有 customer_id。"""
    if caller.role != "customer" or not caller.customer_id:
        return None, {"ok": False, "error": "当前身份无法查询订单"}
    return caller.customer_id, None


def _find_owned_order(conn: sqlite3.Connection, caller: CallerContext, order_no: Any):
    """按订单号查当前用户的订单；查不到统一返回未找到（不暴露他人订单是否存在）。"""
    customer_id, err = _require_customer(caller)
    if err is not None:
        return None, err

    order_no = _clean_text(order_no, 40)
    if not order_no:
        return None, {"ok": False, "error": "缺少订单号"}

    order = conn.execute(
        "SELECT order_id, order_no, status, total_amount_cents, discount_cents, channel, store_id, "
        "created_at, paid_at, completed_at "
        "FROM orders WHERE order_no = ? AND customer_id = ? ",
        (order_no, customer_id),
    ).fetchone()
    if order is None:
        return None, {"ok": False, "error": "未找到该订单，请确认订单号是否为本人订单"}
    return order, None


# ---------------------------------------------------------------------------
# 各工具实现（都返回可直接 JSON 序列化的 dict，交给 agent 回填给模型）
# ---------------------------------------------------------------------------


def _tool_search_kb(caller: CallerContext, args: dict) -> dict:
    query = _clean_text(args.get("query"), 200)
    if not query:
        return {"ok": False, "error": "缺少检索关键词"}

    # 知识库范围由身份决定，不由模型参数决定
    scope = "customer" if caller.role == "customer" else "admin"
    result = search_knowledge(query, scope=scope, top_k=4)
    hits = [
        {
            "citation": h["citation"],
            "source": h["source"],
            "heading": h["heading"],
            "text": h["text"],
        }
        for h in result.hits
    ]
    out: dict[str, Any] = {"ok": True, "hits": hits}
    if result.degraded:
        out["degraded"] = True
        out["degraded_reason"] = result.degraded_reason
    return out


def _tool_list_products(caller: CallerContext, args: dict) -> dict:
    category = _clean_text(args.get("category"), 30)
    keyword = _clean_text(args.get("keyword"), 30)

    sql = [
        (
            "SELECT product_id, product_name, category, list_price_cents, spec "
            "FROM products WHERE status = 'on_sale'"
        )
    ]
    params: list[Any] = []
    if category:
        sql.append("AND category = ?")
        params.append(category)
    if keyword:
        sql.append("AND (product_name LIKE ? OR category LIKE ? OR spec LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like])
    sql.append("ORDER BY category, product_id LIMIT 20")

    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(" ".join(sql), params).fetchall()

    products = [
        {
            "product_id": r["product_id"],
            "product_name": r["product_name"],
            "category": r["category"],
            "price_yuan": _yuan(r["list_price_cents"]),
            "spec": r["spec"],
        }
        for r in rows
    ]
    return {"ok": True, "count": len(products), "products": products}


def _tool_get_my_orders(caller: CallerContext, args: dict) -> dict:
    customer_id, err = _require_customer(caller)
    if err is not None:
        return err

    try:
        limit = int(args.get("limit", 10))
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 20))

    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT order_no, status, total_amount_cents, channel, created_at "
            "FROM orders WHERE customer_id = ? ORDER BY created_at DESC LIMIT ? ",
            (customer_id, limit),
        ).fetchall()

    orders = [
        {
            "order_no": r["order_no"],
            "status": r["status"],
            "status_label": ORDER_STATUS_LABELS.get(r["status"], r["status"]),
            "total_yuan": _yuan(r["total_amount_cents"]),
            "channel": r["channel"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]
    return {"ok": True, "count": len(orders), "orders": orders}


def _tool_get_order_detail(caller: CallerContext, args: dict) -> dict:
    with closing(get_connection(readonly=True)) as conn:
        order, err = _find_owned_order(conn, caller, args.get("order_no", ""))
        if err is not None:
            return err

        items = conn.execute(
            "SELECT oi.product_id, p.product_name, oi.quantity, oi.unit_price_cents, "
            "oi.amount_cents, oi.refunded, oi.refund_amount_cents "
            "FROM order_items oi JOIN products p ON p.product_id = oi.product_id "
            "WHERE oi.order_id = ? ORDER BY oi.item_id ",
            (order["order_id"],),
        ).fetchall()

    return {
        "ok": True,
        "order": {
            "order_no": order["order_no"],
            "status": order["status"],
            "status_label": ORDER_STATUS_LABELS.get(order["status"], order["status"]),
            "total_yuan": _yuan(order["total_amount_cents"]),
            "discount_yuan": _yuan(order["discount_cents"]),
            "channel": order["channel"],
            "created_at": order["created_at"],
            "paid_at": order["paid_at"],
            "completed_at": order["completed_at"],
        },
        "items": [
            {
                "product_id": i["product_id"],
                "product_name": i["product_name"],
                "quantity": i["quantity"],
                "unit_price_yuan": _yuan(i["unit_price_cents"]),
                "amount_yuan": _yuan(i["amount_cents"]),
                "refunded": bool(i["refunded"]),
                "refund_amount_yuan": _yuan(i["refund_amount_cents"]),
            }
            for i in items
        ],
    }


def _tool_get_logistics(caller: CallerContext, args: dict) -> dict:
    with closing(get_connection(readonly=True)) as conn:
        order, err = _find_owned_order(conn, caller, args.get("order_no", ""))
        if err is not None:
            return err

        ship = conn.execute(
            "SELECT shipment_id, carrier, tracking_no, status, shipped_at, delivered_at "
            "FROM shipments WHERE order_id = ? ",
            (order["order_id"],),
        ).fetchone()
        if ship is None:
            return {"ok": False, "error": "该订单暂无物流信息"}

        rows = conn.execute(
            "SELECT event_time, location, description FROM shipment_events "
            "WHERE shipment_id = ? ORDER BY event_time DESC LIMIT 10 ",
            (ship["shipment_id"],),
        ).fetchall()

    events = [
        {
            "time": r["event_time"],
            "location": r["location"],
            "description": r["description"],
        }
        for r in reversed(rows)  # 按时间正序展示轨迹
    ]
    return {
        "ok": True,
        "carrier": ship["carrier"],
        "tracking_no": ship["tracking_no"],
        "status": ship["status"],
        "shipped_at": ship["shipped_at"],
        "delivered_at": ship["delivered_at"],
        "events": events,
    }


def _business_now(conn: sqlite3.Connection) -> datetime:
    """业务时钟：取库内最新业务时间。
    演示库是冻结在 2026-11-30 的快照；若直接用真实系统时间，所有订单都会超出 7 天价保期。
    """
    row = conn.execute(
        "SELECT MAX(ts) FROM ("
        "SELECT MAX(created_at) AS ts FROM orders "
        "UNION ALL SELECT MAX(paid_at) FROM orders "
        "UNION ALL SELECT MAX(completed_at) FROM orders "
        "UNION ALL SELECT MAX(delivered_at) FROM shipments "
        "UNION ALL SELECT MAX(event_time) FROM shipment_events)"
    ).fetchone()
    raw = row[0] if row else None
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass
    return datetime.now()


def _tool_calc_price_difference(caller: CallerContext, args: dict) -> dict:
    product_id = _clean_text(args.get("product_id"), 20) or None

    with closing(get_connection(readonly=True)) as conn:
        order, err = _find_owned_order(conn, caller, args.get("order_no", ""))
        if err is not None:
            return err

        order_id = order["order_id"]
        order_no = order["order_no"]
        status = order["status"]

        # 1) 订单状态必须符合价保范围
        if status not in PRICE_ELIGIBLE_STATUSES:
            label = ORDER_STATUS_LABELS.get(status, status)
            return {
                "ok": True,
                "eligible": False,
                "order_no": order_no,
                "reason": f"订单状态为「{label}」，仅已支付/已发货/已签收/已完成订单可申请价保",
            }

        # 2) 价保起算时间：完成用 completed_at；已签收用 delivered_at；其余用 paid_at
        ref_raw = order["paid_at"]
        if status == "completed" and order["completed_at"]:
            ref_raw = order["completed_at"]
        elif status == "delivered":
            ship = conn.execute(
                "SELECT delivered_at FROM shipments WHERE order_id = ? ", (order_id,)
            ).fetchone()
            if ship and ship["delivered_at"]:
                ref_raw = ship["delivered_at"]
        if not ref_raw:
            return {
                "ok": True,
                "eligible": False,
                "order_no": order_no,
                "reason": "缺少支付/签收时间，无法判断价保期",
            }

        ref_time = datetime.fromisoformat(ref_raw)
        now = _business_now(conn)
        if now - ref_time > timedelta(days=PRICE_PROTECTION_DAYS):
            days = round((now - ref_time).total_seconds() / 86400, 1)
            return {
                "ok": True,
                "eligible": False,
                "order_no": order_no,
                "reason": f"已超过 {PRICE_PROTECTION_DAYS} 天价保期（距今约 {days} 天）",
                "reference_time": ref_raw,
            }

        # 3) 同一订单已有差价补偿工单则不重复受理
        existing = conn.execute(
            "SELECT ticket_id, status FROM after_sales_tickets "
            "WHERE order_id = ? AND type = 'price_diff' ",
            (order_id,),
        ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "eligible": False,
                "order_no": order_no,
                "reason": f"该订单已有差价补偿工单 {existing['ticket_id']}（状态 {existing['status']}），同一订单仅可申请一次",
                "existing_ticket_id": existing["ticket_id"],
            }

        # 4) 按数据库当前官方售价计算差额（权威数据）
        sql = (
            "SELECT oi.product_id, p.product_name, oi.quantity, oi.unit_price_cents, "
            "oi.refunded, p.list_price_cents "
            "FROM order_items oi JOIN products p ON p.product_id = oi.product_id "
            "WHERE oi.order_id = ? "
        )
        params: list[Any] = [order_id]
        if product_id:
            sql += "AND oi.product_id = ? "
            params.append(product_id)
        items = conn.execute(sql, params).fetchall()

    if not items:
        return {"ok": False, "error": "订单中未找到该商品"}

    item_details: list[dict] = []
    total_diff_cents = 0
    for item in items:
        if item["refunded"]:
            continue
        diff_cents = max(
            0, (item["unit_price_cents"] - item["list_price_cents"]) * item["quantity"]
        )
        total_diff_cents += diff_cents
        item_details.append(
            {
                "product_id": item["product_id"],
                "product_name": item["product_name"],
                "quantity": item["quantity"],
                "paid_unit_yuan": _yuan(item["unit_price_cents"]),
                "current_price_yuan": _yuan(item["list_price_cents"]),
                "diff_yuan": _yuan(diff_cents),
            }
        )

    if not item_details:
        return {
            "ok": True,
            "eligible": False,
            "order_no": order_no,
            "reason": "订单商品均已退款，无差价可退",
        }

    eligible = total_diff_cents > 0
    return {
        "ok": True,
        "eligible": eligible,
        "order_no": order_no,
        "price_protection_days": PRICE_PROTECTION_DAYS,
        "reference_time": ref_raw,
        "items": item_details,
        "total_diff_yuan": _yuan(total_diff_cents),
        "reason": "" if eligible else "当前官方售价未低于原购买实付单价，无差价可退",
    }


def _deliver_new_escalation(escalation: dict, request_id: str) -> None:
    """转人工建单成功后生成 ticket 交付记录；交付失败不影响建单。"""
    try:
        from app.integrations.delivery_service import deliver_escalation

        deliver_escalation(escalation, request_id=request_id)
    except Exception:  # noqa: BLE001 —— 交付失败只影响交付状态
        return


def _tool_create_escalation(
    caller: CallerContext, args: dict, session_id: str | None
) -> dict:
    customer_id, err = _require_customer(caller)
    if err is not None:
        return err
    if not session_id:
        return {"ok": False, "error": "缺少会话上下文，无法创建人工工单"}

    summary = _clean_text(args.get("summary"), 200)
    reason = _clean_text(args.get("reason"), 100) or "用户申请人工客服"
    if not summary:
        return {"ok": False, "error": "缺少问题摘要"}

    with closing(get_connection()) as conn:
        # 校验会话存在且属于当前用户（防止跨用户引用会话）
        sess = conn.execute(
            "SELECT session_id FROM chat_sessions WHERE session_id = ? AND user_id = ? ",
            (session_id, caller.user_id),
        ).fetchone()
        if sess is None:
            return {"ok": False, "error": "会话不存在"}

        # 同一会话已有未关闭工单 → 复用，不重复建单
        existing = conn.execute(
            "SELECT escalation_id, status FROM escalations "
            "WHERE session_id = ? AND status IN ('pending', 'processing') "
            "ORDER BY created_at DESC LIMIT 1 ",
            (session_id,),
        ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "created": False,
                "escalation_id": existing["escalation_id"],
                "status": existing["status"],
                "message": "该会话已有未关闭的人工工单，已复用不重复创建",
            }

        # 新工单用随机后缀，避开种子工单 ESC0001~ESC0040
        escalation_id = f"ESC{uuid.uuid4().hex[:8].upper()}"
        now = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO escalations (escalation_id, session_id, user_id, customer_id, "
            "question_summary, reason, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?) ",
            (
                escalation_id,
                session_id,
                caller.user_id,
                customer_id,
                summary,
                reason,
                now,
            ),
        )
        conn.commit()
    _deliver_new_escalation(
        {
            "escalation_id": escalation_id,
            "session_id": session_id,
            "customer_id": customer_id,
            "question_summary": summary,
            "reason": reason,
            "status": "pending",
            "created_at": now,
        },
        caller.request_id,
    )
    return {
        "ok": True,
        "created": True,
        "escalation_id": escalation_id,
        "status": "pending",
        "message": "已创建人工工单",
    }


# ---------------------------------------------------------------------------
# 统一执行入口
# ---------------------------------------------------------------------------

_SIMPLE_HANDLERS = {
    "search_kb": _tool_search_kb,
    "list_products": _tool_list_products,
    "get_my_orders": _tool_get_my_orders,
    "get_order_detail": _tool_get_order_detail,
    "get_logistics": _tool_get_logistics,
    "calc_price_difference": _tool_calc_price_difference,
}


def execute_tool(
    name: str,
    arguments: str | dict,
    caller: CallerContext,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """执行一个工具调用。参数非法/未知工具/ 查询异常都转成结构化错误 dict，不向上抛。"""
    args = _parse_args(arguments)
    if args is None:
        return {"ok": False, "error": "工具参数不是合法 JSON 对象"}

    try:
        if name == "create_escalation":
            return _tool_create_escalation(caller, args, session_id)
        handler = _SIMPLE_HANDLERS.get(name)
        if handler is None:
            return {"ok": False, "error": f"未知工具: {name}"}
        return handler(caller, args)
    except (sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError):
        return {"ok": False, "error": "工具执行失败，请稍后再试"}

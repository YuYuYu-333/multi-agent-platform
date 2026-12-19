"""
订单边界与差价工具测试：跨用户隔离、状态/ 价保期校验、差价由工具按库内价格算。"""

from __future__ import annotations

import json
from contextlib import closing

from app.agents.customer_service.tools import execute_tool
from app.db import get_connection
from app.deps import CallerContext

C1 = CallerContext("U003", "customer", "C00001", "曾桂", "req_test")
C2 = CallerContext("U004", "customer", "C00002", "朱霞刚", "req_test")
ADMIN = CallerContext("U001", "admin", None, "管理员01", "req_test")

C1_ORDER = "QH2026112704664"  # C00001 已完成，在 7 天价保期内
C1_DELIVERED = "QH2026103107074"  # C00001 已签收，有物流轨迹
C1_CANCELLED = "QH2026112304165"  # C00001 已取消
C1_EXPIRED = "QH2026103022140"  # C00001 已完成但超过 7 天


def _call(name: str, args: dict, caller: CallerContext) -> dict:
    return execute_tool(name, json.dumps(args, ensure_ascii=False), caller)


def _order_nos(customer_id: str) -> set[str]:
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT order_no FROM orders WHERE customer_id = ? ", (customer_id,)
        ).fetchall()
    return {r["order_no"] for r in rows}


def test_get_my_orders_only_returns_own_orders(test_settings):
    res = _call("get_my_orders", {"limit": 20}, C1)
    assert res["ok"] is True
    assert res["count"] > 0
    own = {o["order_no"] for o in res["orders"]}
    assert C1_ORDER in own
    assert own <= _order_nos("C00001")

    other = {o["order_no"] for o in _call("get_my_orders", {"limit": 20}, C2)["orders"]}
    assert other
    assert own.isdisjoint(other)


def test_customer_only_tools_reject_admin(test_settings):
    cases = [
        ("get_my_orders", {}),
        ("get_order_detail", {"order_no": C1_ORDER}),
        ("get_logistics", {"order_no": C1_ORDER}),
        ("calc_price_difference", {"order_no": C1_ORDER}),
    ]
    for name, args in cases:
        res = _call(name, args, ADMIN)
        assert res["ok"] is False
        assert "身份" in res["error"]


def test_other_users_order_returns_not_found_everywhere(test_settings):
    for name in ("get_order_detail", "get_logistics", "calc_price_difference"):
        res = _call(name, {"order_no": C1_ORDER}, C2)
        assert res["ok"] is False
        assert "未找到" in res["error"]


def test_own_order_detail_and_logistics(test_settings):
    detail = _call("get_order_detail", {"order_no": C1_ORDER}, C1)
    assert detail["ok"] is True
    assert detail["order"]["order_no"] == C1_ORDER
    assert detail["items"]

    logi = _call("get_logistics", {"order_no": C1_DELIVERED}, C1)
    assert logi["ok"] is True
    assert logi["carrier"]
    assert logi["events"]


def test_price_diff_reject_cancelled_and_expired(test_settings):
    cancelled = _call("calc_price_difference", {"order_no": C1_CANCELLED}, C1)
    assert cancelled["ok"] is True
    assert cancelled["eligible"] is False
    assert "状态" in cancelled["reason"]

    expired = _call("calc_price_difference", {"order_no": C1_EXPIRED}, C1)
    assert expired["ok"] is True
    assert expired["eligible"] is False
    assert "超过" in expired["reason"]


def test_price_diff_no_drop_when_current_price_not_lower(test_settings):
    res = _call("calc_price_difference", {"order_no": C1_ORDER}, C1)
    assert res["ok"] is True
    assert res["eligible"] is False
    assert res["total_diff_yuan"] == "0.00"
    # 业务时钟取库内最新业务时间，演示库冻结在 2026-11-30
    assert res["reference_time"] == "2026-11-30T23:59:59"
    assert len(res["items"]) == 3


def test_price_diff_positive_computed_from_db_price(test_settings):
    db_path = test_settings.db_path
    with closing(get_connection(db_path)) as conn:
        conn.execute(
            "UPDATE products SET list_price_cents = 6600 WHERE product_id = 'P163' "
        )
        conn.commit()
    try:
        res = _call(
            "calc_price_difference",
            {"order_no": C1_ORDER, "product_id": "P163"},
            C1,
        )
    finally:
        with closing(get_connection(db_path)) as conn:
            conn.execute(
                "UPDATE products SET list_price_cents = 7100 WHERE product_id = 'P163' "
            )
            conn.commit()

    assert res["ok"] is True
    assert res["eligible"] is True
    assert res["total_diff_yuan"] == "5.00"
    assert len(res["items"]) == 1
    assert res["items"][0]["product_id"] == "P163"
    assert res["items"][0]["diff_yuan"] == "5.00"


def test_price_diff_rejects_when_ticket_already_exists(test_settings):
    db_path = test_settings.db_path
    ticket_id = "TESTPD0001"
    with closing(get_connection(db_path)) as conn:
        conn.execute(
            "INSERT INTO after_sales_tickets "
            "(ticket_id, order_id, customer_id, type, reason, status, created_at) "
            "VALUES (?, 'O004664', 'C00001', 'price_diff', '测试', 'processing', '2026-11-30T10:00:00') ",
            (ticket_id,),
        )
        conn.commit()
    try:
        res = _call("calc_price_difference", {"order_no": C1_ORDER}, C1)
    finally:
        with closing(get_connection(db_path)) as conn:
            conn.execute(
                "DELETE FROM after_sales_tickets WHERE ticket_id = ? ", (ticket_id,)
            )
            conn.commit()

    assert res["ok"] is True
    assert res["eligible"] is False
    assert res["existing_ticket_id"] == ticket_id
    assert "已有差价补偿工单" in res["reason"]

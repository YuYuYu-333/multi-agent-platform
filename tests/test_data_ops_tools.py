"""
数据后勤工具测试：后勤只读查询、SQL 预览截断、客服内部只读、propose_action 校验与复用。"""

from __future__ import annotations

from contextlib import closing

import pytest

from app.agents.data_ops.tools import execute_tool
from app.db import get_connection
from app.deps import CallerContext


def _admin() -> CallerContext:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT user_id, display_name FROM users "
            "WHERE role = 'admin' AND is_active = 1 ORDER BY user_id LIMIT 1"
        ).fetchone()
    return CallerContext(
        user_id=row["user_id"],
        role="admin",
        customer_id=None,
        display_name=row["display_name"],
        request_id="req_tools_test",
    )


@pytest.fixture()
def admin(test_settings):
    return _admin()


def test_ops_readonly_tools(admin):
    emp = execute_tool("query_employees", {"store_id": "S01"}, admin)
    assert emp["ok"] is True and emp["row_count"] == 4
    assert all(r["store_id"] == "S01" for r in emp["rows"])
    assert all(r["phone"] and "****" in r["phone"] for r in emp["rows"])

    shifts = execute_tool(
        "query_shifts", {"store_id": "S01", "work_date": "2026-11-01"}, admin
    )
    assert shifts["ok"] is True and shifts["row_count"] == 3
    assert {r["shift_type"] for r in shifts["rows"]} == {"早班", "中班", "晚班"}

    inv = execute_tool("query_inventory", {"low_stock": True, "limit": 20}, admin)
    assert inv["ok"] is True and inv["row_count"] == 20
    assert all(r["quantity"] < r["safety_stock"] for r in inv["rows"])

    mat = execute_tool(
        "query_materials", {"category": "包装", "low_stock": True, "limit": 20}, admin
    )
    assert mat["ok"] is True and mat["row_count"] == 20
    assert all(
        r["category"] == "包装" and r["quantity"] < r["safety_stock"]
        for r in mat["rows"]
    )

    bad = execute_tool("query_shifts", {"shift_type": "夜班"}, admin)
    assert bad["ok"] is False and "班次只能是" in bad["error"]


def test_non_admin_unknown_tool_and_bad_args(admin):
    customer = CallerContext(
        user_id="U003",
        role="customer",
        customer_id="C00001",
        display_name="客户",
        request_id="req_tools_test",
    )
    denied = execute_tool("search_kb", {"query": "退货"}, customer)
    assert denied == {"ok": False, "error": "当前身份无法使用数据后勤工具"}

    unknown = execute_tool("nope_tool", {}, admin)
    assert unknown["ok"] is False and "未知工具" in unknown["error"]

    bad_args = execute_tool("run_sql", "not-json", admin)
    assert bad_args["ok"] is False and "合法 JSON" in bad_args["error"]


def test_run_sql_preview_and_guard(admin):
    ok = execute_tool("run_sql", {"sql": "SELECT order_id FROM orders LIMIT 60"}, admin)
    assert ok["ok"] is True
    assert ok["row_count"] == 60
    assert len(ok["rows"]) == 50
    assert ok["rows_truncated"] is True

    denied = execute_tool("run_sql", {"sql": "SELECT * FROM users LIMIT 1"}, admin)
    assert denied["ok"] is False
    assert denied["code"] == "forbidden_table"


def test_internal_service_tools(admin):
    with closing(get_connection()) as conn:
        expected_sessions = conn.execute(
            "SELECT COUNT(*) FROM chat_sessions WHERE channel = 'customer' "
            "AND created_at >= '2026-11-01T00:00:00' AND created_at < '2026-12-01T00:00:00'"
        ).fetchone()[0]
        expected_pending = conn.execute(
            "SELECT COUNT(*) FROM escalations WHERE status = 'pending'"
        ).fetchone()[0]

    stats = execute_tool("query_service_stats", {"days": 30}, admin)
    assert stats["ok"] is True
    assert stats["stats"]["sessions"] == expected_sessions

    esc = execute_tool("query_escalations", {"status": "pending"}, admin)
    assert esc["ok"] is True
    assert esc["row_count"] == min(expected_pending, 50)
    assert all(r["status"] == "pending" for r in esc["rows"])


def test_propose_action_validation_and_reuse(admin):
    session_id = "TEST-PROPOSE-TOOLS-1"
    try:
        ok = execute_tool(
            "propose_action",
            {
                "action_type": "material_adjust",
                "params": {"material_id": "MAT00001", "delta": -2},
                "reason": "盘点核减",
            },
            admin,
            session_id=session_id,
        )
        assert ok["ok"] is True and ok["reused"] is False
        assert ok["action_id"].startswith("ACT-")

        again = execute_tool(
            "propose_action",
            {
                "action_type": "material_adjust",
                "params": {"material_id": "MAT00001", "delta": -2},
                "reason": "盘点核减",
            },
            admin,
            session_id=session_id,
        )
        assert again["ok"] is True and again["reused"] is True
        assert again["action_id"] == ok["action_id"]

        bad_delta = execute_tool(
            "propose_action",
            {
                "action_type": "inventory_adjust",
                "params": {"inventory_id": "INV00001", "delta": 0},
                "reason": "x",
            },
            admin,
            session_id=session_id,
        )
        assert bad_delta["ok"] is False and "delta" in bad_delta["error"]

        negative = execute_tool(
            "propose_action",
            {
                "action_type": "inventory_adjust",
                "params": {"inventory_id": "INV00001", "delta": -999},
                "reason": "x",
            },
            admin,
            session_id=session_id,
        )
        assert negative["ok"] is False and "不能为负" in negative["error"]

        other_store = execute_tool(
            "propose_action",
            {
                "action_type": "shift_assign",
                "params": {"shift_id": "SHF000001", "employee_id": "E005"},
                "reason": "x",
            },
            admin,
            session_id=session_id,
        )
        assert other_store["ok"] is False and "不属于门店" in other_store["error"]

        bad_type = execute_tool(
            "propose_action",
            {"action_type": "drop_table", "params": {"x": 1}, "reason": "x"},
            admin,
            session_id=session_id,
        )
        assert bad_type["ok"] is False and "不支持的 action_type" in bad_type["error"]
    finally:
        with closing(get_connection()) as conn:
            conn.execute(
                "DELETE FROM pending_actions WHERE session_id = ? ", (session_id,)
            )
            conn.commit()

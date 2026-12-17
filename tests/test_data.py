"""
数据层测试：行数、外键、时间边界、金额自洽。
前置：先执行 scripts/generate_data.py --rebuild 生成 data/app.db
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import bcrypt
import pytest

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "app.db"

# 与 docs/数据模型.md、docs/口径.md 保持一致
DATE_MIN = "2025-12-01T00:00:00"
DATE_MAX = "2026-11-30T23:59:59"
PAID_STATUSES = ("paid", "shipped", "delivered", "completed", "refunded", "refund_pending")
SHIPPED_STATUSES = ("shipped", "delivered", "completed")


@pytest.fixture(scope="module")
def conn():
    """整个模块共用一个只读连接；库不存在时跳过（提示先跑生成脚本）"""
    if not DB_PATH.exists():
        pytest.skip("data/app.db 不存在，请先运行 scripts / generate_data.py - -rebuild")
    c = sqlite3.connect(DB_PATH)
    yield c
    c.close()


def _one(conn, sql: str, params: tuple = ()):
    """取单个标量值的小工具"""
    return conn.execute(sql, params).fetchone()[0]


def test_table_counts(conn):
    """固定表精确行数；推导表（明细/物流/轨迹）用范围约束量级"""
    exact = {
        "stores": 30, "products": 200,
        "customers": 5000, "orders": 30000,
        "after_sales_tickets": 1500, "employees": 120, "shifts": 2700,
        "inventory": 6000, "materials": 360, "users": 32,
        "chat_sessions": 200, "chat_messages": 800, "escalations": 40,
    }
    for table, expected in exact.items():
        assert _one(conn, f"SELECT COUNT(*) FROM {table}") == expected, table
        assert 75000 <= _one(conn, "SELECT COUNT(*) FROM order_items") <= 95000
        assert 18000 <= _one(conn, "SELECT COUNT(*) FROM shipments") <= 24000
        assert 60000 <= _one(conn, "SELECT COUNT(*) FROM shipment_events") <= 90000


def test_foreign_keys_ok(conn):
    """全库外键自检必须干净"""
    conn.execute("PRAGMA foreign_keys = ON")
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_order_status_and_time_rules(conn):
    """订单状态、支付/完成时间与状态的对应关系"""
    rows = conn.execute("SELECT status, COUNT(*) FROM orders GROUP BY status").fetchall()
    assert len(rows) == 8
    assert sum(n for _, n in rows) == 30000

    # 已付款状态必有 paid_at；pending_payment / cancelled 必无
    paid_in = ",".join(f"'{s}'" for s in PAID_STATUSES)
    assert _one(conn, f"SELECT COUNT(*) FROM orders WHERE status IN({paid_in}) AND paid_at IS NULL") == 0
    assert _one(conn, f"SELECT COUNT(*) FROM orders WHERE status NOT IN({paid_in}) AND paid_at IS NOT NULL") == 0

    # 只有 completed 才有 completed_at
    assert _one(conn, "SELECT COUNT(*) FROM orders WHERE status = 'completed' AND completed_at IS NULL") == 0
    assert _one(conn, "SELECT COUNT(*) FROM orders WHERE status != 'completed' AND completed_at IS NOT NULL") == 0

    # 下单时间在下单窗口内；支付/完成不早于下单
    assert _one(conn, "SELECT MIN(created_at) FROM orders") >= DATE_MIN
    assert _one(conn, "SELECT MAX(created_at) FROM orders") <= DATE_MAX
    assert _one(conn, "SELECT COUNT(*) FROM orders WHERE paid_at < created_at") == 0
    assert _one(conn, "SELECT COUNT(*) FROM orders WHERE completed_at < created_at") == 0


def test_no_future_timestamps(conn):
    """所有表的时间字段都不得越过基准日 2026-11-30 23:59:59"""
    checks = [
        ("orders.paid_at", "SELECT MAX(paid_at) FROM orders"),
        ("orders.completed_at", "SELECT MAX(completed_at) FROM orders"),
        ("shipments.shipped_at", "SELECT MAX(shipped_at) FROM shipments"),
        ("shipments.delivered_at", "SELECT MAX(delivered_at) FROM shipments"),
        ("shipment_events.event_time", "SELECT MAX(event_time) FROM shipment_events"),
        ("after_sales_tickets.created_at", "SELECT MAX(created_at) FROM after_sales_tickets"),
        ("after_sales_tickets.resolved_at", "SELECT MAX(resolved_at) FROM after_sales_tickets"),
        ("escalations.created_at", "SELECT MAX(created_at) FROM escalations"),
        ("escalations.handled_at", "SELECT MAX(handled_at) FROM escalations"),
        ("chat_messages.created_at", "SELECT MAX(created_at) FROM chat_messages"),
    ]
    for name, sql in checks:
        value = _one(conn, sql)
    assert value is None or value <= DATE_MAX, f"{name}: {value}"


def test_order_amounts_consistent(conn):
    """金额链自洽：明细 = 单价×数量，订单总额 = 明细之和，优惠额 = 原价 - 实付"""
    bad_items = _one(conn, """
        SELECT COUNT(*) FROM order_items
        WHERE amount_cents != unit_price_cents * quantity
        OR refund_amount_cents > amount_cents
        OR refunded != CASE WHEN refund_amount_cents > 0 THEN 1 ELSE 0 END
    """)
    assert bad_items == 0

    bad_orders = _one(conn, """
        SELECT COUNT(*) FROM (
            SELECT o.order_id, o.total_amount_cents, o.discount_cents,
            SUM(i.amount_cents) AS sum_amount,
            SUM(p.list_price_cents * i.quantity) AS gross
            FROM orders o
            JOIN order_items i ON i.order_id = o.order_id
            JOIN products p ON p.product_id = i.product_id
            GROUP BY o.order_id
        )
        WHERE total_amount_cents != sum_amount OR discount_cents != MAX(0, gross - sum_amount)""")
    assert bad_orders == 0


def test_shipments_match_order_status(conn):
    """物流单与订单状态对应：发货状态必有物流单，已签收订单必有签收轨迹"""
    shipped_in = ",".join(f"'{s}'" for s in SHIPPED_STATUSES)
    expected = _one(conn, f"SELECT COUNT(*) FROM orders WHERE status IN({shipped_in})")
    assert _one(conn, "SELECT COUNT(*) FROM shipments") == expected

    # shipped 订单：未签收
    assert _one(conn, """
        SELECT COUNT(*) FROM shipments s JOIN orders o ON o.order_id = s.order_id
        WHERE o.status = 'shipped' AND (s.status NOT IN ('in_transit', 'out_for_delivery', 'exception') OR s.delivered_at IS NOT NULL)
    """) == 0

    # delivered / completed 订单：已签收
    assert _one(conn, """
        SELECT COUNT(*) FROM shipments s JOIN orders o ON o.order_id = s.order_id
        WHERE o.status IN ('delivered', 'completed') AND (s.status != 'delivered' OR s.delivered_at IS NULL)
    """) == 0


def test_shipment_events_monotonic(conn):
    """轨迹：每单至少 2 条、时间不早于发货、按时间单调不减、签收单有签收轨迹"""
    min_events = _one(conn, """
        SELECT MIN(cnt) FROM (
            SELECT s.shipment_id, COUNT(e.event_id) AS cnt
            FROM shipments s LEFT JOIN shipment_events e ON e.shipment_id = s.shipment_id
            GROUP BY s.shipment_id
        )
    """)
    assert min_events >= 2

    assert _one(conn, """
        SELECT COUNT(*) FROM shipment_events e
        JOIN shipments s ON s.shipment_id = e.shipment_id
        WHERE e.event_time < s.shipped_at
    """) == 0

    # 按写入顺序（rowid）比较相邻轨迹时间，不得倒退
    bad_seq = _one(conn, """
        SELECT COUNT(*) FROM (
            SELECT event_time, LAG(event_time) OVER (PARTITION BY shipment_id ORDER BY rowid) AS prev_time
            FROM shipment_events
        )
        WHERE prev_time IS NOT NULL AND event_time < prev_time
    """)
    assert bad_seq == 0

    assert _one(conn, """
        SELECT COUNT(*) FROM shipments s
        WHERE s.status = 'delivered' AND NOT EXISTS (
            SELECT 1 FROM shipment_events e
            WHERE e.shipment_id = s.shipment_id AND e.description = '快件已签收'
        )
    """) == 0


def test_after_sales_tickets_consistent(conn):
    """售后工单：一单一工单，状态与订单状态自洽，结单才有 resolved_at"""
    assert _one(conn, "SELECT COUNT(DISTINCT order_id) FROM after_sales_tickets") == 1500

    assert _one(conn, """
        SELECT COUNT(*) FROM after_sales_tickets t JOIN orders o ON o.order_id = t.order_id
        WHERE o.status = 'refunded' AND t.status != 'resolved'
    """) == 0
    assert _one(conn, """
        SELECT COUNT(*) FROM after_sales_tickets t JOIN orders o ON o.order_id = t.order_id
        WHERE o.status = 'refund_pending' AND t.status NOT IN ('open', 'processing')
    """) == 0

    # (状态属于 resolved/rejected) 与 (resolved_at 非空) 必须同真同假
    assert _one(conn, """
        SELECT COUNT(*) FROM after_sales_tickets
        WHERE (status IN ('resolved', 'rejected')) != (resolved_at IS NOT NULL)
    """) == 0

    # 工单里的客户必须就是订单的客户
    assert _one(conn, """
        SELECT COUNT(*) FROM after_sales_tickets t JOIN orders o ON o.order_id = t.order_id
        WHERE t.customer_id != o.customer_id
    """) == 0


def test_shifts_schedule_rules(conn):
    """排班：2026-11 整月、每店每天 3 班 3 人、员工属于本店"""
    assert _one(conn, "SELECT MIN(work_date) FROM shifts") == "2026-11-01"
    assert _one(conn, "SELECT MAX(work_date) FROM shifts") == "2026-11-30"
    assert _one(conn, "SELECT COUNT(DISTINCT store_id) FROM shifts") == 30

    bad_days = _one(conn, """
        SELECT COUNT(*) FROM (
            SELECT store_id, work_date, COUNT(*) AS n, COUNT(DISTINCT employee_id) AS emp_n, COUNT(DISTINCT shift_type) AS type_n
            FROM shifts GROUP BY store_id, work_date
        )
        WHERE n != 3 OR emp_n != 3 OR type_n != 3
    """)
    assert bad_days == 0

    assert _one(conn, """
        SELECT COUNT(*) FROM shifts s JOIN employees e ON e.employee_id = s.employee_id
        WHERE e.store_id != s.store_id
    """) == 0
    assert _one(conn, "SELECT COUNT(*) FROM shifts WHERE version != 0") == 0


def test_inventory_and_materials(conn):
    """库存与物料：每店 200 个商品、12 种物料，无重复"""
    inv = conn.execute("SELECT COUNT(*) FROM inventory GROUP BY store_id").fetchall()
    assert len(inv) == 30 and all(n == 200 for (n,) in inv)
    mats = conn.execute("SELECT COUNT(*) FROM materials GROUP BY store_id").fetchall()
    assert len(mats) == 30 and all(n == 12 for (n,) in mats)


def test_users_and_demo_passwords(conn):
    """账号：2 管理员 + 30 个 C 端账号，customer_id 绑定一致，demo 口令可校验"""
    admins = conn.execute(
        "SELECT username, customer_id FROM users WHERE role = 'admin' ORDER BY username "
    ).fetchall()
    assert admins == [("admin01", None), ("admin02", None)]

    customers = conn.execute(
        "SELECT username, customer_id FROM users WHERE role = 'customer' ORDER BY username"
    ).fetchall()
    assert len(customers) == 30
    assert customers[0] == ("user001", "C00001")
    assert customers[-1] == ("user030", "C00030")

    assert _one(conn, "SELECT COUNT(*) FROM users WHERE is_active != 1") == 0

    # 只校验一行哈希，避免 bcrypt 拖慢测试
    pw_hash = _one(conn, "SELECT password_hash FROM users WHERE username = 'user001'")
    assert pw_hash.startswith("$2")
    assert bcrypt.checkpw(b"Demo@123456", pw_hash.encode())


def test_chat_seed_and_escalations(conn):
    """预置会话：200 条 × 4 消息（2 问 2 答）；40 条转人工与用户绑定一致"""
    per_session = conn.execute(
        "SELECT session_id, COUNT(*) AS n, SUM(role='user') AS u, SUM(role='assistant') AS a "
        "FROM chat_messages GROUP BY session_id"
    ).fetchall()
    assert len(per_session) == 200
    assert all(n == 4 and u == 2 and a == 2 for _, n, u, a in per_session)

    assert _one(conn, "SELECT COUNT(*) FROM chat_sessions WHERE channel != 'customer'") == 0

    # assistant 消息带 agent / model，user 消息不带
    assert _one(conn, """
        SELECT COUNT(*) FROM chat_messages
        WHERE (role = 'assistant' AND (agent IS NULL OR model IS NULL)) OR (role = 'user' AND (agent IS NOT NULL OR model IS NOT NULL))
    """) == 0

    assert _one(conn, "SELECT COUNT(*) FROM escalations") == 40
    assert _one(conn, """
        SELECT COUNT(*) FROM escalations
        WHERE (status = 'resolved') != (handled_at IS NOT NULL)
    """) == 0
    assert _one(conn, """
        SELECT COUNT(*) FROM escalations e JOIN users u ON u.user_id = e.user_id
        WHERE e.customer_id != u.customer_id
    """) == 0


def test_order_count_distribution(conn):
    """订单分配：5000 名客户都下过单；约 55% 复购；只有 C00001 超过 25 单"""
    buyers = _one(conn, "SELECT COUNT(DISTINCT customer_id) FROM orders")
    assert buyers == 5000

    repeat_customers = _one(conn, """
        SELECT COUNT(*) FROM (
            SELECT customer_id FROM orders GROUP BY customer_id HAVING COUNT(*) >= 2
        )
    """)
    assert 0.50 <= repeat_customers / buyers <= 0.70

    assert _one(conn, "SELECT COUNT(*) FROM orders WHERE customer_id = 'C00001'") == 30
    max_other = _one(conn, """
        SELECT MAX(n) FROM (
            SELECT customer_id, COUNT(*) AS n FROM orders
            WHERE customer_id != 'C00001' GROUP BY customer_id
        )
    """)
    assert max_other <= 25


def test_metrics_recompute(conn):
    """按 docs/口径.md 复算销售额/订单数/客单价/复购率/退款率"""
    # 有效销售额 = completed 订单的 (订单金额 - 退款金额) 之和
    sales_cents = _one(conn, """
        SELECT COALESCE(SUM(
            o.total_amount_cents - COALESCE((
                SELECT SUM(i.refund_amount_cents) FROM order_items i WHERE i.order_id = o.order_id
            ), 0)
        ), 0)
        FROM orders o WHERE o.status = 'completed'
    """)
    order_count = _one(conn, "SELECT COUNT(DISTINCT order_id) FROM orders WHERE status = 'completed'")
    assert order_count == 17526
    assert sales_cents > 0

    # 客单价 = 有效销售额 / 订单数（元）
    aov_yuan = sales_cents / order_count / 100
    assert 30 <= aov_yuan <= 100

    # 复购率 = 至少 2 单 completed 的客户 / 至少 1 单 completed 的客户
    total_buyers, repeat_buyers = conn.execute("""
        SELECT COUNT(*), SUM(CASE WHEN n >= 2 THEN 1 ELSE 0 END) FROM (
            SELECT customer_id, COUNT(DISTINCT order_id) AS n
            FROM orders WHERE status = 'completed' GROUP BY customer_id
        )
    """).fetchone()
    assert 0.55 <= repeat_buyers / total_buyers <= 0.70

    # 退款率 = 存在退款明细的已付款订单 / 已付款订单总数
    paid_in = ",".join(f"'{s}'" for s in PAID_STATUSES)
    refund_orders, paid_orders = conn.execute(f"""
        SELECT 
            SUM(CASE WHEN EXISTS (
                SELECT 1 FROM order_items i
                WHERE i.order_id = o.order_id AND i.refund_amount_cents > 0
            ) THEN 1 ELSE 0 END),
            COUNT(*)
        FROM orders o WHERE o.status IN ({paid_in})
    """).fetchone()
    assert 0.08 <= refund_orders / paid_orders <= 0.15

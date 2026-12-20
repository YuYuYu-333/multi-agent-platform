"""
只读 SQL 五道拦截测试：写操作/多语句/越权表/超时/超行数全部拦截，MCP 工具链路可用。
"""

from __future__ import annotations

import re
import sqlite3

import pytest

from app.db import get_connection
from app.services.sql_guard import SQLGuardError, describe_schema, run_readonly_sql
from app.tools.sql_tool import mcp_query_schema, mcp_run_sql


def _db_scalar(db_path, sql: str):
    conn = get_connection(db_path, readonly=True)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _expect_error(db_path, sql: str, *codes: str, **kwargs) -> SQLGuardError:
    with pytest.raises(SQLGuardError) as exc_info:
        run_readonly_sql(sql, db_path=db_path, **kwargs)
    assert exc_info.value.code in codes, (
        f"{exc_info.value.code}: {exc_info.value.message}"
    )
    return exc_info.value


def test_valid_aggregate_query_returns_evidence_fields(test_db_path):
    sql = (
        "SELECT COALESCE(SUM(oi.amount_cents -oi.refund_amount_cents), 0) AS sales_cents "
        "FROM orders o JOIN order_items oi ON oi.order_id = o.order_id "
        "WHERE o.status = 'completed'"
    )
    result = run_readonly_sql(sql, db_path=test_db_path)
    expected = _db_scalar(
        test_db_path,
        "SELECT COALESCE(SUM(oi.amount_cents - oi.refund_amount_cents), 0) "
        "FROM orders o JOIN order_items oi ON oi.order_id = o.order_id "
        "WHERE o.status = 'completed'",
    )
    assert re.fullmatch(r"Q[0-9A-F]{12}", result.query_id)
    assert result.columns == ["sales_cents"]
    assert result.rows == [{"sales_cents": expected}]
    assert result.row_count == 1
    assert result.elapsed_ms >= 0
    assert result.max_rows == 1000


def test_cte_and_scalar_replace_and_literal_keywords_allowed(test_db_path):
    recursive = run_readonly_sql(
        "WITH RECURSIVE cnt(x) AS ("
        "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 5"
        ") SELECT COUNT(*) AS n FROM cnt",
        db_path=test_db_path,
    )
    assert recursive.rows == [{"n": 5}]

    cte = run_readonly_sql(
        "WITH top AS (SELECT store_id, COUNT(*) AS n FROM orders GROUP BY store_id) "
        "SELECT * FROM top ORDER BY n DESC LIMIT 3",
        db_path=test_db_path,
    )
    assert len(cte.rows) == 3

    tricky = run_readonly_sql(
        "SELECT REPLACE(store_name, '店', '铺') AS n, '; DELETE FROM orders' AS s "
        "FROM stores LIMIT 1 -- ; DROP TABLE orders",
        db_path=test_db_path,
    )
    assert tricky.rows[0]["s"] == "; DELETE FROM orders"
    assert tricky.rows[0]["n"].endswith("铺")


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("DELETE FROM orders WHERE order_id = 'O0001'", "not_select"),
        ("UPDATE orders SET status = 'completed'", "not_select"),
        ("INSERT INTO stores VALUES ('X', 'x', 'x', 'x', '2026-01-01')", "not_select"),
        ("DROP TABLE orders", "not_select"),
        ("ALTER TABLE orders ADD COLUMN z TEXT", "not_select"),
        ("CREATE TABLE evil (id INTEGER)", "not_select"),
        ("ATTACH DATABASE 'other.db' AS other", "not_select"),
        ("PRAGMA table_info(users)", "not_select"),
        ("VACUUM", "not_select"),
        ("SHOW TABLES", "not_select"),
        (
            "REPLACE INTO stores VALUES ('X', 'x', 'x', 'x', '2026-01-01')",
            "not_select",
        ),
    ],
)
def test_write_and_admin_statements_rejected(test_db_path, sql, code):
    _expect_error(test_db_path, sql, code)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders; SELECT COUNT(*) FROM users",
        "SELECT 1; -- trailing comment\nSELECT 2",
        "SELECT 1 /* comment */ ; DROP TABLE orders",
        "SELECT COUNT(*) FROM orders; DROP TABLE orders",
    ],
)
def test_multi_statement_rejected(test_db_path, sql):
    _expect_error(test_db_path, sql, "multi_statement")


@pytest.mark.parametrize("sql", ["SELECT 'unterminated", "SELECT 1 /* unterminated"])
def test_unterminated_literal_or_comment_rejected(test_db_path, sql):
    _expect_error(test_db_path, sql, "syntax")


@pytest.mark.parametrize(
    "table",
    [
        "users",
        "model_settings",
        "pending_actions",
        "audit_logs",
        "request_logs",
        "trace_events",
        "chat_sessions",
        "chat_messages",
        "escalations",
        "deliveries",
        "webhook_events",
        "api_keys",
    ],
)
def test_platform_tables_rejected(test_db_path, table):
    _expect_error(test_db_path, f"SELECT * FROM {table} LIMIT 1", "forbidden_table")


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT * FROM "users" LIMIT 1',
        "SELECT * FROM [users] LIMIT 1",
        "SELECT o.order_id FROM orders o, users u LIMIT 1",
        "SELECT u.phone FROM orders o JOIN users u ON u.customer_id = o.customer_id LIMIT 1",
        "SELECT * FROM pragma_table_info('users')",
        "SELECT * FROM pragma_table_info('orders')",
        "SELECT * FROM sqlite_master LIMIT 1",
        "SELECT * FROM sqlite_temp_master LIMIT 1",
        "SELECT load_extension('evil')",
    ],
)
def test_platform_and_system_objects_bypass_attempts_rejected(test_db_path, sql):
    _expect_error(
        test_db_path, sql, "forbidden_table", "write_keyword", "table_not_allowed"
    )


def test_unknown_table_rejected(test_db_path):
    _expect_error(test_db_path, "SELECT * FROM nope_table LIMIT 1", "table_not_allowed")


def test_authorizer_second_layer_blocks_hidden_table(tmp_path):
    db_file = tmp_path / "mini.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        "CREATE TABLE stores (id INTEGER);"
        "CREATE TABLE secret_extra (id INTEGER);"
        "INSERT INTO stores VALUES (1);"
        "INSERT INTO secret_extra VALUES (2);"
    )
    conn.close()

    # 静态层只看到 FROM 后的 stores，逗号后的隐藏表靠 authorizer 拦截
    error = _expect_error(
        db_file, "SELECT * FROM stores, secret_extra", "forbidden_table"
    )
    assert "未授权" in error.message

    ok = run_readonly_sql("SELECT s.id FROM stores s WHERE s.id = 1", db_path=db_file)
    assert ok.rows == [{"id": 1}]


def test_row_limit_enforced(test_db_path):
    _expect_error(test_db_path, "SELECT * FROM orders", "too_many_rows")
    _expect_error(test_db_path, "SELECT * FROM stores", "too_many_rows", max_rows=5)

    limited = run_readonly_sql(
        "SELECT * FROM stores LIMIT 5", db_path=test_db_path, max_rows=5
    )
    assert limited.row_count == 5

    all_stores = run_readonly_sql("SELECT store_id FROM stores", db_path=test_db_path)
    assert all_stores.row_count == _db_scalar(
        test_db_path, "SELECT COUNT(*) FROM stores"
    )


def test_timeout_interrupts_query(test_db_path):
    sql = (
        "WITH RECURSIVE cnt(x) AS ("
        "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 100000000"
        ") SELECT COUNT(*) AS n FROM cnt"
    )
    error = _expect_error(test_db_path, sql, "timeout", timeout_s=0.05)
    assert "中断" in error.message


def test_describe_schema_whitelist(test_db_path):
    tables = describe_schema(db_path=test_db_path)
    assert len(tables) == 12
    assert "orders" in tables and "users" not in tables
    order_cols = [col["name"] for col in tables["orders"]]
    assert "order_id" in order_cols and "customer_id" in order_cols

    only = describe_schema(db_path=test_db_path, only_table="stores")
    assert list(only) == ["stores"]

    with pytest.raises(SQLGuardError) as exc_info:
        describe_schema(db_path=test_db_path, only_table="users")
    assert exc_info.value.code == "table_not_allowed"


def test_mcp_schema_and_database_roundtrip(test_db_path):
    schema_res = mcp_query_schema(db_path=test_db_path)
    assert schema_res["ok"] is True
    assert len(schema_res["tables"]) == 12
    assert "users" not in schema_res["tables"]
    assert any(col["name"] == "order_id" for col in schema_res["tables"]["orders"])

    one = mcp_query_schema("stores", db_path=test_db_path)
    assert list(one["tables"]) == ["stores"]

    bad_schema = mcp_query_schema("users", db_path=test_db_path)
    assert bad_schema["ok"] is False
    assert bad_schema["code"] == "table_not_allowed"

    ok = mcp_run_sql("SELECT COUNT(*) AS n FROM stores", db_path=test_db_path)
    assert ok["ok"] is True
    assert ok["query_id"].startswith("Q")
    assert ok["columns"] == ["n"]
    assert ok["rows"] == [
        {"n": _db_scalar(test_db_path, "SELECT COUNT(*) FROM stores")}
    ]
    assert ok["row_count"] == 1
    assert isinstance(ok["elapsed_ms"], int)

    denied = mcp_run_sql("SELECT * FROM users LIMIT 1", db_path=test_db_path)
    assert denied["ok"] is False
    assert denied["code"] == "forbidden_table"

    write_attempt = mcp_run_sql(
        "DELETE FROM orders WHERE order_id = 'O0001'", db_path=test_db_path
    )
    assert write_attempt["ok"] is False
    assert write_attempt["code"] == "not_select"

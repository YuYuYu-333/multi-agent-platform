"""
只读 SQL 五道拦截（管理端数据后勤 Agent 专用）。

① 词法/语法：仅单条 SELECT / WITH，剥离注释与字符串字面量后检查，拒绝写关键字/多语句
② 表白名单：仅业务表可读；静态校验 + SQLite set_authorizer 双层，平台表一律拒绝
③ 文件层：mode=ro 只读连接
④ 行数：最多返回 max_rows 行（默认 1000），超过即拒绝
⑤ 超时：进度回调检查 deadline（默认 5 秒），超时中断返回 QueryResult：query_id / 耗时 / 行数，作为管理端 Evidence 使用。
"""

from __future__ import annotations

import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.db import get_connection

# 业务只读表白名单（12 张业务表；平台表一概不在内）
BUSINESS_TABLES: frozenset[str] = frozenset(
    {
        "stores",
        "products",
        "customers",
        "orders",
        "order_items",
        "shipments",
        "shipment_events",
        "after_sales_tickets",
        "employees",
        "shifts",
        "inventory",
        "materials",
    }
)

# 平台表（静态层直接拒绝，明确报错信息；同名单中其余平台表由 authorizer 兜底）
PLATFORM_TABLES: frozenset[str] = frozenset(
    {
        "users",
        "chat_sessions",
        "chat_messages",
        "escalations",
        "pending_actions",
        "audit_logs",
        "model_settings",
        "request_logs",
        "trace_events",
        "deliveries",
        "webhook_events",
        "api_keys",
    }
)

FORBIDDEN_KEYWORDS: frozenset[str] = frozenset(
    {
        "insert",
        "update",
        "delete",
        "replace",
        "drop",
        "alter",
        "create",
        "attach",
        "detach",
        "pragma",
        "vacuum",
        "reindex",
        "analyze",
        "begin",
        "commit",
        "rollback",
        "savepoint",
        "release",
        "trigger",
        "grant",
        "revoke",
        "upsert",
        "merge",
        "load_extension",
        "writefile",
        "readfile",
        "fts3_tokenizer",
    }
)

BLOCKED_FUNCTIONS: frozenset[str] = frozenset(
    {"load_extension", "writefile", "readfile", "edit", "fts3_tokenizer"}
)

MAX_SQL_LENGTH = 4000
DEFAULT_MAX_ROWS = 1000
DEFAULT_TIMEOUT_S = 5.0

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TABLE_REF_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+([`\"\[]?[A-Za-z_][A-Za-z0-9_]*[`\"\]]?)",
    re.IGNORECASE,
)
_CTE_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\([^)]*\))?\s+AS\s*\(",
    re.IGNORECASE,
)


class SQLGuardError(Exception):
    """SQL 被拦截或执行失败；code 供工具层/测试断言。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ValidatedSQL:
    sql: str  # 去掉注释与结尾分号、保留字面量的可执行 SQL
    cleaned: str  # 字符串字面量被替换为 '' 后的检查用 SQL
    cte_names: frozenset[str]


@dataclass(frozen=True)
class QueryResult:
    query_id: str
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    elapsed_ms: int
    max_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "elapsed_ms": self.elapsed_ms,
            "max_rows": self.max_rows,
        }


def _strip_sql(sql: str, *, keep_literals: bool) -> str:
    """剥离注释；字符串字面量按 keep_literals 决定保留还是替换成 ''。未闭合引号/注释直接拒绝。"""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            j = sql.find("\n", i)
            if j == -1:
                i = n
            else:
                out.append("\n")
                i = j + 1
            continue
        if ch == "/" and nxt == "*":
            j = sql.find("*/", i + 2)
            if j == -1:
                raise SQLGuardError("syntax", "SQL 注释未闭合")
            out.append(" ")
            i = j + 2
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                raise SQLGuardError("syntax", "SQL 字符串未闭合")
            out.append(sql[i : j + 1] if keep_literals else "''")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_ident(raw: str) -> str:
    return raw.strip('`"[]').lower()


def validate_sql(sql: str) -> ValidatedSQL:
    """第 ① ② 道拦截的静态部分：词法/语法 + 表白名单。"""
    if not isinstance(sql, str) or not sql.strip():
        raise SQLGuardError("empty_sql", "SQL 不能为空")
    if len(sql) > MAX_SQL_LENGTH:
        raise SQLGuardError("too_long", f"SQL 过长（超过 {MAX_SQL_LENGTH} 字符）")

    # 剥离注释与字面量后检查（防止用注释或字符串藏关键字/分号）
    cleaned = _strip_sql(sql, keep_literals=False).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if ";" in cleaned:
        raise SQLGuardError("multi_statement", "只允许执行单条 SQL 语句")
    if not cleaned:
        raise SQLGuardError("empty_sql", "SQL 不能为空")

    # 只允许 SELECT 或 WITH 开头
    first = _WORD_RE.match(cleaned)
    if first is None or first.group(0).lower() not in {"select", "with"}:
        raise SQLGuardError("not_select", "只允许执行 SELECT 或 WITH 查询")

    # 逐词检查：写关键字、平台表、sqlite_/pragma_ 系统对象
    for match in _WORD_RE.finditer(cleaned):
        word = match.group(0).lower()
        if word in FORBIDDEN_KEYWORDS:
            # 允许标量函数 replace(a, b, c)；REPLACE INTO 等其他写法一律拒绝
            if word == "replace" and cleaned[match.end() :].lstrip().startswith("("):
                continue
            raise SQLGuardError("write_keyword", f"禁止出现关键字: {word.upper()}")
        if word in PLATFORM_TABLES:
            raise SQLGuardError("forbidden_table", f"禁止访问平台表: {word}")
        if word.startswith(("pragma_", "sqlite_")):
            raise SQLGuardError("forbidden_table", f"禁止访问系统对象: {word}")

    cte_names = frozenset(m.group(1).lower() for m in _CTE_RE.finditer(cleaned))

    # FROM / JOIN 后的表名必须在业务表白名单或本语句的 CTE 名中
    for match in _TABLE_REF_RE.finditer(cleaned):
        name = _normalize_ident(match.group(1))
        if name in BUSINESS_TABLES or name in cte_names:
            continue
        if name in PLATFORM_TABLES:
            raise SQLGuardError("forbidden_table", f"禁止访问平台表: {name}")
        raise SQLGuardError("table_not_allowed", f"表不在只读白名单中: {name}")

    exec_sql = _strip_sql(sql, keep_literals=True).strip()
    if exec_sql.endswith(";"):
        exec_sql = exec_sql[:-1].rstrip()
    return ValidatedSQL(sql=exec_sql, cleaned=cleaned, cte_names=cte_names)


def _make_authorizer(allowed_tables: frozenset[str]):
    """第 ② 道拦截的运行时层：SQLite 编译语句时按动作/表/函数逐个放行。"""

    def _authorizer(
        action: int,
        arg1: str | None,
        arg2: str | None,
        db_name: str | None,
        source: str | None,
    ) -> int:
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            table = (arg1 or "").lower()
            return sqlite3.SQLITE_OK if table in allowed_tables else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            func = (arg2 or "").lower()
            return (
                sqlite3.SQLITE_DENY if func in BLOCKED_FUNCTIONS else sqlite3.SQLITE_OK
            )
        return sqlite3.SQLITE_DENY

    return _authorizer


def run_readonly_sql(
    sql: str,
    *,
    db_path: Path | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> QueryResult:
    """按五道拦截执行只读 SQL；任何一道不通过都抛 SQLGuardError。"""
    validated = validate_sql(sql)
    query_id = f"Q{uuid.uuid4().hex[:12].upper()}"
    started = time.monotonic()
    deadline = started + max(0.001, timeout_s)

    # ③ 文件层：mode=ro 只读连接
    conn = get_connection(db_path, readonly=True)
    try:
        conn.execute("PRAGMA query_only =ON")
        # ② 运行时层：authorizer 白名单（业务表 + 本语句 CTE 名）
        conn.set_authorizer(_make_authorizer(BUSINESS_TABLES | validated.cte_names))

        # ⑤ 超时：每 1000 条虚拟机指令检查一次 deadline
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        try:
            cursor = conn.execute(validated.sql)
            columns = [desc[0] for desc in cursor.description or []]
            raw_rows = cursor.fetchmany(max_rows + 1)
            cursor.close()
        except sqlite3.Error as exc:
            message = str(exc).lower()
            if "interrupted" in message:
                raise SQLGuardError(
                    "timeout", f"查询超过 {timeout_s:g} 秒已中断，请缩小范围或简化 SQL"
                ) from exc
            if "not authorized" in message or "prohibited" in message:
                raise SQLGuardError(
                    "forbidden_table", "SQL 访问了未授权对象，已拦截"
                ) from exc
            raise SQLGuardError("sqlite_error", f"SQL 执行失败: {exc}") from exc
        finally:
            conn.set_progress_handler(None, 0)
    finally:
        conn.close()

    # ④ 行数：多取 1 行判断是否超限
    if len(raw_rows) > max_rows:
        raise SQLGuardError(
            "too_many_rows",
            f"查询结果超过 {max_rows} 行上限，请增加筛选条件或使用 LIMIT",
        )

    rows = [dict(row) for row in raw_rows]
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return QueryResult(
        query_id=query_id,
        columns=columns,
        rows=rows,
        row_count=len(rows),
        elapsed_ms=elapsed_ms,
        max_rows=max_rows,
    )


def describe_schema(
    *, db_path: Path | None = None, only_table: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """读取白名单业务表的字段结构（供 MCP schema 工具使用；只读 PRAGMA，不碰数据）。"""
    if only_table:
        name = only_table.strip().lower()
        if name not in BUSINESS_TABLES:
            raise SQLGuardError(
                "table_not_allowed", f"表不在只读白名单中: {only_table}"
            )
        tables = [name]
    else:
        tables = sorted(BUSINESS_TABLES)

    conn = get_connection(db_path, readonly=True)
    try:
        result: dict[str, list[dict[str, Any]]] = {}
        for table in tables:
            # table 来自白名单常量，非用户输入，不存在注入
            cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
            result[table] = [
                {
                    "name": col["name"],
                    "type": col["type"],
                    "notnull": bool(col["notnull"]),
                    "pk": bool(col["pk"]),
                }
                for col in cols
            ]
        return result
    finally:
        conn.close()

"""
MCP 数据库服务：暴露
schema（白名单表结构）与 database（只读
SQL）两个工具。
既可作为 stdio MCP server 启动，也可被
sql_tool.py
用内存会话直连（测试/进程内调用）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from app.services.sql_guard import SQLGuardError, describe_schema, run_readonly_sql


def build_db_server(db_path: Path | None = None) -> FastMCP:
    """工厂：db_path 为空时用 settings.db_path；测试传入临时库路径。"""
    mcp = FastMCP("multi-agent-platform-db")

    @mcp.tool()
    def schema(table: str = "") -> str:
        """查看业务数据表结构；table 为空返回全部白名单表，指定表名只返回该表字段。"""
        try:
            data = describe_schema(db_path=db_path, only_table=table or None)
        except SQLGuardError as exc:
            return json.dumps(
                {"ok": False, "code": exc.code, "error": exc.message},
                ensure_ascii=False,
            )
        return json.dumps({"ok": True, "tables": data}, ensure_ascii=False)

    @mcp.tool()
    def database(sql: str) -> str:
        """执行一条只读 SELECT/WITH 查询（业务表白名单，最多 1000 行、5 秒超时）。"""
        try:
            result = run_readonly_sql(sql, db_path=db_path)
        except SQLGuardError as exc:
            return json.dumps(
                {"ok": False, "code": exc.code, "error": exc.message},
                ensure_ascii=False,
            )
        payload: dict[str, Any] = {"ok": True, **result.to_dict()}
        return json.dumps(payload, ensure_ascii=False)

    return mcp


if __name__ == "__main__":
    build_db_server().run(transport="stdio")

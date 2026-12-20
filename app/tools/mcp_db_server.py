"""
MCP 数据库服务：暴露 schema（表结构 / 混合检索）与 database（只读 SQL）两个工具。
既可作为 stdio MCP server 启动，也可被 sql_tool.py 用内存会话直连（测试/进程内调用）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from app.agents.data_ops.schema_search import enrich_columns, search_schema
from app.rag.embeddings import Embedder
from app.services.sql_guard import SQLGuardError, describe_schema, run_readonly_sql


def build_db_server(
    db_path: Path | None = None, embedder: Embedder | None = None
) -> FastMCP:
    """工厂：db_path 为空时用 settings.db_path；embedder 为空时用默认向量化配置。"""
    mcp = FastMCP("multi-agent-platform-db")

    @mcp.tool()
    def schema(query: str = "", table: str = "") -> str:
        """查看业务表结构：指定 table 返回该表；指定 query 按问题检索最相关的表；都为空返回全部表。"""
        if table:
            try:
                data = describe_schema(db_path=db_path, only_table=table)
            except SQLGuardError as exc:
                return json.dumps(
                    {"ok": False, "code": exc.code, "error": exc.message},
                    ensure_ascii=False,
                )
            name = next(iter(data))
            return json.dumps(
                {"ok": True, "tables": {name: enrich_columns(name, data[name])}},
                ensure_ascii=False,
            )

        if query:
            result = search_schema(query, top_k=3, db_path=db_path, embedder=embedder)
            tables: dict[str, Any] = {
                hit["table"]: {
                    "description": hit["description"],
                    "score": hit["score"],
                    "columns": hit["columns"],
                }
                for hit in result.hits
            }
            return json.dumps(
                {
                    "ok": True,
                    "query": result.query,
                    "route": result.route,
                    "degraded": result.degraded,
                    "degraded_reason": result.degraded_reason,
                    "tables": tables,
                },
                ensure_ascii=False,
            )

        data = describe_schema(db_path=db_path)
        return json.dumps(
            {
                "ok": True,
                "tables": {
                    name: enrich_columns(name, cols) for name, cols in data.items()
                },
            },
            ensure_ascii=False,
        )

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

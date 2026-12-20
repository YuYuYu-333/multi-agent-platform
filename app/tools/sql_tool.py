"""
MCP 客户端封装：数据后勤 Agent 通过这里调用 schema / database 两个 MCP 工具。
进程内用官方内存会话直连 MCP server（不依赖子进程与网络），测试离线可复现。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from app.tools.mcp_db_server import build_db_server


async def _call_tool(
    name: str, arguments: dict[str, Any], db_path: Path | None
) -> dict[str, Any]:
    server = build_db_server(db_path)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(name, arguments)
    text = "".join(getattr(item, "text", "") for item in result.content)
    if result.isError:
        return {"ok": False, "code": "mcp_error", "error": text or "MCP 工具调用失败"}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {
            "ok": False,
            "code": "mcp_error",
            "error": f"MCP 返回非 JSON: {text[:200]}",
        }


def call_mcp_tool(
    name: str, arguments: dict[str, Any], *, db_path: Path | None = None
) -> dict[str, Any]:
    """同步调用 MCP 工具，返回解析后的 JSON dict。"""
    return anyio.run(_call_tool, name, arguments, db_path)


def mcp_query_schema(
    table: str = "", *, query: str = "", db_path: Path | None = None
) -> dict[str, Any]:
    return call_mcp_tool("schema", {"table": table, "query": query}, db_path=db_path)


def mcp_run_sql(sql: str, *, db_path: Path | None = None) -> dict[str, Any]:
    return call_mcp_tool("database", {"sql": sql}, db_path=db_path)

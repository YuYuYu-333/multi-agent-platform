"""
数据后勤 Agent 工具聚合：管理 KB、schema 检索、只读 SQL、后勤只读、客服内部只读、propose_action。

安全边界：
- 仅 admin 角色可调用；execute_tool 入口统一检查 caller.role
- run_sql 经 MCP database 工具（五道拦截）；search_schema 经 MCP schema 工具（混合检索）
- 写操作只有 propose_action，只写 pending_actions 提案，不改业务表
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.deps import CallerContext
from app.rag.service import search_knowledge
from app.tools.ops_tools import propose_action as ops_propose_action
from app.tools.ops_tools import query_employees as ops_query_employees
from app.tools.ops_tools import query_inventory as ops_query_inventory
from app.tools.ops_tools import query_materials as ops_query_materials
from app.tools.ops_tools import query_shifts as ops_query_shifts
from app.tools.service_internal import query_escalations as internal_query_escalations
from app.tools.service_internal import (
    query_service_stats as internal_query_service_stats,
)
from app.tools.sql_tool import mcp_query_schema, mcp_run_sql

SQL_PREVIEW_ROWS = 50  # 回填给模型的 SQL 结果最多展示 50 行（row_count 仍为完整行数）

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_kb",
            "description": "检索管理知识库（门店运营、排班、库存、物料、考勤等制度），返回带 citation 的知识片段。制度/流程类问题必须先调用。",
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
            "name": "search_schema",
            "description": "按问题检索业务表结构（表名、字段、中文说明、表间关联）。写 SQL 前必须先调用，确认表名和字段名。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "要查询的业务问题或表/字段关键词",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": (
                "执行只读 SQL 并返回 rows 与 query_id（证据编号）。仅允许单条 SELECT/WITH，"
                "只能读业务表，最多 1000 行、5 秒超时。指标口径必须按系统提示词里的定义写。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "单条只读 SELECT 或 WITH 查询",
                    },
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_employees",
            "description": "查询员工（手机号脱敏）。可按门店、岗位、在职状态筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "store_id": {
                        "type": "string",
                        "description": "门店编号，如 S01，可为空",
                    },
                    "position": {
                        "type": "string",
                        "description": "岗位：店长/店员/理货/兼职",
                    },
                    "status": {
                        "type": "string",
                        "description": "在职状态：active 或 resigned，默认 active",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 50",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_shifts",
            "description": "查询排班（带员工姓名、门店名、版本号）。可按门店、日期、员工、班次筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "store_id": {"type": "string", "description": "门店编号，如 S01"},
                    "work_date": {
                        "type": "string",
                        "description": "排班日期 YYYY-MM-DD",
                    },
                    "employee_id": {
                        "type": "string",
                        "description": "员工编号，如 E001",
                    },
                    "shift_type": {
                        "type": "string",
                        "description": "班次：早班/中班/晚班",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 100",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_inventory",
            "description": "查询门店库存（带商品名、品类、安全库存）。 可按门店、商品、是否低于安全库存筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "store_id": {"type": "string", "description": "门店编号"},
                    "product_id": {
                        "type": "string",
                        "description": "商品编号，如 P001",
                    },
                    "low_stock": {
                        "type": "boolean",
                        "description": "为 true 时只返回 quantity < safety_stock 的记录",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 100",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_materials",
            "description": "查询门店物料（带单位、分类、安全库存）。可按门店、分类、是否低于安全库存筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "store_id": {"type": "string", "description": "门店编号"},
                    "category": {
                        "type": "string",
                        "description": "物料分类：包装/清洁/耗材",
                    },
                    "low_stock": {
                        "type": "boolean",
                        "description": "为 true 时只返回低于安全库存的记录",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 100",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_escalations",
            "description": "查询 C 端转人工工单（客服侧内部只读能力），可按状态筛选，并返回各状态总数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "状态：pending/pro cessing/resolved，可为空",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 50",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_service_stats",
            "description": "统计最近 days 天的 C 端会话数、消息数、用户消息数与转人工工单（按状态）。基准日 2026-11-30。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "统计天数，默认 30"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_action",
            "description": (
                "提交待审批变更提案（不直接修改业务表，需管理员审批通过后生效）。action_type 白名单："
                "shift_assign 参数 {shift_id, employee_id}；"
                "inventory_adjust 参数 {inventory_id, delta}；"
                "material_adjust 参数 {material_id, delta}。delta 为整数调整量（正增负减）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action_type": {
                        "type": "string",
                        "enum": ["shift_assign", "inventory_adjust", "material_adjust"],
                        "description": "提案类型",
                    },
                    "params": {
                        "type": "object",
                        "description": "提案参数对象，见工具描述",
                    },
                    "reason": {"type": "string", "description": "提案理由与数据依据"},
                },
                "required": ["action_type", "params", "reason"],
            },
        },
    },
]


def _parse_args(arguments: str | dict) -> dict[str, Any] | None:
    """解析工具参数：必须是 JSON 对象，否则返回 None。"""
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _clean_text(value: Any, max_len: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_len]


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "是"}
    return bool(value)


def _tool_search_kb(args: dict[str, Any]) -> dict[str, Any]:
    query = _clean_text(args.get("query"))
    if not query:
        return {"ok": False, "error": "缺少检索关键词"}
    # 数据后勤只走管理端范围（public + admin），不依赖模型参数
    result = search_knowledge(query, scope="admin", top_k=4)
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


def _tool_search_schema(args: dict[str, Any]) -> dict[str, Any]:
    query = _clean_text(args.get("query"))
    if not query:
        return {"ok": False, "error": "缺少 schema 检索关键词"}
    return mcp_query_schema(query=query)


def _tool_run_sql(args: dict[str, Any]) -> dict[str, Any]:
    sql = _clean_text(args.get("sql"), max_len=4000)
    if not sql:
        return {"ok": False, "error": "缺少 SQL 语句"}
    result = mcp_run_sql(sql)
    if result.get("ok") and len(result.get("rows", [])) > SQL_PREVIEW_ROWS:
        preview = {
            **result,
            "rows": result["rows"][:SQL_PREVIEW_ROWS],
            "rows_truncated": True,
            "note": (
                f"仅展示前 {SQL_PREVIEW_ROWS} 行（完整 row_count={result.get('row_count')}），"
                "请用聚合或 LIMIT 缩小结果"
            ),
        }
        return preview
    return result


def _tool_query_employees(args: dict[str, Any]) -> dict[str, Any]:
    return ops_query_employees(
        store_id=_clean_text(args.get("store_id"), 32),
        position=_clean_text(args.get("position"), 16),
        status=_clean_text(args.get("status"), 16) or "active",
        limit=args.get("limit", 50),
    )


def _tool_query_shifts(args: dict[str, Any]) -> dict[str, Any]:
    return ops_query_shifts(
        store_id=_clean_text(args.get("store_id"), 32),
        work_date=_clean_text(args.get("work_date"), 16),
        employee_id=_clean_text(args.get("employee_id"), 32),
        shift_type=_clean_text(args.get("shift_type"), 16),
        limit=args.get("limit", 100),
    )


def _tool_query_inventory(args: dict[str, Any]) -> dict[str, Any]:
    return ops_query_inventory(
        store_id=_clean_text(args.get("store_id"), 32),
        product_id=_clean_text(args.get("product_id"), 32),
        low_stock=_to_bool(args.get("low_stock", False)),
        limit=args.get("limit", 100),
    )


def _tool_query_materials(args: dict[str, Any]) -> dict[str, Any]:
    return ops_query_materials(
        store_id=_clean_text(args.get("store_id"), 32),
        category=_clean_text(args.get("category"), 16),
        low_stock=_to_bool(args.get("low_stock", False)),
        limit=args.get("limit", 100),
    )


def _tool_query_escalations(args: dict[str, Any]) -> dict[str, Any]:
    return internal_query_escalations(
        status=_clean_text(args.get("status"), 16),
        limit=args.get("limit", 50),
    )


def _tool_query_service_stats(args: dict[str, Any]) -> dict[str, Any]:
    return internal_query_service_stats(days=args.get("days", 30))


def _tool_propose_action(
    caller: CallerContext, args: dict[str, Any], session_id: str | None
) -> dict[str, Any]:
    params = args.get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            return {"ok": False, "error": "params 必须是 JSON 对象"}
    return ops_propose_action(
        _clean_text(args.get("action_type"), 32),
        params,
        _clean_text(args.get("reason"), 500),
        caller,
        session_id,
    )


_SIMPLE_HANDLERS = {
    "search_kb": _tool_search_kb,
    "search_schema": _tool_search_schema,
    "run_sql": _tool_run_sql,
    "query_employees": _tool_query_employees,
    "query_shifts": _tool_query_shifts,
    "query_inventory": _tool_query_inventory,
    "query_materials": _tool_query_materials,
    "query_escalations": _tool_query_escalations,
    "query_service_stats": _tool_query_service_stats,
}


def execute_tool(
    name: str,
    arguments: str | dict[str, Any],
    caller: CallerContext,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """执行一个数据后勤工具调用；非 admin / 参数非法 / 异常都转成结构化错误 dict。"""
    if caller.role != "admin":
        return {"ok": False, "error": "当前身份无法使用数据后勤工具"}
    args = _parse_args(arguments)
    if args is None:
        return {"ok": False, "error": "工具参数不是合法 JSON 对象"}

    try:
        if name == "propose_action":
            return _tool_propose_action(caller, args, session_id)
        handler = _SIMPLE_HANDLERS.get(name)
        if handler is None:
            return {"ok": False, "error": f"未知工具: {name}"}
        return handler(args)
    except (sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError):
        return {"ok": False, "error": "工具执行失败，请稍后再试"}

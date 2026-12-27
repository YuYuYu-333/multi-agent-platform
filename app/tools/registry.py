"""
能力权限注册表（M5.5）：集中声明每个工具允许的角色/上下文、作用域与是否只读。
- customer / admin / internal：平台内 JWT 侧 Agent 可用工具
- api_key：外部只读 API Key 可用工具子集（search_kb / search_schema / run_sql / 后勤只读 4 个）
- 明确禁止 api_key 使用 propose_action、审批、任何写操作、客服内部能力与 C 端工具
"""

from __future__ import annotations

from dataclasses import dataclass

ROLE_CUSTOMER = "customer"
ROLE_ADMIN = "admin"
ROLE_INTERNAL = "internal"
ROLE_API_KEY = "api_key"

API_SCOPES: tuple[str, ...] = ("kb:read", "data:read", "deliveries:read")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    allowed_roles: tuple[str, ...]
    scope: str
    readonly: bool
    api_scopes: tuple[str, ...] = ()
    high_risk: bool = False


TOOL_SPECS: tuple[ToolSpec, ...] = (
    # 知识库检索：各角色按自身 scope 做 ACL；API Key 走 kb:read（kb/search）或 data:read（data/query）
    ToolSpec(
        "search_kb",
        (ROLE_CUSTOMER, ROLE_ADMIN, ROLE_INTERNAL, ROLE_API_KEY),
        "acl",
        True,
        ("kb:read", "data:read"),
    ),
    # C 端客服工具
    ToolSpec("list_products", (ROLE_CUSTOMER,), "customer", True),
    ToolSpec("get_my_orders", (ROLE_CUSTOMER,), "customer", True),
    ToolSpec("get_order_detail", (ROLE_CUSTOMER,), "customer", True),
    ToolSpec("get_logistics", (ROLE_CUSTOMER,), "customer", True),
    ToolSpec("calc_price_difference", (ROLE_CUSTOMER,), "customer", True),
    ToolSpec("create_escalation", (ROLE_CUSTOMER,), "customer", False),
    # 数据后勤只读工具（API Key 可用的只读子集）
    ToolSpec(
        "search_schema", (ROLE_ADMIN, ROLE_API_KEY), "admin", True, ("data:read",)
    ),
    ToolSpec("run_sql", (ROLE_ADMIN, ROLE_API_KEY), "admin", True, ("data:read",)),
    ToolSpec(
        "query_employees", (ROLE_ADMIN, ROLE_API_KEY), "admin", True, ("data:read",)
    ),
    ToolSpec("query_shifts", (ROLE_ADMIN, ROLE_API_KEY), "admin", True, ("data:read",)),
    ToolSpec(
        "query_inventory", (ROLE_ADMIN, ROLE_API_KEY), "admin", True, ("data:read",)
    ),
    ToolSpec(
        "query_materials", (ROLE_ADMIN, ROLE_API_KEY), "admin", True, ("data:read",)
    ),
    # 客服内部只读：不向 API Key 开放
    ToolSpec("query_escalations", (ROLE_ADMIN, ROLE_INTERNAL), "internal", True),
    ToolSpec("query_service_stats", (ROLE_ADMIN, ROLE_INTERNAL), "internal", True),
    # 写操作提案：只给 admin Agent，属于高危，API Key 永远不可用
    ToolSpec("propose_action", (ROLE_ADMIN,), "admin", False, (), True),
)

_SPECS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


def get_spec(name: str) -> ToolSpec | None:
    return _SPECS_BY_NAME.get(name)


def tools_for_role(role: str) -> tuple[ToolSpec, ...]:
    return tuple(spec for spec in TOOL_SPECS if role in spec.allowed_roles)


def _is_api_key_safe(spec: ToolSpec) -> bool:
    return (
        ROLE_API_KEY in spec.allowed_roles
        and spec.readonly
        and not spec.high_risk
        and bool(spec.api_scopes)
    )


API_KEY_READONLY_TOOLS: frozenset[str] = frozenset(
    spec.name for spec in TOOL_SPECS if _is_api_key_safe(spec)
)


def api_key_tool_allowed(name: str) -> bool:
    return name in API_KEY_READONLY_TOOLS


def assert_api_key_tool_allowed(name: str) -> ToolSpec:
    """运行时断言：外部 API Key 上下文只能调用只读白名单工具，否则抛 PermissionError。"""
    spec = get_spec(name)
    if spec is None:
        raise PermissionError(f"未知工具: {name}")
    if not _is_api_key_safe(spec):
        raise PermissionError(f"外部只读 API Key 不允许调用工具: {name}")
    return spec


def tools_for_api_key(
    scopes: tuple[str, ...] | list[str] | set[str],
) -> tuple[ToolSpec, ...]:
    scope_set = set(scopes)
    return tuple(
        spec
        for spec in TOOL_SPECS
        if _is_api_key_safe(spec) and bool(scope_set & set(spec.api_scopes))
    )

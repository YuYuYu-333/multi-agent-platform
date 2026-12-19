"""
知识库可见性范围：ACL 只在检索层生效，不依赖提示词。
"""
from __future__ import annotations

# 三档可见性，目录名必须与 frontmatter.visibility 一致
VISIBILITIES = ("public", "customer", "admin")

# 业务角色/场景 → 可见档位（customer 永远看不到 admin）
SCOPE_VISIBILITIES: dict[str, tuple[str, ...]] = {
    "customer": ("public", "customer"),
    "admin": ("public", "admin"),
    "internal": ("public", "admin"),
}


def allowed_visibilities(scope: str) -> tuple[str, ...]:
    """按调用方范围返回可见档位；未知 scope 直接报错（宁可失败也不放开）。"""
    try:
        return SCOPE_VISIBILITIES[scope]
    except KeyError:
        raise ValueError(f"未知知识库范围: {scope}") from None

"""
模型配置中心：当前档位存 model_settings，每次请求实时读取；切换只允许 config/models.json 里已定义的档位，变更写 audit_logs；后台展示与测试连接永不回显密钥。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from typing import Any

from app.db import get_connection
from app.llm.base import BaseLLM, LLMError
from app.llm.openai_client import OpenAICompatLLM
from app.llm.profiles import (
    default_profiles,
    profile_definitions,
    public_profile_list,
    resolve_profile,
)

ROLE_TO_KEY = {
    "customer": "customer_profile",
    "admin": "admin_profile",
    "fallback": "fallback_profile",
}
KEY_TO_ROLE = {key: role for role, key in ROLE_TO_KEY.items()}
CHANGE_ACTION = "model_profile_change"
MAX_LIMIT = 100


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_current_profiles() -> dict[str, str]:
    """
    返回 {customer/admin/fallback: 档位名}。
    读 model_settings；未设置、值非法或档位未定义时回落 models.json 的 defaults。
    """
    definitions = profile_definitions()
    defaults = default_profiles()
    with closing(get_connection(readonly=True)) as conn:
        rows = {
            r["setting_key"]: r["setting_value"]
            for r in conn.execute(
                "SELECT setting_key, setting_value FROM model_settings"
            ).fetchall()
        }
    current: dict[str, str] = {}
    for role, key in ROLE_TO_KEY.items():
        value = rows.get(key) or ""
        if value not in definitions:
            value = defaults.get(role, "")
        current[role] = value
    return current


def get_profile_name(role: str) -> str:
    """按角色取当前档位名；未知角色按 customer 处理。"""
    normalized = role if role in ("customer", "admin") else "customer"
    return get_current_profiles().get(normalized, "")


def set_profile(
    setting_key: str, profile_name: str, actor_user_id: str
) -> dict[str, Any]:
    """切换某个角色的档位：只允许已定义档位，写 model_settings + audit_logs。"""
    role = KEY_TO_ROLE.get(setting_key)
    if role is None:
        return {
            "ok": False,
            "error": "setting_key 只能是 customer_profile / admin_profile / fallback_profile",
        }
    definitions = profile_definitions()
    if profile_name not in definitions:
        return {
            "ok": False,
            "error": f"只能选择已定义的模型档位: {', '.join(definitions.keys())}",
        }
    before = get_current_profiles().get(role, "")
    now = _now()
    detail = json.dumps(
        {"role": role, "from": before, "to": profile_name}, ensure_ascii=False
    )
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO model_settings (setting_key, setting_value, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(setting_key) DO UPDATE SET "
            "setting_value = excluded.setting_value, "
            "updated_by = excluded.updated_by, "
            "updated_at = excluded.updated_at ",
            (setting_key, profile_name, actor_user_id, now),
        )
        conn.execute(
            "INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, detail_json, created_at) "
            "VALUES (?, ?, 'model_settings', ?, ?, ?) ",
            (actor_user_id, CHANGE_ACTION, setting_key, detail, now),
        )
        conn.commit()
    return {
        "ok": True,
        "setting_key": setting_key,
        "role": role,
        "from": before,
        "to": profile_name,
        "changed": before != profile_name,
        "current": get_current_profiles(),
    }


def list_changes(limit: int = 50) -> list[dict[str, Any]]:
    """档位变更记录（来自 audit_logs，按时间倒序）。"""
    size = max(1, min(int(limit), MAX_LIMIT))
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT audit_id, actor_user_id, target_id, detail_json, created_at "
            "FROM audit_logs WHERE action = ? ORDER BY audit_id DESC LIMIT ? ",
            (CHANGE_ACTION, size),
        ).fetchall()
    changes: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except json.JSONDecodeError:
            detail = {}
        changes.append(
            {
                "audit_id": row["audit_id"],
                "actor_user_id": row["actor_user_id"],
                "setting_key": row["target_id"],
                "role": detail.get("role", ""),
                "from": detail.get("from", ""),
                "to": detail.get("to", ""),
                "created_at": row["created_at"],
            }
        )
    return changes


def get_overview() -> dict[str, Any]:
    """后台模型配置页总览：不含任何密钥。"""
    return {
        "profiles": public_profile_list(),
        "current": get_current_profiles(),
        "defaults": default_profiles(),
    }


def _build_profile_llm(profile_name: str) -> BaseLLM:
    resolved = resolve_profile(profile_name)
    return OpenAICompatLLM(
        model=resolved["model"],
        api_key=resolved["api_key"],
        base_url=resolved["base_url"],
    )


def test_connection(
    profile_name: str,
    *,
    llm_factory: Callable[[str], BaseLLM] | None = None,
) -> dict[str, Any]:
    """发一条极小请求验证档位可用；返回的 model/错误信息不含密钥。"""
    definitions = profile_definitions()
    if profile_name not in definitions:
        return {
            "ok": False,
            "profile": profile_name,
            "error": f"未定义的模型档位: {profile_name}",
        }
    builder = llm_factory or _build_profile_llm
    started = time.monotonic()
    try:
        llm = builder(profile_name)
        used_model = ""
        for event in llm.stream_chat(
            [{"role": "user", "content": "ping，只回复 ok"}], tools=None
        ):
            if event["type"] == "turn_end":
                used_model = event["turn"].model or ""
    except LLMError as exc:
        return {"ok": False, "profile": profile_name, "error": str(exc) or "连接失败"}
    except Exception:  # noqa: BLE001 —— 测试连接不因异常抛 500
        return {"ok": False, "profile": profile_name, "error": "连接失败"}
    latency_ms = int((time.monotonic() - started) * 1000)
    return {
        "ok": True,
        "profile": profile_name,
        "model": used_model or str(definitions[profile_name].get("model") or ""),
        "latency_ms": latency_ms,
    }

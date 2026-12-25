"""
模型档位定义：读取 config/models.json，从 settings 解析 env 变量（不向外暴露密钥）。
"""

from __future__ import annotations

import json
from typing import Any

from app.config import settings
from app.llm.base import LLMError


def load_models_config() -> dict[str, Any]:
    """读取 config/models.json（每次实时读，改文件无需重启）。"""
    return json.loads(settings.models_config_path.read_text(encoding="utf-8"))


def profile_definitions() -> dict[str, dict[str, Any]]:
    return dict(load_models_config().get("profiles", {}))


def default_profiles() -> dict[str, str]:
    """models.json 里的默认角色→档位映射。"""
    return {
        str(role): str(name)
        for role, name in load_models_config().get("defaults", {}).items()
    }


def _env_value(env_name: str) -> str:
    """按 env 变量名从 settings 取值（settings 字段名 = env 名小写）。"""
    if not env_name:
        return ""
    return str(getattr(settings, env_name.lower(), "") or "")


def resolve_profile(profile_name: str) -> dict[str, str]:
    """把档位名解析成 {name, model, api_key, base_url}；未定义或未配置抛 LLMError。"""
    profiles = profile_definitions()
    if profile_name not in profiles:
        raise LLMError(f"未定义的模型档位: {profile_name}")
    profile = profiles[profile_name]
    model = str(profile.get("model") or "")
    base_url = _env_value(str(profile.get("base_url_env") or ""))
    key_env = str(profile.get("api_key_env") or "")
    api_key = _env_value(key_env) if key_env else "local-no-key"
    if not model:
        raise LLMError(f"档位 {profile_name} 未配置模型名")
    if not base_url:
        raise LLMError(f"档位 {profile_name} 的 base_url 未配置")
    if not api_key:
        raise LLMError(f"档位 {profile_name} 的 api_key 未配置")
    return {
        "name": profile_name,
        "model": model,
        "api_key": api_key,
        "base_url": base_url,
    }


def public_profile_list() -> list[dict[str, Any]]:
    """后台展示用档位列表：只给档位名/模型/env 变量名/是否已配置，绝不回显密钥或 URL 值。"""
    data = load_models_config()
    items: list[dict[str, Any]] = []
    for name, profile in data.get("profiles", {}).items():
        base_url_env = str(profile.get("base_url_env") or "")
        key_env = str(profile.get("api_key_env") or "")
        base_ok = bool(_env_value(base_url_env))
        key_ok = bool(_env_value(key_env)) if key_env else True
        items.append(
            {
                "name": name,
                "model": str(profile.get("model") or ""),
                "base_url_env": base_url_env,
                "api_key_env": key_env,
                "configured": base_ok and key_ok,
            }
        )
    return items

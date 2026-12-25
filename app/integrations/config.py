"""
外部接入配置读取：config/integrations.json（连接器与入站 source 定义，不含任何密钥）。
密钥/URL 只在 .env，由这里按配置里的环境变量名转成 settings 字段读取。
"""

from __future__ import annotations

import json
from typing import Any

from app.config import ROOT, settings

DEFAULT_CONFIG_PATH = ROOT / "config" / "integrations.json"
EMPTY_CONFIG: dict[str, Any] = {
    "default_connector": "local_mock",
    "connectors": {},
    "inbound_sources": {},
}


def config_path():
    return getattr(settings, "integrations_config_path", DEFAULT_CONFIG_PATH)


def load_integrations_config() -> dict[str, Any]:
    """读取接入配置；文件缺失或非法时返回空结构（不抛异常，调用方按“未配置”处理）。"""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(EMPTY_CONFIG)
    if not isinstance(data, dict):
        return dict(EMPTY_CONFIG)
    data.setdefault("default_connector", "local_mock")
    data.setdefault("connectors", {})
    data.setdefault("inbound_sources", {})
    return data


def env_value(env_name: str) -> str:
    """
    按环境变量名取 settings 里对应的值（settings 字段名 = 环境变量名小写）。
    """
    if not env_name:
        return ""
    return str(getattr(settings, env_name.lower(), "") or "")


def get_connector_config(name: str) -> dict[str, Any] | None:
    return load_integrations_config()["connectors"].get(name)


def get_source_def(source: str) -> dict[str, Any] | None:
    return load_integrations_config()["inbound_sources"].get(source)


def public_connectors() -> list[dict[str, Any]]:
    """
    管理端可见的连接器信息：只含名称/类型/启用状态/产物类型，不含任何 URL 或密钥。
    """
    connectors = load_integrations_config()["connectors"]
    items: list[dict[str, Any]] = []
    for name, item in connectors.items():
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "name": name,
                "type": str(item.get("type") or ""),
                "enabled": bool(item.get("enabled", False)),
                "artifact_types": list(item.get("artifact_types") or []),
            }
        )
    return items

"""
应用配置：所有环境变量统一从这里读取，其他模块不直接碰 os.environ。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]

# 加载项目根目录的 .env（文件不存在也不会报错；真实密钥永远不提交仓库）
load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    app_env: str
    db_path: Path
    models_config_path: Path
    integrations_config_path: Path
    jwt_expire_minutes: int
    deepseek_base_url: str
    ollama_base_url: str
    siliconflow_base_url: str
    # 敏感字段 repr=False：防止 settings 被意外打进日志
    jwt_secret: str = field(repr=False)
    deepseek_api_key: str = field(repr=False)
    siliconflow_api_key: str = field(repr=False)
    redis_url: str = field(repr=False)
    integration_webhook_url: str = field(repr=False)
    integration_webhook_secret: str = field(repr=False)
    erp_webhook_secret: str = field(repr=False)
    crm_webhook_secret: str = field(repr=False)


def load_settings() -> Settings:
    # DB_PATH 允许写相对路径，统一解析成项目根目录下的绝对路径
    db_value = os.getenv("DB_PATH", "data/app.db")
    db_path = Path(db_value)
    if not db_path.is_absolute():
        db_path = ROOT / db_path

    return Settings(
        app_env=os.getenv("APP_ENV", "local"),
        db_path=db_path,
        models_config_path=ROOT / "config" / "models.json",
        integrations_config_path=ROOT / "config" / "integrations.json",
        jwt_expire_minutes=int(os.getenv("JWT_EXPIRE_MINUTES", "120")),
        deepseek_base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
        siliconflow_base_url=os.getenv(
            "SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1"
        ),
        jwt_secret=os.getenv("JWT_SECRET", ""),
        deepseek_api_key=os.getenv("DEEPSEEK_API_KEY", ""),
        siliconflow_api_key=os.getenv("SILICONFLOW_API_KEY", ""),
        redis_url=os.getenv("REDIS_URL", ""),
        integration_webhook_url=os.getenv("INTEGRATION_WEBHOOK_URL", ""),
        integration_webhook_secret=os.getenv("INTEGRATION_WEBHOOK_SECRET", ""),
        erp_webhook_secret=os.getenv("ERP_WEBHOOK_SECRET", ""),
        crm_webhook_secret=os.getenv("CRM_WEBHOOK_SECRET", ""),
    )


# 全局唯一配置实例；测试里需要换配置时可直接 reload 或 monkeypatch
settings = load_settings()

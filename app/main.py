"""
FastAPI 应用入口：当前提供健康检查，后续按阶段挂载认证 / 对话 / 管理路由。
"""

from __future__ import annotations

from fastapi import FastAPI

from app.config import settings
from app.db import check_db

app = FastAPI(title="多智能体 AI 服务平台", version="0.1.0")


@app.get("/health")
def health() -> dict:
    """健康检查：服务存活 + 演示数据库可读。"""
    db = check_db()
    return {
        "status": "ok" if db["ok"] else "degraded",
        "env": settings.app_env,
        "db": db,
    }

"""FastAPI
  应用入口：中间件、健康检查与路由挂载。"""
from __future__ import annotations

from fastapi import FastAPI

from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.chat import admin_router as chat_admin_router
from app.api.chat import customer_router as chat_customer_router
from app.config import settings
from app.db import check_db
from app.observability import RequestIdMiddleware

app = FastAPI(title="多智能体 AI 服务平台", version="0.1.0")
app.add_middleware(RequestIdMiddleware)


@app.get("/health")
def health() -> dict:
    """健康检查：服务存活 + 演示数据库可读。"""
    db = check_db()
    return {
        "status": "ok" if db["ok"] else "degraded",
        "env": settings.app_env,
        "db": db,
    }


app.include_router(auth_router)
app.include_router(chat_customer_router)
app.include_router(chat_admin_router)
app.include_router(admin_router)

"""
FastAPI 应用入口：中间件、健康检查与路由挂载。
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from app.api.admin import router as admin_router
from app.api.api_keys import router as api_keys_router
from app.api.approval import router as approval_router
from app.api.auth import router as auth_router
from app.api.chat import admin_router as chat_admin_router
from app.api.chat import customer_router as chat_customer_router
from app.api.inbound_webhook import router as inbound_webhook_router
from app.api.integration_v1 import router as integration_v1_router
from app.api.integrations_admin import router as integrations_admin_router
from app.api.models import router as models_router
from app.api.traces import router as traces_router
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


@app.get("/ready")
def ready() -> dict:
    """就绪检查：数据库可读才算 ready，否则 503。"""
    db = check_db()
    if not db["ok"]:
        raise HTTPException(status_code=503, detail="数据库未就绪")
    return {"status": "ready", "db": db}


app.include_router(auth_router)
app.include_router(chat_customer_router)
app.include_router(chat_admin_router)
app.include_router(admin_router)
app.include_router(api_keys_router)
app.include_router(integration_v1_router)
app.include_router(integrations_admin_router)
app.include_router(inbound_webhook_router)
app.include_router(approval_router)
app.include_router(models_router)
app.include_router(traces_router)

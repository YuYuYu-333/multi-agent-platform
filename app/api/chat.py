"""
双端对话路由：角色隔离由路由级依赖保证。
customer 路由仅 role=customer；admin 路由仅 role=admin。
M2：C 端会话 CRUD + /api/chat/customer/stream SSE 流式对话。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agents.customer_service.agent import run_customer_agent
from app.agents.supervisor.graph import run_supervisor
from app.db import get_connection
from app.deps import CallerContext, require_admin, require_customer
from app.llm.base import BaseLLM
from app.llm.router import build_llm_for
from app.services.tracing import wrap_event_stream

customer_router = APIRouter(
    prefix="/api/chat/customer",
    tags=["chat-customer"],
    dependencies=[Depends(require_customer)],
)

admin_router = APIRouter(
    prefix="/api/chat/admin",
    tags=["chat-admin"],
    dependencies=[Depends(require_admin)],
)

CustomerCaller = Annotated[CallerContext, Depends(require_customer)]
AdminCaller = Annotated[CallerContext, Depends(require_admin)]

# 测试注入点：默认返回 None，表示由 agent 按配置构造真实 LLM
customer_llm_factory: Callable[[], BaseLLM | None] = lambda: None
admin_llm_factory: Callable[[], BaseLLM | None] = lambda: None
admin_child_llm_factory: Callable[[str], BaseLLM | None] = lambda agent: None


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


class CreateSessionRequest(BaseModel):
    title: str | None = Field(default=None, max_length=60)


class StreamRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64)


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _create_session(
    conn, user_id: str, title: str | None = None, channel: str = "customer"
) -> dict:
    """建一个会话并返回给前端；不在这里 commit，由调用方统一提交。"""
    session_id = f"SESS{uuid.uuid4().hex[:10].upper()}"
    now = _now()
    clean_title = (title or "").strip()[:60] or "新会话"
    conn.execute(
        "INSERT INTO chat_sessions (session_id, user_id, channel, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ",
        (session_id, user_id, channel, clean_title, now, now),
    )
    return {
        "session_id": session_id,
        "title": clean_title,
        "channel": channel,
        "created_at": now,
        "updated_at": now,
    }


def _get_owned_session(conn, session_id: str, user_id: str, channel: str = "customer"):
    """取当前用户的指定端会话；不存在或不属于本人一律当不存在。"""
    return conn.execute(
        "SELECT session_id, title, created_at, updated_at FROM chat_sessions "
        "WHERE session_id = ? AND user_id = ? AND channel = ? ",
        (session_id, user_id, channel),
    ).fetchone()


def _sse_format(event: dict) -> str:
    """统一 SSE 帧格式：data: <json> + 空行。"""
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# C 端接口
# ---------------------------------------------------------------------------


@customer_router.get("/ping")
def customer_ping(caller: CustomerCaller) -> dict:
    """占位连通性接口，用于验证 C 端隔离"""
    return {"ok": True, "scope": "customer", "user_id": caller.user_id}


@customer_router.post("/sessions", status_code=status.HTTP_201_CREATED)
def create_session(
    body: CreateSessionRequest,
    caller: CustomerCaller,
) -> dict:
    with closing(get_connection()) as conn:
        session = _create_session(conn, caller.user_id, body.title)
        conn.commit()
    return {"ok": True, "session": session}


@customer_router.get("/sessions")
def list_sessions(caller: CustomerCaller) -> dict:
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT s.session_id, s.title, s.created_at, s.updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.session_id) AS message_count "
            "FROM chat_sessions s "
            "WHERE s.user_id = ? AND s.channel = 'customer' "
            "ORDER BY s.updated_at DESC LIMIT 50 ",
            (caller.user_id,),
        ).fetchall()
    sessions = [
        {
            "session_id": r["session_id"],
            "title": r["title"],
            "message_count": r["message_count"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]
    return {"ok": True, "sessions": sessions}


@customer_router.get("/sessions/{session_id}/messages")
def list_messages(
    session_id: str,
    caller: CustomerCaller,
) -> dict:
    with closing(get_connection(readonly=True)) as conn:
        session = _get_owned_session(conn, session_id, caller.user_id)
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="会话不存在")
        rows = conn.execute(
            "SELECT message_id, role, content, agent, model, created_at "
            "FROM chat_messages WHERE session_id = ? "
            "ORDER BY created_at, rowid ",
            (session_id,),
        ).fetchall()
    return {
        "ok": True,
        "session": {
            "session_id": session["session_id"],
            "title": session["title"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
        },
        "messages": [
            {
                "message_id": r["message_id"],
                "role": r["role"],
                "content": r["content"],
                "agent": r["agent"],
                "model": r["model"],
                "created_at": r["created_at"],
            }
            for r in rows
        ],
    }


@customer_router.post("/stream")
def chat_stream(
    body: StreamRequest,
    caller: CustomerCaller,
) -> StreamingResponse:
    """流式对话：请求体带 session_id（不传则自动建会话）和 message，响应为 SSE。"""
    message = body.message.strip()
    if not message:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="消息不能为空")

    session_id = (body.session_id or "").strip()
    with closing(get_connection()) as conn:
        if session_id:
            if _get_owned_session(conn, session_id, caller.user_id) is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="会话不存在")
        else:
            # 未指定会话时自动建一个，标题取首条消息前 30 字
            conn.execute("PRAGMA foreign_keys = ON")
            session_id = _create_session(conn, caller.user_id, message[:30])[
                "session_id"
            ]
            conn.commit()

    llm = customer_llm_factory() or build_llm_for("customer")

    def event_stream() -> Iterator[str]:
        # 框架无关的 agent 事件 → SSE 帧；客户端断开时生成器会被关闭
        events = run_customer_agent(caller, session_id, message, llm=llm)
        for event in wrap_event_stream(
            events,
            request_id=caller.request_id,
            user_id=caller.user_id,
            role=caller.role,
            endpoint="/api/chat/customer/stream",
            agent="customer_service",
            llm=llm,
        ):
            yield _sse_format(event)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关掉反向代理缓冲，保证逐字推送
        },
    )


# ---------------------------------------------------------------------------
# 管理端接口（Supervisor 主管编排）
# ---------------------------------------------------------------------------


@admin_router.get("/ping")
def admin_chat_ping(caller: AdminCaller) -> dict:
    """占位连通性接口，用于验证管理端隔离"""
    return {"ok": True, "scope": "admin", "user_id": caller.user_id}


@admin_router.post("/sessions", status_code=status.HTTP_201_CREATED)
def admin_create_session(
    body: CreateSessionRequest,
    caller: AdminCaller,
) -> dict:
    with closing(get_connection()) as conn:
        session = _create_session(conn, caller.user_id, body.title, channel="admin")
        conn.commit()
    return {"ok": True, "session": session}


@admin_router.get("/sessions")
def admin_list_sessions(caller: AdminCaller) -> dict:
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT s.session_id, s.title, s.created_at, s.updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.session_id) AS message_count "
            "FROM chat_sessions s "
            "WHERE s.user_id = ? AND s.channel = 'admin' "
            "ORDER BY s.updated_at DESC LIMIT 50 ",
            (caller.user_id,),
        ).fetchall()
    sessions = [
        {
            "session_id": r["session_id"],
            "title": r["title"],
            "message_count": r["message_count"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]
    return {"ok": True, "sessions": sessions}


@admin_router.get("/sessions/{session_id}/messages")
def admin_list_messages(
    session_id: str,
    caller: AdminCaller,
) -> dict:
    with closing(get_connection(readonly=True)) as conn:
        session = _get_owned_session(conn, session_id, caller.user_id, channel="admin")
        if session is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="会话不存在")
        rows = conn.execute(
            "SELECT message_id, role, content, agent, model, created_at "
            "FROM chat_messages WHERE session_id = ? "
            "ORDER BY created_at, rowid ",
            (session_id,),
        ).fetchall()
    return {
        "ok": True,
        "session": {
            "session_id": session["session_id"],
            "title": session["title"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
        },
        "messages": [
            {
                "message_id": r["message_id"],
                "role": r["role"],
                "content": r["content"],
                "agent": r["agent"],
                "model": r["model"],
                "created_at": r["created_at"],
            }
            for r in rows
        ],
    }


@admin_router.post("/stream")
def admin_chat_stream(
    body: StreamRequest,
    caller: AdminCaller,
) -> StreamingResponse:
    """管理端流式对话：SSE 调用 Supervisor（路由/调度/汇总/降级）。"""
    message = body.message.strip()
    if not message:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="消息不能为空")

    session_id = (body.session_id or "").strip()
    with closing(get_connection()) as conn:
        if session_id:
            if (
                _get_owned_session(conn, session_id, caller.user_id, channel="admin")
                is None
            ):
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="会话不存在")
        else:
            # 未指定会话时自动建一个管理端会话，标题取首条消息前 30 字
            conn.execute("PRAGMA foreign_keys = ON")
            session_id = _create_session(
                conn, caller.user_id, message[:30], channel="admin"
            )["session_id"]
            conn.commit()

    llm = admin_llm_factory() or build_llm_for("admin")
    child_factory = admin_child_llm_factory

    def event_stream() -> Iterator[str]:
        events = run_supervisor(
            caller,
            session_id,
            message,
            llm=llm,
            child_llm_factory=child_factory,
        )
        for event in wrap_event_stream(
            events,
            request_id=caller.request_id,
            user_id=caller.user_id,
            role=caller.role,
            endpoint="/api/chat/admin/stream",
            agent="supervisor",
            llm=llm,
        ):
            yield _sse_format(event)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关掉反向代理缓冲，保证逐字推送
        },
    )

"""
只读 API Key 服务（M5.5）：生成 / 哈希存储 / 校验 / scope / 吊销。
- 格式 mak_<key_id>_<随机串>；明文只在创建响应返回一次
- DB 只存 key_id + sha256(完整 key) + scopes + rate_limit_rpm + 状态与时间
- 创建 / 吊销写 audit_logs
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any

from app.db import get_connection
from app.deps import CallerContext
from app.tools.registry import API_SCOPES

KEY_PREFIX = "mak_"
DEFAULT_RATE_LIMIT_RPM = 30
MAX_RATE_LIMIT_RPM = 600


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _fail(code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error}


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _audit(
    conn,
    actor_user_id: str,
    action: str,
    key_id: str,
    detail: dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO audit_logs(actor_user_id, action, target_type, target_id, detail_json, created_at) "
        "VALUES (?, ?, 'api_key', ?, ?, ?) ",
        (actor_user_id, action, key_id, json.dumps(detail, ensure_ascii=False), now),
    )


def _row_to_key(row) -> dict[str, Any]:
    return {
        "key_id": row["key_id"],
        "name": row["name"],
        "key_prefix": f"{KEY_PREFIX}{row['key_id']}_",
        "scopes": [s for s in str(row["scopes"] or "").split(",") if s],
        "rate_limit_rpm": int(row["rate_limit_rpm"]),
        "is_active": bool(row["is_active"]),
        "created_by": row["created_by"] or "",
        "created_at": row["created_at"],
        "last_used_at": row["last_used_at"] or "",
        "revoked_at": row["revoked_at"] or "",
    }


def create_api_key(
    caller: CallerContext,
    name: str,
    scopes: list[str] | tuple[str, ...],
    rate_limit_rpm: int = DEFAULT_RATE_LIMIT_RPM,
) -> dict[str, Any]:
    """创建 API Key；明文 api_key 只在本次返回。"""
    if caller.role != "admin":
        return _fail("forbidden", "只有管理员可以创建 API Key")
    clean_name = (name or "").strip()
    if not clean_name:
        return _fail("invalid_name", "请填写 API Key 名称")
    if len(clean_name) > 100:
        return _fail("invalid_name", "名称过长（最多 100 字）")
    if not isinstance(scopes, (list, tuple, set)):
        return _fail("invalid_scopes", "scopes 必须是列表")
    clean_scopes = sorted({str(item).strip() for item in scopes if str(item).strip()})
    if not clean_scopes:
        return _fail("invalid_scopes", "至少选择一个 scope")
    unknown = [item for item in clean_scopes if item not in API_SCOPES]
    if unknown:
        return _fail(
            "invalid_scopes",
            f"未知 scope: {','.join(unknown)}（允许: {'/'.join(API_SCOPES)}）",
        )
    if isinstance(rate_limit_rpm, bool) or not isinstance(rate_limit_rpm, int):
        return _fail("invalid_rate_limit", "rate_limit_rpm 必须是整数")
    if rate_limit_rpm < 1 or rate_limit_rpm > MAX_RATE_LIMIT_RPM:
        return _fail(
            "invalid_rate_limit",
            f"rate_limit_rpm 必须在 1~{MAX_RATE_LIMIT_RPM} 之间",
        )

    key_id = f"k{secrets.token_hex(4)}"
    raw_key = f"{KEY_PREFIX}{key_id}_{secrets.token_urlsafe(24)}"
    key_hash = hash_api_key(raw_key)
    now = _now()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO api_keys (key_id, name, key_hash, scopes, rate_limit_rpm, "
            "is_active, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?) ",
            (
                key_id,
                clean_name,
                key_hash,
                ",".join(clean_scopes),
                rate_limit_rpm,
                caller.user_id,
                now,
            ),
        )
        _audit(
            conn,
            caller.user_id,
            "api_key_created",
            key_id,
            {
                "name": clean_name,
                "scopes": clean_scopes,
                "rate_limit_rpm": rate_limit_rpm,
            },
            now,
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        return _fail("db_error", "创建 API Key 失败，请稍后重试")
    finally:
        conn.close()
    return {
        "ok": True,
        "key_id": key_id,
        "api_key": raw_key,
        "name": clean_name,
        "scopes": clean_scopes,
        "rate_limit_rpm": rate_limit_rpm,
        "is_active": True,
        "created_at": now,
        "message": "API Key 明文仅本次返回，请立即保存；平台只存哈希，无法再次查看",
    }


def list_api_keys() -> dict[str, Any]:
    """列出所有 API Key（不含明文与哈希）。"""
    with closing(get_connection(readonly=True)) as conn:
        rows = conn.execute(
            "SELECT * FROM api_keys ORDER BY created_at DESC, key_id DESC"
        ).fetchall()
    return {"total": len(rows), "items": [_row_to_key(row) for row in rows]}


def revoke_api_key(key_id: str, caller: CallerContext) -> dict[str, Any]:
    """吊销 API Key（立即失效）；重复吊销幂等返回。"""
    if caller.role != "admin":
        return _fail("forbidden", "只有管理员可以吊销 API Key")
    now = _now()
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_id = ? ", (key_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return _fail("not_found", "API Key 不存在")
        if not row["is_active"]:
            conn.rollback()
            return {
                "ok": True,
                "already_revoked": True,
                "key": _row_to_key(row),
                "message": "API Key 已吊销",
            }
        conn.execute(
            "UPDATE api_keys SET is_active = 0, revoked_at = ? WHERE key_id = ? ",
            (now, key_id),
        )
        _audit(
            conn, caller.user_id, "api_key_revoked", key_id, {"name": row["name"]}, now
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_id = ? ", (key_id,)
        ).fetchone()
    except sqlite3.Error:
        conn.rollback()
        return _fail("db_error", "吊销 API Key 失败，请稍后重试")
    finally:
        conn.close()
    return {
        "ok": True,
        "already_revoked": False,
        "key": _row_to_key(row),
        "message": "API Key 已吊销，立即失效",
    }


def authenticate_api_key(raw_key: str) -> dict[str, Any] | None:
    """校验明文 key：解析 key_id → 取哈希 → hmac.compare_digest。无效返回 None。"""
    text = (raw_key or "").strip()
    if not text.startswith(KEY_PREFIX):
        return None
    key_id, sep, secret = text[len(KEY_PREFIX) :].partition("_")
    if not key_id or not sep or not secret:
        return None
    with closing(get_connection(readonly=True)) as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_id = ? ", (key_id,)
        ).fetchone()
    if row is None:
        return None
    if not hmac.compare_digest(str(row["key_hash"]), hash_api_key(text)):
        return None
    return {
        "key_id": row["key_id"],
        "name": row["name"],
        "scopes": [s for s in str(row["scopes"] or "").split(",") if s],
        "rate_limit_rpm": int(row["rate_limit_rpm"]),
        "is_active": bool(row["is_active"]),
    }


def touch_last_used(key_id: str) -> None:
    """有效调用后更新最近使用时间（失败静默，不影响请求）。"""
    try:
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE key_id = ? ",
                (_now(), key_id),
            )
            conn.commit()
    except sqlite3.Error:
        return

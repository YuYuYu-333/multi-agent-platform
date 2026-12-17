"""
SQLite连接工具：统一行工厂、外键开关，以及健康检查。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app.config import settings


def get_connection(db_path: Path | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    """获取数据库连接。
    readonly=True 时用 SQLite URI 的 mode=ro 打开（后续 SQL 查询工具的只读层依赖它）。
    """
    path = Path(db_path) if db_path is not None else settings.db_path

    if readonly:
        # 只读模式：文件不存在会直接抛 OperationalError，不会悄悄建空库
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, check_same_thread=False)

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def check_db(db_path: Path | None = None) -> dict:
    """健康检查：库文件存在且关键表可读，返回订单数 / 账号数概要。"""
    path = Path(db_path) if db_path is not None else settings.db_path
    if not path.exists():
        return {"ok": False, "error": "database file not found"}

    try:
        conn = get_connection(path, readonly=True)
        try:
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"ok": False, "error": str(exc)}

    return {"ok": True, "orders": orders, "users": users}

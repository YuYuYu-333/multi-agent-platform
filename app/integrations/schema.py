"""
M5.5 外部接入平台表：deliveries / webhook_events / api_keys。
建表 DDL 与 scripts/schema.sql 保持一致；ensure_integration_tables 供已有库迁移与测试夹具调用（幂等）。
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

from app.db import get_connection

INTEGRATION_TABLES = ("deliveries", "webhook_events", "api_keys")

INTEGRATION_DDL = """
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id      TEXT PRIMARY KEY,
    artifact_type    TEXT NOT NULL CHECK
(artifact_type IN ('ticket', 'todo', 'table_row')),
    source_type      TEXT NOT NULL,
    source_id        TEXT NOT NULL,
    connector        TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL CHECK
(status IN ('queued', 'delivering', 'delivered', 'failed')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    latency_ms       INTEGER,
    request_id       TEXT,
    created_at       TEXT NOT NULL,
    delivered_at     TEXT
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL,
    source        TEXT NOT NULL,
    event_type    TEXT NOT NULL,
    signature_ok  INTEGER NOT NULL CHECK
(signature_ok IN (0, 1)),
    payload_json  TEXT,
    request_id    TEXT,
    received_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    key_id          TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    key_hash        TEXT NOT NULL UNIQUE,
    scopes          TEXT NOT NULL,
    rate_limit_rpm  INTEGER NOT NULL DEFAULT 30,
    is_active       INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_by      TEXT REFERENCES users(user_id),
    created_at      TEXT NOT NULL,
    last_used_at    TEXT,
    revoked_at      TEXT
);

CREATE INDEX IF NOT EXISTS
idx_deliveries_status      ON
deliveries(status);
CREATE INDEX IF NOT EXISTS
idx_deliveries_source      ON
deliveries(source_type, source_id);
CREATE INDEX IF NOT EXISTS
idx_webhook_events_time    ON
webhook_events(received_at);
CREATE UNIQUE INDEX IF NOT EXISTS
idx_webhook_events_accepted
    ON webhook_events(event_id) WHERE
signature_ok = 1;
CREATE INDEX IF NOT EXISTS
idx_api_keys_hash          ON
api_keys(key_hash);
"""


def ensure_integration_tables(db_path: Path | None = None) -> list[str]:
    """幂等建表；返回本次实际新建的表名（已存在则不在返回列表里）。"""
    with closing(get_connection(db_path)) as conn:
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        conn.executescript(INTEGRATION_DDL)
        conn.commit()
    return [name for name in INTEGRATION_TABLES if name not in existing]

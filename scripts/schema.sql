-- 多智能体 AI 服务平台 · 统一数据库 schema（SQLite）
-- 业务数据 12 张表 + 平台数据 12 张表（含 M5.5 的 deliveries / webhook_events / api_keys），字段说明见 docs/数据模型.md

PRAGMA foreign_keys = ON;

-- ===================== 业务数据 =====================

CREATE TABLE stores (
    store_id    TEXT PRIMARY KEY,
    store_name  TEXT NOT NULL,
    region      TEXT NOT NULL,
    city        TEXT NOT NULL,
    opened_at   TEXT NOT NULL
);

CREATE TABLE products (
    product_id        TEXT PRIMARY KEY,
    product_name      TEXT NOT NULL,
    category          TEXT NOT NULL,
    list_price_cents  INTEGER NOT NULL CHECK (list_price_cents >= 0),
    spec              TEXT,
    status            TEXT NOT NULL DEFAULT 'on_sale'
                      CHECK (status IN ('on_sale', 'off_sale'))
);

CREATE TABLE customers (
    customer_id    TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    phone          TEXT UNIQUE,
    registered_at  TEXT NOT NULL,
    member_level   TEXT NOT NULL DEFAULT '普通'
                   CHECK (member_level IN ('普通', '银卡', '金卡', '黑金'))
);

CREATE TABLE orders (
    order_id            TEXT PRIMARY KEY,
    order_no            TEXT NOT NULL UNIQUE,
    customer_id         TEXT NOT NULL REFERENCES customers(customer_id),
    store_id            TEXT REFERENCES stores(store_id),
    channel             TEXT NOT NULL
                        CHECK (channel IN ('mini_program', 'app', 'store', 'meituan', 'jd')),
    status              TEXT NOT NULL
                        CHECK (status IN ('pending_payment', 'paid', 'shipped', 'delivered',
                                          'completed', 'cancelled', 'refund_pending', 'refunded')),
    created_at          TEXT NOT NULL,
    paid_at             TEXT,
    completed_at        TEXT,
    total_amount_cents  INTEGER NOT NULL CHECK (total_amount_cents >= 0),
    discount_cents      INTEGER NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
    recipient_phone     TEXT
);

CREATE TABLE order_items (
    item_id              TEXT PRIMARY KEY,
    order_id             TEXT NOT NULL REFERENCES orders(order_id),
    product_id           TEXT NOT NULL REFERENCES products(product_id),
    quantity             INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_cents     INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    amount_cents         INTEGER NOT NULL CHECK (amount_cents >= 0),
    refunded             INTEGER NOT NULL DEFAULT 0 CHECK (refunded IN (0, 1)),
    refund_amount_cents  INTEGER NOT NULL DEFAULT 0 CHECK (refund_amount_cents >= 0)
);

CREATE TABLE shipments (
    shipment_id  TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
    carrier      TEXT NOT NULL,
    tracking_no  TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL
                 CHECK (status IN ('pending', 'picked_up', 'in_transit',
                                   'out_for_delivery', 'delivered', 'exception')),
    shipped_at   TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE shipment_events (
    event_id     TEXT PRIMARY KEY,
    shipment_id  TEXT NOT NULL REFERENCES shipments(shipment_id),
    event_time   TEXT NOT NULL,
    location     TEXT NOT NULL,
    description  TEXT NOT NULL
);

CREATE TABLE after_sales_tickets (
    ticket_id    TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL REFERENCES orders(order_id),
    customer_id  TEXT NOT NULL REFERENCES customers(customer_id),
    type         TEXT NOT NULL CHECK (type IN ('refund', 'return', 'exchange', 'price_diff')),
    reason       TEXT,
    status       TEXT NOT NULL CHECK (status IN ('open', 'processing', 'resolved', 'rejected')),
    created_at   TEXT NOT NULL,
    resolved_at  TEXT
);

CREATE TABLE employees (
    employee_id  TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    store_id     TEXT NOT NULL REFERENCES stores(store_id),
    position     TEXT NOT NULL CHECK (position IN ('店长', '店员', '理货', '兼职')),
    phone        TEXT,
    hired_at     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'resigned'))
);

CREATE TABLE shifts (
    shift_id     TEXT PRIMARY KEY,
    store_id     TEXT NOT NULL REFERENCES stores(store_id),
    employee_id  TEXT NOT NULL REFERENCES employees(employee_id),
    work_date    TEXT NOT NULL,
    shift_type   TEXT NOT NULL CHECK (shift_type IN ('早班', '中班', '晚班')),
    start_time   TEXT NOT NULL,
    end_time     TEXT NOT NULL,
    version      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (store_id, work_date, shift_type)
);

CREATE TABLE inventory (
    inventory_id  TEXT PRIMARY KEY,
    store_id      TEXT NOT NULL REFERENCES stores(store_id),
    product_id    TEXT NOT NULL REFERENCES products(product_id),
    quantity      INTEGER NOT NULL CHECK (quantity >= 0),
    safety_stock  INTEGER NOT NULL CHECK (safety_stock >= 0),
    updated_at    TEXT NOT NULL,
    UNIQUE (store_id, product_id)
);

CREATE TABLE materials (
    material_id   TEXT PRIMARY KEY,
    store_id      TEXT NOT NULL REFERENCES stores(store_id),
    name          TEXT NOT NULL,
    category      TEXT NOT NULL CHECK (category IN ('包装', '清洁', '耗材')),
    unit          TEXT NOT NULL,
    quantity      INTEGER NOT NULL CHECK (quantity >= 0),
    safety_stock  INTEGER NOT NULL CHECK (safety_stock >= 0),
    updated_at    TEXT NOT NULL,
    UNIQUE (store_id, name)
);

-- ===================== 平台数据 =====================

CREATE TABLE users (
    user_id        TEXT PRIMARY KEY,
    username       TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('customer', 'admin')),
    customer_id    TEXT REFERENCES customers(customer_id),
    display_name   TEXT NOT NULL,
    is_active      INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at     TEXT NOT NULL,
    CHECK ((role = 'customer' AND customer_id IS NOT NULL)
        OR (role = 'admin' AND customer_id IS NULL))
);

CREATE TABLE chat_sessions (
    session_id  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(user_id),
    channel     TEXT NOT NULL CHECK (channel IN ('customer', 'admin')),
    title       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE chat_messages (
    message_id   TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL REFERENCES chat_sessions(session_id),
    role         TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool', 'system')),
    content      TEXT NOT NULL,
    agent        TEXT,
    model        TEXT,
    request_id   TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE escalations (
    escalation_id     TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL REFERENCES chat_sessions(session_id),
    user_id           TEXT NOT NULL REFERENCES users(user_id),
    customer_id       TEXT REFERENCES customers(customer_id),
    question_summary  TEXT NOT NULL,
    reason            TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('pending', 'processing', 'resolved')),
    created_at        TEXT NOT NULL,
    handled_at        TEXT
);

CREATE TABLE pending_actions (
    action_id        TEXT PRIMARY KEY,
    request_id       TEXT,
    session_id       TEXT,
    proposer_agent   TEXT NOT NULL,
    action_type      TEXT NOT NULL
                     CHECK (action_type IN ('shift_assign', 'inventory_adjust', 'material_adjust')),
    params_json      TEXT NOT NULL,
    before_json      TEXT,
    after_json       TEXT,
    summary          TEXT NOT NULL,
    reason           TEXT,
    status           TEXT NOT NULL
                     CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'applied', 'failed')),
    idempotency_key  TEXT NOT NULL UNIQUE,
    created_by       TEXT REFERENCES users(user_id),
    created_at       TEXT NOT NULL,
    expires_at       TEXT NOT NULL,
    decided_by       TEXT REFERENCES users(user_id),
    decided_at       TEXT,
    applied_at       TEXT,
    result_json      TEXT
);

CREATE TABLE audit_logs (
    audit_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id  TEXT,
    action         TEXT NOT NULL,
    target_type    TEXT,
    target_id      TEXT,
    detail_json    TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE model_settings (
    setting_key    TEXT PRIMARY KEY
                   CHECK (setting_key IN ('customer_profile', 'admin_profile', 'fallback_profile')),
    setting_value  TEXT NOT NULL,
    updated_by     TEXT,
    updated_at     TEXT NOT NULL
);

CREATE TABLE request_logs (
    request_id         TEXT PRIMARY KEY,
    user_id            TEXT,
    role               TEXT,
    endpoint           TEXT,
    model              TEXT,
    agents_used        TEXT,
    tool_calls         INTEGER NOT NULL DEFAULT 0,
    prompt_tokens      INTEGER NOT NULL DEFAULT 0,
    completion_tokens  INTEGER NOT NULL DEFAULT 0,
    latency_ms         INTEGER NOT NULL DEFAULT 0,
    status             TEXT NOT NULL,
    degraded           INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0, 1)),
    degrade_reason     TEXT,
    error              TEXT,
    created_at         TEXT NOT NULL
);

CREATE TABLE trace_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    type        TEXT NOT NULL CHECK (type IN ('stage', 'tool', 'model', 'approval', 'error')),
    agent       TEXT,
    name        TEXT,
    summary     TEXT,
    latency_ms  INTEGER,
    created_at  TEXT NOT NULL
);

CREATE TABLE deliveries (
    delivery_id      TEXT PRIMARY KEY,
    artifact_type    TEXT NOT NULL CHECK (artifact_type IN ('ticket', 'todo', 'table_row')),
    source_type      TEXT NOT NULL,
    source_id        TEXT NOT NULL,
    connector        TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL CHECK (status IN ('queued', 'delivering', 'delivered', 'failed')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    latency_ms       INTEGER,
    request_id       TEXT,
    created_at       TEXT NOT NULL,
    delivered_at     TEXT
);

CREATE TABLE webhook_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL,
    source        TEXT NOT NULL,
    event_type    TEXT NOT NULL,
    signature_ok  INTEGER NOT NULL CHECK (signature_ok IN (0, 1)),
    payload_json  TEXT,
    request_id    TEXT,
    received_at   TEXT NOT NULL
);

CREATE TABLE api_keys (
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

-- ===================== 索引 =====================

CREATE INDEX idx_orders_customer        ON orders(customer_id);
CREATE INDEX idx_orders_created         ON orders(created_at);
CREATE INDEX idx_orders_status          ON orders(status);
CREATE INDEX idx_order_items_order      ON order_items(order_id);
CREATE INDEX idx_shipments_order        ON shipments(order_id);
CREATE INDEX idx_shipment_events_shipment ON shipment_events(shipment_id, event_time);
CREATE INDEX idx_tickets_order          ON after_sales_tickets(order_id);
CREATE INDEX idx_shifts_store_date      ON shifts(store_id, work_date);
CREATE INDEX idx_inventory_store_product ON inventory(store_id, product_id);
CREATE INDEX idx_materials_store        ON materials(store_id);
CREATE INDEX idx_chat_sessions_user     ON chat_sessions(user_id);
CREATE INDEX idx_chat_messages_session  ON chat_messages(session_id, created_at);
CREATE INDEX idx_escalations_status     ON escalations(status);
CREATE INDEX idx_request_logs_created   ON request_logs(created_at);
CREATE INDEX idx_trace_events_request   ON trace_events(request_id, seq);
CREATE INDEX idx_deliveries_status      ON deliveries(status);
CREATE INDEX idx_deliveries_source      ON deliveries(source_type, source_id);
CREATE INDEX idx_webhook_events_time    ON webhook_events(received_at);
CREATE UNIQUE INDEX idx_webhook_events_accepted
    ON webhook_events(event_id) WHERE signature_ok = 1;
CREATE INDEX idx_api_keys_hash          ON api_keys(key_hash);

"""
入站/出站 webhook 的 HMAC-SHA256 签名工具。
签名算法：hex(HMAC-SHA256(secret, f"{timestamp}.{raw_body}"))；入站时间戳偏差超过 300 秒拒绝（防重放）。
"""

from __future__ import annotations

import hashlib
import hmac
import time

TIMESTAMP_WINDOW_SECONDS = 300


def sign_payload(secret: str, timestamp: str, raw_body: bytes | str) -> str:
    body = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str, timestamp: str, raw_body: bytes | str, signature: str
) -> bool:
    if not secret or not timestamp or not signature:
        return False
    expected = sign_payload(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, signature.strip().lower())


def timestamp_within_window(
    timestamp: str,
    *,
    now: float | None = None,
    window: int = TIMESTAMP_WINDOW_SECONDS,
) -> bool:
    try:
        ts = int(str(timestamp).strip())
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    return abs(current - ts) <= window


def fresh_timestamp() -> str:
    return str(int(time.time()))

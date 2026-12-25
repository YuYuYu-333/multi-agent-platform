"""
出站连接器：把一条 deliveries 记录投递到外部系统。
- 连接器名称/类型/目标环境变量名只来自服务端 config/integrations.json，URL与密钥只从.env 读取，不接受用户或 LLM 传入任意 URL（防 SSRF）
- LocalMockConnector：按产物追加 JSONL 到 data/mock_downstream/{tickets,todos,table_rows}.jsonl
- GenericWebhookConnector：httpx POST + HMAC-SHA256 签名头 + 5 秒超时
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import ROOT
from app.integrations.config import env_value, get_connector_config
from app.integrations.webhook_security import fresh_timestamp, sign_payload

WEBHOOK_TIMEOUT_SECONDS = 5.0

ARTIFACT_FILES = {
    "ticket": "tickets.jsonl",
    "todo": "todos.jsonl",
    "table_row": "table_rows.jsonl",
}

# 测试可注入 httpx.MockTransport，离线模拟外部系统
HTTP_TRANSPORT: httpx.BaseTransport | None = None


@dataclass
class DeliveryResult:
    ok: bool
    status_code: int = 0
    error: str = ""
    latency_ms: int = 0


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


class BaseConnector:
    name = ""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    def supports(self, artifact_type: str) -> bool:
        return artifact_type in (self.config.get("artifact_types") or [])

    def deliver(
        self, delivery: dict[str, Any], payload: dict[str, Any]
    ) -> DeliveryResult:
        raise NotImplementedError


class LocalMockConnector(BaseConnector):
    name = "local_mock"

    def output_dir(self) -> Path:
        folder = Path(str(self.config.get("output_dir") or "data/mock_downstream"))
        if not folder.is_absolute():
            folder = ROOT / folder
        return folder

    def deliver(
        self, delivery: dict[str, Any], payload: dict[str, Any]
    ) -> DeliveryResult:
        started = time.perf_counter()
        artifact = str(delivery.get("artifact_type") or "")
        filename = ARTIFACT_FILES.get(artifact, "other.jsonl")
        record = {
            "delivery_id": delivery.get("delivery_id", ""),
            "artifact_type": artifact,
            "delivered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "payload": payload,
        }
        try:
            folder = self.output_dir()
            folder.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, ensure_ascii=False)
            with (folder / filename).open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            return DeliveryResult(
                False,
                0,
                f"local_mock 写入失败: {type(exc).__name__}",
                _elapsed_ms(started),
            )
        return DeliveryResult(True, 200, "", _elapsed_ms(started))


class GenericWebhookConnector(BaseConnector):
    name = "generic_webhook"

    def deliver(
        self, delivery: dict[str, Any], payload: dict[str, Any]
    ) -> DeliveryResult:
        started = time.perf_counter()
        url = env_value(str(self.config.get("url_env") or ""))
        secret = env_value(str(self.config.get("secret_env") or ""))
        if not url or not secret:
            return DeliveryResult(
                False, 0, "连接器未配置 URL 或密钥", _elapsed_ms(started)
            )
        if not url.startswith(("http://", "https://")):
            return DeliveryResult(
                False, 0, "连接器 URL 协议不合法", _elapsed_ms(started)
            )
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        timestamp = fresh_timestamp()
        headers = {
            "Content-Type": "application/json",
            "X-Event-Id": str(delivery.get("delivery_id") or ""),
            "X-Timestamp": timestamp,
            "X-Signature": sign_payload(secret, timestamp, body),
        }
        try:
            with httpx.Client(
                timeout=WEBHOOK_TIMEOUT_SECONDS, transport=HTTP_TRANSPORT
            ) as client:
                resp = client.post(url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            return DeliveryResult(
                False, 0, f"投递异常: {type(exc).__name__}", _elapsed_ms(started)
            )
        latency = _elapsed_ms(started)
        if 200 <= resp.status_code < 300:
            return DeliveryResult(True, resp.status_code, "", latency)
        return DeliveryResult(
            False, resp.status_code, f"下游返回 HTTP {resp.status_code}", latency
        )


_CONNECTOR_CLASSES: dict[str, type[BaseConnector]] = {
    "local_mock": LocalMockConnector,
    "generic_webhook": GenericWebhookConnector,
}


def get_connector(name: str) -> BaseConnector | None:
    """按配置名构建连接器；不存在 / 未启用 / 类型未知返回 None。"""
    cfg = get_connector_config(name)
    if not cfg or not cfg.get("enabled", False):
        return None
    cls = _CONNECTOR_CLASSES.get(str(cfg.get("type") or ""))
    if cls is None:
        return None
    return cls(cfg)

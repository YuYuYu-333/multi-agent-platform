"""
模型配置中心与降级路由测试（离线）。

覆盖：档位总览不泄密与角色隔离、切换档位实时生效与审计、测试连接、主档位重试、fallback 降级、fallback 缺失结构化失败、熔断打开跳过主档位、流中途中断不重试。
"""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import pytest

from app.config import settings as real_settings
from app.db import get_connection
from app.llm import router
from app.llm.base import LLMError, LLMTurn
from app.llm.fake import FakeLLM
from app.services import model_config

ADMIN_PROFILES = {"admin": "strong", "fallback": "local"}


@pytest.fixture(autouse=True)
def profile_env(test_settings, monkeypatch):
    """给 profiles 模块换一份测试环境：deepseek 已配置，ollama(local) 未配置。"""
    fake = SimpleNamespace(
        models_config_path=real_settings.models_config_path,
        deepseek_base_url="https://deepseek.test/v1",
        deepseek_api_key="sk-test-not-real",
        ollama_base_url="",
        siliconflow_base_url="",
        siliconflow_api_key="",
    )
    monkeypatch.setattr("app.llm.profiles.settings", fake)
    router.reset_circuit_breaker()
    _cleanup_platform_rows()
    yield fake
    router.reset_circuit_breaker()
    _cleanup_platform_rows()


def _cleanup_platform_rows() -> None:
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM model_settings")
        conn.execute("DELETE FROM audit_logs WHERE action = 'model_profile_change'")
        conn.commit()


def _login(client, username: str) -> None:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": "Demo@123456"}
    )
    assert resp.status_code == 200


class _ScriptedLLM:
    """可控失败次数的假客户端；fail_after_t
    oken=True 模拟输出一半中断。"""

    def __init__(self, model: str, fail_times: int = 0, fail_after_token: bool = False):
        self.model = model
        self.fail_times = fail_times
        self.fail_after_token = fail_after_token
        self.calls = 0

    def stream_chat(self, messages, tools=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            if self.fail_after_token:
                yield {"type": "token", "delta": "半截"}
            raise LLMError("boom")
        yield {"type": "token", "delta": self.model}
        yield {
            "type": "turn_end",
            "turn": LLMTurn(content=self.model, model=self.model),
        }


def _consume(llm) -> list[dict]:
    return list(llm.stream_chat([{"role": "user", "content": "hi"}]))


# ---------------------------------------------------------------------------
# 模型配置中心（只允许已定义档位、实时生效、审计、不泄密）
# ---------------------------------------------------------------------------


def test_models_overview_hides_secrets_and_role_boundary(client):
    assert client.get("/api/admin/models").status_code == 401
    _login(client, "admin01")
    resp = client.get("/api/admin/models")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["current"] == {
        "customer": "fast",
        "admin": "strong",
        "fallback": "local",
    }
    names = [p["name"] for p in body["profiles"]]
    assert names == ["fast", "strong", "local"]
    by_name = {p["name"]: p for p in body["profiles"]}
    assert by_name["fast"]["configured"] is True
    assert by_name["local"]["configured"] is False
    for item in body["profiles"]:
        assert set(item.keys()) == {
            "name",
            "model",
            "base_url_env",
            "api_key_env",
            "configured",
        }
    # 密钥和真实 URL 绝不出现在响应里
    assert "sk-test-not-real" not in resp.text
    assert "deepseek.test" not in resp.text

    client.cookies.clear()
    _login(client, "user001")
    assert client.get("/api/admin/models").status_code == 403


def test_switch_profile_audits_and_takes_effect(client):
    _login(client, "admin01")
    resp = client.put(
        "/api/admin/models/current",
        json={"setting_key": "customer_profile", "profile": "strong"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["from"] == "fast" and data["to"] == "strong"
    assert data["changed"] is True
    assert data["current"]["customer"] == "strong"

    # 下一次构造客户端立即读到新档位（无需重启）
    fresh = router.ResilientLLM("customer", client_factory=lambda p: FakeLLM([]))
    assert fresh.primary_profile == "strong"

    changes = client.get("/api/admin/models/changes").json()["changes"]
    assert changes
    assert changes[0]["setting_key"] == "customer_profile"
    assert changes[0]["from"] == "fast" and changes[0]["to"] == "strong"
    assert changes[0]["actor_user_id"] == "U001"

    # 只能选已定义档位；setting_key 白名单
    bad = client.put(
        "/api/admin/models/current",
        json={"setting_key": "customer_profile", "profile": "gpt-9"},
    )
    assert bad.status_code == 400
    bad_key = client.put(
        "/api/admin/models/current",
        json={"setting_key": "evil_key", "profile": "fast"},
    )
    assert bad_key.status_code == 400


def test_connection_api_and_service(client, monkeypatch):
    ok = model_config.test_connection(
        "strong", llm_factory=lambda p: FakeLLM([LLMTurn(content="ok")])
    )
    assert ok["ok"] is True
    assert ok["model"] == "fake-llm"
    assert ok["latency_ms"] >= 0

    def boom(profile):
        raise LLMError("连接失败")

    bad = model_config.test_connection("strong", llm_factory=boom)
    assert bad["ok"] is False and "连接失败" in bad["error"]
    unknown = model_config.test_connection("nope")
    assert unknown["ok"] is False

    _login(client, "admin01")
    monkeypatch.setattr(
        model_config,
        "_build_profile_llm",
        lambda p: FakeLLM([LLMTurn(content="ok")]),
    )
    resp = client.post("/api/admin/models/test-connection", json={"profile": "fast"})
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert "sk-test-not-real" not in resp.text
    assert (
        client.post(
            "/api/admin/models/test-connection", json={"profile": "nope"}
        ).status_code
        == 400
    )


# ---------------------------------------------------------------------------
# 降级链与熔断
# ---------------------------------------------------------------------------


def test_primary_ok_not_degraded():
    def factory(profile: str):
        return _ScriptedLLM(profile + "-model")

    llm = router.ResilientLLM("admin", profiles=ADMIN_PROFILES, client_factory=factory)
    events = _consume(llm)
    assert events[-1]["type"] == "turn_end"
    assert llm.degraded is False
    assert llm.degrade_reason == ""
    assert llm.last_profile == "strong"
    assert llm.attempts == ["strong"]


def test_primary_retry_once_then_success():
    class OnceFail:
        model = "strong-model"

        def __init__(self):
            self.n = 0

        def stream_chat(self, messages, tools=None):
            self.n += 1
            if self.n == 1:
                raise LLMError("boom")
            yield {"type": "token", "delta": "ok"}
            yield {"type": "turn_end", "turn": LLMTurn(content="ok", model=self.model)}

    def factory(profile: str):
        return OnceFail() if profile == "strong" else _ScriptedLLM(profile + "-model")

    llm = router.ResilientLLM("admin", profiles=ADMIN_PROFILES, client_factory=factory)
    events = _consume(llm)
    assert events[-1]["type"] == "turn_end"
    assert llm.degraded is False
    assert llm.last_profile == "strong"
    assert llm.attempts == ["strong", "strong"]


def test_primary_fail_switches_to_fallback():
    def factory(profile: str):
        if profile == "strong":
            return _ScriptedLLM("strong-model", fail_times=99)
        return _ScriptedLLM("local-model")

    llm = router.ResilientLLM("admin", profiles=ADMIN_PROFILES, client_factory=factory)
    events = _consume(llm)
    assert events[-1]["turn"].content == "local-model"
    assert llm.degraded is True
    assert llm.degrade_reason == "primary_failed:strong"
    assert llm.last_profile == "local"
    assert llm.attempts == ["strong", "strong", "local"]


def test_missing_fallback_raises_structured_error():
    def factory(profile: str):
        if profile == "strong":
            return _ScriptedLLM("strong-model", fail_times=99)
        raise LLMError("档位 local 的 base_url 未配置")

    llm = router.ResilientLLM("admin", profiles=ADMIN_PROFILES, client_factory=factory)
    with pytest.raises(LLMError, match="模型服务暂不可用"):
        _consume(llm)
    assert llm.degraded is True
    assert llm.degrade_reason == "primary_failed:strong"
    assert llm.attempts == ["strong", "strong", "local", "local"]


def test_circuit_breaker_opens_and_skips_primary(monkeypatch):
    monkeypatch.setattr(router, "CB_FAILURE_THRESHOLD", 2)
    created: list[str] = []

    def factory(profile: str):
        created.append(profile)
        if profile == "strong":
            return _ScriptedLLM("strong-model", fail_times=99)
        return _ScriptedLLM("local-model")

    first = router.ResilientLLM(
        "admin", profiles=ADMIN_PROFILES, client_factory=factory
    )
    _consume(first)
    assert first.degrade_reason == "primary_failed:strong"
    state = router.circuit_state()["strong"]
    assert state["open"] is True

    second = router.ResilientLLM(
        "admin", profiles=ADMIN_PROFILES, client_factory=factory
    )
    events = _consume(second)
    assert events[-1]["turn"].content == "local-model"
    assert second.degraded is True
    assert second.degrade_reason == "circuit_open:strong"
    assert second.attempts == ["strong:circuit_open", "local"]
    # 熔断期间不再创建/调用主档位客户端
    assert created.count("strong") == 1


def test_mid_stream_interrupt_not_retried():
    created: list[str] = []

    def factory(profile: str):
        created.append(profile)
        if profile == "strong":
            return _ScriptedLLM("strong-model", fail_times=99, fail_after_token=True)
        return _ScriptedLLM("local-model")

    llm = router.ResilientLLM("admin", profiles=ADMIN_PROFILES, client_factory=factory)
    with pytest.raises(LLMError):
        _consume(llm)
    assert llm.degraded is True
    assert llm.degrade_reason == "stream_interrupted:strong"
    assert llm.attempts == ["strong"]
    assert "local" not in created

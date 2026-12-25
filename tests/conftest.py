"""
测试公共夹具：演示库临时副本 + 测试 JWT 配置（不依赖 .env 与真实密钥）。
"""
from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest

from app.config import settings as real_settings

TEST_JWT_SECRET = "unit-test-secret-0123456789abcdef"
TEST_JWT_EXPIRE_MINUTES = 120


@pytest.fixture(scope="session")
def test_db_path(tmp_path_factory):
    """复制一份 data/app.db 到临时目录，测试中的写操作不碰真实演示库"""
    src = real_settings.db_path
    if not src.exists():
        pytest.skip("data/app.db 不存在，请先运行 scripts / generate_data.py - -rebuild")
    path = tmp_path_factory.mktemp("db") / "app.db"
    shutil.copyfile(src, path)
    from app.integrations.schema import ensure_integration_tables
    ensure_integration_tables(path)
    return path


@pytest.fixture()
def test_settings(test_db_path, monkeypatch):
    """把用到 settings 的模块统一换成测试配置"""
    fake = SimpleNamespace(
        app_env="test",
        db_path=test_db_path,
        jwt_secret=TEST_JWT_SECRET,
        jwt_expire_minutes=TEST_JWT_EXPIRE_MINUTES,
    )
    monkeypatch.setattr("app.db.settings", fake)
    monkeypatch.setattr("app.security.settings", fake)
    monkeypatch.setattr("app.api.auth.settings", fake)
    return fake


@pytest.fixture()
def client(test_settings):
    """每个测试独立的 TestClient（带独立 Cookie 罐）"""
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)

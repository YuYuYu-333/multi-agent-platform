"""
健康检查测试：用 FastAPI TestClient 离线运行。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import check_db
from app.main import app


@pytest.fixture(scope="module")
def client():
    if not settings.db_path.exists():
        pytest.skip("data/app.db 不存在，请先运行 scripts / generate_data.py - -rebuild")
    return TestClient(app)


def test_health_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["db"]["ok"] is True
    assert data["db"]["orders"] == 30000
    assert data["db"]["users"] == 32


def test_check_db_missing_file(tmp_path):
    """库文件不存在时返回结构化错误，而不是抛异常"""
    assert check_db(tmp_path / "not_exists.db") == {
        "ok": False,
        "error": "database file not found",
    }

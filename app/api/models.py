"""
管理端模型配置 API：总览 / 切换档位 / 测试连接 / 变更记录。
仅 admin 可访问；只接受 config/models.json 里已定义的档位；任何响应都不含密钥。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.deps import CallerContext, require_admin
from app.llm.profiles import profile_definitions
from app.services.model_config import (
    get_overview,
    list_changes,
    set_profile,
    test_connection,
)

router = APIRouter(
    prefix="/api/admin/models",
    tags=["admin-models"],
    dependencies=[Depends(require_admin)],
)

AdminCaller = Annotated[CallerContext, Depends(require_admin)]


class SwitchProfileRequest(BaseModel):
    setting_key: str = Field(
        description="customer_profile / admin_profile / fallback_profile"
    )
    profile: str = Field(min_length=1, max_length=32)


class TestProfileRequest(BaseModel):
    profile: str = Field(min_length=1, max_length=32)


@router.get("")
def models_overview(caller: AdminCaller) -> dict:
    """当前档位 + 可选档位（已定义/是否已配置）+ models.json 默认映射。"""
    return {"ok": True, **get_overview()}


@router.put("/current")
def switch_profile(body: SwitchProfileRequest, caller: AdminCaller) -> dict:
    """切换角色档位：实时生效（下一次模型调用即读取新配置），写审计日志。"""
    result = set_profile(body.setting_key, body.profile, caller.user_id)
    if not result.get("ok"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=result["error"])
    return result


@router.get("/changes")
def profile_changes(caller: AdminCaller) -> dict:
    """档位变更记录（按时间倒序）。"""
    return {"ok": True, "changes": list_changes()}


@router.post("/test-connection")
def test_profile(body: TestProfileRequest, caller: AdminCaller) -> dict:
    """对指定档位发一条极小请求验证可用性（连接失败返回 ok=false，不抛 500）。"""
    if body.profile not in profile_definitions():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"未定义的模型档位: {body.profile}",
        )
    return test_connection(body.profile)

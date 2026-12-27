"""
管理端 API Key
管理：创建（明文仅返回一次）/ 列表 / 吊销。仅 admin。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status
from pydantic import BaseModel, Field

from app.deps import CallerContext, require_admin
from app.services.api_keys import (
    DEFAULT_RATE_LIMIT_RPM,
    create_api_key,
    list_api_keys,
    revoke_api_key,
)

router = APIRouter(
    prefix="/api/admin/api-keys",
    tags=["api-keys"],
    dependencies=[Depends(require_admin)],
)

AdminCaller = Annotated[CallerContext, Depends(require_admin)]


class CreateApiKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=lambda: ["kb:read"])
    rate_limit_rpm: int = DEFAULT_RATE_LIMIT_RPM


@router.post("")
def create_key(body: CreateApiKeyRequest, caller: AdminCaller) -> dict:
    """创建 API Key；响应里的 api_key 明文只返回这一次。"""
    result = create_api_key(caller, body.name, body.scopes, body.rate_limit_rpm)
    if not result.get("ok"):
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST, detail=result.get("error", "创建失败")
        )
    return result


@router.get("")
def keys_list(caller: AdminCaller) -> dict:
    """列表：不含明文与哈希。"""
    return {"ok": True, **list_api_keys()}


@router.post("/{key_id}/revoke")
def revoke_key(key_id: str, caller: AdminCaller) -> dict:
    """吊销 API Key（立即失效）。"""
    result = revoke_api_key(key_id, caller)
    if not result.get("ok"):
        code = result.get("code", "")
        if code == "not_found":
            raise HTTPException(
                http_status.HTTP_404_NOT_FOUND, detail=result.get("error", "不存在")
            )
        if code == "forbidden":
            raise HTTPException(
                http_status.HTTP_403_FORBIDDEN, detail=result.get("error", "无权操作")
            )
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST, detail=result.get("error", "吊销失败")
        )
    return result

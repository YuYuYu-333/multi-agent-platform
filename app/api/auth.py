"""认证接口：登录 / 登出 / 当前用户。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from app.config import settings
from app.deps import CallerContext, current_user
from app.security import COOKIE_NAME
from app.services.auth_service import authenticate, issue_token

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


@router.post("/login")
def login(body: LoginRequest, response: Response) -> dict:
    user = authenticate(body.username, body.password)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

    token = issue_token(user)
    # HttpOnly + SameSite=Lax：前端 JS 读不到 token，降低 XSS 窃取风险；
    # 生产环境（HTTPS）自动加 Secure
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=settings.jwt_expire_minutes * 60,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/",
    )
    return {"ok": True, "user": user}


@router.post("/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
def me(caller: CallerContext = Depends(current_user)) -> dict:
    return {
        "user_id": caller.user_id,
        "role": caller.role,
        "customer_id": caller.customer_id,
        "display_name": caller.display_name,
        "request_id": caller.request_id,
    }

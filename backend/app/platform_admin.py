"""Admin API for users, AI providers, monitoring and alerts."""
from pathlib import Path

from fastapi import APIRouter, HTTPException, Security
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from . import ai_providers, alerts, users
from .auth import current_user

router = APIRouter()


@router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    page = Path(__file__).parent / "templates" / "dashboard.html"
    return HTMLResponse(page.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


class UserInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(max_length=20)
    enabled: bool = True
    password: SecretStr | None = None


class ProviderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(max_length=30)
    base_url: str = Field(min_length=8, max_length=300)
    model: str = Field(min_length=1, max_length=100)
    api_key: SecretStr | None = None
    enabled: bool = True


class AnalyzeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[A-Z0-9]{3,20}$")
    timeframe: str = Field(pattern=r"^[0-9A-Za-z]{1,8}$")
    context: str = Field(min_length=1, max_length=4000)


class TelegramInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: SecretStr
    chat_id: str = Field(min_length=1, max_length=50)


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value is not None and value.get_secret_value() else None


@router.get("/v1/admin/users")
def get_users(user=Security(current_user, scopes=["admin"])):
    return {"users": users.list_users()}


@router.put("/v1/admin/users/{username}")
def put_user(username: str, payload: UserInput, user=Security(current_user, scopes=["admin"])):
    try:
        return users.upsert_user(username=username, role=payload.role, enabled=payload.enabled,
                                 password=_secret(payload.password), actor=user.username)
    except users.UserError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/v1/admin/ai/providers")
def get_providers(user=Security(current_user, scopes=["admin"])):
    return {"providers": ai_providers.list_providers()}


@router.put("/v1/admin/ai/providers/{name}")
def put_provider(name: str, payload: ProviderInput, user=Security(current_user, scopes=["admin"])):
    try:
        return ai_providers.save_provider(
            name=name, kind=payload.kind, base_url=payload.base_url, model=payload.model,
            api_key=_secret(payload.api_key), enabled=payload.enabled, actor=user.username)
    except (ai_providers.ProviderError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.delete("/v1/admin/ai/providers/{name}")
def remove_provider(name: str, user=Security(current_user, scopes=["admin"])):
    if not ai_providers.delete_provider(name, actor=user.username):
        raise HTTPException(status_code=404, detail="provider_not_found")
    return {"deleted": True}


@router.post("/v1/admin/ai/providers/{name}/test")
def check_provider(name: str, user=Security(current_user, scopes=["admin"])):
    try:
        return ai_providers.test_provider(name)
    except ai_providers.ProviderError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.post("/v1/ai/analyze")
def ai_analyze(payload: AnalyzeInput, user=Security(current_user, scopes=["signals:validate"])):
    try:
        return ai_providers.analyze(**payload.model_dump())
    except ai_providers.ProviderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/v1/monitoring/status")
def monitoring_status(user=Security(current_user, scopes=["control:read"])):
    return alerts.status()


@router.get("/v1/monitoring/metrics", response_class=PlainTextResponse)
def monitoring_metrics(user=Security(current_user, scopes=["control:read"])):
    return alerts.metrics_text()


@router.get("/v1/admin/alerts/telegram")
def get_telegram(user=Security(current_user, scopes=["admin"])):
    return alerts.channel_status()


@router.put("/v1/admin/alerts/telegram")
def put_telegram(payload: TelegramInput, user=Security(current_user, scopes=["admin"])):
    try:
        alerts.save_channel(bot_token=payload.bot_token.get_secret_value(),
                            chat_id=payload.chat_id, actor=user.username)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return alerts.channel_status()


@router.delete("/v1/admin/alerts/telegram")
def remove_telegram(user=Security(current_user, scopes=["admin"])):
    alerts.delete_channel()
    return alerts.channel_status()


@router.post("/v1/admin/alerts/telegram/test")
def test_telegram(user=Security(current_user, scopes=["admin"])):
    return {"ok": alerts.send("M1: رسالة اختبار التنبيهات")}

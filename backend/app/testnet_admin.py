"""Admin-only Spot Testnet settings API."""
import logging
from pathlib import Path
from contextlib import suppress, asynccontextmanager
from fastapi import APIRouter, HTTPException, Security, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from .auth import current_user
from .binance_spot import BinanceAPIError, BinanceSpotClient, BinanceSpotConfig
from .testnet_settings import (activate_testnet, apply_migrations, credentials_status, deactivate_testnet,
 delete_credentials, get_settings, load_credentials_for_testnet, load_master_key,
 mark_credentials_test_failed, mark_credentials_test_passed, recent_testnet_audit, save_credentials, update_settings)

from .testnet_risk import RiskDataError, get_risk_limits, set_risk_limits

logger=logging.getLogger(__name__)

@asynccontextmanager
async def testnet_admin_lifespan(app):
    # Preserve startup fail-closed behavior without deprecated on_event hooks.
    load_master_key()
    apply_migrations()
    yield

router=APIRouter(lifespan=testnet_admin_lifespan)

@router.get("/admin/testnet", response_class=HTMLResponse, include_in_schema=False)
def testnet_admin_page():
    page = Path(__file__).parent / "templates" / "testnet_admin.html"
    return HTMLResponse(page.read_text(encoding="utf-8"))

class TestnetSettingsInput(BaseModel):
    model_config=ConfigDict(extra="forbid")
    allowed_symbols:list[str]=Field(min_length=1,max_length=2)
    max_order_notional:str=Field(min_length=1,max_length=32)
    max_daily_notional:str=Field(min_length=1,max_length=32)
    enabled:bool=False

class TestnetActivationInput(BaseModel):
    model_config=ConfigDict(extra="forbid")
    confirm: bool

class TestnetCredentialsInput(BaseModel):
    model_config=ConfigDict(extra="forbid")
    api_key:SecretStr=Field(min_length=1,max_length=4096,repr=False)
    api_secret:SecretStr=Field(min_length=1,max_length=4096,repr=False)

@router.get("/v1/admin/settings/testnet")
def read_settings(user=Security(current_user,scopes=["trading:admin"])):
    return get_settings()

@router.put("/v1/admin/settings/testnet")
def write_settings(payload:TestnetSettingsInput,user=Security(current_user,scopes=["trading:admin"])):
    try:
        return update_settings(allowed_symbols=payload.allowed_symbols,max_order_notional=payload.max_order_notional,
            max_daily_notional=payload.max_daily_notional,actor=user.username,enabled=payload.enabled)
    except ValueError as exc:
        reason=str(exc); status=409 if reason=="testnet_activation_requires_owner_review" else 422
        raise HTTPException(status_code=status,detail=reason) from None

class TestnetRiskLimitsInput(BaseModel):
    model_config=ConfigDict(extra="forbid")
    capital_limit:str=Field(min_length=1,max_length=32)
    max_risk_per_trade_pct:str=Field(min_length=1,max_length=32)
    max_daily_loss_pct:str=Field(min_length=1,max_length=32)
    max_open_risk_pct:str=Field(min_length=1,max_length=32)
    max_asset_exposure_pct:str=Field(min_length=1,max_length=32)
    max_market_exposure_pct:str=Field(min_length=1,max_length=32)
    max_open_positions:int=Field(ge=1,le=100,strict=True)

@router.get("/v1/admin/settings/testnet/risk-limits")
def read_risk_limits(user=Security(current_user,scopes=["trading:admin"])):
    limits=get_risk_limits()
    return {"configured":limits is not None,"limits":limits}

@router.put("/v1/admin/settings/testnet/risk-limits")
def write_risk_limits(payload:TestnetRiskLimitsInput,user=Security(current_user,scopes=["trading:admin"])):
    try:
        limits=set_risk_limits(payload.model_dump(),actor=user.username)
    except RiskDataError as exc:
        raise HTTPException(status_code=422,detail=str(exc)) from None
    return {"configured":True,"limits":limits}

@router.get("/v1/admin/settings/testnet/credentials/status")
def read_credentials_status(user=Security(current_user,scopes=["trading:admin"])):
    return credentials_status()

@router.put("/v1/admin/settings/testnet/credentials")
def write_credentials(payload:TestnetCredentialsInput,user=Security(current_user,scopes=["trading:admin"])):
    try:
        load_master_key()
        save_credentials(api_key=payload.api_key.get_secret_value(),api_secret=payload.api_secret.get_secret_value(),actor=user.username)
    except (RuntimeError,ValueError) as exc:
        reason=str(exc)
        if reason.startswith("testnet_encryption_key_"): raise HTTPException(status_code=503,detail=reason) from None
        raise HTTPException(status_code=422,detail="invalid_testnet_credentials") from None
    return {"saved":True,"credentials_present":True,"test_passed":False}

@router.post("/v1/admin/settings/testnet/credentials/test")
def test_credentials(user=Security(current_user,scopes=["trading:admin"])):
    try:
        key,secret=load_credentials_for_testnet()
    except RuntimeError as exc:
        with suppress(Exception): mark_credentials_test_failed(user.username)
        if str(exc) == "testnet_credentials_not_configured":
            raise HTTPException(status_code=409,detail="testnet_credentials_not_configured") from None
        logger.warning("testnet_credentials_check_failed actor=%s reason=credential_load_failed",user.username)
        raise HTTPException(status_code=503,detail="testnet_credentials_unavailable") from None
    try:
        account=BinanceSpotClient(BinanceSpotConfig(api_key=key,api_secret=secret)).account()
        if not isinstance(account,dict) or account.get("canTrade") is not True: raise BinanceAPIError("testnet_account_not_trade_enabled")
    except Exception:
        with suppress(Exception): mark_credentials_test_failed(user.username)
        logger.warning("testnet_credentials_check_failed actor=%s",user.username)
        raise HTTPException(status_code=502,detail="testnet_credentials_check_failed") from None
    mark_credentials_test_passed(user.username)
    return {"ok":True,"test_passed":True,"environment":"SPOT_TESTNET"}

@router.delete("/v1/admin/settings/testnet/credentials")
def remove_credentials(user=Security(current_user,scopes=["trading:admin"])):
    delete_credentials(user.username)
    return {"deleted":True,"credentials_present":False,"enabled":False}

@router.post("/v1/admin/settings/testnet/activation")
def activate_settings(payload:TestnetActivationInput,user=Security(current_user,scopes=["trading:admin"])):
    if user.role != "ADMIN":
        raise HTTPException(status_code=403,detail="owner_confirmation_required")
    try:
        return activate_testnet(actor=user.username,confirmed=payload.confirm)
    except ValueError as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from None

@router.delete("/v1/admin/settings/testnet/activation")
def deactivate_settings(user=Security(current_user,scopes=["trading:admin"])):
    return deactivate_testnet(actor=user.username)

@router.get("/v1/admin/settings/testnet/audit")
def read_testnet_audit(limit:int=Query(default=50,ge=1,le=100),user=Security(current_user,scopes=["trading:admin"])):
    return {"events":recent_testnet_audit(limit=limit)}

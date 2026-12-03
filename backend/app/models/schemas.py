import re
from typing import Annotated, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

LadderPercent = Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)]


class PositionCreate(BaseModel):
    symbol: str = Field(pattern=r"^(?:[A-Za-z][A-Za-z0-9]{0,24}|EQ_[A-Z][A-Z0-9.\-]{0,19})$")
    buy_price: float = Field(gt=0, allow_inf_nan=False)
    cost_currency: Optional[Literal["USD", "USDT", "USDC"]] = None
    quantity: float = Field(gt=0, allow_inf_nan=False)
    take_profit_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    stop_loss_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    check_interval_hours: Optional[float] = Field(default=None, ge=0, le=168, allow_inf_nan=False)
    ladder_alerts: List[LadderPercent] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PositionOut(PositionCreate):
    id: int
    is_active: bool


class PositionUpdate(BaseModel):
    buy_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    cost_currency: Optional[Literal["USD", "USDT", "USDC"]] = None
    quantity: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    take_profit_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    stop_loss_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    ladder_alerts: Optional[List[LadderPercent]] = None
    check_interval_hours: Optional[float] = Field(default=None, ge=0, le=168, allow_inf_nan=False)


class AlertLogCreate(BaseModel):
    position_id: Optional[int] = None
    symbol: str
    message: str
    alert_type: str


class AlertLogOut(AlertLogCreate):
    id: int
    created_at: str


class SystemConfigSchema(BaseModel):
    binance_api_key: Optional[str] = None
    binance_api_secret: Optional[str] = None
    binance_mcp_url: Optional[str] = None
    feishu_webhook_url: Optional[str] = None
    feishu_app_id: Optional[str] = None
    feishu_app_secret: Optional[str] = None
    wecom_webhook_url: Optional[str] = None
    default_check_interval_hours: Optional[float] = Field(default=None, ge=0, le=168, allow_inf_nan=False)


class TestConnectionRequest(BaseModel):
    service: str  # binance | feishu | wecom | feishu_bot
    api_key: Optional[str] = None
    api_secret: Optional[SecretStr] = None
    webhook_url: Optional[str] = None
    app_id: Optional[str] = None
    app_secret: Optional[str] = None


class BinanceCredentialsUpdate(BaseModel):
    api_key: SecretStr
    api_secret: SecretStr
    current_api_secret: Optional[SecretStr] = None

    @field_validator("api_key", "api_secret")
    @classmethod
    def validate_hmac_credential(cls, value: SecretStr) -> SecretStr:
        cleaned = value.get_secret_value().strip()
        if not re.fullmatch(r"[A-Za-z0-9]{64}", cleaned):
            raise ValueError("请填写完整的 64 位币安 HMAC API Key 和 API Secret")
        return SecretStr(cleaned)

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


IDEMPOTENCY_WINDOW_SEC = 600  # how long the broker remembers a clientOrderId
# A same-token retry sent after that window is a second order that the reservation dedup
# counts only once. safety.send_within() makes the SDK refuse to send that late, counted
# from the preview, with this much room for the request to travel and for clock drift
# between instances.
SEND_MARGIN_SEC = 30
# A token must not be accepted when little time to send is left: half the window stays free.
MAX_CONFIRMATION_TTL_SEC = IDEMPOTENCY_WINDOW_SEC // 2


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TOSSINVEST_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    # credentials / endpoint
    client_id: str = Field(default="", repr=False)
    client_secret: str = Field(default="", repr=False)
    base_url: str = "https://openapi.tossinvest.com"
    # account that account-scoped calls use (Account.accountSeq). unset = the first account.
    account_seq: int | None = None

    # mode (default safe). live requires allow_live too.
    mode: Literal["read_only", "paper", "live"] = "paper"
    allow_live: bool = False

    # Zero is a valid cap for a disabled currency.
    max_order_amount: Decimal = Field(default=Decimal("1000000"), ge=0)
    daily_order_limit: Decimal = Field(default=Decimal("5000000"), ge=0)
    allow_symbols: list[str] = []  # empty = allow all
    deny_symbols: list[str] = []
    enforce_market_hours: bool = True

    max_order_amount_usd: Decimal = Field(default=Decimal("1000"), ge=0)
    daily_order_limit_usd: Decimal = Field(default=Decimal("5000"), ge=0)

    # paper engine (per-currency cash buckets; scalar is wrapped as {"KRW": ...})
    paper_starting_cash: dict[str, Annotated[Decimal, Field(ge=0)]] = {"KRW": Decimal("10000000")}

    # preview -> confirm window
    confirmation_ttl_sec: int = Field(default=120, gt=0, le=MAX_CONFIRMATION_TTL_SEC)
    # live-only: minimum seconds between preview and place (0 = off). 권장 live+수동 5.
    live_confirm_min_delay_sec: int = Field(default=0, ge=0)

    # audit
    audit_log_path: str = "pytossinvest-mcp-audit.log"

    # state backend (HA). redis requires redis_url too.
    state_backend: Literal["memory", "redis"] = "memory"
    redis_url: str = Field(default="", repr=False)

    # remote transport (default stdio = unchanged). http requires auth_token too.
    transport: Literal["stdio", "http"] = "stdio"
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    auth_token: str = Field(default="", repr=False)
    # optional host pinning (defense-in-depth). empty = DNS-rebinding protection off
    # (bearer is the auth surface). non-empty = only these Host headers accepted.
    http_allowed_hosts: list[str] = []

    @field_validator(
        "max_order_amount", "daily_order_limit",
        "max_order_amount_usd", "daily_order_limit_usd", mode="before",
    )
    @classmethod
    def _no_float(cls, v):
        if isinstance(v, (bool, float)):
            raise TypeError("money config must be a string or int, never float/bool")
        return v

    @field_validator("paper_starting_cash", mode="before")
    @classmethod
    def _paper_cash_dict(cls, v):
        def _reject_float(x):
            if isinstance(x, (bool, float)):
                raise TypeError(
                    "paper_starting_cash must be string/int per currency, never float/bool")
        if isinstance(v, dict):
            for x in v.values():
                _reject_float(x)
            return v
        _reject_float(v)
        return {"KRW": v}  # legacy scalar -> KRW bucket

    @model_validator(mode="after")
    def _live_requires_allow(self):
        if self.mode == "live" and not self.allow_live:
            raise ValueError(
                "mode='live' requires TOSSINVEST_ALLOW_LIVE=1 (double safety gate)"
            )
        if self.is_live and self.live_confirm_min_delay_sec >= self.confirmation_ttl_sec:
            raise ValueError("live_confirm_min_delay_sec must be shorter than confirmation_ttl_sec")
        return self

    @model_validator(mode="after")
    def _redis_requires_url(self):
        if self.state_backend == "redis" and not self.redis_url.strip():
            raise ValueError(
                "state_backend='redis' requires TOSSINVEST_REDIS_URL"
            )
        return self

    @model_validator(mode="after")
    def _http_requires_auth_token(self):
        if self.transport == "http" and not valid_bearer(self.auth_token):
            raise ValueError(
                "transport='http' requires TOSSINVEST_AUTH_TOKEN (visible ASCII without spaces)"
            )
        return self

    @property
    def use_paper(self) -> bool:
        return self.mode == "paper"

    @property
    def is_live(self) -> bool:
        return self.mode == "live"


def valid_bearer(token: str) -> bool:
    return bool(token) and token.isascii() and token.isprintable() and " " not in token

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    database_url: str = Field(
        default="postgresql+asyncpg://ledgerguard_app:dev_app_password@127.0.0.1:5432/ledgerguard"
    )
    migrator_database_url: str = Field(
        default="postgresql+asyncpg://ledgerguard_migrator:dev_migrator_password@127.0.0.1:5432/ledgerguard"
    )
    redis_url: str = Field(default="redis://127.0.0.1:6379/0")

    webhook_secret_active_kid: str = Field(default="k1", min_length=1)
    webhook_secret_keys_json: str = Field(
        default='{"k1":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}'
    )
    webhook_secret_key_metadata_json: str = Field(
        default='{"k1":{"activated_at":"2026-12-01T00:00:00+00:00"}}'
    )
    allow_local_webhooks: bool = False

    bootstrap_tenant_id: UUID = Field(default=UUID("11111111-1111-4111-8111-111111111111"))
    bootstrap_tenant_name: str = Field(default="LedgerGuard Local Dev", min_length=1)

    rate_limit_capacity: int = Field(default=100, ge=1)
    rate_limit_refill_per_sec: float = Field(default=50.0, gt=0.0)
    rate_limit_redis_timeout_sec: float = Field(default=1.0, gt=0.0)

    db_retry_max_attempts: int = Field(default=5, ge=1)
    db_retry_base_delay_ms: int = Field(default=10, ge=1)
    db_retry_max_delay_ms: int = Field(default=200, ge=1)
    idempotency_lock_timeout_ms: int = Field(default=200, ge=1)

    @field_validator("database_url", "migrator_database_url")
    @classmethod
    def validate_asyncpg_url(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("Database URL must explicitly use postgresql+asyncpg://")
        return value

    def parsed_webhook_keys(self) -> dict[str, str]:
        """Parse and validate webhook secret keyring JSON."""
        raw: object = json.loads(self.webhook_secret_keys_json)
        if not isinstance(raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
        ):
            raise ValueError("WEBHOOK_SECRET_KEYS_JSON must map string kid to base64 key")
        if self.webhook_secret_active_kid not in raw:
            raise ValueError("WEBHOOK_SECRET_ACTIVE_KID must exist in WEBHOOK_SECRET_KEYS_JSON")
        return raw

    def parsed_webhook_key_metadata(self) -> dict[str, datetime]:
        """Parse shared UTC key activation timestamps keyed by kid."""
        raw: object = json.loads(self.webhook_secret_key_metadata_json)
        if not isinstance(raw, dict):
            raise ValueError("WEBHOOK_SECRET_KEY_METADATA_JSON must be a JSON object")
        result: dict[str, datetime] = {}
        for kid, meta in raw.items():
            if not isinstance(kid, str) or not isinstance(meta, dict):
                raise ValueError("Key metadata entries must map string kid to object")
            activated_raw = meta.get("activated_at")
            if not isinstance(activated_raw, str):
                raise ValueError(f"Missing activated_at string for kid '{kid}'")
            dt = datetime.fromisoformat(activated_raw)
            if dt.tzinfo is None:
                raise ValueError(f"activated_at for kid '{kid}' must include UTC timezone")
            result[kid] = dt
        return result

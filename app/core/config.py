from __future__ import annotations

import json
from typing import Literal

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
    allow_local_webhooks: bool = False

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

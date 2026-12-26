from __future__ import annotations

import ast
import pathlib
import sys

import pytest

from app.core.config import Settings
from app.core.logging import REDACTED_VALUE, redact_sensitive_fields

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
DOMAIN_DIR = PROJECT_ROOT / "app" / "domain"


def test_domain_depends_only_on_stdlib_and_internal_domain() -> None:
    """Enforce strict clean-architecture boundary: domain uses only stdlib or app.domain.*."""
    allowed_stdlib = sys.stdlib_module_names | {"__future__"}
    py_files = list(DOMAIN_DIR.rglob("*.py"))
    assert py_files, "Expected at least one Python file in app/domain/"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_level = alias.name.split(".")[0]
                    assert top_level in allowed_stdlib or alias.name.startswith("app.domain"), (
                        f"Forbidden import '{alias.name}' in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                top_level = node.module.split(".")[0]
                assert top_level in allowed_stdlib or node.module.startswith("app.domain"), (
                    f"Forbidden import-from '{node.module}' in {py_file}"
                )


def test_recursive_logging_redaction_nested_dicts_and_lists() -> None:
    """Verify structlog redaction masks secrets inside nested dicts, lists, and tuples."""
    event = {
        "event": "webhook_dispatch",
        "tenant_id": "t-123",
        "headers": {
            "Authorization": "Bearer lg_live_supersecret",
            "X-Signature": "deadbeef",
            "Content-Type": "application/json",
        },
        "items": [
            {"api_key": "lg_live_abc", "safe": "ok"},
            {"nested": [{"webhook_secret_ciphertext": "cipher123", "count": 2}]},
        ],
    }

    redacted = redact_sensitive_fields(None, "info", event)

    assert redacted["event"] == "webhook_dispatch"
    assert redacted["tenant_id"] == "t-123"
    assert redacted["headers"]["Authorization"] == REDACTED_VALUE
    assert redacted["headers"]["X-Signature"] == REDACTED_VALUE
    assert redacted["headers"]["Content-Type"] == "application/json"
    assert redacted["items"][0]["api_key"] == REDACTED_VALUE
    assert redacted["items"][0]["safe"] == "ok"
    assert redacted["items"][1]["nested"][0]["webhook_secret_ciphertext"] == REDACTED_VALUE
    assert redacted["items"][1]["nested"][0]["count"] == 2


def test_settings_validation_and_keyring_parsing() -> None:
    """Verify Settings enforces postgresql+asyncpg:// and parses webhook keyring."""
    settings = Settings()
    keys = settings.parsed_webhook_keys()
    assert settings.webhook_secret_active_kid in keys

    with pytest.raises(ValueError, match="postgresql\\+asyncpg://"):
        Settings(database_url="postgresql://user:pass@127.0.0.1:5432/ledgerguard")

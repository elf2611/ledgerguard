from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class OperationalMetrics:
    """Aggregate, secret-free, zero-cardinality operational counters."""

    requests_total: int = 0
    rate_limited_total: int = 0
    auth_failures_total: int = 0
    payload_too_large_total: int = 0
    server_errors_total: int = 0
    db_retries_total: int = 0
    transfers_total: int = 0
    payment_chains_created_total: int = 0
    payment_chains_authorized_total: int = 0
    payment_chains_failed_total: int = 0
    payment_chains_captured_total: int = 0
    payment_chains_reversed_total: int = 0

    def record_status(self, status_code: int) -> None:
        self.requests_total += 1
        if status_code == 429:
            self.rate_limited_total += 1
        elif status_code in (401, 403):
            self.auth_failures_total += 1
        elif status_code == 413:
            self.payload_too_large_total += 1
        elif status_code >= 500:
            self.server_errors_total += 1

    def record_db_retry(self) -> None:
        self.db_retries_total += 1

    def record_transfer(self) -> None:
        self.transfers_total += 1

    def record_payment_chain_created(self) -> None:
        self.payment_chains_created_total += 1

    def record_payment_chain_authorized(self) -> None:
        self.payment_chains_authorized_total += 1

    def record_payment_chain_failed(self) -> None:
        self.payment_chains_failed_total += 1

    def record_payment_chain_captured(self) -> None:
        self.payment_chains_captured_total += 1

    def record_payment_chain_reversed(self) -> None:
        self.payment_chains_reversed_total += 1

    def render_prometheus(self) -> str:
        lines = [
            "# HELP ledgerguard_requests_total Total HTTP requests handled.",
            "# TYPE ledgerguard_requests_total counter",
            f"ledgerguard_requests_total {self.requests_total}",
            "# HELP ledgerguard_rate_limited_total Total HTTP 429 rate-limited responses.",
            "# TYPE ledgerguard_rate_limited_total counter",
            f"ledgerguard_rate_limited_total {self.rate_limited_total}",
            "# HELP ledgerguard_auth_failures_total Total HTTP 401/403 auth failures.",
            "# TYPE ledgerguard_auth_failures_total counter",
            f"ledgerguard_auth_failures_total {self.auth_failures_total}",
            "# HELP ledgerguard_payload_too_large_total Total HTTP 413 body-size rejections.",
            "# TYPE ledgerguard_payload_too_large_total counter",
            f"ledgerguard_payload_too_large_total {self.payload_too_large_total}",
            "# HELP ledgerguard_server_errors_total Total HTTP 5xx server error responses.",
            "# TYPE ledgerguard_server_errors_total counter",
            f"ledgerguard_server_errors_total {self.server_errors_total}",
            "# HELP ledgerguard_db_retries_total Total 40P01/40001 DB concurrency retries.",
            "# TYPE ledgerguard_db_retries_total counter",
            f"ledgerguard_db_retries_total {self.db_retries_total}",
            "# HELP ledgerguard_transfers_total Total direct transfers posted.",
            "# TYPE ledgerguard_transfers_total counter",
            f"ledgerguard_transfers_total {self.transfers_total}",
            "# HELP ledgerguard_payment_chains_created_total Total payment chains created.",
            "# TYPE ledgerguard_payment_chains_created_total counter",
            f"ledgerguard_payment_chains_created_total {self.payment_chains_created_total}",
            "# HELP ledgerguard_payment_chains_authorized_total Total payment chains authorized.",
            "# TYPE ledgerguard_payment_chains_authorized_total counter",
            f"ledgerguard_payment_chains_authorized_total {self.payment_chains_authorized_total}",
            "# HELP ledgerguard_payment_chains_failed_total Total chains failed on authorize.",
            "# TYPE ledgerguard_payment_chains_failed_total counter",
            f"ledgerguard_payment_chains_failed_total {self.payment_chains_failed_total}",
            "# HELP ledgerguard_payment_chains_captured_total Total payment chains captured.",
            "# TYPE ledgerguard_payment_chains_captured_total counter",
            f"ledgerguard_payment_chains_captured_total {self.payment_chains_captured_total}",
            "# HELP ledgerguard_payment_chains_reversed_total Total payment chains reversed.",
            "# TYPE ledgerguard_payment_chains_reversed_total counter",
            f"ledgerguard_payment_chains_reversed_total {self.payment_chains_reversed_total}",
        ]
        return "\n".join(lines) + "\n"

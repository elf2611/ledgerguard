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
        ]
        return "\n".join(lines) + "\n"

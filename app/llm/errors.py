"""Structured error responses for all LLM and API errors.

Every error carries a machine-readable code, human message, and escalation metadata
so callers can decide whether to retry, escalate, or fail gracefully.
"""

from dataclasses import dataclass, field
from enum import Enum


class ErrorSeverity(str, Enum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    BILLING = "billing"
    AUTH = "auth"
    OVERLOAD = "overload"


@dataclass(frozen=True)
class StructuredError:
    code: str
    http_status: int | None
    severity: ErrorSeverity
    message: str
    retry_after_seconds: int | None = None
    max_retries: int = 0
    escalation_target: str | None = None
    resolution_hint: str | None = None


ERROR_CATALOG: dict[str, StructuredError] = {
    "rate_limited": StructuredError(
        code="rate_limited", http_status=429, severity=ErrorSeverity.TRANSIENT,
        message="API rate limit reached. Retrying with backoff.",
        retry_after_seconds=30, max_retries=3,
        resolution_hint="Wait for the rate limit window to reset."),
    "payment_required": StructuredError(
        code="payment_required", http_status=402, severity=ErrorSeverity.BILLING,
        message="API billing limit reached. Automation paused until resolved.",
        max_retries=0, escalation_target="admin",
        resolution_hint="Check the API billing dashboard and add credits or raise the spending limit."),
    "auth_failed": StructuredError(
        code="auth_failed", http_status=401, severity=ErrorSeverity.AUTH,
        message="Authentication rejected by the model gateway.",
        max_retries=0, escalation_target="admin",
        resolution_hint="Check the Portkey and Anthropic API keys in the settings."),
    "forbidden": StructuredError(
        code="forbidden", http_status=403, severity=ErrorSeverity.AUTH,
        message="Access denied by the model gateway.",
        max_retries=0, escalation_target="admin",
        resolution_hint="Verify the API key permissions and account status."),
    "request_too_large": StructuredError(
        code="request_too_large", http_status=413, severity=ErrorSeverity.PERMANENT,
        message="Request payload exceeds the model's context limit.",
        max_retries=1, resolution_hint="The prompt will be compressed and retried with fewer tokens."),
    "request_timeout": StructuredError(
        code="request_timeout", http_status=408, severity=ErrorSeverity.TRANSIENT,
        message="The model did not respond in time.",
        retry_after_seconds=5, max_retries=3,
        resolution_hint="Retry; if it keeps timing out, the model may be overloaded."),
    "server_error": StructuredError(
        code="server_error", http_status=500, severity=ErrorSeverity.TRANSIENT,
        message="Model gateway returned a server error.",
        retry_after_seconds=10, max_retries=3,
        resolution_hint="Transient issue; retrying."),
    "bad_gateway": StructuredError(
        code="bad_gateway", http_status=502, severity=ErrorSeverity.TRANSIENT,
        message="Model gateway returned a bad gateway error.",
        retry_after_seconds=10, max_retries=3,
        resolution_hint="Transient issue; retrying."),
    "service_unavailable": StructuredError(
        code="service_unavailable", http_status=503, severity=ErrorSeverity.TRANSIENT,
        message="Model service is temporarily unavailable.",
        retry_after_seconds=15, max_retries=3,
        resolution_hint="The model provider is experiencing issues; retrying."),
    "overloaded": StructuredError(
        code="overloaded", http_status=529, severity=ErrorSeverity.OVERLOAD,
        message="Model is overloaded.",
        retry_after_seconds=30, max_retries=3,
        resolution_hint="High demand on the model; retrying with longer backoff."),
    "max_tokens_exceeded": StructuredError(
        code="max_tokens_exceeded", http_status=None, severity=ErrorSeverity.PERMANENT,
        message="Model output was truncated because it hit the max_tokens limit.",
        max_retries=3, resolution_hint="Retry with a higher max_tokens or simpler prompt."),
    "output_invalid": StructuredError(
        code="output_invalid", http_status=None, severity=ErrorSeverity.TRANSIENT,
        message="Model returned invalid JSON that could not be parsed.",
        max_retries=2, resolution_hint="Retry with a correction prompt."),
    "circuit_open": StructuredError(
        code="circuit_open", http_status=None, severity=ErrorSeverity.TRANSIENT,
        message="Circuit breaker is open after repeated failures. All calls paused for 60 seconds.",
        retry_after_seconds=60, max_retries=0, escalation_target="hr_officer",
        resolution_hint="Wait for the circuit breaker to reset, then retry."),
    "lane_busy": StructuredError(
        code="lane_busy", http_status=None, severity=ErrorSeverity.OVERLOAD,
        message="All concurrency slots for this priority lane are occupied.",
        retry_after_seconds=20, max_retries=2,
        resolution_hint="Wait for a slot to free up."),
    "budget_exhausted": StructuredError(
        code="budget_exhausted", http_status=None, severity=ErrorSeverity.BILLING,
        message="The monthly model budget has been reached.",
        max_retries=0, escalation_target="admin",
        resolution_hint="Increase the monthly budget in settings or wait for the next billing cycle."),
    "tool_unavailable": StructuredError(
        code="tool_unavailable", http_status=None, severity=ErrorSeverity.TRANSIENT,
        message="A tool backend is not responding.",
        retry_after_seconds=10, max_retries=3,
        resolution_hint="The external system is down; retry or escalate."),
    "unknown": StructuredError(
        code="unknown", http_status=None, severity=ErrorSeverity.PERMANENT,
        message="An unexpected error occurred.",
        max_retries=0, escalation_target="hr_officer",
        resolution_hint="Check logs for details and escalate if the issue persists."),
}


def classify_http_error(status_code: int | None) -> StructuredError:
    if status_code is None:
        return ERROR_CATALOG["unknown"]
    mapping = {
        401: "auth_failed", 402: "payment_required", 403: "forbidden",
        408: "request_timeout", 413: "request_too_large", 429: "rate_limited",
        500: "server_error", 502: "bad_gateway", 503: "service_unavailable", 529: "overloaded",
    }
    code = mapping.get(status_code, "unknown")
    return ERROR_CATALOG[code]


@dataclass
class RetryState:
    """Tracks retry attempts for a single operation with structured error context."""
    max_retries: int = 3
    attempts: int = 0
    errors: list[StructuredError] = field(default_factory=list)

    @property
    def exhausted(self) -> bool:
        return self.attempts >= self.max_retries

    @property
    def should_escalate(self) -> bool:
        return self.exhausted or any(e.severity in (ErrorSeverity.BILLING, ErrorSeverity.AUTH) for e in self.errors)

    @property
    def last_error(self) -> StructuredError | None:
        return self.errors[-1] if self.errors else None

    def record(self, error: StructuredError) -> None:
        self.attempts += 1
        self.errors.append(error)

    def summary(self) -> dict:
        return {
            "attempts": self.attempts,
            "max_retries": self.max_retries,
            "exhausted": self.exhausted,
            "should_escalate": self.should_escalate,
            "errors": [{"code": e.code, "severity": e.severity.value, "message": e.message} for e in self.errors],
        }

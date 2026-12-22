"""Central HTTP error types and status-code mapping (port of `error.rs`)."""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base application error mapped to a deterministic HTTP status + `{"error": ...}` body."""

    status_code: int = 500
    public_message: str = "internal server error"

    def __init__(self, detail: str | None = None, *, status_code: int | None = None) -> None:
        super().__init__(detail or self.public_message)
        if status_code is not None:
            self.status_code = status_code
        self._detail = detail

    @property
    def client_message(self) -> str:
        if self.status_code >= 500:
            return self.public_message
        return self._detail or self.public_message


class AgentNotFoundError(AppError):
    status_code = 404

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"agent not found: {agent_id}")


class TraceNotFoundError(AppError):
    status_code = 404

    def __init__(self, trace_id: str) -> None:
        super().__init__(f"no spans found for trace_id: {trace_id}")


class AgentAlreadyExistsError(AppError):
    status_code = 409

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"agent already registered: {agent_id}")


class HandleTakenError(AppError):
    status_code = 409

    def __init__(self, handle: str) -> None:
        super().__init__(f"xns handle unavailable: {handle}")


class ServiceUnavailableError(AppError):
    status_code = 503

    def __init__(self, reason: str) -> None:
        super().__init__(f"service unavailable: {reason}")
        self.public_message = f"service unavailable: {reason}"


class IdentityConflictError(AppError):
    status_code = 409

    def __init__(self, detail: str) -> None:
        super().__init__(f"identity conflict: {detail}")


class HandleNotFoundError(AppError):
    status_code = 404

    def __init__(self, handle: str) -> None:
        super().__init__(f"xns handle not found: {handle}")


class BadRequestError(AppError):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(f"invalid request: {detail}")


class UnauthorizedError(AppError):
    status_code = 401

    def __init__(self) -> None:
        super().__init__("signature verification failed")


class ProofRejectedError(AppError):
    status_code = 401

    def __init__(self, reason: str) -> None:
        super().__init__(f"registration proof rejected: {reason}")


class RegistrationForbiddenError(AppError):
    """Bare off-chain registration refused by the identity gate; mirrors Rust
    `AppError::RegistrationForbidden` (403, not 401 — the proof may be fine)."""

    status_code = 403

    def __init__(self, detail: str) -> None:
        super().__init__(f"registration forbidden: {detail}")


class ClaimProofRejectedError(AppError):
    """XNS claim proof missing/refused; same 401 class as ProofRejectedError."""

    status_code = 401

    def __init__(self, reason: str) -> None:
        super().__init__(f"xns claim proof rejected: {reason}")


class NonceReplayError(AppError):
    status_code = 409

    def __init__(self, agent_id: str, submitted: int, last_seen: int) -> None:
        super().__init__(
            f"nonce {submitted} is not greater than last seen nonce {last_seen} "
            f"for agent {agent_id} (possible replay)"
        )


class SubjectNotFoundError(AppError):
    """No identity v2 subject with that identifier."""

    status_code = 404

    def __init__(self, subject: str) -> None:
        super().__init__(f"subject not found: {subject}")


class SubjectNonceReplayError(AppError):
    """A challenge nonce was unknown, already consumed, expired, or issued for another audience."""

    status_code = 409

    def __init__(self, detail: str) -> None:
        super().__init__(f"subject nonce rejected: {detail}")


class DuplicateTelemetryError(AppError):
    status_code = 409

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"semantic duplicate telemetry content for agent {agent_id}")


class WitnessEquivocationError(AppError):
    status_code = 409

    def __init__(self, device_id: str, sequence: int) -> None:
        super().__init__(
            f"shield observation equivocation at device {device_id} sequence {sequence}"
        )


class RateLimitedError(AppError):
    status_code = 429

    def __init__(self) -> None:
        super().__init__("rate limit exceeded, try again shortly")


class ChainMismatchError(AppError):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(f"on-chain claim mismatch: {detail}")


class MemoryNotInitializedError(AppError):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(f"memory not initialized: {detail}")


class ChainReadError(AppError):
    status_code = 502
    public_message = "on-chain read failed"


class PhiDetectedError(AppError):
    status_code = 400

    def __init__(self, categories: list[str]) -> None:
        self.categories = categories
        super().__init__(
            f"payload rejected: possible unredacted PHI/PII/secret detected "
            f"(categories: {categories!r})"
        )


class SpanSchemaViolationError(AppError):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(f"otel_spans schema violation: {detail}")


async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
    if exc.status_code >= 500:
        logger.error("request failed: %s", exc)
    else:
        logger.warning("request failed: %s", exc)
    return JSONResponse(status_code=exc.status_code, content={"error": exc.client_message})

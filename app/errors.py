"""Errores de dominio con código HTTP y cuerpo de respuesta determinista."""

from typing import Any


class DomainError(Exception):
    status_code: int = 422
    code: str = "domain_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_body(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return {"error": error}


class NotFound(DomainError):
    status_code = 404
    code = "not_found"


class AccountNotActive(DomainError):
    code = "account_not_active"


class InvalidAccountType(DomainError):
    code = "invalid_account_type"


class CurrencyMismatch(DomainError):
    code = "currency_mismatch"


class InsufficientFunds(DomainError):
    code = "insufficient_funds"


class InvalidReversal(DomainError):
    code = "invalid_reversal"


class AlreadyReversed(DomainError):
    status_code = 409
    code = "already_reversed"


class IdempotencyKeyRequired(DomainError):
    status_code = 400
    code = "idempotency_key_required"


class IdempotencyKeyReused(DomainError):
    status_code = 409
    code = "idempotency_key_reused"


class IdempotencyRequestInProgress(DomainError):
    status_code = 409
    code = "idempotency_request_in_progress"


class Unauthorized(DomainError):
    status_code = 401
    code = "unauthorized"


class RateLimited(DomainError):
    status_code = 429
    code = "rate_limited"

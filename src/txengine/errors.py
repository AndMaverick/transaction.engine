"""Error taxonomy. Every error carries a stable machine code and an HTTP status."""


class TxError(Exception):
    code = "error"
    http_status = 400

    def __init__(self, message: str, **detail):
        super().__init__(message)
        self.message = message
        self.detail = detail

    def to_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.detail:
            out["detail"] = self.detail
        return out


class ValidationError(TxError):
    code = "validation_error"
    http_status = 422


class Unauthenticated(TxError):
    code = "unauthenticated"
    http_status = 401


class Forbidden(TxError):
    code = "forbidden"
    http_status = 403


class NotFound(TxError):
    code = "not_found"
    http_status = 404


class Conflict(TxError):
    code = "conflict"
    http_status = 409


class IdempotencyConflict(Conflict):
    code = "idempotency_key_reuse"


class ConcurrencyConflict(Conflict):
    code = "version_conflict"


class IllegalTransition(Conflict):
    code = "illegal_transition"


class DuplicateEntity(Conflict):
    code = "duplicate_entity"


class BusinessRuleViolation(TxError):
    code = "rule_violation"
    http_status = 422


class UnbalancedEntry(BusinessRuleViolation):
    code = "unbalanced_entry"


class InsufficientFunds(BusinessRuleViolation):
    code = "insufficient_funds"


class AccountRestricted(BusinessRuleViolation):
    code = "account_restricted"


class PeriodClosed(BusinessRuleViolation):
    code = "period_not_open"


class PolicyDenied(BusinessRuleViolation):
    code = "policy_denied"


class EngineDegraded(TxError):
    code = "engine_degraded"
    http_status = 503


class CorruptionError(TxError):
    """Persistent data failed an integrity check."""

    code = "corruption"
    http_status = 500


class ReplayError(CorruptionError):
    """An event could not be applied to state during replay."""

    code = "replay_error"


class ProviderError(TxError):
    """Provider call failed. `processed` is True/False when known, None when unknown."""

    code = "provider_error"
    http_status = 502

    def __init__(self, message: str, processed: bool | None = None):
        super().__init__(message)
        self.processed = processed


class ProviderTimeout(ProviderError):
    code = "provider_timeout"

    def __init__(self, message: str = "provider timeout"):
        super().__init__(message, processed=None)


class MigrationRequired(TxError):
    code = "migration_required"
    http_status = 503

"""Error taxonomy. Every error carries a stable machine code and an HTTP status."""


class TxError(Exception):
    """Base class of every error the engine raises; carries a stable code and HTTP status."""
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
    """A request or argument is malformed or out of range; nothing was changed."""
    code = "validation_error"
    http_status = 422


class Unauthenticated(TxError):
    """The credential is missing, unknown, expired, revoked or belongs to a disabled principal."""
    code = "unauthenticated"
    http_status = 401


class Forbidden(TxError):
    """The principal is known but lacks the permission for the action."""
    code = "forbidden"
    http_status = 403


class NotFound(TxError):
    """The entity does not exist, or belongs to an organisation the principal cannot see."""
    code = "not_found"
    http_status = 404


class Conflict(TxError):
    """The request conflicts with current state."""
    code = "conflict"
    http_status = 409


class IdempotencyConflict(Conflict):
    """An idempotency key was reused with a different request body."""
    code = "idempotency_key_reuse"


class ConcurrencyConflict(Conflict):
    """The supplied expected version no longer matches the record."""
    code = "version_conflict"


class IllegalTransition(Conflict):
    """The state machine does not allow this trigger in the current state."""
    code = "illegal_transition"


class DuplicateEntity(Conflict):
    """An entity with this identifier already exists with different content."""
    code = "duplicate_entity"


class BusinessRuleViolation(TxError):
    """A ledger or policy rule refused the operation."""
    code = "rule_violation"
    http_status = 422


class UnbalancedEntry(BusinessRuleViolation):
    """The entry lines do not net to zero per currency."""
    code = "unbalanced_entry"


class InsufficientFunds(BusinessRuleViolation):
    """The debit would take the account below its available balance and overdraft limit."""
    code = "insufficient_funds"


class AccountRestricted(BusinessRuleViolation):
    """The account is frozen, closed or restricted against this direction."""
    code = "account_restricted"


class PeriodClosed(BusinessRuleViolation):
    """No open accounting period covers the effective date."""
    code = "period_not_open"


class PolicyDenied(BusinessRuleViolation):
    """The organisation's risk policy denied the request."""
    code = "policy_denied"


class EngineDegraded(TxError):
    """The engine is read-only after a journal failure, or is shutting down."""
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
    """The data directory uses an older schema; run txe migrate."""
    code = "migration_required"
    http_status = 503

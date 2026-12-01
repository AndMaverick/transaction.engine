"""Role based authorisation and organisation separation.

Roles are looked up from ledger state (never trusted from the caller). Platform
administrators manage organisations and credentials but cannot move money:
separation of duties is enforced by the permission table, not by convention.
"""
from .errors import Forbidden, NotFound, Unauthenticated

PERMISSIONS = {
    "platform_admin": {"org.create", "principal.create", "token.issue", "token.revoke", "system.admin", "read", "audit.read"},
    "org_admin": {"principal.create", "token.issue", "token.revoke", "ledger.admin", "ledger.adjust", "ledger.force",
                  "txn.reverse", "txn.cancel", "settlement.run", "settlement.resolve", "dispute.manage", "read", "audit.read"},
    "operator": {"txn.submit", "txn.cancel", "hold.manage", "settlement.run", "dispute.open", "read"},
    "approver": {"txn.approve", "read"},
    "auditor": {"read", "audit.read"},
}
ORG_ROLES = ("org_admin", "operator", "approver", "auditor")
ALL_ROLES = ("platform_admin",) + ORG_ROLES


def authorize(state, principal_id: str, action: str, org: str | None = None):
    """Return the principal record if `action` is permitted in `org`, else raise."""
    p = state.principals.get(principal_id)
    if p is None or p.disabled:
        raise Unauthenticated("unknown or disabled principal")
    if org is not None:
        if org not in state.orgs:
            raise NotFound("organisation not found")
        if p.org is not None and p.org != org:
            raise NotFound("organisation not found")   # same answer as a missing org: no existence oracle
    elif p.org is not None and action in ("org.create", "system.admin"):
        raise Forbidden("action requires a platform principal", action=action)
    allowed = set().union(*(PERMISSIONS[r] for r in p.roles))
    if action not in allowed:
        raise Forbidden("principal lacks permission", action=action)
    return p

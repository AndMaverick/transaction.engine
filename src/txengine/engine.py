"""The Engine facade: authorisation, locking, atomic commit and the public command set.

Concurrency model: a single commit lock serialises decide -> append -> apply, so
commits are totally ordered (serializable). Every command is decided against the
state it will be applied to. Reads take the same lock briefly and return copies.
Provider I/O never happens while the lock is held.
"""
import hashlib
import hmac
import logging
import secrets
import threading
import time

from . import authz, disputes, ledger, risk, routing, settlement, txn as txnmod, views
from .argcheck import ID, OPT_ID, OPT_ORG, OPT_STR, ORG, PRINCIPAL, STR, validated
from .clock import SystemClock
from .errors import (CorruptionError, EngineDegraded, Forbidden, NotFound, TxError, Unauthenticated, ValidationError)
from .events import Draft
from .metrics import Metrics
from .model import check_id, check_int, check_org, key
from .state import State
from .store import Store

SYSTEM = "system"
log = logging.getLogger("txengine.engine")


class Engine:
    def __init__(self, path: str, clock=None, providers: dict | None = None, fsync: str = "always",
                 segment_bytes: int = 8 * 1024 * 1024, audit_key: bytes | None = None, hooks=None,
                 checkpoint_every: int = 0, keep_checkpoints: int = 3, batch_every: int = 64, token_source=None):
        self.clock = clock or SystemClock()
        self.providers = dict(providers or {})
        self.metrics = Metrics()
        self._tokens = token_source or secrets      # synthetic datasets inject a seeded source; production uses the OS CSPRNG
        self.checkpoint_every = checkpoint_every
        self._lock = threading.RLock()
        self._degraded: str | None = None
        self._unreadable = False
        self.store = Store(path, fsync, segment_bytes, audit_key, hooks, keep_checkpoints, batch_every)
        try:
            self.state: State = self.store.open()
        except BaseException:
            self.store.close()
            raise
        self._last_ckpt = self.store.info.checkpoint_seq
        self.recovery = self.store.info
        self.metrics.set("recovery_replayed_events", self.recovery.replayed_events)

    # ---- plumbing ---------------------------------------------------
    def close(self):
        with self._lock:
            self.store.close()

    def abandon(self):
        """Test hook: drop file handles as a killed process would, without flushing or checkpointing."""
        self.store.abandon()

    def _now(self) -> int:
        return max(self.clock.now_ms(), self.state.last_ts)

    def _writable(self):
        if self._degraded or self.store.wal.poisoned:
            raise EngineDegraded("engine is degraded and read-only; restart to recover",
                                 reason=self._degraded or self.store.wal.poisoned)

    def _append(self, drafts: list[Draft], actor: str, now: int):
        """Seal, apply to a state that nobody else can see yet, then make durable.

        Applying first means an event that cannot be applied is never written to
        the journal. If applying or writing fails, the in-memory state may be
        ahead of the journal, so it is rebuilt from the journal before the
        error propagates (the journal is the only source of truth).
        """
        t0 = time.perf_counter()
        events = self.store.seal(self.state, drafts, actor, now)
        try:
            for e in events:
                self.state.apply(e)
            self.store.write(events)
        except Exception as exc:
            self.metrics.inc("commit_failures")
            self._reload_state()
            if isinstance(exc, (TxError,)):
                raise
            if isinstance(exc, OSError):
                raise EngineDegraded(f"journal write failed: {exc}", reason="wal_error") from exc
            raise
        self.metrics.inc("commits")
        self.metrics.inc("events", len(events))
        self.metrics.observe_ms("commit", (time.perf_counter() - t0) * 1000)
        if self.checkpoint_every and self.state.head_seq - self._last_ckpt >= self.checkpoint_every:
            try:
                self._checkpoint_locked()
            except Exception:
                # The commit above is durable and applied; a checkpoint only speeds up recovery. Reporting the
                # command as failed would invite a retry of something that already happened. Retry after another
                # `checkpoint_every` events rather than on every commit.
                self.metrics.inc("checkpoint_failures")
                self._last_ckpt = self.state.head_seq
                log.exception("automatic checkpoint failed", extra={"seq": self.state.head_seq})

    def _reload_state(self):
        try:
            self.state = self.store.rebuild_state()
        except Exception as exc:
            self._degraded = f"state rebuild failed: {exc!r}"
            self._unreadable = True

    def _exec(self, principal: str, action: str | None, org: str | None, planner):
        """Authorise, decide, persist and apply under the commit lock. `planner(state, now)` -> (drafts, finish)."""
        with self._lock:
            self._writable()
            try:
                if action:
                    authz.authorize(self.state, principal, action, org)
                now = self._now()
                drafts, finish = planner(self.state, now)
                if drafts:
                    self._append(drafts, principal, now)
                return finish(self.state) if finish else None
            except TxError as exc:
                self.metrics.inc("command_errors", code=exc.code)
                raise

    def _read(self, principal: str, org: str, action: str = "read"):
        if self._unreadable:
            raise EngineDegraded("in-memory state could not be rebuilt from the journal; restart the engine")
        authz.authorize(self.state, principal, action, org)

    # ---- identity ----------------------------------------------------
    def bootstrap(self, principal_id: str = "platform-admin") -> str:
        """Create the first platform administrator. Only possible while no principal exists."""
        with self._lock:
            self._writable()
            if self.state.principals:
                raise Forbidden("engine is already bootstrapped")
            check_id(principal_id, "principal_id")
            now = self._now()
            self._append([Draft("principal_created", None, {"principal_id": principal_id, "org_id": None, "roles": ["platform_admin"]})],
                         "bootstrap", now)
            return self._issue_token(principal_id, None, "bootstrap", now)

    def _issue_token(self, principal_id, ttl_ms, actor, now) -> str:
        token_id = "k-" + self._tokens.token_hex(6)
        secret = self._tokens.token_urlsafe(32)
        self._append([Draft("token_issued", None, {"token_id": token_id, "principal_id": principal_id,
                                                   "token_hash": hashlib.sha256(secret.encode()).hexdigest(),
                                                   "expires_ms": None if ttl_ms is None else now + ttl_ms})], actor, now)
        return f"{token_id}.{secret}"

    @validated(principal=PRINCIPAL)
    def create_org(self, principal: str, org_id: str, name: str) -> dict:
        check_org(org_id)
        if not isinstance(name, str) or not 1 <= len(name) <= 120:
            raise ValidationError("name must be 1..120 characters")

        def plan(st, now):
            if org_id in st.orgs:
                return [], None
            return [Draft("org_created", org_id, {"org_id": org_id, "name": name})], None
        self._exec(principal, "org.create", None, plan)
        return {"org_id": org_id, "name": name}

    @validated(principal=PRINCIPAL, org_id=OPT_ORG)
    def create_principal(self, principal: str, org_id: str | None, principal_id: str, roles: list) -> dict:
        check_id(principal_id, "principal_id")
        if not isinstance(roles, list) or not roles or any(r not in authz.ALL_ROLES for r in roles):
            raise ValidationError("roles must be a non-empty list of known roles")

        def plan(st, now):
            actor = st.principals[principal]
            if "platform_admin" in roles and (org_id is not None or "platform_admin" not in actor.roles):
                raise Forbidden("only a platform administrator can create platform administrators")
            if ("platform_admin" in roles) != (org_id is None):
                raise ValidationError("platform_admin principals have no organisation; all others require one")
            if org_id is not None and org_id not in st.orgs:
                raise NotFound("organisation not found")
            if actor.org is not None and actor.org != org_id:
                raise NotFound("organisation not found")
            ex = st.principals.get(principal_id)
            if ex:
                if (ex.org, sorted(ex.roles)) != (org_id, sorted(roles)):
                    raise ValidationError("principal id already exists with different attributes")
                return [], None
            return [Draft("principal_created", org_id, {"principal_id": principal_id, "org_id": org_id, "roles": sorted(set(roles))})], None
        self._exec(principal, "principal.create", org_id, plan)
        return {"principal_id": principal_id, "org_id": org_id, "roles": sorted(set(roles))}

    @validated(principal=PRINCIPAL, principal_id=ID)
    def issue_token(self, principal: str, principal_id: str, ttl_ms: int | None = None) -> str:
        with self._lock:
            self._writable()
            target = self.state.principals.get(principal_id)
            if target is None:
                raise NotFound("principal not found")
            authz.authorize(self.state, principal, "token.issue", target.org)
            if "platform_admin" in target.roles and "platform_admin" not in self.state.principals[principal].roles:
                raise Forbidden("cannot issue credentials for a platform administrator")
            if ttl_ms is not None and (not isinstance(ttl_ms, int) or isinstance(ttl_ms, bool) or ttl_ms <= 0):
                raise ValidationError("ttl_ms must be a positive integer")
            return self._issue_token(principal_id, ttl_ms, principal, self._now())

    @validated(principal=PRINCIPAL, token_id=ID)
    def revoke_token(self, principal: str, token_id: str) -> None:
        with self._lock:
            self._writable()
            tok = self.state.tokens.get(token_id)
            if tok is None:
                raise NotFound("token not found")
            owner = self.state.principals[tok.principal]
            authz.authorize(self.state, principal, "token.revoke", owner.org)
            if not tok.revoked:
                self._append([Draft("token_revoked", None, {"token_id": token_id})], principal, self._now())

    @validated(principal=PRINCIPAL, principal_id=ID)
    def disable_principal(self, principal: str, principal_id: str) -> None:
        with self._lock:
            self._writable()
            target = self.state.principals.get(principal_id)
            if target is None:
                raise NotFound("principal not found")
            authz.authorize(self.state, principal, "principal.create", target.org)
            if not target.disabled:
                self._append([Draft("principal_disabled", target.org, {"principal_id": principal_id})], principal, self._now())

    def authenticate(self, token: str) -> str:
        """Resolve a bearer token to a principal id. Constant-time secret comparison."""
        if not isinstance(token, str) or "." not in token or len(token) > 200:
            raise Unauthenticated("invalid credentials")
        token_id, secret = token.split(".", 1)
        with self._lock:
            tok = self.state.tokens.get(token_id)
            supplied = hashlib.sha256(secret.encode("utf-8", "replace")).hexdigest()
            stored = tok.hash if tok else "0" * 64
            ok = hmac.compare_digest(supplied, stored) and tok is not None
            if not ok or tok.revoked or (tok.expires_ms is not None and tok.expires_ms <= self.clock.now_ms()):
                self.metrics.inc("auth_failures")
                raise Unauthenticated("invalid credentials")
            p = self.state.principals.get(tok.principal)
            if p is None or p.disabled:
                self.metrics.inc("auth_failures")
                raise Unauthenticated("invalid credentials")
            return p.id

    @validated(principal=PRINCIPAL)
    def principal_info(self, principal: str) -> dict:
        with self._lock:
            p = self.state.principals.get(principal)
            if p is None:
                raise Unauthenticated("unknown principal")
            return {"principal_id": p.id, "org_id": p.org, "roles": list(p.roles)}

    # ---- ledger administration -----------------------------------------------
    @validated(principal=PRINCIPAL, org=ORG, account_id=ID, parent=OPT_ID)
    def open_account(self, principal, org, account_id, name, currency, type, parent=None, allow_negative=False, tags=None,
                     overdraft_limit=0):
        """`overdraft_limit` is minor units the account may go below zero (None: unlimited); allow_negative=True means None."""
        limit = None if allow_negative else overdraft_limit

        def plan(st, now):
            drafts, _ = ledger.open_account(st, org, account_id, name, currency, type, parent, limit, tags)
            return drafts, lambda s: views.account(s.accounts[key(org, account_id)])
        return self._exec(principal, "ledger.admin", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, account_id=ID)
    def restrict_account(self, principal, org, account_id, restrictions, expected_version=None):
        def plan(st, now):
            return ledger.restrict_account(st, org, account_id, restrictions, expected_version), \
                lambda s: views.account(s.accounts[key(org, account_id)])
        return self._exec(principal, "ledger.admin", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, account_id=ID)
    def close_account(self, principal, org, account_id):
        def plan(st, now):
            return ledger.close_account(st, org, account_id), lambda s: views.account(s.accounts[key(org, account_id)])
        return self._exec(principal, "ledger.admin", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, period_id=ID)
    def open_period(self, principal, org, period_id, start, end):
        def plan(st, now):
            return ledger.open_period(st, org, period_id, start, end), lambda s: views.generic(s.periods[key(org, period_id)])
        return self._exec(principal, "ledger.admin", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, period_id=ID)
    def close_period(self, principal, org, period_id):
        def plan(st, now):
            drafts, _ = ledger.close_period(st, org, period_id)
            return drafts, lambda s: views.generic(s.periods[key(org, period_id)])
        return self._exec(principal, "ledger.admin", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, rate_id=ID)
    def record_fx_rate(self, principal, org, rate_id, base, quote, rate, valid_from_ms=None, source="manual"):
        def plan(st, now):
            return ledger.record_fx_rate(st, org, rate_id, base, quote, rate, now if valid_from_ms is None else valid_from_ms, source), \
                lambda s: views.generic(s.fx_rates[key(org, rate_id)])
        return self._exec(principal, "ledger.admin", org, plan)

    def _set_config(self, principal, org, section, value):
        def plan(st, now):
            cur = st.configs.get(org, {}).get(section)
            if cur and cur["value"] == value:
                return [], lambda s: dict(s.configs[org][section])
            ver = (cur["version"] if cur else 0) + 1
            return [Draft("config_set", org, {"section": section, "version": ver, "value": value})], \
                lambda s: dict(s.configs[org][section])
        return self._exec(principal, "ledger.admin", org, plan)

    @validated(principal=PRINCIPAL, org=ORG)
    def set_policy(self, principal, org, policy):
        return self._set_config(principal, org, "policy", risk.validate_policy(policy))

    @validated(principal=PRINCIPAL, org=ORG)
    def set_routing(self, principal, org, routing_cfg):
        return self._set_config(principal, org, "routing", routing.validate_routing(routing_cfg))

    @validated(principal=PRINCIPAL, org=ORG)
    def set_settlement_accounts(self, principal, org, cfg):
        cfg = routing.validate_settlement_config(cfg)
        types = {"clearing": "liability", "bank": "asset", "fee_revenue": "revenue", "provider_fee_expense": "expense"}
        with self._lock:
            for ccy, roles in cfg.items():
                for role, aid in roles.items():
                    a = self.state.accounts.get(key(org, aid))
                    if a is None or a.currency != ccy or a.overdraft_limit is not None:
                        raise ValidationError("settlement account must exist in this currency and allow negative balances", role=role)
                    if role in types and a.type != types[role]:
                        raise ValidationError(f"settlement role {role} requires a {types[role]} account")
                    if role == "writeoff" and a.type not in ("revenue", "expense"):
                        raise ValidationError("writeoff must be a revenue or expense account")
        return self._set_config(principal, org, "settlement", cfg)

    @validated(principal=PRINCIPAL, org=ORG)
    def set_fx_accounts(self, principal, org, cfg):
        if not isinstance(cfg, dict) or not cfg:
            raise ValidationError("fx config maps currency to a clearing account")
        with self._lock:
            for ccy, aid in cfg.items():
                a = self.state.accounts.get(key(org, check_id(aid, "account")))
                if a is None or a.currency != ccy or a.overdraft_limit is not None:
                    raise ValidationError("fx clearing account must exist in its currency and allow negative balances", currency=ccy)
        return self._set_config(principal, org, "fx", dict(cfg))

    # ---- journal -------------------------------------------------------------------
    @validated(principal=PRINCIPAL, org=ORG, entry_id=ID, fx_rate_id=OPT_ID)
    def post_entry(self, principal, org, entry_id, lines, effective_date, memo="", kind="adjustment", fx_rate_id=None,
                   force=False, expected_versions=None):
        if kind not in ("standard", "adjustment"):
            raise ValidationError("direct entries must be of kind standard or adjustment")

        def plan(st, now):
            if force:
                authz.authorize(st, principal, "ledger.force", org)
            drafts, _ = ledger.post_entry(st, org, entry_id, lines, kind, effective_date, memo, None, fx_rate_id, None, None, force,
                                          expected_versions)
            return drafts, lambda s: views.entry(s.entries[key(org, entry_id)])
        return self._exec(principal, "ledger.adjust", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, entry_id=ID, reversal_id=ID, reason=STR)
    def reverse_entry(self, principal, org, entry_id, reversal_id, effective_date, reason, force=False):
        def plan(st, now):
            e = st.entries.get(key(org, entry_id))
            if e is not None and e.txn_id:
                raise ValidationError("entry belongs to a transaction; reverse the transaction instead")
            if force:
                authz.authorize(st, principal, "ledger.force", org)
            drafts, _ = ledger.reversal_entry(st, org, entry_id, reversal_id, effective_date, reason, force)
            return drafts, lambda s: views.entry(s.entries[key(org, reversal_id)])
        return self._exec(principal, "ledger.adjust", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, hold_id=ID, account_id=ID)
    def place_hold(self, principal, org, hold_id, account_id, amount, kind="reserve", expires_ms=None):
        def plan(st, now):
            drafts, _ = ledger.place_hold(st, org, hold_id, account_id, amount, kind, None, expires_ms)
            return drafts, lambda s: views.generic(s.holds[key(org, hold_id)])
        return self._exec(principal, "hold.manage", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, hold_id=ID)
    def release_hold(self, principal, org, hold_id):
        def plan(st, now):
            h = st.holds.get(key(org, hold_id))
            if h is not None and h.txn_id:
                raise ValidationError("hold is owned by a transaction")
            return ledger.close_hold(st, org, hold_id, "release"), lambda s: views.generic(s.holds[key(org, hold_id)])
        return self._exec(principal, "hold.manage", org, plan)

    # ---- transactions --------------------------------------------------------------------
    @validated(principal=PRINCIPAL, org=ORG, idempotency_key=STR)
    def submit(self, principal, org, idempotency_key, request):
        """Submit a transaction. Returns (view, duplicate). Replays of the same key and body are no-ops."""
        out = {}

        def plan(st, now):
            drafts, existing, tid = txnmod.submit(st, now, org, principal, idempotency_key, request)
            out["dup"] = existing is not None
            return drafts, lambda s: views.txn(s.txns[key(org, tid)])
        v = self._exec(principal, "txn.submit", org, plan)
        if out["dup"]:
            self.metrics.inc("idempotent_replays")
        return v, out["dup"]

    @validated(principal=PRINCIPAL, org=ORG, txn_id=ID)
    def approve(self, principal, org, txn_id, expected_version=None):
        def plan(st, now):
            return txnmod.approve(st, now, org, principal, txn_id, expected_version), lambda s: views.txn(s.txns[key(org, txn_id)])
        return self._exec(principal, "txn.approve", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, txn_id=ID, reason=STR)
    def reject(self, principal, org, txn_id, reason=""):
        def plan(st, now):
            return txnmod.reject(st, now, org, principal, txn_id, reason), lambda s: views.txn(s.txns[key(org, txn_id)])
        return self._exec(principal, "txn.approve", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, txn_id=ID, reason=STR)
    def cancel(self, principal, org, txn_id, reason="cancelled"):
        def plan(st, now):
            admin = "txn.reverse" in set().union(*(authz.PERMISSIONS[r] for r in st.principals[principal].roles))
            return txnmod.cancel(st, now, org, principal, txn_id, admin, reason), lambda s: views.txn(s.txns[key(org, txn_id)])
        return self._exec(principal, "txn.cancel", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, txn_id=ID, reason=STR)
    def reverse_txn(self, principal, org, txn_id, reason, effective_date=None, force=False, expected_version=None):
        def plan(st, now):
            if force:
                authz.authorize(st, principal, "ledger.force", org)
            return txnmod.reverse(st, now, org, principal, txn_id, reason, effective_date, force, expected_version), \
                lambda s: views.txn(s.txns[key(org, txn_id)])
        return self._exec(principal, "txn.reverse", org, plan)

    def run_scheduled(self) -> int:
        """Release scheduled transactions that are due. Returns how many were released."""
        with self._lock:
            now = self._now()
            due = txnmod.due_scheduled(self.state, now)
        n = 0
        for org, tid in due:
            def plan(st, now, org=org, tid=tid):
                return txnmod.release_scheduled(st, now, org, tid), None
            self._exec(SYSTEM, None, org, plan)
            n += 1
        return n

    def expire_due(self) -> int:
        """Expire transactions and holds whose deadline passed. Returns the number expired."""
        with self._lock:
            now = self._now()
            due = txnmod.due_expiry(self.state, now)
            hold_due = [(h.org, h.id) for k in list(self.state.active_holds)
                        if (h := self.state.holds[k]).expires_ms is not None and h.expires_ms <= now and not h.txn_id]
        n = 0
        for org, tid in due:
            def plan(st, now, org=org, tid=tid):
                return txnmod.expire(st, now, org, tid), None
            before = self.state.head_seq
            self._exec(SYSTEM, None, org, plan)
            n += self.state.head_seq > before
        for org, hid in hold_due:
            def plan(st, now, org=org, hid=hid):
                return ledger.close_hold(st, org, hid, "expire"), None
            self._exec(SYSTEM, None, org, plan)
            n += 1
        return n

    # ---- outbox, processor and settlement ---------------------------------------------------
    def pump(self, max_messages: int = 100) -> dict:
        check_int(max_messages, "max_messages", 1, 10**6)
        from .processor import pump
        return pump(self, max_messages)

    def tick_batches(self, max_items: int = 100, max_age_ms: int = 60_000) -> int:
        """Close open batches that reached a size or age threshold."""
        check_int(max_items, "max_items", 1, 10**9)
        check_int(max_age_ms, "max_age_ms", 0, 10**15)
        with self._lock:
            due = settlement.due_batches(self.state, self._now(), max_items, max_age_ms)
        for org, bid in due:
            self._exec(SYSTEM, None, org, lambda st, now, org=org, bid=bid: (settlement.close_batch(st, now, org, bid), None))
        return len(due)

    @validated(principal=PRINCIPAL, org=ORG, batch_id=ID)
    def close_batch(self, principal, org, batch_id):
        def plan(st, now):
            return settlement.close_batch(st, now, org, batch_id), lambda s: views.generic(s.batches[key(org, batch_id)])
        return self._exec(principal, "settlement.run", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, batch_id=ID)
    def submit_batch(self, principal, org, batch_id):
        def plan(st, now):
            return settlement.submit_batch(st, now, org, batch_id), lambda s: views.generic(s.batches[key(org, batch_id)])
        return self._exec(principal, "settlement.run", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, batch_id=ID)
    def reconcile_batch(self, principal, org, batch_id, lines=None):
        """Apply a provider report (supplied, or fetched from the simulated provider adapter) to a batch."""
        with self._lock:
            self._read(principal, org, "settlement.run")
            b = settlement.get_batch(self.state, org, batch_id)
            provider = self.providers.get(b.provider)
            items = settlement.batch_items_for_provider(b)
        if lines is None:
            if provider is None:
                raise ValidationError("no adapter for provider; supply report lines")
            lines = provider.settlement_report(batch_id, items)

        def plan(st, now):
            return settlement.apply_report(st, now, org, batch_id, lines), lambda s: views.generic(s.batches[key(org, batch_id)])
        return self._exec(principal, "settlement.run", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, batch_id=ID)
    def finalize_batch(self, principal, org, batch_id):
        def plan(st, now):
            return settlement.finalize_batch(st, now, org, batch_id), lambda s: views.generic(s.batches[key(org, batch_id)])
        return self._exec(principal, "settlement.run", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, exception_id=ID)
    def investigate_exception(self, principal, org, exception_id):
        def plan(st, now):
            return settlement.investigate(st, org, exception_id), lambda s: views.generic(s.exceptions[key(org, exception_id)])
        return self._exec(principal, "settlement.resolve", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, exception_id=ID, note=STR, action=STR)
    def resolve_exception(self, principal, org, exception_id, action, note):
        def plan(st, now):
            return settlement.resolve_exception(st, now, org, exception_id, action, note), \
                lambda s: views.generic(s.exceptions[key(org, exception_id)])
        return self._exec(principal, "settlement.resolve", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, dispute_id=ID, txn_id=ID, reason=STR)
    def open_dispute(self, principal, org, dispute_id, txn_id, reason, amount=None):
        def plan(st, now):
            return disputes.open_dispute(st, now, org, dispute_id, txn_id, amount, reason), \
                lambda s: views.generic(s.disputes[key(org, dispute_id)])
        return self._exec(principal, "dispute.open", org, plan)

    @validated(principal=PRINCIPAL, org=ORG, dispute_id=ID, trigger=STR)
    def advance_dispute(self, principal, org, dispute_id, trigger, force=False):
        def plan(st, now):
            if force:
                authz.authorize(st, principal, "ledger.force", org)
            return disputes.transition(st, now, org, dispute_id, trigger, force), lambda s: views.generic(s.disputes[key(org, dispute_id)])
        return self._exec(principal, "dispute.manage", org, plan)

    # ---- reads -----------------------------------------------------------------------------------
    @validated(principal=PRINCIPAL, org=ORG, account_id=ID)
    def get_account(self, principal, org, account_id):
        with self._lock:
            self._read(principal, org)
            return views.account(ledger.get_account(self.state, org, account_id))

    @validated(principal=PRINCIPAL, org=ORG)
    def list_accounts(self, principal, org):
        with self._lock:
            self._read(principal, org)
            return [views.account(a) for a in self.state.accounts.values() if a.org == org]

    @validated(principal=PRINCIPAL, org=ORG, account_id=ID)
    def rollup(self, principal, org, account_id):
        """Natural balance of an account including descendants, per currency."""
        with self._lock:
            self._read(principal, org)
            root = ledger.get_account(self.state, org, account_id)
            out, stack = {}, [root]
            while stack:
                a = stack.pop()
                stack.extend(self.state.accounts[k] for k in self.state.children.get(key(org, a.id), ()))
                t = out.setdefault(a.currency, {"balance": 0, "available": 0})
                sign = 1 if a.debit_normal == root.debit_normal else -1
                t["balance"] += sign * a.balance
                t["available"] += sign * a.available
            return out

    @validated(principal=PRINCIPAL, org=ORG, account_id=ID)
    def balance_as_of(self, principal, org, account_id, date=None, seq=None):
        if seq is not None:
            check_int(seq, "seq", 0, 10**15)
        with self._lock:
            self._read(principal, org)
            ledger.get_account(self.state, org, account_id)
            if date is not None:
                ledger.check_date(date)
            return self.state.balance_as_of(org, account_id, date, seq)

    @validated(principal=PRINCIPAL, org=ORG)
    def trial_balance(self, principal, org, date):
        with self._lock:
            self._read(principal, org)
            tb, nets = ledger.trial_balance_as_of(self.state, org, ledger.check_date(date))
            return {"date": date, "totals": tb, "balanced": all(t["debits"] == t["credits"] for t in tb.values()), "net": nets}

    @validated(principal=PRINCIPAL, org=ORG, entry_id=ID)
    def get_entry(self, principal, org, entry_id):
        with self._lock:
            self._read(principal, org)
            e = self.state.entries.get(key(org, entry_id))
            if e is None:
                raise NotFound("entry not found")
            v = views.entry(e)
            v["reversed_by"] = (self.state.reversals.get(key(org, entry_id)) or "").split("/", 1)[-1] or None
            return v

    @validated(principal=PRINCIPAL, org=ORG, account_id=OPT_ID)
    def list_entries(self, principal, org, account_id=None, limit=100):
        check_int(limit, "limit", 1, 10_000)
        with self._lock:
            self._read(principal, org)
            out = []
            for e in self.state.entries.values():
                if e.org == org and (account_id is None or any(ln["account"] == account_id for ln in e.lines)):
                    out.append(views.entry(e))
            return out[-limit:]

    @validated(principal=PRINCIPAL, org=ORG, txn_id=ID)
    def get_txn(self, principal, org, txn_id):
        with self._lock:
            self._read(principal, org)
            return views.txn(txnmod.get_txn(self.state, org, txn_id))

    @validated(principal=PRINCIPAL, org=ORG, state=OPT_STR)
    def list_txns(self, principal, org, state=None, limit=100):
        check_int(limit, "limit", 1, 10_000)
        with self._lock:
            self._read(principal, org)
            return [views.txn(t) for t in self.state.txns.values() if t.org == org and (state is None or t.state == state)][-limit:]

    @validated(principal=PRINCIPAL, org=ORG, hold_id=ID)
    def get_hold(self, principal, org, hold_id):
        with self._lock:
            self._read(principal, org)
            h = self.state.holds.get(key(org, hold_id))
            if h is None:
                raise NotFound("hold not found")
            return views.generic(h)

    @validated(principal=PRINCIPAL, org=ORG, batch_id=ID)
    def get_batch(self, principal, org, batch_id):
        with self._lock:
            self._read(principal, org)
            return views.generic(settlement.get_batch(self.state, org, batch_id))

    @validated(principal=PRINCIPAL, org=ORG)
    def list_batches(self, principal, org):
        with self._lock:
            self._read(principal, org)
            return [views.generic(b) for b in self.state.batches.values() if b.org == org]

    @validated(principal=PRINCIPAL, org=ORG, batch_id=OPT_ID)
    def list_exceptions(self, principal, org, batch_id=None):
        with self._lock:
            self._read(principal, org)
            return [views.generic(x) for x in self.state.exceptions.values() if x.org == org and (batch_id is None or x.batch_id == batch_id)]

    @validated(principal=PRINCIPAL, org=ORG, batch_id=ID)
    def reconciliation_report(self, principal, org, batch_id):
        with self._lock:
            self._read(principal, org)
            return settlement.reconciliation_report(self.state, org, batch_id)

    @validated(principal=PRINCIPAL, org=ORG, dispute_id=ID)
    def get_dispute(self, principal, org, dispute_id):
        with self._lock:
            self._read(principal, org)
            return views.generic(disputes.get_dispute(self.state, org, dispute_id))

    @validated(principal=PRINCIPAL, org=ORG, section=STR)
    def get_config(self, principal, org, section):
        with self._lock:
            self._read(principal, org)
            return dict(self.state.configs.get(org, {}).get(section) or {"version": 0, "value": None})

    def outbox_stats(self, principal=None, org=None) -> dict:
        with self._lock:
            pend = [self.state.outbox[k] for k in self.state.pending_outbox if org is None or self.state.outbox[k].org == org]
            return {"pending": len(pend), "topics": sorted({m.topic for m in pend})}

    # ---- persistence and operations ------------------------------------------------------------------
    def _checkpoint_locked(self) -> str:
        path = self.store.write_checkpoint(self.state)
        self._last_ckpt = self.state.head_seq
        self.metrics.inc("checkpoints")
        return path

    @validated(principal=PRINCIPAL)
    def checkpoint(self, principal: str = SYSTEM) -> str:
        with self._lock:
            if principal != SYSTEM:
                authz.authorize(self.state, principal, "system.admin")
            self._writable()
            return self._checkpoint_locked()

    @validated(principal=PRINCIPAL)
    def backup(self, principal: str, dest: str) -> dict:
        with self._lock:
            authz.authorize(self.state, principal, "system.admin")
            return self.store.backup(dest, self.state)

    @validated(principal=PRINCIPAL)
    def verify(self, principal: str) -> dict:
        from .integrity import verify
        with self._lock:
            authz.authorize(self.state, principal, "system.admin")
            self.store.wal.sync()
            return verify(self.store, self.state)

    @validated(principal=PRINCIPAL)
    def check_invariants(self, principal: str) -> list[str]:
        """Journal reconciliation: recompute every balance from the entries and compare with cached values."""
        from .integrity import invariants
        with self._lock:
            authz.authorize(self.state, principal, "system.admin")
            return invariants(self.state)

    @validated(principal=PRINCIPAL, org=ORG)
    def state_at(self, principal: str, org: str, seq: int) -> dict:
        """Account balances of one organisation as they were after journal sequence `seq`."""
        check_int(seq, "seq", 0, 10**15)
        from .integrity import state_at
        with self._lock:
            self._read(principal, org, "audit.read")
            st = state_at(self.store, seq)
            return {"seq": st.head_seq, "balances": {a.id: a.balance for a in st.accounts.values() if a.org == org}}

    @validated(principal=PRINCIPAL, org=ORG, kind=STR, ident=STR)
    def audit_trail(self, principal: str, org: str, kind: str, ident: str) -> list[dict]:
        from .integrity import audit_trail
        with self._lock:
            self._read(principal, org, "audit.read")
            return audit_trail(self.store, org, kind, ident)

    @validated(principal=PRINCIPAL, org=ORG, txn_id=ID)
    def reconstruct_txn(self, principal: str, org: str, txn_id: str) -> dict:
        from .integrity import reconstruct_txn
        with self._lock:
            self._read(principal, org, "audit.read")
            txnmod.get_txn(self.state, org, txn_id)
            return reconstruct_txn(self.store, org, txn_id)

    def head(self) -> dict:
        with self._lock:
            return {"seq": self.state.head_seq, "hash": self.state.head_hash, "digest": self.state.digest()}

    def stats(self) -> dict:
        with self._lock:
            s = self.state
            return {"head_seq": s.head_seq, "orgs": len(s.orgs), "accounts": len(s.accounts), "entries": len(s.entries),
                    "txns": len(s.txns), "outbox_pending": len(s.pending_outbox), "degraded": self._degraded or self.store.wal.poisoned}

    @validated(principal=PRINCIPAL, org=ORG)
    def events(self, principal: str, org: str, after_seq: int = 0, limit: int = 100) -> list[dict]:
        """Verified, hash-chained event feed for one organisation (cursor by sequence)."""
        check_int(after_seq, "after_seq", 0, 10**15)
        check_int(limit, "limit", 1, 10_000)
        with self._lock:
            self._read(principal, org, "audit.read")
            out = []
            for e in self.store.iter_events(max(after_seq + 1, 1)):
                if e["org"] == org:
                    out.append(e)
                    if len(out) >= limit:
                        break
            return out

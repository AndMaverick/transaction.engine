"""Event envelope, hashing and schema versioning.

Envelope:  {seq, ts, v, type, org, actor, data, prev, hash}
`hash` covers every other field plus `prev`, forming a tamper-evident chain.
Events are stored exactly as hashed. Older schema versions are upgraded on
read by `upcast`, after the hash has been verified against the stored form.
"""
from dataclasses import dataclass

from .canon import chain_hash, ensure_no_floats
from .errors import CorruptionError

SCHEMA_VERSION = 2


@dataclass
class Draft:
    """An event decided by a command, not yet sequenced or hashed."""
    type: str
    org: str | None
    data: dict


def _account_opened_v1(data: dict) -> dict:
    """v1 stored a boolean allow_negative; v2 stores a bounded overdraft_limit (None = unlimited)."""
    data["overdraft_limit"] = None if data.pop("allow_negative") else 0
    return data


# (event type, from version) -> function(data) -> data at version+1
UPCASTERS: dict = {("account_opened", 1): _account_opened_v1}


def upcast(event: dict) -> dict:
    v = event["v"]
    if v > SCHEMA_VERSION:
        raise CorruptionError("event written by a newer schema version", version=v, supported=SCHEMA_VERSION)
    if v == SCHEMA_VERSION:
        return event
    ev = dict(event)
    data = ev["data"]
    while v < SCHEMA_VERSION:
        fn = UPCASTERS.get((ev["type"], v))
        if fn is not None:
            data = fn(dict(data))
        v += 1
    ev["data"], ev["v"] = data, SCHEMA_VERSION
    return ev


def seal(draft: Draft, seq: int, ts: int, actor: str, prev: str, key: bytes | None) -> dict:
    ensure_no_floats(draft.data)
    body = {"seq": seq, "ts": ts, "v": SCHEMA_VERSION, "type": draft.type, "org": draft.org,
            "actor": actor, "data": draft.data, "prev": prev}
    body["hash"] = chain_hash(prev, {k: v for k, v in body.items() if k != "prev"}, key)
    return body


def verify_hash(event: dict, prev: str, key: bytes | None) -> bool:
    if event.get("prev") != prev:
        return False
    body = {k: v for k, v in event.items() if k not in ("hash", "prev")}
    return chain_hash(prev, body, key) == event.get("hash")

"""Canonical serialisation and hashing.

All hashed or compared structures use one deterministic encoding: JSON with
sorted keys, no whitespace, ASCII only. Floats are rejected everywhere money
or identifiers could flow through, so no binary floating point value can reach
the journal.
"""
import hashlib
import hmac
import json

from .errors import ValidationError

GENESIS = "0" * 64


def ensure_no_floats(obj, _path="$"):
    if isinstance(obj, float):
        raise ValidationError("floating point values are not permitted", path=_path)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValidationError("object keys must be strings", path=_path)
            ensure_no_floats(v, f"{_path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            ensure_no_floats(v, f"{_path}[{i}]")
    elif obj is not None and not isinstance(obj, (str, int, bool)):
        raise ValidationError(f"unsupported value type {type(obj).__name__}", path=_path)


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(obj) -> str:
    return sha256_hex(canonical(obj))


def chain_hash(prev: str, body: dict, key: bytes | None = None) -> str:
    """Hash of an event body linked to its predecessor; HMAC-SHA256 when a key is configured."""
    msg = prev.encode("ascii") + canonical(body)
    if key:
        return hmac.new(key, msg, hashlib.sha256).hexdigest()
    return hashlib.sha256(msg).hexdigest()


def loads_strict(data: bytes | str):
    """Parse JSON refusing floats, NaN and duplicate keys."""

    def no_float(s):
        raise ValidationError("floating point values are not permitted", value=s)

    def no_const(s):
        raise ValidationError("non-finite numbers are not permitted", value=s)

    def pairs(items):
        d = {}
        for k, v in items:
            if k in d:
                raise ValidationError("duplicate object key", key=k)
            d[k] = v
        return d

    try:
        return json.loads(data, parse_float=no_float, parse_constant=no_const, object_pairs_hook=pairs)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError(f"invalid JSON: {exc}") from None

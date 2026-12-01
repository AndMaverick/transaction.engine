"""Boundary validation of identifier-like arguments on the public Engine methods.

The HTTP layer already validates its inputs, but the library is a public API in its
own right: a wrong-typed argument must produce a ValidationError, never a TypeError
from deep inside a planner. `validated` checks the named parameters before the
method body runs, so a rejected call cannot have touched any state.
"""
import functools
import inspect

from .errors import ValidationError
from .model import check_id, check_org


def PRINCIPAL(value, name):
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise ValidationError(f"invalid {name}")
    return value


def ID(value, name):
    return check_id(value, name)


def OPT_ID(value, name):
    return value if value is None else check_id(value, name)


def ORG(value, name):
    return check_org(value)


def OPT_ORG(value, name):
    return value if value is None else check_org(value)


def STR(value, name, limit=300):
    if not isinstance(value, str) or len(value) > limit:
        raise ValidationError(f"{name} must be a string of at most {limit} characters")
    return value


def OPT_STR(value, name):
    return value if value is None else STR(value, name)


def validated(**checks):
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                bound = sig.bind(*args, **kwargs)
            except TypeError as exc:
                raise ValidationError(f"bad call: {exc}") from None
            for name, check in checks.items():
                if name in bound.arguments:
                    check(bound.arguments[name], name)
            return fn(*args, **kwargs)
        return wrapper
    return deco

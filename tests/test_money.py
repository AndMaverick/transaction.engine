import ast
import pathlib
from fractions import Fraction

import pytest
from hypothesis import given, strategies as st

from txengine import money
from txengine.errors import ValidationError
from txengine.money import Money, allocate, bps_of, convert, format_amount, parse_amount, parse_rate


def test_parse_and_format_roundtrip_examples():
    assert parse_amount("12.34", "USD") == 1234
    assert parse_amount("12", "USD") == 1200
    assert parse_amount("12.30", "USD") == 1230
    assert parse_amount("0.001", "KWD") == 1
    assert parse_amount("500", "JPY") == 500
    assert format_amount(1234, "USD") == "12.34"
    assert format_amount(5, "USD") == "0.05"
    assert format_amount(-5, "USD") == "-0.05"
    assert format_amount(7, "JPY") == "7"
    assert format_amount(1, "KWD") == "0.001"


@pytest.mark.parametrize("bad", ["", "1.234", "-1", "1e3", " 1", "1.", ".5", "NaN", "1,00", "0x10", "99999999999999999999", "12.34\n", "1\n"])
def test_parse_rejects_malformed_or_excess_precision(bad):
    with pytest.raises(ValidationError):
        parse_amount(bad, "USD")


def test_trailing_zero_precision_is_accepted_but_nonzero_rejected():
    assert parse_amount("1.500", "USD") == 150
    with pytest.raises(ValidationError):
        parse_amount("1.501", "USD")
    with pytest.raises(ValidationError):
        parse_amount("1.5", "JPY")


def test_floats_are_rejected_everywhere():
    with pytest.raises(ValidationError):
        parse_amount(12.34, "USD")
    with pytest.raises(ValidationError):
        money.check_minor(12.0)
    with pytest.raises(ValidationError):
        money.check_minor(True)
    with pytest.raises(ValidationError):
        parse_rate(1.25)


@given(st.integers(min_value=0, max_value=10**15), st.sampled_from(sorted(money.CURRENCIES)))
def test_roundtrip_property(minor, ccy):
    assert parse_amount(format_amount(minor, ccy), ccy) == minor


def test_classic_float_trap_is_exact():
    # 0.1 + 0.2 != 0.3 in binary floating point; minor units are exact.
    assert parse_amount("0.10", "USD") + parse_amount("0.20", "USD") == parse_amount("0.30", "USD")


def test_money_arithmetic_and_currency_safety():
    a, b = Money.of("10.00", "USD"), Money.of("2.50", "USD")
    assert (a + b).minor == 1250 and (a - b).minor == 750 and (-a).minor == -1000
    assert b < a and b <= b
    with pytest.raises(ValidationError):
        a + Money.of("1.00", "EUR")
    assert str(a) == "10.00 USD"


def test_fx_conversion_half_even_and_exponent_change():
    r = parse_rate("1.0825")
    assert convert(10000, "USD", "EUR", r) == 10825
    assert convert(10000, "USD", "JPY", parse_rate("150.5")) == 15050
    # 1.00 USD at 150.5 JPY/USD = 150.5 JPY, half-even gives 150 (even), 2.00 USD gives 301
    assert convert(100, "USD", "JPY", parse_rate("150.5")) == 150
    assert convert(300, "USD", "JPY", parse_rate("150.5")) == 452   # 451.5 -> 452 (even)
    assert convert(1, "USD", "KWD", parse_rate("0.3")) == 3         # 0.01 USD -> 0.003 KWD


@given(st.integers(min_value=0, max_value=10**12), st.integers(min_value=0, max_value=20000))
def test_bps_rounding_is_exact_rational(amount, bps):
    exact = Fraction(amount * bps, 10000)
    got = bps_of(amount, bps)
    assert abs(Fraction(got) - exact) <= Fraction(1, 2)


@given(st.integers(min_value=0, max_value=10**12), st.lists(st.integers(min_value=0, max_value=1000), min_size=1, max_size=12))
def test_allocate_conserves_total(total, weights):
    if sum(weights) == 0:
        with pytest.raises(ValidationError):
            allocate(total, weights)
        return
    parts = allocate(total, weights)
    assert sum(parts) == total
    assert all(p >= 0 for p in parts)
    for p, w in zip(parts, weights):
        assert abs(Fraction(p) - Fraction(total * w, sum(weights))) < 1


def test_money_modules_contain_no_float_usage():
    """Static check: money-bearing modules never use float literals, float() or true division."""
    root = pathlib.Path(money.__file__).parent
    for name in ("money", "ledger", "txn", "state", "settlement", "risk", "routing", "reconcile", "disputes", "model"):
        tree = ast.parse((root / f"{name}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, float):
                pytest.fail(f"{name}.py uses a float literal")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
                pytest.fail(f"{name}.py calls float()")
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                pytest.fail(f"{name}.py uses true division at line {node.lineno}")

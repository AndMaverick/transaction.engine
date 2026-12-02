"""Fixed-precision money. Amounts are integers in currency minor units.

No float is ever accepted or produced. Exchange and percentage arithmetic uses
exact rationals (fractions.Fraction) and rounds half-to-even at an explicit
point, so results are reproducible and independent of platform floating point.
"""
import re
from dataclasses import dataclass
from fractions import Fraction

from .errors import ValidationError

# Minor-unit exponent per supported currency (ISO 4217 exponents).
CURRENCIES = {
    "USD": 2, "EUR": 2, "GBP": 2, "CHF": 2, "CAD": 2, "AUD": 2, "AED": 2, "INR": 2,
    "JPY": 0, "KRW": 0,
    "KWD": 3, "BHD": 3,
}

MAX_MINOR = 10**18  # hard ceiling on any single amount, keeps sums far from any bound

_DECIMAL = re.compile(r"^(-)?(\d{1,18})(?:\.(\d{1,12}))?\Z", re.ASCII)   # ASCII only: \d alone also matches other scripts' digits
_RATE = re.compile(r"^(\d{1,12})(?:\.(\d{1,12}))?\Z", re.ASCII)


def exponent(currency: str) -> int:
    try:
        return CURRENCIES[currency]
    except (KeyError, TypeError):
        raise ValidationError("unsupported currency", currency=str(currency)[:16]) from None


def check_minor(value, what: str = "amount") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{what} must be an integer number of minor units")
    if abs(value) > MAX_MINOR:
        raise ValidationError(f"{what} out of range")
    return value


def parse_amount(text, currency: str, allow_negative: bool = False) -> int:
    """Parse a decimal string such as "12.34" to minor units. Rejects excess precision."""
    if not isinstance(text, str):
        raise ValidationError("amount must be a decimal string")
    m = _DECIMAL.match(text)
    if not m:
        raise ValidationError("malformed amount", amount=text[:40])
    neg, whole, frac = m.groups()
    exp = exponent(currency)
    frac = frac or ""
    if len(frac) > exp:
        if frac[exp:].strip("0"):
            raise ValidationError("amount has more precision than the currency allows", amount=text, currency=currency)
        frac = frac[:exp]
    minor = int(whole + frac.ljust(exp, "0"))
    if neg:
        if not allow_negative and minor:
            raise ValidationError("negative amount not permitted")
        minor = -minor
    return check_minor(minor)


def format_amount(minor: int, currency: str) -> str:
    exp = exponent(currency)
    sign = "-" if minor < 0 else ""
    digits = str(abs(minor)).rjust(exp + 1, "0")
    if exp == 0:
        return sign + digits
    return f"{sign}{digits[:-exp]}.{digits[-exp:]}"


def parse_rate(text) -> Fraction:
    """Parse an exchange rate decimal string to an exact positive rational."""
    if not isinstance(text, str):
        raise ValidationError("rate must be a decimal string")
    m = _RATE.match(text)
    if not m:
        raise ValidationError("malformed rate", rate=str(text)[:40])
    whole, frac = m.groups()
    frac = frac or ""
    value = Fraction(int(whole + frac), 10 ** len(frac))
    if value <= 0:
        raise ValidationError("rate must be positive")
    return value


def convert(minor: int, src: str, dst: str, rate: Fraction) -> int:
    """Convert `minor` units of `src` into `dst` at `rate` (1 src major = rate dst major), half-even."""
    exact = Fraction(minor) * rate * Fraction(10 ** exponent(dst), 10 ** exponent(src))
    return round(exact)


def bps_of(minor: int, bps: int) -> int:
    """`bps` basis points of `minor`, rounded half-to-even."""
    return round(Fraction(minor * bps, 10_000))


def allocate(total: int, weights: list[int]) -> list[int]:
    """Split `total` by integer weights using the largest remainder method.

    The parts always sum to `total`; ties go to the lowest index. Deterministic.
    """
    if total < 0 or not weights or any(w < 0 for w in weights) or sum(weights) == 0:
        raise ValidationError("invalid allocation request")
    wsum = sum(weights)
    base = [total * w // wsum for w in weights]
    rems = [(total * w % wsum, -i) for i, w in enumerate(weights)]
    left = total - sum(base)
    for _, neg_i in sorted(rems, reverse=True)[:left]:
        base[-neg_i] += 1
    return base


@dataclass(frozen=True, slots=True)
class Money:
    minor: int
    currency: str

    def __post_init__(self):
        exponent(self.currency)
        check_minor(self.minor)

    @classmethod
    def of(cls, text: str, currency: str) -> "Money":
        return cls(parse_amount(text, currency, allow_negative=True), currency)

    def _same(self, other: "Money"):
        if not isinstance(other, Money) or other.currency != self.currency:
            raise ValidationError("currency mismatch")

    def __add__(self, other: "Money") -> "Money":
        self._same(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._same(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.minor, self.currency)

    def __lt__(self, other: "Money") -> bool:
        self._same(other)
        return self.minor < other.minor

    def __le__(self, other: "Money") -> bool:
        self._same(other)
        return self.minor <= other.minor

    def to(self, dst: str, rate: Fraction) -> "Money":
        return Money(convert(self.minor, self.currency, dst, rate), dst)

    def allocate(self, weights: list[int]) -> list["Money"]:
        return [Money(p, self.currency) for p in allocate(self.minor, weights)]

    def __str__(self) -> str:
        return f"{format_amount(self.minor, self.currency)} {self.currency}"

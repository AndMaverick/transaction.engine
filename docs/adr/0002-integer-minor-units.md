# ADR 0002: Integer minor units; exact rational arithmetic; no floats

Status: accepted. Applies to version 0.1.0.

## Context

Binary floating point cannot represent most decimal amounts and its rounding depends on evaluation order. A ledger that loses a cent to rounding fails reconciliation for no visible reason.

## Decision

Amounts are Python integers in a currency's minor units. `money.py` rejects floats and booleans at every boundary and `canon.ensure_no_floats` rejects any float inside an event before it is hashed. Percentages, fees and FX conversion use `fractions.Fraction` and round half to even at an explicit, single point. `Money.allocate` splits a total by integer weights so that the parts always sum to the total. Decimal strings are the API representation of amounts.

## Consequences

- Results are identical on every platform and Python build.
- Every conversion states its rounding point; FX postings carry the rate identifier that produced them.
- Python integers are unbounded, so overflow is not a concern; amounts are nevertheless range-checked at the boundary.

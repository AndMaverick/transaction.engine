import pytest

from txengine import fsm
from txengine.errors import IllegalTransition


@pytest.mark.parametrize("machine", list(fsm.MACHINES.values()), ids=lambda m: m.name)
def test_every_state_reachable_and_terminals_have_no_exits(machine):
    seen, frontier = {machine.initial}, [machine.initial]
    while frontier:
        s = frontier.pop()
        for t in machine.table.get(s, {}).values():
            if t not in seen:
                seen.add(t)
                frontier.append(t)
    assert seen == machine.states
    for s in machine.terminal:
        assert machine.triggers(s) == []


@pytest.mark.parametrize("machine", list(fsm.MACHINES.values()), ids=lambda m: m.name)
def test_all_undefined_transitions_are_rejected(machine):
    triggers = {t for row in machine.table.values() for t in row}
    for s in machine.states:
        for t in triggers:
            if machine.can(s, t):
                assert machine.next(s, t) in machine.states
            else:
                with pytest.raises(IllegalTransition):
                    machine.next(s, t)


def test_mermaid_rendering_mentions_every_transition():
    text = fsm.TXN.to_mermaid()
    assert text.startswith("stateDiagram-v2")
    for s, row in fsm.TXN.table.items():
        for trig, to in row.items():
            assert f"{s} --> {to}: {trig}" in text


def test_transaction_machine_key_properties():
    assert fsm.TXN.is_terminal("settled") and fsm.TXN.is_terminal("reversed")
    assert not fsm.TXN.can("settled", "reverse")           # settled funds are not reversible
    assert not fsm.TXN.can("failed", "post")               # failure is final
    assert not fsm.TXN.can("posted", "capture")

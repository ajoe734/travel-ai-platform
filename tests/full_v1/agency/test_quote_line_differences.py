from dataclasses import replace

import pytest

from test_itinerary_state import BASE, RIDE, ROWS, SCOPE, project, revise


def test_offsetting_prices_keep_both_lines_and_directions():
    ticket = next(line for line in BASE.lines if line.item == "pass")
    higher = replace(RIDE, amount_minor=3900)
    lower = replace(ticket, amount_minor=1100)
    new = replace(
        revise(amount_minor=3900),
        lines=(BASE.lines - {RIDE, ticket}) | {higher, lower},
    )
    state = project(previous=BASE, quote=new, valid_consent=BASE)
    assert state.delta_minor == {"JPY": 0}
    assert state.changed == {"ride", "pass"}
    assert list(state.line_differences) == ["pass", "ride"]
    for item, before, after in (("pass", ticket, lower), ("ride", RIDE, higher)):
        diff = state.line_differences[item]
        assert (diff.before, diff.after) == (before, after)
    assert state.affected == {"ride", "tour", "pass"}
    assert state.required_consent == new
    assert state == project(reversed(ROWS), previous=BASE, quote=new, valid_consent=BASE)
    accepted = project(previous=BASE, quote=new, valid_consent=new)
    assert accepted == replace(state, required_consent=None)


@pytest.mark.parametrize(
    "change",
    [
        {"scope": replace(SCOPE, tenant_id="other")},
        {"scope": replace(SCOPE, work_id="other")},
        {"scope": replace(SCOPE, quote_id="other")},
        {"revision": 3},
        {"revision": 4},
        {"content_hash": "snapshot-v3"},
        {"lines": revise(item="other").lines},
        {
            "lines": frozenset(
                replace(line, kind={"接送": "票券", "票券": "接送"}.get(line.kind, line.kind))
                for line in BASE.lines
            )
        },
    ],
)
def test_reject_unrelated_or_out_of_order_previous(change):
    with pytest.raises(ValueError, match="同案同分項"):
        project(previous=replace(BASE, **change), quote=revise(amount_minor=3900))


def test_new_revision_without_line_changes_still_requires_new_consent():
    new = revise()
    state = project(previous=BASE, quote=new, valid_consent=BASE)
    assert state.line_differences == {}
    assert state.changed == frozenset()
    assert state.delta_minor == {}
    assert state.required_consent == new
    assert state == project(quote=new, valid_consent=replace(new, revision=2))

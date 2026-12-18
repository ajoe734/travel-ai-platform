"""UI-12 合成觀測。維持畫面文案正確，單獨破壞控制項證據。"""

import pytest

from accessibility_assertions import assert_mobile_decision
from test_accessibility_assertions import mobile


def scenario(expired):
    trace = mobile()
    if not expired:
        del trace[4:6]
    return trace


@pytest.mark.parametrize("expired", [False, True])
def test_text_only(expired):
    trace = scenario(expired)
    for event in trace:
        if event["kind"] == "view":
            del event["controls"]
    with pytest.raises(AssertionError, match="#3 view 欄位不符"):
        assert_mobile_decision(trace, expired=expired)


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("field", ["id", "label", "visible", "operable"])
def test_missing_control_field(index, field):
    trace = mobile()
    del trace[2]["controls"][index][field]
    with pytest.raises(AssertionError, match=r"#3 view\.controls"):
        assert_mobile_decision(trace)


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("field", ["visible", "operable"])
@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_unusable_or_unverified(index, field, value):
    trace = mobile()
    trace[2]["controls"][index][field] = value
    with pytest.raises(AssertionError, match=r"#3 view\.controls"):
        assert_mobile_decision(trace)


@pytest.mark.parametrize("change", ["missing", "duplicate", "extra", "wrong_label", "swapped_ids"])
def test_control_identity(change):
    trace = mobile()
    controls = trace[2]["controls"]
    first, second, _ = controls
    if change == "missing":
        controls.pop()
    elif change == "duplicate":
        second["id"] = first["id"]
    elif change == "extra":
        controls.append(dict(first, id="approve_all"))
    elif change == "wrong_label":
        first["label"] = second["label"]
    else:
        first["id"], second["id"] = second["id"], first["id"]
    with pytest.raises(AssertionError, match=r"#3 view\.controls"):
        assert_mobile_decision(trace)


@pytest.mark.parametrize("expired,index", [
    (True, 5),  # 同店失效
    (True, 7), (True, 9),  # 失效後切店，晚到前後
    (False, 5), (False, 7),  # 有效時切店，晚到前後
])
@pytest.mark.parametrize("change", ["missing", "active", "disabled"])
def test_cleared_controls(expired, index, change):
    trace = scenario(expired)
    assert_mobile_decision(iter(trace), expired=expired)
    view = trace[index]
    if change == "missing":
        del view["controls"]
    else:
        view["controls"].append(dict(trace[2]["controls"][0], operable=change == "active"))
    with pytest.raises(AssertionError, match=rf"#{index + 1} view(?:\.controls| 欄位不符)"):
        assert_mobile_decision(trace, expired=expired)

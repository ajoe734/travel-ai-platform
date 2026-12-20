"""UI-05 合成觀測。保持 actions 文字正確，單獨破壞實際操作證據。"""

import pytest

from accessibility_assertions import assert_without_audio
from test_accessibility_assertions import silent


def test_text_only():
    trace = silent()
    for event in trace:
        if event["kind"] == "view":
            event.pop("controls", None)
    with pytest.raises(AssertionError, match="UI-05 #2 view 欄位不符"):
        assert_without_audio(trace)


@pytest.mark.parametrize("view,index", [(1, 0), (1, 1), (3, 0)])
@pytest.mark.parametrize("field", ["visible", "operable"])
@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_unusable_control(view, index, field, value):
    trace = silent()
    trace[view]["controls"][index][field] = value
    with pytest.raises(AssertionError, match=rf"UI-05 #{view + 1} view\.controls"):
        assert_without_audio(trace)


@pytest.mark.parametrize("view", [1, 3])
@pytest.mark.parametrize("change", ["missing", "duplicate", "extra", "wrong_label", "wrong_id"])
def test_hold_control(view, change):
    trace = silent()
    controls = trace[view]["controls"]
    hold = controls[-1]
    if change == "missing":
        controls.pop()
    elif change == "duplicate":
        controls.append(hold.copy())
    elif change == "extra":
        controls.append(dict(hold, id="retry_hold", label="重送保留"))
    elif change == "wrong_label":
        hold["label"] = "接手"
    else:
        hold["id"] = "retry_hold"
    with pytest.raises(AssertionError, match=rf"UI-05 #{view + 1} view\.controls"):
        assert_without_audio(trace)


def test_swapped_bindings():
    trace = silent()
    takeover, hold = trace[1]["controls"]
    takeover["id"], hold["id"] = hold["id"], takeover["id"]
    with pytest.raises(AssertionError, match=r"UI-05 #2 view\.controls"):
        assert_without_audio(trace)


@pytest.mark.parametrize("visible,operable", [(True, True), (True, False), (False, False)])
def test_takeover_after_end(visible, operable):
    trace = silent()
    takeover = dict(trace[1]["controls"][0], visible=visible, operable=operable)
    trace[3]["controls"].insert(0, takeover)
    with pytest.raises(AssertionError, match=r"UI-05 #4 view\.controls"):
        assert_without_audio(trace)

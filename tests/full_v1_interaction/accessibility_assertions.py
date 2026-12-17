"""FV1-INTERACTION 的可及性演練。只消費觀測，不驅動畫面或推算結果。"""

from journey_assertions import Events, _Trace


def assert_keyboard_focus(events: Events, *, removed: bool) -> None:
    """鍵盤開關決策，分別演練原按鈕保留和消失。"""
    t = _Trace("UI-03/12", events)
    origin = t.expect("open", "shop", "work", "trigger", "fallback", "entry", via="keyboard")
    context = dict(shop=origin["shop"], work=origin["work"])
    trigger, fallback, entry = origin["trigger"], origin["fallback"], origin["entry"]
    t.check(len({trigger, fallback, entry}) == 3, "焦點目標必須可區分")

    def focus(target, inside):
        t.expect("focus", **context, target=target, inside=inside, visible=True)

    focus(entry, True)
    if removed:
        t.expect("removed", **context, target=trigger)
        focus(entry, True)
    t.expect("close", **context, via="keyboard", trigger_present=not removed)
    focus(fallback if removed else trigger, False)
    reading = t.expect("focus", "target", **context, inside=False, visible=True)["target"]
    t.check(reading != entry and (not removed or reading != trigger), "焦點留在已移除元件")
    t.expect("late", "request", **context, source="notification")
    focus(reading, False)
    t.end()

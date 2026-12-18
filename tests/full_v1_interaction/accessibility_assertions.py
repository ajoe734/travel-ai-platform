"""FV1-INTERACTION 的可及性演練。只消費觀測，不驅動畫面或推算結果。"""

from journey_assertions import Events, _Trace


def assert_keyboard_focus(events: Events, *, removed: bool) -> None:
    """鍵盤開關決策，分別演練原按鈕保留和消失。"""
    t = _Trace("UI-03/12", events)
    origin = t.expect("open", "shop", "work", "trigger", "fallback", "entry", "draft", via="keyboard")
    context = dict(shop=origin["shop"], work=origin["work"])
    trigger, fallback, entry = origin["trigger"], origin["fallback"], origin["entry"]
    draft = origin["draft"]
    t.check(len({trigger, fallback, entry, draft}) == 4, "焦點目標必須可區分")

    def focus(target, inside):
        t.expect("focus", **context, target=target, inside=inside, visible=True)

    focus(entry, True)
    if removed:
        t.expect("removed", **context, target=trigger)
        focus(entry, True)
    t.expect("close", **context, via="keyboard", trigger_present=not removed)
    focus(fallback if removed else trigger, False)
    focus(draft, False)
    t.expect("late", "request", **context, source="notification")
    focus(draft, False)
    t.end()


def _check_control_flags(t, view):
    # 巢狀容器的相等比較會將 1 視為 True，觀測必須是布林值。
    for control in view["controls"]:
        for field in ("visible", "operable"):
            t.check(control[field] is True, f"view.controls.{control['id']}.{field} 須為 true")


def assert_mobile_decision(events: Events, *, expired: bool = True) -> None:
    """手機檢閱交通調價，授權有效或到期後切店，舊請求晚到。"""
    t = _Trace("UI-12", events)
    opened = t.expect("open", "shop", "grant", "request", "work", "version", device="mobile")
    scope = {key: opened[key] for key in ("shop", "grant", "work", "version")}
    shop, request = opened["shop"], opened["request"]
    t.expect("result", **scope, request=request)
    view = t.expect("view", **scope, device="mobile", source_shop=shop, applied=request,
                    reason="交通調價超出原同意範圍，需重新確認本案價格",
                    evidence="交通供應商調價，整案由 18,600 元變為 18,900 元，增加 300 元",
                    options=["保留原案", "改用新價並重新詢問旅客", "退回補充"],
                    controls=[
                        dict(id="keep_original", label="保留原案", visible=True, operable=True),
                        dict(id="requote_traveler", label="改用新價並重新詢問旅客", visible=True, operable=True),
                        dict(id="request_details", label="退回補充", visible=True, operable=True),
                    ])
    _check_control_flags(t, view)
    stale = t.expect("refresh", "request", **scope)["request"]
    t.check(stale != request, "刷新重用請求")

    def cleared(current, grant):
        t.expect("view", device="mobile", shop=current, grant=grant, source_shop=None,
                 applied=None, work=None, version=None, reason=None, evidence=None, options=[], controls=[])

    if expired:
        t.expect("expired", shop=shop, grant=scope["grant"])
        cleared(shop, None)
    other = t.expect("switch", "shop", "grant", "request")
    t.check(other["shop"] != shop and other["grant"] != scope["grant"], "切店未更換範圍")
    t.check(other["request"] not in (request, stale), "切店重用請求")
    cleared(other["shop"], other["grant"])
    t.expect("late", **scope, request=stale)
    cleared(other["shop"], other["grant"])
    t.end()


def assert_without_audio(events: Events) -> None:
    """商家無法播放音訊，通話結束後仍有待查核的工作。"""
    t = _Trace("UI-05", events)
    opened = t.expect("open", "shop", "grant", "work", "call", audio_available=False)
    scope = {key: opened[key] for key in ("shop", "grant", "work", "call")}

    def view(status, bindings):
        observed = t.expect(
            "view", **scope, audio_available=False, status_text=status,
            transcript="旅客要求從週六改到週日", result_text="週六保留結果待確認",
            actions=[label for _, label in bindings], complete=False,
            controls=[dict(id=action, label=label, visible=True, operable=True)
                      for action, label in bindings],
        )
        _check_control_flags(t, observed)

    hold = ("check_hold", "查核保留")
    view("通話中", [("takeover", "接手"), hold])
    t.expect("audio_ended", **scope)
    view("通話已結束", [hold])
    t.end()

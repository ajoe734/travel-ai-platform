"""J-12、J-13 合成觀測。只驗斷言，FV1-APP 另接正式來源、畫面與外送。"""

from functools import partial

import pytest

from improvement_journey_assertions import assert_j12, assert_j13


def row(kind, **fields):
    return dict(kind=kind, tenant="旅運", shop="山海", improvement="I",
                period="2026-11-01/2026-12-01", timezone="Asia/Taipei",
                channels=["web", "A"], **fields)


def finish(plan, actions, decision=False, allowed=True, effect="待觀察"):
    if decision:
        rows = [row("decision_view", **plan, actor="經營者", authorized=False),
                row("decision", **plan, actor="經營者", grant="G", approved=allowed)]
    else:
        rows = [row("policy", **plan, grant="G", authorized=allowed)]
    if not allowed:
        return rows + [row("stopped_view", **plan, executed=False, work=None)]

    work = dict(**plan, grant="G", work="W")
    rows.append(row("work", **work, status="ACTIVE"))
    proofs = []
    for i, (channel, content) in enumerate(actions):
        sent = dict(**work, channel=channel, content=content, key=f"K{i}")
        proofs.append(f"P{i}")
        reply = row("result", **sent, proof=f"P{i}", status="VERIFIED")
        rows.extend([row("send", **sent), reply, reply.copy()])
    rows.append(row("completed", **work, proofs=proofs))
    work.update(started="2026-12-01T00:00+08:00")
    rows.append(row("work_view", **work, proofs=proofs, complete=True, effect="待觀察"))
    if effect == "待觀察":
        return rows
    obs = dict(**work, after_period="2026-12-01/2027-01-01", interference="跨年活動",
               comparable=True, ref="R")
    if plan["action"] == "補齊接送說明":
        obs.update(before_sample=160, before=32, before_human_minutes=80,
                   before_reason="接送例外", metric="接送詢問率")
        result = dict(sample=160, outcome=20, human_minutes=60, saved_minutes=20,
                      external_minutes=180, human_reason="接送例外")
    else:
        obs.update(before_sample=100, before=112400, currency="TWD",
                   metric="known_cost_contribution", missing_fulfillment=8)
        result = dict(sample=100, outcome=116000, complaints=2, before_complaints=2)
    obs.update(result if effect == "已觀察" else dict(sample=0, outcome=None))
    return rows + [row("observation", **obs), row("effect_view", **obs, effect=effect)]


def revenue(linked=True, action="補成本", converted=False, **kwargs):
    goal = "提高已知貢獻並維持服務品質"
    data = dict(goal=goal, source="訂單", as_of="2026-12-01T00:00+08:00",
                currency="TWD", currency_scale_ref="TWD-0", unit="minor", inquiries=200,
                orders=100 if linked else None, unlinked_orders=0 if linked else 8)
    rows = [
        row("open", goal=goal),
        row("revenue_source", **data, refund_adjusted_revenue=428600),
        row("revenue_view", **data, dimension="渠道", conversion="100/200" if linked else None,
            refund_adjusted_revenue=428600 if linked else None),
    ]
    if not linked:
        return rows
    fx = dict(goal=goal, currency="USD", currency_scale_ref="USD-2", unit="minor",
              amount=10000, basis="銀行 2026-11-30 USD/TWD 32" if converted else None)
    gaps = ["O1", "O2", "O3", "O4", "O5", "O6", "O7", "O8"]
    amounts = dict(**data, cost_ref="C", refund_adjusted_revenue=428600, known_cost=316200,
                   known_cost_contribution=112400, missing_fulfillment=8)
    channel, terms = {"補成本": ("成本系統", "取得八筆既有履約成本"),
                      "調價": ("web", "官網雙人房每晚 TWD 1800"),
                      "新承諾": ("web", "官網雙人房含早餐")}[action]
    plan = dict(goal=goal, source="訂單", cost_ref="C", unknown="八筆履約成本",
                missing_orders=gaps,
                method="比較已知貢獻與客訴", version=1, action=action, terms=terms)
    rows += [
        row("currency_source", **fx),
        row("currency_view", **fx, separate=not converted, twd=3200 if converted else None),
        row("profit_source", **amounts, missing_orders=gaps),
        row("profit_view", **amounts, label="已知成本後貢獻", adjacent=True),
        row("ask_costs", goal=goal, cost_ref="C"),
        row("gap_view", goal=goal, cost_ref="C", missing_fulfillment=8, missing_orders=gaps),
        row("proposal_view", **plan, revenue=428600, contribution=112400,
            workload="現場需核對八筆", customer="維持原訂單條件"),
    ]
    return rows + finish(plan, [(channel, terms)], decision=action != "補成本", **kwargs)


def operations(**kwargs):
    goal = "減少接送重複詢問與人工負擔"
    cases = dict(goal=goal, topic="接送", source="客服", inquiries=32, cases=160,
                 order_link=False, as_of="2026-12-01T00:00+08:00")
    sample = dict(sample_id="S", sample_channel="web", sample_text="有接送嗎？")
    ops = dict(goal=goal, as_of="2026-12-01T00:00+08:00", report="核對紀錄", eligible_work=158, verified_automatic=126,
               processing=18, needs_human=2, waiting=12, manual_recovery_in_numerator=0,
               human_minutes=80, ai_minutes=50, external_minutes=240,
               human_reason="接送例外", wait_reason="車行回覆")
    terms = dict(goal=goal, web="含接送", A="不含接送", policy_ref="規則")
    plan = dict(**terms, source="客服", report="核對紀錄", action="補齊接送說明", version=1,
                unknown="未回覆原因", method="比較接送詢問率、人工接手原因與投入時間")
    return [
        row("open", goal=goal),
        row("case_source", **cases, **sample),
        row("customer_view", **cases, unanswered="未知", lost_revenue=None),
        row("sample_view", **cases, **sample),
        row("work_source", **ops, recovered_work="W-R"),
        row("operations_view", **ops, metric="fully_automated_rate",
            excluded_work="W-R", rule="可驗收且全自動核對完成，排除人工補救"),
        row("channel_source", **terms),
        row("proposal_view", **plan),
    ] + finish(plan, [("web", "含接送"), ("A", "不含接送")], **kwargs)


@pytest.mark.parametrize("check,fixture,options", [
    (assert_j12, revenue, {}),
    (assert_j12, revenue, dict(linked=False)),
    (assert_j12, revenue, dict(action="調價", allowed=False)),
    (assert_j12, revenue, dict(action="調價", converted=True, effect="已觀察")),
    (assert_j12, revenue, dict(action="新承諾", effect="資料不足")),
    (assert_j12, revenue, dict(allowed=False)),
    (assert_j13, operations, {}),
    (assert_j13, operations, dict(allowed=False)),
    (assert_j13, operations, dict(effect="資料不足")),
    (assert_j13, operations, dict(effect="已觀察")),
])
def test_trace_and_every_transition(check, fixture, options):
    rows = fixture(**options)
    check(iter(rows), **options)
    for i, event in enumerate(rows):
        def reject(events, position):
            with pytest.raises(AssertionError, match=rf"^J-{check.__name__[-2:]} #{position} "):
                check(iter(events), **options)

        # 兩次相同回覆無法在第一筆區分，首個可辨識位置才拒絕。
        end = i + 1
        while end < len(rows) and rows[end] == event:
            end += 1
        reject(rows[:i] + rows[i+1:], end)
        reject(rows[:i] + [event] + rows[i:], end + 1)
        if end == i + 1 and end < len(rows):
            reject(rows[:i] + [rows[end], event] + rows[end+1:], i + 1)
        for field in event:
            reject(rows[:i] + [{k: v for k, v in event.items() if k != field}] + rows[i+1:], i + 1)
        if i:
            for field in ("tenant", "shop", "improvement", "period", "work"):
                if field in event:
                    # 工作建立後，下一筆外送才可比對首次出現的 work。
                    first_work = field == "work" and event["kind"] == "work"
                    reject(rows[:i] + [event | {field: "其他"}] + rows[i+1:],
                               i + 2 if first_work else i + 1)


@pytest.mark.parametrize("check,rows,kind,change", [
    (assert_j12, revenue(), "profit_view", dict(label="淨利")),
    (assert_j13, operations(), "operations_view", dict(eligible_work=160)),
    (partial(assert_j12, action="調價"), revenue(action="調價"), "decision", dict(approved=False)),
    (assert_j13, operations(), "proposal_view", dict(web="不含接送", A="含接送")),
    (partial(assert_j13, effect="資料不足"), operations(effect="資料不足"), "effect_view",
     dict(effect="已改善", outcome=20)),
    (partial(assert_j12, linked=False), revenue(False), "revenue_view", dict(conversion="100/200")),
    (assert_j12, revenue(), "revenue_view", dict(channels=["A"])),
    (assert_j12, revenue(), "currency_view", dict(separate=False, twd=3200)),
    (assert_j12, revenue(), "profit_view", dict(adjacent=False)),
    (assert_j12, revenue(), "profit_view", dict(missing_fulfillment=0)),
    (assert_j12, revenue(), "profit_source", dict(known_cost_contribution=428600)),
    (assert_j12, revenue(), "send", dict(content="調價")),
    (assert_j13, operations(), "customer_view", dict(cases=158)),
    (assert_j13, operations(), "customer_view", dict(unanswered="不滿意")),
    (assert_j13, operations(), "customer_view", dict(lost_revenue=500)),
    (assert_j13, operations(), "operations_view", dict(manual_recovery_in_numerator=1)),
    (assert_j13, operations(), "operations_view", dict(verified_automatic=127)),
    (assert_j13, operations(), "send", dict(content="不含接送")),
    (partial(assert_j13, effect="已觀察"), operations(effect="已觀察"), "effect_view",
     dict(saved_minutes=80)),
])
def test_first_rejection(check, rows, kind, change):
    i = next(i for i, event in enumerate(rows) if event["kind"] == kind)
    journey = "J-12" if rows[1]["kind"] == "revenue_source" else "J-13"
    with pytest.raises(AssertionError, match=rf"^{journey} #{i + 1} "):
        check(rows[:i] + [rows[i] | change] + rows[i+1:])


@pytest.mark.parametrize("check,fixture", [(assert_j12, revenue), (assert_j13, operations)])
def test_no_repeat_or_premature_effect(check, fixture):
    rows = fixture(effect="已觀察")
    send = next(e for e in rows if e["kind"] == "send")
    i = rows.index(send) + 3
    with pytest.raises(AssertionError, match=rf"#{i + 1} "):
        check(rows[:i] + [send | dict(key="新鍵")] + rows[i:], effect="已觀察")
    for index, change in [(-3, dict(effect="已改善")), (-2, dict(before_sample=0)),
                          (-2, dict(comparable=False)), (-1, dict(sample=0))]:
        with pytest.raises(AssertionError, match=rf"#{len(rows) + index + 1} "):
            check(rows[:index] + [rows[index] | change] + rows[len(rows)+index+1:], effect="已觀察")


def test_price_send_without_decision():
    rows = revenue(action="調價")
    i = next(i for i, event in enumerate(rows) if event["kind"] == "decision")
    send = next(event for event in rows if event["kind"] == "send")
    with pytest.raises(AssertionError, match=r"^J-12 #12 預期 decision，收到 send"):
        assert_j12(rows[:i] + [send] + rows[i:], action="調價")


@pytest.mark.parametrize("field,value", [("key", "K0"), ("content", "含接送"), ("work", "W2")])
def test_ota_send_bound_to_distinct_operation_on_same_work(field, value):
    rows = operations()
    i = next(i for i, e in enumerate(rows) if e["kind"] == "send" and e["channel"] == "A")
    rows[i][field] = value
    with pytest.raises(AssertionError, match=rf"^J-13 #{i + 1} "):
        assert_j13(rows)

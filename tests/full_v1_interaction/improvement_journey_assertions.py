"""FV1-INTERACTION 接回點。FV1-APP 按演練參數投影 J-12、J-13 原序事件。

來源、實際畫面、授權、工作及每次外送與回覆獨立收集，勿去重或由來源補畫面。
參數由演練腳本指定。金額依 #39 的 minor 單位，期間為當地日左閉右開。
固定示例見相鄰測試，這裡只核對觀測，不重算指標。
"""

from journey_assertions import Events, _Trace


def _open(t, goal):
    scope = dict(period="2026-11-01/2026-12-01", channels=["web", "A"],
                 timezone="Asia/Taipei", goal=goal)
    start = t.expect("open", "tenant", "shop", "improvement", **scope)
    return {k: v for k, v in start.items() if k != "kind"}


def _execute(t, plan, actions, *, decision, allowed, effect, baseline, comparison):
    if decision:
        t.expect("decision_view", **plan, actor="經營者", authorized=False)
        grant = t.expect("decision", "grant", **plan, actor="經營者", approved=allowed)
    else:
        grant = t.expect("policy", "grant", **plan, authorized=allowed)
    if not allowed:
        t.expect("stopped_view", **plan, executed=False, work=None)
        t.end()
        return

    plan = dict(plan, grant=grant["grant"])
    work = t.expect("work", "work", **plan, status="ACTIVE")["work"]
    plan.update(work=work)
    keys, proofs = [], []
    for channel, content in actions:
        payload = dict(**plan, channel=channel, content=content)
        key = t.expect("send", "key", **payload)["key"]
        t.check(key not in keys, "不同外送重用操作鍵")
        keys.append(key)
        result = dict(**payload, key=key, status="VERIFIED")
        proof = t.expect("result", "proof", **result)["proof"]
        t.check(proof not in proofs, "跨渠道重用證據")
        proofs.append(proof)
        t.expect("result", **result, proof=proof)
    t.expect("completed", **plan, proofs=proofs)
    observation = dict(**plan, started="2026-12-01T00:00+08:00")
    t.expect("work_view", **observation, proofs=proofs, complete=True, effect="待觀察")
    if effect != "待觀察":
        t.check(effect in ("資料不足", "已觀察"), "未知觀察分支")
        data = dict(**observation, **baseline, after_period="2026-12-01/2027-01-01",
                    interference="跨年活動", comparable=True)
        if effect == "資料不足":
            data.update(sample=0, outcome=None)
        else:
            data.update(**comparison)
        ref = t.expect("observation", "ref", **data)["ref"]
        t.expect("effect_view", **data, ref=ref, effect=effect)
    t.end()


def assert_j12(events: Events, *, linked=True, action="補成本", allowed=True,
               converted=False, effect="待觀察") -> None:
    """對應缺失時保留詢問。另以換算依據或分幣顯示原額。"""
    t = _Trace("J-12", events)
    scope = _open(t, "提高已知貢獻並維持服務品質")
    data = dict(**scope, as_of="2026-12-01T00:00+08:00", currency="TWD",
                currency_scale_ref="TWD-0", unit="minor", inquiries=200,
                orders=100 if linked else None, unlinked_orders=0 if linked else 8)
    source = t.expect("revenue_source", "source", **data, refund_adjusted_revenue=428600)
    data.update(source=source["source"])
    t.expect("revenue_view", **data, dimension="渠道", conversion="100/200" if linked else None,
             refund_adjusted_revenue=428600 if linked else None)
    if not linked:
        t.end()
        return

    fx = dict(**scope, currency="USD", currency_scale_ref="USD-2", unit="minor",
              amount=10000, basis="銀行 2026-11-30 USD/TWD 32" if converted else None)
    t.expect("currency_source", **fx)
    t.expect("currency_view", **fx, separate=not converted, twd=3200 if converted else None)
    profit = dict(**data, refund_adjusted_revenue=428600, known_cost=316200,
                  known_cost_contribution=112400, missing_fulfillment=8)
    gaps = [f"O{i}" for i in range(1, 9)]
    costs = t.expect("profit_source", "cost_ref", **profit, missing_orders=gaps)["cost_ref"]
    t.expect("profit_view", **profit, cost_ref=costs, label="已知成本後貢獻", adjacent=True)
    t.expect("ask_costs", **scope, cost_ref=costs)
    t.expect("gap_view", **scope, cost_ref=costs, missing_fulfillment=8,
             missing_orders=gaps)
    options = {"補成本": "取得八筆既有履約成本", "調價": "官網雙人房每晚 TWD 1800",
               "新承諾": "官網雙人房含早餐"}
    plan = dict(**scope, source=data["source"], cost_ref=costs, unknown="八筆履約成本",
                missing_orders=gaps,
                method="比較已知貢獻與客訴", version=1, action=action, terms=options[action])
    t.expect("proposal_view", **plan, revenue=428600, contribution=112400,
             workload="現場需核對八筆", customer="維持原訂單條件")
    channel = "成本系統" if action == "補成本" else "web"
    _execute(t, plan, [(channel, options[action])], decision=action != "補成本",
             allowed=allowed, effect=effect,
             baseline=dict(before_sample=100, before=112400, currency="TWD",
                           metric="known_cost_contribution", missing_fulfillment=8),
             comparison=dict(sample=100, outcome=116000, complaints=2, before_complaints=2))


def assert_j13(events: Events, *, allowed=True, effect="待觀察") -> None:
    """客服案件、可驗收工作分母獨立，兩渠道共用同一改善工作。"""
    t = _Trace("J-13", events)
    scope = _open(t, "減少接送重複詢問與人工負擔")
    cases = dict(**scope, topic="接送", inquiries=32, cases=160, order_link=False,
                 as_of="2026-12-01T00:00+08:00")
    source = t.expect("case_source", "source", "sample_id", **cases,
                      sample_channel="web", sample_text="有接送嗎？")
    cases.update(source=source["source"])
    t.expect("customer_view", **cases, unanswered="未知", lost_revenue=None)
    t.expect("sample_view", **cases, sample_id=source["sample_id"], sample_channel="web",
             sample_text="有接送嗎？")
    ops = dict(**scope, as_of=cases["as_of"], eligible_work=158, verified_automatic=126, processing=18,
               needs_human=2, waiting=12, manual_recovery_in_numerator=0,
               human_minutes=80, ai_minutes=50, external_minutes=240,
               human_reason="接送例外", wait_reason="車行回覆")
    report = t.expect("work_source", "report", **ops, recovered_work="W-R")["report"]
    t.expect("operations_view", **ops, report=report, metric="fully_automated_rate",
             excluded_work="W-R", rule="可驗收且全自動核對完成，排除人工補救")
    terms = dict(web="含接送", A="不含接送")
    policy = t.expect("channel_source", "policy_ref", **scope, **terms)["policy_ref"]
    plan = dict(**scope, **terms, policy_ref=policy, source=source["source"], report=report,
                action="補齊接送說明", version=1, unknown="未回覆原因",
                method="比較接送詢問率、人工接手原因與投入時間")
    t.expect("proposal_view", **plan)
    _execute(t, plan, terms.items(), decision=False, allowed=allowed, effect=effect,
             baseline=dict(before_sample=160, before=32, before_human_minutes=80,
                           before_reason="接送例外", metric="接送詢問率"),
             comparison=dict(sample=160, outcome=20, human_minutes=60, saved_minutes=20,
                             external_minutes=180, human_reason="接送例外"))

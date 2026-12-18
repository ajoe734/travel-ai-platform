# FV1-IMPROVEMENT-DEV-4 訂單金額尺度契約 v2

接續 [觀察期契約與跨期核對](observation_window.md)。合併後由 FV1-IMPROVEMENT 在 `InsightService.evaluate_observation_window` 接回。正式來源整合與外部驗收仍由母卡處理。

## 來源與結果

- 受控來源以訂單主系統的金額尺度（migration 0004 的 `total_currency_scale_ref`）建立 `Order`，必須以關鍵字提供非空文字 `currency_scale_ref`。上游須確認收入、退款與每筆成本同幣同尺度，無法確認時回查來源。分析端不從幣別推定精度，不換算，不補讀舊欄位。
- `calculate_periods` 先對同店、同時區的有效快照聯集核對身分。尺度不加入訂單鍵。同一核實訂單或相同來源本地鍵的尺度不一致，`_unique_rows` 在互補成本前拋出 ValueError，整批停止，待主系統查核。
- `_measures` 依 (currency, currency_scale_ref) 排序分組。各組 Revenue 分子列 revenue、refund 與扣退款後的 value。Profit 分子列 known_cost 與扣已知成本後的 value。每組各計訂單分母、覆蓋與樣本門檻。全無已知成本時兩個成本相關值均為 null。空期保留空指標，幣別、尺度與金額均為 null。
- 比較兩期須同指標、單位、幣別與尺度。訂單查詢改為 `improvement-v2`、`store-verified-order-work-case-v2`，Work、Case 保留 v1。兩期各自保留來源版本與更新時間。`record_observation` 的 result_hash 與整批 digest 已涵蓋分子及版本。保留原事件 ID 與 improvement-window-v1，歷史結果由 `get_observation_window` 依 revision 讀回。原版次若已有不同摘要，拒絕重寫，另版才可重算。未改 migration、計費、渠道或發布。

## 合成重現與驗收

基線 `037b733359c2033bdebd63f899bc8e8c0f7ba8ae` 含 #125。以下探針只用子類攜帶基線缺少的尺度欄位，呼叫正式查詢。將程式存為 /tmp/fv1-scale-probe.py，分別在基線與修正版 `d48cc843a0128e5d7fe6e40b359cf2c4fe7e4d16` 執行 `PYTHONPATH=. python /tmp/fv1-scale-probe.py`。兩次退出 0，探針印出數值或捕捉到的錯誤。

```python
from dataclasses import dataclass, field, replace
from datetime import date
from services.insights.improvement_metrics import Order, Source, calculate_observations
@dataclass(frozen=True)
class SnapshotOrder(Order):
    currency_scale_ref: str = field(kw_only=True)
at="2026-01-01T12:00:00Z"
a=SnapshotOrder("a",at,"TWD",1200,200,{"fee":100},"1",currency_scale_ref="s1")
src=Source("t","t","ota","1",at,"UTC","order",(a,))
for link in ("2","1"):
    b=replace(a,id="b",verified_order_id=link,currency_scale_ref="s2")
    try:
        items=calculate_observations([src,replace(src,ref="pms",rows=(b,))],tenant_id="t",store_id="t",case_id="c",start=date(2026,1,1),end=date(2026,1,2))
        print(link,[(i["numerator"],i["denominator"]["value"]) for i in items])
    except ValueError as error: print(link,error)
```

| 觸發與驗收 | 實作及回歸 | 基線與實測結果 |
| --- | --- | --- |
| 同幣不同尺度、缺尺度 | Order、_validate、_measures，test_currency_scale.py | 舊版淨收入 2000、貢獻 1800、分母 2。修正後 s1、s2 各 1000、900、分母 1。另測不同分母、退款、缺成本及無效尺度 |
| 同單跨來源 | _unique_rows、test_verify_scale_before_merging_costs | 舊版誤合為 1000、900 一筆。修正後報 conflicting order currency_scale_ref，尺度相同仍只計一次 |
| 兩期、證據、重播 | observations、test_window_keeps_source_scales_and_rejects_conflicting_link、test_scale_identity_and_replay | 兩期保留各自尺度與缺成本空值。雜湊測試只替換 repo.create_insight。實際跨交易讀回、八列不重寫與變更尺度拒絕待 hosted PostgreSQL |
| 四面向與跨期身分 | test_improvement_metrics.py、test_cross_period_order_identity.py、test_observation_window.py | 本機通過。最終候選 SHA、同版 CI 與 Antigravity2 獨審依本卡 handoff 與 PR 核對 |

實作與測試版 `8c977ab0ca10a8df3d609cca3fc77af7f528561b` 使用 Python 3.12.3、pytest 9.2.0。

- `python -m pytest tests/full_v1/improvement tests/insight_service_test.py -q` 退出 0，58 過，另有 18 個子測試通過。
- `python -m pytest tests/db/full_v1_improvement -q -rs` 退出 0，缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL，3 項全跳過。VM 未啟動資料庫。
- `python3 scripts/validate_repository.py` 退出 0。未執行供應商操作、正式整合或上線。

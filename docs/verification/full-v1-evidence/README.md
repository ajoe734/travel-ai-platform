# FV1-ACCEPT 整合驗收紀錄

依[第 14 號矩陣](../../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)及 [Google 審查表](../../ux/google-design-review.md)判讀。這次新增測試與證據，沒有修改產品行為或修復前版缺陷。沒有前輪退修。

後續同版重跑 60 項並補 12 項跨渠道案例，見[跨渠道驗收紀錄](cross-channel/README.md)。本頁收據保留為 #278 的歷史結果。

## 版本與證據

- 整合基線為 `71be89f39fb6137b1ff862e3e5caac6bd8b0ce6b`。[原 run](https://github.com/ajoe734/travel-ai-platform/actions/runs/50621908823) 的 validate 3185、DB 983 通過，遷移成功。未把 PR #277 的 SHA 或測試數移入本次收據。
- [逐列清單](rows.json) 的 case 是從 repo 根目錄執行 pytest 的完整入口。expected 保留矩陣原文，observed 僅描述實際斷言範圍。passed 限該 dev 案例，不能延伸為該列所有實機或正式條件已滿足。每列只有一個主案例。下列補證不另計分。
- [離線收據](unit.json)與[資料庫收據](db.json)只摘錄原 job 的 pytest 結果行，依既有 parse_ci_log 移除時間及色碼，original_log_sha256 指向完整原始位元組。收據保留外部待驗列的合成測試結果，但不將它們計為驗收通過。
- 測試版 `799b1255bd56c1c2ee944976f32571be63a66ba5` 的 [run 50622455167](https://github.com/ajoe734/travel-ai-platform/actions/runs/50622455167) attempt 1 三項成功。後續證據文件的 commit 與 PR 合併測試各有自己的 SHA，最終交審版以 handoff 與該版 push CI 為準。

| 同版工作 | 實際命令與結果 |
| --- | --- |
| [validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50622455167/job/156202931651) | Repository validation 成功，`python3 -m pytest tests --ignore=tests/db -v` 退出 0，3187 通過，1388 warnings，32.11 秒 |
| [db-migration-lifecycle](https://github.com/ajoe734/travel-ai-platform/actions/runs/50622455167/job/156202931958) | PostgreSQL 16 帶資料 0013 升降版驗證後退至 0、空庫升至 14、全退至 0、重建 14，退出 0 |
| [db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/50622455167/job/156202931955) | `pytest tests/db -v` 退出 0，984 通過，496 warnings，139.53 秒 |

## 重現與候選抽查

從根目錄執行。預期退出 1，57 個 dev 案例 passed，failed、skipped、not_run 各 0。047、059、060 為 external_pending，complete 為 false。供應商、Google 設計及正式使用驗收均未執行。測試缺件和外部判定維持分離。

```bash
python3 scripts/full_v1_evidence.py 799b1255bd56c1c2ee944976f32571be63a66ba5 docs/verification/full-v1-evidence/rows.json
```

獨審可用下列命令直接讀同版原始 job，核對檢出版本、摘要及所有 60 筆結果，包括三個僅供參考的合成案例。另驗交審版時，將 RUN 與 SHA 同時設成該分支 push run 與完整 head，重新核對原始結果並另記錄版本。原清單的觀察不可自動轉認至新版。需有 Actions 讀取權，原始紀錄僅存暫存目錄。

```bash
export RUN=${RUN:-50622455167} SHA=${SHA:-799b1255bd56c1c2ee944976f32571be63a66ba5}
python3 - <<'PY'
import json, os, subprocess, tempfile
from pathlib import Path
from scripts.full_v1_evidence import read_receipt

root = Path("docs/verification/full-v1-evidence")
rows = json.loads((root / "rows.json").read_text())
run, sha = os.environ["RUN"], os.environ["SHA"]
def api(path):
    return subprocess.check_output(["gh", "api", "--allow-escape-sequences",
        "repos/ajoe734/travel-ai-platform/actions/" + path])

info = json.loads(api("runs/" + run))
assert info["head_sha"] == sha and info["conclusion"] == "success"
jobs = json.loads(api(f"runs/{run}/attempts/{info['run_attempt']}/jobs"))["jobs"]
assert len(rows) == len({r["case"] for r in rows}) == 60
with tempfile.TemporaryDirectory() as tmp:
    for name, receipt in [("validate", "unit.json"), ("db-repository-tests", "db.json")]:
        job, = [j for j in jobs if j["name"] == name and j["conclusion"] == "success"]
        path = Path(tmp) / (name + ".log")
        path.write_bytes(api(f"jobs/{job['id']}/logs"))
        binding = dict(run_id=run, run_attempt=info["run_attempt"], job=str(job["id"]))
        data, results, _ = read_receipt(path, sha, binding)
        saved = json.loads((root / receipt).read_text())
        if run == saved["run_id"]:
            assert all(saved[k] == v for k, v in binding.items())
            assert data["raw_sha256"] == saved["original_log_sha256"]
            assert all(line in data["log"].splitlines() for line in saved["log"].splitlines())
        for row in rows:
            if row["receipt"] == receipt:
                assert results[row["case"]] == ["PASSED"], row["id"]
                print(row["id"], job["id"], row["case"])
PY
```

## 關鍵業務結果與能力清冊

| 矩陣項 | 抽查入口與實測邊界 |
| --- | --- |
| 001–013、050–053 | Onboarding、Source Context、Organization 及 Conversations 以合成雙店、直售與 OTA 分辨來源，撤回後停止新引用，歷史訂單保留原條件。008 的報價拒絕呼叫端指定價格，來源 v1 為 TWD 200000 最小單位，另查 DB 的 `test_sample_resolution[price]`。013 僅核對舊意圖撤銷，新版旅客接受另查 022。053 另由 `test_no_order_complaint_and_attachment_remain_durable_non_marketing` 驗證客訴附件。 |
| 014、024、049 | `test_only_resend_original_then_late_delivery` 兩次通知沿用相同 key 與 ticket@7、不同 attempt。READ 時 VERIFYING，送達後兩筆完成證據。新增 [雙語換手](../../../tests/full_v1/acceptance/test_localized_handoff.py) 用合成身分與訂單呼叫 prepare_reply，在幣別查詢注入接手，交回後拒舊稿。zh-TW、en 新稿保留台北日期、KWD 12.345、大廳與不含餐食。僅對客文字，未驗全語言旅程。 |
| 015–019、035、058 | VoiceService 改口 2→3 人時舊播放中斷，舊回合 SUPERSEDED。058 同函式 False 分支合法確認訂入 2 人，True 分支需求改版後訂入 0 人。新增 [斷線退款](../../../tests/db/full_v1_acceptance/test_call_refund.py) 共用同一 Case，VoiceService 斷線後由新 Aftercare 實例查核，支付保留與已退金額從 (60,0) 到 (0,60)。只模擬通話、身分證據與支付來源，使用正式 PG 交易。 |
| 020–023、036 | [整合旅程](../../../tests/db/full_v1_integration/test_application_journey.py) 透過 WSGI、Node session、tick 和 PG，四段中三段確認仍為 PARTIAL。lodging、transport、experience、ticket、travel_service 各查詢、拒絕超量、訂位重播及檢查證據。旅行社五段全數確認才計費。原付款退款後結算 15→18 筆。WEB、PARTNER 均 pending，工作未完成。 |
| 025–034、043–046、057 | 退款受理、逾時、終態分開。五渠道首輪三 LIVE 兩 FAILED，第二輪成功者各寫一次、失敗者累計各兩次。031 另核 `test_durable_handoff[none]` 從 MANUAL_REQUIRED 經 AWAITING_VERIFICATION 到 VERIFIED。033 另核 `test_two_workers_racing_execution_worker_cause_single_external_side_effect`，兩個 worker 競爭只產生一次外部副作用。 |
| 037–042、048、054、056 | 四面向經營分析及計費使用合成訂單、成本與工作資料。042 全自動為 1/3，人工補救和未驗證保留分母。不同幣別及時區分列。尚無正式匯率、實際營收或因果證明。 |
| 055 | 同 DB job 搜尋 `test_refund_lookup_after_restore`、`test_formal_delivery_service_restore_review_receipt_and_replay`、`test_publication_worker_restore_lookup_before_replay`。三筆 JSON 後緊接 PASSED。退款只有 submit、lookup。通知 dispatch、delivery_evidence、模擬寫入各 1。發布還原前後完成證據均為 3，續查後為 4，僅一次 write。實際 pg_dump／pg_restore 毫秒依序為 124.954／273.072、79.127／248.009、82.762／252.189。單次合成資料觀察，無生產負載或 SLA 結論。 |

## 執行與剩餘責任

- 在授權開發機依[隔離啟動與操作](../../operations/full-v1-dev.md)建立新環境，以 north、south 分開啟動並觀察 trace。復原依[備份還原演練](../../operations/full-v1-recovery.md)使用兩個隔離空庫，先確認原鍵及證據，先查 UNKNOWN，保留 PENDING，不重送已成功項。本 VM 未啟服務、Docker 或瀏覽器。
- 設計與使用驗收人員按 Google 審查表 §1–5 回存來源、畫面與旅程證據。047、060 待手機決策、桌面鍵盤、焦點返回、縮放、文字替代與實機驗證。048 待真實畫面載入與錯誤狀態。語言負責人仍須逐一核對宣稱支援語言的完整旅程。
- 渠道及供應商負責人補 059 的帳號、環境、權限、read／write／verify／transfer 逐操作證據，分開即時電話與語音訊息。另補實際人數改口派送、無人值班接續、OTA、原路支付退款及通知送達。維運負責人補正式容量、延遲與復原目標實測。
- Antigravity 依原始 job 獨審跨店拒絕、模擬次數、金額與完成證據。候選 CI、merge 與正式發布由原 lifecycle 另行判定。本紀錄不代表正式發布。

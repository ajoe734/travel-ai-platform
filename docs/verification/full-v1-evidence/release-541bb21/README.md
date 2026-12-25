# dev `541bb21d` 同版重驗：72 列驗收矩陣與停寫回退演練

任務 `VOICE-E2E-TRAVEL-01-DEV-55`，原卡 `VOICE-E2E-TRAVEL-01`。受測版本固定為 `541bb21d7ce5d81001b1071ba74e2a5a0144d1ca`，已含 DEV-53 與 DEV-54 的報價版本核對。這次只收證與更新文件，沒有修改產品碼、測試或驗收工具，也沒有發現產品缺陷。

> [!IMPORTANT]
> 原卡的固定候選是 `867d35bb051211f51088048266e9557c6a30ea83`，與受測版本不同。本頁結果不得登錄為該候選的 `release_matrix` 或 `canary_recovery`，也不得登錄為 `real_channels`。渠道、供應商、身分與媒體全部為合成，資料庫是 CI 內的隔離 PostgreSQL 16。

## 版本與結果

來源是該提交在 `dev` 的 [push run 51698093722](https://github.com/ajoe734/travel-ai-platform/actions/runs/51698093722) attempt 1，三個 job 都成功。沒有使用 PR #506 或其他版本的 run。

| 同版工作 | 命令與結果 | 原始紀錄 SHA-256 |
| --- | --- | --- |
| [validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/51698093722/job/159812630602)，job `159812630602` | `python3 -m pytest tests --ignore=tests/db -v` 7284 通過。Repository validation、原型回歸、inventory 11 項、憑證檢查與 `node tests/workbench_frontend_test.cjs` 成功 | `0760a4e4a65fa803b779051d59136fa8e8189cf3f72171ca88df6794f47185aa` |
| [db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/51698093722/job/159812630722)，job `159812630722` | `pytest tests/db -v` 1473 通過 | `954a39d35dc22b89791e7dcd58352454c3dca542cc3389af113b2f86b040e56c` |
| [db-migration-lifecycle](https://github.com/ajoe734/travel-ai-platform/actions/runs/51698093722/job/159812630262)，job `159812630262` | 帶資料 0013 升降版，空庫升至 0017、全退至 0、重建 0017 | `014ded3e1426ba6dbe0d74ec68270ff508841caabfeab93ad1f57aad79543858` |

兩份 pytest 摘要都沒有失敗、略過或 xfail。

[逐列清單](rows.json)共 72 列，V1-AT 60 列與 UCV-AT 12 列各一次。以 `scripts/full_v1_evidence.py` 核對，**實際退出碼為 1，`complete` 為 false**：

| 狀態 | 列數 | 說明 |
| --- | --- | --- |
| passed | 69 | 只代表該列主案例在開發環境的斷言 |
| external_pending | 3 | V1-AT-047 缺手機實機，V1-AT-059 缺供應商帳號逐操作收據，V1-AT-060 缺實體鍵盤、縮放與無音訊裝置結果 |
| failed、skipped、not_run | 各 0 | 無 |

全部缺口就是這三項 `external_pending`，沒有其他 issue 或 error。這三列的合成案例也有執行並通過，但不計為驗收通過。

[離線收據](unit.json)與[資料庫收據](db.json)逐行摘錄原始紀錄，只移除時間與色碼。資料庫收據另含下文的佐證案例。[情境案例](scenarios.json)沿用[跨渠道紀錄](../cross-channel/README.md)的 12 個情境，31 個案例全部通過，不另計分。

## 主案例與前版的差異

逐一比對 72 個主案例在 `decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367` 與受測版本的測試函式。比對語法樹，不計註解與排版。主案例全部存在，沒有改名。

**只有 V1-AT-058 的斷言改變。** 需求改版後派送舊確認，前版預期 `AuthorizationError`，現在預期 `WorkPhaseMismatchError` 與 `demand revision`，因為首次派送現在會直接核對需求版本。預訂量仍為零。該列的 `observed` 已重寫，其餘 71 列沿用原觀察。

另有 10 列的函式不變，但共用 helper 有改動：

| 列 | 改動的 helper | 內容 |
| --- | --- | --- |
| V1-AT-008 | `test_quote_availability.py` 的 `accept` | 傳入 `expected_demand_revision=1`，替身連線回傳現行版本 1 |
| V1-AT-013、014、017、055 | `test_fulfillment_workflow.py` 的 `_accept_and_approve` | 傳入 `expected_demand_revision`，預設 1 |
| V1-AT-021、022 | `test_package.py` 的 `inputs` | 組合報價帶入 `demand_revision=1` |
| UCV-AT-002、003 | `test_cross_channel_quote_consistency.py` 的 `phone_quote` | 傳入 `expected_demand_revision=1` |
| UCV-AT-010 | `test_cross_channel_knowledge.py` 的 `_search`、`accept_all` | 內容判定改用新介面，替身仍一律判為可回答 |

V1-AT-058 的 `phone_booking` 也多傳 `expected_demand_revision=1`。V1-AT-020 的函式與測試 helper 都沒有改動。

情境佐證中有三個案例的函式改變：

- `test_correction_first`：例外改為 `WorkPhaseMismatchError`，預訂量仍為零。
- `test_ragflow_timeout_keeps_price_and_booking_available`：只改傳入參數與內容判定替身，斷言不變。
- `test_voice_submission_then_line_lookup_reads_same_receipt`：準備步驟移到 `remedy_call`，斷言不變。

## 需求改版佐證

以下案例在同一個 DB job 全部通過，只作佐證，不另計分。

| 檔案 | 通過 | 涵蓋 |
| --- | --- | --- |
| [test_demand_revision.py](../../../../tests/db/full_v1_booking/test_demand_revision.py) | 27 | 訂位在旅客確認、商家核准與首次派送前改需求 |
| [test_package_demand_revision.py](../../../../tests/db/full_v1_agency/test_package_demand_revision.py) | 27 | 組合在報價、同意、首次詢價與完成前改需求，以及並行次序 |
| [test_booking_confirmation.py](../../../../tests/db/full_v1_voice/test_booking_confirmation.py) | 16 | 其中 `test_new_turn_needs_decision_of_same_revision` 6 項與 `test_gateway_proposal_needs_current_decision` 2 項驗證新通話輪次不能確認舊報價 |
| [test_agency_process.py](../../../../tests/db/full_v1_agency/test_agency_process.py) 的 `test_demand_revision_requires_requote_and_new_consent` | 1 | 改需求後須重新報價並重新同意 |

## 停寫、回退與再啟用

依[操作手冊第 4 節](../../../operations/unified-conversation.md#4-停寫復原與回退)核對。下列案例都在 job `159812630722` 實跑，結果全部為 `PASSED`。`tests/db/full_v1_recovery` 共 118 個案例，全數通過。

| 步驟 | 實跑案例 | 核對結果 |
| --- | --- | --- |
| 停寫 | `test_canary_thread_gate.py::test_inbound_is_closed_by_default_and_redelivers_once_after_stop` | LINE 停寫後，新收件回 422，不寫入也不 ACK |
| 停寫（語音） | `test_travel_gateway_pg.py::test_closed_voice_channel_never_reaches_provider_and_resumes_once`<br>`test_travel_gateway_pg.py::test_stop_after_admission_rolls_back_and_rejects[1]`、`[2]`、`[3]` | 供應商呼叫 0 次，不占用業務鍵。前置檢查後才停寫時，本地受理整筆回滾 |
| 停寫（發布 worker） | `test_ops_worker.py::test_stop_restart_and_resume[False-PENDING]`、`[True-UNKNOWN]` | 新派送回 `DISPATCH_STOPPED`，重啟後仍停寫 |
| 在途核對 | `test_canary_thread_gate.py::test_stopped_channel_reconciles_unknown_with_original_key_only`<br>`test_travel_gateway_pg.py::test_stopped_voice_channel_reconciles_unknown_with_original_key` | 停寫後以原鍵查回 `SUCCEEDED`，供應商只有 submit、lookup 各 1 次 |
| 在途核對（計數） | `test_canary_thread_gate.py::test_unresolved_counts_open_and_unknown_reply_deliveries`<br>`test_canary_thread_gate.py::test_unresolved_counts_received_inbox_until_processed` | 未決回覆與未投影收件都計入，處理完成才歸零 |
| 還原 | `test_canary_rollout_recovery_drill.py::test_isolated_pg16_canary_enable_stop_restore_reconcile_rollback_and_forward_fix`<br>`test_restore_rehearsal.py::test_full_backup_restore_and_restart_reconciliation_rehearsal` | 實際執行 `pg_dump` 與 `pg_restore`。還原後未決數不變，重播不新增事件或計費。`full_v1_recovery` 14 步全過，訂位只有備份前寫入 1 次，重啟後先查核 |
| 還原（租約） | `test_owner_lease_restore.py` 2 項<br>`test_owner_lease_expiry_restore.py` 3 項 | 還原後維持單一 owner，舊 epoch 與到期租約的回覆被拒 |
| 還原（各領域） | `test_aftercare_restore.py`、`test_billing_restore.py`、`test_conversation_projection_restore.py`、`test_delivery_service_restore.py`、`test_notification_receipt_restore.py`、`test_publication_worker_restore.py` | 退款、計費、對話、通知與發布還原後，重播不重複寫入 |
| 回退 | 上列 `test_isolated_pg16_canary_…` 案例 | 有 `UNKNOWN` 時為 `BLOCKED`。排空後可回退為停用，舊版不相容且外部已成交時為 `FORWARD_FIX_REQUIRED` |
| 回退（轉接） | `test_canary_thread_gate.py::test_open_voice_transfer_blocks_rollback_until_terminal`<br>`test_canary_thread_gate.py::test_late_transfer_failure_after_close_unblocks_rollback[False]`、`[True]` | 未決轉接阻擋回退，取得正式結果後才解除 |
| 再啟用 | 停寫各列的同名案例 | LINE、語音與發布恢復後，原事件只建立 1 次，原鍵只送出 1 次 |

三項範圍限制：

- **再啟用是從 `STOPPED` 直接恢復。** 沒有案例先以 `rollback` 停用，再以新的 `policy_version` 恢復 `ENABLED`。原卡實測須涵蓋這個順序。
- 主演練的 `UNKNOWN` 由測試寫入查核結果來收尾。以原鍵查詢供應商替身的證據是「在途核對」兩案例。
- 登錄表是程序內物件，沒有驗證多副本同步。單次合成資料的還原耗時不能作為 RPO 或 RTO。

## 覆核

從 repo 根目錄執行，需要 Actions 讀取權。第一個命令預期退出 1。第二個重新下載原始 job，核對版本、雜湊、收據逐行內容與 72 列結果。第三個比對主案例函式，預期只印出 V1-AT-058。

```bash
D=docs/verification/full-v1-evidence/release-541bb21
python3 scripts/full_v1_evidence.py 541bb21d7ce5d81001b1071ba74e2a5a0144d1ca $D/rows.json

python3 - <<'PY'
import json, subprocess, tempfile
from pathlib import Path
from scripts.full_v1_evidence import read_receipt

root = Path("docs/verification/full-v1-evidence/release-541bb21")
run, sha = "51698093722", "541bb21d7ce5d81001b1071ba74e2a5a0144d1ca"
rows, scenarios = (json.loads((root / n).read_text()) for n in ("rows.json", "scenarios.json"))
def api(path):
    return subprocess.check_output(["gh", "api", "--allow-escape-sequences",
        "repos/ajoe734/travel-ai-platform/actions/" + path])

info = json.loads(api("runs/" + run))
assert (info["head_sha"], info["event"], info["head_branch"], info["conclusion"]) == (sha, "push", "dev", "success")
ids = [f"V1-AT-{n:03}" for n in range(1, 61)] + [f"UCV-AT-{n:03}" for n in range(1, 13)]
assert sorted(r["id"] for r in rows) == sorted(ids) and len({r["case"] for r in rows}) == 72
assert {r["candidate_sha"] for r in rows} == {sha}
jobs = json.loads(api(f"runs/{run}/attempts/{info['run_attempt']}/jobs"))["jobs"]
found = {}
with tempfile.TemporaryDirectory() as tmp:
    for name, receipt in [("validate", "unit.json"), ("db-repository-tests", "db.json")]:
        job, = [j for j in jobs if j["name"] == name and j["conclusion"] == "success"]
        path = Path(tmp) / (name + ".log")
        path.write_bytes(api(f"jobs/{job['id']}/logs"))
        binding = dict(run_id=run, run_attempt=info["run_attempt"], job=str(job["id"]))
        data, results, _ = read_receipt(path, sha, binding)
        saved = json.loads((root / receipt).read_text())
        assert all(saved[k] == v for k, v in binding.items())
        assert data["raw_sha256"] == saved["original_log_sha256"]
        assert set(saved["log"].splitlines()) <= set(data["log"].splitlines())
        for row in (r for r in rows if r["receipt"] == receipt):
            assert all(row[k] == v for k, v in binding.items()), row["id"]
            assert results[row["case"]] == ["PASSED"], row["id"]
        found.update(results)
assert all(found[c] == ["PASSED"] for s in scenarios for c in s["cases"])
print("72 rows, one push run, raw hashes match")
PY

python3 - <<'PY'
import ast, json, subprocess
def body(rev, case):
    path, *names = case.split("[")[0].split("::")
    node = ast.parse(subprocess.check_output(["git", "show", f"{rev}:{path}"], text=True))
    for name in names:
        node, = [n for n in node.body if getattr(n, "name", None) == name]
    return ast.dump(node)
for row in json.load(open("docs/verification/full-v1-evidence/release-541bb21/rows.json")):
    if body("decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367", row["case"]) != body(row["candidate_sha"], row["case"]):
        print(row["id"], row["case"])
PY
```

12 個還原案例會在案例名稱與 `PASSED` 之間印出 JSON，`read_receipt` 因此不解析這些行。資料庫收據原樣保留三者，須直接閱讀。它們都不是 72 列的主案例。

## 接回原卡

接回位置是 `VOICE-E2E-TRAVEL-01` 的 `release_matrix` 與 `canary_recovery` 缺件說明，原卡保持 acceptance。

- `release_matrix` 仍缺固定候選的同版矩陣，以及 V1-AT-047、059、060 的外部證據。
- `canary_recovery` 仍缺前六項完成後的另行核准、遙測收集器與單一真實渠道演練，包括停用後以新 `policy_version` 再啟用。
- 固定候選不含 DEV-53、DEV-54、語音停寫與通話關閉後的轉接失敗修正，見[手冊第 7 節](../../../operations/unified-conversation.md#7-限制與後續交接voice-e2e-travel-01)。是否更換候選由原卡決定，更換後七項驗收都須重新收證。

本次沒有部署、撥號、發訊或接觸真實供應商。

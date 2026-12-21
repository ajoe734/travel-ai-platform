# FV1-CAPABILITY-PROVIDERS 的跨程序回歸定位

[PR #293](https://github.com/ajoe734/travel-ai-platform/pull/293) 的候選 `5a9b700dfd67822ecdcbdc5f95102fa9be3d9158` 已由 Antigravity 審過。[PR job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50705835200/job/156465008712) 與 [push 重跑 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50705830063/job/156474643062) 均失敗。後者在 `tests/db/full_v1_recovery/test_restore_rehearsal.py` 收到演練程序退出 1，僅顯示 TypeError（993 passed、1 failed）。這是同一候選的 CI 重試，沒有兩輪獨立退修。

## 可重現的失敗點

`scripts/full_v1_recovery.py:1476–1477` 的 `_prepare_source` 傳回訂位與 OTA 的兩個 `_store`。在 `run_rehearsal` 第 1531–1538 行，spawn 子程序必須先序列化回傳值，主程序才能取回並掛回模擬供應商。候選在 `connectors/idempotency.py:49` 的 `IdempotencyStore.__init__` 加入程序內的 RLock。即使帳本空白，傳回時也會在 `_ForkingPickler.dumps` 失敗。CI 的外層錯誤未提供堆疊，以下用正式工廠隔離出足以阻止演練的錯誤。

從具備兩版 Git 物件的 repo 根目錄執行，僅傳回演練使用的帳本，略過 PG 與外部 I/O。

```bash
d=$(mktemp -d)
cat > "$d/probe.py" <<'PY'
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from scripts.full_v1_recovery import (
    ProviderCallRecorder, _make_recording_booking_mock, _make_recording_ota_mock,
)

def stores():
    return (_make_recording_booking_mock(ProviderCallRecorder(), "tenant-a")._store,
            _make_recording_ota_mock(ProviderCallRecorder())._store)

if __name__ == "__main__":
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
        print([type(s).__name__ for s in pool.submit(stores).result()])
PY
for rev in 3ced2a1f48e43a8332eb017005ae7d6349365e17 5a9b700dfd67822ecdcbdc5f95102fa9be3d9158; do
  mkdir "$d/$rev"
  git archive "$rev" connectors scripts/full_v1_recovery.py | tar -x -C "$d/$rev"
  cp "$d/probe.py" "$d/$rev"
  (cd "$d/$rev" && python3 probe.py)
  echo "$rev exit=$?"
done
```

## 驗收與交接

| 驗收項 | 依據與處置 | 命令、結果及限制 |
| --- | --- | --- |
| 定位阻塞 | 父卡共同基線 → #293，兩版採相同工廠與 spawn | 上述 Python 3.12.3 probe，基線退出 0 並收到兩個 IdempotencyStore，候選退出 1，`TypeError: cannot pickle '_thread.RLock' object` |
| 修正邊界 | `git diff --name-only 3ced2a1 5a9b700 -- scripts tests/db` 退出 0、無差異。父卡已有帳本與 connector 測試寫入範圍 | 本卡只交付診斷。保留已審候選及原演練，無產品修正版結果 |
| 交付證據 | 本文件為唯一變更，基線 `98261e0083a2bd5a62cf4bd4ce7a63e44a8aefb2` | commit、遠端 head 與 PR 由本卡 handoff 綁定。文件檢查見同次交接 |
| 父卡下一步 | 由 Codex2 在原卡按退修流程修正，由 unblock lifecycle 回填（worker 禁止跨卡 note） | 新版仍需獨立審查及 hosted DB 演練。本機未跑 DB、瀏覽器、真實供應商或部署 |

原 owner 可在鎖內擷取獨立的帳本快照，只傳遞記錄，在接收端建立新鎖。不要移除並行保護或略過重啟查核。在 `tests/full_v1/connectors/` 先以含記錄帳本重現，再核對跨程序後的 tenant、store、原鍵與 request hash、結果和次數。驗證 UNKNOWN 只查核、相同鍵不重建、異內容拒絕及並行派送互斥。新 SHA 需另驗 capability_scope、adapter_results、provider_ledger，舊候選批准不沿用。

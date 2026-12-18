# OSS 選用規格與接續驗證紀錄

日期：2026-12-16。本紀錄對應 [OSS 重用原則](../architecture/travel-ai-operating-heart/15-oss-first-architecture.md)、[選用與整合規格](../architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md) 及 [ADR 0007](../adr/0007-oss-reuse-boundaries.md)。

## 基線與實際取得範圍

- 產品基線為 `dev` 提交 `06d487cb9944cb23a52bc35e0ec949a3c37529d0`，完整遠端 Git tree 已讀取且沒有截斷。
- PR #24 盤點基線為 `ff117ffffc38f431fe1b0b7f8daa52b173d81a2b`，原清冊、Python lock、CycloneDX、產生方式與缺件記錄保留。
- 本機以 GitHub connector 取得文字閱讀鏡像；不是完整 clone，未物化原始 Word／PDF。所需產品 Python 掃描範圍的 84 個檔案及 db/requirements.txt 已逐檔比對遠端 Git blob SHA，另加入 PR #24 的盤點程式與測試後執行。
- 工程開發編排工具與產品 runtime 分開，本次沒有執行開發編排器、呼叫模型／電話、操作供應商或部署環境。

## 本次實際檢查

| 檢查 | 結果 | 能證明與不能證明的事 |
| --- | --- | --- |
| 產品 Python 靜態引用與清冊 CLI | `python3 scripts/full_v1_inventory.py` 退出 0，外部靜態引用為 psycopg、jsonschema、pytest | 檢查完整盤點目錄範圍的宣告／快照／SBOM；不驗證當次已安裝環境或完整映像 |
| 盤點 CLI 測試 | `python3 -m unittest discover -s tests/full_v1/inventory -v`：7 項通過，0 跳過 | 包含一致 fixture、未宣告 import、直接依賴及 lock／SBOM 版本漂移；使用獨立暫存 Git fixtures，不安裝其套件 |
| 新增 CI gate 的 hosted 結果 | [提交 5212b37](https://github.com/ajoe734/travel-ai-platform/commit/5212b3728296a516634e14ceba3a246f75242afb) 的 [Repository validation 49799129844](https://github.com/ajoe734/travel-ai-platform/actions/runs/49799129844) 已查得 success | 是 PR #24 更新後固定 head 的結果，不拿之前的成功 run 代替；不代表正式電信／OTA 已驗收 |
| 規格相對連結 | 10 份變更文件的 101 個相對連結，以完整遠端 Git tree 加本次明列新增檔案核對，無缺失目標 | 不要求本機完整物化原始附件；外部連結另依官方來源查閱，未宣稱全部網站可永久存取 |
| 第一版功能映射 | 第 16 章 F01–F12 的驗收集合逐組等同第 14 章，共 60 項 | 是需求責任映射，不是 60 項正式測試通過 |
| Google 設計規格保留 | 基線全文保留，只在第 13 節後追加重用說明；23 組 UI、16 條旅程不變 | 沒有新增視覺稿，也沒有呼叫 Google 工具 |
| 產品範圍與原始內容 | 第 12／14 章、既有 prototype、originals 與產品程式不在規格變更清單 | 規格 PR 不刪功能、不改驗收狀態、不以新檔冒充失落附件 |

CI gate 的程式變更接續 [PR #24](https://github.com/ajoe734/travel-ai-platform/pull/24)；本次規格獨立從已合併的 dev 接續，透過固定連結引用原清冊，沒有複製另一套 inventory 或 SBOM。合併狀態以各 PR 的即時狀態為準。

## 尚未由本次證明的部分

新增候選的精確正式版本、實際安裝、完整部署 SBOM、各模組及模型授權用途、安全掃描、負載、成本、備份復原、供應商帳號能力及正式部署仍須在相應實作取證。本次本機未跑完整 repository validator、全套資料庫回歸或真實電話／渠道／付款測試；文件 PR 的 hosted checks 應以該 PR 最新提交查看。

沿用 PR #24 已做的盤點，不因它仍有上述邊界而重做相同工作；也不把掃描或測試尚未覆蓋的範圍寫為通過。完整第一版的全部業務情境與 Google 設計審查保持其原本待驗證狀態。


## 2026-12-18 跨專案重用與 RAG 引擎複核

新增 [17 跨專案重用與完整進度複核](../architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md) 與 [ADR 0008](../adr/0008-drts-voice-and-ragflow-adoption.md)。

- Travel 固定基線 dev 5b42f164...；DRTS main 35cf3d43...；DRTS PR #4072 仍 draft/open。
- Travel 語音服務已有 durable session/turn/consent/query/transfer 業務紀錄，但 specs/voice 明示真實 SIP、電話帳號、錄音保存、STT、WebRTC signaling 尚未完成。
- DRTS 有可重用 voice-media-worker/native duplex/PBX/recording/handoff 架構與程式，但 12/16 進度報告的最新整通測試仍失敗，媒體路徑為 ARI loopback；因此是重用來源，不是 Travel production 完成證據。
- Travel source_context 有來源／用途／revision／authority 治理，但 repo 未見完整 RAG engine；正式 RAG 引擎改列 RAGFlow 優先整合，禁止自行建立 chunking／embedding／reranking pipeline。
- 本次只新增／更新設計與進度文件；沒有安裝 RAGFlow、部署 Voice Gateway、改動資料庫 migration 或接通真實 provider。

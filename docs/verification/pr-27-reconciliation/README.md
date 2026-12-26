# PR #27 與現行 `dev` 比對、七份未合併文件接回方案與 ADR 重新編號對照

- 任務：`DOC-PR27-RECONCILE-20261226`
- 性質：唯讀比對與可執行接回方案（不含合併、關閉、刪除 PR #27 或其分支，不修改既有 canonical 文件，不動母卡 `VOICE-E2E-TRAVEL-01`）
- 決定權：是否執行接回及採用哪一套處置，由使用者決定後另開接回實作卡與 PR 依 repo 既有流程處理

## 1. 基線與版本範圍

| 項目 | 固定版本／位置 | 說明 |
| --- | --- | --- |
| 工作分支基線（`HEAD` base） | `de79d6ed`（PR #526） | 本工作樹由 `origin/dev` `de79d6ed` 建立。後續 `origin/dev` 前進至 `2926671d`（PR #527–#529、#532–#535），僅改動 `tools/development-orchestrator/`、`support/unblock/DOC-PR27-RECONCILE-20261226/`、`docs/operations/unified-conversation.md`、`docs/verification/ragflow-live/`、`docs/verification/full-v1-evidence/candidate-refresh/`、`docs/verification/phone-acceptance/`、`scripts/full_v1_evidence.py`、`tests/full_v1/acceptance/test_candidate_refresh_collect.py` 與 `AGENTS.md`，未影響 PR #27 的 18 個變更檔、`specs/`、`CANONICAL_DOCUMENT_MAP.md`、`docs/architecture/oss-inventory/README.md`、`.github/pull_request_template.md` 或任何 `docs/adr/` 檔案 |
| PR #27 分支與 head | `origin/codex/oss-adoption-specification` / `20d55580c830a55f6616b92825ba7850fe0ca8d8` | Draft PR，共 25 個 commits，變更 18 檔（`8` 新增 `A`、`10` 修改 `M`，`+1396 / -156`） |
| 共同祖先（merge-base） | `06d487cb9944cb23a52bc35e0ec949a3c37529d0`（PR #22） | PR #27 與現行 `dev` 均自此提交分叉 |
| 母卡 | `VOICE-E2E-TRAVEL-01` | 現行狀態 `acceptance`、`external_gate: true`、`source_pr: 27`、`source_sha: 20d55580...`、`merge_sha: 867d35bb051211f51088048266e9557c6a30ea83`（PR #471）；本任務未更動母卡任何欄位 |
| ADR 分支掃描範圍 | 本機與 `origin/*` 共 1010 個 refs | 以 `git ls-tree --name-only <ref> docs/adr/` 逐一清點；除 `origin/codex/oss-adoption-specification` 外無其他分支含 `0008`–`0011` |

### 關鍵前置發現：清單外尚有第 8 份未合併新增檔

任務說明列出 7 份不在 `dev` 的文件，但逐檔比對 PR #27（`06d487cb..20d55580`）的 8 個新增檔（`A`）後，確認實際共有 **8 份**新增且不存在於 `dev` 的檔案。多出的第 8 份是：

- `docs/collaboration/unified-conversation-implementation-tasks.md`（PR #27 L1–L239）

該檔同時是：
1. `VOICE-E2E-TRAVEL-01` 的 `task_spec_ref`、`planning_ref` 與 `evidence_refs[0]` 之直接目標。
2. `docs/architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md`（PR #27 L6、L257）之相對連結目標。

因此若接回第 18 章而未同步處理這第 8 份伴隨檔（接回本體或改寫連結），[`scripts/validate_repository.py`](../../../scripts/validate_repository.py) 會因本地斷鏈而失敗。

---

## 2. PR #27 全部 18 個變更檔逐檔分類

以下三類互斥且窮盡 PR #27 相對 merge-base `06d487cb` 的全部 **18 個變更檔**（`2 + 12 + 4 = 18`）：

| 分類 | 檔數 | 說明 |
| --- | ---: | --- |
| 類別一：已由後續 PR 以其他形式進入 `dev` | 2 | 核心內容已被後續 PR 吸收為追溯索引、證據表或任務板卡片，但原 Markdown 檔的對應段落未直接同步 |
| 類別二：內容仍僅存於 PR #27 | 12 | 含任務所列 7 份中無檔名撞號之 6 檔、清單外第 8 份伴隨檔 1 檔，以及指向未合併檔之 5 份索引／規格增補檔 |
| 類別三：`dev` 已另行演進而與 PR #27 衝突 | 4 | 含 7 份清單內與 `dev` 直接撞號之 `0007-oss-reuse-boundaries.md`（1 檔），以及內容／行號／治理狀態與 `dev` 衝突之 3 檔 |
| **合計** | **18** | `git diff --name-status 06d487cb..20d55580` 完整涵蓋，無遺漏 |

### 2.1 類別一：已由後續 PR 以其他形式進入 `dev`（2 檔）

| # | 檔案路徑 | PR #27 狀態與行號 | `dev` 現況與行號 | 已進入 `dev` 之替代依據與差異 |
| ---: | --- | --- | --- | --- |
| 1 | `docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md` | `M`；PR #27 L135–L154（L133–L134 為空行）新增 `UCV-AT-001`～`UCV-AT-012` 補充驗收表（132 → 154 行） | [14-full-v1-acceptance.md](../../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md) 仍為 132 行，自 `06d487cb` 後未修改 | 12 項跨渠道案例已進入 [full-v1-traceability.json](../full-v1-traceability.json#L151-L154)（L153 引用 `20d55580` 第 14 章，PR #284 `525f1ea4`）、[pr27-reuse.md](../oss/pr27-reuse.md#L71-L86)（PR #279 `e6dbb6ef`）及 `docs/verification/full-v1-evidence/cross-channel/`、`release-541bb21/`、`release-867d35bb/`（PR #463、#507、#524）；僅原檔 L135+ 尚未同步 |
| 2 | `docs/collaboration/backlog.md` | `M`；PR #27 L236 改寫 `OSS-01` 跨專案條目、L256–L328（L254–L255 為空行）新增 `OSS-ADOPTION-SPEC`、`DRTS-VOICE-REUSE-01`、`RAG-ENGINE-01`、`RAG-VOICE-TOOL-01`、`VOICE-E2E-TRAVEL-01`、`UNIFIED-CONVERSATION`（253 → 328 行） | [backlog.md](../../collaboration/backlog.md) 仍為 253 行，自 `06d487cb` 後未修改 | 相關工作已登錄至 machine-truth 任務板（`phase: FULL-V1-PR27`）並多數實作合併（如 PR #279、#283、#284、#314、#463、#471）；惟 PR #27 L258 仍稱 PR #24 狀態以實際 head／checks 為準、L260 連結撞號之舊 ADR 0007、L262 仍提及核對 PR #23／#25／#26 合併結果、L267／L277／L304／L306 分別連結未合併之 ADR 0008／0009、第 17／18 章與 UCV Tasks（L268／L278／L305 皆為空行），不能原文照貼 |

### 2.2 類別二：內容仍僅存於 PR #27（12 檔）

#### （A）任務清單七份未合併文件中無檔名撞號之 6 檔（皆 `A`，`dev` 不存在）

| # | 檔案路徑 | PR #27 行數 | 內容與 `dev` 現有引用核對 | 內含舊引用／待修點 |
| ---: | --- | ---: | --- | --- |
| 3 | `docs/adr/0008-drts-voice-and-ragflow-adoption.md` | L1–L44 | 定義 DRTS voice runtime 重用與 RAGFlow 優先採用方向。`dev` 已有 [ragflow.md](../../../specs/full_v1/source_context/ragflow.md#L3)、[ragflow/README.md](../../architecture/oss-inventory/ragflow/README.md#L3)、[pr27-reuse.md](../oss/pr27-reuse.md#L22) 引用 `ADR 0008`，但 ADR 本體不在 `dev` | 無相對連結（0 個）；L3 標記「提出供工程審查」，接回時應補註來源 SHA `20d55580` 與現行實測進度 |
| 4 | `docs/adr/0009-unified-text-voice-conversation.md` | L1–L27 | 定義文字／語音共用 Thread、Case／Work、identity link、owner epoch 與單一工具目錄。`dev` 已有 [full-v1-recovery.md](../../operations/full-v1-recovery.md#L517)、[full-v1-contract-delta.md](../../sd/full-v1-contract-delta.md#L46) 引用 `ADR 0009`，但 ADR 本體不在 `dev` | 無相對連結（0 個）；應補註與 `dev` 已合併之 `ADR 0007`（canonical inbound projection）之分工銜接 |
| 5 | `docs/architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md` | L1–L255 | 完整 OSS 選用與整合規格、12 功能群分工及 §10 跨專案重用。`dev` 的 [pr27-reuse.md](../oss/pr27-reuse.md#L48-L65) 僅保留 F01–F12 摘要，[text-mapping.md](../../../specs/full_v1/conversations/text-mapping.md#L103) 引用 §3.1 | 含 20 個相對連結（L43–L51 共 11 個既有程式／文件目標已確認存在於 `dev`）；L5 連結撞號之 `0007-oss-reuse-boundaries.md`；L30–L34 仍寫 PR #24 未合併與舊 SHA `ff117fff`；L37 仍把 PR #23、#25、#26 寫成候選實作（三者均已合併）；L184 仍稱 CI 呼叫與 PR 欄位已補入 PR #24（實於 `619c5c9` 撤回、由 PR #283 補齊）；L218 小節號從 §8 跳至 §10 |
| 6 | `docs/architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md` | L1–L262 | 2026-12-18 DRTS 與 RAGFlow 跨專案重用盤點與進度複核（基線 `dev 5b42f164`、`DRTS main 35cf3d43`）。`dev` 的 [voice-gateway-boundary.md](../../sd/voice-gateway-boundary.md#L14)、[ragflow-holdout.md](../../../specs/full_v1/source_context/ragflow-holdout.md#L6) 引用，但本體不在 `dev` | 無相對連結（0 個）；L173–L206 §6 進度表已過時（如 PR #24/#27 與 DRTS 測試狀態），現行校正見 [pr27-reuse.md](../oss/pr27-reuse.md#L1-L46) |
| 7 | `docs/architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md` | L1–L257 | 統一文字與語音客服目標架構（§1–§12）。`dev` 已有契約與服務實作，但 257 行架構主文不在 `dev` | L5 引用 `ADR 0008`；**L6 與 L257 相對連結指向第 8 份未合併檔 `unified-conversation-implementation-tasks.md`** |
| 8 | `docs/verification/oss-adoption-specification.md` | L1–L41 | 2026-12-16／12-18 規格驗證紀錄。現行驗證已改由 [FV1-REUSE.md](../oss/FV1-REUSE.md)、[FV1-REUSE-GATE.md](../oss/FV1-REUSE-GATE.md)、[pr27-reuse.md](../oss/pr27-reuse.md) 承接，但原檔本體僅存於 #27 | L3 連結撞號之 `0007-oss-reuse-boundaries.md`；L18 所記 PR #24 提交 `5212b37` 之 CI gate 曾於 `619c5c9` 撤回並於 PR #283 `3ced2a1f` 補齊 |

#### （B）清單外第 8 份未合併新增檔（`A`，`dev` 不存在）

| # | 檔案路徑 | PR #27 行數 | 角色與關聯 |
| ---: | --- | ---: | --- |
| 9 | `docs/collaboration/unified-conversation-implementation-tasks.md` | L1–L239 | `UCV-01～12` 工程實作與驗收規格。雖已映射至 `ai-status.json` `FULL-V1-PR27` 任務卡，但規格全文不在 `dev`；是 `VOICE-E2E-TRAVEL-01` 的 `task_spec_ref`、`planning_ref`、`evidence_refs[0]`，也是第 18 章 L6 與 L257 的相對連結目標（L5 回指第 18 章） |

#### （C）指向未合併文件之索引／規格增補檔（5 檔，`dev` 自 `06d487cb` 後未修改）

| # | 檔案路徑 | PR #27 變更行號 | `dev` 行數 | 說明 |
| ---: | --- | --- | ---: | --- |
| 10 | `README.md` | `M`；PR #27 L21、L38–L45（L36–L37 為前置空行，L41–L42 為段間空行） | [README.md](../../../README.md)（L1–L34） | 新增第 16 章入口與「DRTS 語音與 RAG 重用決策」「統一文字與語音客服」兩段，指向第 17、18 章、ADR 0008/0009 與 UCV Tasks |
| 11 | `docs/README.md` | `M`；PR #27 L36、L38–L39（L35、L37 為空行） | [docs/README.md](../../README.md)（L1–L34） | 檔尾追加第 17、18 章與 `unified-conversation-implementation-tasks.md` 三條索引 |
| 12 | `docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md` | `M`；PR #27 L305–L309（L303–L304 為空行） | [12-first-release-complete-system.md](../../architecture/travel-ai-operating-heart/12-first-release-complete-system.md)（L1–L302） | 檔尾新增 §13「文字與語音必須共用同一客服系統」，連結第 18 章與 UCV Tasks |
| 13 | `docs/architecture/travel-ai-operating-heart/README.md` | `M`；PR #27 L15、L40–L41、L43–L44（L39、L42 為空行） | [architecture README](../../architecture/travel-ai-operating-heart/README.md)（L1–L37） | 表格新增第 16 章，檔尾追加第 17、18 章、ADR 0008 與 UCV Tasks |
| 14 | `docs/ux/google-design-specification.md` | `M`；PR #27 L1062–L1068（L1060–L1061 為空行） | [google-design-specification.md](../../ux/google-design-specification.md)（L1–L1059） | 新增 §13.1「重用能力不增加商家操作負擔」，連結第 16 章 |

### 2.3 類別三：`dev` 已另行演進而與 PR #27 衝突（4 檔）

| # | 檔案路徑 | PR #27 變更行號 | `dev` 衝突依據與行號 | 衝突類型 |
| ---: | --- | --- | --- | --- |
| 15 | `docs/adr/0007-oss-reuse-boundaries.md` | `A`；PR #27 L1–L33（**亦屬任務清單 7 份未合併文件之一**） | `dev` 已有 [0007-canonical-inbound-conversation-projection.md](../../adr/0007-canonical-inbound-conversation-projection.md)（L1–L71，PR #336 `2d7dda5d`） | **ADR 編號硬衝突（0007 撞號）**；且 PR #27 L9 引用 PR #24 舊提交 `ff117fff`，L17 指向 PR 版第 15 章（L54–L66）的逐項證據以取代 `ADR 0006` 70／85 分門檻，但現行 `dev` [15-oss-first-architecture.md](../../architecture/travel-ai-operating-heart/15-oss-first-architecture.md#L119) L119 與 [ADR 0006](../../adr/0006-full-v1-dependency-selection.md#L47) L47 仍明訂 70／85 分門檻；另 [oss-inventory/README.md](../../architecture/oss-inventory/README.md#L3) L3 僅寫 ADR 0006 與「不複製 70／85 分數檢核」（不含舊草稿號，只涉門檻與現行依據狀態），而 [L21–L25](../../architecture/oss-inventory/README.md#L21-L25)（L21、L23、L25）與 [.github/pull_request_template.md](../../../.github/pull_request_template.md#L23) L23 仍以舊草稿號「ADR 0007」註記版本差異，且 `dev` 內另有多處既有引用以「`ADR 0007–0009`」指涉 PR #27 舊 `0007`（詳 §3.2.1） |
| 16 | `docs/adr/README.md` | `M`；PR #27 L12、L16–L17（14 → 17 行） | [docs/adr/README.md](../../adr/README.md) L12（14 → 15 行，PR #336 `2d7dda5d`） | **同位置行級衝突**：雙方都在 L12 插入各自不同的 `0007` 列；此外 PR #27 L16–L17 把 `0008`/`0009` 誤置於表格後註解句 L14 之後破壞 Markdown 表格；且 `dev` 現行表格漏列已合併的 [0006-full-v1-dependency-selection.md](../../adr/0006-full-v1-dependency-selection.md) |
| 17 | `docs/project/current-decisions.md` | `M`；PR #27 L18、L48–L62（L46–L47 為空行，45 → 62 行） | [current-decisions.md](../../project/current-decisions.md#L37-L53)（45 → 63 行，PR #336 `2d7dda5d`） | **語意／編號與時間序衝突**：PR #27 L18 將 `ADR 0007` 指向 `0007-oss-reuse-boundaries.md`，與 `dev` L53 指向 `0007-canonical-inbound-conversation-projection.md` 衝突；且 `dev` 已在 L37–L53 新增 2026-12-21 節，PR #27 在檔尾 L48–L62 追加 2026-12-18 與 2026-12-20 兩節 |
| 18 | `docs/architecture/travel-ai-operating-heart/15-oss-first-architecture.md` | `M`；PR #27 L1–L88 全面重寫（162 → 88 行） | [15-oss-first-architecture.md](../../architecture/travel-ai-operating-heart/15-oss-first-architecture.md)（L1–L162 未改），但 `dev` 已合併 PR #24（`a316b07d`，`ADR 0006`）與 PR #283（`3ced2a1f`，`oss-inventory/README.md`） | **治理狀態與門檻衝突**：PR #27 L76–L80 仍以「待合併」引用 PR #24 舊 SHA `ff117fff`（L76）並指向撞號 `ADR 0007` 取代總分門檻（L79），L54–L66（L56）則取消 70／85 分門檻改列逐項證據。現行 `dev` 本章 L119 與 [ADR 0006](../../adr/0006-full-v1-dependency-selection.md#L47) L47 仍明訂 70／85 分門檻；若直接覆寫會刪除原 §3 候選表（`dev` L31–L61）與 §10 官方參考（`dev` L145–L162），並與 [oss-inventory/README.md](../../architecture/oss-inventory/README.md#L21-L25) 所述「草稿 ADR 0007 尚未併入 dev、不能宣稱已生效」衝突 |

---

## 3. 七份（＋第 8 份必要伴隨檔）接回方案與 ADR 重新編號對照

### 3.1 全庫 ADR 編號衝突核查結果

查核 `git for-each-ref` 共 1010 個本機與 `origin/*` refs，並檢查 `ai-status.sh list` 中 `backlog`、`todo`、`in_progress`、`review`、`integrating`、`blocked` 所有活躍任務：

| ADR 編號 | `dev` 現況 | 其他 1009 個 refs 佔用 | 結論 |
| --- | --- | --- | --- |
| `0001`–`0003` | `0001`–`0003` 既有檔案（1009 refs） | 無新衝突 | 保留 |
| `0004` | 索引映射至 `docs/architecture/travel-ai-operating-heart/0001-design-basis.md` | 無獨立 `docs/adr/0004-*.md` | 保留 |
| `0005` | `0005-specification-first-google-design.md`（970 refs） | 無衝突 | 保留 |
| `0006` | `0006-full-v1-dependency-selection.md`（581 refs，PR #24） | **漏列於 `docs/adr/README.md`** | 保留並於接回時補列索引 |
| `0007` | `0007-canonical-inbound-conversation-projection.md`（376 refs，PR #336） | `origin/codex/oss-adoption-specification` 存在撞號檔 `0007-oss-reuse-boundaries.md`（1 ref） | 保留 `dev` 現有 `0007`；PR #27 版本必須改號 |
| `0008` | 不存在 | 僅 PR #27 分支存在 `0008-drts-voice-and-ragflow-adoption.md`（1 ref） | **無外部衝突** |
| `0009` | 不存在 | 僅 PR #27 分支存在 `0009-unified-text-voice-conversation.md`（1 ref） | **無外部衝突** |
| `0010` | 不存在 | 0 refs | **空號，可安全指派** |
| `0011` | 不存在 | 0 refs | **空號，可安全預留給本案取捨 ADR** |

### 3.2 ADR 重新編號對照表（推薦方案 B，並附方案 A 比較）

| 原來源與檔名 | 推薦：**方案 B**（保留 `0008`/`0009` 原號，撞號 `0007` 改編 `0010`） | 備選：方案 A（依日期全數順移） | 衝突與影響評估 |
| --- | --- | --- | --- |
| `dev` 既有 `docs/adr/0007-canonical-inbound-conversation-projection.md` | **維持 `0007`**（不改名） | 維持 `0007` | 已合併且被程式與多個已結案 PR 引用，不可更動 |
| PR #27 `0007-oss-reuse-boundaries.md` | **改編 `docs/adr/0010-oss-reuse-boundaries.md`** | 改編 `0008-oss-reuse-boundaries.md` | 方案 B 無衝突；方案 A 會與 `dev` 內引用 `ADR 0008` 指涉 DRTS/RAGFlow 之文件產生「同號換題」 |
| PR #27 `0008-drts-voice-and-ragflow-adoption.md` | **沿用 `docs/adr/0008-drts-voice-and-ragflow-adoption.md`** | 改編 `0009-drts-voice-and-ragflow-adoption.md` | 方案 B 與 `dev` 內既有 `ragflow/README.md` L3、`ragflow.md` L3、`pr27-reuse.md` L22 完全一致 |
| PR #27 `0009-unified-text-voice-conversation.md` | **沿用 `docs/adr/0009-unified-text-voice-conversation.md`** | 改編 `0010-unified-text-voice-conversation.md` | 方案 B 與 `dev` 內既有 `full-v1-recovery.md` L517、`full-v1-contract-delta.md` L46 等完全一致 |
| 本案版本身分與取捨 ADR 草案（§6） | **預留 `docs/adr/0011-pr27-reconciliation-and-adr-renumbering.md`** | 預留 `0011` | 新號 `0011` 全庫零衝突 |

**推薦理由**：`dev` 已合併之多個文件直接以裸號 `ADR 0008` 指涉 DRTS/RAGFlow、以 `ADR 0009` 指涉統一對話（如 `docs/operations/full-v1-recovery.md` L517、`specs/full_v1/source_context/ragflow.md` L3、`docs/architecture/oss-inventory/ragflow/README.md` L3）。採方案 B 可避免 `ADR 0008`／`0009` 的歷史紀錄發生「同號換題」；但因 `dev` 內除清冊與 PR 範本外，另有多處既有文件與程式以「`ADR 0007–0009`」指涉 PR #27 舊草稿 `0007`，接回時仍必須按 §3.2.1 清單分級清整或加註，並於 `ADR 0010` 檔首與 `ADR 0011` 明訂「`#27` 脈絡的 `0007`＝現 `0010`，`0008`／`0009` 不變」，以免被誤讀為 canonical `0007-canonical-inbound-conversation-projection.md`。

### 3.2.1 既有 `dev` 內舊號 `ADR 0007` 引用盤點與接回處置

以 `git grep -nE 'ADR[ -]?0007' HEAD -- . ':!docs/verification/pr-27-reconciliation'`（共命中 30 行，與 `origin/dev` 相同）及 `git grep -n '0007-oss-reuse-boundaries' HEAD -- . ':!docs/verification/pr-27-reconciliation'`（另補獲 `specs/full_v1/source_context/ragflow-holdout.md` L8 檔名引用）逐筆清點如下。以下分四類處置：

#### （1）現行治理清冊、PR 範本與標題連動（3 檔，6 行）

| 檔案與行號 | 現況摘要 | 接回處置 |
| --- | --- | --- |
| `docs/architecture/oss-inventory/README.md` L21、L23、L25 | 提及草稿 `ADR 0007` 及 `20d55580...:docs/adr/0007-oss-reuse-boundaries.md`（L23 為小節標題「`ADR 0006 與 PR #27 草稿 ADR 0007 的版本差異`」）。註：**L3 不含舊草稿號 `ADR 0007`**，只寫 `ADR 0006` 與「不複製 70／85 分數檢核」 | 將 L21、L23、L25 舊草稿號改指 `ADR 0010（原 PR #27 草稿 ADR 0007）`；L3 僅依所選門檻路徑同步現行依據與門檻狀態 |
| `.github/pull_request_template.md` L23 | 「`- 自建部分與 ADR（含 ADR 0007 為草稿時的版本差異）：`」 | 改指 `ADR 0010（原 PR #27 草稿 ADR 0007）`，並註明是否已取代 `ADR 0006` L47 門檻 |
| `docs/verification/oss/FV1-REUSE-GATE.md` L11、L12 | L11 直接引用清冊 L23 小節標題「`ADR 0006 與 PR #27 草稿 ADR 0007 的版本差異`」；L12 亦提及草稿 `ADR 0007` | **標題連動風險**：改動清冊 L23 標題會使 L11 標題引用過時。接回 PR 改動清冊 L23 標題時，須於 L11 同步補註「（原標題，接回後清冊已更新為現行標題）」或於清冊 L23 標題保留原草稿號對照；不改寫原驗收結論 |

#### （2）未標 `#27` 或固定 SHA `20d55580` 的「`ADR 0007–0009`」引用（6 檔，6 行；接回後易被誤讀為 canonical inbound projection）

| 檔案與行號 | 接回處置 |
| --- | --- |
| `scripts/ragflow_holdout.py` L4 | **接回時加註**：改註 PR #27 `20d55580` 舊 `0007`＝現 `ADR 0010`，維持 `ADR 0008–0009` |
| `specs/full_v1/billing/thread_usage_cost.md` L5 | **接回時加註**：同上 |
| `specs/full_v1/improvement/thread_cost_provenance.md` L5 | **接回時加註**：同上 |
| `specs/full_v1/conversations/text-mapping.md` L78 | **接回時加註**：同上 |
| `tests/db/full_v1_conversations/test_text_channels_pg.py` L1 | **接回時加註**：同上 |
| `support/unblock/FV1-EXECUTION-TOOLS-DEV-3/FV1-EXECUTION-TOOLS-DEV-3-UNBLOCK-PLANNING-DECISION.md` L9 | **保留歷史原文（預設）**：屬既有解除決策紀錄，不改寫原決定內容，由 `ADR 0010` 檔首與 `ADR 0011` 統一映射消歧；若接回 PR 一併加註，亦僅加括弧對照 |

#### （3）已標 `#27` 或固定 SHA `20d55580` 的引用（10 檔，9 行 grep 命中＋1 行檔名引用；脈絡明確）

| 檔案與行號 | 接回處置 |
| --- | --- |
| `db/README.md` L149 | 保留歷史原文（已標 `#27` 與 `20d55580`），由 `ADR 0010` 檔首與 `ADR 0011` 統一映射追溯 |
| `docs/sd/conversation-reuse.md` L3 | 同上（已標 `#27`） |
| `docs/sd/full-v1-application.md` L65 | 同上（承 L64 `20d55580` 脈絡，且同行另以連結區分現行 `ADR 0007`） |
| `docs/sd/full-v1-contract-delta.md` L46 | 同上（已標 `#27` 與 `20d55580`） |
| `docs/operations/full-v1-recovery.md` L517 | 同上（已標 `20d55580`） |
| `specs/full_v1/conversations/handoff.md` L247 | 同上（已標 `20d55580`） |
| `specs/full_v1/execution/README.md` L234 | 同上（已標 `20d55580`） |
| `specs/full_v1/source_context/knowledge.md` L4 | 同上（已標 `#27` 與 `20d55580`） |
| `specs/full_v1/source_context/ragflow-holdout.md` L8 | 同上（以 `20d55580...:docs/adr/0007-oss-reuse-boundaries.md` 完整固定路徑引用，不觸發 `ADR[ -]?0007`） |
| `docs/verification/oss/pr27-reuse.md` L22 | 同上（已標 `#27` 與 `20d55580`） |

#### （4）原本即指 `dev` canonical `ADR 0007` 的命中（6 檔，9 行；無需修改）

`docs/adr/0007-canonical-inbound-conversation-projection.md` L1、`docs/operations/unified-conversation.md` L3／L183、`docs/project/current-decisions.md` L53、`scripts/verify_travel_voice.py` L102、`specs/full_v1/conversations/ingress.md` L83、`support/unblock/FV1-CHANNELS-INGRESS/FV1-CHANNELS-INGRESS-UNBLOCK-PLANNING-DECISION.md` L20／L43／L44。以上均指向 canonical inbound conversation projection，維持不變。

### 3.3 七份（＋第 8 份伴隨檔）逐檔可執行接回清單

> 接回方式：在另開的核准實作卡與分支上，使用 `git show 20d55580:<path>` 匯入並做以下最小修訂；**不做** `git merge` 或 `git cherry-pick` PR #27，也不改寫 PR #27 分支歷史。

1. **`docs/adr/0010-oss-reuse-boundaries.md`**（來源 `20d55580:docs/adr/0007-oss-reuse-boundaries.md`）
   - L1 標題改為 `# ADR 0010：以現有能力與證據落實 OSS 重用邊界`。
   - 檔首加註：「原 PR #27 `20d55580` 草案 `ADR 0007`；因與 `dev` 已合併之 `ADR 0007`（canonical inbound conversation projection）撞號，依 `ADR 0011` 改編為 `0010`。`#27` 脈絡的 `0007`＝現 `0010`，`0008`／`0009` 不變（凡 repo 歷史與既有引用中屬 `#27` 脈絡之 `ADR 0007–0009`，其中 `0007` 均指本檔 `0010`）。」
   - L9 將 PR #24 外部固定提交 `ff117fff` 連結改指現行已合併之相對路徑 `0006-full-v1-dependency-selection.md` 與 `../architecture/oss-inventory/README.md`。
   - L17 指向 `20d55580` 第 15 章（L54–L66）的逐項證據要求，但現行 `dev` 第 15 章 L119 與 `ADR 0006` L47 仍明訂 70／85 分門檻，**不得在未同步第 15 章與 `ADR 0006` 的情況下宣稱門檻已取代**。接回時必須二擇一並明文寫入 L17：
     - **路徑一（保留原門檻、延後生效）**：若本批不改動第 15 章與 `ADR 0006`，L17 必須加註「暫緩生效（Deferred）：在 `dev` 第 15 章 L119 與 `ADR 0006` L47 完成同步修訂前，仍保留原 70／85 分門檻條文（並維持清冊 L3 與 PR 範本之逐項證據填報要求）」。
     - **路徑二（即刻取代門檻）**：若要於接回 PR 合併時即刻生效，必須在同一 PR 完成下方「70／85 分門檻取代之生效前提與舊草稿號清整」所列全部四項同步修訂。
   - L29 相對連結 `0008-drts-voice-and-ragflow-adoption.md` 在方案 B 下無需改名。
2. **`docs/adr/0008-drts-voice-and-ragflow-adoption.md`**（來源 `20d55580` 同路徑）
   - L1–L44 無相對連結；檔首補註接回來源 SHA `20d55580`、目前狀態（RAGFlow 實機量測已於 `dev` 執行，正式環境與 DRTS 整合驗收仍由 `VOICE-E2E-TRAVEL-01` 管控，不因接回文件而宣告正式上線）。
3. **`docs/adr/0009-unified-text-voice-conversation.md`**（來源 `20d55580` 同路徑）
   - L1–L27 無相對連結；檔首補註接回來源 SHA `20d55580` 及與 `dev` 既有 `0007-canonical-inbound-conversation-projection.md`（單一來源 capture 與原子投影）之互補關係。
4. **`docs/architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md`**（來源 `20d55580` 同路徑）
   - L5 相對連結 `../../adr/0007-oss-reuse-boundaries.md` 改為 `../../adr/0010-oss-reuse-boundaries.md`。
   - L30–L34 更新 PR #24 狀態：註明 PR #24 已合併為 `a316b07d`，連結改指現行 `../../architecture/oss-inventory/README.md`、`../../adr/0006-full-v1-dependency-selection.md`、`../../verification/oss/FV1-REUSE.md`（可保留原 `ff117fff` 作為歷史審閱註記）。
   - L37 更新 PR #23、#25、#26 狀態：原文仍把三者寫成候選實作並要求查其合併狀態；實際三者均已合併至 `dev`（`#23` `2aeed560`、`#25` `5b65f9dc`、`#26` `c8dfc1fd`，見 [pr27-reuse.md](../oss/pr27-reuse.md#L11-L14) L11–L14），接回時應補註已合併狀態，避免誤導為待合併候選。
   - L43–L51 共 11 個既有相對連結已核對全數存在於 `dev`，原樣保留。
   - L184 更新 PR #24 CI／PR 欄位過時敘述（與第 7 點 `oss-adoption-specification.md` L18 之註記同步）：原文仍稱「可機械驗證的 CI 呼叫與簡短 PR 重用欄位已補入該 PR（#24）」，實際該兩項曾於 `619c5c9`（`619c5c913d844c8fac8f4ddf326ae34897e1f606`）撤回、後由 PR #283（`3ced2a1f`，`FV1-REUSE-GATE`）補齊（見 [pr27-reuse.md](../oss/pr27-reuse.md#L21) L21）。
   - L184／L215（`../../verification/oss-adoption-specification.md`）與 L220（`17-...`、`../../adr/0008-...`）維持相對連結；可加註原稿小節號自 §8 跳至 §10 的歷史排版說明。
5. **`docs/architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md`**（來源 `20d55580` 同路徑）
   - L1–L262 無相對連結。
   - **必加顯著歷史快照聲明（插於 L1–L8 處）**：標明本文為 2026-12-18 唯讀快照（`dev 5b42f164`、`DRTS main 35cf3d43`），其中 §6（L173–L206）PR 狀態、PR #24/#27 狀態與 DRTS 歷史失敗紀錄均已隨後續開發變動；現行進度與校正一律以 `../../verification/oss/pr27-reuse.md`、`../../verification/oss/FV1-REUSE-GATE.md` 及 `../../verification/full-v1-evidence/README.md` 為準，不得將研究或歷史敘述聲稱存在之檔案當作現行已匯入。
6. **`docs/architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md`**（來源 `20d55580` 同路徑）
   - L5 引用 `ADR 0008` 在方案 B 下不變；建議補註 `ADR 0007`（inbound projection）與 `ADR 0009`。
   - **關鍵斷鏈防護**：L6 與 L257 相對連結指向 `../../collaboration/unified-conversation-implementation-tasks.md`，必須與下述第 8 份伴隨檔同步接回；若使用者決定不接回第 8 份檔，則必須改寫為固定提交 `20d55580` 之外部連結或純文字。
7. **`docs/verification/oss-adoption-specification.md`**（來源 `20d55580` 同路徑）
   - L3 相對連結 `../adr/0007-oss-reuse-boundaries.md` 改為 `../adr/0010-oss-reuse-boundaries.md`。
   - L35 指向 `../adr/0008-drts-voice-and-ragflow-adoption.md` 在方案 B 下維持不變。
   - 檔首加註 2026-12-16／12-18 歷史快照聲明，明示 L18 所記 PR #24 提交 `5212b37` 之 CI gate 曾於 `619c5c9` 撤回並由 PR #283 `3ced2a1f` 重建，現行驗證紀錄以 `oss/FV1-REUSE.md`、`oss/FV1-REUSE-GATE.md`、`oss/pr27-reuse.md` 為準。
8. **第 8 份必要伴隨檔：`docs/collaboration/unified-conversation-implementation-tasks.md`**（來源 `20d55580` 同路徑）
   - L5 相對連結指向 `../architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md`（與第 18 章互指）。
   - 檔首加註 `UCV-01～12` 為規格參照，不建立第二套任務板；正式任務映射與執行狀態以 `ai-status.json` `FULL-V1-PR27` 為準。

#### 70／85 分門檻取代之生效前提與舊草稿號清整（規劃方案，本任務未實改 canonical 檔）

由於 `20d55580:docs/adr/0007-oss-reuse-boundaries.md` L17 直接指向 PR #27 版第 15 章（L54–L66）的逐項證據要求，而現行 `dev` [15-oss-first-architecture.md](../../architecture/travel-ai-operating-heart/15-oss-first-architecture.md#L119) L119 與 [ADR 0006](../../adr/0006-full-v1-dependency-selection.md#L47) L47 仍明訂 70／85 分門檻，接回時**不得**將第 15 章與 `ADR 0006` 視為「可選」卻同時宣告門檻已取代。以下兩條路徑擇一執行：

- **路徑一：未同步時保留原門檻、延後生效。** 若接回 PR 僅匯入 8 檔而不修訂第 15 章與 `ADR 0006`，則 `ADR 0010` L17 必須標註「門檻取代條款暫緩生效」，現行 `dev` 第 15 章 L119 與 `ADR 0006` L47 的 70／85 分門檻維持不變（同時繼續執行清冊 L3 與 PR 範本之逐項證據填報要求）。待後續另開修訂 PR 同步下述第 1、2 項後，取代條款始生效。
- **路徑二：即刻取代門檻之強制生效前提（同一 PR 缺一不可，非可選項）。**
  1. `docs/architecture/travel-ai-operating-heart/15-oss-first-architecture.md` 必要增量修訂（**不採 PR #27 全檔覆寫**，保留原 §3 候選表 L31–L61 與 §10 官方參考 L145–L162）：增補 PR #27 §5（L54–L66）之七項逐項證據要求，並於 §7（L107–L119）加註明確取代條款，明定 L119 的 70／85 分門檻由逐項證據與 `ADR 0010` 取代。
  2. `docs/adr/0006-full-v1-dependency-selection.md`（L3、L47）加註明確取代條款（`Superseded-by ADR 0010`）：僅明文廢止 L47 的 70／85 分數門檻，保留基線盤點、同口徑成本比較與退出思路。
  3. `docs/architecture/oss-inventory/README.md`：**L21–L25（L21、L23、L25）**清整舊草稿號，將文內指涉 PR #27 草稿的 `ADR 0007` 改指 `ADR 0010（原 PR #27 草稿 ADR 0007）`（並依 §3.2.1 同步處理 `docs/verification/oss/FV1-REUSE-GATE.md` L11 標題連動）；**L3**（不含舊草稿號，只涉現行依據與門檻狀態）同步標示已由 `ADR 0010` 與第 15 章增量修訂取代 `ADR 0006` L47 門檻。
  4. `.github/pull_request_template.md`（L23）清整舊草稿號：將「`含 ADR 0007 為草稿時的版本差異`」改指 `ADR 0010（原 PR #27 草稿 ADR 0007）`，並同步說明是否已取代 `ADR 0006` L47 門檻。

> **舊草稿號清整與引用消歧（路徑一、二皆須於接回 PR 處理，詳 §3.2.1）**：無論選擇路徑一或路徑二，只要 `ADR 0010` 隨接回 PR 進入 `dev`，單靠清整清冊與 PR 範本不足以避免與 `dev` 既有 `0007-canonical-inbound-conversation-projection.md` 混用，必須一併完成四類處置：（a）將 `docs/architecture/oss-inventory/README.md` **L21–L25（L21、L23、L25）** 與 `.github/pull_request_template.md` L23 的舊草稿號 `ADR 0007` 改稱為 `ADR 0010`（清冊 **L3** 不含舊草稿號，僅依路徑一／二更新門檻狀態；路徑一同時註明「已接回、門檻取代暫緩生效、現行仍保留 `ADR 0006` L47／第 15 章 L119 原門檻」）；（b）同步處置 `docs/verification/oss/FV1-REUSE-GATE.md` L11 因清冊 L23 改題所生之標題引用過時；（c）為 §3.2.1（2）所列 5 處未標 `#27`/SHA 的規格／腳本／測試引用加註（`support/unblock/FV1-EXECUTION-TOOLS-DEV-3/...` L9 預設保留歷史原文並以對照條文消歧）；（d）§3.2.1（3）所列 10 處已帶 `#27`/SHA 引用保留歷史原文，透過 `ADR 0010` 檔首與 `ADR 0011` 統一對照規則追溯。**本任務僅提供規劃方案，未實改上述任何 canonical 檔案。**

**可選的後續同步批次**（與 70／85 分門檻無關，僅在使用者核准時併入或另開卡）：`12-first-release-complete-system.md` §13、`14-full-v1-acceptance.md` `UCV-AT-001..012`、`current-decisions.md`（依日期序插回 2026-12-18／12-20 並將連結改為 `ADR 0010`）、`google-design-specification.md` §13.1、`backlog.md`、`README.md`。

**建議執行順序與驗證**：
1. 使用者核准接回範圍、ADR 編號方案（建議方案 B），以及 **70／85 分門檻處置（路徑一「保留原門檻、延後生效」或路徑二「同 PR 同步修訂並即刻生效」）**。
2. 新開實作卡與分支，由 `origin/dev` 匯入上述 8 檔與擬議 `ADR 0011`、完成 §3.3 修訂與 §4 索引補列，並同步執行 §3.2.1 四類舊草稿號清整與消歧：清整 `docs/architecture/oss-inventory/README.md` **L21–L25**（**L3** 只依所選路徑同步門檻狀態）與 `.github/pull_request_template.md` L23、處置 `docs/verification/oss/FV1-REUSE-GATE.md` L11 標題連動、為 5 處未標 `#27`/SHA 引用加註（unblock 決策 L9 保留歷史原文）（若選路徑二，另須於同一 PR 完成第 15 章增量修訂與 `ADR 0006` L3／L47 取代條款）。
3. 執行 `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/full_v1_inventory.py` 確認零斷鏈、零密鑰與清冊一致。
4. 經作者以外的 reviewer 對同一 SHA 獨立複核且 hosted CI 通過後合併 `dev`。

---

## 4. 索引補列方式（`docs/adr/README.md`、architecture README、`CANONICAL_DOCUMENT_MAP.md`）

> 以下範例均置於程式碼區塊內，以免在尚未接回目標檔案前觸發 `scripts/validate_repository.py` 斷鏈錯誤。

### 4.1 `docs/adr/README.md`（同時補回漏列的 `0006` 並修正表格結構）

現行 `docs/adr/README.md` L5–L12 表格漏列已合併的 `0006-full-v1-dependency-selection.md`（L14 為表格後註解句），而 PR #27 L16–L17 又將 `0008`/`0009` 誤放在註解句之後。接回時整段應調整為：

```markdown
| ADR | 決策 |
|---|---|
| [0001 領域命名與相容](0001-case-work-execution.md) | 保留 Case 與 Complaint，新增 Work，ExecutionTask 沿用穩定操作語意 |
| [0002 外部結果與證據](0002-external-results-and-evidence.md) | 能力、執行結果與業務狀態分開；PENDING 不壓成 UNKNOWN；完成需正式證據 |
| [0003 不可變授權與金額保留](0003-immutable-approval-and-reservations.md) | 批准內容不可改、撤回追加、授權只綁同一根操作；UNKNOWN 不釋放保留 |
| [0004 AI Operating Heart 設計基準](../architecture/travel-ai-operating-heart/0001-design-basis.md) | 完整第一版、既有來源責任、技術中立、有效授權內自動化與必要人工接續 |
| [0005 規格先行與 Google 設計交付](0005-specification-first-google-design.md) | 詳細業務與互動規格固定；視覺、布局、導航及元件交由Google工具，舊原型為參考 |
| [0006 Full V1 通用依賴的採用與退出](0006-full-v1-dependency-selection.md) | 既有能力延伸、候選比較、成本口徑與採用檢核（原已合併於 PR #24，補列索引） |
| [0007 Canonical inbound conversation projection](0007-canonical-inbound-conversation-projection.md) | 已驗證文字／語音來源事件以一份 inbox capture 原子投影為 ConversationEvent、排序與 outbox，避免雙重收件與重播歧義 |
| [0008 DRTS 語音重用與 RAGFlow](0008-drts-voice-and-ragflow-adoption.md) | 以 DRTS Voice Gateway 作重用來源，RAGFlow 作首選 RAG 引擎，Travel 保留 domain adapter 與租戶授權 |
| [0009 統一文字與語音對話](0009-unified-text-voice-conversation.md) | 同一 Thread／Case／Work／Agent／tools，跨渠道身份驗證、owner lease、人工接手及事件一致性 |
| [0010 OSS 重用邊界](0010-oss-reuse-boundaries.md) | 以逐項版本、授權、測試與退出證據落實重用邊界（原 PR #27 `20d55580` 草案 ADR 0007，避開撞號改編；70／85 門檻取代依 ADR 0011 生效前提） |
| [0011 PR #27 接回與 ADR 重新編號取捨](0011-pr27-reconciliation-and-adr-renumbering.md) | 記錄版本身分、選擇性接回、`ADR 0007` 保留與 `0010` 改號之理由 |

變更 ADR 時，應列影響的欄位、命令、事件、驗收與相容策略；同一 PR 同步 SD，不以新名字另外建立第二套相同 domain。
```

### 4.2 `docs/architecture/travel-ai-operating-heart/README.md`

在現行 L9–L18「目前有效設計」表格補列第 16、17、18 章，並明確標示第 17 章為歷史快照與現行校正入口：

```markdown
| [OSS 選用與整合規格](16-oss-adoption-and-integration.md) | 十二功能群分工、接入責任、驗證與退出方式；銜接 ADR 0006／0010 |
| [跨專案重用與進度複核（歷史快照）](17-cross-project-reuse-and-progress-audit.md) | 2026-12-18 基線快照；PR／CI 現行狀態以 [PR #27 差異與驗收索引](../../verification/oss/pr27-reuse.md) 為準 |
| [統一文字與語音客服架構](18-unified-text-voice-conversation-architecture.md) | 共用 Conversation Thread、Case／Work、Agent、知識搜尋、授權、跨渠道身份及真人接手 |
```

並於檔尾補充交叉入口：

```markdown
- 統一對話實作規格：[UCV-01～12 Tasks](../../collaboration/unified-conversation-implementation-tasks.md)（規格參照，正式任務狀態見任務板）。
- 相關架構決策：[ADR 0007](../../adr/0007-canonical-inbound-conversation-projection.md)、[ADR 0008](../../adr/0008-drts-voice-and-ragflow-adoption.md)、[ADR 0009](../../adr/0009-unified-text-voice-conversation.md)、[ADR 0010](../../adr/0010-oss-reuse-boundaries.md)。
```

### 4.3 `CANONICAL_DOCUMENT_MAP.md` 與其委派主索引 `docs/README.md`

現行 [CANONICAL_DOCUMENT_MAP.md](../../../CANONICAL_DOCUMENT_MAP.md) 全文僅 4 行（L1–L4），將主索引委派給 [docs/README.md](../../README.md) 與 `AI_COLLABORATION_GUIDE.md` §1。**不可**把整份目錄複製進 `CANONICAL_DOCUMENT_MAP.md`，以免造成雙索引漂移。建議採「`docs/README.md` 為主、`CANONICAL_DOCUMENT_MAP.md` 最小化補列」：

1. **`docs/README.md`**（現行 L3–L9「完整第一版設計入口」與 L13–L27 總表）：

```markdown
- [OSS 選用與整合規格](architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md)
- [跨專案重用與進度複核（2026-12-18 歷史快照）](architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md)（現行狀態見 [pr27-reuse.md](verification/oss/pr27-reuse.md)）
- [統一文字與語音客服架構](architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md)
- [統一對話實作規格 UCV-01～12](collaboration/unified-conversation-implementation-tasks.md)
```

同時更新總表內「設計決策」列（註記 `0001`–`0011`）與「驗證」列（註記 `verification/oss-adoption-specification.md` 與 `verification/pr-27-reconciliation/README.md`）。

2. **`CANONICAL_DOCUMENT_MAP.md`**（維持 4 行委派結構，僅最小化增補 3 行指標）：

```markdown
# Canonical Document Map

The canonical index for this repository is `docs/README.md`.
Read order for agents is defined in `AI_COLLABORATION_GUIDE.md` §1.
Architecture decisions index: `docs/adr/README.md` (ADRs 0001–0011 after PR #27 reconciliation).
Operating Heart architecture index: `docs/architecture/travel-ai-operating-heart/README.md` (chapters 01–18).
PR #27 reconciliation and bring-back plan: `docs/verification/pr-27-reconciliation/README.md`.
```

---

## 5. 母卡 `VOICE-E2E-TRAVEL-01` 欄位處置的影響與風險分析

> **未更動聲明**：本任務**沒有**修改 `VOICE-E2E-TRAVEL-01` 的任何欄位。以下資料為 `ai-status.sh show VOICE-E2E-TRAVEL-01` 唯讀查詢結果。

### 5.1 母卡現況欄位快照

- `status`: `acceptance`（`external_gate: true`）
- `source_pr`: `27`、`source_sha`: `20d55580c830a55f6616b92825ba7850fe0ca8d8`
- `baseline_sha`: `7ef5679842779f15f32160cf98b07d9bc806af99`
- `candidate_sha` / `reviewed_sha` / `ci_sha`: `8bef10d9a4e75c0fb0530051f141673f3eb0b48b`、`merge_sha`: `867d35bb051211f51088048266e9557c6a30ea83`（PR #471）
- `task_spec_ref`: `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/collaboration/unified-conversation-implementation-tasks.md § UCV-11 / UCV-12`
- `planning_ref`: `https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/collaboration/unified-conversation-implementation-tasks.md`
- `evidence_refs`（共 7 筆，全部前綴為 `20d55580c830a55f6616b92825ba7850fe0ca8d8:`）：
  1. `docs/collaboration/unified-conversation-implementation-tasks.md`（**清單外第 8 份未合併檔**）
  2. `docs/architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md`
  3. `docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md`（屬類別一，原檔 L135+ 未同步）
  4. `docs/architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md`
  5. `docs/architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md`
  6. `docs/collaboration/backlog.md`（屬類別一，原檔 L256+ 未同步）
  7. `docs/ux/google-design-specification.md`（屬類別二，§13.1 未同步）

### 5.2 兩種處置對比

| 面向 | 處置 A：維持固定 SHA `20d55580...` | 處置 B：接回合併後改指向 `dev`（細分「浮動 `dev`」vs「固定新 merge SHA」） |
| --- | --- | --- |
| **審計追溯與版本一致性** | **高**：完全忠實保留當初派工與 PR #471（`merge_sha: 867d35bb`）驗收工具設計時所依據之位元組內容，與 `source_pr: 27`、`source_sha: 20d55580` 保持嚴格一致 | **視寫法而定**：若改為**浮動 `dev`**，未來任何文件修訂都會靜默改變母卡規格語意，破壞審計重現性；若改為**接回後的固定 merge SHA**，仍須註記該 SHA 晚於 PR #471 合併點（`867d35bb`），不可冒充 PR #471 當時的輸入版本 |
| **前置依賴** | 無需額外前置；只要不刪除提交可達性即可 | **高**：必須**先**將 `evidence_refs` 涵蓋的全部 7 份檔案（含第 8 份 `unified-conversation-implementation-tasks.md`，以及類別一／二尚未同步之 `14`、`backlog.md`、`google-design-specification.md` §13.1）全部接回 `dev`；否則改指向 `dev` 後會立即產生缺檔或內容對不上 |
| **失效／斷鏈風險** | 若日後關閉 PR #27 且刪除 `origin/codex/oss-adoption-specification`，在 GitHub GC 或 shallow clone 下 `20d55580` 可能變得難以瀏覽或無法抓取（緩解方式：另建永久不可變歸檔 tag，例如 `archive/pr-27-20d55580`，**本任務未建立**） | 檔案直接位於主分支 `dev`，無 GC 遺失風險；但浮動 `dev` 有路徑／內容漂移風險（例如第 17 章改標歷史快照、第 16 章更新 `ADR 0010` 連結後與舊審計文字不同） |
| **對 `VOICE-E2E-TRAVEL-01` 現行 `external_gate` 驗收之干擾** | **低**：不觸動處於 `acceptance` 狀態的母卡欄位，不影響既有 `candidate_sha`/`reviewed_sha`/`merge_sha` 證據核對 | **中**：任何對母卡規格欄位之改動，都可能引發「是否變更了驗收口徑、需要重跑核對或重新審查」的治理爭議；且若只改 `task_spec_ref` 不改 `source_sha` 會造成母卡內部自我矛盾 |
| **建議** | **推薦作為現行與接回初期之預設做法**：保留 `task_spec_ref`、`planning_ref`、`evidence_refs` 原固定 SHA，確保與 PR #471 可追溯性一致 | 僅在**7 筆 `evidence_refs` 目標全數接回 `dev`**、且由使用者與母卡 owner/reviewer（Claude／Claude2）確認不影響 `external_gate` 口徑後，才另以「補充 `reconciled_dev_refs`（使用固定 merge SHA）」方式追加，**不直接覆蓋**原 `source_sha` 與 `20d55580` 歷史參照 |

---

## 6. ADR 草案（擬議編號 `ADR 0011`）

> **草案聲明**：以下內容嵌於本報告中供審閱，**尚未寫入 `docs/adr/`**，目前不具備生效 ADR 身分。待使用者核准接回範圍與獨立複核通過後，再隨接回 PR 正式入庫。

```markdown
# ADR 0011（草案）：PR #27 未合併規格之選擇性接回、版本身分與 ADR 重新編號取捨

- 狀態：草案（Draft），尚未寫入 `docs/adr/`，待使用者裁決與獨立複核
- 日期：2026-12-26
- 基線（Baseline）：
  - `origin/dev`：`de79d6ed`（PR #526）；比對與接續期間前進至 `2926671d`（PR #527–#529、#532–#535，未涉 PR #27 的 18 個變更檔、`specs/`、`CANONICAL_DOCUMENT_MAP.md`、`oss-inventory/README.md`、`.github/pull_request_template.md` 或任何 `docs/adr/` 檔案）
  - PR #27 merge-base：`06d487cb9944cb23a52bc35e0ec949a3c37529d0`（PR #22）
  - PR #27 draft head：`20d55580c830a55f6616b92825ba7850fe0ca8d8`（`origin/codex/oss-adoption-specification`）

## 背景與版本身分

PR #27 為唯一仍具參考價值之未合併舊 draft PR，包含 18 個變更檔。然而自 PR #22 以來，`dev` 已另行演進：
- PR #24（`a316b07d`）與 PR #283（`3ced2a1f`）已合併 `ADR 0006`、`oss-inventory/README.md` 與 CI gate。
- PR #279（`e6dbb6ef`）已建立 `docs/verification/oss/pr27-reuse.md` 校正 PR #27 第 17 章歷史進度。
- PR #284（`525f1ea4`）已將 `UCV-AT-001..012` 登錄於 `docs/verification/full-v1-traceability.json`。
- PR #336（`2d7dda5d`）已合併 `docs/adr/0007-canonical-inbound-conversation-projection.md`，與 PR #27 的 `docs/adr/0007-oss-reuse-boundaries.md` 直接撞號。

本決策嚴格區分四種版本身分：
1. `originals/` 原始匯入檔（SHA-256 校驗不變，本次與後續接回均不修改）。
2. `dev` 現行已合併之 canonical 設計與實作（ADR 0001–0007、清冊、契約、驗證證據）。
3. PR #27 未合併草稿（`20d55580`），含部分已過時之 2026-12-16／12-18 進度敘述與 PR #24 舊 SHA `ff117fff`。
4. 本案唯讀比對報告與本草案。

依 `AGENTS.md`，不得將研究報告、PR #27 歷史進度表或未驗證的外部候選敘述當成已匯入檔案、已核准依賴或已通過驗收，亦不得以同名新檔冒充歷史失落附件。

## 決策與取捨

1. **保留 `dev` 已合併 `ADR 0007` 不改號。** `0007-canonical-inbound-conversation-projection.md` 已被程式與已合併文件引用，維持原號。
2. **ADR 重新編號採方案 B：** `0008-drts-voice-and-ragflow-adoption.md` 與 `0009-unified-text-voice-conversation.md` 經 1010 個 refs 核查零外部衝突且與 `dev` 既有引用一致，予以沿用；撞號之 PR #27 `0007-oss-reuse-boundaries.md` 改編為 `0010-oss-reuse-boundaries.md`；本案決策編為 `0011`。統一對照規則：**`#27` 脈絡的 `0007`＝現 `0010`，`0008`／`0009` 不變**（既有檔案標註處置詳 §3.2.1）。不採方案 A（全數順移），以避免 `dev` 既有 `ADR 0008`/`0009` 裸號引用發生同號換題。
3. **採選擇性匯入與歷史快照加註，不直接合併或 cherry-pick PR #27。** 直接合併會覆蓋 `docs/adr/README.md`、`docs/project/current-decisions.md` 與 `15-oss-first-architecture.md` 之 `dev` 演進，並帶入過時 PR #24 狀態。第 17 章與 `oss-adoption-specification.md` 接回時須加顯著歷史快照聲明並指向現行校正入口（`pr27-reuse.md`、`FV1-REUSE-GATE.md`）。
4. **70／85 分門檻取代之生效前提與舊草稿號清整／引用消歧。** `20d55580:docs/adr/0007-oss-reuse-boundaries.md` L17 指向 PR 版第 15 章（L54–L66）的逐項證據要求，而現行 `dev` 第 15 章 L119 與 `ADR 0006` L47 仍明訂 70／85 分門檻。因此：
   - **未同步時保留原門檻、延後生效（路徑一）：** 若接回 PR 不修訂 `dev` 第 15 章與 `ADR 0006`，`ADR 0010` L17 必須標註「門檻取代條款暫緩生效」，保留 `dev` 第 15 章 L119 與 `ADR 0006` L47 原門檻（並維持清冊 L3 與 PR 範本的逐項證據填報要求）。
   - **即刻取代之強制生效前提（路徑二）：** 若要在接回 PR 合併時即刻廢止 70／85 分門檻，必須於同一 PR 同步完成四項必要修訂（不得列為可選）：（a）第 15 章增量修訂（保留原 §3／§10，補入逐項證據並於 L119 加註取代條款）；（b）`ADR 0006` L3／L47 加註明確取代條款（僅廢止總分門檻，保留盤點、TCO 與退出思路）；（c）`docs/architecture/oss-inventory/README.md` **L21–L25（L21、L23、L25）** 改指 `ADR 0010`，且 **L3**（不含舊草稿號，只涉門檻狀態）同步更新為已取代 `ADR 0006` L47 門檻；（d）`.github/pull_request_template.md` L23 改指 `ADR 0010`。
   - 無論路徑一或路徑二，接回 `ADR 0010` 的實作 PR 皆須一併完成 §3.2.1 所列四類舊草稿號清整與引用消歧，單靠清整清冊與 PR 範本不足以避免混用：（1）清冊 **L21–L25**（L3 只涉門檻狀態）與 `.github/pull_request_template.md` L23 改指 `ADR 0010`；（2）處置 `docs/verification/oss/FV1-REUSE-GATE.md` L11 因清冊 L23 改題所生之標題引用過時；（3）為 5 處未標 `#27`/SHA 的「`ADR 0007–0009`」引用（`scripts/ragflow_holdout.py` L4、`specs/full_v1/billing/thread_usage_cost.md` L5、`specs/full_v1/improvement/thread_cost_provenance.md` L5、`specs/full_v1/conversations/text-mapping.md` L78、`tests/db/full_v1_conversations/test_text_channels_pg.py` L1）加註對照，unblock 決策檔 `support/unblock/FV1-EXECUTION-TOOLS-DEV-3/...` L9 預設保留歷史原文；（4）10 處已帶 `#27`/SHA 引用保留歷史原文，透過 `ADR 0010` 檔首與本 ADR 統一對照規則消歧。
5. **綁定處理第 8 份伴隨檔。** `docs/collaboration/unified-conversation-implementation-tasks.md` 為第 18 章 L6/L257 相對連結及母卡 `task_spec_ref` 之直接目標，接回第 18 章時須同步接回（並加註不建立第二套任務板）或改寫連結，以維持 `validate_repository.py` 零斷鏈。
6. **補列索引但不製造雙索引漂移。** `docs/adr/README.md` 一併補回漏列之 `0006`；`docs/README.md` 維持單一主索引，`CANONICAL_DOCUMENT_MAP.md` 僅作最小化指標補充。
7. **母卡與 PR #27 之保守處置。** 在前置條件齊備且使用者裁決前，`VOICE-E2E-TRAVEL-01` 維持原固定 SHA `20d55580` 欄位不覆蓋；PR #27 與 `origin/codex/oss-adoption-specification` 保持不合併、不關閉、不刪除（若未來決定關閉，須先建立永久不可變歸檔 tag 確保 `20d55580` 可追溯）。

## 與基線之主要差異

| 面向 | PR #27 草稿（`20d55580`） | 本草案建議接回後之 `dev` |
| --- | --- | --- |
| OSS 重用邊界 ADR 與 70／85 門檻 | `ADR 0007`（與 `dev` 撞號），L17 依 PR 版第 15 章取消 70／85 門檻 | `ADR 0010`（檔首標明原 PR #27 `0007`）；**路徑一**保留 `dev` 原 70／85 門檻並延後 L17 取代條款生效，**路徑二**完成第 15 章與 `ADR 0006` 同步修訂後始生效 |
| `docs/adr/0007` 身分 | OSS 重用邊界 | 維持 `dev` 之 canonical inbound conversation projection |
| `docs/adr/0008`、`0009` | 僅存於 PR #27 分支 | 沿用原號進入 `dev`，與既有引用一致 |
| PR #24 狀態與 `ADR 0006` | 多處標為待合併（`ff117fff`），且未列於索引 | 註明已合併（`a316b07d`）並於 `docs/adr/README.md` 補列 `0006` |
| 第 17 章與規格驗證紀錄 | 內文呈現 2026-12-18 當時狀態 | 保留原文歷史身分，檔首明示快照聲明與現行校正入口 |
| `15-oss-first-architecture.md` 與 `ADR 0006` L47 | 全檔覆寫第 15 章（162 → 88 行），未動 `ADR 0006` | **路徑一**維持不覆寫並保留原 70／85 門檻；**路徑二**採增量修訂（保留原 §3／§10，補入逐項證據並於第 15 章 L119 與 `ADR 0006` L47 加註明確取代條款）作為門檻取代之強制生效前提 |
| `oss-inventory/README.md` L21–L25 與 `.github/pull_request_template.md` L23 | 尚未存在（`dev` 現仍稱舊草稿 `ADR 0007`） | 隨接回 PR 將舊草稿號改指 `ADR 0010` 並依所選路徑標明門檻狀態（本草案階段不實改） |

## 影響、相容與驗證

- 影響檔案：8 份匯入檔（含改號為 `0010` 之 ADR）、新增 `ADR 0011`、索引檔（`docs/adr/README.md`、`docs/architecture/travel-ai-operating-heart/README.md`、`docs/README.md`、`CANONICAL_DOCUMENT_MAP.md`）、舊草稿號清整與標題連動檔（`docs/architecture/oss-inventory/README.md` L21–L25 清整舊草稿號／L3 僅涉門檻狀態、`.github/pull_request_template.md` L23、`docs/verification/oss/FV1-REUSE-GATE.md` L11 標題連動）、5 處未標 `#27`/SHA 的舊 `ADR 0007–0009` 加註檔（`scripts/ragflow_holdout.py` L4、`specs/full_v1/billing/thread_usage_cost.md` L5、`specs/full_v1/improvement/thread_cost_provenance.md` L5、`specs/full_v1/conversations/text-mapping.md` L78、`tests/db/full_v1_conversations/test_text_channels_pg.py` L1），以及若採路徑二則必須同步增量修訂 `docs/architecture/travel-ai-operating-heart/15-oss-first-architecture.md` 與 `docs/adr/0006-full-v1-dependency-selection.md`。`support/unblock/FV1-EXECUTION-TOOLS-DEV-3/FV1-EXECUTION-TOOLS-DEV-3-UNBLOCK-PLANNING-DECISION.md` L9 與 §3.2.1（3）之 10 處已帶 `#27`/SHA 引用預設保留歷史原文。本草案目前尚未寫入 `docs/adr/`，未實改任何既有 canonical 檔。
- 不影響任何資料庫 migration、執行期服務、API、授權政策、外部供應商連接或 `originals/`。
- 接回 PR 驗收：通過 `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/full_v1_inventory.py`，並經獨立複核與 hosted CI 綠燈。
- 回復方式：本案為純文件接回，如需回退可直接 revert 接回 PR 合併提交，保留原始 PR #27 參考提交不受影響。
```

---

## 7. 交付品質與驗收證據表（依 `AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Codex 退修（`cf0835d18481b9abcfa849015f16c303f0601c81`）Finding ①：引證失準與全表行號重核 | `20d55580:docs/collaboration/backlog.md`（L256–L328，含 L258／L260／L262／L267／L277／L304／L306）、`20d55580:docs/architecture/travel-ai-operating-heart/15-oss-first-architecture.md`（L54–L66、L76–L80）、`dev` `15-oss-first-architecture.md`（L31–L61）、§5.1（L135+／L256+）及 PR #27 其餘變更檔；修改本檔 §1、§2（#1／#2／#10–#15／#17／#18）、§3.3、§4.1–§4.2、§5.1 | 舊候選 `cf0835d1` L47 誤引 `backlog.md` 空行 L268／L278／L305 並誤述 PR #24「待合併」，L85 誤將第 15 章 PR #24／ADR 0007 標為 L64–L68，另有增補段起行含空行 → `0fe0d466` 已修正上述引證；本次由 `Antigravity` 在 `0fe0d4664bb1c08cdc5d0938d2f742c5540acda1` 上逐檔重驗 18 份分類與引證，另修正殘留空行區間（`15-oss-first-architecture.md` `dev` §3 L31–L61，原 L62 為空行；§5.1 L135+ 與 L256+） | `git show 20d55580:<path> \| nl -ba` 與 Python 全表空行／引文斷言腳本 exit 0；本機 `git diff --check`、`validate_repository.py`、`check_secret_hygiene.py` exit 0（詳下方驗收列） | 純文件引證核對，不涉及程式執行或外部服務 |
| Codex 退修（`cf0835d18481b9abcfa849015f16c303f0601c81`）Finding ②：70／85 門檻取代前提與舊草稿號清整 | `20d55580:docs/adr/0007-oss-reuse-boundaries.md` L17、`dev` `15-oss-first-architecture.md` L119、`docs/adr/0006-full-v1-dependency-selection.md` L47、`docs/architecture/oss-inventory/README.md`（L21–L25 含舊草稿號；L3 只涉現行依據與門檻狀態）、`.github/pull_request_template.md` L23；修改本檔 §2.3（#15／#18）、§3.3、§4.1、§6 | 舊候選 `cf0835d1` L127／L152／L315／L319 提議接回 `ADR 0010` 時取代門檻卻把第 15 章列為可選，且未涵蓋清冊 L21–L25 與 PR 範本 L23 之舊草稿號 `ADR 0007` → 修正版於 §3.3 與 §6 明定路徑一（未同步第 15 章／`ADR 0006` 時保留原門檻並延後生效）與路徑二（將第 15 章增量修訂、`ADR 0006` L47 取代條款、清冊 L21–L25 與 PR 範本 L23 舊草稿號清整列為強制生效前提） | 靜態比對 `git show 20d55580:docs/adr/0007-oss-reuse-boundaries.md`、`HEAD:docs/adr/0006-full-v1-dependency-selection.md`、`HEAD:docs/architecture/oss-inventory/README.md`、`HEAD:.github/pull_request_template.md` exit 0；`git diff --name-status de79d6ed` 僅 `A docs/verification/pr-27-reconciliation/README.md` | 僅規劃接回方案與草案，未實改任何既有 canonical 文件 |
| Claude 退修（`fa750a889e26eed59b949cba763467bda45ee9df`）Finding ①（主要）：改號方案漏列舊號 `ADR 0007` 既有引用與標題連動 | `git grep -nE 'ADR[ -]?0007' HEAD -- . ':!docs/verification/pr-27-reconciliation'`（30 行）、`git grep -n '0007-oss-reuse-boundaries'`（另獲 `ragflow-holdout.md` L8）；修改本檔 §2.3 #15、§3.2（新增 §3.2.1）、§3.3（`ADR 0010` 檔首、舊草稿號清整段、執行順序第 2 步）、§6（決策 2、決策 4、影響檔案） | 舊候選 `fa750a88` L117 稱「只需修正」該檔，L165 與 §6 決策 4 稱僅清整清冊和 PR 範本即可避免混用，漏列 6 處未標 `#27`/SHA 的「`ADR 0007–0009`」引用、10 處已帶 `#27`/SHA 引用與 `FV1-REUSE-GATE.md` L11 標題連動 → 修正版於 §3.2.1 完整分四類列明處置，並於 `ADR 0010` 檔首與 `ADR 0011` 草案補齊「`#27` 脈絡的 `0007`＝現 `0010`，`0008`／`0009` 不變」 | 本機 `git grep` 與 Python 斷言核對全部 16 處舊 `0007` 引用、`FV1-REUSE-GATE.md` L11、`oss-inventory/README.md` L21／L23／L25、`pull_request_template.md` L23 均已列入且無殘留「只需修正」／「僅清整清冊」字樣，exit 0 | 純規劃文件，未實改上述既有檔案 |
| Claude 退修（`fa750a889e26eed59b949cba763467bda45ee9df`）Finding ②：誤將清冊 L3 列為含舊草稿號 `ADR 0007` | `docs/architecture/oss-inventory/README.md` L3（只寫 `ADR 0006` 與不複製 70／85 分數檢核）與 L21、L23、L25（舊草稿號 `ADR 0007`）；修改本檔 §2.3 #15、§3.2.1、§3.3（路徑二第 3 點、清整提醒、執行順序第 2 步）、§6（決策 4、影響檔案）、§7（Codex Finding ② 列） | 舊候選 `fa750a88` L82、162、165、171、339、352（及 L319）將 L3 與 L21–L25 混列為舊草稿號位置 → 修正版全數分開標記：L21–L25 清整舊草稿號，L3 只涉現行依據與門檻狀態 | 本機 `sed -n '3p;21p;23p;25p' docs/architecture/oss-inventory/README.md` 與 Python 逐行檢查本檔含 `oss-inventory` 且含 `L3` 之各行，exit 0 | 純文件引證修正 |
| Claude 退修（`fa750a889e26eed59b949cba763467bda45ee9df`）Finding ③（小項）：第 16 章 L37 與 L184 過時敘述未同步 | `20d55580:docs/architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md` L37、L184；`docs/verification/oss/pr27-reuse.md` L11–L14、L21；`619c5c913d844c8fac8f4ddf326ae34897e1f606`；修改本檔 §2.2 #5、§3.3 第 4 點 | 舊候選 `fa750a88` §3.3 第 4 點漏列 L37（仍將 #23、#25、#26 寫成候選）與 L184（仍稱 CI 呼叫與 PR 欄位已補入 PR #24，未同步 §3.3 第 7 點之撤回／PR #283 補齊註記）→ 修正版已於 §2.2 #5 與 §3.3 第 4 點補齊兩處過時敘述與合併／撤回／補齊依據 | 本機 `git show 20d55580:...16-oss-adoption-and-integration.md`（L37、L184）、`sed -n '11,14p;21,22p' docs/verification/oss/pr27-reuse.md`、`git show --oneline --no-patch 619c5c9` 皆 exit 0 | 未實改 PR #27 原檔 |
| PR #27 18 檔逐檔分類為已進入 `dev`、僅存於 #27、與 `dev` 衝突三類，附路徑與行號 | `git diff --name-status 06d487cb..20d55580`（18 檔）與 `origin/dev` 比對；見本文件 §2（類別一 2 檔＋類別二 12 檔＋類別三 4 檔＝18 檔） | 文件盤點（不適用舊版行為重現）→ 已逐檔列明 PR #27 與 `dev` 行號及對應後續 PR | `git diff --name-status` / `git diff --stat` / `git log` 比對 `06d487cb`、`20d55580`、`de79d6ed`、`2926671d`，以及 `gh pr view 27` 即時核對（`OPEN`、`isDraft: true`、`headRefOid: 20d55580c830a55f6616b92825ba7850fe0ca8d8`、25 commits、18 檔、`+1396/-156`），皆 exit 0；證據見本文件 §2 | 純靜態盤點與 Git／PR 元資料查證，不代表已執行接回 |
| 七份僅存於 #27 的文件有可執行接回方案，含 ADR 重編號對照表且確認新號不衝突 | 本文件 §3.1–§3.3；另揭露第 8 份必要伴隨檔 `unified-conversation-implementation-tasks.md` | 不適用 → `git ls-tree` 掃描 1010 個本機與遠端 refs，確認 `0008`/`0009`/`0010`/`0011` 零外部衝突 | Python 掃描 1010 個 refs 與 `ai-status.sh list --status` 全狀態活躍任務，exit 0；證據見本文件 §3.1–§3.2 | 本任務僅提出方案，實際接回須另開實作卡與 PR 並待使用者決策 |
| 索引補列方式涵蓋 `docs/adr/README.md`、architecture README 與 `CANONICAL_DOCUMENT_MAP.md` | 本文件 §4.1–§4.3（同時涵蓋 `CANONICAL_DOCUMENT_MAP.md` 委派主索引 `docs/README.md` 及補回漏列之 `ADR 0006`） | 不適用 → 提供可直接套用之 Markdown 區塊（置於程式碼區塊避免假斷鏈） | 逐檔讀取現行 [docs/adr/README.md](../../adr/README.md)、[architecture README](../../architecture/travel-ai-operating-heart/README.md)、[CANONICAL_DOCUMENT_MAP.md](../../../CANONICAL_DOCUMENT_MAP.md)、[docs/README.md](../../README.md) | 補列內容尚未寫入上述既有 canonical 檔（符合本任務界線） |
| 母卡 `task_spec_ref` 與 `evidence_refs` 兩種處置的影響與風險寫明，且未更動母卡欄位 | 本文件 §5.1–§5.2 | 不適用 → 已完整列出 `VOICE-E2E-TRAVEL-01` 全部相關欄位並對比固定 SHA 與改指 `dev`（浮動／固定 merge SHA）兩案 | `ai-status.sh show VOICE-E2E-TRAVEL-01` 唯讀核對（`last_update` 仍為 `2026-12-23T18:29:28Z`），未對母卡執行任何寫入命令 | 永久歸檔 tag（如 `archive/pr-27-20d55580`）尚未建立，列為後續選擇 |
| 附一份記錄版本身分與取捨的 ADR 草案，標明基線、版本與差異 | 本文件 §6（擬議 `ADR 0011` 完整草案） | 不適用 → 已明列基線、四類版本身分、決策取捨、70／85 門檻生效前提、`#27` 脈絡 `0007`＝`0010` 對照規則與 PR #27 差異表 | 依 `AGENTS.md` 與現行 ADR 格式靜態核對 | 草案僅嵌於本文件，尚未寫入 `docs/adr/` |
| 沒有合併、關閉或刪除 PR #27 與其分支，沒有改動既有 canonical 文件 | 本工作樹相對基線 `de79d6ed` 僅新增 `docs/verification/pr-27-reconciliation/README.md` | 不適用 → `git diff --name-status de79d6ed` 僅 `A docs/verification/pr-27-reconciliation/README.md` | `git status -sb`、`git diff --name-status de79d6ed`、`git rev-parse origin/codex/oss-adoption-specification`（仍為 `20d55580c830a55f6616b92825ba7850fe0ca8d8`） | 本次修正版 candidate SHA 綁定於提交／handoff，不自引用於檔內 |
| `python3 scripts/validate_repository.py` 通過 | [`scripts/validate_repository.py`](../../../scripts/validate_repository.py) | 舊候選 `cf0835d1`（1504 links）、`fa750a88`（1510 links）通過 → 本次修訂後於交接前重驗 exit 0 | 本機 Linux、Python 3：`git diff --check`、`python3 scripts/validate_repository.py`（`Local documentation links checked: 1512`、`Original files verified: 12`、`JavaScript scripts checked: 5`，exit 0）、`python3 scripts/check_secret_hygiene.py`（`secret hygiene passed`，exit 0）、`python3 scripts/full_v1_inventory.py`（exit 0）及 Python 全部引證斷言腳本 exit 0 | 不驗證資料庫、瀏覽器、後端、外部供應商或正式部署 |
| 由作者以外的人對同一 SHA 獨立複核且 CI 通過後合併 `dev` | 交接給現行指定 reviewer `Claude`（PR [#531](https://github.com/ajoe734/travel-ai-platform/pull/531)，base `dev`，分支 `antigravity2/doc-pr27-reconcile-20261226`） | 歷史紀錄：`cf0835d1`（同 SHA CI `success`）經 `Codex` 退修兩項 → `0fe0d466`／`fa750a88` 經 `Claude` 退修三項（本輪已逐項修正重驗）；本次保留全部既有提交歷史，快轉推送最新完整 SHA 至 PR #531 後交 `Claude` 複核 | 同版獨審及 GitHub bus 收錄 hosted CI 通過後才交整合器 | 實際推送與交接結果記錄於 machine truth `handoff`／`PR #531` |

# ADR 0007：以現有能力與證據落實 OSS 重用邊界

日期：2026-12-16。狀態：提出供審查；OSS 優先依使用者要求，個別候選仍須版本、用途及整合證據。本 ADR 不代表正式依賴已核准或部署。

## 背景

使用者要求完整第一版，同時要求盡可能使用合適 OSS，避免重造通用能力。原第 15 章雖標候選未核准，仍混入未確認的跨產業演化、十個自建核心與總分門檻，容易讓工程擴張為另一套通用平台。[目前決策](../project/current-decisions.md)與[完整系統](../architecture/travel-ai-operating-heart/12-first-release-complete-system.md)則要求保留原來源，採最小必要責任分工。

[PR #24 的 ADR 0006](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/adr/0006-full-v1-dependency-selection.md)及[清冊](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/architecture/oss-inventory/README.md)已有基線盤點與候選比較。本次接續該固定提交的成果，不另造一份相互競爭的依賴清冊。

## 決策

1. F01–F12 與既有 60 項業務情境維持。OSS 選型用來完成文字／語音客服、四面向經營改善與跨平台工作，不增加軟體工廠、IP 市場或跨產業演化依賴。
2. 先查 repository 已有能力、商家原系統及官方介面，再為實際缺口比較 OSS 與託管方式。必要業務邏輯沿既有契約延伸；自建通用引擎須以 ADR 說明替代不足及維護責任。
3. 保留 Case、Complaint、Work、Execution、Approval、外部結果與穩定操作 key 的語意。退款、Credit、計費及結算中的必要業務規則不因採用通用元件而刪除；替換需有呼叫者、資料、相容與復原證據。
4. 同一外部操作只由一個主責入口發起。耐久 runtime、模型框架、登入或政策元件不自行成為業務授權或交易完成的依據；UNKNOWN 仍先查核。
5. 本 ADR 合併後，ADR 0006 檢核引用的 70／85 分門檻由[第 15 章](../architecture/travel-ai-operating-heart/15-oss-first-architecture.md)的逐項證據要求取代。保留原盤點、成本假設與退出思路；未知不填通過，也不以分數補足授權或復原缺口。
6. 開發編排工具與產品 runtime 分開取證。未核實的跨專案 GCP、Pantheon 或其他能力不作強制前置。具體整合邊界與後續工作依[第 16 章](../architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md)。

## 影響與驗證

本次修訂文件，不新增 runtime、資料庫 migration 或正式供應商連接，也不刪既有程式與原始附件。Google 工具仍按完整文字規格設計業務介面，無須讓商家管理 OSS 或重建商品資料。

文件檢查應確認引用、需求與狀態一致；實際採用另附精確元件、授權、成本、測試及退出證據。設計覆蓋、模擬、資料庫、供應商測試與正式使用各自記錄，既有驗收不得因完成選型而改列通過。


## 追加決策（2026-12-18）：DRTS 語音與 RAGFlow

完整盤點見 [ADR 0008](0008-drts-voice-and-ragflow-adoption.md) 與 [17 跨專案重用／進度複核](../architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md)。

- Voice transport/runtime 優先重用 DRTS voice-media-worker／native voice／PBX／handoff／recording 架構與可抽取程式；Travel 只提供自己的 domain tool adapter。DRTS 的完整語音 E2E 尚有失敗與 ARI loopback 限制，不能宣稱已 production-ready。
- 店家知識檢索優先整合 RAGFlow；不自行開發完整 RAG pipeline。Travel 保留租戶、來源、渠道、用途、有效期與授權；RAGFlow 只回 evidence。
- 文字與原生語音使用同一 knowledge.search tool 與同一 LLM session；不另起第二個客服 Agent。

# 旅行平台專案 · Travel AI Platform

商家接單與營運助理：承接經營者交代的工作，使用商家既有客服、電話、預約、PMS、POS、CRM、金流與銷售渠道完成接單、售後、服務改善及發布；同一組授權能力可提供給旅客與合作渠道。

**目前設計方向：** 以旅遊業（先民宿／小型住宿）作為第一個垂直導入場景，建立逐步引導、日常自動化、人工接手與主動經營改善的 AI Operating Heart；後端採跨產業可重用的 Self-Evolving Business Control Plane。正式系統與第三方交易連接仍須依工程 backlog 分階段實作與驗收。

## 先讀這幾份

1. [目前有效基線](docs/project/current-decisions.md)：產品方向、版本關係與目前設計決策。
2. [AI Operating Heart 完整系統設計](docs/architecture/travel-ai-operating-heart/README.md)：產品分層、民宿逐步導入、日常營運、後端控制、治理、經濟、roadmap 與驗收。
3. [完整文件索引](docs/README.md)：原始 Word／PDF、全文、研究、SD、原型與歷史版。
4. [SA 與 SD 差異](docs/sd/sa-v1-gaps.md)：跨版本模型與仍待實作的部分。
5. [HerdR 開發交接](docs/collaboration/herdr-handoff.md)與[開發任務](docs/collaboration/backlog.md)：讀取順序、分工、依賴及驗收。
6. [AGENTS.md](AGENTS.md)：開發代理共同規則。

## 本次設計交付

| 內容 | 位置 | 狀態 |
|---|---|---|
| 旅遊業前端與通用自我商業演化後端 | [AI Operating Heart](docs/architecture/travel-ai-operating-heart/README.md) | v1.0 設計基準，待審查 |
| 民宿逐步導入程序 | [Guided Onboarding](docs/architecture/travel-ai-operating-heart/02-guided-onboarding.md) | 逐屏流程、分支、狀態及驗收已定義 |
| Operating Heart 與人工接手 | [Operating Experience](docs/architecture/travel-ai-operating-heart/03-operating-experience.md)、[Execution](docs/architecture/travel-ai-operating-heart/05-execution-and-human-control.md) | 設計規格，待實作 |
| Context、Evidence、Tool Learning、Economics、Product Evolution | [架構文件](docs/architecture/travel-ai-operating-heart/) | 設計規格，待審查與實作 |
| AOH-01～AOH-10 工程工作包 | [開發任務](docs/collaboration/backlog.md) | 規劃項目，尚未代表工程完成 |

## 既有規格與原型

原始產品規劃、SA、UX 2.0、UX 1.0 與 UX 2.1 均保留，見 [需求文件](docs/requirements/README.md)、[SA](docs/sa/README.md)、[UX](docs/ux/README.md)。原始 SA 的 API／事件需求與既有 SD 規則仍須逐項對齊；新增設計不覆蓋既有 Case、Complaint、Work、ExecutionTask、Approval。

本 repository 的文件或原型存在，不代表正式後端、PMS／OTA／電話／支付整合或生產部署已完成。每項工程交付須附實際測試證據，並區分 mock、sandbox 與 production。

## 檢視可操作原型

下載或 clone repository 後，在根目錄執行：

    python3 -m http.server 8000 --bind 127.0.0.1

開啟 http://127.0.0.1:8000/prototypes/merchant-assistant/ux-v2.1/。GitHub 的 HTML 檔案頁只顯示原始碼；這些原型沒有呼叫真實訂位、退款或發布服務。操作差異與限制見[原型檢查報告](docs/verification/prototype-audit.md)。

## 驗證文件與原型語法

    python3 scripts/validate_repository.py
    node tests/prototype-regression.cjs

使用 Python 3 標準函式庫檢查原檔大小／雜湊、文件連結與必要入口。系統有 Node.js 時，另檢查三版原型的 JavaScript 語法；第二個命令重跑 18 項 Node VM 原型流程檢查。GitHub Actions 執行相同檢查。

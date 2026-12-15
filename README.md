# 旅行平台專案 · Travel AI Platform

旅行社與旅遊商家的AI營運助理：讀取既有資料、理解店家與渠道差異，使用原系統完成文字／語音客服、經營改善及跨平台工作，並確認結果與追蹤後續。

**目前設計基線：完整第一版。** 同時涵蓋旅行社、住宿、交通、體驗、票券及旅遊服務。工程按依賴施工，全部必要流程均屬第一版；不重建商品規格、庫存或交易主檔，技術不限定RAG或Graph。

## 先讀

1. [目前有效基線](docs/project/current-decisions.md)
2. [第一版完整系統](docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md)
3. [完整UI／UX與互動](docs/architecture/travel-ai-operating-heart/13-full-v1-uiux.md)
4. [驗收與交付紀錄](docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)
5. [完整文件索引](docs/README.md)、[開發任務](docs/collaboration/backlog.md)、[AGENTS.md](AGENTS.md)

## 本次設計交付

產品規格包含完整12組功能與正常／例外工作；UI規格包含四主工作區及23個畫面／視圖；新原型示範導入、文字與語音、旅行社多供應商、經營、跨平台、來源差異與授權。

已修正先民宿再擴其他業態、金融操作一律逐筆批准及不必要固定導入級別。恢復ENG-01～ENG-12任務全文，原始規格與舊原型保持歷史身分。

## 開啟原型

在本機完整clone後，於repository根目錄執行：

    python3 -m http.server 8000 --bind 127.0.0.1

開啟 http://127.0.0.1:8000/prototypes/merchant-assistant/full-v1/ 。新原型為自包含HTML，可在下載後直接以瀏覽器開啟。舊UX2.1保留於 [ux-v2.1](prototypes/merchant-assistant/ux-v2.1/index.html)。GitHub檔案頁只顯示原始碼。

所有原型資料及外部操作均為模擬，未接正式電話、OTA、PMS或支付；詳細已驗證項目與限制見[交付紀錄](docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)。

## 檢查

    python3 scripts/validate_repository.py
    node tests/prototype-regression.cjs

原有檢查維持原檔校驗、文件連結與原型語法／模擬互動；不代表正式後端或供應商測試。任何新增檢查須如實報告實際環境與結果。

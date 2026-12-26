# 手機實測隔離連線方案比較

> [!CAUTION]
> **本文件僅提供方案比較與建議，不包含任何實際部署、啟動服務、開啟隧道、公開網址或產生費用。**
> 實際建置須在母卡 `VOICE-E2E-TRAVEL-01` 產生新候選（`NEW_MERGE_SHA`）、取得負責人明確授權後，才可在隔離主機執行。禁止在 orchestrator／worker VM 啟動產品伺服器、Docker Compose 或 Playwright。

## 為什麼工作台需要後端與同源連線

依現行原始碼：

1. [thread-workbench.html](../../../clients/full_v1/thread-workbench.html) 第 53 行使用同源 `fetch('/v1/...')` 呼叫 API，因此靜態頁面（`clients/full_v1/`）與 `/v1/*` 應用入口必須由**同一個 HTTPS（或本機受控 HTTP）來源**提供，避免跨域與憑證問題。
2. 後端入口為 [services/application/http.py](../../../services/application/http.py) 的 `Application` 搭配 PostgreSQL 16（migration `0001..0017`）。
3. [scripts/run_full_v1.py](../../../scripts/run_full_v1.py) 的 `serve` 目前僅監聽 `127.0.0.1:8080` 提供 `/v1/*`（並封鎖對外 socket 連線），而 CI 的 [api_server.py](../../../tests/full_v1_browser/api_server.py) 才會同時提供 `clients/full_v1/` 靜態檔與 `/v1/*`（僅供隔離測試主機使用）。
4. 實測時需在**隔離的拋棄式測試機**（絕非生產機或 orchestrator VM）啟動同源入口，並使用全新的拋棄式 PostgreSQL 16 與合成測試帳號，**絕不可連接正式資料庫或填入真實第三方憑證**。

---

## 四種連線方案總覽比較

| 方案 | 適用情境 | 預估費用（非報價） | 對外暴露範圍 | 裝置安裝／門檻 | 關閉與清理方式 | 建議定位 |
| --- | --- | --- | --- | --- | --- | --- |
| **A. Tailscale 私有網狀 VPN + `tailscale serve` HTTPS** | 遠端／跨網手機實測（iPhone／Android） | Tailscale Personal **$0／月**；用既有測試機額外 **$0**，或臨時 GCP `e2-medium` 4 小時約 **USD $0.15–$0.30** | **零公網入口**；僅限同一 tailnet 內經 ACL 授權的測試裝置 | 手機與測試機安裝 Tailscale App 並登入授權帳號 | `tailscale serve reset`、`tailscale logout`、後台撤除節點、停後端刪 DB／刪 VM | **首選建議** |
| **B. 獨立受控熱點／區網 + 本機反代（Caddy／mkcert）** | 測試者與測試機在同一場地且不想裝 VPN | **$0**（使用既有筆電與手機熱點） | **僅限同一私有熱點／區網**（嚴禁共用公共 Wi-Fi） | 需在手機暫裝測試用自簽根憑證（CA）以啟用 HTTPS | 停後端與反代、刪拋棄式 DB、**移除手機測試 CA**、關閉熱點 | 同場地零帳號備選 |
| **C. Cloudflare Tunnel + Cloudflare Access** | 跨網遠端且手機不方便裝 VPN App | Zero Trust Free（≤50 人）**$0／月**；需自有網域約 **USD $10–$15／年** | **有公開網域名稱**，但在 Cloudflare 邊緣強制 Email OTP Access 驗證；流量經過第三方邊緣 | 需已有 Cloudflare 託管網域；手機不需裝 App | 停 `cloudflared`、刪 Tunnel 與 DNS 紀錄、撤 Access Policy、停後端刪 DB | 僅在無法用方案 A 時考慮 |
| **D. GCP 暫時隔離 VM／Cloud Run + HTTPS LB + IAP** | 後續完整雲端整合、需同時接 RAGFlow／Webhook | 估算約 **USD $20–$35／月**（單日開拆約 **USD $1–$3**，含轉送規則費；非正式報價） | 公開 LB IP 受 Google IAP 帳號白名單限制，後端無公網 IP | 需雲端專案 IAM 授權、核准與計費帳戶 | 刪除 Forwarding Rule／LB／IAP／VM／DB 或整專案拆除並確認公網 IP 釋放 | 留待正式整合階段再另議 |

> [!NOTE]
> 上列雲端費用均為一般公開費率級距的**估算參考，不是正式報價**，實際帳單依區域、時長與流量而定。本卡未啟用任何付費資源。

---

## 各方案細節

### 方案 A（建議首選）：Tailscale 私有網狀 VPN + `tailscale serve`

- **做法**：
  1. 在隔離測試機（開發者本機／獨立測試筆電，或經核准的臨時雲端 VM）部署 `NEW_MERGE_SHA` 的同源工作台後端與拋棄式 PostgreSQL 16，後端**只綁定 `127.0.0.1`**。
  2. 透過 Tailscale 將測試機與實測手機加入同一個隔離 tailnet，設定最小權限 ACL（僅允許「測試手機」連線「測試機」的 `443` 埠，禁止連其他主機）。
  3. 使用 `tailscale serve` 將 `https://<node>.<tailnet>.ts.net` 反向代理至 `127.0.0.1:<port>`，自動取得有效 HTTPS 憑證，手機不需安裝自簽 CA，也支援 iOS Safari／Android Chrome 正常運作。
- **費用**：Tailscale Personal 免費方案 $0／月（最多 3 位使用者、100 台裝置）；使用既有測試機無額外費用。若另開臨時雲端 VM 實測 4 小時，估計約 USD $0.15–$0.30（視機型與區域）。
- **對外暴露範圍**：
  - **無公網 IP 暴露**、無公開 DNS、外部網路與搜尋引擎完全無法探測或連入。
  - 唯一可達入口是同一 tailnet 內且通過 ACL 的已授權手機。
- **關閉方式與驗證**：
  1. 執行 `tailscale serve reset` 關閉代理。
  2. 停止工作台後端與拋棄式 PostgreSQL，刪除測試資料庫與暫存檔。
  3. 執行 `tailscale logout` 並於管理後台移除該臨時測試節點（若用臨時 VM 則一併刪除 VM）。
  4. 由手機重新開啟原測試網址，確認無法連線並截圖留存關閉證據。

### 方案 B（同場地備選）：獨立受控熱點／區網 + Caddy／mkcert

- **做法**：
  1. 由測試機與手機連上**同一個獨立私人熱點或受控區網**（例如手機個人熱點或獨立測試路由器；禁止使用公司共用辦公網路或咖啡廳 Wi-Fi）。
  2. 後端只綁定 `127.0.0.1`，由本機反向代理（如 Caddy 或 `mkcert` 憑證）監聽該私有區網介面提供 HTTPS。
- **費用**：$0（完全免費，不需任何雲端帳號或網域）。
- **對外暴露範圍**：僅限該私有區網；但需在手機暫時信任測試 CA 憑證，若測後忘記移除會有本機憑證信任風險。
- **關閉方式與驗證**：
  1. 停止後端與反向代理，刪除拋棄式 PostgreSQL 與暫存金鑰。
  2. **從手機設定中明確移除／取消信任該測試 CA 憑證**（並刪除本地 CA 私鑰）。
  3. 關閉測試熱點，確認手機重新連線一般網路後無法存取該位址。

### 方案 C：Cloudflare Tunnel（`cloudflared`）+ Cloudflare Access

- **做法**：在隔離測試機執行 `cloudflared` 建立具名 Tunnel 指向 `127.0.0.1:<port>`，並在 Cloudflare Access 綁定嚴格 Email OTP 策略（僅允許測試者單一 Email 通過），**嚴禁使用無驗證的 Quick Tunnel（`trycloudflare.com`）**。
- **費用**：Cloudflare Zero Trust Free 方案 $0／月，但需持有一個託管在 Cloudflare 的網域（約 USD $10–$15／年）。
- **對外暴露範圍**：會建立公開解析的網域名稱，所有連線必須通過第三方（Cloudflare）邊緣代理與 Access 身分驗證；比方案 A 多一層公網暴露面與第三方相依。
- **關閉方式與驗證**：
  1. 停止並移除 `cloudflared` 程序。
  2. 於 Cloudflare 控制台刪除 Tunnel、DNS CNAME 紀錄與 Access Application／Policy。
  3. 停止後端並刪除拋棄式資料庫。
  4. 從外部確認原網域已回傳 `NXDOMAIN` 或 `530` 且無法進入任何頁面。

### 方案 D：GCP 暫時隔離 VM／Cloud Run + HTTPS LB + IAP

- **做法**：對齊專案既有 [gcp-topology.json](../../../deploy/ragflow/gcp-topology.json) 的私有網段設計，建立臨時隔離環境，後端無公網 IP，前方掛載 HTTPS Load Balancer 與 Google Identity-Aware Proxy（IAP）白名單。
- **費用**：估算約 USD $20–$35／月（即使僅開數天，LB 轉送規則與靜態 IP 仍計費，單日開拆估計約 USD $1–$3；非正式報價）。
- **對外暴露範圍**：具有公開 LB IP，但所有 HTTP 請求於 Google 邊緣由 IAP 驗證指定測試帳號 IAM 權限。
- **關閉方式與驗證**：刪除 Forwarding Rule、Load Balancer、IAP 設定、VM／Cloud Run 與拋棄式 DB（最佳實踐為整顆臨時 GCP 專案排空刪除），並確認公網 IP 已釋放。

---

## 明確禁止事項

以下做法因暴露面過大或違反專案安全邊界，**一律禁止**：

1. **無身分驗證的裸公網隧道**（例如無保護的 `ngrok`、無認證的 `cloudflared --url` Quick Tunnel `trycloudflare.com`）。
2. **直接將防火牆打開 `0.0.0.0:8080`**（HTTP 明文傳輸且無認證防護）。
3. **在 orchestrator／worker VM 啟動工作台後端、Docker Compose 或 Playwright**。
4. **連接正式環境資料庫、真實旅客名單、正式金流或第三方供應商生產憑證**。
5. **未經人員核准即產生雲端付費或長期保留公開網址**。

---

## 建議結論

1. **本次 `V1-AT-047` 與 `V1-AT-060` 手機實測建議採用方案 A（Tailscale 私有網狀 VPN + `tailscale serve` HTTPS）**：免費、零公網暴露、免裝自簽 CA、ACL 可精確鎖定單一測試手機，且關閉與驗證步驟單純可稽核。
2. 若測試者與測試機身處同一現場且不願安裝 VPN App，改採**方案 B（獨立熱點 + Caddy／mkcert）**，並務必於測後移除手機上的測試 CA。
3. 待未來進入完整雲端整合、真實渠道 Webhook 或 RAGFlow 實機階段（參考 [gcp-topology.json](../../../deploy/ragflow/gcp-topology.json)），再另行提出預算與授權申請評估**方案 D**。

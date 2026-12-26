# 手機實測隔離連線方案比較

> [!CAUTION]
> **目前狀態：不可執行（兩項前置工程缺口尚未補齊）。**
> 依現行原始碼直接對手機開放工作台，手機瀏覽器**無法登入，必停在「登入逾時」（HTTP 401）**，且目前**沒有可直接給手機使用的同源工作台執行入口**。下方「現行原始碼依據與兩項尚未補齊的前置缺口」所列缺口未補齊並對準 `NEW_MERGE_SHA` 之前，**禁止啟動手機實測**。
>
> **本文件僅提供方案比較與建議，不包含任何實際部署、啟動服務、開啟隧道、公開網址或產生費用。**
> 實際建置須在母卡 `VOICE-E2E-TRAVEL-01` 產生新候選（`NEW_MERGE_SHA`）、補齊下列前置缺口並取得負責人明確授權後，才可在隔離測試主機執行。禁止在 orchestrator／worker VM 啟動產品伺服器、Docker Compose 或 Playwright。

## 現行原始碼依據與兩項尚未補齊的前置缺口

依現行原始碼，工作台頁面 [thread-workbench.html](../../../clients/full_v1/thread-workbench.html) 第 53 行以同源 `fetch(path, options)` 呼叫 `/v1/*`，因此靜態頁面與 `/v1/*` 必須位於**同一來源**；後端入口為 [services/application/http.py](../../../services/application/http.py) 的 `Application` 搭配 PostgreSQL 16（migration `0001..0017`）。

在實際讓實體手機連上並操作之前，存在以下**兩項尚未補齊的前置缺口**（均不得略過）：

### 缺口 1：尚無可直接給手機使用的同源工作台執行入口

- **原始碼依據**：
  - [scripts/run_full_v1.py](../../../scripts/run_full_v1.py) 的 `serve` 呼叫 [services/application/__main__.py](../../../services/application/__main__.py) 的 `create_dev_application()`，目前只監聽 `127.0.0.1:8080` 提供部分 `/v1/*` 端點，**沒有配置 `threads`（`ThreadRuntime`）**，也**沒有掛載 `clients/full_v1/` 靜態檔案**，並封鎖對外 socket 連線。
  - CI 的 [api_server.py](../../../tests/full_v1_browser/api_server.py) 雖同時提供 `clients/full_v1/` 與正式 `Application`＋`ThreadRuntime`，但它是**由 Playwright 測試程序以 `stdin` JSON 指令驅動**，且每次啟動綁定隨機埠（`127.0.0.1:0`），無法直接作為給手機使用的常駐測試服務。
- **由誰補齊**：平台後端／測試環境工程負責人，於母卡新候選（`NEW_MERGE_SHA`）或另行核准的前置工程任務中補齊。
- **建議做法**：在隔離測試機提供專用的同源啟動入口，固定綁定 `127.0.0.1:<固定埠>`，同時提供 `clients/full_v1/` 靜態檔案與掛載 `ThreadRuntime` 的正式 `Application`＋全新拋棄式 PostgreSQL 16；並附上兩筆獨立測試 Thread（`THREAD_MOBILE_ID`、`THREAD_KEYBOARD_ID`，兩筆租約 `expires_at` 均須涵蓋整段實測時間——到期後 `lease_active=false` 不能接手、回覆或交還）的建立／重置命令與 PBX 轉接結果送入方式（禁止連接正式資料庫或填入真實第三方憑證）。

### 缺口 2：手機瀏覽器無法自行注入 `Authorization: Bearer` 標頭，登入必停在「登入逾時」

- **原始碼依據**：
  - [thread-workbench.html](../../../clients/full_v1/thread-workbench.html) 第 53 行的 `fetch(path, options)` **不帶任何認證憑證**。
  - [services/application/http.py](../../../services/application/http.py) 的 `StaticSessionResolver.resolve()` **只接受 `Authorization: Bearer <token>` 標頭**（未帶標頭一律回傳 `None` → HTTP `401`）。
  - CI 的瀏覽器測試能登入，是因為 [api.spec.mjs](../../../tests/full_v1_browser/api.spec.mjs) 第 66 行由 Playwright 的 `extraHTTPHeaders` 在瀏覽器 context 層級注入 `Authorization: Bearer <token>`。
  - `SRC-01`（同檔第 175–180 行）已直接斷言：未注入標頭時呼叫登入會收到 `401 application/problem+json`，畫面顯示**「登入逾時」**。
  - 一般實體手機瀏覽器（iOS Safari、Android Chrome）無法自行設定固定 `Authorization` 請求標頭。
- **由誰補齊**：測試環境建置負責人／部署認證邊界負責人。
- **建議做法**：僅限**隔離測試機**的本機反向代理（與 `tailscale serve` 或 Caddy／Ingress 串接，對後端只連 `127.0.0.1`），僅對 `/v1/*` 路徑注入單一合成測試帳號的 `Authorization: Bearer <合成測試 token>` 標頭（或由平台先完成正式部署端登入／Session Cookie 邊界）。**嚴禁**將 token 寫死在 `clients/full_v1/` 前端程式碼內或提交到 repository。

> [!WARNING]
> **注入合成登入後的信任邊界（必讀）**
> 一旦採用反向代理在 `/v1/*` 自動注入 `Authorization: Bearer`，**任何能連到該測試網址的裝置或請求都不需要再輸入密碼，等同已經以該合成測試帳號登入（持有 `workbench:write` 等操作權限）**。工作台畫面上的「使用者」輸入欄位只是介面流程，**不是認證防線**。因此各方案的「網路與身分存取邊界」就是唯一防線，下方四方案的暴露範圍與第二裝置連入方式已據此寫明。

---

## 四種連線方案總覽比較（含合成登入注入後的暴露邊界與第二裝置）

| 方案 | 適用情境 | 預估費用（非報價） | 注入合成登入後的對外暴露範圍 | 裝置安裝／門檻 | 關閉與清理方式 | 建議定位 |
| --- | --- | --- | --- | --- | --- | --- |
| **A. Tailscale 私有網狀 VPN + `tailscale serve` HTTPS** | 遠端／跨網手機實測（iPhone／Android）＋第二部分鍵盤／縮放實測 | Tailscale Personal **$0／月**；用既有測試機額外 **$0**，或臨時 GCP `e2-medium` 4 小時約 **USD $0.15–$0.30** | **零公網入口**；但 tailnet 內**凡 ACL 放行可達該節點 `443` 埠者皆等同已登入**。ACL 必須鎖定「指定測試手機節點」（若第二部分採選項 A2 使用另台桌機／筆電，則僅多加該單一指定第二裝置節點；選項 A1 於測試機本機執行則不需加節點） | 測試機、手機（及採選項 A2 時的第二裝置）安裝 Tailscale App 並登入授權帳號 | `tailscale serve reset`、撤除第二裝置與手機 ACL／節點、`tailscale logout`、停後端與反代、刪 DB／刪 VM，雙端確認無法連線 | **首選建議** |
| **B. 獨立受控熱點／區網 + 本機反代（Caddy／mkcert）** | 測試者與測試機在同一場地且不想裝 VPN | **$0**（使用既有筆電與手機熱點） | 不經公網；但**同一熱點／區網內凡連上該位址者（含手機與選項 B2 之第二台桌機／筆電）皆等同已登入**。僅限測試者獨享私密熱點（嚴禁共用辦公室或公共 Wi-Fi） | 手機（及採選項 B2 時的第二裝置）皆須暫裝測試用自簽根憑證（CA）以啟用 HTTPS；本機反代兼負 `/v1/*` 標頭注入 | 停後端與反代、刪拋棄式 DB、**從手機與所有曾安裝測試 CA 的第二裝置逐一移除測試 CA**、關閉熱點，雙端確認無法連線 | 同場地零帳號備選 |
| **C. Cloudflare Tunnel + Cloudflare Access** | 跨網遠端且裝置不方便裝 VPN App | Zero Trust Free（≤50 人）**$0／月**；需自有網域約 **USD $10–$15／年** | **有公開解析網域名稱且經第三方邊緣**；**凡通過 Access 策略（或策略設定過寬被放行）者皆等同已登入**。須鎖定測試者單一 Email OTP 且無免驗繞過路徑（同帳號涵蓋手機與第二裝置，或於測試機本機執行） | 需已有 Cloudflare 託管網域；手機與第二裝置不需裝 App | 停 `cloudflared`、刪 Tunnel 與 DNS 紀錄、撤 Access Policy、停後端與反代、刪 DB，雙端確認無法連線 | 僅在無法用方案 A 時考慮 |
| **D. GCP 暫時隔離 VM／Cloud Run + HTTPS LB + IAP** | 後續完整雲端整合、需同時接 RAGFlow／Webhook | 估算約 **USD $20–$35／月**（單日開拆約 **USD $1–$3**，含轉送規則費；非正式報價） | **有公開 LB IP**；**凡在 Google IAP IAM 白名單內連入者皆等同已登入**。IAM 僅得授權測試者單一帳號（同帳號涵蓋手機與第二裝置），不得授權整個群組或 `allAuthenticatedUsers` | 需雲端專案 IAM 授權、核准與計費帳戶 | 刪除 Forwarding Rule／LB／IAP／VM／DB 或整專案拆除並確認公網 IP 釋放，雙端確認無法連線 | 留待正式整合階段再另議 |

> [!NOTE]
> 上列雲端費用均為一般公開費率級距的**估算參考，不是正式報價**，實際帳單依區域、時長與流量而定。本卡未啟用任何付費資源。

---

## 各方案細節

### 方案 A（建議首選）：Tailscale 私有網狀 VPN + `tailscale serve`

- **做法**：
  1. 在隔離測試機（開發者本機／獨立測試筆電，或經核准的臨時雲端 VM）補齊前置缺口 1 與缺口 2，啟動 `NEW_MERGE_SHA` 的同源工作台後端與拋棄式 PostgreSQL 16，後端與注入標頭的本機反向代理**皆只綁定 `127.0.0.1`**。
  2. 透過 Tailscale 將測試機與實測手機加入同一個隔離 tailnet，設定最小權限 ACL（預設僅允許「指定測試手機節點」連線「測試機」的 `443` 埠，禁止連其他裝置或埠）。
  3. 使用 `tailscale serve` 將 `https://<node>.<tailnet>.ts.net` 反向代理至本機反代（由本機反代對 `/v1/*` 注入合成測試帳號的 `Authorization: Bearer` 標頭後再轉交後端），自動取得有效 HTTPS 憑證，手機不需安裝自簽 CA，也支援 iOS Safari／Android Chrome 正常運作。
- **第二裝置如何連入（執行第二部分 B01–B41）**：
  - **選項 A1（測試機本機操作，推薦）**：若測試機本身是具螢幕、瀏覽器與實體鍵盤的測試筆電，第二部分直接於該測試機本機瀏覽器開啟 `http://127.0.0.1:<本機反代埠>`（或該機本機 HTTPS 位址），**無須放寬 tailnet ACL**（ACL 仍只放行單一指定測試手機節點）。
  - **選項 A2（加入第二個指定節點）**：若測試機為無頭 VM 或須由另一台桌機／筆電操作第二部分，則在第二裝置安裝 Tailscale 並加入同一隔離 tailnet，將 ACL 明確限制為**僅放行「指定測試手機節點」與「指定第二測試裝置節點」兩台**連線「測試機」的 `443` 埠（仍禁止放行整個 tailnet 或 `autogroup:member`）。
- **費用**：Tailscale Personal 免費方案 $0／月（最多 3 位使用者、100 台裝置）；使用既有測試機無額外費用。若另開臨時雲端 VM 實測 4 小時，估計約 USD $0.15–$0.30（視機型與區域）。
- **注入合成登入後的暴露範圍**：
  - **無公網 IP 暴露**、無公開 DNS、外部網路與搜尋引擎完全無法探測或連入。
  - **關鍵風險**：因 `/v1/*` 已由反向代理注入合成登入，**tailnet 內凡 ACL 放行可達該節點 `443` 埠的任何裝置與程序皆等同已登入**（選項 A1 為測試機本機與單一指定測試手機；選項 A2 為單一指定測試手機與單一指定第二測試裝置，均持有 `workbench:write`）。不得將 ACL 開給整個 tailnet 或 `autogroup:member`。
- **關閉方式與驗證**：
  1. 執行 `tailscale serve reset` 關閉代理。
  2. 停止本機反代（含清除合成 token 環境變數）、停止工作台後端與拋棄式 PostgreSQL，刪除測試資料庫與暫存檔。
  3. 撤回手機（及選項 A2 之第二裝置）的 ACL 放行規則，執行 `tailscale logout` 並於管理後台移除臨時測試節點（若採選項 A2 一併登出／移除第二裝置節點；若用臨時 VM 則一併刪除 VM）。
  4. **由手機（及選項 A2 之第二裝置）重新開啟原測試網址**，確認兩端皆無法連線並截圖留存關閉證據。

### 方案 B（同場地備選）：獨立受控熱點／區網 + Caddy／mkcert

- **做法**：
  1. 由測試機與手機連上**同一個獨立私人熱點或受控區網**（例如手機個人熱點或獨立測試路由器；**嚴禁**使用公司共用辦公網路、宿舍區網或咖啡廳 Wi-Fi）。
  2. 後端只綁定 `127.0.0.1`，由本機反向代理（如 Caddy 搭配 `mkcert` 憑證）監聽該私有區網介面提供 HTTPS，並僅對 `/v1/*` 注入合成測試帳號的 `Authorization: Bearer` 標頭。
- **第二裝置如何連入（執行第二部分 B01–B41）**：
  - **選項 B1（測試機本機操作）**：第二部分直接於測試機本機瀏覽器執行，僅測試手機須暫裝測試 CA。
  - **選項 B2（第二台桌機／筆電連入同一獨享私密熱點）**：將第二台測試桌機／筆電一併連入**同一個獨享私密熱點／受控區網**，並在**第二台裝置一併暫時安裝並信任同一個測試 CA 憑證**，以 HTTPS 存取工作台。
- **費用**：$0（完全免費，不需任何雲端帳號或網域）。
- **注入合成登入後的暴露範圍**：
  - 不經公網；但**同一熱點或區網內任何連上該位址的裝置皆等同已登入**（選項 B1 涵蓋測試機本機與手機；選項 B2 涵蓋測試機、手機與第二台桌機／筆電，均不需密碼即持有合成帳號操作權限）。
  - 凡暫時信任測試 CA 憑證的裝置（手機及選項 B2 之第二裝置），若測後忘記移除皆會有本機憑證信任風險。
- **關閉方式與驗證**：
  1. 停止後端與反向代理（清除合成 token），刪除拋棄式 PostgreSQL 與暫存金鑰。
  2. **從手機以及所有曾安裝測試 CA 的第二裝置（選項 B2）的系統／瀏覽器憑證存放區中，逐一明確移除／取消信任該測試 CA 憑證**（並刪除測試機本地 CA 私鑰）。
  3. 關閉測試熱點，確認手機與第二裝置重新連線一般網路後均無法存取該位址。

### 方案 C：Cloudflare Tunnel（`cloudflared`）+ Cloudflare Access

- **做法**：在隔離測試機執行 `cloudflared` 建立具名 Tunnel 指向 `127.0.0.1:<本機反代埠>`（由本機反代對 `/v1/*` 注入合成 `Authorization: Bearer`），並在 Cloudflare Access 綁定嚴格 Email OTP 策略（**僅允許測試者單一 Email 通過**，不得存在任何 Bypass 規則或免驗路徑），**嚴禁使用無驗證的 Quick Tunnel（`trycloudflare.com`）**。
- **第二裝置如何連入（執行第二部分 B01–B41）**：可直接於測試機本機瀏覽器操作，或由第二台桌機／筆電開啟同一網址並以同一指定測試者 Email 完成 Access OTP 驗證（不需額外安裝 VPN App 或測試 CA）。
- **費用**：Cloudflare Zero Trust Free 方案 $0／月，但需持有一個託管在 Cloudflare 的網域（約 USD $10–$15／年）。
- **注入合成登入後的暴露範圍**：
  - 會建立公開解析的網域名稱，所有連線必須經過第三方（Cloudflare）邊緣代理。
  - **關鍵風險**：因後端已注入合成登入，**任何通過 Cloudflare Access 策略（或因策略誤設／繞過路徑被放行）的請求皆等同已登入**；若誤設為 Bypass 或整個網域允許，等於將可寫入的工作台直接公開於網際網路。
- **關閉方式與驗證**：
  1. 停止並移除 `cloudflared` 程序與本機反代。
  2. 於 Cloudflare 控制台刪除 Tunnel、DNS CNAME 紀錄與 Access Application／Policy。
  3. 停止後端並刪除拋棄式資料庫。
  4. 從手機與第二裝置（或外部網路）確認原網域已回傳 `NXDOMAIN` 或 `530` 且無法進入任何頁面。

### 方案 D：GCP 暫時隔離 VM／Cloud Run + HTTPS LB + IAP

- **做法**：對齊專案既有 [gcp-topology.json](../../../deploy/ragflow/gcp-topology.json) 的私有網段設計，建立臨時隔離環境，後端無公網 IP，由本機反代對 `/v1/*` 注入合成 `Authorization: Bearer`，前方掛載 HTTPS Load Balancer 與 Google Identity-Aware Proxy（IAP）白名單。
- **第二裝置如何連入（執行第二部分 B01–B41）**：於第二台桌機／筆電開啟同一網址並以 IAP 白名單內同一單一測試者帳號登入（或經測試機本機操作）。
- **費用**：估算約 USD $20–$35／月（即使僅開數天，LB 轉送規則與靜態 IP 仍計費，單日開拆估計約 USD $1–$3；非正式報價）。
- **注入合成登入後的暴露範圍**：
  - 具有公開 LB IP；**凡在 Google IAP IAM 白名單內連入者皆等同已登入**。
  - IAM 必須僅授權測試者單一帳號（禁止授權整個 Google Group、`domain:` 或 `allAuthenticatedUsers`），並確認沒有任何不經 IAP 的旁路。
- **關閉方式與驗證**：刪除 Forwarding Rule、Load Balancer、IAP 設定、VM／Cloud Run 與拋棄式 DB（最佳實踐為整顆臨時 GCP 專案排空刪除），並由手機與第二裝置確認公網 IP 已釋放且無法連入。

---

## 明確禁止事項

以下做法因暴露面過大或違反專案安全邊界，**一律禁止**：

1. **無身分驗證的裸公網隧道**（例如無保護的 `ngrok`、無認證的 `cloudflared --url` Quick Tunnel `trycloudflare.com`）；在注入合成登入的情況下，這等同直接對全網開放已登入的操作工作台。
2. **直接將防火牆打開 `0.0.0.0:8080`**（HTTP 明文傳輸且無認證防護）。
3. **在 `clients/full_v1/` 前端程式碼寫死 token 或提交憑證到 repo**。
4. **在 orchestrator／worker VM 啟動工作台後端、Docker Compose 或 Playwright**。
5. **連接正式環境資料庫、真實旅客名單、正式金流或第三方供應商生產憑證**。
6. **未經人員核准即產生雲端付費或長期保留公開網址**。

---

## 建議結論

1. **在前置缺口 1 與缺口 2 補齊之前，四種方案皆不可執行手機實測。**
2. 前置補齊後，**本次 `V1-AT-047` 與 `V1-AT-060` 手機實測建議採用方案 A（Tailscale 私有網狀 VPN + `tailscale serve` HTTPS + 本機反代注入合成登入）**：免費、零公網暴露、免裝自簽 CA、ACL 可精確鎖定指定測試手機節點（第二部分採選項 A1 於測試機本機執行，或採選項 A2 僅多加單一指定第二測試裝置節點），且關閉與雙端驗證步驟單純可稽核。
3. 若測試者與測試機身處同一現場且不願安裝 VPN App，改採**方案 B（獨享私密熱點 + Caddy／mkcert）**；採選項 B2 讓第二裝置連入時，測後務必**從手機與所有曾安裝測試 CA 的第二裝置逐一移除測試 CA**。
4. 待未來進入完整雲端整合、真實渠道 Webhook 或 RAGFlow 實機階段（參考 [gcp-topology.json](../../../deploy/ragflow/gcp-topology.json)），再另行提出預算與授權申請評估**方案 D**。

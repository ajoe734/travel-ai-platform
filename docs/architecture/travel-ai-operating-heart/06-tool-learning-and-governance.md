# 06｜工具能力、執行權限與維護

第一版需要可靠連接與維護，並不要求建立通用自我開發平台。下文的自動程式生成相關敘述僅為先前延伸選項，不構成Full V1依賴；產品要求以[完整系統](12-first-release-complete-system.md)為準。

## 1. 每個 Agent 是受控執行主體

經營者不需要在前端管理一堆 Agent，但後端實際執行主體須可辨認並有受限權限；不要求為每項業務新建Agent。可按現有服務主體保存必要欄位：agent_id、tenant_id、capability_id、owner_id、allowed_tools、allowed_operations、data_scopes、budget、rate_limit、transaction_limit、approval_policy_ref、credential_ref、version、status、kill_switch、created_at、expires_at、last_reviewed_at。

Agent identity 不等於人類登入帳號；不得共用 owner 的全權憑證。

## 2. Tool Registry

每個 Tool/Connector 記錄唯一 ID、供應商、官方／第三方／OSS／AI-generated 來源、capability description、input/output schema、side effects、read/write operations、auth method、scopes、credential binding、version、compatibility、health、rate limits、cost model、data classification、license、test suite、known limitations 與 fallback。

## 3. Tool Learning Lifecycle

DISCOVERED → SOURCE_VERIFIED → UNDERSTOOD → SANDBOXED → TESTED → APPROVED → ACTIVE → MONITORED → UPDATE_AVAILABLE → SHADOW_TEST → ROLLED_OUT。
異常狀態：DEGRADED、SUSPENDED、REVOKED、RETIRED。

發現：官方 API 文件、MCP metadata、OpenAPI schema、版本公告、商家現有系統及已授權 browser environment。OSS／第三方工具需來源、license、維護狀態檢查。不自動安裝不可信工具或執行外部指令。

理解：LLM 可讀官方文件、schema、UI、範例及限制，產生候選 capability mapping；每個 mapping 標示 source、版本及未知項。

測試：schema validation、sandbox credentials、read-only tests、permission boundary tests、regression tests、idempotency tests、prompt injection／malicious content tests、cost and latency measurement、failure injection。

新工具上線前依副作用及驗證需求選擇測試方式；不要求每個商家重走固定唯讀／草稿序列。已有驗證、能力與有效授權即可按政策執行。更新可 canary rollout，監控錯誤、成本及 business outcome，保留 rollback。

## 4. 工具選擇

優先評估官方 API／正式 connector、官方 MCP、可信 SaaS connector、授權 Browser/Computer Use、sandbox script/custom adapter、人工原系統操作。依可靠性、權限、可驗證性、維護成本及供應商條款決定；Browser 不應成為高頻、高風險交易預設。

## 5. 外部工具更新程序

定期檢查官方版本、schema diff、公告與健康狀態；比較舊新 capability、權限、欄位及 rate limit；產生受影響 tenant／workflow 清單；Sandbox 執行 contract/regression tests；Shadow mode 比對結果，不寫入正式交易；提出 rollout plan 與 rollback point；依 policy 自動升級低風險工具，敏感 connector 需核准；上線後監控，失敗時 rollback 並切回人工路徑；記錄成本變化及 outcome 影響。

## 6. Governance policy

每個工具呼叫前由 execution layer 驗證 tenant、agent identity、human actor、資料 scope、工具 scope、operation scope、policy version、consent／approval、payload hash、amount／resource、lease owner、budget、rate limit、credential health 與 tool version status。

模型輸出與Prompt不能自我授權。經驗證的旅客或商家可透過文字或語音表達同意，可信流程須將對象、完整內容、需求／報價版本、期限與適用範圍保存為授權依據，執行層獨立核對。OAuth帳號存取不等於旅客購買同意，也不要求有效語音同意之後一律再點UI。

## 7. 安全控制

Tenant isolation 必須在 DB、service、vector retrieval、cache、logs、object storage 及 tool credential 層一致。Secret 放 secret manager；Code generation 只能在隔離 sandbox；禁止預設生產網路／資料庫權限。工具輸出及網頁內容皆視為不可信資料；防 prompt injection。對外 write actions allowlist，拒絕任意 URL、任意 shell、任意 SQL。每個 Agent 可停用；停用時撤銷 token、停止排程及 pending outbound action。審計記錄不可由 Agent 修改。


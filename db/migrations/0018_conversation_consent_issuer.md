# 0018 對話內容同意核發權限

FV1-UI-THREAD-CONTENT 額外資料庫相依項，基線 0017。原 0003 允許 app_role
在據點範圍內寫入 customer_consent，以供訂位、退款等業務確認。0017 的內容讀取
還要求有效的 conversation_content_grant 及與該事件內容完全相符的同意。
app_role 對 grant 僅有查詢權，但仍能寫入上述同意的兩種 target_type。

新增的 INSERT 限制只排除 CONVERSATION_TEXT、CONVERSATION_AUDIO。其餘類型仍適用
原本的租戶、據點與業務條件。受信任管理端獨立核發、撤回同意及 grant。
本次不新增核發端點、不調整資料庫角色、不改寫歷史資料。

套用 [up](0018_conversation_consent_issuer.up.sql) 前，應以管理端核對既有受管內容授權的證據及來源。
歷史資料沒有可靠的核發帳號欄位，新政策不追溯證明舊同意合法。證據不足時依原撤回程序處理。
[down](0018_conversation_consent_issuer.down.sql) 僅移除這條 INSERT 政策，不刪資料。
降版會恢復 0017 對同意的寫入範圍，啟用中的環境宜以前向修正維持隔離。

[隔離 PG 驗收](../../tests/db/full_v1_conversations/test_conversation_content_access.py)
覆蓋升降版、業務同意、兩類受管同意、grant 及管理連線的正向授權。

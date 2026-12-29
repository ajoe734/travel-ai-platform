-- 只供全新測試庫回滾，正式資料須先依用途完成保存處理。
BEGIN;
DROP FUNCTION approval_manager_retained(uuid), source_allowed(uuid,integer,text,text), support_action(uuid,text), change_member(uuid,name,text,timestamptz), store_roster();
DROP TABLE support_ticket, source_consent, scope_event;
ALTER TABLE store_membership DROP COLUMN store_role;
COMMIT;

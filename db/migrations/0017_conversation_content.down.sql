BEGIN;
-- 有受管資料時禁止無聲清除正文、授權或撤回紀錄。
SET LOCAL row_security = off;
LOCK TABLE conversation_content, conversation_consent_revocation IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM conversation_content) OR EXISTS (SELECT FROM conversation_consent_revocation) THEN
        RAISE EXCEPTION 'managed conversation content requires archival before downgrade';
    END IF;
END $$;
DROP POLICY live_content ON conversation_content;
DROP TABLE conversation_content_grant, conversation_consent_revocation, conversation_content;
DROP INDEX conversation_content_ref_lookup;
COMMIT;

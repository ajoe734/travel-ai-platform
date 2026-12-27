-- 0003 允許應用服務記錄訂位等業務同意。0017 的內容存取同意另由政策管理端核發。
BEGIN;
CREATE POLICY conversation_consent_issuer ON customer_consent
    AS RESTRICTIVE FOR INSERT TO app_role
    WITH CHECK (target_type NOT IN ('CONVERSATION_TEXT', 'CONVERSATION_AUDIO'));
COMMIT;

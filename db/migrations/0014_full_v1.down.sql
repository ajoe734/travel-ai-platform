BEGIN;
DROP TRIGGER check_obligations ON work;
DROP FUNCTION check_work_completion();
DROP TABLE capability_evidence, operation_schedule, notification_condition, supply_item,
           ownership, identity_link, source_version, source_account;
DROP FUNCTION check_work_obligation();
DROP FUNCTION guard_source_order();
ALTER TABLE completion_evidence DROP CONSTRAINT completion_evidence_tenant_id_work_id_id_key;
ALTER TABLE quote_snapshot DROP CONSTRAINT quote_snapshot_tenant_id_case_id_id_key;
ALTER TABLE work DROP CONSTRAINT work_tenant_id_id_completion_contract_version_key;
ALTER TABLE work DROP CONSTRAINT work_tenant_id_case_id_id_key;

DO $$
DECLARE t text;
BEGIN
    FOR t IN SELECT tablename FROM pg_policies
        WHERE schemaname = current_schema() AND policyname = 'fv1_store_guard' LOOP
        EXECUTE format('DROP POLICY fv1_store_guard ON %I', t);
    END LOOP;
END $$;
DROP POLICY visible_store ON tenant;
ALTER TABLE tenant NO FORCE ROW LEVEL SECURITY;
ALTER TABLE tenant DISABLE ROW LEVEL SECURITY;
DROP TABLE store_membership;
ALTER TABLE tenant DROP COLUMN organization_id;
DROP TABLE operating_organization;
COMMIT;

-- 於 organization 與 source_context 安裝後執行。StoreSession 已持有據點交易鎖。
BEGIN;
CREATE TABLE onboarding_revision (
    tenant_id uuid NOT NULL REFERENCES tenant,
    channel text NOT NULL CHECK (btrim(channel) <> ''),
    revision bigint NOT NULL CHECK (revision > 0),
    actor_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    action text NOT NULL,
    detail jsonb NOT NULL,
    snapshot jsonb NOT NULL,
    PRIMARY KEY (tenant_id,channel,revision)
);
ALTER TABLE onboarding_revision ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_revision FORCE ROW LEVEL SECURITY;
CREATE POLICY onboarding_read ON onboarding_revision FOR SELECT TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=onboarding_revision.tenant_id
            AND m.store_role='MANAGER'));
CREATE POLICY onboarding_append ON onboarding_revision FOR INSERT TO app_role WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=onboarding_revision.tenant_id
            AND m.actor_id=onboarding_revision.actor_id AND m.store_role='MANAGER'));
GRANT SELECT,INSERT ON onboarding_revision TO app_role;

CREATE TABLE onboarding_vertical_config (
    tenant_id uuid NOT NULL REFERENCES tenant,
    vertical_key text NOT NULL CHECK (btrim(vertical_key) <> '' AND btrim(vertical_key) <> '*'),
    version bigint NOT NULL CHECK (version > 0),
    status text NOT NULL CHECK (status IN ('DRAFT', 'CONFIRMED')),
    actor_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    config jsonb NOT NULL,
    PRIMARY KEY (tenant_id, vertical_key, version)
);
ALTER TABLE onboarding_vertical_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_vertical_config FORCE ROW LEVEL SECURITY;
CREATE POLICY onboarding_vertical_read ON onboarding_vertical_config FOR SELECT TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=onboarding_vertical_config.tenant_id
            AND m.store_role='MANAGER'));
CREATE POLICY onboarding_vertical_append ON onboarding_vertical_config FOR INSERT TO app_role WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=onboarding_vertical_config.tenant_id
            AND m.actor_id=onboarding_vertical_config.actor_id AND m.store_role='MANAGER'));
GRANT SELECT,INSERT ON onboarding_vertical_config TO app_role;
COMMIT;

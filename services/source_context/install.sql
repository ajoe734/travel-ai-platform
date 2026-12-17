-- 0014 與 services/organization/install.sql 之後安裝。
BEGIN;
CREATE TABLE context_fact (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    revision integer NOT NULL,
    ordinal integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('WEB','DOCUMENT','TABLE','SYSTEM','MERCHANT')),
    service text NOT NULL,
    channel text NOT NULL,
    case_id uuid,
    predicate text NOT NULL,
    value text NOT NULL,
    excerpt text NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_to timestamptz NOT NULL CHECK (valid_to > valid_from),
    PRIMARY KEY (tenant_id,source_id,revision,ordinal),
    FOREIGN KEY (tenant_id,source_id,revision) REFERENCES source_version,
    FOREIGN KEY (tenant_id,case_id) REFERENCES case_record
);
CREATE INDEX context_lookup ON context_fact(tenant_id,predicate,service,channel,case_id);
ALTER TABLE context_fact ENABLE ROW LEVEL SECURITY;
ALTER TABLE context_fact FORCE ROW LEVEL SECURITY;
CREATE POLICY register_fact ON context_fact FOR INSERT TO app_role WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=context_fact.tenant_id
            AND m.store_role='MANAGER'));
CREATE POLICY read_fact ON context_fact FOR SELECT TO app_role USING (
    EXISTS (SELECT FROM source_version v
            WHERE (v.tenant_id,v.id,v.revision)=(context_fact.tenant_id,context_fact.source_id,context_fact.revision)
              AND ((v.purpose='guest_terms' AND context_fact.case_id IS NULL) OR EXISTS (
                   SELECT FROM store_membership m WHERE m.tenant_id=v.tenant_id
                   AND m.store_role IN ('MANAGER','OPERATOR')))
              AND v.confirmed AND v.usage='ACTIVE' AND v.observed_at<=statement_timestamp()
              AND (v.valid_until IS NULL OR v.valid_until>statement_timestamp())
              AND source_allowed(v.id,v.revision,v.purpose,'READ')));
-- 只存依賴鍵，撤回後仍能找到應重判的工作，不保存可繞過同意的副本。
CREATE TABLE context_dependency (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    revision integer NOT NULL,
    work_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('DRAFT','ANSWER','DERIVED')),
    PRIMARY KEY (tenant_id,source_id,revision,work_id,kind),
    FOREIGN KEY (tenant_id,source_id,revision) REFERENCES source_version,
    FOREIGN KEY (tenant_id,work_id) REFERENCES work
);
ALTER TABLE context_dependency ENABLE ROW LEVEL SECURITY;
ALTER TABLE context_dependency FORCE ROW LEVEL SECURITY;
CREATE POLICY dependency_scope ON context_dependency TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=context_dependency.tenant_id
            AND m.store_role IN ('MANAGER','OPERATOR')));
GRANT SELECT,INSERT ON context_fact,context_dependency TO app_role;
COMMIT;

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

-- RAG-ENGINE-01: RAGFlow v1.1.0 租戶專屬 dataset 與文件同步狀態（不存原始檔案內容或 API key 明文）。
CREATE TABLE ragflow_tenant_dataset (
    tenant_id uuid NOT NULL REFERENCES tenant,
    instance_id text NOT NULL CHECK (btrim(instance_id) <> ''),
    dataset_id text NOT NULL CHECK (btrim(dataset_id) <> ''),
    isolation_mode text NOT NULL CHECK (isolation_mode IN ('DEDICATED_DATASET','DEDICATED_INSTANCE')),
    credential_ref text NOT NULL CHECK (btrim(credential_ref) <> ''),
    base_url text NOT NULL CHECK (base_url ~ '^https?://'),
    embedding_model text NOT NULL CHECK (btrim(embedding_model) <> ''),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, instance_id, dataset_id),
    UNIQUE (instance_id, dataset_id)
);
CREATE UNIQUE INDEX ragflow_dedicated_instance_unique
    ON ragflow_tenant_dataset(instance_id)
    WHERE isolation_mode = 'DEDICATED_INSTANCE';
CREATE UNIQUE INDEX ragflow_dedicated_credential_unique
    ON ragflow_tenant_dataset(credential_ref)
    WHERE isolation_mode = 'DEDICATED_INSTANCE';
ALTER TABLE ragflow_tenant_dataset ENABLE ROW LEVEL SECURITY;
ALTER TABLE ragflow_tenant_dataset FORCE ROW LEVEL SECURITY;
CREATE POLICY ragflow_dataset_read ON ragflow_tenant_dataset FOR SELECT TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_tenant_dataset.tenant_id));
CREATE POLICY ragflow_dataset_insert ON ragflow_tenant_dataset FOR INSERT TO app_role WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_tenant_dataset.tenant_id
            AND m.store_role = 'MANAGER'));
CREATE POLICY ragflow_dataset_update ON ragflow_tenant_dataset FOR UPDATE TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_tenant_dataset.tenant_id
            AND m.store_role = 'MANAGER')) WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_tenant_dataset.tenant_id
            AND m.store_role = 'MANAGER'));

CREATE TABLE ragflow_document_sync (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    revision integer NOT NULL,
    instance_id text NOT NULL,
    dataset_id text NOT NULL,
    ragflow_document_id text NOT NULL CHECK (btrim(ragflow_document_id) <> ''),
    store_id uuid NOT NULL,
    channel text NOT NULL CHECK (channel IN ('LINE','WEB','EMAIL','VOICE')),
    service_id text NOT NULL CHECK (btrim(service_id) <> ''),
    language text NOT NULL CHECK (btrim(language) <> ''),
    purpose text NOT NULL CHECK (purpose IN ('POLICY','FAQ')),
    source_context_purpose text NOT NULL CHECK (source_context_purpose IN ('guest_terms','internal_note')),
    visibility text NOT NULL CHECK (visibility IN ('traveler_visible','internal','restricted')),
    source_uri text NOT NULL CHECK (btrim(source_uri) <> ''),
    source_hash text NOT NULL CHECK (source_hash ~ '^[0-9a-f]{64}$'),
    document_name text NOT NULL CHECK (btrim(document_name) <> ''),
    approval_id uuid NOT NULL,
    approved_at timestamptz NOT NULL,
    effective_from timestamptz NOT NULL,
    effective_until timestamptz NOT NULL CHECK (effective_until > effective_from),
    index_state text NOT NULL CHECK (index_state IN ('PENDING','INDEXED','LAGGING','FAILED','WITHDRAW_PENDING','DELETED')),
    indexed_dataset_id text,
    indexed_document_id text,
    indexed_source_uri text,
    indexed_source_hash text CHECK (indexed_source_hash IS NULL OR indexed_source_hash ~ '^[0-9a-f]{64}$'),
    indexed_source_revision text,
    indexed_revision integer CHECK (indexed_revision IS NULL OR indexed_revision >= 1),
    indexed_document_name text,
    indexed_at timestamptz,
    revoked_at timestamptz,
    delete_requested_at timestamptz,
    deleted_at timestamptz,
    delete_receipt text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (
        index_state <> 'INDEXED'
        OR (
            indexed_dataset_id IS NOT NULL
            AND indexed_document_id IS NOT NULL
            AND indexed_document_name IS NOT NULL
            AND indexed_source_uri IS NOT NULL
            AND indexed_source_hash IS NOT NULL
            AND indexed_source_revision IS NOT NULL
            AND indexed_revision IS NOT NULL
            AND indexed_at IS NOT NULL
        )
    ),
    PRIMARY KEY (tenant_id, source_id, revision),
    UNIQUE (instance_id, dataset_id, ragflow_document_id),
    FOREIGN KEY (tenant_id, source_id, revision) REFERENCES source_version (tenant_id, id, revision),
    FOREIGN KEY (tenant_id, instance_id, dataset_id) REFERENCES ragflow_tenant_dataset (tenant_id, instance_id, dataset_id)
);
CREATE INDEX ragflow_doc_sync_lookup ON ragflow_document_sync (tenant_id, channel, purpose, visibility, index_state);
ALTER TABLE ragflow_document_sync ENABLE ROW LEVEL SECURITY;
ALTER TABLE ragflow_document_sync FORCE ROW LEVEL SECURITY;
CREATE POLICY ragflow_doc_read ON ragflow_document_sync FOR SELECT TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_document_sync.tenant_id
            AND ((ragflow_document_sync.visibility = 'traveler_visible'
                  AND ragflow_document_sync.source_context_purpose = 'guest_terms')
                 OR m.store_role IN ('MANAGER','OPERATOR'))));
CREATE POLICY ragflow_doc_insert ON ragflow_document_sync FOR INSERT TO app_role WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_document_sync.tenant_id
            AND m.store_role = 'MANAGER'));
CREATE POLICY ragflow_doc_update ON ragflow_document_sync FOR UPDATE TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_document_sync.tenant_id
            AND m.store_role = 'MANAGER')) WITH CHECK (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id = ragflow_document_sync.tenant_id
            AND m.store_role = 'MANAGER'));
GRANT SELECT,INSERT,UPDATE ON ragflow_tenant_dataset,ragflow_document_sync TO app_role;
COMMIT;

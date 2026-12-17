-- 一個據點沿用一個 tenant。組織只供分組，不授予旗下其他據點的權限。
BEGIN;
CREATE TABLE operating_organization (
    id uuid PRIMARY KEY,
    name text NOT NULL CHECK (btrim(name) <> '')
);
ALTER TABLE tenant ADD COLUMN organization_id uuid REFERENCES operating_organization(id);
CREATE TABLE store_membership (
    tenant_id uuid NOT NULL REFERENCES tenant(id),
    actor_id uuid NOT NULL,
    login_role name NOT NULL,
    granted_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, actor_id, login_role, granted_at),
    CHECK (expires_at > granted_at),
    CHECK (revoked_at >= granted_at)
);
ALTER TABLE store_membership ENABLE ROW LEVEL SECURITY;
ALTER TABLE store_membership FORCE ROW LEVEL SECURITY;
CREATE POLICY own_membership ON store_membership FOR SELECT TO app_role USING (
    tenant_id = nullif(current_setting('app.tenant_id', true),'')::uuid
    AND login_role = session_user
    AND actor_id = nullif(current_setting('app.actor_id', true),'')::uuid
    AND granted_at <= statement_timestamp() AND revoked_at IS NULL
    AND (expires_at IS NULL OR expires_at > statement_timestamp())
);
GRANT SELECT ON store_membership TO app_role;

-- 未加入組織的舊租戶繼續使用原交易上下文。新上下文必須有據點授權。
ALTER TABLE tenant ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant FORCE ROW LEVEL SECURITY;
CREATE POLICY visible_store ON tenant FOR SELECT TO app_role USING (
    id = nullif(current_setting('app.tenant_id', true),'')::uuid AND (
        (organization_id IS NULL AND nullif(current_setting('app.actor_id', true),'') IS NULL)
        OR (organization_id IS NOT NULL AND EXISTS (
            SELECT FROM store_membership m WHERE m.tenant_id = tenant.id
        ))
    )
);
-- 限縮既有業務表，避免從原 repository 繞過撤權。
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'approval_record', 'approval_revocation', 'asset', 'asset_rights_grant',
        'asynchronous_media_intake', 'authorization_use', 'billing_contract_version',
        'business_fee_charge', 'case_conversation', 'case_record', 'change_proposal',
        'channel_publication', 'channel_publication_access', 'complaint', 'completion_evidence',
        'credit_account', 'credit_grant', 'credit_ledger_entry', 'credit_usage_reservation',
        'customer_consent', 'decision_request', 'escalation', 'execution_attempt',
        'execution_attempt_observation', 'execution_authorization', 'execution_task',
        'idempotency_key_record', 'inbox_event', 'inbox_event_conflict', 'material_request',
        'merchant_discussion_message', 'operating_insight', 'operational_cost_record',
        'order_attribution', 'order_record', 'outbox_event', 'payment', 'proposal_asset_use',
        'quote_snapshot', 'refund', 'remedy_action', 'remedy_notification', 'remedy_preview',
        'service_version', 'settlement_entry', 'voice_payment_handoff', 'voice_playback',
        'voice_resume_challenge', 'voice_session', 'voice_transfer', 'voice_turn', 'work',
        'work_context', 'work_event', 'work_plan'
    ] LOOP
        EXECUTE format('CREATE POLICY fv1_store_guard ON %I AS RESTRICTIVE TO app_role
            USING (EXISTS (SELECT FROM tenant s WHERE s.id = %I.tenant_id))', t, t);
    END LOOP;
END $$;

ALTER TABLE work ADD UNIQUE (tenant_id, case_id, id);
ALTER TABLE work ADD UNIQUE (tenant_id, id, completion_contract_version);
ALTER TABLE quote_snapshot ADD UNIQUE (tenant_id, case_id, id);
ALTER TABLE completion_evidence ADD UNIQUE (tenant_id, work_id, id);

CREATE TABLE source_account (
    tenant_id uuid NOT NULL REFERENCES tenant(id),
    id uuid NOT NULL,
    source_id uuid NOT NULL,
    channel text NOT NULL CHECK (btrim(channel) <> ''),
    PRIMARY KEY (tenant_id, id)
);
CREATE TABLE source_version (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    previous integer GENERATED ALWAYS AS (nullif(revision - 1, 0)) STORED,
    account_id uuid NOT NULL,
    external_ref text NOT NULL CHECK (external_ref <> ''),
    purpose text NOT NULL CHECK (purpose <> ''),
    source_revision text NOT NULL CHECK (source_revision <> ''),
    observed_at timestamptz NOT NULL,
    valid_until timestamptz,
    usage text NOT NULL CHECK (usage IN ('ACTIVE','HISTORICAL_ONLY')),
    fragment_ref text NOT NULL CHECK (fragment_ref <> ''),
    confirmed boolean NOT NULL,
    PRIMARY KEY (tenant_id, id, revision),
    UNIQUE (tenant_id, id, revision, account_id, external_ref, purpose),
    UNIQUE (tenant_id, account_id, external_ref, purpose, revision),
    FOREIGN KEY (tenant_id, account_id) REFERENCES source_account,
    FOREIGN KEY (tenant_id, id, previous, account_id, external_ref, purpose)
        REFERENCES source_version(tenant_id, id, revision, account_id, external_ref, purpose)
);
CREATE TABLE identity_link (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    previous integer GENERATED ALWAYS AS (nullif(revision - 1, 0)) STORED,
    case_id uuid NOT NULL,
    conversation_id uuid NOT NULL,
    channel_identity_id uuid NOT NULL,
    subject_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('UNVERIFIED','VERIFIED','REVOKED')),
    proof_id uuid,
    revocation_id uuid,
    CHECK (status = 'UNVERIFIED' OR proof_id IS NOT NULL),
    CHECK ((status = 'REVOKED') = (revocation_id IS NOT NULL)),
    PRIMARY KEY (tenant_id, id, revision),
    FOREIGN KEY (tenant_id, case_id, conversation_id) REFERENCES case_conversation,
    UNIQUE (tenant_id, id, revision, case_id, conversation_id, channel_identity_id, subject_id),
    FOREIGN KEY (tenant_id, id, previous, case_id, conversation_id, channel_identity_id, subject_id)
        REFERENCES identity_link(tenant_id, id, revision, case_id, conversation_id, channel_identity_id, subject_id)
);
CREATE TABLE ownership (
    tenant_id uuid NOT NULL,
    case_id uuid NOT NULL,
    work_id uuid,
    scope text NOT NULL CHECK (scope IN ('REPLY','EXECUTION')),
    owner_revision integer NOT NULL CHECK (owner_revision >= 0),
    actor_kind text NOT NULL,
    actor_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((scope = 'EXECUTION') = (work_id IS NOT NULL)),
    UNIQUE NULLS NOT DISTINCT (tenant_id, case_id, work_id, scope, owner_revision),
    FOREIGN KEY (tenant_id, case_id) REFERENCES case_record,
    FOREIGN KEY (tenant_id, case_id, work_id) REFERENCES work(tenant_id, case_id, id)
);
CREATE TABLE supply_item (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    previous integer GENERATED ALWAYS AS (nullif(revision - 1, 0)) STORED,
    case_id uuid NOT NULL,
    work_id uuid NOT NULL,
    supplier_id uuid NOT NULL,
    source_version_id uuid NOT NULL,
    source_version_revision integer NOT NULL,
    quote_id uuid NOT NULL,
    quote_revision integer NOT NULL CHECK (quote_revision > 0),
    status text NOT NULL CHECK (status IN ('REQUESTED','HELD','PENDING','UNKNOWN',
                                          'CONFIRMED','DECLINED','EXPIRED','CANCELLED')),
    hold_until timestamptz,
    external_ref text NOT NULL CHECK (external_ref <> ''),
    evidence_id uuid,
    CHECK ((status = 'HELD') = (hold_until IS NOT NULL)),
    CHECK ((status IN ('CONFIRMED','HELD','DECLINED','EXPIRED','CANCELLED')) = (evidence_id IS NOT NULL)),
    PRIMARY KEY (tenant_id, id, revision),
    UNIQUE (tenant_id, id, revision, work_id, supplier_id),
    FOREIGN KEY (tenant_id, id, previous, work_id, supplier_id)
        REFERENCES supply_item(tenant_id, id, revision, work_id, supplier_id),
    FOREIGN KEY (tenant_id, case_id, work_id) REFERENCES work(tenant_id, case_id, id),
    FOREIGN KEY (tenant_id, case_id, quote_id) REFERENCES quote_snapshot(tenant_id, case_id, id),
    FOREIGN KEY (tenant_id, source_version_id, source_version_revision) REFERENCES source_version,
    FOREIGN KEY (tenant_id, work_id, evidence_id) REFERENCES completion_evidence(tenant_id, work_id, id)
);
CREATE TABLE notification_condition (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    work_id uuid NOT NULL,
    completion_contract_version text NOT NULL,
    condition_id text NOT NULL CHECK (condition_id <> ''),
    required_for_completion boolean NOT NULL,
    business_key text NOT NULL CHECK (business_key <> ''),
    channel text NOT NULL,
    external_ref text NOT NULL CHECK (external_ref <> ''),
    status text NOT NULL CHECK (status IN ('QUEUED','ACCEPTED','DELIVERED','FAILED','UNKNOWN')),
    evidence_id uuid,
    CHECK ((status = 'DELIVERED') = (evidence_id IS NOT NULL)),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, business_key),
    UNIQUE (tenant_id, work_id, completion_contract_version, condition_id),
    FOREIGN KEY (tenant_id, work_id, completion_contract_version)
        REFERENCES work(tenant_id, id, completion_contract_version),
    FOREIGN KEY (tenant_id, work_id, evidence_id) REFERENCES completion_evidence(tenant_id, work_id, id)
);
CREATE TABLE operation_schedule (
    tenant_id uuid NOT NULL,
    work_id uuid NOT NULL,
    task_id uuid NOT NULL,
    source_version_id uuid NOT NULL,
    source_version_revision integer NOT NULL,
    due_at timestamptz NOT NULL,
    state text NOT NULL CHECK (state IN ('SCHEDULED','SENT','UNKNOWN','PENDING','DONE','CANCELLED')),
    PRIMARY KEY (tenant_id, task_id),
    FOREIGN KEY (tenant_id, work_id, task_id) REFERENCES execution_task(tenant_id, work_id, id),
    FOREIGN KEY (tenant_id, source_version_id, source_version_revision) REFERENCES source_version
);
CREATE INDEX schedule_due ON operation_schedule(tenant_id, due_at) WHERE state NOT IN ('DONE','CANCELLED');
CREATE TABLE capability_evidence (
    tenant_id uuid NOT NULL,
    account_id uuid NOT NULL,
    operation text NOT NULL CHECK (operation <> ''),
    environment text NOT NULL CHECK (environment IN ('TEST','SANDBOX','PRODUCTION')),
    contract_version text NOT NULL,
    api_product_version text NOT NULL,
    checked_at timestamptz NOT NULL,
    support text NOT NULL CHECK (support IN ('SUPPORTED','UNSUPPORTED','UNVERIFIED')),
    authorization_state text NOT NULL CHECK (authorization_state IN ('ACTIVE','MISSING','EXPIRED','REVOKED')),
    merchant_consent text NOT NULL CHECK (merchant_consent IN ('GRANTED','MISSING','WITHDRAWN')),
    operational_availability text NOT NULL CHECK (operational_availability IN ('AVAILABLE','UNAVAILABLE','DEGRADED')),
    production_enabled boolean NOT NULL CHECK (NOT production_enabled OR environment = 'PRODUCTION'),
    evidence_ref text NOT NULL CHECK (evidence_ref <> ''),
    PRIMARY KEY (tenant_id, account_id, operation, environment, contract_version, checked_at),
    FOREIGN KEY (tenant_id, account_id) REFERENCES source_account
);

CREATE POLICY matching_environment ON capability_evidence AS RESTRICTIVE TO app_role
    USING (EXISTS (SELECT FROM tenant t WHERE t.id = capability_evidence.tenant_id
                   AND t.environment = capability_evidence.environment));

CREATE FUNCTION guard_source_order() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM source_version v WHERE v.tenant_id = NEW.tenant_id
               AND v.id = NEW.id AND v.revision = NEW.revision - 1
               AND (v.observed_at > NEW.observed_at OR
                    (v.usage = 'HISTORICAL_ONLY' AND NEW.usage = 'ACTIVE'
                     AND v.observed_at = NEW.observed_at))) THEN
        RAISE EXCEPTION 'stale source observation' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER source_order BEFORE INSERT ON source_version
    FOR EACH ROW EXECUTE FUNCTION guard_source_order();

CREATE FUNCTION check_work_obligation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE expected text; work_status text;
BEGIN
    IF TG_TABLE_NAME = 'notification_condition' THEN
        expected := 'NOTIFICATION_DELIVERED';
        IF TG_OP = 'UPDATE' AND OLD.status = 'DELIVERED' THEN
            RAISE EXCEPTION 'delivery already verified' USING ERRCODE = '23514';
        END IF;
    ELSE
        expected := 'SUPPLY_' || NEW.status;
    END IF;
    SELECT status INTO work_status FROM work WHERE tenant_id = NEW.tenant_id
        AND id = NEW.work_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'missing work in store' USING ERRCODE = '23503';
    ELSIF work_status = 'COMPLETED' THEN
        IF TG_TABLE_NAME = 'supply_item' THEN
            RAISE EXCEPTION 'completed work' USING ERRCODE = '23514';
        ELSIF NEW.required_for_completion THEN
            RAISE EXCEPTION 'completed work' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.evidence_id IS NOT NULL AND NOT EXISTS (
        SELECT FROM completion_evidence e JOIN tenant t ON t.id = e.tenant_id
        WHERE e.tenant_id = NEW.tenant_id AND e.work_id = NEW.work_id AND e.id = NEW.evidence_id
          AND e.evidence_type = expected AND e.external_ref = NEW.external_ref
          AND e.verified_at IS NOT NULL AND e.payload_hash IS NOT NULL
          AND e.source_account <> '' AND e.source_revision <> '' AND e.verifier_version <> ''
          AND e.environment = CASE WHEN t.environment = 'TEST' THEN 'MOCK' ELSE t.environment END
    ) THEN
        RAISE EXCEPTION 'invalid obligation evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER verify_delivery BEFORE INSERT OR UPDATE ON notification_condition
    FOR EACH ROW EXECUTE FUNCTION check_work_obligation();
CREATE TRIGGER verify_supply BEFORE INSERT ON supply_item
    FOR EACH ROW EXECUTE FUNCTION check_work_obligation();

CREATE FUNCTION check_work_completion() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM notification_condition WHERE tenant_id = NEW.tenant_id
               AND work_id = NEW.id AND required_for_completion AND status <> 'DELIVERED')
       OR EXISTS (SELECT FROM supply_item i WHERE i.tenant_id = NEW.tenant_id AND i.work_id = NEW.id
                  AND i.status NOT IN ('CONFIRMED','CANCELLED')
                  AND NOT EXISTS (SELECT FROM supply_item newer WHERE newer.tenant_id = i.tenant_id
                                  AND newer.id = i.id AND newer.revision > i.revision)) THEN
        RAISE EXCEPTION 'outstanding work obligation' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_obligations BEFORE UPDATE OF status ON work
    FOR EACH ROW WHEN (NEW.status = 'COMPLETED') EXECUTE FUNCTION check_work_completion();

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['source_account','source_version','identity_link','ownership',
        'supply_item','notification_condition','operation_schedule','capability_evidence'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY store_scope ON %I TO app_role USING
            (EXISTS (SELECT FROM tenant s WHERE s.id = %I.tenant_id AND s.organization_id IS NOT NULL))', t, t);
        EXECUTE format('GRANT SELECT, INSERT ON %I TO app_role', t);
        IF t NOT IN ('notification_condition','operation_schedule') THEN
            EXECUTE format('CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON %I
                            FOR EACH ROW EXECUTE FUNCTION forbid_update_delete()', t);
        END IF;
    END LOOP;
END $$;
GRANT UPDATE (status, evidence_id) ON notification_condition TO app_role;
GRANT UPDATE (state, due_at, source_version_id, source_version_revision) ON operation_schedule TO app_role;
COMMIT;

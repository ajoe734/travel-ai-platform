BEGIN;
-- 舊房間只回填原有關聯，不猜渠道、帳號、旅客或授權。
CREATE TABLE conversation_thread (
    tenant_id uuid REFERENCES tenant, id uuid, PRIMARY KEY (tenant_id,id)
);
CREATE TABLE thread_case (
    tenant_id uuid, thread_id uuid, case_id uuid,
    PRIMARY KEY (tenant_id,thread_id,case_id),
    FOREIGN KEY (tenant_id,thread_id) REFERENCES conversation_thread,
    FOREIGN KEY (tenant_id,case_id) REFERENCES case_record
);
CREATE INDEX thread_case_lookup ON thread_case(tenant_id,case_id);
INSERT INTO conversation_thread SELECT DISTINCT tenant_id,conversation_id FROM case_conversation;
INSERT INTO thread_case SELECT tenant_id,conversation_id,case_id FROM case_conversation;

-- 未有任何房間的舊案逐案隔離，訂單與舊通話仍由 case_id 查回。
WITH unlinked AS MATERIALIZED (
    SELECT c.tenant_id,c.id AS case_id,gen_random_uuid() AS thread_id FROM case_record c
    WHERE NOT EXISTS (SELECT FROM case_conversation r WHERE r.tenant_id=c.tenant_id AND r.case_id=c.id)
), inserted AS (
    INSERT INTO conversation_thread SELECT tenant_id,thread_id FROM unlinked RETURNING tenant_id,id
)
INSERT INTO thread_case SELECT u.tenant_id,u.thread_id,u.case_id FROM unlinked u
    JOIN inserted i ON (i.tenant_id,i.id)=(u.tenant_id,u.thread_id);

ALTER TABLE customer_consent ADD CONSTRAINT thread_consent UNIQUE (tenant_id,case_id,id);
ALTER TABLE source_account ADD CONSTRAINT thread_account UNIQUE (tenant_id,id,channel);
ALTER TABLE voice_session ADD CONSTRAINT thread_voice UNIQUE (tenant_id,id,case_id,provider_session_ref);
ALTER TABLE voice_turn ADD CONSTRAINT thread_turn UNIQUE (tenant_id,id,session_id);
CREATE TABLE channel_conversation (
    tenant_id uuid, id uuid, thread_id uuid NOT NULL, account_id uuid NOT NULL,
    channel text NOT NULL CHECK (channel IN ('LINE','WEB','VOICE','EMAIL')),
    external_ref text NOT NULL CHECK (btrim(external_ref)<>''),
    PRIMARY KEY (tenant_id,id), UNIQUE (tenant_id,account_id,external_ref),
    UNIQUE (tenant_id,id,thread_id,account_id,channel),
    FOREIGN KEY (tenant_id,thread_id) REFERENCES conversation_thread,
    FOREIGN KEY (tenant_id,account_id,channel) REFERENCES source_account(tenant_id,id,channel)
);
CREATE INDEX thread_rooms ON channel_conversation(tenant_id,thread_id);
CREATE TABLE channel_session (
    tenant_id uuid, id uuid, thread_id uuid NOT NULL, conversation_id uuid NOT NULL,
    account_id uuid NOT NULL, channel text NOT NULL, provider_ref text NOT NULL,
    case_id uuid, consent_id uuid, voice_id uuid,
    status text NOT NULL CHECK (status IN ('CONNECTING','ACTIVE','TRANSFERRING','DISCONNECTED','CLOSED')),
    PRIMARY KEY (tenant_id,id), UNIQUE (tenant_id,account_id,provider_ref),
    UNIQUE (tenant_id,id,thread_id,conversation_id,account_id),
    UNIQUE (tenant_id,id,conversation_id),
    CHECK ((channel='VOICE' AND voice_id IS NOT NULL AND voice_id=id AND case_id IS NOT NULL)
        OR (channel<>'VOICE' AND voice_id IS NULL)),
    FOREIGN KEY (tenant_id,conversation_id,thread_id,account_id,channel)
        REFERENCES channel_conversation(tenant_id,id,thread_id,account_id,channel),
    FOREIGN KEY (tenant_id,thread_id,case_id) REFERENCES thread_case,
    FOREIGN KEY (tenant_id,case_id,conversation_id) REFERENCES case_conversation,
    CHECK (consent_id IS NULL OR case_id IS NOT NULL),
    FOREIGN KEY (tenant_id,case_id,consent_id) REFERENCES customer_consent(tenant_id,case_id,id),
    FOREIGN KEY (tenant_id,voice_id,case_id,provider_ref)
        REFERENCES voice_session(tenant_id,id,case_id,provider_session_ref)
);
CREATE INDEX thread_sessions ON channel_session(tenant_id,thread_id);

CREATE TABLE session_grant (
    tenant_id uuid, id uuid, session_id uuid NOT NULL, case_id uuid NOT NULL,
    conversation_id uuid NOT NULL, link_id uuid NOT NULL, revision integer NOT NULL,
    channel_identity_id uuid NOT NULL, subject_id uuid NOT NULL, resource_id uuid NOT NULL,
    purpose text NOT NULL, challenge_id uuid NOT NULL, method text NOT NULL, proof_id uuid NOT NULL,
    issued_at timestamptz NOT NULL, verified_at timestamptz NOT NULL,
    challenge_expiry timestamptz NOT NULL, expires_at timestamptz NOT NULL,
    CHECK (issued_at<=verified_at AND verified_at<challenge_expiry AND verified_at<expires_at),
    PRIMARY KEY (tenant_id,id), UNIQUE (tenant_id,challenge_id),
    UNIQUE (tenant_id,id,session_id,case_id),
    FOREIGN KEY (tenant_id,session_id,conversation_id) REFERENCES channel_session(tenant_id,id,conversation_id),
    FOREIGN KEY (tenant_id,link_id,revision,case_id,conversation_id,channel_identity_id,subject_id)
        REFERENCES identity_link(tenant_id,id,revision,case_id,conversation_id,channel_identity_id,subject_id)
);
CREATE INDEX grant_link ON session_grant(tenant_id,link_id,revision);
CREATE TABLE reply_lease (
    tenant_id uuid, thread_id uuid, owner_epoch bigint CHECK (owner_epoch>0),
    owner_id uuid NOT NULL, state text NOT NULL CHECK (state IN
        ('AI_ACTIVE','HUMAN_REQUESTED','HUMAN_QUEUED','HUMAN_ACTIVE','AI_RESUME_PENDING','CLOSED','SUSPENDED')),
    expires_at timestamptz NOT NULL, handoff_attempt uuid, accepted_evidence uuid, connected_evidence uuid,
    CHECK (state NOT LIKE 'HUMAN_%' OR handoff_attempt IS NOT NULL),
    CHECK (state<>'HUMAN_ACTIVE' OR (accepted_evidence IS NOT NULL AND connected_evidence IS NOT NULL)),
    CHECK (state NOT IN ('HUMAN_REQUESTED','HUMAN_QUEUED') OR connected_evidence IS NULL),
    PRIMARY KEY (tenant_id,thread_id,owner_epoch),
    FOREIGN KEY (tenant_id,thread_id) REFERENCES conversation_thread
);
-- 單一不可變 envelope 保存完整 wire 格式，關聯、排序與查詢鍵由 PG 擷取。
CREATE TABLE conversation_event (
    tenant_id uuid, thread_id uuid NOT NULL, conversation_id uuid NOT NULL, account_id uuid NOT NULL,
    inbox_id uuid, envelope jsonb NOT NULL,
    id uuid GENERATED ALWAYS AS ((envelope->>'event_id')::uuid) STORED,
    session_id uuid GENERATED ALWAYS AS ((envelope#>>'{session,id}')::uuid) STORED NOT NULL,
    case_id uuid GENERATED ALWAYS AS ((envelope#>>'{case,id}')::uuid) STORED,
    sequence bigint GENERATED ALWAYS AS ((envelope->>'sequence')::bigint) STORED NOT NULL,
    previous bigint GENERATED ALWAYS AS (nullif((envelope->>'sequence')::bigint-1,0)) STORED,
    channel_sequence bigint GENERATED ALWAYS AS ((envelope->>'channel_sequence')::bigint) STORED NOT NULL,
    cause uuid GENERATED ALWAYS AS ((envelope->>'causation_id')::uuid) STORED,
    correlation_id uuid GENERATED ALWAYS AS ((envelope->>'correlation_id')::uuid) STORED NOT NULL,
    event_type text GENERATED ALWAYS AS (envelope->>'event_type') STORED NOT NULL,
    visibility text GENERATED ALWAYS AS (envelope->>'visibility') STORED NOT NULL,
    grant_id uuid GENERATED ALWAYS AS ((envelope#>>'{identity_grant,id}')::uuid) STORED,
    work_id uuid GENERATED ALWAYS AS ((envelope#>>'{work,id}')::uuid) STORED,
    task_id uuid GENERATED ALWAYS AS ((envelope#>>'{task,id}')::uuid) STORED,
    turn_id uuid GENERATED ALWAYS AS ((envelope#>>'{segment,turn,id}')::uuid) STORED,
    consent_id uuid GENERATED ALWAYS AS ((envelope#>>'{consent,id}')::uuid) STORED,
    approval_id uuid GENERATED ALWAYS AS ((envelope#>>'{approval,id}')::uuid) STORED,
    CHECK (consent_id IS NULL OR case_id IS NOT NULL),
    FOREIGN KEY (tenant_id,case_id,consent_id) REFERENCES customer_consent(tenant_id,case_id,id),
    FOREIGN KEY (tenant_id,approval_id) REFERENCES approval_record,
    CHECK (envelope ?& ARRAY['tenant_id','aggregate_version','schema_version','content_hash','retention']
           AND (envelope->>'tenant_id')::uuid=tenant_id AND sequence>0 AND channel_sequence>0
           AND sequence=(envelope->>'aggregate_version')::bigint),
    CHECK (NOT jsonb_path_exists(envelope, '$.**.tenant_id ? (@ != $store)',
                                 jsonb_build_object('store',tenant_id::text))),
    CHECK (grant_id IS NULL OR case_id IS NOT NULL),
    CHECK ((inbox_id IS NOT NULL)=(envelope ? 'source_event_id')),
    CHECK (event_type<>'TOOL_RECEIPT' OR (work_id IS NOT NULL AND task_id IS NOT NULL AND case_id IS NOT NULL)),
    PRIMARY KEY (tenant_id,id), UNIQUE (tenant_id,thread_id,sequence),
    UNIQUE (tenant_id,thread_id,id), UNIQUE (tenant_id,session_id,channel_sequence),
    UNIQUE (tenant_id,inbox_id),
    FOREIGN KEY (tenant_id,thread_id,previous) REFERENCES conversation_event(tenant_id,thread_id,sequence),
    FOREIGN KEY (tenant_id,thread_id,cause) REFERENCES conversation_event(tenant_id,thread_id,id),
    FOREIGN KEY (tenant_id,session_id,thread_id,conversation_id,account_id)
        REFERENCES channel_session(tenant_id,id,thread_id,conversation_id,account_id),
    FOREIGN KEY (tenant_id,thread_id,case_id) REFERENCES thread_case,
    FOREIGN KEY (tenant_id,case_id,conversation_id) REFERENCES case_conversation,
    FOREIGN KEY (tenant_id,grant_id,session_id,case_id) REFERENCES session_grant(tenant_id,id,session_id,case_id),
    FOREIGN KEY (tenant_id,case_id,work_id) REFERENCES work(tenant_id,case_id,id),
    FOREIGN KEY (tenant_id,work_id,task_id) REFERENCES execution_task(tenant_id,work_id,id),
    FOREIGN KEY (tenant_id,inbox_id) REFERENCES inbox_event,
    FOREIGN KEY (tenant_id,turn_id,session_id) REFERENCES voice_turn(tenant_id,id,session_id)
);
CREATE INDEX event_case ON conversation_event(tenant_id,thread_id,case_id,sequence);
CREATE INDEX event_trace ON conversation_event(tenant_id,correlation_id);
CREATE UNIQUE INDEX segment_position ON conversation_event(tenant_id,turn_id,((envelope#>>'{segment,sequence}')::int))
    WHERE turn_id IS NOT NULL;
CREATE INDEX delivery_attempt ON conversation_event(tenant_id,cause,session_id,((envelope#>>'{delivery,attempt}')::int))
    WHERE event_type='DELIVERY';
CREATE INDEX event_evidence ON conversation_event USING gin ((envelope->'evidence_links'));
CREATE VIEW response_delivery WITH (security_invoker=true) AS
    SELECT tenant_id,id,session_id,cause,(envelope#>>'{delivery,attempt}')::int AS attempt,
           envelope#>>'{delivery,status}' AS status,envelope#>>'{delivery,external_ref}' AS external_ref
    FROM conversation_event WHERE event_type='DELIVERY';
CREATE VIEW transcript_segment WITH (security_invoker=true) AS
    SELECT tenant_id,id,session_id,turn_id,(envelope#>>'{segment,sequence}')::int AS sequence,
           (envelope#>>'{segment,start_ms}')::int AS start_ms,(envelope#>>'{segment,end_ms}')::int AS end_ms,
           (envelope#>>'{segment,confidence}')::numeric AS confidence,envelope#>>'{segment,language}' AS language
    FROM conversation_event WHERE event_type='TRANSCRIPT';
CREATE VIEW evidence_link WITH (security_invoker=true) AS
    SELECT tenant_id,id,(item#>>'{evidence_ref,id}')::uuid AS evidence_id,item->>'visibility' AS visibility,
           item->>'payload_hash' AS payload_hash,item->'source' AS source
    FROM conversation_event CROSS JOIN LATERAL jsonb_array_elements(envelope->'evidence_links') item;
GRANT SELECT ON response_delivery,transcript_segment,evidence_link TO app_role;

CREATE TABLE dataset_mapping (
    tenant_id uuid, version_id uuid, revision integer, channel text, purpose text, visibility text,
    dataset_id text NOT NULL, document text NOT NULL, source_hash text NOT NULL,
    approval_id uuid NOT NULL, approved_at timestamptz NOT NULL, effective_from timestamptz NOT NULL,
    effective_until timestamptz NOT NULL CHECK (effective_until>effective_from),
    PRIMARY KEY (tenant_id,version_id,revision,channel,purpose,visibility),
    FOREIGN KEY (tenant_id,version_id,revision) REFERENCES source_version
);
CREATE INDEX dataset_scope ON dataset_mapping(tenant_id,channel,purpose,visibility,effective_until);
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['conversation_thread','thread_case','channel_conversation','channel_session',
            'session_grant','reply_lease','conversation_event','dataset_mapping'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY store_scope ON %I TO app_role USING
            (EXISTS (SELECT FROM tenant s WHERE s.id=%I.tenant_id AND s.organization_id IS NOT NULL))', t,t);
        EXECUTE format('GRANT SELECT, INSERT ON %I TO app_role', t);
        EXECUTE format('CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON %I
                        FOR EACH ROW EXECUTE FUNCTION forbid_update_delete()', t);
    END LOOP;
END $$;
COMMIT;

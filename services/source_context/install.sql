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
-- 與 connectors/ragflow/pin.py::normalize_ragflow_base_url 逐項等價。
CREATE FUNCTION normalize_ragflow_base_url(raw_url text)
RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    trimmed text;
    scheme text;
    rest text;
    slash_idx integer;
    authority text;
    raw_path text;
    bracket_end integer;
    colon_idx integer;
    host_part text;
    tail text;
    port_text text;
    port_num integer;
    had_trailing_dot boolean;
    parsed_ip inet;
    norm_host text;
    norm_path text;
BEGIN
    trimmed := btrim(raw_url);
    IF trimmed = '' THEN
        RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: base_url cannot be empty' USING ERRCODE = '23514';
    END IF;
    IF trimmed ~ '[[:space:][:cntrl:]\\?#%]' THEN
        RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: disallowed whitespace, control, or reserved character' USING ERRCODE = '23514';
    END IF;

    IF lower(trimmed) ~ '^https://' THEN
        scheme := 'https';
        rest := substr(trimmed, 9);
    ELSIF lower(trimmed) ~ '^http://' THEN
        scheme := 'http';
        rest := substr(trimmed, 8);
    ELSE
        RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: scheme must be http or https' USING ERRCODE = '23514';
    END IF;

    slash_idx := strpos(rest, '/');
    IF slash_idx = 0 THEN
        authority := rest;
        raw_path := '';
    ELSE
        authority := substr(rest, 1, slash_idx - 1);
        raw_path := substr(rest, slash_idx);
    END IF;

    IF authority = '' OR strpos(authority, '@') > 0 THEN
        RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: empty authority or embedded userinfo is forbidden' USING ERRCODE = '23514';
    END IF;

    IF left(authority, 1) = '[' THEN
        bracket_end := strpos(authority, ']');
        IF bracket_end <= 2 THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: malformed IPv6 host brackets' USING ERRCODE = '23514';
        END IF;
        host_part := substr(authority, 2, bracket_end - 2);
        tail := substr(authority, bracket_end + 1);
        IF tail = '' THEN
            port_text := NULL;
        ELSIF left(tail, 1) = ':' THEN
            port_text := substr(tail, 2);
        ELSE
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid trailing characters after IPv6 host' USING ERRCODE = '23514';
        END IF;
        IF strpos(host_part, ':') = 0 OR strpos(host_part, '.') > 0 OR host_part !~ '^[0-9A-Fa-f:]+$' THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid IPv6 host literal' USING ERRCODE = '23514';
        END IF;
        BEGIN
            parsed_ip := host_part::inet;
        EXCEPTION WHEN invalid_text_representation THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: unparseable IPv6 host literal' USING ERRCODE = '23514';
        END;
        IF family(parsed_ip) <> 6 OR masklen(parsed_ip) <> 128 OR (parsed_ip <<= '::ffff:0:0/96'::inet) THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid or IPv4-mapped IPv6 host' USING ERRCODE = '23514';
        END IF;
        norm_host := '[' || host(parsed_ip) || ']';
    ELSE
        colon_idx := strpos(authority, ':');
        IF colon_idx = 0 THEN
            host_part := authority;
            port_text := NULL;
        ELSE
            host_part := substr(authority, 1, colon_idx - 1);
            port_text := substr(authority, colon_idx + 1);
        END IF;
        IF host_part = '' THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: empty host' USING ERRCODE = '23514';
        END IF;
        host_part := lower(host_part);
        had_trailing_dot := (right(host_part, 1) = '.');
        IF had_trailing_dot THEN
            host_part := left(host_part, length(host_part) - 1);
        END IF;
        IF host_part = '' THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: empty host' USING ERRCODE = '23514';
        END IF;
        IF host_part ~ '^[0-9.]+$' THEN
            IF had_trailing_dot THEN
                RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: trailing dot not allowed on IPv4 literal' USING ERRCODE = '23514';
            END IF;
            IF host_part !~ '^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}$' THEN
                RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid IPv4 literal format' USING ERRCODE = '23514';
            END IF;
            BEGIN
                parsed_ip := host_part::inet;
            EXCEPTION WHEN invalid_text_representation THEN
                RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: unparseable IPv4 literal' USING ERRCODE = '23514';
            END;
            IF family(parsed_ip) <> 4 OR masklen(parsed_ip) <> 32 THEN
                RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid IPv4 host' USING ERRCODE = '23514';
            END IF;
            norm_host := host(parsed_ip);
        ELSE
            IF host_part !~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$' THEN
                RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid hostname format' USING ERRCODE = '23514';
            END IF;
            norm_host := host_part;
        END IF;
    END IF;

    IF port_text IS NOT NULL THEN
        IF port_text !~ '^[1-9][0-9]{0,4}$' THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: invalid port format' USING ERRCODE = '23514';
        END IF;
        port_num := port_text::integer;
        IF port_num < 1 OR port_num > 65535 THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: port out of range' USING ERRCODE = '23514';
        END IF;
        IF (scheme = 'http' AND port_num = 80) OR (scheme = 'https' AND port_num = 443) THEN
            port_text := NULL;
        END IF;
    END IF;

    norm_path := regexp_replace(raw_path, '/+$', '');
    IF norm_path <> '' THEN
        IF strpos(norm_path, '//') > 0 OR norm_path ~ '(^|/)\.\.?(/|$)' THEN
            RAISE EXCEPTION 'INVALID_RAGFLOW_BASE_URL: empty or dot path segment is forbidden' USING ERRCODE = '23514';
        END IF;
    END IF;

    IF port_text IS NOT NULL THEN
        RETURN scheme || '://' || norm_host || ':' || port_text || norm_path;
    END IF;
    RETURN scheme || '://' || norm_host || norm_path;
END $$;
REVOKE ALL ON FUNCTION normalize_ragflow_base_url(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION normalize_ragflow_base_url(text) TO app_role;

CREATE TABLE ragflow_tenant_dataset (
    tenant_id uuid NOT NULL REFERENCES tenant,
    instance_id text NOT NULL CHECK (instance_id = btrim(instance_id) AND instance_id <> ''),
    dataset_id text NOT NULL CHECK (dataset_id = btrim(dataset_id) AND dataset_id <> ''),
    isolation_mode text NOT NULL CHECK (isolation_mode IN ('DEDICATED_DATASET','DEDICATED_INSTANCE')),
    credential_ref text NOT NULL CHECK (credential_ref = btrim(credential_ref) AND credential_ref <> ''),
    base_url text NOT NULL CHECK (base_url = normalize_ragflow_base_url(base_url)),
    embedding_model text NOT NULL CHECK (btrim(embedding_model) <> ''),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, instance_id, dataset_id),
    UNIQUE (instance_id, dataset_id),
    UNIQUE (base_url, dataset_id),
    UNIQUE (tenant_id, instance_id, dataset_id, base_url)
);
CREATE UNIQUE INDEX ragflow_dedicated_instance_unique
    ON ragflow_tenant_dataset(instance_id)
    WHERE isolation_mode = 'DEDICATED_INSTANCE';
CREATE UNIQUE INDEX ragflow_dedicated_credential_unique
    ON ragflow_tenant_dataset(credential_ref)
    WHERE isolation_mode = 'DEDICATED_INSTANCE';
CREATE UNIQUE INDEX ragflow_dedicated_endpoint_unique
    ON ragflow_tenant_dataset(base_url)
    WHERE isolation_mode = 'DEDICATED_INSTANCE';
-- 涵蓋實體端點＋dataset 唯一歸屬、正規化端點不可變、單一 instance_id 綁定單一端點、以及混合模式隔離（雙向 INSERT 與 UPDATE）：
-- 0) UPDATE 不得變更正規化 base_url（等價正規化輸入仍正規化至 OLD.base_url 可通過；端點遷移須停用舊 mapping 並另建新 mapping，憑證輪替仍可原地更新 credential_ref）；
-- 1) 同一正規化 (base_url, dataset_id) 禁止跨租戶或同租戶以不同 instance_id 重複登記；
-- 2) 同一 instance_id 禁止對應不同正規化 base_url；
-- 3) 任一側為 DEDICATED_INSTANCE 時，不得共用同一 instance_id、credential_ref 或正規化 base_url。
-- 使用 SECURITY DEFINER 避免 RLS 隱藏其他租戶列，並以排序後的 advisory lock 防止並行死結；
-- 兩租戶皆採 DEDICATED_DATASET 且同端點不同 dataset_id，或不同實體端點同名 dataset_id 時皆合法放行。
CREATE FUNCTION guard_ragflow_tenant_dataset_isolation()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    lock_keys bigint[];
    lock_key bigint;
BEGIN
    NEW.base_url := normalize_ragflow_base_url(NEW.base_url);
    IF TG_OP = 'UPDATE' AND NEW.base_url IS DISTINCT FROM OLD.base_url THEN
        RAISE EXCEPTION 'RAGFLOW_ENDPOINT_IMMUTABLE: canonical base_url of a registered dataset mapping is immutable; register a new mapping for migration'
            USING ERRCODE = '23514';
    END IF;
    lock_keys := ARRAY[
        hashtextextended('ragflow_credential:' || NEW.credential_ref, 0),
        hashtextextended('ragflow_instance:' || NEW.instance_id, 0),
        hashtextextended('ragflow_endpoint:' || NEW.base_url, 0)
    ];
    IF TG_OP = 'UPDATE' THEN
        lock_keys := lock_keys || ARRAY[
            hashtextextended('ragflow_credential:' || OLD.credential_ref, 0),
            hashtextextended('ragflow_instance:' || OLD.instance_id, 0),
            hashtextextended('ragflow_endpoint:' || OLD.base_url, 0)
        ];
    END IF;
    FOR lock_key IN
        SELECT DISTINCT k FROM unnest(lock_keys) AS t(k) ORDER BY k
    LOOP
        PERFORM pg_advisory_xact_lock(lock_key);
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM ragflow_tenant_dataset r
        WHERE (TG_OP = 'INSERT' OR (r.tenant_id, r.instance_id, r.dataset_id) IS DISTINCT FROM (OLD.tenant_id, OLD.instance_id, OLD.dataset_id))
          AND (
              (r.base_url = NEW.base_url AND r.dataset_id = NEW.dataset_id)
              OR
              (r.instance_id = NEW.instance_id AND r.base_url <> NEW.base_url)
              OR
              ((NEW.isolation_mode = 'DEDICATED_INSTANCE' OR r.isolation_mode = 'DEDICATED_INSTANCE')
               AND (
                   r.instance_id = NEW.instance_id
                   OR r.credential_ref = NEW.credential_ref
                   OR r.base_url = NEW.base_url
               ))
          )
    ) THEN
        RAISE EXCEPTION 'RAGFLOW_ISOLATION_CONFLICT: physical dataset endpoint or dedicated instance/credential/endpoint cannot be shared across tenants or mixed isolation modes'
            USING ERRCODE = '23505';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_ragflow_tenant_dataset_isolation() FROM PUBLIC;
CREATE TRIGGER ragflow_tenant_dataset_isolation_guard
    BEFORE INSERT OR UPDATE ON ragflow_tenant_dataset
    FOR EACH ROW EXECUTE FUNCTION guard_ragflow_tenant_dataset_isolation();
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

-- 供檢索端（含 VIEWER）驗證該來源版本具備有效之衍生索引同意（allow_derivation = true），不暴露 source_consent 證據。
CREATE FUNCTION ragflow_source_index_allowed(source_key uuid, version_no integer, intended text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM source_consent c
        JOIN store_membership m ON c.tenant_id = m.tenant_id
        WHERE c.tenant_id = current_setting('app.tenant_id')::uuid
          AND m.login_role = session_user
          AND m.actor_id = current_setting('app.actor_id')::uuid
          AND m.granted_at <= statement_timestamp()
          AND m.revoked_at IS NULL
          AND (m.expires_at IS NULL OR m.expires_at > statement_timestamp())
          AND c.source_version_id = source_key
          AND c.revision = version_no
          AND c.purpose = intended
          AND c.allowed_until > clock_timestamp()
          AND c.allow_derivation = true
          AND NOT EXISTS (
              SELECT 1 FROM source_version n
              WHERE n.tenant_id = c.tenant_id
                AND n.id = source_key
                AND n.revision > version_no
          )
    )
$$;
REVOKE ALL ON FUNCTION ragflow_source_index_allowed(uuid, integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ragflow_source_index_allowed(uuid, integer, text) TO app_role;

CREATE TABLE ragflow_document_sync (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    revision integer NOT NULL,
    instance_id text NOT NULL,
    dataset_id text NOT NULL,
    base_url text NOT NULL CHECK (base_url = normalize_ragflow_base_url(base_url)),
    operation_key text NOT NULL CHECK (btrim(operation_key) <> ''),
    upload_state text NOT NULL DEFAULT 'UPLOADED' CHECK (upload_state IN ('DISPATCHING','UPLOADED','UNKNOWN','FAILED')),
    metadata_synced boolean NOT NULL DEFAULT false,
    parse_state text NOT NULL DEFAULT 'NOT_REQUESTED' CHECK (parse_state IN ('NOT_REQUESTED','DISPATCHING','SCHEDULED','UNKNOWN','FAILED','DONE')),
    parse_attempt integer NOT NULL DEFAULT 0 CHECK (parse_attempt >= 0),
    reconcile_version bigint NOT NULL DEFAULT 0 CHECK (reconcile_version >= 0),
    ragflow_document_id text CHECK (ragflow_document_id IS NULL OR btrim(ragflow_document_id) <> ''),
    store_id uuid NOT NULL,
    channel text NOT NULL CHECK (channel IN ('LINE','WEB','EMAIL','VOICE')),
    service_id text NOT NULL CHECK (btrim(service_id) <> ''),
    language text NOT NULL CHECK (btrim(language) <> ''),
    purpose text NOT NULL CHECK (purpose IN ('POLICY','FAQ')),
    source_context_purpose text NOT NULL CHECK (source_context_purpose IN ('guest_terms','internal_note')),
    visibility text NOT NULL CHECK (visibility IN ('traveler_visible','internal','restricted')),
    source_mode text NOT NULL DEFAULT 'local' CHECK (source_mode IN ('local','web')),
    snapshot_verified boolean NOT NULL DEFAULT true,
    snapshot_size integer CHECK (snapshot_size IS NULL OR snapshot_size > 0),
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
    CHECK ((upload_state = 'UPLOADED') = (ragflow_document_id IS NOT NULL)),
    CHECK (parse_state = 'NOT_REQUESTED' OR (upload_state = 'UPLOADED' AND ragflow_document_id IS NOT NULL)),
    CHECK (parse_attempt = 0 OR (upload_state = 'UPLOADED' AND ragflow_document_id IS NOT NULL)),
    CHECK (parse_state NOT IN ('DISPATCHING', 'UNKNOWN') OR parse_attempt >= 1),
    CHECK (reconcile_version = 0 OR (upload_state = 'UPLOADED' AND ragflow_document_id IS NOT NULL)),
    CHECK (NOT metadata_synced OR (upload_state = 'UPLOADED' AND ragflow_document_id IS NOT NULL)),
    CHECK (
        index_state <> 'INDEXED'
        OR (
            upload_state = 'UPLOADED'
            AND metadata_synced = true
            AND parse_state = 'DONE'
            AND snapshot_verified = true
            AND reconcile_version >= 1
            AND ragflow_document_id IS NOT NULL
            AND indexed_dataset_id IS NOT NULL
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
    UNIQUE (tenant_id, operation_key),
    UNIQUE (instance_id, dataset_id, ragflow_document_id),
    UNIQUE (base_url, dataset_id, ragflow_document_id),
    FOREIGN KEY (tenant_id, source_id, revision) REFERENCES source_version (tenant_id, id, revision),
    FOREIGN KEY (tenant_id, instance_id, dataset_id, base_url) REFERENCES ragflow_tenant_dataset (tenant_id, instance_id, dataset_id, base_url),
    FOREIGN KEY (tenant_id, approval_id) REFERENCES approval_record (tenant_id, id)
);
CREATE FUNCTION guard_ragflow_document_sync_endpoint()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    NEW.base_url := normalize_ragflow_base_url(NEW.base_url);
    IF TG_OP = 'UPDATE' AND (
        NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.instance_id IS DISTINCT FROM OLD.instance_id
        OR NEW.dataset_id IS DISTINCT FROM OLD.dataset_id
        OR NEW.base_url IS DISTINCT FROM OLD.base_url
        OR NEW.operation_key IS DISTINCT FROM OLD.operation_key
    ) THEN
        RAISE EXCEPTION 'RAGFLOW_SYNC_ENDPOINT_IMMUTABLE: physical endpoint binding on ragflow_document_sync is immutable'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_ragflow_document_sync_endpoint() FROM PUBLIC;
CREATE TRIGGER ragflow_document_sync_endpoint_guard
    BEFORE INSERT OR UPDATE ON ragflow_document_sync
    FOR EACH ROW EXECUTE FUNCTION guard_ragflow_document_sync_endpoint();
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

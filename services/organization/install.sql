-- 緊接 0014，由遷移身分安裝。既有成員預設僅能檢視。
BEGIN;
ALTER TABLE store_membership ADD COLUMN store_role text NOT NULL DEFAULT 'VIEWER'
    CHECK (store_role IN ('VIEWER','OPERATOR','MANAGER'));

CREATE TABLE scope_event (
    tenant_id uuid NOT NULL REFERENCES tenant,
    seq bigint GENERATED ALWAYS AS IDENTITY,
    actor_id uuid NOT NULL,
    action text NOT NULL,
    subject uuid NOT NULL,
    detail jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,seq)
);
CREATE TABLE source_consent (
    tenant_id uuid NOT NULL,
    source_version_id uuid NOT NULL,
    revision integer NOT NULL,
    purpose text NOT NULL,
    evidence_ref text NOT NULL CHECK (btrim(evidence_ref)<>''),
    allowed_until timestamptz NOT NULL,
    retain_until timestamptz NOT NULL CHECK (retain_until >= allowed_until),
    retention_basis text NOT NULL CHECK (retention_basis IN ('LEGAL','BUSINESS')),
    allow_export boolean NOT NULL,
    allow_derivation boolean NOT NULL,
    PRIMARY KEY (tenant_id,source_version_id,revision),
    FOREIGN KEY (tenant_id,source_version_id,revision) REFERENCES source_version
);
CREATE TABLE support_ticket (
    tenant_id uuid NOT NULL,
    approval_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    login_role name NOT NULL,
    account_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id,approval_id),
    FOREIGN KEY (tenant_id,approval_id) REFERENCES approval_record,
    FOREIGN KEY (tenant_id,account_id) REFERENCES source_account
);
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['scope_event','source_consent','support_ticket'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY member_read ON %I FOR SELECT TO app_role USING
            (EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=%I.tenant_id
                     AND m.store_role=''MANAGER''))',t,t);
        EXECUTE format('CREATE POLICY manager_write ON %I FOR INSERT TO app_role WITH CHECK
            (EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=%I.tenant_id
                     AND m.store_role=''MANAGER''))',t,t);
        EXECUTE format('GRANT SELECT,INSERT ON %I TO app_role',t);
        EXECUTE format('CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON %I
                        FOR EACH ROW EXECUTE FUNCTION forbid_update_delete()',t);
    END LOOP;
END $$;
CREATE POLICY consent_retention ON source_consent AS RESTRICTIVE FOR SELECT TO app_role
    USING (retain_until>statement_timestamp());
-- 一般成員只取得允許判定，不讀同意證據。
CREATE FUNCTION source_allowed(source_key uuid, version_no integer, intended text, use_kind text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT EXISTS (SELECT FROM source_consent c JOIN store_membership m ON c.tenant_id=m.tenant_id
        WHERE c.tenant_id=current_setting('app.tenant_id')::uuid AND m.login_role=session_user
          AND m.actor_id=current_setting('app.actor_id')::uuid AND m.granted_at<=statement_timestamp()
          AND m.revoked_at IS NULL AND (m.expires_at IS NULL OR m.expires_at>statement_timestamp())
          AND c.source_version_id=source_key AND c.revision=version_no AND c.purpose=intended
          AND c.allowed_until>clock_timestamp()
          AND (use_kind='READ' OR (use_kind='EXPORT' AND c.allow_export AND m.store_role='MANAGER')
               OR (use_kind='DERIVE' AND c.allow_derivation AND m.store_role IN ('MANAGER','OPERATOR')))
          AND NOT EXISTS (SELECT FROM source_version n WHERE n.tenant_id=c.tenant_id
                          AND n.id=source_key AND n.revision>version_no))
$$;
REVOKE ALL ON FUNCTION source_allowed FROM PUBLIC;
GRANT EXECUTE ON FUNCTION source_allowed TO app_role;
CREATE POLICY record_action ON scope_event FOR INSERT TO app_role WITH CHECK
    (EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=scope_event.tenant_id
             AND m.actor_id=scope_event.actor_id));

-- 僅回傳本店名冊。權限屆期的責任由主管接續，不暴露資料庫登入名。
CREATE FUNCTION store_roster() RETURNS TABLE(member uuid, role_name text, deadline timestamptz, active boolean)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT m.actor_id,m.store_role,m.expires_at,
           m.revoked_at IS NULL AND (m.expires_at IS NULL OR m.expires_at>statement_timestamp())
    FROM store_membership m
    WHERE m.tenant_id=current_setting('app.tenant_id')::uuid AND m.granted_at<=statement_timestamp()
      AND EXISTS (SELECT FROM store_membership g WHERE g.tenant_id=m.tenant_id
                  AND g.actor_id=current_setting('app.actor_id')::uuid AND g.login_role=session_user
                  AND g.store_role='MANAGER' AND g.revoked_at IS NULL AND g.granted_at<=statement_timestamp()
                  AND (g.expires_at IS NULL OR g.expires_at>statement_timestamp()))
    ORDER BY m.granted_at DESC
$$;
REVOKE ALL ON FUNCTION store_roster FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_roster TO app_role;

-- app_role 本身不能寫入成員表。僅能管理本店其他人，授權不沿用舊版本。
CREATE FUNCTION change_member(target uuid, login name, new_role text, deadline timestamptz)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE store uuid := current_setting('app.tenant_id')::uuid;
        manager uuid := current_setting('app.actor_id')::uuid;
        ts timestamptz;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('authorization:' || store::text,0));
    ts := clock_timestamp();
    IF manager=target OR NOT EXISTS (SELECT FROM store_membership WHERE
        tenant_id=store AND actor_id=manager AND login_role=session_user AND store_role='MANAGER'
        AND revoked_at IS NULL AND granted_at<=ts AND (expires_at IS NULL OR expires_at>ts))
    THEN RAISE insufficient_privilege; END IF;
    UPDATE store_membership SET revoked_at=greatest(ts,granted_at)
        WHERE tenant_id=store AND actor_id=target AND revoked_at IS NULL;
    IF new_role IS NOT NULL THEN
        INSERT INTO store_membership(tenant_id,actor_id,login_role,granted_at,expires_at,store_role)
            VALUES(store,target,login,ts,deadline,new_role);
    END IF;
    INSERT INTO scope_event(tenant_id,actor_id,action,subject,detail)
        VALUES(store,manager,'MEMBER',target,jsonb_build_object('role',new_role,'expires',deadline,'login',login));
END $$;
REVOKE ALL ON FUNCTION change_member FROM PUBLIC;
GRANT EXECUTE ON FUNCTION change_member TO app_role;

-- 支援人員不取得 store_membership。唯一允許的資料是指定連接的渠道與最近檢查時間。
CREATE FUNCTION support_action(ticket uuid, action_name text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE store uuid := current_setting('app.tenant_id')::uuid;
        actor uuid := current_setting('app.actor_id')::uuid;
        entry support_ticket;
        last_action text;
        result jsonb := '{}';
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('authorization:' || store::text,0));
    SELECT * INTO entry FROM support_ticket WHERE tenant_id=store AND approval_id=ticket
        AND actor_id=actor AND login_role=session_user;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
    SELECT action INTO last_action FROM scope_event WHERE tenant_id=store AND subject=ticket
        AND action IN ('ENTER','INSPECT','EXIT') ORDER BY seq DESC LIMIT 1;
    IF action_name='ENTER' AND last_action IS NULL THEN NULL;
    ELSIF action_name IN ('INSPECT','EXIT') AND last_action IN ('ENTER','INSPECT') THEN NULL;
    ELSE RAISE insufficient_privilege; END IF;
    IF action_name<>'EXIT' AND (entry.expires_at<=clock_timestamp() OR NOT EXISTS (
        SELECT FROM approval_record a JOIN decision_request d ON d.tenant_id=a.tenant_id
            AND d.id=a.decision_id AND d.revision=a.reviewed_revision
        WHERE a.tenant_id=store AND a.id=ticket AND d.status='APPROVED'
          AND d.decision_type='SUPPORT_ACCESS' AND a.policy_version='support-v1'
          AND EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=store
                      AND m.actor_id=(a.approved_by->>'actor_id')::uuid AND m.store_role='MANAGER'
                      AND m.granted_at<=a.approved_at AND m.revoked_at IS NULL
                      AND (m.expires_at IS NULL OR m.expires_at>clock_timestamp()))
          AND a.expires_at>clock_timestamp() AND d.expires_at>clock_timestamp()
          AND a.approved_payload->'subject'->>'actor_id'=actor::text
          AND a.approved_payload->'target_id'->>'id'=entry.account_id::text
          AND a.scope_manifest->0->>'account'=session_user::text
          AND a.approved_payload->>'operation'='support.inspect'
          AND a.approved_payload->>'purpose'='CONNECTION_DIAGNOSTICS'
          AND NOT EXISTS (SELECT FROM decision_request n WHERE n.tenant_id=store AND n.id=d.id
                          AND n.revision>d.revision)
          AND NOT EXISTS (SELECT FROM approval_revocation r WHERE r.tenant_id=store
                          AND r.approval_id=ticket AND r.effective_at<=clock_timestamp())
    )) THEN RAISE insufficient_privilege; END IF;
    IF action_name='INSPECT' THEN
        SELECT jsonb_build_object('channel',s.channel,'checked_at',max(c.checked_at)) INTO result
        FROM source_account s LEFT JOIN capability_evidence c ON c.tenant_id=s.tenant_id AND c.account_id=s.id
        WHERE s.tenant_id=store AND s.id=entry.account_id GROUP BY s.channel;
    END IF;
    INSERT INTO scope_event(tenant_id,actor_id,action,subject,detail)
        VALUES(store,actor,action_name,ticket,jsonb_build_object('account',entry.account_id));
    RETURN result;
END $$;
REVOKE ALL ON FUNCTION support_action FROM PUBLIC;
GRANT EXECUTE ON FUNCTION support_action TO app_role;

-- 僅依同租戶批准紀錄查核原批准主管仍具本店有效主管資格並回傳布林值，不開放名冊或放寬 RLS。
CREATE FUNCTION approval_manager_retained(approval_key uuid)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM store_membership caller
        JOIN approval_record a
          ON a.tenant_id = caller.tenant_id
         AND a.id = approval_key
        JOIN decision_request d
          ON d.tenant_id = a.tenant_id
         AND d.id = a.decision_id
         AND d.revision = a.reviewed_revision
        JOIN store_membership approver
          ON approver.tenant_id = a.tenant_id
         AND approver.actor_id::text = a.approved_by->>'actor_id'
        WHERE caller.tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
          AND caller.actor_id = nullif(current_setting('app.actor_id', true), '')::uuid
          AND caller.login_role = session_user
          AND caller.store_role IN ('MANAGER', 'OPERATOR')
          AND caller.granted_at <= clock_timestamp()
          AND caller.revoked_at IS NULL
          AND (caller.expires_at IS NULL OR caller.expires_at > clock_timestamp())
          AND a.approved_by->>'actor_kind' = 'EMPLOYEE'
          AND d.status = 'APPROVED'
          AND (a.expires_at IS NULL OR a.expires_at > clock_timestamp())
          AND (d.expires_at IS NULL OR d.expires_at > clock_timestamp())
          AND NOT EXISTS (
              SELECT FROM decision_request n
              WHERE n.tenant_id = a.tenant_id
                AND n.id = a.decision_id
                AND n.revision > a.reviewed_revision
          )
          AND NOT EXISTS (
              SELECT FROM approval_revocation r
              WHERE r.tenant_id = a.tenant_id
                AND r.approval_id = a.id
                AND r.effective_at <= clock_timestamp()
          )
          AND approver.store_role = 'MANAGER'
          AND approver.granted_at <= a.approved_at
          AND approver.granted_at <= clock_timestamp()
          AND approver.revoked_at IS NULL
          AND (approver.expires_at IS NULL OR approver.expires_at > clock_timestamp())
    )
$$;
REVOKE ALL ON FUNCTION approval_manager_retained(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION approval_manager_retained(uuid) TO app_role;
COMMIT;

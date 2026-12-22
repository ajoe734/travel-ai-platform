BEGIN;

-- 事件維持唯一來源。正文和同一逐字稿的音訊各自保留，絕不儲存播放網址。
CREATE TABLE conversation_content (
    tenant_id uuid, event_id uuid, kind text CHECK (kind IN ('TEXT','AUDIO')),
    payload bytea NOT NULL CHECK (octet_length(payload)>0),
    payload_hash text GENERATED ALWAYS AS (encode(sha256(payload),'hex')) STORED,
    retain_until timestamptz NOT NULL CHECK (isfinite(retain_until)),
    redacted_at timestamptz,
    PRIMARY KEY (tenant_id,event_id,kind),
    FOREIGN KEY (tenant_id,event_id) REFERENCES conversation_event
);

-- 由受信任的政策管理端核發及撤回。app_role 只能查自己的有效授權，不能自行核發。
CREATE TABLE conversation_content_grant (
    tenant_id uuid, event_id uuid, kind text, actor_id uuid, consent_id uuid,
    valid_from timestamptz NOT NULL, valid_until timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (valid_until>valid_from AND isfinite(valid_until)),
    PRIMARY KEY (tenant_id,event_id,kind,actor_id,consent_id),
    FOREIGN KEY (tenant_id,event_id,kind) REFERENCES conversation_content,
    FOREIGN KEY (tenant_id,consent_id) REFERENCES customer_consent
);
CREATE TABLE conversation_consent_revocation (
    tenant_id uuid, consent_id uuid, revoked_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (tenant_id,consent_id),
    FOREIGN KEY (tenant_id,consent_id) REFERENCES customer_consent
);
CREATE INDEX conversation_content_ref_lookup ON conversation_event
    (tenant_id, (envelope#>>'{content_ref,id}'));

ALTER TABLE conversation_content_grant ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_content_grant FORCE ROW LEVEL SECURITY;
CREATE POLICY own_live_grant ON conversation_content_grant FOR SELECT TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=conversation_content_grant.tenant_id
            AND m.actor_id=conversation_content_grant.actor_id)
    AND revoked_at IS NULL AND valid_from<=statement_timestamp() AND valid_until>statement_timestamp()
);
ALTER TABLE conversation_consent_revocation ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_consent_revocation FORCE ROW LEVEL SECURITY;
CREATE POLICY store_scope ON conversation_consent_revocation TO app_role USING (
    EXISTS (SELECT FROM store_membership m WHERE m.tenant_id=conversation_consent_revocation.tenant_id)
);
GRANT SELECT ON conversation_content_grant,conversation_consent_revocation TO app_role;

ALTER TABLE conversation_content ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_content FORCE ROW LEVEL SECURITY;
GRANT INSERT (tenant_id,event_id,kind,payload,retain_until), SELECT ON conversation_content TO app_role;
CREATE POLICY retained_event ON conversation_content FOR INSERT TO app_role WITH CHECK (
    EXISTS (SELECT FROM conversation_event e
            WHERE (e.tenant_id,e.id)=(conversation_content.tenant_id,conversation_content.event_id)
              AND e.case_id IS NOT NULL AND e.envelope->>'retention'='RETAINED'
              AND e.envelope#>>'{content_ref,id}' IS NOT NULL
              AND e.envelope#>>'{content_ref,tenant_id}'=e.tenant_id::text
              AND e.event_type IN ('INBOUND_MESSAGE','AI_RESPONSE','HUMAN_RESPONSE','TRANSCRIPT')
              AND (kind='TEXT' OR e.event_type='TRANSCRIPT'))
);

-- 授權精確至單一事件、媒體種類、用途及實際位元組。共用引用有歧義時一律拒絕。
CREATE POLICY live_content ON conversation_content FOR SELECT TO app_role USING (
    redacted_at IS NULL AND retain_until>statement_timestamp()
    AND EXISTS (
        SELECT FROM conversation_content_grant g
        JOIN conversation_event e ON (e.tenant_id,e.id)=(g.tenant_id,g.event_id)
        JOIN customer_consent c ON (c.tenant_id,c.id,c.case_id)=(g.tenant_id,g.consent_id,e.case_id)
        JOIN channel_session s ON (s.tenant_id,s.id)=(e.tenant_id,e.session_id)
        WHERE (g.tenant_id,g.event_id,g.kind)=
              (conversation_content.tenant_id,conversation_content.event_id,conversation_content.kind)
          AND (s.case_id IS NULL OR s.case_id=e.case_id)
          -- 來源若綁定驗身證據，撤回或換版後不可藉工作台重讀舊身分內容。
          AND (e.grant_id IS NULL OR EXISTS (
              SELECT FROM session_grant source JOIN identity_link l
                ON (l.tenant_id,l.id,l.revision)=(source.tenant_id,source.link_id,source.revision)
              WHERE (source.tenant_id,source.id)=(e.tenant_id,e.grant_id)
                AND source.verified_at<=statement_timestamp() AND source.expires_at>statement_timestamp()
                AND l.status='VERIFIED' AND l.proof_id=source.proof_id
                AND NOT EXISTS (SELECT FROM identity_link newer
                                WHERE (newer.tenant_id,newer.id)=(l.tenant_id,l.id)
                                  AND newer.revision>l.revision)))
          AND c.target_type='CONVERSATION_'||g.kind AND c.target_id=e.id
          AND c.target_revision=e.sequence AND c.target_hash=conversation_content.payload_hash
          AND c.purpose=current_setting('app.content_purpose',true) AND btrim(c.purpose)<>''
          AND c.issued_at<=statement_timestamp() AND c.expires_at>statement_timestamp()
          AND (e.consent_id IS NULL OR e.consent_id=c.id)
          AND (s.consent_id IS NULL OR s.consent_id=c.id)
          AND NOT EXISTS (SELECT FROM conversation_consent_revocation r
                          WHERE (r.tenant_id,r.consent_id)=(c.tenant_id,c.id))
          AND NOT EXISTS (SELECT FROM conversation_event other
                          WHERE other.tenant_id=e.tenant_id AND other.id<>e.id
                            AND other.envelope#>>'{content_ref,id}'=e.envelope#>>'{content_ref,id}')
          AND (g.kind='TEXT' OR EXISTS (
              SELECT FROM voice_session v
              WHERE (v.tenant_id,v.id,v.case_id)=(e.tenant_id,s.voice_id,e.case_id)
                AND v.recording_status='RECORDING'
                AND v.recording_policy @> '{"recording":true}'::jsonb
                AND v.recording_policy - 'recording' - 'notice_version'='{}'::jsonb
                AND (NOT v.recording_policy ? 'notice_version' OR
                     (jsonb_typeof(v.recording_policy->'notice_version')='string'
                      AND v.recording_policy->>'notice_version' ~ '[^[:space:]]'))))
    )
);
COMMIT;

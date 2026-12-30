"""受管內容只在 full_v1.store_transaction 內使用，事件是所有歸屬欄位的唯一來源。"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import re
from uuid import UUID

from services.conversations.inbound import _canonical_hash


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _is_uuid(value) -> bool:
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def _is_sha256(value) -> bool:
    return type(value) is str and bool(_SHA256_RE.fullmatch(value))


@dataclass(frozen=True, kw_only=True)
class ContentKey:
    tenant_id: str
    thread_id: str
    case_id: str
    session_id: str
    event_id: str
    content_ref: str
    content_hash: str

    def valid(self):
        return all(_is_uuid(value) for value in (
            self.tenant_id, self.thread_id, self.case_id, self.session_id, self.event_id,
            self.content_ref,
        )) and _is_sha256(self.content_hash)


_RETAINED_MANAGED_EVENT = """
    e.case_id IS NOT NULL
    AND e.envelope#>>'{content_ref,tenant_id}'=e.tenant_id::text
    AND e.envelope->>'retention'='RETAINED'
    AND e.event_type IN ('INBOUND_MESSAGE','AI_RESPONSE','HUMAN_RESPONSE','TRANSCRIPT')
"""

_MATCH = """
    (e.tenant_id,e.thread_id,e.case_id,e.session_id,e.id)=
    (%(tenant_id)s,%(thread_id)s,%(case_id)s,%(session_id)s,%(event_id)s)
    AND e.envelope#>>'{content_ref,id}'=%(content_ref)s
    AND e.envelope->>'content_hash'=%(content_hash)s
    AND """ + _RETAINED_MANAGED_EVENT


def resolve_content_key(
    conn,
    *,
    tenant_id: str,
    thread_id: str,
    event_id: str,
    case_id: str | None = None,
    session_id: str | None = None,
    content_ref: str | None = None,
    content_hash: str | None = None,
) -> ContentKey | None:
    """在 full_v1.store_transaction 內由受管事件定位唯一的 ContentKey。

    只接受已驗身的租戶與事件定位條件，不接受前端自填授權、用途或 ContentKey。
    任何欄位不符、跨店錯案錯事件、共用引用歧義、成員撤權或非 read committed
    快照一律回傳 None。實際正文與錄音授權仍統一由 content_access 與 PG RLS 判定。
    """
    if not all(_is_uuid(value) for value in (tenant_id, thread_id, event_id)):
        return None
    if any(value is not None and not _is_uuid(value) for value in (case_id, session_id, content_ref)):
        return None
    if content_hash is not None and not _is_sha256(content_hash):
        return None
    iso = conn.execute("SHOW transaction_isolation").fetchone()
    if not iso or iso[0] != "read committed":
        return None
    row = conn.execute("""
        SELECT e.tenant_id::text,
               e.thread_id::text,
               e.case_id::text,
               e.session_id::text,
               e.id::text,
               e.envelope#>>'{content_ref,id}',
               e.envelope->>'content_hash'
        FROM conversation_event e
        JOIN tenant t
          ON t.id = e.tenant_id AND t.organization_id IS NOT NULL
        JOIN thread_case tc
          ON (tc.tenant_id, tc.thread_id, tc.case_id) = (e.tenant_id, e.thread_id, e.case_id)
        JOIN channel_session s
          ON (s.tenant_id, s.id, s.thread_id) = (e.tenant_id, e.session_id, e.thread_id)
        WHERE current_user = 'app_role'
          AND e.tenant_id = %(tenant_id)s::uuid
          AND e.tenant_id::text = current_setting('app.tenant_id', true)
          AND nullif(current_setting('app.actor_id', true), '') IS NOT NULL
          AND e.thread_id = %(thread_id)s::uuid
          AND e.id = %(event_id)s::uuid
          AND (s.case_id IS NULL OR s.case_id = e.case_id)
          AND e.envelope#>>'{content_ref,id}' IS NOT NULL
          AND e.envelope->>'content_hash' IS NOT NULL
          AND """ + _RETAINED_MANAGED_EVENT + """
          AND (%(case_id)s::uuid IS NULL OR e.case_id = %(case_id)s::uuid)
          AND (%(session_id)s::uuid IS NULL OR e.session_id = %(session_id)s::uuid)
          AND (%(content_ref)s::text IS NULL OR e.envelope#>>'{content_ref,id}' = %(content_ref)s::text)
          AND (%(content_hash)s::text IS NULL OR e.envelope->>'content_hash' = %(content_hash)s::text)
          AND NOT EXISTS (
              SELECT 1 FROM conversation_event other
              WHERE other.tenant_id = e.tenant_id
                AND other.id <> e.id
                AND other.envelope#>>'{content_ref,id}' = e.envelope#>>'{content_ref,id}'
          )
        """, dict(
        tenant_id=tenant_id,
        thread_id=thread_id,
        event_id=event_id,
        case_id=case_id,
        session_id=session_id,
        content_ref=content_ref,
        content_hash=content_hash,
    )).fetchone()
    if not row or len(row) != 7:
        return None
    key = ContentKey(
        tenant_id=row[0],
        thread_id=row[1],
        case_id=row[2],
        session_id=row[3],
        event_id=row[4],
        content_ref=row[5],
        content_hash=row[6],
    )
    if (not key.valid() or key.tenant_id != tenant_id or key.thread_id != thread_id
            or key.event_id != event_id):
        return None
    if case_id is not None and key.case_id != case_id:
        return None
    if session_id is not None and key.session_id != session_id:
        return None
    if content_ref is not None and key.content_ref != content_ref:
        return None
    if content_hash is not None and key.content_hash != content_hash:
        return None
    return key


def store_content(conn, key: ContentKey, *, content: str | bytes, retain_until: datetime,
                  attachments=()) -> bool:
    """同交易寫入合成或已驗證的文字／錄音。重送不更新原內容或期限，False 表示未新增。

    一般文字是 UTF-8。TextChannelAdapter 的收件雜湊另含 capture 及附件，
    由接收端提供原附件清單。逐字稿的音訊另由獨立同意綁定其位元組雜湊。
    """
    if (type(key) is not ContentKey or not key.valid() or type(content) not in (str, bytes)
            or not content or retain_until.utcoffset() is None):
        raise ValueError("invalid managed content")
    row = conn.execute("""
        SELECT e.event_type,e.visibility,i.raw_hash FROM conversation_event e
        LEFT JOIN inbox_event i ON (i.tenant_id,i.id)=(e.tenant_id,e.inbox_id)
        WHERE """ + _MATCH, vars(key)).fetchone()
    if not row:
        raise ValueError("invalid content binding")
    event_type, visibility, capture_hash = row
    if isinstance(content, str):
        kind, payload = "TEXT", content.encode()
        digest = sha256(payload).hexdigest()
        if event_type == "INBOUND_MESSAGE" and capture_hash and capture_hash != key.content_hash:
            digest = _canonical_hash(dict(capture_hash=capture_hash, text=content,
                                          visibility=visibility, retention="RETAINED",
                                          attachments=list(attachments)))
        if digest != key.content_hash:
            raise ValueError("content hash mismatch")
    elif event_type == "TRANSCRIPT":
        kind, payload = "AUDIO", content
    else:
        raise ValueError("invalid recording binding")
    return conn.execute("""
        INSERT INTO conversation_content (tenant_id,event_id,kind,payload,retain_until)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
        """, (key.tenant_id, key.event_id, kind, payload, retain_until)).rowcount == 1


def _readable_event_ids(
    conn,
    *,
    tenant_id: str,
    thread_id: str,
    event_ids: tuple[str, ...],
    kind: str,
    purpose: str,
) -> frozenset[str]:
    """回傳目前交易內通過 PG 0017 RLS ``live_content`` 核對之可讀事件 ID。

    只選取事件 ID，絕不讀取 ``conversation_content.payload``。用於時間線決定
    是否呈現「查看正文／查看逐字稿」或「載入錄音」按鈕，避免對未保存或無授權
    事件輸出必然失敗的入口；實際讀取時仍須重驗並呼叫 ``_read_authorized``。
    """
    if not event_ids:
        return frozenset()
    if (kind not in ("TEXT", "AUDIO")
            or not _is_uuid(tenant_id) or not _is_uuid(thread_id)
            or any(not _is_uuid(event_id) for event_id in event_ids)
            or type(purpose) is not str or not purpose.strip() or "\x00" in purpose):
        return frozenset()
    iso = conn.execute("SHOW transaction_isolation").fetchone()
    if not iso or iso[0] != "read committed":
        return frozenset()
    conn.execute("SELECT set_config('app.content_purpose', %s, true)", (purpose,))
    try:
        rows = conn.execute("""
            SELECT e.id::text
            FROM conversation_event e
            JOIN conversation_content c
              ON (e.tenant_id, e.id) = (c.tenant_id, c.event_id)
            WHERE current_user = 'app_role'
              AND c.kind = %(kind)s
              AND (%(kind)s = 'TEXT' OR e.event_type = 'TRANSCRIPT')
              AND e.tenant_id = %(tenant_id)s::uuid
              AND e.thread_id = %(thread_id)s::uuid
              AND e.id = ANY(%(event_ids)s::uuid[])
              AND """ + _RETAINED_MANAGED_EVENT + """
              AND NOT EXISTS (
                  SELECT 1 FROM conversation_event other
                  WHERE other.tenant_id = e.tenant_id
                    AND other.id <> e.id
                    AND other.envelope#>>'{content_ref,id}' = e.envelope#>>'{content_ref,id}'
              )
            """,
            dict(tenant_id=tenant_id, thread_id=thread_id, event_ids=list(event_ids), kind=kind),
        ).fetchall()
    finally:
        conn.execute("SELECT set_config('app.content_purpose', '', true)")
    return frozenset(row[0] for row in rows)


def _read_authorized(conn, key: ContentKey, kind: str, purpose: str) -> bytes | None:
    # 每次取得新快照。不可用較早的長交易快照讀回已撤銷的資料。
    if conn.execute("SHOW transaction_isolation").fetchone()[0] != "read committed":
        return None
    conn.execute("SELECT set_config('app.content_purpose', %s, true)", (purpose,))
    row = conn.execute("""
        SELECT c.payload FROM conversation_event e JOIN conversation_content c
          ON (e.tenant_id,e.id)=(c.tenant_id,c.event_id)
        WHERE current_user='app_role' AND c.kind=%(kind)s AND """ + _MATCH,
        dict(vars(key), kind=kind)).fetchone()
    conn.execute("SELECT set_config('app.content_purpose', '', true)")
    return row[0] if row else None

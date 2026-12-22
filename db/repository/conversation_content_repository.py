"""受管內容只在 full_v1.store_transaction 內使用，事件是所有歸屬欄位的唯一來源。"""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import re
from uuid import UUID

from services.conversations.inbound import _canonical_hash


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
        try:
            return all(type(value) is str and str(UUID(value)) == value for value in (
                self.tenant_id, self.thread_id, self.case_id, self.session_id, self.event_id,
                self.content_ref,
            )) and type(self.content_hash) is str and bool(re.fullmatch('[0-9a-f]{64}', self.content_hash))
        except ValueError:
            return False


_MATCH = """
    (e.tenant_id,e.thread_id,e.case_id,e.session_id,e.id)=
    (%(tenant_id)s,%(thread_id)s,%(case_id)s,%(session_id)s,%(event_id)s)
    AND e.envelope#>>'{content_ref,id}'=%(content_ref)s
    AND e.envelope#>>'{content_ref,tenant_id}'=e.tenant_id::text
    AND e.envelope->>'content_hash'=%(content_hash)s
    AND e.envelope->>'retention'='RETAINED'
    AND e.event_type IN ('INBOUND_MESSAGE','AI_RESPONSE','HUMAN_RESPONSE','TRANSCRIPT')
"""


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

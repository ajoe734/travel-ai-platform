"""Tenant-scoped persistence for ENG-10 voice and multimedia continuation."""
from __future__ import annotations

import json
import hashlib
from typing import Any, Callable
from uuid import UUID

import psycopg

from .errors import IdempotencyConflict
from .rows import row_as_dict

_SESSION = ["tenant_id", "id", "case_id", "transport", "provider_session_ref", "status", "recording_policy", "recording_status", "case_owner_revision", "created_at", "updated_at"]


def lock_session_and_case(conn: psycopg.Connection, *, tenant_id: str, session_id: str,
                          shared: bool = False) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """與履約一致，先鎖案件，再鎖通話。唯讀重驗不可升級既有共享鎖。"""
    lock = "FOR SHARE" if shared else "FOR UPDATE"
    case_row = conn.execute(
        f"""SELECT tenant_id,id,demand_revision,owner_revision,current_owner FROM case_record
            WHERE tenant_id=%s AND id=(SELECT case_id FROM voice_session WHERE tenant_id=%s AND id=%s)
            {lock}""",
        (tenant_id, tenant_id, session_id),
    ).fetchone()
    if case_row is None:
        return None
    session_row = conn.execute(
        f"""SELECT {', '.join(_SESSION)} FROM voice_session
            WHERE tenant_id=%s AND id=%s AND case_id=%s {lock}""",
        (tenant_id, session_id, case_row[1]),
    ).fetchone()
    if session_row is None:
        return None
    return row_as_dict(_SESSION, session_row), row_as_dict(
        ["tenant_id", "id", "demand_revision", "owner_revision", "current_owner"], case_row,
    )


def create_session(conn: psycopg.Connection, *, tenant_id: str, session_id: str, case_id: str, transport: str, provider_session_ref: str, recording_policy: dict[str, Any], recording_status: str, case_owner_revision: int) -> dict[str, Any]:
    if recording_status not in ("NOT_REQUESTED", "NOTICE_GIVEN"):
        raise RuntimeError("invalid initial recording status")
    row = conn.execute(
        f"""INSERT INTO voice_session (tenant_id,id,case_id,transport,provider_session_ref,status,recording_policy,recording_status,case_owner_revision)
            VALUES (%s,%s,%s,%s,%s,'CONNECTING',%s,%s,%s) RETURNING {', '.join(_SESSION)}""",
        (tenant_id, session_id, case_id, transport, provider_session_ref, json.dumps(recording_policy), recording_status, case_owner_revision),
    ).fetchone()
    return row_as_dict(_SESSION, row)


def get_session(conn: psycopg.Connection, *, tenant_id: str, session_id: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {', '.join(_SESSION)} FROM voice_session WHERE tenant_id=%s AND id=%s", (tenant_id, session_id)).fetchone()
    return row_as_dict(_SESSION, row) if row else None


_SESSION_COMMANDS = {
    "start": ({"CONNECTING"}, "ACTIVE"),
    "disconnect": ({"ACTIVE", "TRANSFERRING"}, "DISCONNECTED"),
    "close": ({"CONNECTING", "ACTIVE", "TRANSFERRING", "DISCONNECTED"}, "CLOSED"),
}


def apply_session_command(conn: psycopg.Connection, *, tenant_id: str, session_id: str,
                          command: str) -> dict[str, Any]:
    if command not in _SESSION_COMMANDS:
        raise RuntimeError("invalid voice session command")
    sources, target = _SESSION_COMMANDS[command]
    locked = lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
    if locked is None:
        raise LookupError("voice session not found")
    current = locked[0]["status"]
    if current not in sources:
        raise RuntimeError(f"invalid voice session transition {current}->{target}")
    if command == "start" and conn.execute(
        """SELECT 1 FROM voice_session WHERE tenant_id=%s AND case_id=%s
           AND case_owner_revision=%s AND status='DISCONNECTED' LIMIT 1""",
        (tenant_id, locked[1]["id"], locked[1]["owner_revision"]),
    ).fetchone():
        raise RuntimeError("redial requires verified resume of the disconnected session")
    row = conn.execute(
        f"""UPDATE voice_session SET status=%s WHERE tenant_id=%s AND id=%s AND status=%s
            RETURNING {', '.join(_SESSION)}""",
        (target, tenant_id, session_id, current),
    ).fetchone()
    if row is None:
        raise RuntimeError("voice session changed during command")
    return row_as_dict(_SESSION, row)


def set_recording_status(conn: psycopg.Connection, *, tenant_id: str, session_id: str, status: str) -> None:
    row = conn.execute(
        """SELECT recording_status, recording_policy, status FROM voice_session
           WHERE tenant_id=%s AND id=%s FOR UPDATE""",
        (tenant_id, session_id),
    ).fetchone()
    if row is None:
        raise LookupError("voice session not found")
    current = row[0]
    allowed = {
        "NOT_REQUESTED": ("NOTICE_GIVEN",),
        "NOTICE_GIVEN": ("DECLINED", "RECORDING"),
        "RECORDING": ("REDACTED",),
    }
    if status not in allowed.get(current, ()):
        raise RuntimeError("invalid recording transition")
    if status == "RECORDING":
        if not _recording_permitted(row[1]):
            raise RuntimeError("recording not authorized by session policy")
        if row[2] not in ("CONNECTING", "ACTIVE", "TRANSFERRING"):
            raise RuntimeError("voice session cannot start recording")
    result = conn.execute(
        """UPDATE voice_session SET recording_status=%s
           WHERE tenant_id=%s AND id=%s AND recording_status=%s""",
        (status, tenant_id, session_id, current),
    )
    if result.rowcount != 1:
        raise RuntimeError("recording status changed during command")


def _recording_permitted(policy: Any) -> bool:
    """只接受已決定的布林授權，未知限制不得靜默忽略。"""
    if not isinstance(policy, dict) or policy.get("recording") is not True:
        return False
    if policy.keys() - {"recording", "notice_version"}:
        return False
    if "notice_version" not in policy:
        return True
    version = policy["notice_version"]
    return isinstance(version, str) and bool(version.strip())


def latest_turn(conn: psycopg.Connection, *, tenant_id: str, session_id: str, shared: bool = False) -> dict[str, Any] | None:
    """在 session 與 case 鎖內取得最新回合，禁止向前搜尋舊同意。"""
    lock = "FOR SHARE" if shared else "FOR UPDATE"
    columns = ["tenant_id", "id", "session_id", "turn_no", "demand_revision",
               "status", "transcript_ref", "confirmed_fields"]
    row = conn.execute(
        f"""SELECT {', '.join(columns)} FROM voice_turn
            WHERE tenant_id=%s AND session_id=%s ORDER BY turn_no DESC LIMIT 1 {lock}""",
        (tenant_id, session_id),
    ).fetchone()
    return row_as_dict(columns, row) if row else None


def append_turn(conn: psycopg.Connection, *, tenant_id: str, turn_id: str, session_id: str,
                demand_revision: int, status: str, transcript_ref: str | None,
                confirmed_fields: dict[str, Any] | None = None,
                consent: dict[str, Any] | None = None) -> None:
    conn.execute("SELECT id FROM voice_session WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant_id, session_id)).fetchone()
    turn_no = conn.execute("SELECT COALESCE(MAX(turn_no),0)+1 FROM voice_turn WHERE tenant_id=%s AND session_id=%s", (tenant_id, session_id)).fetchone()[0]
    if consent is not None:
        if not confirmed_fields or consent["turn_no"] != turn_no or consent["turn_id"] != turn_id:
            raise RuntimeError("voice consent binding conflict")
        confirmed_fields = dict(confirmed_fields, consent=consent)
    conn.execute(
        """INSERT INTO voice_turn (tenant_id,id,session_id,turn_no,demand_revision,status,transcript_ref,confirmed_fields)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (tenant_id, turn_id, session_id, turn_no, demand_revision, status, transcript_ref,
         json.dumps(confirmed_fields) if confirmed_fields is not None else None),
    )


def interrupt_for_new_demand(conn: psycopg.Connection, *, tenant_id: str, case_id: str,
                             prior_demand_revision: int) -> None:
    """呼叫端已鎖定發起會話與案件。只讀取其他會話的歸屬，避免反向鎖定。"""
    params = (tenant_id, case_id, prior_demand_revision)
    conn.execute(
        """UPDATE voice_playback AS p SET status='INTERRUPTED'
           FROM voice_session AS s
           WHERE s.tenant_id=%s AND s.case_id=%s
             AND p.tenant_id=s.tenant_id AND p.session_id=s.id
             AND p.demand_revision<=%s AND p.status IN ('QUEUED','PLAYING')""",
        params,
    )
    conn.execute(
        """UPDATE voice_turn AS t SET status='SUPERSEDED'
           FROM voice_session AS s
           WHERE s.tenant_id=%s AND s.case_id=%s
             AND t.tenant_id=s.tenant_id AND t.session_id=s.id
             AND t.demand_revision<=%s AND t.status IN ('PARTIAL','FINAL','CONFIRMED')""",
        params,
    )


def create_playback(conn: psycopg.Connection, *, tenant_id: str, playback_id: str, session_id: str, demand_revision: int) -> None:
    conn.execute("INSERT INTO voice_playback (tenant_id,id,session_id,demand_revision,status) VALUES (%s,%s,%s,%s,'QUEUED')", (tenant_id, playback_id, session_id, demand_revision))


def ai_owns_case(case: dict[str, Any]) -> bool:
    """只接受鎖內讀取的 AI_AGENT，未知或不完整的角色不得發話。"""
    owner = case.get("current_owner")
    if not isinstance(owner, dict) or owner.get("actor_kind") != "AI_AGENT":
        return False
    actor_id = owner.get("actor_id")
    try:
        return isinstance(actor_id, str) and str(UUID(actor_id)) == actor_id
    except ValueError:
        return False


def playback_allowed(session: dict[str, Any], case: dict[str, Any], revision: int,
                     *, ai_owned: bool, completing: bool = False) -> bool:
    """查詢收尾不會發話，仍須符合原會話的案件版本。"""
    return (type(revision) is int and revision == case["demand_revision"]
            and session["case_owner_revision"] == case["owner_revision"]
            and (completing or (session["status"] == "ACTIVE" and ai_owned)))


def start_playback(conn: psycopg.Connection, *, tenant_id: str, playback_id: str,
                   check_live: Callable[[str, str], Any] | None = None) -> None:
    # 先定位，不先鎖播放列。改口與等待提示完成也依會話、案件、播放順序取鎖。
    target = conn.execute(
        "SELECT session_id, demand_revision FROM voice_playback WHERE tenant_id=%s AND id=%s",
        (tenant_id, playback_id),
    ).fetchone()
    if target is None:
        raise RuntimeError("invalid playback transition")
    session_id, revision = target
    locked = lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
    if locked is None:
        raise RuntimeError("invalid playback transition")
    session, case = locked
    if check_live:
        check_live(tenant_id, case["id"])
    if not playback_allowed(session, case, revision, ai_owned=ai_owns_case(case)):
        raise RuntimeError("stale demand/owner revision or inactive voice session")
    changed = conn.execute(
        """UPDATE voice_playback SET status='PLAYING'
           WHERE tenant_id=%s AND id=%s AND session_id=%s AND demand_revision=%s AND status='QUEUED'""",
        (tenant_id, playback_id, session_id, revision),
    )
    if changed.rowcount != 1:
        raise RuntimeError("invalid playback transition")


def set_playback_status(conn: psycopg.Connection, *, tenant_id: str, playback_id: str, status: str) -> None:
    """只記錄完成或中斷，起播必須經 start_playback。"""
    row = conn.execute("SELECT status FROM voice_playback WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant_id, playback_id)).fetchone()
    allowed = {"QUEUED": {"INTERRUPTED"}, "PLAYING": {"PLAYED", "INTERRUPTED"}, "PLAYED": set(), "INTERRUPTED": set()}
    if row is None or status not in allowed[row[0]]:
        raise RuntimeError("invalid playback transition")
    conn.execute("UPDATE voice_playback SET status=%s WHERE tenant_id=%s AND id=%s", (status, tenant_id, playback_id))


def _ai_retains_case(session: dict[str, Any], case: dict[str, Any]) -> bool:
    """以鎖內的責任版本與現任角色判定 AI 是否仍持有原案。"""
    return session["case_owner_revision"] == case["owner_revision"] and ai_owns_case(case)


def _pending_transfer_id(conn: psycopg.Connection, tenant_id: str, session_id: str) -> UUID | None:
    """呼叫端已鎖會話及案件。未決操作由同一案件與會話鎖保護。"""
    rows = conn.execute(
        """SELECT id FROM voice_transfer WHERE tenant_id=%s AND session_id=%s
           AND status IN ('REQUESTED', 'RINGING') LIMIT 2""",
        (tenant_id, session_id),
    ).fetchall()
    if len(rows) > 1:
        raise RuntimeError("multiple unresolved voice transfers")
    return rows[0][0] if rows else None


def create_transfer_from_active(conn: psycopg.Connection, *, tenant_id: str, transfer_id: str, session_id: str, destination_ref: str) -> bool:
    """transfer_id 已用過時不寫入並回傳 False，不論原轉接屬於哪一通電話、目前是什麼狀態。"""
    locked = lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
    if locked is None or locked[0]["status"] != "ACTIVE":
        raise RuntimeError("transfer requires ACTIVE voice session")
    session, case = locked
    if not _ai_retains_case(session, case):
        raise RuntimeError("transfer requires current AI ownership")
    if _pending_transfer_id(conn, tenant_id, session_id) is not None:
        raise RuntimeError("voice transfer still unresolved")
    if conn.execute(
        """INSERT INTO voice_transfer (tenant_id,id,session_id,destination_ref,status) VALUES (%s,%s,%s,%s,'REQUESTED')
           ON CONFLICT (tenant_id,id) DO NOTHING RETURNING id""", (tenant_id, transfer_id, session_id, destination_ref),
    ).fetchone() is None:
        return False
    conn.execute("UPDATE voice_session SET status='TRANSFERRING' WHERE tenant_id=%s AND id=%s", (tenant_id, session_id))
    return True


def set_transfer_status(conn: psycopg.Connection, *, tenant_id: str, transfer_id: str, status: str, provider_result_ref: str | None) -> dict[str, Any]:
    target = conn.execute(
        "SELECT session_id FROM voice_transfer WHERE tenant_id=%s AND id=%s", (tenant_id, transfer_id),
    ).fetchone()
    if target is None:
        raise RuntimeError("voice transfer not found")
    locked = lock_session_and_case(conn, tenant_id=tenant_id, session_id=target[0])
    if locked is None:
        raise RuntimeError("transfer session not found")
    current = conn.execute(
        """SELECT session_id,status,provider_result_ref,id FROM voice_transfer
           WHERE tenant_id=%s AND id=%s AND session_id=%s FOR UPDATE""",
        (tenant_id, transfer_id, target[0]),
    ).fetchone()
    if current is None:
        raise RuntimeError("voice transfer not found")
    allowed = {"REQUESTED": {"RINGING", "FAILED"}, "RINGING": {"CONNECTED", "FAILED"}, "CONNECTED": set(), "FAILED": set()}
    session, case = locked
    result = {
        "case_id": case["id"], "session_id": session["id"], "status": status,
        "case_owner_revision": session["case_owner_revision"],
        "owner_revision": case["owner_revision"],
    }
    if current[1] == status and status in {"CONNECTED", "FAILED"}:
        if current[2] != provider_result_ref:
            kind = "failure" if status == "FAILED" else "connection"
            raise RuntimeError(f"conflicting transfer {kind} receipt")
        return {**result, "provider_result_ref": current[2], "changed": False}
    # 通話已關閉時只補記失敗。接通涉及案件移交，仍須向供應商查證。
    late_failure = session["status"] == "CLOSED" and status == "FAILED"
    if status not in allowed[current[1]] or not (session["status"] == "TRANSFERRING" or late_failure):
        raise RuntimeError("invalid transfer/session transition")
    if _pending_transfer_id(conn, tenant_id, session["id"]) != current[3]:
        raise RuntimeError("transfer is not current")
    # 響鈴識別不能充當終態回執，包含終態沒有提供回執的情況。
    row = conn.execute(
        """UPDATE voice_transfer SET status=%s, provider_result_ref=%s
           WHERE tenant_id=%s AND id=%s RETURNING provider_result_ref""",
        (status, provider_result_ref, tenant_id, transfer_id),
    ).fetchone()
    if row is None:
        raise ValueError("voice transfer not found")
    if status == "FAILED" and not late_failure:
        conn.execute("UPDATE voice_session SET status='ACTIVE' WHERE tenant_id=%s AND id=%s", (tenant_id, current[0]))
    elif status == "CONNECTED":
        result["can_transfer_case"] = _ai_retains_case(session, case)
        conn.execute("UPDATE voice_session SET status='CLOSED' WHERE tenant_id=%s AND id=%s", (tenant_id, current[0]))
    return {**result, "provider_result_ref": row[0], "changed": True}


def receive_asynchronous_media(conn: psycopg.Connection, *, tenant_id: str, intake_id: str, case_id: str, producer_ref: str, source_event_id: str, media_kind: str, asset_ref: str) -> bool:
    case_uuid = UUID(case_id)
    payload = {"asset_ref": asset_ref, "case_id": str(case_uuid), "media_kind": media_kind}
    payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    row = conn.execute(
        """INSERT INTO asynchronous_media_intake
           (tenant_id,id,case_id,producer_ref,source_event_id,media_kind,asset_ref,payload_hash,status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'RECEIVED')
           ON CONFLICT (tenant_id,producer_ref,source_event_id) DO NOTHING RETURNING id""",
        (tenant_id, intake_id, case_uuid, producer_ref, source_event_id, media_kind, asset_ref, payload_hash),
    ).fetchone()
    if row:
        return True
    # Historical hashes include the original UUID spelling. Compare the stored values directly.
    existing = conn.execute(
        """SELECT case_id, asset_ref, media_kind FROM asynchronous_media_intake
           WHERE tenant_id=%s AND producer_ref=%s AND source_event_id=%s FOR UPDATE""",
        (tenant_id, producer_ref, source_event_id),
    ).fetchone()
    if existing == (case_uuid, asset_ref, media_kind):
        return False
    raise IdempotencyConflict("producer/source event is already bound to a different media payload")


def set_media_status(conn: psycopg.Connection, *, tenant_id: str, intake_id: str, status: str) -> None:
    row = conn.execute("SELECT status FROM asynchronous_media_intake WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant_id, intake_id)).fetchone()
    allowed = {"RECEIVED": {"SCANNING", "REJECTED"}, "SCANNING": {"READY", "REJECTED"}, "READY": set(), "REJECTED": set()}
    if row is None or status not in allowed[row[0]]:
        raise RuntimeError("invalid media transition")
    conn.execute("UPDATE asynchronous_media_intake SET status=%s WHERE tenant_id=%s AND id=%s", (status, tenant_id, intake_id))


class InvalidResumeProof(ValueError):
    """簽發失敗，錯誤訊息不可包含證明。"""


def _resume_proof_hash(proof: object) -> str | None:
    if not isinstance(proof, str) or not proof or proof.isspace():
        return None
    return hashlib.sha256(proof.encode("utf-8")).hexdigest()


def create_resume_challenge(conn: psycopg.Connection, *, tenant_id: str, challenge_id: str, session_id: str, proof: str, expires_at: str) -> None:
    digest = _resume_proof_hash(proof)
    if digest is None:
        raise InvalidResumeProof("invalid resume proof")
    conn.execute("INSERT INTO voice_resume_challenge (tenant_id,id,session_id,proof_hash,expires_at) VALUES (%s,%s,%s,%s,%s)", (tenant_id, challenge_id, session_id, digest, expires_at))


def resume_challenge_can_issue(conn: psycopg.Connection, *, tenant_id: str, session_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM voice_resume_challenge WHERE tenant_id=%s AND session_id=%s AND locked_at IS NOT NULL LIMIT 1 FOR UPDATE", (tenant_id, session_id)).fetchone()
    return row is None


def resume_count(conn: psycopg.Connection, *, tenant_id: str, session_id: str) -> int:
    """持會話鎖讀取成功續接次數，避免用時鐘排序跨交易事件。"""
    return conn.execute(
        """SELECT count(*) FROM voice_resume_challenge
           WHERE tenant_id=%s AND session_id=%s AND consumed_at IS NOT NULL""",
        (tenant_id, session_id),
    ).fetchone()[0]


def resume_with_challenge(conn: psycopg.Connection, *, tenant_id: str, session_id: str,
                          challenge_id: str, proof: str) -> dict[str, Any] | None:
    locked = lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
    if locked is None:
        raise LookupError("voice session not found")
    if locked[0]["status"] != "DISCONNECTED":
        return None
    if not resume_challenge_can_issue(conn, tenant_id=tenant_id, session_id=session_id):
        return None
    key = (tenant_id, session_id, challenge_id)
    challenge = conn.execute(
        """SELECT proof_hash FROM voice_resume_challenge
           WHERE tenant_id=%s AND session_id=%s AND id=%s
             AND consumed_at IS NULL AND locked_at IS NULL FOR UPDATE""", key,
    ).fetchone()
    if challenge is None:
        return None
    # 等鎖後以資料庫實際時間判斷效期。拒絕以正常回傳保留錯誤次數。
    digest = _resume_proof_hash(proof)
    if digest is None or challenge[0] != digest:
        conn.execute(
            """UPDATE voice_resume_challenge SET failed_attempts=failed_attempts+1,
                      locked_at=CASE WHEN failed_attempts+1 >= 5 THEN clock_timestamp() END
               WHERE tenant_id=%s AND session_id=%s AND id=%s AND expires_at > clock_timestamp()""",
            key,
        )
        return None
    target = "TRANSFERRING" if _pending_transfer_id(conn, tenant_id, session_id) else "ACTIVE"
    consumed = conn.execute(
        """UPDATE voice_resume_challenge SET consumed_at=clock_timestamp()
           WHERE tenant_id=%s AND session_id=%s AND id=%s AND expires_at > clock_timestamp()
           RETURNING id""", key,
    ).fetchone()
    if consumed is None:
        return None
    row = conn.execute(
        f"""UPDATE voice_session SET status=%s
            WHERE tenant_id=%s AND id=%s AND status='DISCONNECTED'
            RETURNING {', '.join(_SESSION)}""", (target, tenant_id, session_id),
    ).fetchone()
    if row is None:
        raise RuntimeError("voice session changed during resume")
    # 同一輪其他核身碼失效，不能跨下次斷線使用或算入成功次數。
    conn.execute(
        """UPDATE voice_resume_challenge SET expires_at=clock_timestamp()
           WHERE tenant_id=%s AND session_id=%s AND consumed_at IS NULL
             AND expires_at > clock_timestamp()""", (tenant_id, session_id),
    )
    # 會話與案件仍持鎖，新的排隊與起播須等續接提交。已起播者保留結果回報。
    conn.execute(
        """UPDATE voice_playback SET status='INTERRUPTED'
           WHERE tenant_id=%s AND session_id=%s AND status='QUEUED'""",
        (tenant_id, session_id),
    )
    return row_as_dict(_SESSION, row)


def create_payment_handoff_from_active(
    conn: psycopg.Connection, *, tenant_id: str, handoff_id: str, session_id: str,
    order_id: str | None, payment_link_ref: str,
) -> bool:
    """依斷線命令的鎖序取得會話、原案，再保護選填訂單的案件歸屬。"""
    with conn.transaction():
        locked = lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
        if locked is None:
            return False
        session, case = locked
        if session["status"] != "ACTIVE" or not _ai_retains_case(session, case):
            return False
        if order_id is not None:
            order = conn.execute(
                """SELECT 1 FROM order_record
                   WHERE tenant_id=%s AND id=%s AND case_id=%s FOR SHARE""",
                (tenant_id, order_id, case["id"]),
            ).fetchone()
            if order is None:
                return False
        conn.execute(
            """INSERT INTO voice_payment_handoff
               (tenant_id,id,session_id,order_id,payment_link_ref) VALUES (%s,%s,%s,%s,%s)""",
            (tenant_id, handoff_id, session_id, order_id, payment_link_ref),
        )
        return True


def get_transfer_followup(conn: psycopg.Connection, *, tenant_id: str,
                          transfer_id: str) -> dict[str, Any] | None:
    """從原案工作載入首次失敗快照及目前待辦狀態。"""
    row = conn.execute(
        """SELECT w.status, e.payload
           FROM work w JOIN work_event e ON e.tenant_id=w.tenant_id AND e.work_id=w.id
           WHERE w.tenant_id=%s AND w.id=%s AND w.work_type='VOICE_TRANSFER_FOLLOWUP'
             AND e.sequence=1 AND e.event_type='VoiceTransferFollowupRequested'""",
        (tenant_id, transfer_id),
    ).fetchone()
    return {"work_status": row[0], **row[1]} if row else None


def media_events(conn: psycopg.Connection, *, tenant_id: str, case_id: str,
                 session_id: str) -> list[dict[str, Any]]:
    """僅投影狀態及關聯，不複製音檔、逐字稿、付款連結或聯絡資訊。"""
    rows = conn.execute(
        """SELECT kind, id, status, revision FROM (
             SELECT 'recognition' AS kind, id, status, demand_revision AS revision, created_at
               FROM voice_turn WHERE tenant_id=%s AND session_id=%s
             UNION ALL
             SELECT 'playback', id, status, demand_revision, created_at
               FROM voice_playback WHERE tenant_id=%s AND session_id=%s
             UNION ALL
             SELECT 'transfer', id, status, NULL, created_at
               FROM voice_transfer WHERE tenant_id=%s AND session_id=%s
             UNION ALL
             SELECT 'payment_handoff', id, 'LINK_CREATED', NULL, created_at
               FROM voice_payment_handoff WHERE tenant_id=%s AND session_id=%s
             UNION ALL
             SELECT 'audio_message', id, status, NULL, created_at
               FROM asynchronous_media_intake
              WHERE tenant_id=%s AND case_id=%s AND media_kind='AUDIO_MESSAGE'
           ) AS media ORDER BY created_at, id""",
        (tenant_id, session_id) * 4 + (tenant_id, case_id),
    ).fetchall()
    return [row_as_dict(("kind", "id", "status", "demand_revision"), row) for row in rows]


def case_actions(conn: psycopg.Connection, *, tenant_id: str, case_id: str) -> list[dict[str, Any]]:
    """只查原案的正式任務，不將通話重連視同再次派送。"""
    rows = conn.execute(
        """SELECT t.work_id,t.id,t.operation,t.status,t.revision,t.business_key,
                  EXISTS (SELECT 1 FROM execution_attempt a
                           WHERE a.tenant_id=t.tenant_id AND a.task_id=t.id AND a.attempt_kind='DISPATCH')
             FROM work w JOIN execution_task t ON (t.tenant_id,t.work_id)=(w.tenant_id,w.id)
            WHERE w.tenant_id=%s AND w.case_id=%s AND t.kind='ACTION'
            ORDER BY t.id""", (tenant_id, case_id),
    ).fetchall()
    return [row_as_dict(("work_id", "task_id", "operation", "status", "revision", "business_key", "dispatched"), row)
            for row in rows]

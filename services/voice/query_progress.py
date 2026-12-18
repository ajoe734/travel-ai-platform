"""查詢事件與播放同交易提交。呼叫端已鎖定通話與案件。"""
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import UUID, uuid4, uuid5

from db.repository import outbox_inbox_repository, voice_repository

WAIT_TEXT = "正在查詢，請稍候。"
WAIT_DELAY = timedelta(seconds=2)


def apply_progress(conn: Any, *, tenant_id: str, session_id: str, demand_revision: int,
                   query_id: str, event: str, now: datetime, audio_available: bool,
                   resume_count: int | None, enqueue: Callable[[], str]) -> dict[str, Any] | None:
    if event not in {"STARTED", "WAITING", "COMPLETED"}:
        raise ValueError("invalid query event")
    if not isinstance(query_id, str) or not query_id.strip() or type(audio_available) is not bool:
        raise ValueError("invalid query identity or audio capability")
    # 同一查詢的重送不依賴計時器事件 ID 或 worker 記憶體。
    key = str(uuid5(UUID(session_id), f"{demand_revision}:{query_id}"))
    prior = conn.execute(
        """SELECT sequence, event_type, occurred_at, payload FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='VoiceQuery' AND aggregate_id=%s
           ORDER BY sequence DESC LIMIT 1""", (tenant_id, key),
    ).fetchone()
    if prior and (event == "STARTED" or prior[1] == "VoiceQueryCompleted"):
        return None

    prompt = None
    payload = {"session_id": session_id}
    if event == "STARTED":
        payload["resume_count"] = resume_count
    elif event == "WAITING":
        if not prior or prior[1] != "VoiceQueryStarted" or now - prior[2] < WAIT_DELAY:
            return None
        # 舊事件未記錄次數，只能在從未成功續接的會話使用。
        if prior[3].get("resume_count", 0) != resume_count:
            return None
        playback_id = enqueue() if audio_available else None
        payload["playback_id"] = playback_id
        prompt = {"text": WAIT_TEXT, "speech": WAIT_TEXT if playback_id else None,
                  "playback_id": playback_id}
    elif event == "COMPLETED" and prior and prior[3].get("playback_id"):
        playback_id = prior[3]["playback_id"]
        row = conn.execute(
            """SELECT 1 FROM voice_playback WHERE tenant_id=%s AND session_id=%s
               AND demand_revision=%s AND id=%s AND status IN ('QUEUED','PLAYING')
               FOR UPDATE""",
            (tenant_id, session_id, demand_revision, playback_id),
        ).fetchone()
        if row:
            voice_repository.set_playback_status(
                conn, tenant_id=tenant_id, playback_id=playback_id, status="INTERRUPTED",
            )

    # 完成先抵達也留下終態，避免晚到的開始事件重新啟動計時。
    outbox_inbox_repository.append_outbox_event(
        conn, tenant_id=tenant_id, event_id=str(uuid4()), aggregate_type="VoiceQuery",
        aggregate_id=key, sequence=prior[0] + 1 if prior else 1,
        event_type="VoiceQuery" + event.title(), schema_version="1",
        resource_revision=demand_revision, correlation_id=session_id,
        payload=payload, occurred_at=now.isoformat(),
    )
    return prompt

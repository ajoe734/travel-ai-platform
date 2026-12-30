"""正式 PostgreSQL 會話及執行資料，媒體與外部操作採合成資料。"""
from functools import partial
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from db.repository import case_repository, db, execution_repository, voice_repository
from services.voice.continuation import continuation
from services.voice.errors import VoiceSessionNotFound, VoiceStateConflict
from services.voice.media import MediaPolicy
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_booking_confirmation import phone_booking
from tests.db.full_v1_voice.test_case_wide_correction import queue, state
from tests.db.full_v1_voice.test_resume_playback_fence import disconnect
from tests.db.full_v1_voice.test_voice_event_ordering import call


@pytest.mark.parametrize("reason", ["CORRECTED", "DISCONNECTED", "RESUMED"])
def test_missing_case_rolls_back_command_and_allows_retry(conn, tenant_a, tenant_b, call, reason):
    initial, scope, case = call
    lookup = Mock(return_value=None)
    voice = VoiceService(contact_grant_lookup=lookup)
    with db.tenant_transaction(conn, tenant_a):
        initial.record_turn(conn, **scope, status="FINAL", expected_demand_revision=1,
                            expected_owner_revision=case["owner_revision"])
        playback = queue(initial, conn, scope)
        if reason == "CORRECTED":
            command = partial(voice.interrupt_for_correction, conn, **scope,
                              expected_demand_revision=1, expected_resume_count=0)
        elif reason == "DISCONNECTED":
            command = partial(voice.disconnect_session, conn, **scope)
        else:
            command = partial(voice.resume_session, conn, **disconnect(initial, conn, scope))
        before = voice_repository.get_session(conn, **scope)
        turn = voice_repository.latest_turn(conn, **scope)

    # 真實 RLS 同時拒絕另一租戶持有的舊會話快照及原命令。
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceSessionNotFound, match="case not found"):
            continuation(conn, before, reason, lookup)
        with pytest.raises(VoiceSessionNotFound):
            command()

    # 複合外鍵與案件鎖不允許刪除原案，只在命令寫入後的重讀注入缺案。
    # 在外層交易內接住錯誤，讓它正常提交，驗證命令自己的回滾邊界。
    with db.tenant_transaction(conn, tenant_a):
        with patch.object(case_repository, "get_case", return_value=None) as reread:
            with pytest.raises(VoiceSessionNotFound, match="case not found"):
                command()
            reread.assert_called_once_with(conn, tenant_id=tenant_a, case_id=case["id"])
    lookup.assert_not_called()

    with db.tenant_transaction(conn, tenant_a):
        assert case_repository.get_case(conn, tenant_id=tenant_a, case_id=case["id"]) == case
        assert voice_repository.get_session(conn, **scope) == before
        assert voice_repository.latest_turn(conn, **scope) == turn
        assert state(conn, playback) == "QUEUED"
        assert voice_repository.resume_count(conn, **scope) == 0
        assert not conn.execute("SELECT 1 FROM outbox_event WHERE tenant_id=%s", (tenant_a,)).fetchone()
        result = command()
        if reason == "CORRECTED":
            assert result == 2
            assert voice_repository.latest_turn(conn, **scope)["status"] == "SUPERSEDED"
            lookup.assert_not_called()
        else:
            assert result["status"] == ("ACTIVE" if reason == "RESUMED" else "DISCONNECTED")
            assert result["continuation"]["reason"] == reason
            lookup.assert_called_once_with(tenant_a, case["id"], scope["session_id"])
        assert state(conn, playback) == ("QUEUED" if reason == "DISCONNECTED" else "INTERRUPTED")
        assert voice_repository.resume_count(conn, **scope) == int(reason == "RESUMED")


def test_replayed_commands_only_reconcile_the_original_booking(conn, tenant_a, call, phone_booking, monkeypatch):
    _, scope, case = call
    voice, _, _, provider, _, _, fulfillment, dispatch = phone_booking
    create = Mock(wraps=provider.create_booking)
    lookup = Mock(wraps=provider.lookup_booking)
    monkeypatch.setattr(provider, "create_booking", create)
    monkeypatch.setattr(provider, "lookup_booking", lookup)
    sent = fulfillment.dispatch_booking(conn, **dispatch, simulate_timeout=True)
    assert sent["outcome"] == "UNKNOWN"
    key = sent["task"]["business_key"]
    correction = dict(**scope, expected_demand_revision=1, expected_resume_count=0)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.interrupt_for_correction(conn, **correction) == 2
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict, match="stale demand"):
            voice.interrupt_for_correction(conn, **correction)
        disconnected = voice.disconnect_session(conn, **scope)["continuation"]
        challenge = voice.issue_resume_challenge(conn, **scope, proof="otp", expires_at="infinity")
        resume = dict(**scope, challenge_id=challenge, proof="otp")
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.disconnect_session(conn, **scope)
        resumed = voice.resume_session(conn, **resume)
        assert resumed["status"] == "ACTIVE"
        assert resumed["continuation"] == dict(disconnected, reason="RESUMED")

    with db.tenant_transaction(conn, tenant_a):
        assert voice.resume_session(conn, **resume) is None
        assert voice_repository.resume_count(conn, **scope) == 1
        events = conn.execute(
            """SELECT resource_revision, payload FROM outbox_event
               WHERE tenant_id=%s AND correlation_id=%s AND event_type='VoiceContinuationRequested'
               ORDER BY payload->>'reason'""", (tenant_a, scope["session_id"]),
        ).fetchall()
        assert events == [(2, dict(disconnected, reason="CORRECTED")), (2, disconnected)]
        assert dict(reason="DISCONNECTED", case_id=case["id"], session_id=scope["session_id"],
                    demand_revision=2, owner_revision=case["owner_revision"],
                    responsible=case["current_owner"], next_step=case["next_step"]).items() <= disconnected.items()
        action, = disconnected["actions"]
        assert dict(task_id=dispatch["task_id"], business_key=key, status="UNKNOWN",
                    dispatched=True, next_step="RECONCILE").items() <= action.items()

    lookup.assert_not_called()
    assert fulfillment.reconcile_booking(conn, **dispatch)["outcome"] == "SUCCEEDED"
    assert fulfillment.reconcile_booking(conn, **dispatch)["outcome"] == "ALREADY_TERMINAL_NO_OP"
    create.assert_called_once()
    assert create.call_args.args[:2] == (tenant_a, key)
    lookup.assert_called_once_with(tenant_a, key)
    with db.tenant_transaction(conn, tenant_a):
        task, = voice_repository.case_actions(conn, tenant_id=tenant_a, case_id=case["id"])
        assert (task["task_id"], task["business_key"], task["status"]) == (dispatch["task_id"], key, "DONE")
        attempts = execution_repository.list_attempts_for_task(conn, tenant_id=tenant_a, task_id=task["task_id"])
        assert [a["attempt_kind"] for a in attempts] == ["DISPATCH", "RECONCILE"]


def test_unused_challenge_from_previous_disconnect(conn, tenant_a, call):
    voice, scope, _ = call
    with db.tenant_transaction(conn, tenant_a):
        first = disconnect(voice, conn, scope)
        sibling = voice.issue_resume_challenge(conn, **scope, proof="second", expires_at="infinity")
        assert voice.resume_session(conn, **first)["status"] == "ACTIVE"
    with db.tenant_transaction(conn, tenant_a):
        fresh = disconnect(voice, conn, scope)
        assert voice.resume_session(conn, **scope, challenge_id=sibling, proof="second") is None
        assert voice.resume_session(conn, **fresh)["status"] == "ACTIVE"


@pytest.mark.parametrize("retain", [False, True])
def test_independent_media(conn, tenant_a, case_factory, retain):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    policy = MediaPolicy(live=True, retain_transcript=retain)
    voice = VoiceService(media_policy_lookup=lambda *_: policy)
    params = dict(**case, transport="WEBRTC", provider_session_ref=str(uuid4()),
                  recording_policy={"recording": False}, recording_notice_given=False)
    media = dict(**case, producer_ref="chat", source_event_id="one",
                 media_kind="AUDIO_MESSAGE", asset_ref="private://audio")
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(conn, **params)
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
        voice.record_turn(conn, **scope, status="FINAL", expected_owner_revision=0,
                          expected_demand_revision=1, transcript_ref="private://answer")
        turn = voice_repository.latest_turn(conn, **scope)
        assert turn["transcript_ref"] == ("private://answer" if retain else None)
        pid = voice.create_playback(conn, **scope, demand_revision=1)
        voice.create_payment_link_handoff(conn, **scope, payment_link_ref="payment-link://checkout/demo")
        with pytest.raises(VoiceStateConflict):
            voice.receive_asynchronous_media(conn, **media)
        policy = MediaPolicy(audio_message=True)
        assert voice.receive_asynchronous_media(conn, **media)
        assert not voice.receive_asynchronous_media(conn, **media)
        events = voice.media_events(conn, **scope)
        assert {e["kind"] for e in events} == {
            "session", "recognition", "playback", "audio_message", "recording", "payment_handoff",
        }
        assert "checkout" not in repr(events)
        assert any(e["status"] == "NOT_REQUESTED" for e in events)
        assert all(e["text"] for e in events) and "private://" not in repr(events)
        with pytest.raises(VoiceStateConflict):
            voice.create_session(conn, **dict(params, provider_session_ref=str(uuid4())))
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=pid, status="PLAYING")


def test_redial_cannot_skip_challenge(conn, tenant_a, call):
    voice, scope, case = call
    with db.tenant_transaction(conn, tenant_a):
        resume = disconnect(voice, conn, scope)
        fresh = voice.create_session(conn, tenant_id=tenant_a, case_id=case["id"], transport="WEBRTC",
                                     provider_session_ref=str(uuid4()), recording_policy={},
                                     recording_notice_given=False)
        with pytest.raises(VoiceStateConflict, match="verified resume"):
            voice.start_session(conn, tenant_id=tenant_a, session_id=fresh["id"])
        assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"


def test_query_topic_and_durable_text(conn, tenant_a, call):
    from datetime import datetime, timedelta, timezone

    _, scope, _ = call
    now = datetime.now(timezone.utc)
    service = VoiceService(clock=lambda: now)
    query = dict(**scope, query_id="sensitive-input", demand_revision=1)
    with db.tenant_transaction(conn, tenant_a):
        service.query_progress(conn, **query, event="STARTED", topic="AVAILABILITY")
        now += timedelta(seconds=3)
        prompt = service.query_progress(conn, **query, event="WAITING")
        assert "名額" in prompt["text"] == prompt["speech"]
        service.query_progress(conn, **query, event="COMPLETED")
    with db.tenant_transaction(conn, tenant_a):
        events = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s
               AND aggregate_type='VoiceQuery' ORDER BY sequence""", (tenant_a, scope["session_id"]),
        ).fetchall()
        assert len(events) == 3 and all(e[0]["text"] for e in events)
        assert prompt.items() <= events[1][0].items() and "sensitive-input" not in repr(events)
        assert any(event["status"] == "INTERRUPTED" for event in service.media_events(conn, **scope))

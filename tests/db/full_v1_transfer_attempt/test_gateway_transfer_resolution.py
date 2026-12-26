"""DEV-FIX-23F68CDBDF10D8DE：GatewayStore.attempt_evidence／transfer_id 唯讀
解析遠端 Gateway transfer_id 時的完整歸屬核對。

原卡 FV1-ACCEPT-CROSS 保留原交付與外部驗收；本檔案只做可獨立驗證的回歸，
不發起轉接、不重送、不操作真實供應商，也不臆測 UNKNOWN 為成功。

舊版 GatewayStore.transfer_id 只取 outbox_event.payload->>'local'，未核對
tenant、Thread、Case、session、事件類型、版本或關聯識別，也未核對該 local
是否真的屬於同一筆轉接；同一 session 內另一筆遠端轉接的事件若把 payload.local
指向同一個 local，舊查詢也會讓新的遠端識別碼沿用該 local 既有的歷史接通證據。
本檔案以隔離 PG 合成資料重現：遠端識別與事件內容不一致、payload.local 指向
其他租戶／其他 session 的轉接、或同一 session 內多個遠端識別碼矛盾地指向同一
local 時，舊查詢仍會取出該 local 值或沿用其歷史接通狀態。修正版新增
GatewayStore.attempt_evidence 作為唯一正式入口，重用
services.conversations.transfer_evidence.read_transfer_attempt_evidence 做完整
驗證並拒絕同範圍內的矛盾多重映射；transfer_id() 委派該入口取得 local 字串，
維持既有字串契約。缺失或矛盾一律拒絕。
"""
from dataclasses import replace
from uuid import UUID, uuid4, uuid5

import psycopg
import pytest

from connectors.voice_gateway.types import TransferState
from db.repository import case_repository, outbox_inbox_repository
from tests.db.full_v1_acceptance.test_gateway_handback_atomicity import _bridge_to_human_active
from tests.db.full_v1_schema.test_thread import ref, room
from tests.db.full_v1_voice.test_travel_gateway_pg import call

OCCURRED_AT = "2026-12-21T00:00:00Z"


def uid():
    return str(uuid4())


def _forge_transfer_requested(conn, *, tenant_id, session_id, thread_id,
                              event_key_transfer_id, payload_transfer_id, local):
    """以 link_transfer 相同形狀插入一筆 VoiceGatewayTransfer 事件，但內容可由
    呼叫端指定，藉此模擬遠端識別碼與事件內容不一致，或 payload.local 指向錯誤
    轉接的情形——而非走正常 request_transfer/link_transfer 路徑。"""
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=tenant_id, event_id=str(uuid5(UUID(session_id), event_key_transfer_id)),
        aggregate_type="VoiceGatewayTransfer", aggregate_id=session_id,
        event_type="VoiceGateway.TransferRequested", schema_version="1.0",
        payload=dict(local=local, transfer_id=payload_transfer_id),
        occurred_at=OCCURRED_AT, correlation_id=thread_id)


def test_transfer_id_resolves_same_local_attempt_and_status(call):
    """正常查核：遠端 transfer_id 從唯一的正式入口（attempt_evidence）唯讀解析出
    同一筆本地轉接及其目前持久化狀態；transfer_id() 回傳的字串須與該入口一致，
    也就是發起端指定的鍵。"""
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    key = uid()
    transfer = gateway.request_transfer(*args, "desk", attempt_id=key)
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    with gateway.store.control(route) as (conn, _):
        evidence = gateway.store.attempt_evidence(conn, route, transfer.transfer_id)
        assert evidence.status == "RINGING" and evidence.connection is None
        local = gateway.store.transfer_id(conn, route, transfer.transfer_id)
        assert local == evidence.transfer_id == key


def test_transfer_id_repeat_lookup_has_no_side_effect(call):
    """重複查核無副作用：同一遠端識別重複解析不寫入新事件、兩次結果一致。"""
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    transfer = gateway.request_transfer(*args, "desk")
    with gateway.store.control(route) as (conn, _):
        before, = conn.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s", (route.binding.tenant_id,)).fetchone()
        first = gateway.store.transfer_id(conn, route, transfer.transfer_id)
        second = gateway.store.transfer_id(conn, route, transfer.transfer_id)
        after, = conn.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s", (route.binding.tenant_id,)).fetchone()
        assert first == second
        assert before == after


def test_transfer_id_rejects_payload_content_mismatch(call):
    """矛盾證據：事件 id 的雜湊與要求的遠端 transfer_id 相符，但 payload.transfer_id
    本身與要求不同時必須拒絕；舊查詢只取 payload.local，不會發現這項矛盾。"""
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    transfer = gateway.request_transfer(*args, "desk")
    forged_remote = uid()
    with gateway.store.transaction(route) as conn:
        _forge_transfer_requested(
            conn, tenant_id=route.binding.tenant_id, session_id=route.session_id,
            thread_id=route.binding.thread_id, event_key_transfer_id=forged_remote,
            payload_transfer_id=uid(), local=transfer.transfer_id)
        with pytest.raises(PermissionError, match="unknown transfer"):
            gateway.store.transfer_id(conn, route, forged_remote)


def test_transfer_id_rejects_local_from_a_different_session(call):
    """錯誤關聯：payload.local 指向同租戶、同 Case，但屬於另一條 Thread／session
    的轉接時必須拒絕，不得沿用舊查詢對 payload.local 的盲目信任。"""
    gateway, route = call
    b = route.binding
    x = {"store": b.tenant_id}
    with gateway.store.transaction(route) as conn:
        other_session, _, _ = room(conn, x, "VOICE", uid(), [b.case_id])
        other_local = gateway.store.voice.request_transfer(
            conn, tenant_id=b.tenant_id, session_id=other_session, destination_ref="desk")
    forged_remote = uid()
    with gateway.store.transaction(route) as conn:
        _forge_transfer_requested(
            conn, tenant_id=b.tenant_id, session_id=route.session_id, thread_id=b.thread_id,
            event_key_transfer_id=forged_remote, payload_transfer_id=forged_remote, local=other_local)
        with pytest.raises(PermissionError, match="unverified transfer"):
            gateway.store.transfer_id(conn, route, forged_remote)


def test_transfer_id_rejects_local_from_a_different_tenant(call, tenant_b, admin_database_url):
    """跨租戶拒絕：payload.local 指向另一租戶真實存在的轉接 id 時必須拒絕。"""
    gateway, route = call
    b = route.binding
    foreign_case, foreign_session, foreign_local = uid(), uid(), uid()
    with psycopg.connect(admin_database_url) as admin:
        case_repository.create_case(
            admin, tenant_id=tenant_b, case_id=foreign_case, case_type="BOOKING", demand_revision=1,
            current_owner={"actor_kind": "AI_AGENT", "actor_id": uid()}, next_step={"summary": "foreign"})
        admin.execute(
            """INSERT INTO voice_session (tenant_id,id,case_id,transport,provider_session_ref,
               status,recording_policy,recording_status,case_owner_revision)
               VALUES (%s,%s,%s,'WEBRTC',%s,'ACTIVE','{}','NOT_REQUESTED',1)""",
            (tenant_b, foreign_session, foreign_case, uid()))
        admin.execute(
            """INSERT INTO voice_transfer (tenant_id,id,session_id,destination_ref,status)
               VALUES (%s,%s,%s,'desk','REQUESTED')""",
            (tenant_b, foreign_local, foreign_session))
    forged_remote = uid()
    with gateway.store.transaction(route) as conn:
        _forge_transfer_requested(
            conn, tenant_id=b.tenant_id, session_id=route.session_id, thread_id=b.thread_id,
            event_key_transfer_id=forged_remote, payload_transfer_id=forged_remote, local=foreign_local)
        with pytest.raises(PermissionError, match="unverified transfer"):
            gateway.store.transfer_id(conn, route, forged_remote)


def test_new_transfer_after_handback_excludes_prior_connected_evidence(call):
    """既有轉接與交還回歸：沿用 test_gateway_handback_atomicity 的 handback 情境。
    同一通話先接通再交還後，在同一 session 發起的新轉接，真正接通前從正式入口
    （attempt_evidence）唯讀解析，不得帶出前一次轉接留下的接通證據。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, args = ctx["gateway"], ctx["route"], ctx["args"]

    def good_reader(name, current, epoch):
        return ref(ctx["x"], uid())

    gateway.store.resume_reader = good_reader
    record = gateway.release(*args, ctx["transfer"].transfer_id)
    route = replace(route, owner_epoch=record.owner_epoch, thread_epoch=5)
    gateway.resolve = lambda *_: route

    next_transfer = gateway.request_transfer(*args, "desk")
    assert next_transfer.transfer_id != ctx["transfer"].transfer_id
    with gateway.store.control(route) as (conn, _):
        evidence = gateway.store.attempt_evidence(conn, route, next_transfer.transfer_id)
        assert evidence.transfer_id != ctx["local"]
        assert evidence.status == "REQUESTED" and evidence.connection is None
        next_local = evidence.transfer_id

    gateway.transfer_result(*args, next_transfer.transfer_id, TransferState.RINGING)
    with gateway.store.control(route) as (conn, _):
        evidence = gateway.store.attempt_evidence(conn, route, next_transfer.transfer_id)
        assert evidence.transfer_id == next_local
        assert evidence.status == "RINGING" and evidence.connection is None


def test_transfer_id_rejects_contradictory_mapping_in_same_session(call):
    """同 session 矛盾映射：原轉接 A 已接通並交還後，另一遠端 B 的事件把
    payload.local 指向 A 留下的 local，必須拒絕；不得讓 B 沿用 A 已交還的
    歷史接通證據，也不得破壞 A 自身原有的合法 local 歸屬。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, b, args = ctx["gateway"], ctx["route"], ctx["b"], ctx["args"]

    def good_reader(name, current, epoch):
        return ref(ctx["x"], uid())

    gateway.store.resume_reader = good_reader
    gateway.release(*args, ctx["transfer"].transfer_id)

    forged_remote = uid()
    with gateway.store.transaction(route) as conn:
        _forge_transfer_requested(
            conn, tenant_id=b.tenant_id, session_id=route.session_id, thread_id=b.thread_id,
            event_key_transfer_id=forged_remote, payload_transfer_id=forged_remote, local=ctx["local"])
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            gateway.store.transfer_id(conn, route, forged_remote)
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            gateway.store.attempt_evidence(conn, route, forged_remote)


def test_transfer_id_rejects_contradictory_mapping_for_same_remote(call):
    """同 session 矛盾映射（反向）：原轉接 A 已接通並交還後，在同一 session
    發起新轉接 B（尚未接通），另一筆偽造事件改用不同的 event_key_transfer_id
    當事件 id（避開以 id 查詢的單列比對），卻在 payload.transfer_id 寫成 A、
    payload.local 寫成 B 的 local。以 A 查核時只按 id 查詢仍會取出 A 原本的
    合法事件（local=A 的 local），必須額外核對是否有其他事件也聲稱
    payload.transfer_id=A 卻指向不同 local，並一律拒絕；B 自身仍可正常查到
    等待中、尚未接通的狀態。A 的正向核對須在發起 B 前完成：交還只把 session
    快照更新到既有收據契約認可的 ACTIVE，發起 B 會把 session 轉成
    TRANSFERRING，不在該契約核對的狀態範圍內。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, b, args = ctx["gateway"], ctx["route"], ctx["b"], ctx["args"]

    def good_reader(name, current, epoch):
        return ref(ctx["x"], uid())

    gateway.store.resume_reader = good_reader
    record = gateway.release(*args, ctx["transfer"].transfer_id)
    route = replace(route, owner_epoch=record.owner_epoch, thread_epoch=5)
    gateway.resolve = lambda *_: route

    # 發起 B 前：A 仍可讀到自己已交還的歷史接通。
    with gateway.store.control(route) as (conn, _):
        prior = gateway.store.attempt_evidence(conn, route, ctx["transfer"].transfer_id)
        assert prior.status == "CONNECTED" and prior.connection is not None

    next_transfer = gateway.request_transfer(*args, "desk")
    with gateway.store.control(route) as (conn, _):
        # 注入前：B 等待中、尚未接通。
        evidence = gateway.store.attempt_evidence(conn, route, next_transfer.transfer_id)
        assert evidence.status == "REQUESTED" and evidence.connection is None
        next_local = evidence.transfer_id

    with gateway.store.transaction(route) as conn:
        _forge_transfer_requested(
            conn, tenant_id=b.tenant_id, session_id=route.session_id, thread_id=b.thread_id,
            event_key_transfer_id=uid(), payload_transfer_id=ctx["transfer"].transfer_id, local=next_local)
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            gateway.store.transfer_id(conn, route, ctx["transfer"].transfer_id)
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            gateway.store.attempt_evidence(conn, route, ctx["transfer"].transfer_id)
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            gateway.store.transfer_id(conn, route, next_transfer.transfer_id)
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            gateway.store.attempt_evidence(conn, route, next_transfer.transfer_id)


def test_provider_result_is_linked_once_and_only_to_its_operation(call):
    """落帳核對供應商回傳的範圍。相同結果重複落帳不再寫入，換編號或換操作都拒絕。"""
    gateway, route = call
    b, key = route.binding, uid()
    args = b.tenant_id, b.provider_ref
    remote = gateway.request_transfer(*args, "desk", attempt_id=key)
    store = gateway.store

    def events(conn):
        return conn.execute("""SELECT event_type,payload->>'local' FROM outbox_event WHERE tenant_id=%s
                               AND aggregate_type='VoiceGatewayTransfer' ORDER BY sequence""",
                            (b.tenant_id,)).fetchall()

    with store.control(route) as (conn, _):
        operation = dict(route.gateway(), local=key, destination="desk", target_queue="travel:desk",
                         owner_epoch=1, admission_epoch=1, identity_grant_id=route.identity_grant_id)
        before = events(conn)
        assert before == [("VoiceGateway.TransferDispatching", key), ("VoiceGateway.TransferRequested", key)]
        assert store.unlinked_transfer(conn, route) is None
        store.link_transfer(conn, route, operation, remote)
        for change in (dict(tenant_id=uid()), dict(catalog_id="other"), dict(voice_session_id=uid()),
                       dict(target_queue="travel:other")):
            with pytest.raises(PermissionError, match="foreign transfer result"):
                store.link_transfer(conn, route, operation, replace(remote, **change))
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            store.link_transfer(conn, route, operation, replace(remote, transfer_id="tr_other"))
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            store.link_transfer(conn, route, dict(operation, local=uid()), remote)
        # 沒有提交過的操作不能憑供應商結果補出映射。
        with pytest.raises(PermissionError, match="ambiguous transfer mapping"):
            store.link_transfer(conn, route, dict(operation, local=uid()), replace(remote, transfer_id="tr_new"))
        assert events(conn) == before

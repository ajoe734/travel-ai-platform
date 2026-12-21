"""僅替換來源與外部供應商。正式 app_role、主線、授權、售後交易、原鍵重播。"""
import pytest

from db.repository import conversation_repository as threads, full_v1
from db.repository.full_v1.thread_scope import issue_grant
from services.aftercare.service import Aftercare
from services.aftercare.thread_tools import RemedySelection, submit_remedy
from tests.db.full_v1_aftercare.test_application import Source
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import grant, inbound, ref, room, stores, uid


def prepare(conn, stores, purpose="CANCEL"):
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        owner = lease["owner"]["id"]
        source = Source(owner, conn)
        payment = None
        if purpose == "REFUND":
            payment = uid()
            conn.execute("""INSERT INTO payment (tenant_id,id,order_id,collector_account,environment,
                         currency,currency_scale_ref,captured_amount_minor_units,external_transaction_id)
                         VALUES (%s,%s,%s,'mock-collector','MOCK','TWD','iso4217-TWD',1800,'original')""",
                         (tenant, payment, x["order"]))
        else:
            source.changes.update(amount=0)
        if purpose == "RESCHEDULE":
            source.changes.update(available=True, new_slot="tomorrow", original_price=1800, new_price=1800)
        sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
        link = grant(conn, x, sid, conversation, source.subject["actor_id"])
        link.update(purpose=purpose, identity_grant=ref(x, uid()),
                    challenge=dict(link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, link, session_id=sid)
        event = dict(inbound(x, sid, 1), identity_grant=link["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=account,
                                    expected_revision=0, event=event) == "CREATED"
        b = dict(schema_version="1.1", tenant_id=tenant, environment=threads.scope(conn)[1],
                 thread=lease["thread"], thread_revision=1, session=ref(x, sid),
                 conversation=ref(x, conversation), subject=link["identity"]["subject"], case=link["case"],
                 channel_identity=link["identity"]["channel_identity"], link_revision=1,
                 identity_grant=link["identity_grant"], owner=lease["owner"], owner_epoch=1,
                 owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                 resource=link["resource"], purpose=purpose, demand_revision=1)
        source.approved = Aftercare(source, source).preview(
            conn, actor=owner, order_id=x["order"], work_id=x["work"], operation=purpose, payment_id=payment, option="standard")
    selected = RemedySelection(b, source.approved["id"], source.approved["hash"], "v1")
    execution = dict(schema_version="1.0", tenant_id=tenant, scope="EXECUTION", case=b["case"],
                     work=b["work"], owner_revision=0, owner=dict(actor_kind="AI_AGENT", actor_id=owner))

    return source, selected, execution, link["identity"]


def test_thread_cancel_rolls_back_lost_channel_and_replays_once(conn, stores):
    actor, x, _ = stores
    source, selected, execution, _ = prepare(conn, stores)
    b = selected.binding
    tenant, thread, owner = x["store"], b["thread"]["id"], source.actor

    def submit(enabled):
        return submit_remedy(conn, authority=source, provider=source, selected=selected, store_actor=actor,
                                  reload=lambda c, binding: (selected, execution, enabled))

    with pytest.raises(PermissionError, match="selection"):
        submit(False)
    assert not source.calls
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("SELECT count(*) FROM remedy_action WHERE preview_id=%s",
                            (selected.preview,)).fetchone() == (0,)
    source.replies = ["TIMEOUT"]
    first = submit(True)
    assert first["state"] == "UNKNOWN"
    assert submit(True)["id"] == first["id"]
    assert [method for method, _ in source.calls] == ["submit"]

    # 同一旅客在語音重新試算，不能把新 preview 當成另一筆取消，也不能沿用 LINE grant。
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        voice, _, room_id = room(conn, x, "VOICE", thread, [x["case"]])
        voice_link = grant(conn, x, voice, room_id, source.subject["actor_id"])
        voice_link.update(purpose="CANCEL", identity_grant=ref(x, uid()),
                          challenge=dict(voice_link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, voice_link, session_id=voice)
        voice_binding = dict(b, session=ref(x, voice), conversation=ref(x, room_id),
                             channel_identity=voice_link["identity"]["channel_identity"],
                             identity_grant=voice_link["identity_grant"])
        request = dict(actor=owner, order_id=x["order"], work_id=x["work"],
                       operation="CANCEL", option="standard")
        renewed = Aftercare(source, source).preview(conn, **request)
        assert renewed["id"] != selected.preview and renewed["hash"] == selected.digest
    selected = RemedySelection(voice_binding, renewed["id"], renewed["hash"], "v1")
    with pytest.raises(PermissionError, match="selection"):
        submit(False)
    assert submit(True) == dict(id=first["id"], state="UNKNOWN")

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        source.changes.update(fee=1)
        changed = Aftercare(source, source).preview(conn, **request)
    selected = RemedySelection(voice_binding, changed["id"], changed["hash"], "v1")
    with pytest.raises(ValueError, match="相同操作內容不同"):
        submit(True)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("""SELECT id::text,business_key,state FROM remedy_action
                               WHERE tenant_id=%s AND work_id=%s""", (tenant, x["work"])).fetchall() == [
            (first["id"], source.calls[0][1], "UNKNOWN")]
    assert [method for method, _ in source.calls] == ["submit"]


@pytest.mark.parametrize("purpose", ["CANCEL", "REFUND", "RESCHEDULE"])
@pytest.mark.parametrize("initial", ["TIMEOUT", "PENDING", "CRASH", "HANDOFF"])
def test_agent_aftercare_restart(conn, stores, app_database_url, purpose, initial, monkeypatch):
    from dataclasses import replace
    from db.repository import db
    from services.aftercare.service import operation_key
    from services.aftercare.thread_tools import RemedyRuntime
    from services.conversations.agent import View, run_turn
    from services.conversations.context import read_tool_receipts

    actor, x, _ = stores
    source, chosen, owner, _ = prepare(conn, stores, purpose)
    b = chosen.binding
    tenant, plan = x["store"], source.approved["plan"]
    key = operation_key(plan["order"], purpose, plan["source"])
    name = "aftercare." + purpose.lower()
    tool = name + ".propose"
    proposal = dict(schema_version="1.1", tenant_id=tenant, binding=b, proposal=ref(x, chosen.preview),
                    proposal_revision=1, request_hash=chosen.digest, expires_at=plan["source"]["expires_at"],
                    output=dict(tool=tool))
    origin = dict(schema_version="1.0", tenant_id=tenant, source=ref(x, x["source"]), account=ref(x, x["account"]),
                  scope=ref(x, tenant), external_ref="mock", observed_at="2026-01-01T00:00:00Z",
                  source_revision="1", usage="ACTIVE", purpose=purpose)
    operation = dict(schema_version="1.0", tenant_id=tenant, actor=owner["owner"], ownership=owner,
                     task=ref(x, uid()), resource=b["resource"], target_revision=plan["order"]["revision"],
                     demand_revision=1, operation=name, business_key=key, request_hash=chosen.digest,
                     policy_version="v1", source=origin)
    store = dict(tenant_id=tenant, actor_id=actor)

    def turn(connection, binding, request, reload):
        def read(c):
            rows = read_tool_receipts(c, binding)
            return View(binding, [], [] if rows else [proposal], rows, operation if not rows else None)

        return run_turn(transaction=lambda: full_v1.store_transaction(connection, **store), read=read,
                        model=lambda context: dict(tool=request), holder="test",
                        aftercare=RemedyRuntime(connection, actor, source, source, reload))

    def valid(c, binding):
        return chosen, owner, True

    for wrong in [(chosen, owner, False), (replace(chosen, policy_version="v2"), owner, True),
                  (chosen, dict(owner, owner_revision=1), True)]:
        with pytest.raises((ValueError, PermissionError)):
            turn(conn, b, tool, lambda c, binding: wrong)
    with full_v1.store_transaction(conn, **store):
        assert not read_tool_receipts(conn, b)
        assert not conn.execute("SELECT 1 FROM remedy_action WHERE business_key=%s", (key,)).fetchone()
    assert source.calls == []
    handoff = initial == "HANDOFF"
    if handoff:
        initial = "TIMEOUT"
    revision = 3
    if initial == "CRASH":
        from datetime import timedelta
        from services.aftercare import service
        from services.execution import thread_receipts
        outbox = thread_receipts.outbox_inbox_repository
        append = outbox.append_next_outbox_event

        def crash_after_write(c, **kwargs):
            append(c, **kwargs)
            if kwargs["payload"]["result"]["status"] == "SUCCEEDED":
                raise RuntimeError("simulated crash before commit")

        source.replies = ["SUCCEEDED", "SUCCEEDED"]
        with monkeypatch.context() as patch:
            patch.setattr(outbox, "append_next_outbox_event", crash_after_write)
            with pytest.raises(RuntimeError, match="simulated crash"):
                turn(conn, b, tool, valid)
        revision = 2
        with full_v1.store_transaction(conn, **store):
            result = read_tool_receipts(conn, dict(b, thread_revision=revision))[0].result
            assert result["status"] == "ACCEPTED"
            assert conn.execute("SELECT state FROM remedy_action WHERE id=%s",
                                (operation["task"]["id"],)).fetchone() == ("SUBMITTED",)
            assert conn.execute("SELECT revision,status FROM order_record WHERE id=%s",
                                (x["order"],)).fetchone() == (operation["target_revision"], "CONFIRMED")
        clock = service.clock
        monkeypatch.setattr(service, "clock", lambda c: clock(c) + timedelta(minutes=3))
    else:
        source.replies = [initial, "SUCCEEDED"]
        result = turn(conn, b, tool, valid)
        assert result["status"] == ("UNKNOWN" if initial == "TIMEOUT" else "PENDING")
    assert result["operation"] == name and result["task"] == operation["task"]
    with db.connect(app_database_url) as fresh:
        source.conn = fresh
        with full_v1.store_transaction(fresh, **store):
            sid, _, conversation = room(fresh, x, "VOICE", b["thread"]["id"], [x["case"]])
            link = grant(fresh, x, sid, conversation, source.subject["actor_id"])
            link.update(purpose=purpose, identity_grant=ref(x, uid()),
                        challenge=dict(link["challenge"], challenge=ref(x, uid())))
            issue_grant(fresh, link, session_id=sid)
            voice = dict(b, thread_revision=revision, session=ref(x, sid), conversation=ref(x, conversation),
                         identity_grant=link["identity_grant"], channel_identity=link["identity"]["channel_identity"])
            assert read_tool_receipts(fresh, voice)[0].result == result
        assert turn(fresh, voice, tool, valid) == result
        assert source.calls == [("submit", key)]
        if initial != "PENDING":
            with pytest.raises(PermissionError):
                turn(fresh, voice, "receipt.lookup", lambda c, binding: (None, owner, False))
            assert source.calls == [("submit", key)]
        lookup = valid
        if handoff:
            from datetime import datetime, timezone
            from services.conversations.ownership import LeaseEvent, apply_thread_event
            from services.execution import engine

            now = datetime.now(timezone.utc).isoformat()
            work = dict(case_id=x["case"], work_id=x["work"])
            request = LeaseEvent(event_id=uid(), kind="REQUEST", expected_epoch=1,
                                 thread=b["thread"], attempt=ref(x, uid()))
            claim = replace(request, kind="CLAIM", event_id=uid(), expected_epoch=2,
                            actor=ref(x, actor), source="INBOX", accepted_evidence=ref(x, uid()),
                            connected_evidence=ref(x, uid()))
            proof = dict(thread=request.thread, attempt=request.attempt, actor=claim.actor,
                         expected_epoch=2, accepted=claim.accepted_evidence,
                         connected=claim.connected_evidence, outcome="CLAIMED")
            with full_v1.store_transaction(fresh, **store):
                apply_thread_event(fresh, request)
                human = apply_thread_event(fresh, claim, read_evidence=lambda *_: proof)
                taken = engine.take_over_work(fresh, tenant_id=tenant, **work, reason="inbox", now=now,
                                              new_owner=dict(actor_kind="EMPLOYEE", actor_id=actor))
            assert human["state"] == "HUMAN_ACTIVE"
            voice.update(owner_epoch=human["owner_epoch"], owner_revision=taken["owner_revision"],
                         work_revision=taken["work"]["revision"])
            with pytest.raises(ValueError, match="AI reply owner"):
                turn(fresh, voice, "receipt.lookup", valid)
            assert source.calls == [("submit", key)]
            with full_v1.store_transaction(fresh, **store):
                apply_thread_event(fresh, replace(request, kind="RETURN", event_id=uid(),
                                                  expected_epoch=human["owner_epoch"], actor=claim.actor))
            resumed = engine.return_work_to_ai(lambda: db.connect(app_database_url), **store, **work,
                                               ai_owner=owner["owner"], source_reader=lambda: {"price": 1800},
                                               ai_proposal={}, now=now)
            assert resumed["owner_revision"] == 2 and resumed["owner_epoch"] == 5
            voice.update(owner_epoch=resumed["owner_epoch"], owner_revision=resumed["owner_revision"])
            with pytest.raises(ValueError, match="execution ownership"):
                turn(fresh, voice, "receipt.lookup", valid)
            assert source.calls == [("submit", key)]

            def lookup(c, binding):
                return None, dict(owner, owner_revision=resumed["owner_revision"]), True

        final = turn(fresh, voice, "receipt.lookup", lookup)
        assert final["binding"] == b and final["business_key"] == key
        if initial != "PENDING":
            assert final["status"] == "SUCCEEDED"
            assert source.calls == [("submit", key), ("lookup", key)]
            voice["thread_revision"] += 1
        else:
            assert final == result and source.calls == [("submit", key)]
        with full_v1.store_transaction(fresh, **store):
            assert read_tool_receipts(fresh, voice)[0].result == final
            assert fresh.execute("""SELECT id::text,state FROM remedy_action WHERE tenant_id=%s
                                  AND business_key=%s""", (tenant, key)).fetchall() == [
                                      (operation["task"]["id"], final["status"])]
            if purpose == "REFUND":
                assert fresh.execute("""SELECT refunded_amount_minor_units,reserved_amount_minor_units
                                      FROM payment WHERE tenant_id=%s AND id=%s AND order_id=%s""",
                                     (tenant, plan["order"]["payment"]["id"], x["order"])).fetchone() == (
                                         (60, 0) if initial != "PENDING" else (0, 60))
        if initial == "PENDING":
            # 既有背景 worker 帶登入身分查核。渠道重播只能看到新收據，不得再補查。
            with fresh.transaction():
                fresh.execute("SELECT set_config('app.actor_id',%s,false)", (actor,))
            observation = Aftercare(source, source).reconcile(fresh, tenant_id=tenant, action=operation["task"]["id"])
            assert observation["state"] == "SUCCEEDED"
            voice["thread_revision"] += 1
            assert turn(fresh, voice, "receipt.lookup", valid)["status"] == "SUCCEEDED"
            assert source.calls == [("submit", key), ("lookup", key)]


@pytest.mark.parametrize("purpose", ["CANCEL", "RESCHEDULE", "REFUND"])
def test_submit_denied_before_provider(conn, stores, purpose):
    from dataclasses import replace
    actor, x, _ = stores
    source, chosen, execution, identity = prepare(conn, stores, purpose)
    b = chosen.binding
    for change in (dict(demand_revision=2), dict(owner_revision=1), dict(owner_epoch=2),
                   dict(case_revision=2), dict(work_revision=2), dict(resource=ref(x, x["case"]))):
        current = replace(chosen, binding=dict(b, **change))
        with pytest.raises((ValueError, PermissionError)):
            submit_remedy(conn, authority=source, provider=source, selected=current, store_actor=actor,
                          reload=lambda c, binding: (current, execution, True))
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        full_v1.append_identity(conn, dict(identity, status="REVOKED", revision=2,
                                           revocation=ref(x, uid())), case_id=x["case"])
    with pytest.raises(PermissionError):
        submit_remedy(conn, authority=source, provider=source, selected=chosen, store_actor=actor,
                      reload=lambda c, binding: (chosen, execution, True))
    assert not source.calls
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        assert not conn.execute("SELECT 1 FROM remedy_action WHERE preview_id=%s", (chosen.preview,)).fetchone()


@pytest.mark.parametrize("purpose", ["CANCEL", "RESCHEDULE", "REFUND"])
def test_submit_race_uses_one_original_key(conn, stores, app_database_url, purpose):
    from concurrent.futures import ThreadPoolExecutor
    from copy import copy
    from threading import Barrier
    from db.repository import db
    from services.aftercare.service import operation_key

    actor, x, _ = stores
    source, selected, execution, _ = prepare(conn, stores, purpose)
    plan = source.approved["plan"]
    key = operation_key(plan["order"], purpose, plan["source"])
    ready = Barrier(2)
    source.replies = ["PENDING"]

    def dispatch(_):
        with db.connect(app_database_url) as independent:
            boundary = copy(source)
            boundary.conn = independent
            ready.wait(timeout=15)
            return submit_remedy(independent, authority=boundary, provider=boundary, selected=selected,
                                 store_actor=actor, reload=lambda c, b: (selected, execution, True))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(dispatch, range(2))
    assert first["id"] == second["id"]
    assert source.calls == [("submit", key)]
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        assert conn.execute("""SELECT id::text,state FROM remedy_action WHERE tenant_id=%s
                            AND business_key=%s""", (x["store"], key)).fetchall() == [(first["id"], "PENDING")]

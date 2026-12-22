"""FV1-ACCEPT-CROSS：UCV-AT-001 LINE 開案後驗證身份續接電話、UCV-AT-004 未驗證不合併身份。

沿用 tests/db/full_v1_schema/test_thread.py 的 stores/room/grant 與
tests/db/full_v1_execution/test_thread_lease.py 的 start，建立真實 PG16 Thread／Case／
ChannelIdentityLink，核對正式 services.conversations.context 讀取路徑；UCV-AT-004 另核對
services.conversations.durable.PersistentIdentityResolver 這條獨立的 identity_link 解析路徑。
"""
from db.repository import conversation_repository as threads
from db.repository import full_v1
from services.conversations.context import ScopedEvent, build_agent_context, read_agent_events
from services.conversations.durable import IdentityIds, PersistentIdentityResolver, append_verified_identity
from services.conversations.identity_resolution import Message, Subject
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import grant, inbound, ref, room, stores, uid  # noqa: F401


def test_line_then_verified_phone_continues_same_case_without_reask(conn, stores):
    """UCV-AT-001：LINE 開案並驗證身份後改打電話，仍是同一 Thread／Case，AI 從電話端
    重讀即可取得 LINE 端已確認訊息，不須旅客重複提供。"""
    actor, x, _ = stores
    store = dict(tenant_id=x["store"], actor_id=actor)
    subject = uid()
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]

        line_sid, line_account, line_room = room(conn, x, "LINE", thread, [x["case"]])
        line_link = grant(conn, x, line_sid, line_room, subject)
        confirmed = dict(inbound(x, line_sid, 1), identity_grant=line_link["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=line_account,
                                    expected_revision=0, event=confirmed) == "CREATED"

        # 旅客驗證身份並打電話續談：同一 subject 在同一 Thread／Case 建立第二個已驗證連結。
        voice_sid, _, voice_room = room(conn, x, "VOICE", thread, [x["case"]])
        voice_link = grant(conn, x, voice_sid, voice_room, subject)
        assert voice_link["case"] == line_link["case"] == ref(x, x["case"])
        assert voice_link["identity"]["subject"] == line_link["identity"]["subject"] == ref(x, subject)

        tenant, environment = threads.scope(conn)
        binding = dict(schema_version="1.1", tenant_id=tenant, environment=environment,
                       thread=lease["thread"], thread_revision=1, session=ref(x, voice_sid),
                       conversation=ref(x, voice_room), subject=ref(x, subject), case=voice_link["case"],
                       channel_identity=voice_link["identity"]["channel_identity"], link_revision=1,
                       identity_grant=voice_link["identity_grant"], owner=lease["owner"], owner_epoch=1,
                       owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                       resource=voice_link["resource"], purpose="BOOK", demand_revision=1)

        # 電話端的 binding 重讀，取得 LINE 端送出的同一則訊息，證明同一 Thread／Case 延續。
        rows = read_agent_events(conn, binding)
        assert rows == [ScopedEvent(binding, confirmed)]

        context = build_agent_context(tenant_id=tenant, environment=environment, binding=binding,
                                      lease=lease, link=voice_link, now="2026-12-22T00:00:00Z", events=rows)
        # AI 延續已確認需求：電話端 AgentContext 直接看到 LINE 端已確認的事件，不要求重問。
        assert context["latest_events"] == [confirmed["event_id"]]
        assert context["binding"]["thread"] == lease["thread"]
        assert context["binding"]["case"] == ref(x, x["case"])


def test_matching_contact_without_verification_blocks_merge_and_order_disclosure(conn, stores):
    """UCV-AT-004：只知道相同電話號碼或 Email、未完成身份驗證，不得合併身份或揭露私人訂單。

    對照組：同一案件先有一筆已驗證的 identity_link，resolve() 回傳含真實 order_id 的
    CaseView。未驗證的第二個 subject 即使宣稱同一聯絡方式，resolve()／current_view()
    都必須回傳 None，不能讀到案件、訂單或 Work。
    """
    actor, x, _ = stores
    store = dict(tenant_id=x["store"], actor_id=actor)
    verified_subject = Subject(x["store"], "LINE", uid())
    verified_ids = IdentityIds(link_id=uid(), conversation_id=uid(), channel_identity_id=uid(),
                               subject_id=verified_subject.subject_id, traveler_id=uid(), proof_id=uid())
    with full_v1.store_transaction(conn, **store):
        append_verified_identity(conn, tenant_id=x["store"], case_id=x["case"], ids=verified_ids)

        def identity_ids(subject):
            return verified_ids if subject == verified_subject else None

        resolver = PersistentIdentityResolver(conn, identity_ids)

        verified_view = resolver.resolve(Message(
            verified_subject, "line-1", verified_ids.conversation_id, "旅客", "我要查訂單", x["case"]))
        assert verified_view is not None
        assert verified_view.case_id == x["case"] and x["order"] in verified_view.order_ids

        # 只有相同電話／Email 線索，未完成驗證：resolver 找不到已驗證連結，回傳 None。
        unverified_caller = Subject(x["store"], "VOICE", uid())
        assert resolver.resolve(Message(
            unverified_caller, "voice-1", verified_ids.conversation_id, "旅客", "我是本人", x["case"])) is None
        assert resolver.current_view(unverified_caller, x["case"]) is None

        # 即使宣稱同一 conversation／case，身份仍未合併：current_view 仍須為 None，不揭露訂單。
        assert resolver.current_view(verified_subject, x["case"]) is not None
        claimed_as_verified = Subject(x["store"], "VOICE", verified_subject.subject_id)
        assert resolver.current_view(claimed_as_verified, x["case"]) is None

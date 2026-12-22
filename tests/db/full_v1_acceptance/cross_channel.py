"""UCV-AT 跨渠道案例共用的組裝。僅合成身分證據與渠道內容，其餘走正式 repository。"""
from dataclasses import replace

from db.repository import case_repository, conversation_repository as threads, work_repository
from services.conversations.context import build_agent_context, read_agent_events
from services.conversations.ownership import LeaseEvent, apply_thread_event, database_now
from tests.db.full_v1_schema.test_thread import END, grant, inbound, ref, room, uid


def open_channel(conn, x, lease, channel, subject):
    """在既有 Thread 開啟已驗證渠道，回傳 (可信 binding, 渠道帳號, 身分連結)。"""
    tenant, environment = threads.scope(conn)
    sid, account, conversation = room(conn, x, channel, lease["thread"]["id"], [x["case"]])
    link = grant(conn, x, sid, conversation, subject)
    case = case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])
    work = work_repository.get_work(conn, tenant_id=tenant, work_id=x["work"])
    binding = dict(schema_version="1.1", tenant_id=tenant, environment=environment,
                   thread=lease["thread"], thread_revision=1, session=ref(x, sid),
                   conversation=ref(x, conversation), subject=ref(x, subject), case=link["case"],
                   channel_identity=link["identity"]["channel_identity"], link_revision=1,
                   identity_grant=link["identity_grant"], owner=lease["owner"],
                   owner_epoch=lease["owner_epoch"], owner_revision=case["owner_revision"],
                   work=ref(x, x["work"]), work_revision=work["revision"], case_revision=case["revision"],
                   resource=link["resource"], purpose="BOOK", demand_revision=case["demand_revision"])
    return binding, account, link


def message(x, binding, sequence, **changes):
    """binding 沒有 identity_grant 時，事件不帶旅客授權，僅供稽核與真人工作台使用。"""
    event = dict(inbound(x, binding["session"]["id"], sequence), **changes)
    if "identity_grant" in binding:
        event["identity_grant"] = binding["identity_grant"]
    return event


def ai_reply(x, binding, sequence, **changes):
    event = message(x, binding, sequence, **changes)
    event.update(event_type="AI_RESPONSE", owner_epoch=binding["owner_epoch"],
                 actor=dict(actor_kind="AI_AGENT", actor_id=binding["owner"]["id"]))
    del event["source_event_id"], event["producer"]
    return event


def human_reply(x, binding, sequence, *, actor, epoch, owner_revision, cause):
    event = message(x, binding, sequence)
    event.update(event_type="HUMAN_RESPONSE", owner_epoch=epoch, owner_revision=owner_revision, causation_id=cause,
                 actor=dict(actor_kind="EMPLOYEE", actor_id=actor,
                            on_behalf_of_case_owner_revision=owner_revision))
    del event["source_event_id"], event["producer"]
    return event


def append(conn, binding, account, event):
    return threads.append_event(conn, thread_id=binding["thread"]["id"], account_id=account,
                                expected_revision=event["sequence"] - 1, event=event)


def proposal_for(binding, *, proposal, revision=1, request_hash="a" * 64, expires_at=END):
    return dict(schema_version="1.1", tenant_id=binding["tenant_id"], binding=binding, proposal=proposal,
                proposal_revision=revision, request_hash=request_hash, expires_at=expires_at,
                output=dict(tool="booking.propose"))


def agent_context(conn, binding, lease, link, proposals=()):
    """以當前 PG 投影重建該渠道 AI 能看到的內容。"""
    events = read_agent_events(conn, binding)
    return build_agent_context(tenant_id=binding["tenant_id"], environment=binding["environment"],
                               binding=binding, lease=lease, link=link, now=database_now(conn),
                               events=events, proposals=proposals)


def tool_authority(binding, lease, link, proposal):
    """commit_ai_tool 的鎖內重讀。執行權取自 binding，事件、身分與版本重新讀 PG。"""
    ownership = dict(schema_version="1.0", tenant_id=binding["tenant_id"], scope="EXECUTION",
                     case=binding["case"], work=binding["work"], owner_revision=binding["owner_revision"],
                     owner=dict(actor_kind="AI_AGENT", actor_id=binding["owner"]["id"]))

    def reload(conn, current):
        return dict(context=agent_context(conn, current, lease, link, [proposal]), link=link,
                    ownership=ownership, proposal=proposal)

    return reload


def claim_from_inbox(conn, x, lease, actor):
    """真人由文字收件匣認領，走正式 REQUEST／CLAIM 轉移與證據核對。"""
    request = LeaseEvent(event_id=uid(), kind="REQUEST", expected_epoch=lease["owner_epoch"],
                         thread=lease["thread"], attempt=ref(x, uid()))
    waiting = apply_thread_event(conn, request)
    claim = replace(request, event_id=uid(), kind="CLAIM", source="INBOX", actor=ref(x, actor),
                    expected_epoch=waiting["owner_epoch"], accepted_evidence=ref(x, uid()),
                    connected_evidence=ref(x, uid()))
    proof = dict(thread=claim.thread, attempt=claim.attempt, actor=claim.actor,
                 expected_epoch=claim.expected_epoch, accepted=claim.accepted_evidence,
                 connected=claim.connected_evidence, outcome="CLAIMED")
    return apply_thread_event(conn, claim, read_evidence=lambda *_: proof), claim

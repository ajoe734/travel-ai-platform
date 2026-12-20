"""以正式語音命令及提交後的交接紀錄核對會話邊界。"""
import pytest

from db.repository import db
from services.voice.errors import PaymentHandoffOwnershipRejected
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_case_wide_correction import active


LINK = "payment-link://checkout/synthetic"


def count(conn, scope):
    return conn.execute(
        "SELECT count(*) FROM voice_payment_handoff WHERE tenant_id=%s AND session_id=%s",
        (scope["tenant_id"], scope["session_id"]),
    ).fetchone()[0]


def test_terminal_handoff(conn, tenant_a, case_factory):
    voice = VoiceService()
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, tenant_a, case_id)
        voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK)

    results = {}
    for command in (voice.disconnect_session, voice.close_session):
        with db.tenant_transaction(conn, tenant_a):
            status = command(conn, **scope)["status"]
        with db.tenant_transaction(conn, tenant_a):
            before = count(conn, scope)
            try:
                voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK)
            except PaymentHandoffOwnershipRejected:
                outcome = "rejected"
            else:
                outcome = "accepted"
        with db.tenant_transaction(conn, tenant_a):
            results[status] = (outcome, count(conn, scope) - before)
    assert results == {"DISCONNECTED": ("rejected", 0), "CLOSED": ("rejected", 0)}

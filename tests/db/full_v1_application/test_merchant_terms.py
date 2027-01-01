"""隔離 PG16 受管導入限期補充（MerchantTerms）：重疊正式條件拒絕、跨版保留與撤回。"""
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest

from db.repository import db
from db.seeds import full_v1 as seed
from services.application.terms import MerchantTermGrant
from services.data_governance import access as governance
from services.organization.context import StoreSession
from services.source_context import service as sources
from services.source_context.model import Fact
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_merchant_settings import selected_merchant_store, stores
from tests.db.full_v1_onboarding.test_question_bank_onboarding import onboarding_schema
from tests.db.full_v1_source_context.test_ragflow_isolation import install


__all__ = ("install", "onboarding_schema", "stores")


def test_pg_merchant_terms_preview_save_overlap_and_withdraw(stores, app_database_url, admin_database_url):
    manager, north, _, _ = stores
    account_id = str(uuid4())
    origin_id = str(uuid4())
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        now = admin.execute("SELECT clock_timestamp()").fetchone()[0]
        admin.execute(
            """INSERT INTO source_account (tenant_id, id, source_id, channel)
               VALUES (%s, %s, %s, 'WEB') ON CONFLICT DO NOTHING""",
            (north["store"], account_id, origin_id),
        )
    with db.connect(app_database_url) as conn:
        session = StoreSession(conn, organization_id=manager.org, actor_id=manager.actor)
        scope = session.switch(north["store"])
        with session.command(scope) as ctx:
            source = dict(seed.source(north), purpose="guest_terms", external_ref=f"web:{origin_id}",
                          source_revision="v1", observed_at=(now - timedelta(hours=1)).isoformat())
            source["account"] = dict(tenant_id=north["store"], id=account_id)
            source["source"] = dict(tenant_id=north["store"], id=origin_id)
            rev = sources.record(
                ctx, source, source_id=origin_id, expected_revision=0, confirmed=True,
                kind="WEB", fragment_ref="web:1",
                facts=[Fact("含接送", "WEB", "transfer", "原條件", "原條件仍見網站",
                            now - timedelta(hours=1), now + timedelta(days=90))],
                valid_until=now + timedelta(days=90),
            )
            governance.consent(ctx, origin_id, "guest_terms", revision=rev, evidence_ref="web-grant",
                               allowed_until=now + timedelta(days=90), retain_until=now + timedelta(days=120),
                               retention_basis="BUSINESS")

    grant = MerchantTermGrant(
        tenant_id=north["store"], actor_id=manager.actor, channel="WEB",
        account_id=account_id, evidence_ref="term-grant-1",
        targets=frozenset({("含接送", "transfer")}),
        approved_at=now - timedelta(hours=1),
        allowed_until=now + timedelta(days=60),
        retain_until=now + timedelta(days=120),
        retention_basis="BUSINESS",
    )
    with selected_merchant_store(stores, app_database_url) as app:
        app._store.onboarding_terms = lambda _cmd, ch: grant if ch == "WEB" else None
        status, ctx = _call(app, "/v1/context", "merchant")
        assert status == 200
        headers = {"HTTP_X_STORE_SNAPSHOT": ctx["store_snapshot"]}
        start = dict(action="START", channel="WEB", expected_revision=0,
                     args=dict(services=["lodging"], work=["faq"]))
        assert _call(app, "/v1/onboarding/commands", "merchant", method="POST",
                     headers=headers, body=start)[0] == 200
        status, view = _call(app, "/v1/onboarding?channel=WEB", "merchant", headers=headers)
        assert status == 200
        item, = view["supplements"]
        assert item["revision"] == 0 and item["current"]["value"] == "原條件"

        start_at = (now + timedelta(days=2)).isoformat()
        end_at = (now + timedelta(days=10)).isoformat()
        preview_body = dict(action="PREVIEW_TERM", channel="WEB", expected_revision=1, args=dict(
            term=item["term"], expected_version=item["version"],
            value="暫停接送", valid_from=start_at, valid_to=end_at))
        status, preview = _call(app, "/v1/onboarding/commands", "merchant", method="POST",
                                headers=dict(headers, HTTP_IDEMPOTENCY_KEY="term-preview-1"), body=preview_body)
        assert status == 200 and preview["detail"]["before"]["value"] == "原條件"

        save_body = dict(preview_body, action="SAVE_TERM",
                         args=dict(preview_body["args"], review_ref=preview["detail"]["review_ref"]))
        status, saved = _call(app, "/v1/onboarding/commands", "merchant", method="POST",
                              headers=dict(headers, HTTP_IDEMPOTENCY_KEY="term-save-1"), body=save_body)
        assert status == 200 and saved["detail"]["revision"] == 1

        # 重播同鍵不新增版本。
        status, replay = _call(app, "/v1/onboarding/commands", "merchant", method="POST",
                               headers=dict(headers, HTTP_IDEMPOTENCY_KEY="term-save-1"), body=save_body)
        assert status == 200 and replay == saved

        # 查核補充期間前／中／後的答案。
        status, after = _call(app, "/v1/onboarding?channel=WEB", "merchant", headers=headers)
        assert status == 200
        current_item, = after["supplements"]
        for at, expected in (
            ((now + timedelta(days=1)).isoformat(), "原條件"),
            ((now + timedelta(days=5)).isoformat(), "暫停接送"),
            ((now + timedelta(days=12)).isoformat(), "原條件"),
        ):
            status, checked = _call(app, "/v1/onboarding/commands", "merchant", method="POST",
                                    headers=headers, body=dict(
                                        action="CHECK_TERM", channel="WEB", expected_revision=1, args=dict(
                                            term=current_item["term"], expected_version=current_item["version"], at=at)))
            assert status == 200 and checked["detail"]["answer"]["value"] == expected

        # 撤回補充後狀態轉為 WITHDRAWN。
        withdraw_body = dict(action="WITHDRAW_TERM", channel="WEB", expected_revision=1, args=dict(
            term=current_item["term"], expected_version=current_item["version"], reason="接送恢復正常"))
        status, w_receipt = _call(app, "/v1/onboarding/commands", "merchant", method="POST",
                                  headers=dict(headers, HTTP_IDEMPOTENCY_KEY="term-withdraw-1"), body=withdraw_body)
        assert status == 200 and w_receipt["detail"]["revision"] == 2
        status, final = _call(app, "/v1/onboarding?channel=WEB", "merchant", headers=headers)
        assert status == 200 and final["supplements"][0]["memory"]["state"] == "WITHDRAWN"

"""FV1-ACCEPT-CROSS：UCV-AT-002 電話報價回 LINE 查詢同版本、UCV-AT-003 LINE 改日期使電話報價失效。

Proposal 在正式 schema 沒有獨立資料表：quote_snapshot（db/repository/fulfillment_repository.py）
是金額、有效期與來源 citation 的落地位置；版本語意來自 case_record.demand_revision，
由 execution_repository.assert_agent_revisions 核對 binding 是否仍對應當前版本
（過期時拋出 ValueError("stale case or work")，即 Binding schema 定義的失效）。
"""
from db.repository import case_repository, execution_repository, fulfillment_repository, full_v1
from tests.db.full_v1_schema.test_thread import ref, stores, uid  # noqa: F401


def test_voice_quote_readback_via_line_same_version_amount_validity_and_citation(conn, stores):
    """UCV-AT-002：電話中取得報價，旅客回 LINE 查詢，須看到同一 proposal version、金額、
    有效期與來源 citation。"""
    actor, x, _ = stores
    tenant = x["store"]
    store = dict(tenant_id=tenant, actor_id=actor)
    quote_id = uid()
    content = {
        "service_date": "2027-01-20",
        "promise": "電話報價",
        "citation": {"source": "price-sheet-v3", "excerpt": "每房每晚 2200", "version": "etag-7"},
    }
    with full_v1.store_transaction(conn, **store):
        case_before = case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])
        quote = fulfillment_repository.create_quote_snapshot(
            conn, tenant_id=tenant, quote_id=quote_id, case_id=x["case"], content=content,
            content_hash="b" * 64, total_amount_minor_units="2200", total_currency="TWD",
            total_currency_scale_ref="iso4217-TWD", expires_at="2027-01-19T00:00:00Z")

        # 旅客回 LINE 查詢：讀取同一張 quote_snapshot，不因渠道而異。
        reread = fulfillment_repository.get_quote_snapshot(conn, tenant_id=tenant, quote_id=quote_id)
        assert reread == quote
        assert reread["total_amount_minor_units"] == quote["total_amount_minor_units"] == "2200"
        assert reread["expires_at"] == quote["expires_at"]
        assert reread["content"]["citation"] == content["citation"]
        # 版本未變：LINE 查詢沒有觸發新的 demand revision，仍是同一 proposal version。
        case_after = case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])
        assert case_after["demand_revision"] == case_before["demand_revision"]


def test_line_date_change_invalidates_voice_quote_binding_without_duplicate_order(conn, stores):
    """UCV-AT-003：電話詢價後，旅客在 LINE 修改日期，舊 proposal／確認須失效，
    須重新查價，且不得重複建立訂單。"""
    actor, x, _ = stores
    tenant = x["store"]
    store = dict(tenant_id=tenant, actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        case = case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])
        binding = dict(tenant_id=tenant, case=ref(x, x["case"]), work=ref(x, x["work"]),
                       case_revision=case["revision"], demand_revision=case["demand_revision"],
                       owner_revision=case["owner_revision"], work_revision=1)
        # 電話詢價當下，binding 仍對應目前版本。
        execution_repository.assert_agent_revisions(conn, binding)

        orders_before = conn.execute(
            "SELECT count(*) FROM order_record WHERE tenant_id=%s AND case_id=%s",
            (tenant, x["case"])).fetchone()[0]

        # 旅客在 LINE 修改日期：demand_revision 推進，電話端報價所依附的 binding 失效。
        new_revision = case_repository.revise_demand(conn, tenant_id=tenant, case_id=x["case"])
        assert new_revision == case["demand_revision"] + 1

        try:
            execution_repository.assert_agent_revisions(conn, binding)
            raised = False
        except ValueError as exc:
            raised = True
            assert "stale case or work" in str(exc)
        assert raised, "舊 proposal／確認須因日期修改而失效"

        # 重新查價：對新日期建立新的 quote_snapshot，而不是沿用或重送舊單。
        new_quote_id = uid()
        fulfillment_repository.create_quote_snapshot(
            conn, tenant_id=tenant, quote_id=new_quote_id, case_id=x["case"],
            content={"service_date": "2027-02-01", "promise": "改期後新報價"},
            content_hash="c" * 64, total_amount_minor_units="2600", total_currency="TWD",
            total_currency_scale_ref="iso4217-TWD", expires_at="2027-01-31T00:00:00Z")

        orders_after = conn.execute(
            "SELECT count(*) FROM order_record WHERE tenant_id=%s AND case_id=%s",
            (tenant, x["case"])).fetchone()[0]
        assert orders_after == orders_before, "不得因改期重新查價而重複建立訂單"

        refreshed = case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])
        refreshed_binding = dict(binding, case_revision=refreshed["revision"],
                                 demand_revision=refreshed["demand_revision"])
        execution_repository.assert_agent_revisions(conn, refreshed_binding)

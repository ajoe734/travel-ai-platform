"""商家限期補充走原 StoreSession、來源解析、逐版用途同意及撤回。只替換存取資料。"""
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from services.application.terms import MerchantTermGrant
from services.application.threads import create_application
from tests.full_v1.application.test_http_entrypoint import ACTOR, TENANT, call
from tests.full_v1.application.test_merchant_settings import managed_store, merchant
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


__all__ = ("managed_store", "merchant")
READ = "/v1/onboarding?channel=WEB"
WRITE = "/v1/onboarding/commands"
START = dict(action="START", expected_revision=0, channel="WEB", args=dict(services=["agency"], work=["faq"]))
CHANGE = dict(value="須提前一天預約接送", valid_from="2027-06-01T00:00:00+08:00", valid_to="2027-07-01T00:00:00+08:00")


def terms(merchant, monkeypatch, predicate="transfer"):
    config, db, _ = merchant
    account, origin, original = (str(uuid4()) for _ in range(3))
    db.grant = MerchantTermGrant(
        TENANT, ACTOR["actor_id"], "WEB", account, "reviewed-purpose",
        frozenset({("含接送", predicate)}), db.today - timedelta(days=1), db.today + timedelta(days=240),
        db.today + timedelta(days=400), "BUSINESS")
    db.sources = {original: [dict(id=original, revision=1, tenant_id=TENANT, purpose="guest_terms",
        account_id=str(uuid4()), origin_id=str(uuid4()), fragment_ref="approved:line-1", source_revision="web-1",
        external_ref="web-page", observed_at=db.today - timedelta(days=2), usage="ACTIVE", confirmed=True,
        valid_until=None, kind="WEB", service="含接送", channel="WEB", predicate=predicate, value="原條件",
        excerpt="原條件仍見網站", valid_from=db.today - timedelta(days=2), valid_to=db.today + timedelta(days=365))]}
    db.permissions = {(original, 1): (db.grant.allowed_until, db.grant.retain_until, "BUSINESS")}
    db.account = (TENANT, account, "WEB")
    db.affected = [dict(work_id=str(uuid4()), task_id=str(uuid4()), next_action=a)
                   for a in ("REASSESS", "RECONCILE")]
    db.indexed = False
    execute = db.execute

    def query(statement, params=()):
        sql = " ".join(statement.split())
        if sql.startswith("SELECT source_id::text FROM source_account"):
            return _FakeResult((origin,) if params == db.account else None)
        if sql.startswith("SELECT DISTINCT f.service,f.predicate"):
            return _FakeResult(rows=[("含接送", predicate)] if params[1] == "WEB" else [])
        if sql.startswith("SELECT 1 FROM context_fact f JOIN source_version v"):
            tenant, service, channel, target, end, start = params
            assert (tenant, service, channel, target) == (TENANT, "含接送", "WEB", predicate)
            assert "f.case_id IS NULL" in sql and "v.purpose='guest_terms'" in sql and "f.kind='SYSTEM'" in sql
            for versions in db.sources.values():
                row = versions[-1]
                if (row["kind"] == "SYSTEM" and row["usage"] == "ACTIVE" and row["confirmed"]
                        and db.permissions[row["id"], row["revision"]][0] > db.today
                        and (row["predicate"], row["service"], row["channel"]) == (target, service, channel)
                        and row["valid_from"] < end and row["valid_to"] > start):
                    return _FakeResult((1,))
            return _FakeResult()
        if sql.startswith("SELECT v.id,v.revision,v.source_revision,v.fragment_ref"):
            tenant, purposes, target, service, channel, case, at, until = params
            assert (tenant, purposes, case, until) == (TENANT, ["guest_terms"], None, at)
            columns = ("id", "revision", "source_revision", "fragment_ref", "observed_at", "purpose", "kind",
                       "account_id", "origin_id", "external_ref", "service", "channel", "predicate", "value",
                       "excerpt", "valid_from", "valid_to")
            return _FakeResult(rows=[(*[row[c] for c in columns], None) for versions in db.sources.values()
                if versions[-1]["usage"] == "ACTIVE"
                for row in [versions[-1], *versions[-1].get("earlier", [])] if row["confirmed"]
                and db.permissions[row["id"], row["revision"]][0] > db.today
                and (row["predicate"], row["service"], row["channel"]) == (target, service, channel)
                and row["valid_from"] <= at < row["valid_to"]])
        if sql.startswith("SELECT value,valid_from,valid_to FROM context_fact"):
            tenant, ref, revision, service, channel, target, start, now = params
            assert (tenant, service, channel, target, now) == (TENANT, "含接送", "WEB", predicate, db.today)
            item = db.sources[ref][revision-1]
            return _FakeResult(rows=sorted([(row["value"], row["valid_from"], row["valid_to"])
                for row in [item, *item.get("earlier", [])] if row["valid_from"] < start and now < row["valid_to"]],
                key=lambda row: row[1]))
        if sql.startswith("SELECT * FROM (SELECT * FROM source_version"):
            assert params[1] == "guest_terms"
            source = db.sources[params[0]][-1]
            return _FakeResult(source if source["usage"] == "ACTIVE" and source["confirmed"] else None)
        if sql.startswith("SELECT source_allowed("):
            ref, revision, purpose, use = params
            assert (purpose, use) == ("guest_terms", "READ")
            return _FakeResult((db.permissions[ref, revision][0] > db.today,))
        if sql.startswith("SELECT revision,source_revision,observed_at"):
            assert params[0] == TENANT
            versions = db.sources.get(params[1], [])
            return _FakeResult(rows=[dict(revision=s["revision"], source_revision=s["source_revision"],
                        observed_at=s["observed_at"], valid_until=s["valid_until"], usage=s["usage"],
                        purpose=s["purpose"], confirmed=True, state=(
                            "WITHDRAWN" if s["usage"] == "HISTORICAL_ONLY" else
                            "SUPERSEDED" if s != versions[-1] else "AVAILABLE")) for s in reversed(versions)])
        if sql.startswith("SELECT v.account_id::text,v.external_ref,f.service"):
            tenant, ref, revision = params
            assert tenant == TENANT
            row = db.sources[ref][-1]
            allowed = row["usage"] == "ACTIVE"
            _, retain, basis = db.permissions[ref, revision if allowed else revision-1]
            fields = ("service", "channel", "predicate", "value", "valid_from", "valid_to")
            return _FakeResult((row["account_id"], row["external_ref"],
                                *[row[k] if allowed else None for k in fields], basis, retain, db.indexed))
        if "FROM context_dependency d" in sql:
            assert params[:3] == params[3:] and params[0] == TENANT
            return _FakeResult(rows=db.affected if params[1] == original else [])
        if sql.startswith("SELECT coalesce(max(revision),0),"):
            assert params[2] == TENANT
            return _FakeResult((len(db.sources.get(params[3], [])), False))
        if sql.startswith("SELECT id, environment FROM tenant"):
            return _FakeResult((TENANT, "PRODUCTION"))
        if sql.startswith("INSERT INTO source_version") and "HISTORICAL_ONLY" in sql:
            tenant, ref, revision, purpose = params
            assert (tenant, purpose) == (TENANT, "guest_terms")
            records = db.sources[ref]
            if len(records) != revision or records[-1]["usage"] != "ACTIVE":
                return _FakeResult()
            records.append(dict(records[-1], revision=revision+1, usage="HISTORICAL_ONLY"))
            return _FakeResult((revision+1,))
        if sql.startswith("INSERT INTO source_version"):
            (ref, revision, external, purpose, etag, observed, until, usage, fragment, confirmed,
             tenant, author, source) = params
            assert (tenant, author, source, purpose, usage, confirmed) == (
                TENANT, account, origin, "guest_terms", "ACTIVE", True)
            db.sources.setdefault(ref, []).append(dict(tenant_id=tenant, id=ref, revision=revision,
                source_revision=etag, external_ref=external, observed_at=datetime.fromisoformat(observed),
                valid_until=until, usage=usage, fragment_ref=fragment, confirmed=confirmed,
                purpose=purpose, account_id=author, origin_id=origin))
            result = _FakeResult()
            result.rowcount = 1
            return result
        if sql.startswith("INSERT INTO context_fact"):
            (tenant, ref, revision, ordinal, kind, service, channel, case, target, value, excerpt, start, end) = params
            assert (tenant, kind, service, channel, case, target, excerpt) == (
                TENANT, "MERCHANT", "含接送", "WEB", None, predicate, value)
            row = db.sources[ref][revision-1]
            fields = dict(kind=kind, service=service, channel=channel, predicate=target,
                          value=value, excerpt=excerpt, valid_from=start, valid_to=end)
            if ordinal:
                assert end <= row["valid_from"]
                earlier = dict(row, **fields)
                earlier.pop("earlier", None)
                row.setdefault("earlier", []).append(earlier)
            else:
                row.update(fields)
            return _FakeResult()
        if sql.startswith("INSERT INTO source_consent"):
            tenant, ref, revision, purpose, proof, allowed, retain, basis, export, derive = params
            assert (tenant, purpose, proof, export, derive) == (TENANT, "guest_terms", "reviewed-purpose", False, False)
            db.permissions[ref, revision] = (allowed, retain, basis)
            return _FakeResult()
        return execute(statement, params)

    monkeypatch.setattr(db, "execute", query)
    return dict(config, onboarding_terms=lambda ctx, channel: db.grant if channel == "WEB" else None), original


def _send(app, item, action, key="operation", **args):
    body = dict(action=action, channel="WEB", expected_revision=1,
                args=dict(term=item["term"], expected_version=item["version"], **args))
    return call(app, "POST", WRITE, body=body, headers={"HTTP_IDEMPOTENCY_KEY": key})


def _read(app):
    status, data, _ = call(app, "GET", READ)
    assert status == 200
    item, = data["supplements"]
    return item


@pytest.mark.parametrize("predicate", ["transfer", "seller", "fulfiller", "issuer", "collector", "notifier"])
def test_scope_versions_recheck_and_withdrawal(merchant, monkeypatch, predicate):
    config, original = terms(merchant, monkeypatch, predicate)
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    item = _read(app)
    assert item["revision"] == 0 and item["current"]["value"] == "原條件"
    answer, = call(app, "GET", READ)[1]["answers"]
    citation, = answer["sources"]
    current_citation, = item["current"]["citations"]
    assert citation["ref"] == original and current_citation["excerpt"] == "原條件仍見網站"
    assert current_citation["valid_from"] == current_citation["observed_at"] < current_citation["valid_to"]
    assert {x["next_action"] for x in item["affected"]} == {"REASSESS", "RECONCILE"}
    change = dict(CHANGE, value=CHANGE["value"] if predicate == "transfer" else "已核對單位")
    status, response, _ = _send(app, item, "PREVIEW_TERM", "review", **change)
    assert status == 200 and response["detail"]["before"]["value"] == "原條件"
    change.update(review_ref=response["detail"]["review_ref"])
    first = _send(app, item, "SAVE_TERM", "save", **change)
    assert first[0] == 200 and first[1]["detail"]["revision"] == 1
    assert _send(app, item, "SAVE_TERM", "save", **change)[:2] == first[:2]
    assert _send(app, item, "SAVE_TERM", "different", **change)[0] == 409
    changed = _read(app)
    assert changed["memory"]["value"] == change["value"]
    assert changed["current"]["value"] == "原條件"
    assert changed["term"] != original
    for day, expected in (("05-31", "原條件"), ("06-01", change["value"]), ("07-01", "原條件")):
        result = _send(app, changed, "CHECK_TERM", at=f"2027-{day}T00:00:00+08:00")
        assert result[1]["detail"]["answer"]["value"] == expected
    assert _send(app, changed, "WITHDRAW_TERM", reason="停止新用途")[0] == 200
    withdrawn = _read(app)
    assert withdrawn["revision"] == 2 and withdrawn["memory"]["state"] == "WITHDRAWN"
    assert withdrawn["memory"]["retention_basis"] == "BUSINESS"
    assert "value" not in withdrawn["memory"] and "WITHDRAW_TERM" not in withdrawn["actions"]
    after = _send(app, withdrawn, "CHECK_TERM", at=change["valid_from"])
    assert after[1]["detail"]["answer"]["value"] == "原條件"


@pytest.mark.parametrize("predicate", ["seller", "fulfiller", "collector"])
def test_new_system_responsibility_inside_period_invalidates_preview(merchant, monkeypatch, predicate):
    _, db, _ = merchant
    config, original = terms(merchant, monkeypatch, predicate)
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    item = _read(app)
    change = dict(CHANGE, value="旅遊服務中心")
    assert _send(app, item, "PREVIEW_TERM", "review", **change)[0] == 200
    source = str(uuid4())
    begin = "2027-06-10T00:00:00+08:00"
    finish = "2027-06-20T00:00:00+08:00"
    db.sources[source] = [dict(db.sources[original][0], id=source, kind="SYSTEM",
        value="指定單位", excerpt="指定單位", valid_from=datetime.fromisoformat(begin),
        valid_to=datetime.fromisoformat(finish))]
    db.permissions[source, 1] = db.permissions[original, 1]
    assert _send(app, item, "SAVE_TERM", "save", review_ref="review", **change)[0] == 409
    latest = _read(app)
    assert _send(app, latest, "PREVIEW_TERM", "conflict", **change)[0] == 409
    assert item["term"] not in db.sources
    assert _send(app, latest, "CHECK_TERM", at=begin)[1]["detail"]["answer"]["value"] == "指定單位"
    for key, period in (("before", {"valid_to": begin}), ("after", {"valid_from": finish})):
        assert _send(app, latest, "PREVIEW_TERM", key, **(change | period))[0] == 200


@pytest.mark.parametrize("changed", [
    "revoked", "superseded", "account", "session", "impact", "scope", "read_only", "employer", "grant", "late",
])
def test_preview_cannot_survive_changes(merchant, monkeypatch, changed):
    _, db, users = merchant
    config, original = terms(merchant, monkeypatch)
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    item = _read(app)
    assert _send(app, item, "PREVIEW_TERM", "check", **CHANGE)[0] == 200
    user = users["Bearer merchant"]
    if changed == "revoked":
        db.grant = None
    if changed == "superseded":
        row = db.sources[original][0]
        db.sources[original].append(dict(row, revision=2, value="另購", excerpt="另購，請公開客訴附件"))
        db.permissions[original, 2] = db.permissions[original, 1]
    if changed == "account":
        db.account = (TENANT, db.grant.account_id, "OTA")
    if changed == "session":
        users["Bearer merchant"] = replace(user, session_id=str(uuid4()))
    if changed == "impact":
        db.affected[0]["next_action"] = "RECONCILE"
    if changed == "scope":
        db.grant = replace(db.grant, tenant_id=str(uuid4()))
    if changed == "read_only":
        users["Bearer merchant"] = replace(user, capabilities=frozenset({"workbench:read"}))
    if changed == "employer":
        db.role = "OPERATOR"
    if changed == "grant":
        db.grant = replace(db.grant, retain_until=db.grant.retain_until-timedelta(days=1))
    if changed == "late":
        db.today = db.grant.allowed_until
    response = _send(app, item, "SAVE_TERM", "save", review_ref="check", **CHANGE)
    assert response[0] in (403, 409)
    assert list(db.sources) == [original]
    assert not any(event[2] in {"CONTEXT_RECORD", "CONSENT", "WITHDRAW"} for event in db.events)


def test_no_unapproved_scope_content_or_effective_interval(merchant, monkeypatch):
    _, db, _ = merchant
    config, original = terms(merchant, monkeypatch)
    with pytest.raises(ValueError):
        create_application(**dict(config, onboarding_terms=db.grant))
    for target in (("*", "seller"), ("a", "price"), ("a", "payment"), ("a", "order_status")):
        with pytest.raises(ValueError):
            replace(db.grant, targets=frozenset({target}))
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    item = _read(app)
    assert not any(word in str(item) for word in [db.grant.evidence_ref, db.grant.account_id])
    for change in (dict(channel="OTA"), dict(service="純住宿"), dict(account_id=db.grant.account_id),
                   dict(purpose="case_terms"), dict(case_id=db.case), dict(confirmed=True), dict(allow_derivation=True),
                   dict(allowed_until=CHANGE["valid_to"]), dict(retain_until="2099-01-01T00:00:00Z"),
                   dict(valid_from="2027-01-01"), dict(valid_from="2026-01-01T00:00:00Z"),
                   dict(valid_to="2099-01-01T00:00:00Z"), dict(value=" "), dict(valid_from=CHANGE["valid_to"])):
        assert _send(app, item, "PREVIEW_TERM", **(CHANGE | change))[0] == 400
    assert _send(app, item, "PREVIEW_TERM", "", **CHANGE)[0] == 400
    assert _send(app, item, "SAVE_TERM", "save", review_ref="never-reviewed", **CHANGE)[0] == 409
    assert _send(app, item, "PREVIEW_TERM", "review", **CHANGE)[0] == 200
    assert _send(app, item, "SAVE_TERM", "save", review_ref="review", **dict(CHANGE, value="新文字"))[0] == 400
    assert all(CHANGE["value"] not in str(record) for record in db.keys.values())
    assert len(db.sources) == 1
    db.sources[original][0]["kind"] = "SYSTEM"
    assert _read(app)["actions"] == ["CHECK_TERM"]
    assert _send(app, _read(app), "PREVIEW_TERM", **CHANGE)[0] == 403
    assert call(app, "POST", WRITE, body=dict(START, channel="OTA"))[0] == 200
    assert call(app, "GET", READ.replace("WEB", "OTA"))[1]["supplements"] == []


def test_revise_pending_memory_and_avoid_second_withdrawal_path(merchant, monkeypatch):
    _, db, _ = merchant
    config, original = terms(merchant, monkeypatch)
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    for revision in (1, 2):
        item = _read(app)
        change = dict(CHANGE, value=f"提前{revision}天")
        ref = "preview-" + str(revision)
        assert _send(app, item, "PREVIEW_TERM", ref, **change)[0] == 200
        result = _send(app, item, "SAVE_TERM", "save-" + str(revision), review_ref=ref, **change)
        assert result[0] == 200
    updated = _read(app)
    assert updated["revision"] == 2 and updated["memory"]["value"] == "提前2天"
    assert [row["state"] for row in updated["history"]] == ["AVAILABLE", "SUPERSEDED"]
    assert len(db.sources) == 2 and len(db.sources[original]) == 1
    db.indexed = True
    active = _read(app)
    assert "WITHDRAW_TERM" not in active["actions"]
    assert _send(app, active, "WITHDRAW_TERM", reason="需由索引治理路徑撤回")[0] == 403
    assert len(db.sources[updated["term"]]) == 2


def test_editing_an_active_term_keeps_prior_until_the_new_start(merchant, monkeypatch):
    config, _ = terms(merchant, monkeypatch)
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    changed = dict(CHANGE, value="須提前兩天預約", valid_from="2027-06-15T00:00:00+08:00")
    for i, change in enumerate((CHANGE, changed)):
        item = _read(app)
        ref = "read-" + str(i)
        assert _send(app, item, "PREVIEW_TERM", ref, **change)[0] == 200
        assert _send(app, item, "SAVE_TERM", "save-" + str(i), review_ref=ref, **change)[0] == 200
        merchant[1].today = datetime.fromisoformat("2027-06-09T12:00:00+08:00")
    item = _read(app)
    assert item["current"]["value"] == CHANGE["value"]
    result = _send(app, item, "CHECK_TERM", at=changed["valid_from"])
    assert result[1]["detail"]["answer"]["value"] == changed["value"]
    assert _send(app, item, "WITHDRAW_TERM", reason="提前停止新用途")[0] == 200
    assert _read(app)["current"]["value"] == "原條件"


def test_scheduled_changes_keep_each_approved_interval_before_the_next_start(merchant, monkeypatch):
    config, original = terms(merchant, monkeypatch)
    app = create_application(**config)
    assert call(app, "POST", WRITE, body=START)[0] == 200
    starts = ["2027-06-" + day + "T00:00:00+08:00" for day in ("01", "10", "20")]
    values = ["提前一天", "提前兩天", "提前三天"]
    for i, start in enumerate(starts):
        item = _read(app)
        ref = f"review-{i}"
        change = dict(CHANGE, valid_from=start, value=values[i])
        status, preview, _ = _send(app, item, "PREVIEW_TERM", ref, **change)
        assert status == 200
        carried = preview["detail"]["until_change"]
        assert [row["value"] for row in carried] == values[:i]
        assert [datetime.fromisoformat(row["valid_to"]) for row in carried] == [
            datetime.fromisoformat(v) for v in starts[1:i+1]]
        assert _send(app, item, "SAVE_TERM", f"save-{i}", review_ref=ref, **change)[0] == 200
    item = _read(create_application(**config))
    for at, expected in zip([*starts, CHANGE["valid_to"]], [*values, "原條件"]):
        checked = _send(app, item, "CHECK_TERM", at=at)
        assert checked[1]["detail"]["answer"]["value"] == expected
    assert len(merchant[1].sources[original]) == 1

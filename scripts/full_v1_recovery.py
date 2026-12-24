"""隔離 PostgreSQL 備份還原與程序重啟查核順序演練（FV1-RECOVERY-DEV-2）。

本腳本只允許在本機 127.0.0.1 兩個已標記的隔離合成空庫執行實際 pg_dump / pg_restore、
遷移、雙租戶合成操作、程序重啟後對 UNKNOWN 先唯讀查核，以及兩次重播反例。
供應商外部通道一律為合成模擬（非真實外部 API），報告清楚區分資料庫實測與供應商模擬。
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import multiprocessing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from uuid import NAMESPACE_DNS, uuid4, uuid5

ROOT = Path(__file__).resolve().parents[1]
SOURCE_MARKER = "FV1-RECOVERY-DEV-2 disposable source"
TARGET_MARKER = "FV1-RECOVERY-DEV-2 disposable target"
SOURCE_DB_RE = re.compile(r"fv1_rec_src_[0-9a-f]{16}")
TARGET_DB_RE = re.compile(r"fv1_rec_dst_[0-9a-f]{16}")
PORT_RE = re.compile(r"[0-9]{1,5}")
REHEARSAL_LOCK_KEY = 41922

SESSION_ID = "fv1-recovery-session-01"
REFUND_CONNECTOR_ACCOUNT_ID = str(uuid5(NAMESPACE_DNS, "fv1-recovery-refund-connector"))
REHEARSAL_ACTOR = str(uuid5(NAMESPACE_DNS, "fv1-recovery-operator"))
PRODUCT_ID = "fv1-recovery-experience"
BOOKING_SOURCE_ACCOUNT = str(uuid5(NAMESPACE_DNS, "fv1-recovery-inventory-account"))
BILLING_CONTRACT_ID = "fv1-recovery-rehearsal-contract"
BILLING_CURRENCY_SCALE_REF = "iso4217-minor-unit-2"
CONVERSATION_PRODUCER = "fv1-recovery-text-adapter"
CONVERSATION_ACCOUNT_ID = str(uuid5(NAMESPACE_DNS, "fv1-recovery-conversation-account"))
CONVERSATION_SOURCE_EVENT_ID = "rehearsal:conversation:shared-source"
CONVERSATION_SOURCE_EVENT_ID_2 = "rehearsal:conversation:shared-source-2"

T0 = "2026-12-01T00:00:00+00:00"
T_APPROVE = "2026-12-01T00:05:00+00:00"
T_DISPATCH = "2026-12-01T00:10:00+00:00"
T_DISPATCH_LEASE = "2026-12-01T00:10:30+00:00"
T_RECONCILE_DUE = "2026-12-01T00:11:00+00:00"
T_RESTART = "2026-12-01T00:12:00+00:00"
T_RESTART_LEASE = "2026-12-01T00:12:30+00:00"
T_NEXT_PENDING = "2026-12-01T00:15:00+00:00"
T_REPLAY_1 = "2026-12-01T00:13:00+00:00"
T_REPLAY_2 = "2026-12-01T00:14:00+00:00"
T_EXPIRES = "2026-12-01T02:00:00+00:00"
T_DEADLINE = "2026-12-02T00:00:00+00:00"

TENANT_SCOPED_TABLES = (
    "case_record",
    "work",
    "work_context",
    "work_event",
    "decision_request",
    "approval_record",
    "customer_consent",
    "execution_authorization",
    "authorization_use",
    "quote_snapshot",
    "order_record",
    "payment",
    "refund",
    "service_version",
    "channel_publication_access",
    "channel_publication",
    "execution_task",
    "execution_attempt",
    "execution_attempt_observation",
    "completion_evidence",
    "escalation",
    "billing_contract_version",
    "business_fee_charge",
    "source_account",
    "conversation_thread",
    "channel_conversation",
    "channel_session",
    "conversation_event",
    "inbox_event",
)


class StartupError(Exception):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise StartupError(message)


def configuration(env: dict[str, str]) -> dict[str, dict[str, str]]:
    require(env.get("FV1_PROVIDER_MODE", "offline") == "offline", "只允許 offline")
    require(env.get("FV1_RECOVERY_ISOLATED_CONFIRMED") == "yes", "未確認隔離演練環境（需 FV1_RECOVERY_ISOLATED_CONFIRMED=yes）")
    require(
        not any(k.startswith("PG") or k.endswith("DATABASE_URL") for k in env),
        "請移除 PG* 和共用 *DATABASE_URL 設定",
    )
    source_db = env.get("FV1_RECOVERY_SOURCE_DB", "")
    target_db = env.get("FV1_RECOVERY_TARGET_DB", "")
    require(not (source_db and source_db == target_db), "備份來源與還原目標資料庫不可相同")
    require(bool(SOURCE_DB_RE.fullmatch(source_db)), "缺少或無效的 FV1_RECOVERY_SOURCE_DB")
    require(bool(TARGET_DB_RE.fullmatch(target_db)), "缺少或無效的 FV1_RECOVERY_TARGET_DB")
    require(source_db != target_db, "備份來源與還原目標資料庫不可相同")

    port = env.get("FV1_RECOVERY_PORT", "5432")
    require(bool(PORT_RE.fullmatch(port)) and 0 < int(port) <= 65535, "FV1_RECOVERY_PORT 無效")

    admin_pw = env.get("FV1_RECOVERY_ADMIN_PASSWORD")
    app_pw = env.get("FV1_RECOVERY_APP_PASSWORD")
    require(bool(admin_pw and app_pw and admin_pw != app_pw), "需要不同的管理與應用測試密碼")

    common = dict(
        host="127.0.0.1",
        hostaddr="127.0.0.1",
        port=port,
        connect_timeout="5",
        sslmode="disable",
        gssencmode="disable",
    )
    app_user = f"{source_db}_app"
    app = dict(common, user=app_user, password=app_pw, options=f"-c app.actor_id={REHEARSAL_ACTOR}")
    return {
        "source_admin": dict(common, dbname=source_db, user="postgres", password=admin_pw),
        "source_app": dict(app, dbname=source_db),
        "target_admin": dict(common, dbname=target_db, user="postgres", password=admin_pw),
        "target_app": dict(app, dbname=target_db),
    }


def offline(event: str, args: Any) -> None:
    # libpq 使用固定的 127.0.0.1 連線參數，Python 端不允許任何 DNS 或 socket 外連。
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise StartupError("已封鎖外連")


def find_pg_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"), reverse=True):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise StartupError(f"缺少 {name} 工具（需 PostgreSQL 用戶端工具）")


def pg_subprocess_env(password: str) -> dict[str, str]:
    env = {"LANG": "C.UTF-8", "PGPASSWORD": password, "PGHOSTADDR": "127.0.0.1",
           "PGSSLMODE": "disable", "PGGSSENCMODE": "disable", "PGCONNECT_TIMEOUT": "5"}
    if "PATH" in os.environ:
        env["PATH"] = os.environ["PATH"]
    return env


def _sanitize_stderr(stderr: str, secrets_to_scrub: tuple[str, ...] = ()) -> str:
    cleaned = stderr
    for secret in secrets_to_scrub:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    collapsed = " ".join(cleaned.split())
    return collapsed[:300]


class ProviderCallRecorder:
    """記錄合成供應商的每次外部讀寫呼叫，用於驗證重啟先查核且無重複寫入。"""

    def __init__(self) -> None:
        self.phase = "pre_backup"
        self.calls: list[dict[str, Any]] = []

    def record(self, *, domain: str, kind: str, capability: str, tenant_id: str, business_key: str) -> None:
        self.calls.append({
            "seq": len(self.calls) + 1,
            "phase": self.phase,
            "domain": domain,
            "kind": kind,
            "capability": capability,
            "tenant_id": tenant_id,
            "business_key": business_key,
        })

    def count(
        self,
        *,
        phase: str | None = None,
        domain: str | None = None,
        kind: str | None = None,
        business_key: str | None = None,
    ) -> int:
        return sum(
            1 for entry in self.calls
            if (phase is None or entry["phase"] == phase)
            and (domain is None or entry["domain"] == domain)
            and (kind is None or entry["kind"] == kind)
            and (business_key is None or entry["business_key"] == business_key)
        )


def _make_recording_booking_mock(recorder: ProviderCallRecorder, tenant_id: str):
    from connectors.mocks.account import MockAccount
    from connectors.mocks.experience_reservation import ExperienceReservationMock

    class RecordingBookingMock(ExperienceReservationMock):
        def create_booking(self, tenant_id: str, business_key: str, session_id: str, party_size: int, now: str):
            recorder.record(
                domain="booking", kind="WRITE", capability="booking.create",
                tenant_id=tenant_id, business_key=business_key,
            )
            return super().create_booking(tenant_id, business_key, session_id, party_size, now)

        def lookup_booking(self, tenant_id: str, business_key: str):
            recorder.record(
                domain="booking", kind="READ", capability="booking.lookup",
                tenant_id=tenant_id, business_key=business_key,
            )
            return super().lookup_booking(tenant_id, business_key)

    return RecordingBookingMock({SESSION_ID: 10}, account=MockAccount(tenant_id, BOOKING_SOURCE_ACCOUNT, T0))


def _booking_catalog(tenant_id: str, booking_mock: Any):
    """交易外讀取合成來源，保留首次派送前的報價證據供跨程序核對。"""
    from connectors.mocks.account import MockAccount
    from connectors.mocks.services import Offer, SupplierMock
    from services.fulfillment.quote_availability import Product, QuoteCatalog, Source, read_inventory, read_offer

    price = Source(str(uuid5(NAMESPACE_DNS, "fv1-recovery-price")),
                   str(uuid5(NAMESPACE_DNS, "fv1-recovery-price-account")), "rate-" + PRODUCT_ID)
    inventory = Source(str(uuid5(NAMESPACE_DNS, "fv1-recovery-inventory")), BOOKING_SOURCE_ACCOUNT, SESSION_ID)
    product = Product("experience", price, inventory, "TWD", "iso4217-minor-unit-2", {"shared": []})
    supplier = SupplierMock(MockAccount(tenant_id, price.account_id, T0), {
        price.external_ref: Offer(1000, product.currency, "v1", T_EXPIRES),
    })
    catalog = QuoteCatalog()
    catalog.products[tenant_id, PRODUCT_ID] = product
    catalog.readings[tenant_id, PRODUCT_ID, "PRICE"] = read_offer(supplier, tenant_id, price, T0)
    catalog.readings[tenant_id, PRODUCT_ID, "INVENTORY"] = read_inventory(
        booking_mock, tenant_id, product, T0, T_EXPIRES,
    )
    return catalog


class SyntheticBookingAuthority:
    """只供隔離演練與 DB 測試，替代外部身分及旅客確認服務。"""

    def __init__(self, conn, tenant, accepted, evidence_ref, *, one_off=False):
        from db.repository import approval_repository
        from services.authorization.repository import PostgresAuthorizationRepository, ref
        from services.authorization.service import AuthorizationService
        from services.fulfillment.service import _booking_snapshot

        decision = approval_repository.get_decision_request(
            conn, tenant_id=tenant, decision_id=accepted["decision_id"],
        )
        display = decision["display_payload"]
        p = self.payload = _booking_snapshot(display, accepted["decision_id"])
        self.employee = {"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())}
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        self.evidence = dict(
            tenant_id=tenant, case_id=ref(tenant, p["case_id"]), subject=p["subject"],
            target_type=p["target_type"], target_id=p["quote_id"], target_revision=p["target_revision"],
            target_hash=display["confirmation_target_hash"], purpose=p["purpose"],
            confirmation_nonce_id=str(uuid4()), evidence_ref=evidence_ref, issued_at=now,
            expires_at=p["expires_at"], method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT",
        )
        auth = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=self))
        consent = auth.record_customer_consent(tenant_id=tenant, evidence_ref=evidence_ref)
        p["required_consent_refs"] = [ref(tenant, consent["id"])]
        basis = p if one_off else dict(
            p, max_uses=1, principal_kind="CUSTOMER", root_business_key="policy:" + str(uuid4()),
            required_consent_refs=[],
        )
        decision, nonce = auth.create_decision(
            tenant_id=tenant, work_id=p["work_id"],
            decision_type="BOOKING_APPROVAL" if one_off else "AUTHORITY_GRANT",
            options=[dict(option_id="approve", description="同意演練訂位")], display_payload=basis,
            target_revision=1, expires_at=p["expires_at"], requested_role="EMPLOYEE", created_at=now,
        )
        self.decision_id = decision["id"]
        self.merchant_approval = auth.approve_decision(
            tenant_id=tenant, decision_id=self.decision_id, expected_revision=1, selected_option_id="approve",
            nonce_id=nonce, approved_by=self.employee, verified_actor_ref="synthetic-merchant",
            scope_manifest=p["manifest_items"], approved_at=now, idempotency_key=str(uuid4()),
        )

    def permits(self, tenant, actor, action, verified_ref, resource_id):
        if tenant != self.payload["tenant_id"]:
            return False
        if action == "execute":
            return actor == self.payload["subject"] and resource_id == self.payload["work_id"]["id"]
        return (action in ("approve_decision", "retain_approval") and actor == self.employee
                and verified_ref == "synthetic-merchant" and resource_id == self.decision_id)

    def current(self, tenant, work_id, root):
        p = self.payload
        if (tenant, work_id, root) == (p["tenant_id"], p["work_id"]["id"], p["root_business_key"]):
            return p

    def confirmation(self, tenant, evidence_ref):
        if (tenant, evidence_ref) == (self.evidence["tenant_id"], self.evidence["evidence_ref"]):
            return self.evidence


def synthetic_booking_expiry(catalog):
    """合成報價須涵蓋共用授權命令使用的資料庫時鐘。"""
    from dataclasses import replace

    expiry = (max(datetime.now(timezone.utc), datetime.fromisoformat(T0)) + timedelta(days=1)).isoformat()
    for key, reading in catalog.readings.items():
        catalog.readings[key] = replace(reading, expires_at=expiry)
    return expiry


def _accept_booking(fulfillment, conn, tenant_id: str, case_id: str, *, expected_demand_revision: int,
                    expiry=T_EXPIRES):
    return fulfillment.accept_order(
        conn, tenant_id=tenant_id, case_id=case_id, product_id=PRODUCT_ID, party_size=2,
        principal={"actor_kind": "CUSTOMER", "actor_id": str(uuid4())},
        decision_expires_at=expiry, now=T0, expected_demand_revision=expected_demand_revision,
    )


def _make_recording_ota_mock(recorder: ProviderCallRecorder):
    from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock

    class RecordingOtaMock(OtaDelayedPublicationMock):
        def submit_publication(
            self, tenant_id: str, business_key: str, channel: str, service_version: str, now: str,
            simulate_response_lost: bool = False,
        ):
            recorder.record(
                domain="publication", kind="WRITE", capability="publication.update",
                tenant_id=tenant_id, business_key=business_key,
            )
            return super().submit_publication(
                tenant_id, business_key, channel, service_version, now,
                simulate_response_lost=simulate_response_lost,
            )

        def reconcile(self, tenant_id: str, business_key: str, reconciliation_token: str, now: str):
            recorder.record(
                domain="publication", kind="READ", capability="publication.read",
                tenant_id=tenant_id, business_key=business_key,
            )
            return super().reconcile(tenant_id, business_key, reconciliation_token, now)

    return RecordingOtaMock()


class SyntheticRefundCollectorMock:
    """合成原收款管道退款模擬，供演練送出與唯讀查核（非真實金流）。"""

    def __init__(self, recorder: ProviderCallRecorder) -> None:
        self._recorder = recorder
        self._records: dict[tuple[str, str], dict[str, Any]] = {}
        self.write_count = 0

    def submit_refund(
        self, tenant_id: str, business_key: str, *, amount_minor_units: int, currency: str,
        final_state: str, provider_refund_id: str | None, source_revision: str | None, now: str,
    ) -> dict[str, Any]:
        self._recorder.record(
            domain="refund", kind="WRITE", capability="refund.submit",
            tenant_id=tenant_id, business_key=business_key,
        )
        key = (tenant_id, business_key)
        if key in self._records:
            raise AssertionError(f"重複送出退款至合成管道: {business_key}")
        self.write_count += 1
        record = {
            "status": final_state,
            "amount_minor_units": amount_minor_units,
            "currency": currency,
            "provider_refund_id": provider_refund_id,
            "source_revision": source_revision,
            "observed_at": now,
        }
        self._records[key] = record
        return dict(record)

    def lookup_refund(self, tenant_id: str, business_key: str) -> dict[str, Any]:
        self._recorder.record(
            domain="refund", kind="READ", capability="refund.lookup",
            tenant_id=tenant_id, business_key=business_key,
        )
        key = (tenant_id, business_key)
        if key not in self._records:
            raise KeyError(business_key)
        return dict(self._records[key])


class SyntheticNotificationMock:
    """合成通知通道模擬，供演練送出與唯讀查核（非真實簡訊／訊息通道）。"""

    def __init__(self, recorder: ProviderCallRecorder) -> None:
        self._recorder = recorder
        self._records: dict[tuple[str, str], dict[str, Any]] = {}
        self.write_count = 0

    def send(self, tenant_id: str, business_key: str, *, order_id: str, channel: str, now: str) -> dict[str, Any]:
        self._recorder.record(
            domain="notification", kind="WRITE", capability="notification.send",
            tenant_id=tenant_id, business_key=business_key,
        )
        key = (tenant_id, business_key)
        if key in self._records:
            raise AssertionError(f"重複送出通知至合成通道: {business_key}")
        self.write_count += 1
        ext_ref = f"mock-notif-{hashlib.sha256(f'{tenant_id}:{business_key}'.encode()).hexdigest()[:16]}"
        record = {
            "status": "DELIVERED",
            "order_id": order_id,
            "channel": channel,
            "external_ref": ext_ref,
            "evidence_ref": f"mock-sms:delivery:{ext_ref}",
            "observed_at": now,
        }
        self._records[key] = record
        return dict(record)

    def lookup_delivery(self, tenant_id: str, business_key: str) -> dict[str, Any]:
        self._recorder.record(
            domain="notification", kind="READ", capability="notification.lookup",
            tenant_id=tenant_id, business_key=business_key,
        )
        key = (tenant_id, business_key)
        if key not in self._records:
            raise KeyError(business_key)
        return dict(self._records[key])


@dataclass
class StepEntry:
    step: str
    layer: str
    status: str
    elapsed_ms: float
    detail: dict[str, Any]


STEP_NAMES = (
    "validate_isolation", "migrate_source", "seed_synthetic_operations", "snapshot_source",
    "pg_dump_backup", "pg_restore_target", "verify_restore_counts_and_keys",
    "verify_rls_and_affected_operations", "verify_billing_restore_and_replay",
    "verify_conversation_projection_restore_and_replay",
    "restart_reconcile_first_check", "restart_replay_1", "restart_replay_2",
    "verify_invariants_and_tenant_b",
)


class StepRecorder:
    def __init__(self) -> None:
        self.entries: list[StepEntry] = []

    def run(self, step: str, layer: str, fn) -> Any:
        started = time.perf_counter()
        try:
            result = fn()
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            self.entries.append(StepEntry(step, layer, "failed", elapsed_ms, {"error": type(exc).__name__}))
            for pending in STEP_NAMES[len(self.entries):]:
                self.entries.append(StepEntry(pending, "skipped", "skipped", 0.0, {}))
            # 失敗時只輸出步驟統計，不輸出連線參數或底層例外內容。
            print(json.dumps({"steps": self.as_dicts(), "summary": self.summary()}), file=sys.stderr)
            raise
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        detail = result if isinstance(result, dict) else {}
        self.entries.append(StepEntry(step, layer, "passed", elapsed_ms, detail))
        return result

    def summary(self) -> dict[str, Any]:
        counts = {"passed": 0, "failed": 0, "skipped": 0}
        total_ms = 0.0
        for entry in self.entries:
            counts[entry.status] = counts.get(entry.status, 0) + 1
            total_ms += entry.elapsed_ms
        return {**counts, "total_steps": len(self.entries), "total_elapsed_ms": round(total_ms, 3)}

    def as_dicts(self) -> list[dict[str, Any]]:
        return [
            {
                "step": e.step,
                "layer": e.layer,
                "status": e.status,
                "elapsed_ms": e.elapsed_ms,
                "detail": e.detail,
            }
            for e in self.entries
        ]


def _check_empty_and_marker(conn: Any, expected_db: str, expected_marker: str, missing_msg: str, nonempty_msg: str) -> int:
    row = conn.execute(
        """SELECT oid, current_database(), shobj_description(oid, 'pg_database')
           FROM pg_database WHERE datname = current_database()"""
    ).fetchone()
    require(row is not None and row[1] == expected_db and row[2] == expected_marker, missing_msg)
    has_objects = conn.execute(
        """SELECT EXISTS (
               SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
           )"""
    ).fetchone()[0]
    require(not has_objects, nonempty_msg)
    return int(row[0])


def _verify_app_role_posture(conn_params: dict[str, str]) -> None:
    import psycopg

    with psycopg.connect(**conn_params) as login:
        ok = login.execute(
            """SELECT NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)
                      AND pg_has_role('app_role', 'MEMBER')
                      AND NOT EXISTS (
                          SELECT FROM pg_roles
                          WHERE rolname = 'app_role' AND (rolsuper OR rolbypassrls OR rolcanlogin)
                      )
               FROM pg_roles WHERE rolname = session_user"""
        ).fetchone()
        require(ok == (True,), "需要非管理員 app_role 成員")


def _snapshot_tenant_db(app_params: dict[str, str], tenants: dict[str, str]) -> dict[str, Any]:
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from db.repository import db

    dsn = make_conninfo(**app_params)
    counts: dict[str, dict[str, int]] = {}
    keys: dict[str, dict[str, list[Any]]] = {}
    with db.connect(dsn) as conn:
        conn.read_only = True
        for label, tenant_id in tenants.items():
            with db.tenant_transaction(conn, tenant_id):
                require(conn.execute("SELECT current_user").fetchone() == ("app_role",), "必須以 app_role 讀取快照")
                tenant_counts = {
                    "tenant": int(conn.execute("SELECT count(*) FROM tenant WHERE id = %s", (tenant_id,)).fetchone()[0])
                }
                for table in TENANT_SCOPED_TABLES:
                    row = conn.execute(
                        sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(sql.Identifier(table)),
                        (tenant_id,),
                    ).fetchone()
                    tenant_counts[table] = int(row[0])
                counts[label] = tenant_counts
                keys[label] = {
                    "execution_task": [
                        [str(r[0]), r[1], r[2], r[3], int(r[4]), r[5]]
                        for r in conn.execute(
                            """SELECT id, operation, business_key, status, revision, request_hash
                               FROM execution_task WHERE tenant_id = %s
                               ORDER BY operation, business_key""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "refund": [
                        [str(r[0]), r[1], r[2], r[3], int(r[4]), r[5]]
                        for r in conn.execute(
                            """SELECT id, operation, business_key, state, amount_minor_units, provider_refund_id
                               FROM refund WHERE tenant_id = %s ORDER BY business_key""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "channel_publication": [
                        [str(r[0]), r[1], r[2], r[3], r[4], int(r[5]), r[6], r[7]]
                        for r in conn.execute(
                            """SELECT id, channel, connector_account_id, business_key, status,
                                      desired_version, observed_version, reconciliation_token
                               FROM channel_publication WHERE tenant_id = %s ORDER BY business_key""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "payment": [
                        [str(r[0]), int(r[1]), int(r[2]), int(r[3])]
                        for r in conn.execute(
                            """SELECT id, captured_amount_minor_units, refunded_amount_minor_units,
                                      reserved_amount_minor_units
                               FROM payment WHERE tenant_id = %s ORDER BY id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "business_fee_charge": [
                        [str(r[0]), str(r[1]), r[2], int(r[3]), r[4], r[5]]
                        for r in conn.execute(
                            """SELECT id, contract_version_id, business_key, amount_minor_units,
                                      currency, currency_scale_ref
                               FROM business_fee_charge WHERE tenant_id = %s ORDER BY business_key""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    # 僅計數不足以查出同一房間／連線 id 下 external_ref、provider_ref 等實際
                    # 綁定欄位被改值；在此記下完整欄位，供租戶 B 不變條件逐欄位核對。
                    "channel_conversation": [
                        [str(r[0]), str(r[1]), str(r[2]), r[3], r[4]]
                        for r in conn.execute(
                            """SELECT id, thread_id, account_id, channel, external_ref
                               FROM channel_conversation WHERE tenant_id = %s ORDER BY id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "channel_session": [
                        [str(r[0]), str(r[1]), str(r[2]), str(r[3]), r[4], r[5], r[6]]
                        for r in conn.execute(
                            """SELECT id, thread_id, conversation_id, account_id, channel, provider_ref, status
                               FROM channel_session WHERE tenant_id = %s ORDER BY id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "conversation_event": [
                        [str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]), int(r[5]), int(r[6]),
                         str(r[7]) if r[7] else None, r[8], r[9]]
                        for r in conn.execute(
                            """SELECT id, thread_id, conversation_id, account_id, session_id, sequence,
                                      channel_sequence, inbox_id, event_type, envelope->>'content_hash'
                               FROM conversation_event WHERE tenant_id = %s ORDER BY thread_id, sequence""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "inbox_event": [
                        [str(r[0]), str(r[1]) if r[1] else None, r[2], r[3], r[4], r[5], r[6]]
                        for r in conn.execute(
                            """SELECT id, connector_account_id, environment, producer, source_event_id,
                                      raw_hash, processing_status
                               FROM inbox_event WHERE tenant_id = %s ORDER BY id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                }
    return {"counts": counts, "keys": keys}


def _create_order_chain(
    conn: Any,
    *,
    tenant_id: str,
    case_id: str,
    work_id: str,
    captured_amount: int,
    currency: str = "TWD",
) -> dict[str, str]:
    from connectors.idempotency import request_hash
    from db.repository import case_repository, fulfillment_repository, work_repository

    case_repository.create_case(
        conn, tenant_id=tenant_id, case_id=case_id, case_type="AFTERCARE", demand_revision=1,
        current_owner={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())},
        next_step={"summary": "synthetic recovery rehearsal"},
    )
    work_repository.create_work(
        conn, tenant_id=tenant_id, work_id=work_id, case_id=case_id, work_type="AFTERCARE",
        objective="合成售後退款演練", completion_contract_version="refund-v1",
        completion_conditions=[{"condition_id": "refund_settled", "satisfied": False}],
        principal={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())}, status="RUNNING",
    )
    quote_id, order_id, payment_id = str(uuid4()), str(uuid4()), str(uuid4())
    quote_content = {"kind": "synthetic-rehearsal", "captured_amount": captured_amount, "currency": currency}
    fulfillment_repository.create_quote_snapshot(
        conn, tenant_id=tenant_id, quote_id=quote_id, case_id=case_id,
        content=quote_content, content_hash=request_hash(quote_content),
        total_amount_minor_units=str(captured_amount), total_currency=currency,
        total_currency_scale_ref="iso4217-minor-unit-2",
    )
    fulfillment_repository.create_order(
        conn, tenant_id=tenant_id, order_id=order_id, case_id=case_id, quote_id=quote_id,
        total_amount_minor_units=str(captured_amount), total_currency=currency,
        total_currency_scale_ref="iso4217-minor-unit-2",
    )
    conn.execute(
        """INSERT INTO payment
               (tenant_id, id, order_id, collector_account, environment, currency,
                currency_scale_ref, captured_amount_minor_units)
           VALUES (%s, %s, %s, 'mock-collector', 'MOCK', %s, 'iso4217-minor-unit-2', %s)""",
        (tenant_id, payment_id, order_id, currency, captured_amount),
    )
    return {"quote_id": quote_id, "order_id": order_id, "payment_id": payment_id}


def _create_publication_approval(
    conn: Any, *, tenant_id: str, work_id: str, service_id: str, version: int, content: dict[str, Any],
    targets: list[tuple[str, str]], approved_at: str = T_APPROVE, expires_at: str = T_EXPIRES,
) -> str:
    from db.repository import approval_repository
    from services.authorization import canonical_json

    decision_id, approval_id = str(uuid4()), str(uuid4())
    payload = {"purpose": "publish service", "service_id": service_id, "version": version, "content": content}
    payload_hash = canonical_json.payload_hash(payload)
    approval_repository.create_decision_request(
        conn, tenant_id=tenant_id, decision_id=decision_id, revision=1, work_id=work_id,
        decision_type="SERVICE_VERSION_APPROVAL", options=[{"option_id": "approve"}],
        payload_hash=payload_hash, target_revision=version, expires_at=expires_at,
        requested_role="MERCHANT_ADMIN", display_payload=payload,
    )
    approval_repository.approve_decision(
        conn, tenant_id=tenant_id, decision_id=decision_id, reviewed_revision=1,
        selected_option_id="approve", approval_id=approval_id,
        approved_by={"actor_kind": "HUMAN_MERCHANT", "actor_id": REHEARSAL_ACTOR},
        verified_actor_ref="rehearsal-merchant", approved_payload=payload,
        payload_hash=payload_hash,
        scope_manifest=[
            {
                "item_id": f"publish-{channel}-{account}",
                "operation": "publication.update",
                "resource_ref": {"tenant_id": tenant_id, "id": service_id},
                "resource_revision": version,
                "channel": channel,
                "account": account,
            }
            for channel, account in targets
        ],
        approved_at=approved_at, expires_at=expires_at,
    )
    return approval_id


def _prepare_publication_draft(ctx, case_id, work_id, service_id, targets):
    """發布守衛以資料庫時鐘重新驗證同意與版本，與訂位的固定時鐘分開。"""
    from db.repository import publication_repository
    from db.seeds.full_v1 import source
    from services.data_governance.access import consent
    from services.insights import InsightService
    from services.publication.service import PublicationService
    from services.source_context import service as sources
    from services.source_context.model import Fact

    conn = ctx.conn
    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    until = now + timedelta(hours=1)
    account_id, source_id, key = str(uuid4()), str(uuid4()), str(uuid4())
    conn.execute("INSERT INTO source_account (tenant_id,id,source_id,channel) VALUES (%s,%s,%s,'OTA')",
                 (ctx.tenant, account_id, source_id))
    ref = source({"store": ctx.tenant, "account": account_id, "source": source_id})
    ref.update(purpose="guest_terms", external_ref=key, source_revision="1", observed_at=now.isoformat())
    title = "合歡山日出團"
    sources.record(ctx, ref, source_id=key, expected_revision=0, fragment_ref="brief:1",
                   confirmed=True, kind="MERCHANT", facts=[
                       Fact(service_id, channel, "description", title, title, now, until) for channel, _ in targets
                   ])
    consent(ctx, key, "guest_terms", revision=1, evidence_ref="synthetic:brief", allowed_until=until,
            retain_until=until, retention_basis="BUSINESS", allow_derivation=True)
    insights = InsightService()
    proposal = insights.propose_change(
        conn, tenant_id=ctx.tenant, case_id=case_id, work_id=work_id, insight_id=None,
        evidence_refs=[{"ref": key}], hypothesis_refs=[], content_diff={"description": title},
        cost_impact={"labor": "0"}, shared_resource_impact={"guide": "unchanged"}, required_material=[],
    )
    content = insights.approve_proposal_for_service_version(
        conn, tenant_id=ctx.tenant, proposal_id=proposal["id"], expected_revision=proposal["revision"],
        now=now.isoformat(), base_content={}, ctx=ctx, service_id=service_id,
        channels={channel: ["description"] for channel, _ in targets},
    )
    approval = _create_publication_approval(
        conn, tenant_id=ctx.tenant, work_id=work_id, service_id=service_id, version=1, content=content,
        targets=targets, approved_at=now.isoformat(), expires_at=until.isoformat(),
    )
    for channel, account in targets:
        publication_repository.set_channel_access(
            conn, tenant_id=ctx.tenant, channel=channel, connector_account_id=account,
            environment="MOCK", publication_enabled=True, reason=None,
        )
    prepared = insights.create_and_prepare_publications(
        conn, tenant_id=ctx.tenant, proposal_id=proposal["id"],
        expected_revision=content["eng11_proposal"]["proposal_revision"], now=now.isoformat(),
        base_content={}, service_id=service_id, version=1, approval_id=approval,
        targets=[{"channel": ch, "connector_account_id": acct, "environment": "MOCK"} for ch, acct in targets],
        publication_service=PublicationService(ctx),
    )
    require(not prepared["blocked_publications"] and len(prepared["publication_intents"]) == len(targets),
            "準備發布項目失敗")
    return prepared["service_version_id"], prepared["publication_intents"]


def _seed_refund_task(
    conn: Any, *, tenant_id: str, work_id: str, refund_id: str, payment_id: str,
    business_key: str, amount_minor_units: int, now: str,
) -> dict[str, Any]:
    from connectors.idempotency import request_hash
    from db.repository import execution_repository

    snapshot = {
        "refund_id": refund_id,
        "payment_id": payment_id,
        "amount_minor_units": amount_minor_units,
        "currency": "TWD",
    }
    task_id = str(uuid4())
    task = execution_repository.create_execution_task(
        conn, tenant_id=tenant_id, task_id=task_id, work_id=work_id, kind="ACTION",
        operation="refund", business_key=business_key, request_hash=request_hash(snapshot),
        request_snapshot=snapshot, postcondition_version="refund-v1",
        postcondition={"refund_settled": True}, deadline=T_DEADLINE,
    )
    claimed = execution_repository.claim_new_task_for_dispatch(
        conn, tenant_id=tenant_id, task_id=task["id"], holder="refund-worker-pre",
        now=now, lease_until=T_DISPATCH_LEASE,
    )
    require(claimed is not None, "無法鎖定合成退款任務")
    attempt_id = str(uuid4())
    execution_repository.record_attempt(
        conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task["id"],
        attempt_no=1, attempt_kind="DISPATCH", fence_token=claimed["lease_fence_token"],
        request_hash=claimed["request_hash"], started_at=now,
    )
    return {"task": claimed, "attempt_id": attempt_id}


def _reconcile_refund_in_tx(
    app_dsn: str,
    *,
    tenant_id: str,
    work_id: str,
    refund_id: str,
    task_id: str,
    business_key: str,
    refund_mock: SyntheticRefundCollectorMock,
    holder: str,
    now: str,
    lease_until: str,
) -> dict[str, Any]:
    from db.repository import db, execution_repository, refund_repository, work_repository

    with db.connect(app_dsn) as conn, db.tenant_transaction(conn, tenant_id):
        lease = execution_repository.acquire_lease(
            conn, tenant_id=tenant_id, task_id=task_id, holder=holder,
            now=now, lease_until=lease_until, allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN"),
        )
        require(lease is not None, f"無法取得退款查核租約: {business_key}")
        fence = lease["lease_fence_token"]
        attempt_id = str(uuid4())
        attempt_no = execution_repository.next_attempt_no(conn, tenant_id=tenant_id, task_id=task_id)
        execution_repository.record_attempt(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task_id,
            attempt_no=attempt_no, attempt_kind="RECONCILE", fence_token=fence,
            request_hash=lease["request_hash"], started_at=now,
        )

    # 外部查核固定於資料庫交易之外執行，避免長時間佔用交易。
    lookup = refund_mock.lookup_refund(tenant_id, business_key)

    with db.connect(app_dsn) as conn, db.tenant_transaction(conn, tenant_id):
        current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        require(current is not None and current["lease_fence_token"] == fence, "退款查核 fence 已失效")
        if lookup["status"] == "SETTLED":
            refund_repository.mark_refund_succeeded(
                conn, tenant_id=tenant_id, refund_id=refund_id,
                provider_refund_id=lookup["provider_refund_id"],
                source_revision=lookup["source_revision"],
                evidence={"reconciled": True, "source": "synthetic_collector_lookup", "checked_at": now},
            )
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome="SUCCEEDED",
                external_ref=lookup["provider_refund_id"],
                evidence_ref=f"mock-refund:{lookup['provider_refund_id']}",
            )
            updated = execution_repository.update_task_status(
                conn, tenant_id=tenant_id, task_id=task_id, expected_revision=current["revision"],
                new_status="DONE", fence_token=fence, next_run_at=None,
            )
            work_repository.create_completion_evidence(
                conn, tenant_id=tenant_id, evidence_id=str(uuid4()), work_id=work_id, task_id=task_id,
                evidence_type="REFUND_SETTLEMENT_CONFIRMATION", source_account="mock-collector",
                environment="MOCK", external_ref=lookup["provider_refund_id"],
                source_revision=lookup["source_revision"], observed_at=now, verified_at=now,
                payload_ref=f"mock-refund:{lookup['provider_refund_id']}",
                verifier_version="refund-reconcile-verifier-v1",
            )
        else:
            refund_repository.mark_refund_awaiting_reconciliation(
                conn, tenant_id=tenant_id, refund_id=refund_id, state="PENDING",
                evidence={"provider_status": lookup["status"], "checked_at": now},
            )
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome="PENDING",
            )
            updated = execution_repository.update_task_status(
                conn, tenant_id=tenant_id, task_id=task_id, expected_revision=current["revision"],
                new_status="WAITING", fence_token=fence, next_run_at=T_NEXT_PENDING,
            )
        refund_state = conn.execute(
            "SELECT state FROM refund WHERE tenant_id = %s AND id = %s",
            (tenant_id, refund_id),
        ).fetchone()[0]
        execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
        return {"task": updated, "refund_state": refund_state, "lookup": lookup}


def _reconcile_notification_in_tx(
    app_dsn: str,
    *,
    tenant_id: str,
    work_id: str,
    task_id: str,
    business_key: str,
    notifier_mock: SyntheticNotificationMock,
    holder: str,
    now: str,
    lease_until: str,
) -> dict[str, Any]:
    from db.repository import db, execution_repository, work_repository

    with db.connect(app_dsn) as conn, db.tenant_transaction(conn, tenant_id):
        lease = execution_repository.acquire_lease(
            conn, tenant_id=tenant_id, task_id=task_id, holder=holder,
            now=now, lease_until=lease_until, allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN"),
        )
        require(lease is not None, f"無法取得通知查核租約: {business_key}")
        fence = lease["lease_fence_token"]
        attempt_id = str(uuid4())
        attempt_no = execution_repository.next_attempt_no(conn, tenant_id=tenant_id, task_id=task_id)
        execution_repository.record_attempt(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task_id,
            attempt_no=attempt_no, attempt_kind="RECONCILE", fence_token=fence,
            request_hash=lease["request_hash"], started_at=now,
        )

    delivery = notifier_mock.lookup_delivery(tenant_id, business_key)

    with db.connect(app_dsn) as conn, db.tenant_transaction(conn, tenant_id):
        current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        require(current is not None and current["lease_fence_token"] == fence, "通知查核 fence 已失效")
        execution_repository.append_observation(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
            transport_result="RESPONSE_RECEIVED", outcome="SUCCEEDED",
            external_ref=delivery["external_ref"], evidence_ref=delivery["evidence_ref"],
        )
        updated = execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=task_id, expected_revision=current["revision"],
            new_status="DONE", fence_token=fence, next_run_at=None,
        )
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant_id, evidence_id=str(uuid4()), work_id=work_id, task_id=task_id,
            evidence_type="NOTIFICATION_DELIVERY_CONFIRMATION", source_account="mock-sms-account",
            environment="MOCK", external_ref=delivery["external_ref"],
            observed_at=now, verified_at=now, payload_ref=delivery["evidence_ref"],
            verifier_version="notification-reconcile-verifier-v1",
        )
        execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
        return {"task": updated, "delivery": delivery}


def _run_replay_checks(
    target_app_dsn: str,
    *,
    phase: str,
    now: str,
    recorder: ProviderCallRecorder,
    booking_mock: Any,
    ota_mock: Any,
    refund_mock: SyntheticRefundCollectorMock,
    state: dict[str, Any],
) -> dict[str, Any]:
    from db.repository import db, execution_repository, publication_repository, refund_repository
    from services.fulfillment.errors import WorkPhaseMismatchError
    from services.fulfillment.service import FulfillmentService
    from services.publication.service import PublicationError, PublicationService

    recorder.phase = phase
    fresh_fulfillment = FulfillmentService(
        booking_mock, catalog=state["booking_catalog"], worker_connection_factory=lambda: db.connect(target_app_dsn),
    )
    fresh_pub = PublicationService()
    tenant_a = state["tenants"]["tenant_a"]

    def _forbid_notifier() -> bool:
        raise AssertionError("重播通知時不得重複發送外部通知")

    # 1. 訂位：重播查核回傳 ALREADY_TERMINAL_NO_OP，重新派送被拒絕。
    booking_replay = fresh_fulfillment.reconcile_booking(
        None, tenant_id=tenant_a, task_id=state["booking"]["task_id"],
        holder=f"reconciler-{phase}", now=now,
    )
    require(booking_replay["outcome"] == "ALREADY_TERMINAL_NO_OP", "訂位重播應為終態無操作")
    require(booking_replay["task"]["status"] == "DONE", "訂位任務應維持 DONE")
    try:
        fresh_fulfillment.dispatch_booking(
            None, tenant_id=tenant_a, task_id=state["booking"]["task_id"],
            holder=f"dup-booking-{phase}", now=now,
        )
        raise AssertionError("DONE 訂位不應允許重派")
    except WorkPhaseMismatchError:
        pass

    with db.connect(target_app_dsn) as conn:

        # 2. 退款：已結清的 UNKNOWN 退款重播傳回原 SUCCEEDED 列；外部審核中的 PENDING 維持獨立 PENDING。
        with db.tenant_transaction(conn, tenant_a):
            replayed_settled = refund_repository.reserve_refund(
                conn, tenant_id=tenant_a, payment_id=state["refund"]["payment_id"],
                refund_id=str(uuid4()), business_key=state["refund"]["unknown_business_key"],
                amount_minor_units=300, currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
            )
            require(str(replayed_settled["id"]) == state["refund"]["unknown_refund_id"], "退款重播 ID 改變")
            require(replayed_settled["state"] == "SUCCEEDED", "退款重播應維持 SUCCEEDED")
            refund_repository.mark_refund_succeeded(
                conn, tenant_id=tenant_a, refund_id=state["refund"]["unknown_refund_id"],
                provider_refund_id="mock-refund-settled-1", source_revision="refund-v1",
                evidence={"replay": phase},
            )
            require(
                execution_repository.acquire_lease(
                    conn, tenant_id=tenant_a, task_id=state["refund"]["unknown_task_id"],
                    holder=f"dup-refund-{phase}", now=now, lease_until=T_EXPIRES,
                    allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN"),
                ) is None,
                "DONE 退款任務不應再取得租約",
            )
            replayed_pending = refund_repository.reserve_refund(
                conn, tenant_id=tenant_a, payment_id=state["refund"]["payment_id"],
                refund_id=str(uuid4()), business_key=state["refund"]["pending_business_key"],
                amount_minor_units=200, currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
            )
            require(str(replayed_pending["id"]) == state["refund"]["pending_refund_id"], "審核中退款 ID 改變")
            require(replayed_pending["state"] == "PENDING", "審核中退款應維持 PENDING")

        pending_lookup = refund_mock.lookup_refund(tenant_a, state["refund"]["pending_business_key"])
        require(pending_lookup["status"] == "PENDING_REVIEW", "合成退款審核狀態異常")
        with db.tenant_transaction(conn, tenant_a):
            refund_repository.mark_refund_awaiting_reconciliation(
                conn, tenant_id=tenant_a, refund_id=state["refund"]["pending_refund_id"],
                state="PENDING", evidence={"provider_status": pending_lookup["status"], "replay": phase},
            )
            payment_row = conn.execute(
                """SELECT captured_amount_minor_units, refunded_amount_minor_units, reserved_amount_minor_units
                   FROM payment WHERE tenant_id = %s AND id = %s""",
                (tenant_a, state["refund"]["payment_id"]),
            ).fetchone()
            require(payment_row == (1000, 300, 200), f"重播後付款餘額異常: {payment_row}")

        # 3. 發布：LIVE 不再認領或重送；PENDING 僅能唯讀查核並維持獨立 PENDING。
        with db.tenant_transaction(conn, tenant_a):
            pub_now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            live_pub = publication_repository.get_publication(
                conn, tenant_id=tenant_a, publication_id=state["publication"]["unknown_pub_id"],
            )
            try:
                fresh_pub.claim_reconciliation(
                    conn, tenant_id=tenant_a, publication_id=live_pub["id"],
                    expected_revision=live_pub["revision"],
                )
                raise AssertionError("LIVE 發布不應允許再次認領查核")
            except PublicationError:
                pass
            try:
                fresh_pub.retry_failed_publication(
                    conn, tenant_id=tenant_a, publication_id=live_pub["id"],
                    expected_revision=live_pub["revision"], connector=ota_mock, now=pub_now,
                )
                raise AssertionError("LIVE 發布不應允許重送")
            except PublicationError:
                pass

            pending_pub = publication_repository.get_publication(
                conn, tenant_id=tenant_a, publication_id=state["publication"]["pending_pub_id"],
            )
            pending_intent = fresh_pub.claim_reconciliation(
                conn, tenant_id=tenant_a, publication_id=pending_pub["id"],
                expected_revision=pending_pub["revision"],
            )
            pending_token = pending_pub["reconciliation_token"]

        pending_readback = fresh_pub.reconcile_publication(
            tenant_id=tenant_a, intent=pending_intent,
            reconciliation_token=pending_token, connector=ota_mock, now=pub_now,
        )
        with db.tenant_transaction(conn, tenant_a):
            saved_pending = fresh_pub.record_connector_result(
                conn, tenant_id=tenant_a, publication_id=pending_intent.publication_id,
                expected_revision=pending_intent.expected_revision, result=pending_readback, now=pub_now,
            )
            require(saved_pending["status"] == "PENDING", "審核中發布重播後應維持 PENDING")
            summary = publication_repository.publication_summary(
                conn, tenant_id=tenant_a, service_version_id=state["publication"]["version_id"],
            )
            require(summary == {"LIVE": 1, "PENDING": 1}, f"發布摘要異常: {summary}")

        # 4. 通知：已 DONE 的通知重播直接回傳原任務，不呼叫外部通知。
        with db.tenant_transaction(conn, tenant_a):
            notif_replay = fresh_fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=state["booking"]["work_id"],
                order_id=state["booking"]["order_id"], channel="SMS", now=now,
                notifier=_forbid_notifier, holder=f"notif-{phase}",
            )
            require(str(notif_replay["id"]) == state["notification"]["task_id"], "通知重播任務 ID 改變")
            require(notif_replay["status"] == "DONE", "通知重播應維持 DONE")
            require(
                execution_repository.acquire_lease(
                    conn, tenant_id=tenant_a, task_id=state["notification"]["task_id"],
                    holder=f"dup-notif-{phase}", now=now, lease_until=T_EXPIRES,
                    allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN"),
                ) is None,
                "DONE 通知任務不應再取得租約",
            )

    return {
        "writes_in_phase": recorder.count(phase=phase, kind="WRITE"),
        "reads_in_phase": recorder.count(phase=phase, kind="READ"),
        "payment_totals": [1000, 300, 200],
        "publication_summary": {"LIVE": 1, "PENDING": 1},
    }


def _seed_billing_fee(
    conn: Any, *, tenant_id: str, business_key: str, contract_version: int, amount_minor_units: int, now: str,
) -> dict[str, Any]:
    """以正式 billing_repository 寫入一筆契約計費，供跨租戶同業務鍵的還原比對。"""
    from connectors.idempotency import request_hash
    from db.repository import billing_repository as billing

    contract_version_id = str(uuid4())
    terms = {"case": amount_minor_units}
    billing.create_contract_version(
        conn, tenant_id=tenant_id, contract_version_id=contract_version_id,
        contract_id=BILLING_CONTRACT_ID, version=contract_version, terms=terms,
        terms_hash=hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest(),
        currency="TWD", currency_scale_ref=BILLING_CURRENCY_SCALE_REF, effective_at=T0,
    )
    payload = {"business_key": business_key, "amount_minor_units": amount_minor_units}
    fee = billing.record_business_fee(
        conn, fee_id=str(uuid4()), tenant_id=tenant_id, contract_version_id=contract_version_id,
        business_key=business_key, request_hash=request_hash(payload), usage_kind="CASE",
        usage_quantity=1, unit="case", amount_minor_units=amount_minor_units, currency="TWD",
        currency_scale_ref=BILLING_CURRENCY_SCALE_REF, occurred_at=now,
        evidence={"rehearsal": "FV1-RECOVERY-CANARY-DEV-15"},
    )
    return {
        "fee_id": str(fee["id"]), "contract_version_id": contract_version_id,
        "amount_minor_units": amount_minor_units, "currency": "TWD",
        "currency_scale_ref": BILLING_CURRENCY_SCALE_REF,
    }


@dataclass(frozen=True)
class _StaticTextVerifier:
    """合成演練用的固定驗簽結果，模擬已通過伺服器端驗簽的可信 verifier。"""

    ingress: Any

    def verify_inbound(self, raw_event: object) -> Any:
        return self.ingress


class _NoOpContinuationResolver:
    """合成對話收件不解析任何案件接續，唯讀解析一律回傳 None。"""

    def resolve(self, message: Any) -> None:
        return None


def _build_text_verifier(
    *, tenant_id: str, account_id: str, thread_id: str, conversation_id: str, session_id: str,
    actor_id: str, source_event_id: str, text: str, now: str,
) -> _StaticTextVerifier:
    """重建與首次收件完全相同範圍的可信 verifier，供還原後以新連線重播同一來源事件。"""
    from connectors.messaging import TextChannelAdapter, VerifiedInboundTextEnvelope, default_text_capabilities
    from services.conversations.ingress import VerifiedTextIngress
    from services.conversations.text import TextThreadBinding

    adapter = TextChannelAdapter(
        tenant_id=tenant_id, account_id=account_id, environment="MOCK", channel_type="WEB",
        producer=CONVERSATION_PRODUCER, capabilities=default_text_capabilities("WEB"),
    )
    envelope = VerifiedInboundTextEnvelope(
        tenant_id=tenant_id, account_id=account_id, environment="MOCK", channel_type="WEB",
        producer=CONVERSATION_PRODUCER, source_event_id=source_event_id,
        external_conversation_ref=conversation_id, provider_session_ref=session_id,
        external_actor_ref="rehearsal-customer", occurred_at=now, received_at=now, text=text,
        raw_source={"provider_event": source_event_id, "text": text}, signature_verified=True,
        signature_ref=f"rehearsal-verifier:{source_event_id}", content_ref_id=str(uuid4()),
    )
    binding = TextThreadBinding(
        tenant_id=tenant_id, environment="MOCK", thread_id=thread_id, conversation_id=conversation_id,
        session_id=session_id, actor_id=actor_id, correlation_id=str(uuid4()), case_id=None,
    )
    return _StaticTextVerifier(VerifiedTextIngress(adapter, envelope, binding, account_id))


def _seed_conversation_inbound(conn: Any, *, tenant_id: str, label: str, now: str) -> dict[str, Any]:
    """以正式 receive_verified_text_inbound 入口在同一主線建立兩筆不同內容訊息（canonical_projection=True）。

    雙租戶刻意共用同一 CONVERSATION_ACCOUNT_ID 與兩個 source_event_id，僅以 tenant_id 區分，
    用以驗證還原後跨租戶仍互相隔離；同主線兩筆訊息用以驗證還原與重播查核能核對完整序號、
    內容摘要與關聯身分，而非只核對固定單筆序號或僅比對筆數。
    """
    from db.repository import conversation_repository, full_v1
    from services.conversations.ingress import receive_verified_text_inbound

    account_id = CONVERSATION_ACCOUNT_ID
    thread_id, conversation_id, session_id = str(uuid4()), str(uuid4()), str(uuid4())
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=REHEARSAL_ACTOR):
        conn.execute(
            "INSERT INTO source_account (tenant_id,id,source_id,channel) VALUES (%s,%s,%s,'WEB')",
            (tenant_id, account_id, str(uuid4())),
        )
        conversation_repository.register_session(
            conn, thread_id=thread_id, conversation_id=conversation_id, session_id=session_id,
            account_id=account_id, channel="WEB", external_ref=conversation_id,
            provider_ref=session_id, case_ids=[],
        )

    messages: list[dict[str, Any]] = []
    for position, source_event_id in enumerate(
        (CONVERSATION_SOURCE_EVENT_ID, CONVERSATION_SOURCE_EVENT_ID_2), start=1,
    ):
        event_id = str(uuid4())
        text = f"合成旅客詢問（{label}）第{position}則"
        verifier = _build_text_verifier(
            tenant_id=tenant_id, account_id=account_id, thread_id=thread_id, conversation_id=conversation_id,
            session_id=session_id, actor_id=REHEARSAL_ACTOR, source_event_id=source_event_id,
            text=text, now=now,
        )
        acks: list[str] = []
        result = receive_verified_text_inbound(
            conn, verifier=verifier, raw_event={"opaque": f"rehearsal-conversation-{label}-{position}"},
            resolver=_NoOpContinuationResolver(), inbox_event_id=str(uuid4()), processed_at=now,
            acknowledge=lambda r: acks.append(r.outcome), event_id=event_id, canonical_projection=True,
        )
        require(result.receipt.outcome == "CREATED" and acks == ["CREATED"],
                f"{label} 第{position}則對話收件應為 CREATED")
        # receive_verified_text_inbound 的 store_transaction 已提交並回到 IDLE：
        # SET LOCAL 設定的 app.tenant_id 已失效，裸查會被 conversation_event 的
        # store_scope（經 tenant 的 visible_store）判定不可見。以獨立的短交易
        # 重新取得 tenant 範圍讀回，離開後再收下一則，使下一次 ingress 仍是 IDLE。
        with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=REHEARSAL_ACTOR):
            content_hash = conn.execute(
                "SELECT envelope->>'content_hash' FROM conversation_event WHERE tenant_id = %s AND id = %s",
                (tenant_id, event_id),
            ).fetchone()[0]
        messages.append({
            "event_id": event_id, "inbox_event_id": result.receipt.inbox_event_id,
            "source_event_id": source_event_id, "text": text, "content_hash": content_hash,
        })
    return {
        "account_id": account_id, "thread_id": thread_id, "conversation_id": conversation_id,
        "session_id": session_id, "messages": messages,
    }


def _fetch_conversation_restore_facts(conn: Any, *, tenant_id: str, seeded: dict[str, Any]) -> dict[str, Any]:
    """還原後單一租戶對話收件投影逐筆（依 sequence 排序）、room/session 實際綁定的唯讀查核事實，
    供 `_verify_conversation_restore_identity` 與 `_verify_conversation_replay_integrity` 共用核對。"""
    event_rows = conn.execute(
        """SELECT id::text, thread_id::text, session_id::text, inbox_id::text, account_id::text,
                  sequence, channel_sequence, envelope->>'content_hash'
           FROM conversation_event WHERE tenant_id = %s AND thread_id = %s ORDER BY sequence""",
        (tenant_id, seeded["thread_id"]),
    ).fetchall()
    inbox_event_ids = [message["inbox_event_id"] for message in seeded["messages"]]
    inbox_rows = conn.execute(
        """SELECT id::text, connector_account_id::text, processing_status, source_event_id
           FROM inbox_event WHERE tenant_id = %s AND id = ANY(%s)""",
        (tenant_id, inbox_event_ids),
    ).fetchall()
    # 互不可見：帳號與來源識別碼並非全域唯一，僅租戶 RLS 隔離；不在 WHERE 子句加 tenant_id，
    # 核對本租戶（經 RLS 範圍限制）僅見自己的一筆，缺列或錯接帳號都會使此筆數偏離 1。
    shared_identity_counts = {
        message["source_event_id"]: conn.execute(
            "SELECT count(*) FROM inbox_event WHERE connector_account_id = %s AND source_event_id = %s",
            (seeded["account_id"], message["source_event_id"]),
        ).fetchone()[0]
        for message in seeded["messages"]
    }
    # 外部房間／連線識別碼（external_ref、provider_ref）以 id 查詢既有的同一列；
    # 由 id 不變但這兩個實際綁定欄位被改值的反例證明只核對 id 不足以攔下綁定竄改。
    room = conn.execute(
        """SELECT thread_id::text, account_id::text, channel, external_ref
           FROM channel_conversation WHERE tenant_id = %s AND id = %s""",
        (tenant_id, seeded["conversation_id"]),
    ).fetchone()
    session = conn.execute(
        """SELECT thread_id::text, conversation_id::text, account_id::text, channel, provider_ref, status
           FROM channel_session WHERE tenant_id = %s AND id = %s""",
        (tenant_id, seeded["session_id"]),
    ).fetchone()
    # 回覆派送事件與主線事件共用同一個 id（見 conversation_repository.project_inbound_event
    # 呼叫 append_outbox_event 時 event_id=durable["event_id"]）；此合成演練從未啟動真正的
    # 外部派送 worker，故每筆皆應維持 dispatch_attempts=0、published_at IS NULL。同一 id 下
    # 這兩個派送簿記欄位被改動（例如 mark_outbox_published 曾被呼叫）不會改變 id 集合，
    # 必須逐筆核對欄位值才能攔下。
    outbox_dispatch_rows = conn.execute(
        """SELECT id::text, dispatch_attempts, published_at
           FROM outbox_event WHERE tenant_id = %s AND aggregate_id = %s""",
        (tenant_id, seeded["thread_id"]),
    ).fetchall()
    outbox_dispatch = {row[0]: (row[1], row[2]) for row in outbox_dispatch_rows}
    return {
        "event_rows": event_rows, "inbox_rows": inbox_rows, "shared_identity_counts": shared_identity_counts,
        "room": room, "session": session, "outbox_dispatch": outbox_dispatch,
    }


def _require_conversation_identity_facts(
    facts: dict[str, Any], *, seeded: dict[str, Any], label: str,
) -> None:
    """核對一組對話收件查核事實（還原後或重播後皆可共用）的主線事件完整身分、兩種序號、
    內容摘要、收件帳號關聯與 room/session 實際綁定；缺列、換序、重複、錯誤關聯或綁定被
    改值（即使 id 不變）皆觸發 StartupError。

    `_verify_conversation_restore_identity` 與 `_verify_conversation_replay_integrity` 共用同一入口，
    使重播後也以與還原後相同的穩定鍵深度核對，而非只比對事件與 outbox 的 id 集合。
    """
    messages = seeded["messages"]
    require(len(facts["event_rows"]) == len(messages), f"{label}對話主線事件筆數不符")
    for position, (message, row) in enumerate(zip(messages, facts["event_rows"]), start=1):
        expected = (
            message["event_id"], seeded["thread_id"], seeded["session_id"], message["inbox_event_id"],
            seeded["account_id"], position, position, message["content_hash"],
        )
        require(row == expected, f"{label}第{position}則對話收件事件識別、序號或內容摘要不符")
        require(
            facts["outbox_dispatch"].get(message["event_id"]) == (0, None),
            f"{label}第{position}則對話回覆派送狀態已變動（dispatch_attempts/published_at 非未派送）",
        )
    inbox_by_id = {row[0]: row for row in facts["inbox_rows"]}
    for message in messages:
        row = inbox_by_id.get(message["inbox_event_id"])
        require(
            row == (message["inbox_event_id"], seeded["account_id"], "PROCESSED", message["source_event_id"]),
            f"{label}收件帳號關聯或狀態不符",
        )
    require(
        facts["room"] == (seeded["thread_id"], seeded["account_id"], "WEB", seeded["conversation_id"]),
        f"{label}對話房間綁定（主線、帳號或外部識別碼）不符",
    )
    require(
        facts["session"] == (
            seeded["thread_id"], seeded["conversation_id"], seeded["account_id"], "WEB",
            seeded["session_id"], "ACTIVE",
        ),
        f"{label}對話連線綁定（主線、房間、帳號或外部識別碼）不符",
    )


def _verify_conversation_restore_identity(
    conn: Any, *, tenant_id: str, seeded: dict[str, Any], label: str,
) -> dict[str, Any]:
    """核對單一租戶還原後對話收件逐筆（依 sequence 排序）完整身分、兩種序號、內容摘要、
    帳號關聯與 room/session 實際綁定；缺列、換序、重複、錯誤關聯或綁定竄改皆觸發 StartupError。

    正式演練（`run_rehearsal` 的 `step_verify_conversation`）與反例測試共用同一入口；
    反例測試以替身查核輸入置換 `_fetch_conversation_restore_facts`，證明每個缺陷維度都會被此函式攔下。
    """
    facts = _fetch_conversation_restore_facts(conn, tenant_id=tenant_id, seeded=seeded)
    _require_conversation_identity_facts(facts, seeded=seeded, label=f"{label} 還原後")
    for message in seeded["messages"]:
        require(
            facts["shared_identity_counts"].get(message["source_event_id"]) == 1,
            f"{label} 不得查見其他租戶共用帳號與來源識別碼下的對話收件",
        )
    return facts


def _fetch_conversation_replay_facts(conn: Any, *, tenant_id: str, seeded: dict[str, Any]) -> dict[str, Any]:
    """重播後單一租戶對話主線事件、room/session 綁定、收件關聯與回覆派送身分序列的唯讀查核事實，
    供 `_verify_conversation_replay_integrity` 核對。沿用與還原查核相同的全欄位事實入口，使同一
    識別碼下的內容、序號或綁定被竄改，而不只是事件／outbox 的 id 集合被新增、遺漏或替換，也能被攔下。
    """
    identity_facts = _fetch_conversation_restore_facts(conn, tenant_id=tenant_id, seeded=seeded)
    outbox_ids = {
        row[0] for row in conn.execute(
            "SELECT id::text FROM outbox_event WHERE tenant_id = %s AND aggregate_id = %s",
            (tenant_id, seeded["thread_id"]),
        ).fetchall()
    }
    return {**identity_facts, "outbox_ids": outbox_ids}


def _verify_conversation_replay_integrity(
    conn: Any, *, tenant_id: str, seeded: dict[str, Any], label: str,
) -> dict[str, Any]:
    """核對兩次重播後對話主線事件完整身分、兩種序號、內容摘要、收件關聯、room/session 綁定
    與回覆派送身分序列，未被新增、遺漏、換序、等量替換或同 id 下的內容竄改；任一差異即觸發
    StartupError。

    正式演練與反例測試共用同一入口；反例測試以替身查核輸入置換 `_fetch_conversation_replay_facts`。
    """
    facts = _fetch_conversation_replay_facts(conn, tenant_id=tenant_id, seeded=seeded)
    _require_conversation_identity_facts(facts, seeded=seeded, label=f"{label} 兩次重播後")
    expected_event_ids = [message["event_id"] for message in seeded["messages"]]
    require(
        facts["outbox_ids"] == set(expected_event_ids),
        f"{label} 兩次重播後對話回覆派送事件被新增、遺漏或替換",
    )
    return facts


def _prepare_source(config: dict[str, dict[str, str]]):
    sys.addaudithook(offline)
    import psycopg
    from psycopg.conninfo import make_conninfo
    from connectors.idempotency import request_hash
    from db import migrate
    from db.repository import db, execution_repository, publication_repository, refund_repository
    from services.fulfillment.service import FulfillmentService
    from services.publication.service import PublicationService

    source_admin_cfg = config["source_admin"]
    source_app_cfg = config["source_app"]
    target_admin_cfg = config["target_admin"]
    target_app_cfg = config["target_app"]
    source_app_dsn = make_conninfo(**source_app_cfg)

    steps = StepRecorder()
    recorder = ProviderCallRecorder()
    tenant_a, tenant_b = str(uuid4()), str(uuid4())
    booking_mock = _make_recording_booking_mock(recorder, tenant_a)
    ota_mock = _make_recording_ota_mock(recorder)
    refund_mock = SyntheticRefundCollectorMock(recorder)
    notifier_mock = SyntheticNotificationMock(recorder)

    state: dict[str, Any] = {
        "migrations": [],
        "tenants": {},
        "booking": {},
        "refund": {},
        "publication": {},
        "notification": {},
        "billing": {},
        "conversation": {},
        "source_snapshot": {},
        "target_snapshot": {},
        "backup": {},
        "tools": {},
    }

    with psycopg.connect(**source_admin_cfg, autocommit=True) as source_admin:
        # 1. 隔離防護檢查
        def step_validate_isolation() -> dict[str, Any]:
            pg_dump_bin = find_pg_tool("pg_dump")
            pg_restore_bin = find_pg_tool("pg_restore")
            state["tools"] = {"pg_dump": pg_dump_bin, "pg_restore": pg_restore_bin}
            source_oid = _check_empty_and_marker(
                source_admin, source_admin_cfg["dbname"], SOURCE_MARKER,
                "來源資料庫未標記為隔離可拋棄來源", "來源資料庫必須為全新空庫",
            )
            require(
                source_admin.execute("SELECT pg_try_advisory_lock(%s)", (REHEARSAL_LOCK_KEY,)).fetchone()[0],
                "已有隔離備份還原演練進行中",
            )
            with psycopg.connect(**target_admin_cfg, autocommit=True) as target_admin:
                target_oid = _check_empty_and_marker(
                    target_admin, target_admin_cfg["dbname"], TARGET_MARKER,
                    "還原目標資料庫未標記為隔離可拋棄目標", "還原目標資料庫必須為全新空庫，禁止覆蓋既有資料",
                )
            require(source_oid != target_oid, "來源與還原目標不可指向同一資料庫 OID")
            _verify_app_role_posture(source_app_cfg)
            _verify_app_role_posture(target_app_cfg)
            return {
                "source_db": source_admin_cfg["dbname"],
                "target_db": target_admin_cfg["dbname"],
                "distinct_oids": True,
                "app_role_non_privileged": True,
            }

        steps.run("validate_isolation", "guard", step_validate_isolation)

        # 2. 來源執行正式遷移 0001-0014
        def step_migrate_source() -> dict[str, Any]:
            migrations = migrate.discover_migrations()
            require(
                [m.version for m in migrations[:14]] == [f"{i:04}" for i in range(1, 15)],
                "缺少 0001–0014 遷移",
            )
            ran = migrate.upgrade(source_admin, migrations, None)
            applied = source_admin.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
            expected = [(m.version, m.name) for m in migrations]
            require(applied == expected, "來源資料庫遷移結果與正式遷移清單不符")
            for module in ("organization", "source_context"):
                source_admin.execute((ROOT / "services" / module / "install.sql").read_text())
            state["migrations"] = expected
            return {"applied_count": len(ran), "total_migrations": len(expected)}

        steps.run("migrate_source", "database", step_migrate_source)

        # 3. 寫入雙租戶合成資料與待查核操作
        def step_seed_synthetic() -> dict[str, Any]:
            state["tenants"] = {"tenant_a": tenant_a, "tenant_b": tenant_b}
            organization = str(uuid4())
            source_admin.execute("INSERT INTO operating_organization (id,name) VALUES (%s,'合成演練')", (organization,))
            for label, tid in (("rehearsal-a", tenant_a), ("rehearsal-b", tenant_b)):
                source_admin.execute(
                    "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                    (tid, f"fv1-recovery-{label}-{tid[:8]}", organization),
                )
                source_admin.execute(
                    "INSERT INTO store_membership (tenant_id,actor_id,login_role,store_role) VALUES (%s,%s,%s,%s)",
                    (tid, REHEARSAL_ACTOR, source_app_cfg["user"], "MANAGER" if tid == tenant_a else "OPERATOR"),
                )
            prod_count = source_admin.execute("SELECT count(*) FROM tenant WHERE environment = 'PRODUCTION'").fetchone()[0]
            require(prod_count == 0, "演練資料庫不得包含 PRODUCTION 租戶")

            recorder.phase = "pre_backup"
            state["booking_catalog"] = _booking_catalog(tenant_a, booking_mock)
            fulfillment = FulfillmentService(
                booking_mock, catalog=state["booking_catalog"], worker_connection_factory=lambda: db.connect(source_app_dsn),
            )
            pub_service = PublicationService()

            with db.connect(source_app_dsn) as app_conn:
                # 3a. 訂位（UNKNOWN）
                booking_case = str(uuid4())
                with db.tenant_transaction(app_conn, tenant_a):
                    from db.repository import case_repository
                    case_repository.create_case(
                        app_conn, tenant_id=tenant_a, case_id=booking_case, case_type="BOOKING",
                        demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())},
                        next_step={"summary": "synthetic booking"},
                    )
                    accepted = _accept_booking(
                        fulfillment, app_conn, tenant_a, booking_case, expected_demand_revision=1,
                        expiry=synthetic_booking_expiry(fulfillment.catalog),
                    )
                    authority = SyntheticBookingAuthority(app_conn, tenant_a, accepted, "rehearsal-customer")
                    fulfillment._authority_factory = lambda conn, tenant: authority
                with db.tenant_transaction(app_conn, tenant_a):
                    approved = fulfillment.approve_consent(
                        app_conn, tenant_id=tenant_a, work_id=accepted["work"]["id"],
                        decision_id=accepted["decision_id"], expected_revision=accepted["decision_revision"],
                        selected_option_id="approve",
                        approved_by=accepted["work"]["principal"],
                        verified_actor_ref="rehearsal-customer",
                        scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
                        approved_at=T_APPROVE, now=T_APPROVE,
                    )
                booking_res = fulfillment.dispatch_booking(
                    app_conn, tenant_id=tenant_a, task_id=approved["task"]["id"],
                    holder="booking-worker-pre", now=T_DISPATCH, simulate_timeout=True,
                )
                require(booking_res["outcome"] == "UNKNOWN" and booking_res["task"]["status"] == "UNKNOWN", "訂位應進入 UNKNOWN")
                state["booking"] = {
                    "case_id": str(booking_case),
                    "work_id": str(accepted["work"]["id"]),
                    "order_id": str(accepted["order"]["id"]),
                    "task_id": str(approved["task"]["id"]),
                    "business_key": approved["task"]["business_key"],
                }

                # 3b. 退款（UNKNOWN 與外部審核 PENDING 各一）
                refund_case, refund_work = str(uuid4()), str(uuid4())
                with db.tenant_transaction(app_conn, tenant_a):
                    chain = _create_order_chain(app_conn, tenant_id=tenant_a, case_id=refund_case, work_id=refund_work, captured_amount=1000)
                    refund_unknown_id, refund_pending_id = str(uuid4()), str(uuid4())
                    refund_unknown_key = "rehearsal:refund:unknown"
                    refund_pending_key = "rehearsal:refund:pending"
                    refund_repository.reserve_refund(
                        app_conn, tenant_id=tenant_a, payment_id=chain["payment_id"],
                        refund_id=refund_unknown_id, business_key=refund_unknown_key,
                        amount_minor_units=300, currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
                    )
                    refund_repository.submit_refund_to_original_collector(
                        app_conn, tenant_id=tenant_a, refund_id=refund_unknown_id,
                        collector_account="mock-collector", connector_account_id=REFUND_CONNECTOR_ACCOUNT_ID,
                        environment="MOCK",
                    )
                    task_unknown_ctx = _seed_refund_task(
                        app_conn, tenant_id=tenant_a, work_id=refund_work, refund_id=refund_unknown_id,
                        payment_id=chain["payment_id"], business_key=refund_unknown_key,
                        amount_minor_units=300, now=T_DISPATCH,
                    )
                refund_mock.submit_refund(
                    tenant_a, refund_unknown_key, amount_minor_units=300, currency="TWD",
                    final_state="SETTLED", provider_refund_id="mock-refund-settled-1",
                    source_revision="refund-v1", now=T_DISPATCH,
                )
                with db.tenant_transaction(app_conn, tenant_a):
                    refund_repository.mark_refund_awaiting_reconciliation(
                        app_conn, tenant_id=tenant_a, refund_id=refund_unknown_id,
                        state="UNKNOWN", evidence={"timeout": True, "phase": "pre_backup"},
                    )
                    execution_repository.append_observation(
                        app_conn, tenant_id=tenant_a, attempt_id=task_unknown_ctx["attempt_id"],
                        sequence=1, observed_at=T_DISPATCH, transport_result="TIMEOUT", outcome="UNKNOWN",
                    )
                    execution_repository.update_task_status(
                        app_conn, tenant_id=tenant_a, task_id=task_unknown_ctx["task"]["id"],
                        expected_revision=task_unknown_ctx["task"]["revision"], new_status="UNKNOWN",
                        fence_token=task_unknown_ctx["task"]["lease_fence_token"], next_run_at=T_RECONCILE_DUE,
                    )
                    execution_repository.release_lease(
                        app_conn, tenant_id=tenant_a, task_id=task_unknown_ctx["task"]["id"],
                        fence_token=task_unknown_ctx["task"]["lease_fence_token"],
                    )

                    refund_repository.reserve_refund(
                        app_conn, tenant_id=tenant_a, payment_id=chain["payment_id"],
                        refund_id=refund_pending_id, business_key=refund_pending_key,
                        amount_minor_units=200, currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
                    )
                    refund_repository.submit_refund_to_original_collector(
                        app_conn, tenant_id=tenant_a, refund_id=refund_pending_id,
                        collector_account="mock-collector", connector_account_id=REFUND_CONNECTOR_ACCOUNT_ID,
                        environment="MOCK",
                    )
                    task_pending_ctx = _seed_refund_task(
                        app_conn, tenant_id=tenant_a, work_id=refund_work, refund_id=refund_pending_id,
                        payment_id=chain["payment_id"], business_key=refund_pending_key,
                        amount_minor_units=200, now=T_DISPATCH,
                    )
                refund_mock.submit_refund(
                    tenant_a, refund_pending_key, amount_minor_units=200, currency="TWD",
                    final_state="PENDING_REVIEW", provider_refund_id=None,
                    source_revision=None, now=T_DISPATCH,
                )
                with db.tenant_transaction(app_conn, tenant_a):
                    refund_repository.mark_refund_awaiting_reconciliation(
                        app_conn, tenant_id=tenant_a, refund_id=refund_pending_id,
                        state="PENDING", evidence={"provider_status": "PENDING_REVIEW"},
                    )
                    execution_repository.append_observation(
                        app_conn, tenant_id=tenant_a, attempt_id=task_pending_ctx["attempt_id"],
                        sequence=1, observed_at=T_DISPATCH, transport_result="RESPONSE_RECEIVED", outcome="PENDING",
                    )
                    execution_repository.update_task_status(
                        app_conn, tenant_id=tenant_a, task_id=task_pending_ctx["task"]["id"],
                        expected_revision=task_pending_ctx["task"]["revision"], new_status="WAITING",
                        fence_token=task_pending_ctx["task"]["lease_fence_token"], next_run_at=T_RECONCILE_DUE,
                    )
                    execution_repository.release_lease(
                        app_conn, tenant_id=tenant_a, task_id=task_pending_ctx["task"]["id"],
                        fence_token=task_pending_ctx["task"]["lease_fence_token"],
                    )
                state["refund"] = {
                    "work_id": str(refund_work),
                    "payment_id": str(chain["payment_id"]),
                    "unknown_refund_id": str(refund_unknown_id),
                    "unknown_task_id": str(task_unknown_ctx["task"]["id"]),
                    "unknown_business_key": refund_unknown_key,
                    "pending_refund_id": str(refund_pending_id),
                    "pending_task_id": str(task_pending_ctx["task"]["id"]),
                    "pending_business_key": refund_pending_key,
                }

                # 3c. 發布（UNKNOWN 與外部審核 PENDING 各一）
                from services.organization.context import StoreSession

                pub_case, pub_work, service_id = str(uuid4()), str(uuid4()), str(uuid4())
                session = StoreSession(app_conn, organization_id=organization, actor_id=REHEARSAL_ACTOR)
                scope = session.switch(tenant_a)
                with session.command(scope) as ctx:
                    from db.repository import case_repository, work_repository
                    case_repository.create_case(
                        app_conn, tenant_id=tenant_a, case_id=pub_case, case_type="PUBLICATION",
                        demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())},
                        next_step={"summary": "synthetic publication"},
                    )
                    work_repository.create_work(
                        app_conn, tenant_id=tenant_a, work_id=pub_work, case_id=pub_case,
                        work_type="PUBLICATION", objective="合成多渠道發布演練",
                        completion_contract_version="publication-v1",
                        completion_conditions=[{"condition_id": "published", "satisfied": False}],
                        principal={"actor_kind": "HUMAN_MERCHANT", "actor_id": REHEARSAL_ACTOR},
                        status="RUNNING",
                    )
                    version_id, intents = _prepare_publication_draft(
                        ctx, pub_case, pub_work, service_id, [("ota-unknown", "ota-acct-1"), ("ota-review", "ota-acct-2")],
                    )
                with session.command(scope) as ctx:
                    pub_now = app_conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
                    claimed = {
                        intent.channel: PublicationService(ctx).claim_dispatch(
                            app_conn, tenant_id=tenant_a, intent=intent, connector=ota_mock, now=pub_now,
                        ) for intent in intents
                    }
                    require(all(claimed.values()), "無法認領發布派送")

                unknown_pub_res = pub_service.dispatch_publication(
                    tenant_id=tenant_a, intent=claimed["ota-unknown"], connector=ota_mock,
                    now=pub_now, simulate_response_lost=True, session=session, scope=scope,
                )
                pending_pub_res = pub_service.dispatch_publication(
                    tenant_id=tenant_a, intent=claimed["ota-review"], connector=ota_mock,
                    now=pub_now, simulate_response_lost=False, session=session, scope=scope,
                )
                ota_mock.advance_review(tenant_a, claimed["ota-unknown"].business_key, "LIVE_VERIFIED")
                with db.tenant_transaction(app_conn, tenant_a):
                    pub_u_row = pub_service.record_connector_result(
                        app_conn, tenant_id=tenant_a, publication_id=claimed["ota-unknown"].publication_id,
                        expected_revision=claimed["ota-unknown"].expected_revision, result=unknown_pub_res, now=pub_now,
                    )
                    pub_p_row = pub_service.record_connector_result(
                        app_conn, tenant_id=tenant_a, publication_id=claimed["ota-review"].publication_id,
                        expected_revision=claimed["ota-review"].expected_revision, result=pending_pub_res, now=pub_now,
                    )
                require(pub_u_row["status"] == "UNKNOWN" and pub_p_row["status"] == "PENDING", "發布初始狀態不符")
                state["publication"] = {
                    "version_id": str(version_id),
                    "unknown_pub_id": str(pub_u_row["id"]),
                    "unknown_business_key": pub_u_row["business_key"],
                    "pending_pub_id": str(pub_p_row["id"]),
                    "pending_business_key": pub_p_row["business_key"],
                }

                # 3d. 通知（UNKNOWN）
                notif_key = f"notification.send:{state['booking']['order_id']}:SMS"
                notif_snapshot = {"order_id": state["booking"]["order_id"], "channel": "SMS"}
                with db.tenant_transaction(app_conn, tenant_a):
                    notif_task = execution_repository.create_execution_task(
                        app_conn, tenant_id=tenant_a, task_id=str(uuid4()), work_id=state["booking"]["work_id"],
                        kind="ACTION", operation="notification.send", business_key=notif_key,
                        request_hash=request_hash(notif_snapshot), request_snapshot=notif_snapshot,
                        postcondition_version="notification-v1", postcondition={"delivered_or_accepted": True},
                        deadline=T_DEADLINE,
                    )
                    notif_claimed = execution_repository.claim_new_task_for_dispatch(
                        app_conn, tenant_id=tenant_a, task_id=notif_task["id"],
                        holder="notif-worker-pre", now=T_DISPATCH, lease_until=T_DISPATCH_LEASE,
                    )
                    notif_attempt = str(uuid4())
                    execution_repository.record_attempt(
                        app_conn, tenant_id=tenant_a, attempt_id=notif_attempt, task_id=notif_task["id"],
                        attempt_no=1, attempt_kind="DISPATCH", fence_token=notif_claimed["lease_fence_token"],
                        request_hash=notif_claimed["request_hash"], started_at=T_DISPATCH,
                    )
                notifier_mock.send(
                    tenant_a, notif_key, order_id=state["booking"]["order_id"], channel="SMS", now=T_DISPATCH,
                )
                with db.tenant_transaction(app_conn, tenant_a):
                    execution_repository.append_observation(
                        app_conn, tenant_id=tenant_a, attempt_id=notif_attempt,
                        sequence=1, observed_at=T_DISPATCH, transport_result="TIMEOUT", outcome="UNKNOWN",
                    )
                    execution_repository.update_task_status(
                        app_conn, tenant_id=tenant_a, task_id=notif_task["id"],
                        expected_revision=notif_claimed["revision"], new_status="UNKNOWN",
                        fence_token=notif_claimed["lease_fence_token"], next_run_at=T_RECONCILE_DUE,
                    )
                    execution_repository.release_lease(
                        app_conn, tenant_id=tenant_a, task_id=notif_task["id"],
                        fence_token=notif_claimed["lease_fence_token"],
                    )
                state["notification"] = {"task_id": str(notif_task["id"]), "business_key": notif_key}

                # 3e. 第二租戶對照資料（刻意重用 refund business_key 驗證租戶隔離）
                b_case, b_work = str(uuid4()), str(uuid4())
                with db.tenant_transaction(app_conn, tenant_b):
                    b_chain = _create_order_chain(app_conn, tenant_id=tenant_b, case_id=b_case, work_id=b_work, captured_amount=500)
                    refund_repository.reserve_refund(
                        app_conn, tenant_id=tenant_b, payment_id=b_chain["payment_id"],
                        refund_id=str(uuid4()), business_key="rehearsal:refund:unknown",
                        amount_minor_units=150, currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
                    )
                    b_task_snap = {"session_id": SESSION_ID, "party_size": 1}
                    execution_repository.create_execution_task(
                        app_conn, tenant_id=tenant_b, task_id=str(uuid4()), work_id=b_work, kind="ACTION",
                        operation="booking.create", business_key="rehearsal:tenant-b:booking",
                        request_hash=request_hash(b_task_snap), request_snapshot=b_task_snap,
                        postcondition_version="booking-v1", postcondition={"booking_confirmed_with_evidence": True},
                    )
                    b_svc_id, b_ver_id = str(uuid4()), str(uuid4())
                    b_content = {"title": "租戶B對照商品", "price": "500"}
                    b_appr = _create_publication_approval(
                        app_conn, tenant_id=tenant_b, work_id=b_work, service_id=b_svc_id,
                        version=1, content=b_content, targets=[("ota-control", "ota-b")],
                    )
                    pub_service.create_approved_version(
                        app_conn, tenant_id=tenant_b, service_id=b_svc_id, version=1,
                        content=b_content, approval_id=b_appr, now=T_APPROVE, version_id=b_ver_id,
                    )
                    b_pub = publication_repository.create_publication(
                        app_conn, tenant_id=tenant_b, publication_id=str(uuid4()),
                        service_version_id=b_ver_id, channel="ota-control",
                        connector_account_id="ota-b", environment="MOCK",
                        business_key="rehearsal:tenant-b:pub", desired_version=1,
                    )
                    publication_repository.observe_publication(
                        app_conn, tenant_id=tenant_b, publication_id=b_pub["id"],
                        expected_revision=b_pub["revision"], status="PENDING", submitted_version=1,
                        external_reference="control-ref", reconciliation_token="control-token",
                    )

                # 3f. 計費（兩租戶共用同一業務鍵，驗證各自契約與金額歷史獨立保存且互不可見）
                billing_key = "rehearsal:billing:enterprise-usage"
                with db.tenant_transaction(app_conn, tenant_a):
                    billing_a = _seed_billing_fee(
                        app_conn, tenant_id=tenant_a, business_key=billing_key,
                        contract_version=1, amount_minor_units=500, now=T_DISPATCH,
                    )
                with db.tenant_transaction(app_conn, tenant_b):
                    billing_b = _seed_billing_fee(
                        app_conn, tenant_id=tenant_b, business_key=billing_key,
                        contract_version=2, amount_minor_units=750, now=T_DISPATCH,
                    )
                state["billing"] = {"business_key": billing_key, "tenant_a": billing_a, "tenant_b": billing_b}

                # 3g. 對話收件（正式 receive_verified_text_inbound 入口，雙租戶共用同一帳號與來源識別碼）
                state["conversation"] = {
                    "tenant_a": _seed_conversation_inbound(app_conn, tenant_id=tenant_a, label="tenant-a", now=T_DISPATCH),
                    "tenant_b": _seed_conversation_inbound(app_conn, tenant_id=tenant_b, label="tenant-b", now=T_DISPATCH),
                }

                # 僅用來源建立時的識別與排程，核對資料不寫入演練報告。
                due = datetime.fromisoformat(T_RECONCILE_DUE)
                deadline = datetime.fromisoformat(T_DEADLINE)
                require(booking_res["task"]["next_run_at"] == due, "訂位查核排程不符")
                state["expected_alerts"] = {
                    tenant_a: {
                        "tasks": {
                            state["booking"]["task_id"]: ("UNKNOWN", approved["task"]["deadline"], due),
                            state["refund"]["unknown_task_id"]: ("UNKNOWN", deadline, due),
                            state["refund"]["pending_task_id"]: ("WAITING", deadline, due),
                            state["notification"]["task_id"]: ("UNKNOWN", deadline, due),
                        },
                        "publications": {
                            state["publication"]["unknown_pub_id"]: "UNKNOWN",
                            state["publication"]["pending_pub_id"]: "PENDING",
                        },
                    },
                    tenant_b: {"tasks": {}, "publications": {b_pub["id"]: "PENDING"}},
                }

                seeded = state["expected_alerts"][tenant_a]
                require(len(seeded["tasks"]) == 4 and len(seeded["publications"]) == 2,
                        "合成告警識別重複")

            return {
                "tenants": 2,
                "pre_backup_mock_writes": recorder.count(phase="pre_backup", kind="WRITE"),
                "tenant_a_unknown_count": 4,
                "tenant_a_pending_count": 2,
            }

        steps.run("seed_synthetic_operations", "database_and_provider_mock", step_seed_synthetic)

        # 4. 擷取來源快照
        def step_snapshot_source() -> dict[str, Any]:
            state["source_snapshot"] = _snapshot_tenant_db(source_app_cfg, state["tenants"])
            return {"tenant_counts": state["source_snapshot"]["counts"]}

        steps.run("snapshot_source", "database", step_snapshot_source)

    # 僅跨程序傳遞演練核對資料及模擬供應商帳本。連線、服務與鎖隨來源程序結束。
    return (os.getpid(), steps, state, recorder, booking_mock._store, booking_mock._booked,
            ota_mock._store, ota_mock._backend, refund_mock, notifier_mock)


def _verify_restore_alerts(
    conn: Any, tenant_id: str, stale_before: str, expected: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """在呼叫端的租戶唯讀交易內核對告警，僅回傳重啟時的統計來源。"""
    from db.repository import ops_repository

    tasks = expected["tasks"]
    publications = Counter(expected["publications"].items())
    # 合成任務均有兩個時間，任一到期即應列入。固定發布截止點以隔離排程邊界。
    boundaries = {min(deadline, next_run) for _, deadline, next_run in tasks.values()}
    checkpoints = boundaries | {due - timedelta(microseconds=1) for due in boundaries}

    def verify(now: datetime):
        alerts = ops_repository.operational_alerts(
            conn, tenant_id=tenant_id, now=now.isoformat(), stale_before=stale_before,
        )
        due_tasks = Counter(
            (task_id, status, deadline, next_run)
            for task_id, (status, deadline, next_run) in tasks.items()
            if deadline <= now or next_run <= now
        )
        actual_tasks = Counter(
            (row["task_id"], row["status"], row["deadline"], row["next_run_at"])
            for row in alerts["overdue_reconciliation"]
        )
        actual_publications = Counter(
            (row["publication_id"], row["status"]) for row in alerts["stuck_publications"]
        )
        require(actual_tasks == due_tasks, "待核對告警身分、狀態或期限不符")
        require(actual_publications == publications, "未決發布告警身分或狀態不符")
        return alerts

    for checkpoint in sorted(checkpoints):
        verify(checkpoint)
    return verify(datetime.fromisoformat(T_RESTART))


def run_rehearsal(config: dict[str, dict[str, str]]) -> dict[str, Any]:
    import psycopg
    from psycopg.conninfo import make_conninfo
    from connectors.idempotency import request_hash
    from db.repository import billing_repository as billing
    from db.repository import db, execution_repository, ops_repository, publication_repository, refund_repository
    from db.repository.errors import IdempotencyConflict
    from services.fulfillment.errors import TaskLeaseContendedError, WorkPhaseMismatchError
    from services.fulfillment.service import FulfillmentService
    from services.publication.service import PublicationError, PublicationService

    source_admin_cfg = config["source_admin"]
    target_admin_cfg = config["target_admin"]
    target_app_cfg = config["target_app"]
    target_app_dsn = make_conninfo(**target_app_cfg)

    # spawn 避免 fork 繼承來源程序的連線或記憶體，離開 with 後才開始備份。
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        (source_pid, steps, state, recorder, booking_store, booked,
         ota_store, backend, refund_mock, notifier_mock) = pool.submit(_prepare_source, config).result()
    require(source_pid != os.getpid(), "來源與查核程序必須不同")
    booking_mock = _make_recording_booking_mock(recorder, state["tenants"]["tenant_a"])
    booking_mock._store, booking_mock._booked = booking_store, booked
    ota_mock = _make_recording_ota_mock(recorder)
    ota_mock._store, ota_mock._backend = ota_store, backend

    # 來源 admin 連線已離開 with 並關閉。於臨時目錄實際執行 pg_dump 與 pg_restore。
    with tempfile.TemporaryDirectory(prefix="fv1-recovery-") as tmpdir:
        dump_path = Path(tmpdir) / "rehearsal.dump"

        # 5. pg_dump 備份
        def step_pg_dump() -> dict[str, Any]:
            cmd = [
                state["tools"]["pg_dump"],
                "--format=custom",
                "--no-owner",
                "--host=127.0.0.1",
                f"--port={source_admin_cfg['port']}",
                "--username=postgres",
                f"--dbname={source_admin_cfg['dbname']}",
                f"--file={dump_path}",
            ]
            proc = subprocess.run(
                cmd, env=pg_subprocess_env(source_admin_cfg["password"]),
                capture_output=True, text=True, timeout=120,
            )
            detail = _sanitize_stderr(
                proc.stderr,
                (source_admin_cfg["password"], config["source_app"]["password"]),
            )
            require(
                proc.returncode == 0 and dump_path.is_file() and dump_path.stat().st_size > 0,
                f"pg_dump 備份失敗: {detail}" if detail else "pg_dump 備份失敗",
            )
            digest = hashlib.sha256(dump_path.read_bytes()).hexdigest()
            state["backup"] = {"format": "custom", "bytes": dump_path.stat().st_size, "sha256": digest}
            return dict(state["backup"])

        steps.run("pg_dump_backup", "database", step_pg_dump)

        # 6. pg_restore 還原至全新空庫
        def step_pg_restore() -> dict[str, Any]:
            with psycopg.connect(**target_admin_cfg, autocommit=True) as target_admin:
                _check_empty_and_marker(
                    target_admin, target_admin_cfg["dbname"], TARGET_MARKER,
                    "還原目標資料庫未標記為隔離可拋棄目標", "還原前目標資料庫必須維持全新空庫",
                )
            cmd = [
                state["tools"]["pg_restore"],
                "--exit-on-error",
                "--single-transaction",
                "--no-owner",
                "--host=127.0.0.1",
                f"--port={target_admin_cfg['port']}",
                "--username=postgres",
                f"--dbname={target_admin_cfg['dbname']}",
                str(dump_path),
            ]
            proc = subprocess.run(
                cmd, env=pg_subprocess_env(target_admin_cfg["password"]),
                capture_output=True, text=True, timeout=120,
            )
            detail = _sanitize_stderr(
                proc.stderr,
                (target_admin_cfg["password"], target_app_cfg["password"]),
            )
            require(proc.returncode == 0, f"pg_restore 還原失敗: {detail}" if detail else "pg_restore 還原失敗")
            return {"restored_to": target_admin_cfg["dbname"], "single_transaction": True}

        steps.run("pg_restore_target", "database", step_pg_restore)

    # 7. 核對還原後遷移、各租戶筆數與原 business operation key
    def step_verify_restore() -> dict[str, Any]:
        with psycopg.connect(**target_admin_cfg) as target_admin:
            applied = target_admin.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
            require(applied == state["migrations"], "還原後 schema_migrations 與來源不一致")
        target_snapshot = _snapshot_tenant_db(target_app_cfg, state["tenants"])
        require(target_snapshot == state["source_snapshot"], "還原後租戶筆數或業務鍵與備份來源不符")
        state["target_snapshot"] = target_snapshot
        return {"counts_match": True, "business_keys_match": True, "migrations_match": True}

    steps.run("verify_restore_counts_and_keys", "database", step_verify_restore)

    # 8. 還原後沿用 #32 ops_repository 唯讀驗證租戶隔離與受影響操作
    def step_verify_ops_queries() -> dict[str, Any]:
        tenant_a, tenant_b = state["tenants"]["tenant_a"], state["tenants"]["tenant_b"]
        with db.connect(target_app_dsn) as conn:
            conn.read_only = True
            with db.tenant_transaction(conn, tenant_a):
                stale_before = conn.execute("SELECT (now() + interval '5 minutes')::text").fetchone()[0]
                affected = ops_repository.affected_operations(
                    conn, tenant_id=tenant_a, source_kind="refund",
                    source_account=REFUND_CONNECTOR_ACCOUNT_ID, environment="MOCK",
                )
                by_key = {row["business_key"]: row for row in affected}
                require(set(by_key) == {state["refund"]["unknown_business_key"], state["refund"]["pending_business_key"]},
                        "affected_operations 退款清單不符")
                require(by_key[state["refund"]["unknown_business_key"]]["task_status"] == "UNKNOWN", "退款 UNKNOWN 狀態遺失")
                require(by_key[state["refund"]["unknown_business_key"]]["source_status"] == "UNKNOWN", "退款 UNKNOWN 來源遺失")
                require(by_key[state["refund"]["pending_business_key"]]["task_status"] == "WAITING", "退款審核中任務狀態遺失")
                require(by_key[state["refund"]["pending_business_key"]]["source_status"] == "PENDING", "退款審核中來源遺失")
                require(
                    ops_repository.affected_operations(
                        conn, tenant_id=tenant_b, source_kind="refund",
                        source_account=REFUND_CONNECTOR_ACCOUNT_ID, environment="MOCK",
                    ) == [],
                    "租戶 A 不得查見租戶 B 操作",
                )
                backlog = ops_repository.recovery_backlog(conn, tenant_id=tenant_a)
                refunds = {r["task_id"]: r["refund"] for r in backlog if r["refund"]}
                require(refunds == {r["task_id"]: r["source_status"] for r in affected},
                        "還原後積壓與退款來源不一致")
                require(not ops_repository.recovery_backlog(conn, tenant_id=tenant_b),
                        "跨租戶積壓清單未隔離")
                alerts = _verify_restore_alerts(conn, tenant_a, stale_before, state["expected_alerts"][tenant_a])
            with db.tenant_transaction(conn, tenant_b):
                require(
                    ops_repository.affected_operations(
                        conn, tenant_id=tenant_a, source_kind="refund",
                        source_account=REFUND_CONNECTOR_ACCOUNT_ID, environment="MOCK",
                    ) == [],
                    "租戶 B 不得查見租戶 A 操作",
                )
                _verify_restore_alerts(conn, tenant_b, stale_before, state["expected_alerts"][tenant_b])
        return {
            "backlog_rows": len(backlog),
            "affected_refund_rows": len(affected),
            "overdue_reconciliation": len(alerts["overdue_reconciliation"]),
            "stuck_publications": len(alerts["stuck_publications"]),
        }

    steps.run("verify_rls_and_affected_operations", "database", step_verify_ops_queries)

    # 9. 還原後以新連線核對兩租戶同業務鍵的計費歷史各自完整、互不可見，並重播兩次驗證冪等與衝突拒絕
    def step_verify_billing() -> dict[str, Any]:
        billing_state = state["billing"]
        key = billing_state["business_key"]
        tenant_a, tenant_b = state["tenants"]["tenant_a"], state["tenants"]["tenant_b"]

        with db.connect(target_app_dsn) as conn:
            for label, tenant_id in (("tenant_a", tenant_a), ("tenant_b", tenant_b)):
                expected = billing_state[label]
                with db.tenant_transaction(conn, tenant_id):
                    rows = conn.execute(
                        """SELECT id::text, contract_version_id::text, business_key,
                                  amount_minor_units, currency, currency_scale_ref
                           FROM business_fee_charge WHERE tenant_id = %s""",
                        (tenant_id,),
                    ).fetchall()
                    require(
                        rows == [(
                            expected["fee_id"], expected["contract_version_id"], key,
                            expected["amount_minor_units"], expected["currency"], expected["currency_scale_ref"],
                        )],
                        f"{label} 還原後計費記錄、契約版本或金額不符",
                    )

            # 互不可見：business_key 並非全域唯一（僅 (tenant_id, operation, business_key) 唯一），
            # 兩租戶各自都有一筆同業務鍵的列；若不靠 app.tenant_id 的 RLS 過濾，僅憑業務鍵查詢
            # 會看到兩筆。這裡刻意不在 WHERE 子句加 tenant_id，讓 RLS 是唯一的過濾邊界。
            with db.tenant_transaction(conn, tenant_a):
                require(
                    conn.execute(
                        "SELECT count(*) FROM business_fee_charge WHERE business_key = %s", (key,),
                    ).fetchone()[0] == 1,
                    "租戶 A 不得查見租戶 B 計費記錄",
                )
            with db.tenant_transaction(conn, tenant_b):
                require(
                    conn.execute(
                        "SELECT count(*) FROM business_fee_charge WHERE business_key = %s", (key,),
                    ).fetchone()[0] == 1,
                    "租戶 B 不得查見租戶 A 計費記錄",
                )

            # 重播 1（新連線、同鍵同內容）：維持原計費，不新增列。
            with db.tenant_transaction(conn, tenant_a):
                same_payload = {"business_key": key, "amount_minor_units": billing_state["tenant_a"]["amount_minor_units"]}
                replay_same = billing.record_business_fee(
                    conn, fee_id=str(uuid4()), tenant_id=tenant_a,
                    contract_version_id=billing_state["tenant_a"]["contract_version_id"],
                    business_key=key, request_hash=request_hash(same_payload),
                    usage_kind="CASE", usage_quantity=1, unit="case",
                    amount_minor_units=billing_state["tenant_a"]["amount_minor_units"], currency="TWD",
                    currency_scale_ref=billing_state["tenant_a"]["currency_scale_ref"], occurred_at=T_REPLAY_1,
                    evidence={"rehearsal": "FV1-RECOVERY-CANARY-DEV-15", "replay": 1},
                )
                require(str(replay_same["id"]) == billing_state["tenant_a"]["fee_id"], "同鍵同內容重播應回傳原計費")

        # 重播 2（另一條新連線、同鍵異內容）：必須拒絕，不得影響原計費。
        with db.connect(target_app_dsn) as conn2, db.tenant_transaction(conn2, tenant_a):
            different_payload = {
                "business_key": key, "amount_minor_units": billing_state["tenant_a"]["amount_minor_units"] + 1,
            }
            try:
                billing.record_business_fee(
                    conn2, fee_id=str(uuid4()), tenant_id=tenant_a,
                    contract_version_id=billing_state["tenant_a"]["contract_version_id"],
                    business_key=key, request_hash=request_hash(different_payload),
                    usage_kind="CASE", usage_quantity=1, unit="case",
                    amount_minor_units=billing_state["tenant_a"]["amount_minor_units"] + 1, currency="TWD",
                    currency_scale_ref=billing_state["tenant_a"]["currency_scale_ref"], occurred_at=T_REPLAY_2,
                    evidence={"rehearsal": "FV1-RECOVERY-CANARY-DEV-15", "replay": 2},
                )
                raise AssertionError("同鍵異內容計費重播應被拒絕")
            except IdempotencyConflict:
                pass

        with db.connect(target_app_dsn) as conn3, db.tenant_transaction(conn3, tenant_a):
            unchanged = conn3.execute(
                "SELECT id::text, amount_minor_units FROM business_fee_charge WHERE tenant_id = %s AND business_key = %s",
                (tenant_a, key),
            ).fetchall()
            require(
                unchanged == [(billing_state["tenant_a"]["fee_id"], billing_state["tenant_a"]["amount_minor_units"])],
                "計費重播衝突後原資料遭改動",
            )

        return {
            "tenant_a_fee_id": billing_state["tenant_a"]["fee_id"],
            "tenant_b_fee_id": billing_state["tenant_b"]["fee_id"],
            "replay_same_content_kept_original": True,
            "replay_conflicting_content_rejected": True,
            "original_unchanged_after_conflict": True,
        }

    billing_replay_result = steps.run("verify_billing_restore_and_replay", "database", step_verify_billing)

    # 10. 還原後逐筆核對對話收件投影（inbox、thread、session、event 及關聯識別碼），
    #     並以新連線對同主線兩筆訊息各自的來源事件重播兩次驗證冪等、無新增 canonical event 或重複回覆派送
    def step_verify_conversation() -> dict[str, Any]:
        from services.conversations.ingress import receive_verified_text_inbound

        conversation_state = state["conversation"]
        tenant_a, tenant_b = state["tenants"]["tenant_a"], state["tenants"]["tenant_b"]
        replay_outcomes: dict[str, list[str]] = {"tenant_a": [], "tenant_b": []}

        with db.connect(target_app_dsn) as conn:
            for label, tenant_id in (("tenant_a", tenant_a), ("tenant_b", tenant_b)):
                seeded = conversation_state[label]
                with db.tenant_transaction(conn, tenant_id):
                    _verify_conversation_restore_identity(conn, tenant_id=tenant_id, seeded=seeded, label=label)

            for label, tenant_id in (("tenant_a", tenant_a), ("tenant_b", tenant_b)):
                seeded = conversation_state[label]
                for message in seeded["messages"]:
                    for replay_now in (T_REPLAY_1, T_REPLAY_2):
                        with db.connect(target_app_dsn) as replay_conn:
                            verifier = _build_text_verifier(
                                tenant_id=tenant_id, account_id=seeded["account_id"],
                                thread_id=seeded["thread_id"], conversation_id=seeded["conversation_id"],
                                session_id=seeded["session_id"], actor_id=REHEARSAL_ACTOR,
                                source_event_id=message["source_event_id"], text=message["text"], now=T_DISPATCH,
                            )
                            acks: list[str] = []
                            result = receive_verified_text_inbound(
                                replay_conn, verifier=verifier,
                                raw_event={"opaque": f"rehearsal-conversation-{label}-replay"},
                                resolver=_NoOpContinuationResolver(), inbox_event_id=str(uuid4()),
                                processed_at=replay_now, acknowledge=lambda r: acks.append(r.outcome),
                                event_id=str(uuid4()), canonical_projection=True,
                            )
                        require(result.receipt.outcome == "DUPLICATE" and acks == ["DUPLICATE"],
                                f"{label} 重播來源事件 {message['source_event_id']} 應回傳 DUPLICATE")
                        require(result.receipt.inbox_event_id == message["inbox_event_id"],
                                f"{label} 重播改變了原收件識別碼")
                        replay_outcomes[label].append(result.receipt.outcome)

                with db.tenant_transaction(conn, tenant_id):
                    _verify_conversation_replay_integrity(conn, tenant_id=tenant_id, seeded=seeded, label=label)

        return {
            "source_event_ids": [CONVERSATION_SOURCE_EVENT_ID, CONVERSATION_SOURCE_EVENT_ID_2],
            "tenant_a_event_ids": [m["event_id"] for m in conversation_state["tenant_a"]["messages"]],
            "tenant_b_event_ids": [m["event_id"] for m in conversation_state["tenant_b"]["messages"]],
            "replay_outcomes": replay_outcomes,
            "replay_kept_original_no_new_event": True,
            "replay_no_duplicate_dispatch": True,
            "cross_tenant_isolated": True,
        }

    conversation_replay_result = steps.run(
        "verify_conversation_projection_restore_and_replay", "database", step_verify_conversation,
    )

    # 11. 程序重啟後對 UNKNOWN 先唯讀查核（只連 target_db，全新服務實例）
    def step_restart_reconcile() -> dict[str, Any]:
        recorder.phase = "restart_first_check"
        tenant_a = state["tenants"]["tenant_a"]
        fresh_fulfillment = FulfillmentService(
            booking_mock, catalog=state["booking_catalog"], worker_connection_factory=lambda: db.connect(target_app_dsn),
        )
        fresh_pub = PublicationService()

        def _forbid_notifier() -> bool:
            raise AssertionError("UNKNOWN 通知尚未查核，禁止直接重送")

        # 9a. 驗證防重送保護
        try:
            fresh_fulfillment.dispatch_booking(
                None, tenant_id=tenant_a, task_id=state["booking"]["task_id"],
                holder="dup-booking-guard", now=T_RESTART,
            )
            raise AssertionError("UNKNOWN 訂位不應允許直接重派")
        except WorkPhaseMismatchError:
            pass

        with db.connect(target_app_dsn) as conn:
            with db.tenant_transaction(conn, tenant_a):
                require(
                    execution_repository.claim_new_task_for_dispatch(
                        conn, tenant_id=tenant_a, task_id=state["booking"]["task_id"],
                        holder="dup-claim-guard", now=T_RESTART, lease_until=T_RESTART_LEASE,
                    ) is None,
                    "UNKNOWN 訂位不應可被 claim_new_task_for_dispatch 取得",
                )
                try:
                    refund_repository.submit_refund_to_original_collector(
                        conn, tenant_id=tenant_a, refund_id=state["refund"]["unknown_refund_id"],
                        collector_account="mock-collector", connector_account_id=REFUND_CONNECTOR_ACCOUNT_ID,
                        environment="MOCK",
                    )
                    raise AssertionError("UNKNOWN 退款不應允許重送")
                except ValueError:
                    pass
                refund_repository.release_refund_reservation(
                    conn, tenant_id=tenant_a, refund_id=state["refund"]["unknown_refund_id"],
                    terminal_state="FAILED",
                )
                replayed_unknown = refund_repository.reserve_refund(
                    conn, tenant_id=tenant_a, payment_id=state["refund"]["payment_id"],
                    refund_id=str(uuid4()), business_key=state["refund"]["unknown_business_key"],
                    amount_minor_units=300, currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
                )
                require(replayed_unknown["state"] == "UNKNOWN", "UNKNOWN 退款不得被 release 釋放或改變狀態")

                for pid in (state["publication"]["unknown_pub_id"], state["publication"]["pending_pub_id"]):
                    pub_row = publication_repository.get_publication(conn, tenant_id=tenant_a, publication_id=pid)
                    try:
                        fresh_pub.retry_failed_publication(
                            conn, tenant_id=tenant_a, publication_id=pid,
                            expected_revision=pub_row["revision"], connector=ota_mock, now=T_RESTART,
                        )
                        raise AssertionError("UNKNOWN/PENDING 發布不應允許 retry")
                    except PublicationError:
                        pass

                try:
                    fresh_fulfillment.send_notification(
                        conn, tenant_id=tenant_a, work_id=state["booking"]["work_id"],
                        order_id=state["booking"]["order_id"], channel="SMS", now=T_RESTART,
                        notifier=_forbid_notifier, holder="dup-notif-guard",
                    )
                    raise AssertionError("UNKNOWN 通知不應允許重送")
                except TaskLeaseContendedError:
                    pass

            # 9b. 確認排程器依序找出所有到期任務並執行先唯讀查核
            with db.tenant_transaction(conn, tenant_a):
                due_ids = {
                    str(t["id"]) for t in execution_repository.list_tasks_due_for_reconciliation(
                        conn, tenant_id=tenant_a, now=T_RESTART,
                    )
                }
                require(
                    {
                        state["booking"]["task_id"],
                        state["refund"]["unknown_task_id"],
                        state["refund"]["pending_task_id"],
                        state["notification"]["task_id"],
                    } <= due_ids,
                    f"到期查核任務不完整: {due_ids}",
                )

        booking_reconciled = fresh_fulfillment.reconcile_booking(
            None, tenant_id=tenant_a, task_id=state["booking"]["task_id"],
            holder="booking-reconciler-restart", now=T_RESTART,
        )
        require(booking_reconciled["outcome"] == "SUCCEEDED", "訂位查核應成功")
        require(booking_reconciled["task"]["status"] == "DONE", "訂位任務應轉為 DONE")
        require(booking_reconciled["work"]["status"] == "COMPLETED", "訂位工作應轉為 COMPLETED")

        refund_u_res = _reconcile_refund_in_tx(
            target_app_dsn, tenant_id=tenant_a, work_id=state["refund"]["work_id"],
            refund_id=state["refund"]["unknown_refund_id"], task_id=state["refund"]["unknown_task_id"],
            business_key=state["refund"]["unknown_business_key"], refund_mock=refund_mock,
            holder="refund-reconciler-restart", now=T_RESTART, lease_until=T_RESTART_LEASE,
        )
        refund_p_res = _reconcile_refund_in_tx(
            target_app_dsn, tenant_id=tenant_a, work_id=state["refund"]["work_id"],
            refund_id=state["refund"]["pending_refund_id"], task_id=state["refund"]["pending_task_id"],
            business_key=state["refund"]["pending_business_key"], refund_mock=refund_mock,
            holder="refund-reconciler-restart", now=T_RESTART, lease_until=T_RESTART_LEASE,
        )

        with db.connect(target_app_dsn) as conn:
            with db.tenant_transaction(conn, tenant_a):
                pub_now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
                pub_u = publication_repository.get_publication(
                    conn, tenant_id=tenant_a, publication_id=state["publication"]["unknown_pub_id"],
                )
                pub_p = publication_repository.get_publication(
                    conn, tenant_id=tenant_a, publication_id=state["publication"]["pending_pub_id"],
                )
                intent_u = fresh_pub.claim_reconciliation(
                    conn, tenant_id=tenant_a, publication_id=pub_u["id"], expected_revision=pub_u["revision"],
                )
                intent_p = fresh_pub.claim_reconciliation(
                    conn, tenant_id=tenant_a, publication_id=pub_p["id"], expected_revision=pub_p["revision"],
                )
                token_u, token_p = pub_u["reconciliation_token"], pub_p["reconciliation_token"]

            readback_u = fresh_pub.reconcile_publication(
                tenant_id=tenant_a, intent=intent_u, reconciliation_token=token_u, connector=ota_mock, now=pub_now,
            )
            readback_p = fresh_pub.reconcile_publication(
                tenant_id=tenant_a, intent=intent_p, reconciliation_token=token_p, connector=ota_mock, now=pub_now,
            )
            with db.tenant_transaction(conn, tenant_a):
                saved_u = fresh_pub.record_connector_result(
                    conn, tenant_id=tenant_a, publication_id=intent_u.publication_id,
                    expected_revision=intent_u.expected_revision, result=readback_u, now=pub_now,
                )
                saved_p = fresh_pub.record_connector_result(
                    conn, tenant_id=tenant_a, publication_id=intent_p.publication_id,
                    expected_revision=intent_p.expected_revision, result=readback_p, now=pub_now,
                )
                require(saved_u["status"] == "LIVE" and saved_p["status"] == "PENDING", "發布查核結果不符")
                summary = publication_repository.publication_summary(
                    conn, tenant_id=tenant_a, service_version_id=state["publication"]["version_id"],
                )
                require(summary == {"LIVE": 1, "PENDING": 1}, f"發布摘要不符: {summary}")

        notif_res = _reconcile_notification_in_tx(
            target_app_dsn, tenant_id=tenant_a, work_id=state["booking"]["work_id"],
            task_id=state["notification"]["task_id"], business_key=state["notification"]["business_key"],
            notifier_mock=notifier_mock, holder="notif-reconciler-restart", now=T_RESTART, lease_until=T_RESTART_LEASE,
        )

        return {
            "writes_in_phase": recorder.count(phase="restart_first_check", kind="WRITE"),
            "reads_in_phase": recorder.count(phase="restart_first_check", kind="READ"),
            "booking_status": booking_reconciled["task"]["status"],
            "refund_unknown_status": refund_u_res["refund_state"],
            "refund_pending_status": refund_p_res["refund_state"],
            "publication_unknown_status": saved_u["status"],
            "publication_pending_status": saved_p["status"],
            "notification_status": notif_res["task"]["status"],
        }

    steps.run("restart_reconcile_first_check", "database_and_provider_mock", step_restart_reconcile)

    # 12 & 13. 兩次重播反例
    steps.run(
        "restart_replay_1", "database_and_provider_mock",
        lambda: _run_replay_checks(
            target_app_dsn, phase="replay_1", now=T_REPLAY_1,
            recorder=recorder, booking_mock=booking_mock, ota_mock=ota_mock,
            refund_mock=refund_mock, state=state,
        ),
    )
    steps.run(
        "restart_replay_2", "database_and_provider_mock",
        lambda: _run_replay_checks(
            target_app_dsn, phase="replay_2", now=T_REPLAY_2,
            recorder=recorder, booking_mock=booking_mock, ota_mock=ota_mock,
            refund_mock=refund_mock, state=state,
        ),
    )

    # 14. 驗證全體不變條件與租戶 B 未受影響
    def step_verify_invariants() -> dict[str, Any]:
        for phase in ("restart_first_check", "replay_1", "replay_2"):
            require(recorder.count(phase=phase, kind="WRITE") == 0, f"{phase} 期間出現重複外部寫入")

        restart_calls = [c for c in recorder.calls if c["phase"] == "restart_first_check"]
        for domain, bkey in (
            ("booking", state["booking"]["business_key"]),
            ("refund", state["refund"]["unknown_business_key"]),
            ("publication", state["publication"]["unknown_business_key"]),
            ("notification", state["notification"]["business_key"]),
        ):
            domain_calls = [c for c in restart_calls if c["domain"] == domain and c["business_key"] == bkey]
            require(
                bool(domain_calls) and domain_calls[0]["kind"] == "READ",
                f"{domain} 重啟首筆外部呼叫非唯讀查核: {domain_calls}",
            )

        require(len(booking_mock._store._records) == 1, "訂位模擬外部建立數不為 1")
        require(refund_mock.write_count == 2, "退款模擬外部寫入數不為 2（UNKNOWN 與 PENDING 各 1）")
        require(len(ota_mock._backend) == 2, "發布模擬外部提交數不為 2（LIVE 與 PENDING 各 1）")
        require(notifier_mock.write_count == 1, "通知模擬外部發送數不為 1")
        for domain, bkey in (
            ("booking", state["booking"]["business_key"]),
            ("refund", state["refund"]["unknown_business_key"]),
            ("refund", state["refund"]["pending_business_key"]),
            ("publication", state["publication"]["unknown_business_key"]),
            ("publication", state["publication"]["pending_business_key"]),
            ("notification", state["notification"]["business_key"]),
        ):
            require(
                recorder.count(domain=domain, business_key=bkey, kind="WRITE") == 1,
                f"{domain} ({bkey}) 外部寫入次數不為 1",
            )

        final_snapshot = _snapshot_tenant_db(target_app_cfg, state["tenants"])
        require(
            final_snapshot["counts"]["tenant_b"] == state["source_snapshot"]["counts"]["tenant_b"]
            and final_snapshot["keys"]["tenant_b"] == state["source_snapshot"]["keys"]["tenant_b"],
            "租戶 B 對照資料在還原與重啟後遭改動",
        )
        state["final_snapshot"] = final_snapshot
        return {
            "zero_duplicate_writes": True,
            "unknown_read_first_verified": True,
            "tenant_b_untouched": True,
        }

    steps.run("verify_invariants_and_tenant_b", "database_and_provider_mock", step_verify_invariants)

    restored_keys = state["target_snapshot"]["keys"]["tenant_a"]
    final_keys = state["final_snapshot"]["keys"]["tenant_a"]
    restored_tasks = {(row[1], row[2]): row[3] for row in restored_keys["execution_task"]}
    final_tasks = {(row[1], row[2]): row[3] for row in final_keys["execution_task"]}
    restored_refunds = {row[2]: row[3] for row in restored_keys["refund"]}
    final_refunds = {row[2]: row[3] for row in final_keys["refund"]}
    restored_pubs = {row[3]: row[4] for row in restored_keys["channel_publication"]}
    final_pubs = {row[3]: row[4] for row in final_keys["channel_publication"]}
    restored_fees_a = {row[2]: row for row in restored_keys["business_fee_charge"]}
    final_fees_a = {row[2]: row for row in final_keys["business_fee_charge"]}
    restored_fees_b = {row[2]: row for row in state["target_snapshot"]["keys"]["tenant_b"]["business_fee_charge"]}
    final_fees_b = {row[2]: row for row in state["final_snapshot"]["keys"]["tenant_b"]["business_fee_charge"]}
    billing_key = state["billing"]["business_key"]

    def _billing_tenant_report(label: str, restored_by_key: dict, final_by_key: dict) -> dict[str, Any]:
        seeded = state["billing"][label]
        restored_row, final_row = restored_by_key[billing_key], final_by_key[billing_key]
        return {
            "fee_id": seeded["fee_id"],
            "contract_version_id": seeded["contract_version_id"],
            "amount_minor_units": seeded["amount_minor_units"],
            "currency": seeded["currency"],
            "restored_fee_id": restored_row[0],
            "restored_amount_minor_units": restored_row[3],
            "final_fee_id": final_row[0],
            "final_amount_minor_units": final_row[3],
        }

    return {
        "mode": "offline",
        "application_ready": False,
        "rehearsal": "FV1-RECOVERY-DEV-2",
        "processes": {"source": source_pid, "reconciliation": os.getpid()},
        "upstream_task": "FV1-RECOVERY",
        "evidence_boundary": {
            "database_real": [
                "db/migrate.py 0001-0014 遷移",
                "pg_dump --format=custom 與 pg_restore --exit-on-error --single-transaction",
                "app_role RLS 跨租戶隔離與 tenant_transaction",
                "ops_repository.affected_operations 與 operational_alerts",
                "FulfillmentService / PublicationService / refund_repository / execution_repository 狀態與租約防重送",
                "billing_repository.create_contract_version / record_business_fee 的跨租戶歷史與重播",
            ],
            "provider_mock": [
                "ExperienceReservationMock（合成場次訂位）",
                "OtaDelayedPublicationMock（合成非同步渠道發布與審核）",
                "SyntheticRefundCollectorMock（合成原收款管道退款）",
                "SyntheticNotificationMock（合成簡訊通知通道）",
            ],
            "not_executed": [
                "真實供應商 API、真實金流退款、真實 OTA 與簡訊閘道",
                "正式產品應用伺服器與完整業務接續（保留於 FV1-RECOVERY）",
            ],
        },
        "isolation": {
            "source_db": source_admin_cfg["dbname"],
            "target_db": target_admin_cfg["dbname"],
            "host": "127.0.0.1",
            "port": source_admin_cfg["port"],
            "provider_mode": "offline",
            "isolated_confirmed": True,
        },
        "backup_restore": state["backup"],
        "summary": steps.summary(),
        "steps": steps.as_dicts(),
        "tenant_counts": {
            "source": state["source_snapshot"]["counts"],
            "restored": state["target_snapshot"]["counts"],
            "after_restarts": state["final_snapshot"]["counts"],
        },
        "business_keys": {
            "restored_matches_source": state["target_snapshot"]["keys"] == state["source_snapshot"]["keys"],
            "tenant_a": {
                "booking": state["booking"]["business_key"],
                "refund_unknown": state["refund"]["unknown_business_key"],
                "refund_pending": state["refund"]["pending_business_key"],
                "publication_unknown": state["publication"]["unknown_business_key"],
                "publication_pending": state["publication"]["pending_business_key"],
                "notification": state["notification"]["business_key"],
            },
            "tenant_b": {
                "refund_shared_key": "rehearsal:refund:unknown",
                "booking": "rehearsal:tenant-b:booking",
                "publication": "rehearsal:tenant-b:pub",
            },
        },
        "billing": {
            "business_key": billing_key,
            "tenant_a": _billing_tenant_report("tenant_a", restored_fees_a, final_fees_a),
            "tenant_b": _billing_tenant_report("tenant_b", restored_fees_b, final_fees_b),
            "replay": billing_replay_result,
        },
        "conversation": {
            "source_event_ids": [CONVERSATION_SOURCE_EVENT_ID, CONVERSATION_SOURCE_EVENT_ID_2],
            "tenant_a": state["conversation"]["tenant_a"],
            "tenant_b": state["conversation"]["tenant_b"],
            "replay": conversation_replay_result,
        },
        "operations": {
            "booking": {
                "business_key": state["booking"]["business_key"],
                "restored_status": restored_tasks[("booking.create", state["booking"]["business_key"])],
                "final_status": final_tasks[("booking.create", state["booking"]["business_key"])],
                "external_write_count": recorder.count(
                    domain="booking", business_key=state["booking"]["business_key"], kind="WRITE",
                ),
            },
            "refund_unknown": {
                "business_key": state["refund"]["unknown_business_key"],
                "restored_state": restored_refunds[state["refund"]["unknown_business_key"]],
                "final_state": final_refunds[state["refund"]["unknown_business_key"]],
                "external_write_count": recorder.count(
                    domain="refund", business_key=state["refund"]["unknown_business_key"], kind="WRITE",
                ),
            },
            "refund_pending": {
                "business_key": state["refund"]["pending_business_key"],
                "restored_state": restored_refunds[state["refund"]["pending_business_key"]],
                "final_state": final_refunds[state["refund"]["pending_business_key"]],
                "external_write_count": recorder.count(
                    domain="refund", business_key=state["refund"]["pending_business_key"], kind="WRITE",
                ),
            },
            "publication_unknown": {
                "business_key": state["publication"]["unknown_business_key"],
                "restored_status": restored_pubs[state["publication"]["unknown_business_key"]],
                "final_status": final_pubs[state["publication"]["unknown_business_key"]],
                "external_write_count": recorder.count(
                    domain="publication", business_key=state["publication"]["unknown_business_key"], kind="WRITE",
                ),
            },
            "publication_pending": {
                "business_key": state["publication"]["pending_business_key"],
                "restored_status": restored_pubs[state["publication"]["pending_business_key"]],
                "final_status": final_pubs[state["publication"]["pending_business_key"]],
                "external_write_count": recorder.count(
                    domain="publication", business_key=state["publication"]["pending_business_key"], kind="WRITE",
                ),
            },
            "notification": {
                "business_key": state["notification"]["business_key"],
                "restored_status": restored_tasks[("notification.send", state["notification"]["business_key"])],
                "final_status": final_tasks[("notification.send", state["notification"]["business_key"])],
                "external_write_count": recorder.count(
                    domain="notification", business_key=state["notification"]["business_key"], kind="WRITE",
                ),
            },
        },
        "provider_call_log": recorder.calls,
    }


def main() -> int:
    if len(sys.argv) != 1:
        print("不接受命令列參數，請參閱 docs/operations/full-v1-recovery.md", file=sys.stderr)
        return 2
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(offline)
    try:
        report = run_rehearsal(configuration(os.environ))
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except StartupError as exc:
        print(exc, file=sys.stderr)
    except ImportError:
        print("缺少依賴，請安裝 db/requirements.txt", file=sys.stderr)
    except Exception as exc:
        sqlstate = getattr(exc, "sqlstate", None)
        suffix = f" [SQLSTATE {sqlstate}]" if sqlstate else ""
        print(
            f"備份還原或重啟查核演練失敗 ({type(exc).__name__}{suffix})，請檢查連線、權限、工具與遷移",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())

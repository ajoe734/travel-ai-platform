"""由現有題庫夾具加上導入表與有狀態的合成文件引擎。"""
from copy import deepcopy

from connectors.ragflow import RagflowIngestionConnector
from services.onboarding.question_bank import OnboardingQuestionBank
from services.onboarding.service import Onboarding
from services.source_context import ragflow_sync as sync
from tests.full_v1.source_context import test_ragflow_sync_unit as unit
from tests.full_v1.source_context.test_question_bank import BREAKFAST, BREAKFAST_FACT, Database, Store


class OnboardingDatabase(Database):
    def __init__(self):
        super().__init__()
        self.revisions = []
        self.verticals = []

    def execute(self, sql, params=()):
        query = " ".join(sql.split()).upper()
        if query.startswith("SELECT CLOCK_TIMESTAMP()"):
            return unit._FakeCursor([(unit.BASE_TIME,)])
        if "FROM CONTEXT_FACT F JOIN SOURCE_VERSION V" in query and "JOIN SOURCE_ACCOUNT A" in query:
            return unit._FakeCursor([])
        if query.startswith("SELECT REVISION,SNAPSHOT FROM ONBOARDING_REVISION"):
            rows = [(r[2], deepcopy(r[6].obj)) for r in self.revisions if r[:2] == params]
            return unit._FakeCursor(rows[-1:])
        if query.startswith("INSERT INTO ONBOARDING_REVISION"):
            self.revisions.append(params)
            return unit._FakeCursor([])
        if query.startswith("SELECT VERSION,CONFIG FROM ONBOARDING_VERTICAL_CONFIG"):
            rows = [(r[2], deepcopy(r[5].obj)) for r in self.verticals if r[:2] == params]
            return unit._FakeCursor(rows[-1:])
        if query.startswith("INSERT INTO ONBOARDING_VERTICAL_CONFIG"):
            self.verticals.append(params)
            return unit._FakeCursor([])
        if query.startswith("SELECT DISTINCT ON (SERVICE_ID, LANGUAGE, PURPOSE, VISIBILITY)"):
            tenant, channel = params
            return unit._FakeCursor([
                (source, rev) for (t, source, rev), row in self.doc_syncs.items()
                if t == tenant and row["channel"] == channel
                and (row["index_state"] == "INDEXED" or row["revoked_at"] is not None)
            ])
        if query.startswith("SELECT INDEX_STATE, REVOKED_AT FROM RAGFLOW_DOCUMENT_SYNC"):
            row = self.doc_syncs.get(params)
            return unit._FakeCursor([(row["index_state"], row["revoked_at"])] if row else [])
        if query.startswith("SELECT SOURCE_CONTEXT_PURPOSE, REVOKED_AT"):
            row = self.doc_syncs.get(params[:3])
            return unit._FakeCursor([(row["source_context_purpose"], row["revoked_at"])]
                                    if row and row["channel"] == params[3] else [])
        if query.startswith("INSERT INTO SOURCE_VERSION"):
            tenant, source, rev, purpose = params
            old = self.source_versions[tenant, source, rev]
            assert old["purpose"] == purpose and (tenant, source, rev + 1) not in self.source_versions
            self.source_versions[tenant, source, rev + 1] = dict(old, usage="HISTORICAL_ONLY")
            return unit._FakeCursor([(rev + 1,)])
        return super().execute(sql, params)


class Merchant(Store):
    def __init__(self):
        super().__init__(OnboardingDatabase())
        self.questions["ANSWERABLE", "breakfast"] = "早餐幾點開始？"
        self.engine = unit._FakeEngine([])
        self.staged = set()
        self.target = self.stage(BREAKFAST, BREAKFAST_FACT)
        self.source = self.target["source_id"]
        self.connector = RagflowIngestionConnector(self.case._boundary(), transport=self.engine)
        self.resolved = []
        self.fail_next = False
        self.coordinator = OnboardingQuestionBank(
            read_text=self.read_text, author=self.author, label=self.label,
            observe_factory=self.observer, clock=lambda: unit.BASE_TIME,
        )
        self.api = Onboarding({}, question_bank=self.coordinator, ingestion_connector_for=self.resolve)

    def stage(self, passages, *facts, revision=1, **options):
        """登記、核准並上傳文件，停在等待對帳。"""
        source = self.record(passages, *facts, revision=revision, **options)
        self.upload(source, revision)
        target, payload = dict(source_id=source, revision=revision), self.payloads[source]
        remote = self.case._remote_doc(
            f"doc-{source}-{revision}", **target, source_revision=f"etag-v{revision}",
            service_id=self.services[source],
            source_uri=payload.source_uri, source_hash=payload.source_hash, size=payload.content_size,
            document_name=sync.build_remote_document_name(payload.document_name, self.case._op_key(**target)),
        )
        self.engine.docs[remote["id"]] = remote
        self.staged.add((source, revision))
        return target

    def resolve(self, tenant, source_id, revision):
        assert tenant == self.tenant and (source_id, revision) in self.staged
        assert self.db.info.transaction_status.name == "IDLE"
        self.resolved.append((tenant, source_id, revision))
        return self.connector

    def observer(self, session, scope, bank_scope):
        assert session is self.session and scope == self.scope
        assert self.db.info.transaction_status.name == "IDLE"
        assert bank_scope.channel == "LINE"
        return lambda request: self.observe(request, bank_scope)

    def author(self, request):
        assert self.db.info.transaction_status.name == "IDLE" and self.db.revisions
        self.asked.append(request)
        return self.questions.get((request["kind"], request["topic"]), "有提供嬰兒用品嗎？")

    def observe(self, request, *scope):
        if self.fail_next:
            self.fail_next = False
            self.observed.append(request["query_id"])
            raise TimeoutError("合成檢索暫時無法使用")
        return super().observe(request, *scope)

    def read_text(self, source):
        assert self.db.info.transaction_status.name == "IDLE"
        assert source["tenant_id"] == self.tenant
        return super().read_text(source)

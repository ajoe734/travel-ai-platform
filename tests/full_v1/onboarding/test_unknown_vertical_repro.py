"""獨立重現測試：未知業態 START 導入。

僅匯入修正前既有的公開介面（services.onboarding.service.Onboarding），
不依賴任何新增模組，以便在同一份測試檔上直接對照修正前基線失敗與修正後通過。
"""
from datetime import datetime, timezone
import json

from services.onboarding.service import Onboarding

_NOW = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)


class _FakeResult:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = [] if rows is None else list(rows)

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


def _unwrap(value):
    return json.loads(json.dumps(value.obj)) if hasattr(value, "obj") else json.loads(json.dumps(value))


class _MinimalConn:
    def __init__(self):
        self.revisions = []
        self.verticals = []

    def execute(self, sql, params=()):
        normalized = " ".join(sql.split())
        if "SELECT revision,snapshot FROM onboarding_revision" in normalized:
            tenant, channel = params
            matches = [r for r in self.revisions if r[0] == tenant and r[1] == channel]
            if not matches:
                return _FakeResult(None)
            latest = max(matches, key=lambda r: r[2])
            return _FakeResult((latest[2], _unwrap(latest[6])))
        if "INSERT INTO onboarding_revision" in normalized:
            self.revisions.append(params)
            return _FakeResult(None)
        if "SELECT version,config FROM onboarding_vertical_config" in normalized:
            tenant, key = params
            matches = [v for v in self.verticals if v[0] == tenant and v[1] == key]
            if not matches:
                return _FakeResult(None)
            latest = max(matches, key=lambda v: v[2])
            return _FakeResult((latest[2], _unwrap(latest[5])))
        if "INSERT INTO onboarding_vertical_config" in normalized:
            self.verticals.append(params)
            return _FakeResult(None)
        if "FROM context_fact f JOIN source_version v" in normalized:
            return _FakeResult(rows=[])
        if "SELECT clock_timestamp()" in normalized:
            return _FakeResult((_NOW,))
        raise AssertionError(f"Unexpected SQL in minimal conn: {normalized}")


class _FakeCtx:
    def __init__(self, tenant):
        self.tenant = tenant
        self.actor = "manager-1"
        self.conn = _MinimalConn()

    def require(self, *roles):
        return None


def test_unknown_vertical_start_reproduction():
    """未知業態 diving_school 在修正前應拋出 ValueError: 服務範圍錯誤；修正後應建立 v1 DRAFT。"""
    ctx = _FakeCtx("tenant-dive")
    api = Onboarding({})
    result = api.change(ctx, "OTA", 0, "START", services=["diving_school"], work=["faq"])
    assert result["revision"] == 1
    draft_info = result["detail"]["vertical_drafts"]["diving_school"]
    assert draft_info["version"] == "v1"
    assert draft_info["status"] == "DRAFT"
    assert draft_info["capacity_model"] is None

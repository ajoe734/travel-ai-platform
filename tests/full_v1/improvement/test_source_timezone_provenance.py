"""讓兩台模擬主機用不同的有效 TZif 解析同名別名。"""
from dataclasses import replace
from datetime import date, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from unittest.mock import MagicMock
import zoneinfo

import pytest

from services.insights import InsightService, service
from services.insights.improvement_metrics import Source, calculate_observations, calculate_periods
from services.insights.observation_window import observations, phase, window

DAYS = tuple(date(2026, 1, day) for day in (1, 2, 3))
NOW = "2026-01-02T18:00:00Z"
SCOPE = dict(tenant_id="t", store_id="t", case_id="c")
BINDING = dict(tenant_id="t", case_id="c", work_id="w", proposal_id="p", revision=1,
               status="DISCUSSING")
REQUEST = dict(tenant_id="t", proposal_id="p", expected_revision=1)
KEYS = [("case", "crm")]
PLAN = dict(BINDING, decision="OBSERVE", start="2026-01-02", end="2026-01-03",
            minimum_sample=1, sources=[["case", "crm"]])
ALIASES = ("localtime", "posixrules", "posix/localtime", "right/posixrules",
           "LoCaLtImE", "POSIXRULES", "nested/path/LOCALTIME", "other/PosixRules")


@pytest.fixture(params=[("UTC", 0), ("Asia/Taipei", 8)], ids=["utc", "taipei"])
def host(request, tmp_path):
    original = zoneinfo.TZPATH
    key, offset = request.param
    source = next((Path(root, key) for root in original if Path(root, key).is_file()), None)
    if source is None:
        source = files("tzdata.zoneinfo").joinpath(*key.split("/"))
    data = source.read_bytes()
    for alias in ALIASES:
        target = tmp_path / alias
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    zoneinfo.ZoneInfo.clear_cache(only_keys=ALIASES)
    try:
        zoneinfo.reset_tzpath([tmp_path])
        for alias in ALIASES:
            local = datetime.fromisoformat(NOW).astimezone(zoneinfo.ZoneInfo(alias))
            assert local.utcoffset() == timedelta(hours=offset)
        yield
    finally:
        zoneinfo.reset_tzpath(original)
        zoneinfo.ZoneInfo.clear_cache(only_keys=ALIASES)


@pytest.mark.parametrize("alias", ALIASES)
@pytest.mark.parametrize("entry", ["single", "periods", "window", "phase", "observations"])
def test_reject_loadable_alias(host, alias, entry):
    source = Source("t", "t", "crm", "1", NOW, alias, "case")
    plan = dict(PLAN, timezone=alias)
    calls = {
        "single": lambda: calculate_observations([source], start=DAYS[1], end=DAYS[2], **SCOPE),
        "periods": lambda: calculate_periods([source], boundaries=DAYS, minimum_sample=1, **SCOPE),
        "window": lambda: window(DAYS[1], DAYS[2], alias, 1, KEYS),
        "phase": lambda: phase(plan, NOW),
        "observations": lambda: observations(plan, [source], "2026-01-03T00:00:00Z"),
    }
    error = ("invalid observation period or minimum sample" if entry in ("single", "periods")
             else "INVALID_OBSERVATION_WINDOW")
    with pytest.raises(ValueError, match=f"^{error}$"):
        calls[entry]()


@pytest.mark.parametrize("alias", ALIASES)
@pytest.mark.parametrize("create", [True, False], ids=["create", "evaluate"])
def test_service_rejects_before_writes(host, alias, create, monkeypatch):
    conn, repo = MagicMock(), MagicMock()
    monkeypatch.setattr(service, "repo", repo)
    repo.lock_observation_binding.return_value = BINDING
    plan = dict(PLAN, timezone=alias)
    api = InsightService()
    if create:
        repo.observation_event.return_value = None
        with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
            api.set_observation_window(conn, **REQUEST, start=DAYS[1], end=DAYS[2],
                                       timezone=alias, source_keys=KEYS)
        conn.transaction.assert_not_called()
    else:
        repo.observation_event.side_effect = [plan, None]
        source = Source("t", "t", "crm", "1", NOW, alias, "case")
        with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
            api.evaluate_observation_window(conn, **REQUEST, now=NOW, sources=[source])
        repo.observation_event.assert_called_once()
    repo.append_discussion.assert_not_called()
    repo.create_insight.assert_not_called()
    assert plan == dict(PLAN, timezone=alias)


def test_scope_filter_precedes_timezone_validation():
    source = Source("t", "t", "crm", "1", NOW, "UTC", "case")
    foreign = replace(source, timezone="localtime")
    inputs = [replace(foreign, tenant_id="other"), replace(foreign, store_id="other"), source]
    assert calculate_periods(inputs, boundaries=DAYS, minimum_sample=1, **SCOPE) == (
        calculate_periods([source], boundaries=DAYS, minimum_sample=1, **SCOPE))

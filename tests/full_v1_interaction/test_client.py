"""直接傳遞 fetch 內容至 FV1-APP WSGI 函式，沿用記憶體 repository，無網路服務。"""
import json
from pathlib import Path
import re
import subprocess

import pytest

from tests.full_v1.application.test_http_entrypoint import app, call, proposal
from tests.full_v1.workbench import test_timeline_projection as projected


HERE = Path(__file__).parent
BROWSER_SERVER = HERE.parent / "full_v1_browser/server.mjs"


def test_application_client():
    target = app()
    with subprocess.Popen(["node", HERE / "application.mjs"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as proc:
        try:
            print(json.dumps(proposal()), file=proc.stdin, flush=True)
            for line in proc.stdout:
                token, path, options = json.loads(line)
                headers = {"HTTP_" + key.replace("-", "_").upper(): value
                           for key, value in options.get("headers", {}).items()
                           if key in ("Idempotency-Key", "X-Approval-Nonce")}
                status, data, _ = call(target, options["method"], path, token=token,
                                       body=json.loads(options.get("body", "null")), headers=headers)
                print(json.dumps([status, data]), file=proc.stdin, flush=True)
            assert proc.wait(timeout=10) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


@pytest.mark.parametrize("suite", ["interaction", "thread_timeline", "thread_workbench_dom"])
def test_node_suite(suite, capsys):
    """三套 Node 測試的唯一入口。失敗、略過、待辦或沒有收集到案例都算失敗。"""
    result = subprocess.run(["node", "--test", "--test-reporter=tap", HERE / f"{suite}.test.mjs"],
                            capture_output=True, text=True, timeout=60)
    counts = {key: int(value) for key, value in re.findall(
        r"^# (tests|pass|fail|cancelled|skipped|todo) (\d+)$", result.stdout, re.M)}
    with capsys.disabled():
        print(f"\n{suite}: {counts}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert counts["tests"] > 1 and counts["pass"] == counts["tests"], result.stdout


def _assert_same_shape(actual, expected, path):
    """逐層比對鍵。任一側目前是 None 的欄位沒有內層可比。"""
    if isinstance(actual, dict) and isinstance(expected, dict):
        assert set(actual) == set(expected), path
        for key in actual:
            _assert_same_shape(actual[key], expected[key], f"{path}.{key}")


def test_browser_fixture_matches_projection():
    """瀏覽器測試的合成 timeline 必須與正式投影同鍵，不得自創或漏掉欄位。"""
    script = ("const { Scenario } = await import(process.argv[1]);"
              "console.log(JSON.stringify(new Scenario().timeline()))")
    actual = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, BROWSER_SERVER.as_uri()],
                                       capture_output=True, text=True, timeout=30, check=True).stdout)
    p = projected
    expected = p.project_workbench_timeline(
        p.make_mixed_thread_11(), viewer=p.full_operator(), environment="MOCK", now=p.NOW,
        lease=p.make_lease(state="HUMAN_ACTIVE", owner=p.ref(53), handoff_attempt=p.ref(901),
                           accepted_evidence=p.ref(902), connected_evidence=p.ref(903)),
        identity_link=p.make_identity_link(), active_case=p.ref(2), active_work=p.ref(73),
        recording_access=[p.valid_recording()])

    _assert_same_shape(actual, expected, "timeline")
    for kind, group in (("channel_type", "sessions"), ("event_type", "events"), ("operation", "operations")):
        samples = {}
        for item in expected[group]:
            samples.setdefault(item[kind], []).append(item)
        assert actual[group]
        for item in actual[group]:
            for sample in samples[item[kind]]:
                _assert_same_shape(item, sample, f"{group}.{item[kind]}")
            for link in item.get("evidence_links", ()):
                current = [link for sample in samples[item[kind]] for link in sample["evidence_links"]
                           if link["schema_version"] == "1.1"]
                _assert_same_shape(link, current[0], "evidence_link")

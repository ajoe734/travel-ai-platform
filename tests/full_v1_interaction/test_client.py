"""直接傳遞 fetch 內容至 FV1-APP WSGI 函式，沿用記憶體 repository，無網路服務。"""
import json
from pathlib import Path
import subprocess

from tests.full_v1.application.test_http_entrypoint import app, call, proposal


HERE = Path(__file__).parent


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


def test_interaction_journeys():
    subprocess.run(["node", "--test", HERE / "interaction.test.mjs"], check=True, timeout=40)

"""共用對話的 WSGI 權限與失效邊界。"""
import pytest

from tests.full_v1.application.test_http_entrypoint import app, call

THREAD = "00000000-0000-4000-8000-000000000001"
PATH = f"/v1/threads/{THREAD}/"


@pytest.mark.parametrize("token,status", [(None, 401), ("partner", 403), ("traveler", 403), ("merchant", 422)])
def test_thread_requires_current_session_and_configured_runtime(token, status):
    assert call(app(), "GET", PATH + "timeline", token=token)[0] == status

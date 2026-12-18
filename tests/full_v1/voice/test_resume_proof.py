"""只替代 SQL 連線，驗證正式 repository 的寫入邊界。"""
from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import voice_repository


def issue(conn, proof):
    voice_repository.create_resume_challenge(
        conn, tenant_id=str(uuid4()), challenge_id=str(uuid4()), session_id=str(uuid4()),
        proof=proof, expires_at="infinity",
    )


@pytest.mark.parametrize("invalid", ["", " \t\r\n", "\u00a0\u3000", None, False, 1, b"x", {}],
                         ids=["empty", "ascii", "unicode", "null", "bool", "number", "bytes", "map"])
def test_invalid_proof_never_reaches_sql(invalid):
    conn = Mock()
    with pytest.raises(ValueError, match="invalid resume proof"):
        issue(conn, invalid)
    conn.execute.assert_not_called()


def test_digest_preserves_original_utf8():
    conn = Mock()
    proof = "\u3000" + str(uuid4()) + "\t"
    issue(conn, proof)
    conn.execute.assert_called_once()
    params = conn.execute.call_args.args[1]
    assert params[3] == sha256(proof.encode("utf-8")).hexdigest()

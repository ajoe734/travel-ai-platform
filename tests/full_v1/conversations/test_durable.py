"""Unit regressions for the durable adapter; SQL semantics are covered by DB acceptance."""
from __future__ import annotations

from services.conversations.durable import IdentityIds, PersistentIdentityResolver, append_verified_identity, revoke_identity
from services.conversations.identity_resolution import Message, Subject


class _Result:
    def __init__(self, one=None, many=()): self.one, self.many = one, many
    def fetchone(self): return self.one
    def fetchall(self): return self.many


class _Conn:
    def __init__(self): self.calls = []
    def execute(self, sql, args=()):
        self.calls.append((sql, args))
        if "SELECT status, proof_id" in sql:
            return _Result(("VERIFIED", "proof"))
        if "identity_link" in sql and "ORDER BY revision" in sql:
            return _Result((1,))
        if "FROM case_record" in sql: return _Result(("t", "c", 1, "BOOKING", "OPEN", 1, 0, {"actor_kind": "AI_AGENT"}, {}, None, None))
        if "case_conversation" in sql and "SELECT" in sql: return _Result((1,))
        if "order_record" in sql or "FROM work" in sql: return _Result(many=())
        return _Result((0,))


def test_persistent_resolver_rejects_conversation_or_proof_mismatch():
    subject = Subject("t", "web", "u")
    ids = IdentityIds("link", "conv", "channel", "subject", "traveler", "proof")
    resolver = PersistentIdentityResolver(_Conn(), lambda value: ids if value == subject else None)
    assert resolver.resolve(Message(subject, "e", "other", "", "", "c")) is None
    assert resolver.resolve(Message(subject, "e", "conv", "", "", "c")) is not None


def test_identity_append_requires_separate_proof(monkeypatch):
    conn = _Conn()
    subject_ids = IdentityIds("link", "conv", "channel", "subject", "traveler")
    try:
        append_verified_identity(conn, tenant_id="t", case_id="c", ids=subject_ids)
    except ValueError as exc:
        assert "proof" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("proof must not be replaced by traveler id")
    written = []
    monkeypatch.setattr("services.conversations.durable.full_v1.append_identity", lambda *args, **kwargs: written.append(args[1]))
    append_verified_identity(conn, tenant_id="t", case_id="c", ids=IdentityIds("link", "conv", "channel", "subject", "traveler", "proof"))
    assert written[0]["proof"]["id"] == "proof"
    assert written[0]["subject"]["id"] == "subject"


def test_revoke_uses_latest_locked_revision(monkeypatch):
    conn = _Conn()
    written = []
    monkeypatch.setattr("services.conversations.durable.full_v1.append_identity", lambda *args, **kwargs: written.append(args[1]))
    revoke_identity(conn, tenant_id="t", case_id="c", ids=IdentityIds("link", "conv", "channel", "subject", "traveler", "proof"), revocation_id="revoke")
    assert written[0]["status"] == "REVOKED"
    assert any("FOR UPDATE" in sql for sql, _ in conn.calls)

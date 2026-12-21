"""PostgreSQL authority for a current channel identity-link snapshot.

This reader is deliberately only an adapter for
``services.conversations.identity_link.authorize_current_link``.  It does not
interpret authorization rules, retain a grant, or perform an external effect:
it rebuilds the existing ``ChannelIdentityLink`` contract from the current
``app_role`` view immediately before that gate is called.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import ValidationError

from db.repository.conversation_repository import scope
from services.conversations.identity_link import CurrentIdentityLink, IdentityLinkDenied
from specs.full_v1.shared.thread_scope import _validate


class PostgresIdentityLinkReader:
    """Read one binding's current session, grant and latest link revision.

    A reader is intentionally bound to one submitted binding.  All binding
    identifiers are predicates in the query; RLS plus ``scope`` supplies the
    tenant and rejects an unscoped/non-``app_role`` connection.  The query
    selects the latest append-only link row rather than the grant's historical
    revision, so revocation or a later replacement cannot fall back to a
    previous ``VERIFIED`` row.
    """

    def __init__(self, conn: Any, binding: Mapping[str, Any]):
        self._conn = conn
        self._binding = binding

    def __call__(self) -> CurrentIdentityLink:
        return self.read()

    def read(self) -> CurrentIdentityLink:
        try:
            tenant, environment = scope(self._conn)
            binding = self._binding
            # Validate UUID-bearing references before PostgreSQL sees them and
            # bind the request to this app-role transaction's environment.
            _validate("Binding", binding, tenant)
            if binding["environment"] != environment:
                raise IdentityLinkDenied("binding environment")
            row = self._conn.execute(
                """SELECT clock_timestamp(),
                          g.id::text,g.session_id::text,g.case_id::text,g.conversation_id::text,
                          g.link_id::text,g.channel_identity_id::text,g.subject_id::text,
                          g.resource_id::text,g.purpose,g.challenge_id::text,g.method,
                          g.proof_id::text,g.issued_at,g.verified_at,g.challenge_expiry,g.expires_at,
                          l.revision,l.status,l.proof_id::text,l.revocation_id::text
                   FROM session_grant g
                   JOIN channel_session s ON (s.tenant_id,s.id)=(g.tenant_id,g.session_id)
                   JOIN LATERAL (
                       SELECT id,revision,status,proof_id,revocation_id
                         FROM identity_link
                        WHERE tenant_id=g.tenant_id AND id=g.link_id
                        ORDER BY revision DESC
                        LIMIT 1
                   ) l ON true
                  WHERE g.tenant_id=%s AND g.id=%s AND g.session_id=%s
                    -- A session grant cannot be replayed on a different
                    -- conversation thread, even if every other UUID happens
                    -- to be valid for the same tenant.
                    AND s.thread_id=%s
                    AND g.case_id=%s AND g.conversation_id=%s
                    AND g.channel_identity_id=%s AND g.subject_id=%s
                    AND g.resource_id=%s AND g.purpose=%s
                    -- A grant is a historical immutable record.  It is only
                    -- usable when it is itself for the latest identity-link
                    -- revision and its proof; a new VERIFIED proof is not a
                    -- renewal of an old grant.
                    AND g.revision=l.revision AND g.proof_id=l.proof_id
                    AND s.status='ACTIVE'
                    AND (s.voice_id IS NULL OR EXISTS (
                        SELECT FROM voice_session v
                         WHERE (v.tenant_id,v.id)=(s.tenant_id,s.voice_id)
                           AND v.status='ACTIVE'
                    ))""",
                (tenant, binding["identity_grant"]["id"], binding["session"]["id"],
                 binding["thread"]["id"],
                 binding["case"]["id"], binding["conversation"]["id"],
                 binding["channel_identity"]["id"], binding["subject"]["id"],
                 binding["resource"]["id"], binding["purpose"]),
            ).fetchone()
        except (KeyError, TypeError, ValueError, ValidationError):
            raise IdentityLinkDenied("identity link binding") from None
        if not row:
            raise IdentityLinkDenied("current session grant")

        (now, grant_id, session_id, case_id, conversation_id, link_id, channel_identity_id,
         subject_id, resource_id, purpose, challenge_id, method, grant_proof_id, issued_at,
         verified_at, challenge_expiry, expires_at, revision, status, proof_id,
         revocation_id) = row

        def ref(value: str) -> dict[str, str]:
            return {"tenant_id": str(tenant), "id": str(value)}

        identity: dict[str, Any] = {
            "schema_version": "1.0", "tenant_id": str(tenant), "link": ref(link_id),
            "revision": revision, "conversation": ref(conversation_id),
            "channel_identity": ref(channel_identity_id), "subject": ref(subject_id),
            "status": status,
        }
        if proof_id:
            identity["proof"] = ref(proof_id)
        if revocation_id:
            identity["revocation"] = ref(revocation_id)
        link = {
            "schema_version": "1.1", "tenant_id": str(tenant), "identity": identity,
            "challenge": {
                "schema_version": "1.1", "tenant_id": str(tenant),
                "challenge": ref(challenge_id), "conversation": ref(conversation_id),
                "channel_identity": ref(channel_identity_id), "subject": ref(subject_id),
                "method": method, "issued_at": issued_at.isoformat(),
                "verified_at": verified_at.isoformat(), "expires_at": challenge_expiry.isoformat(),
                "evidence_ref": ref(grant_proof_id),
            },
            "identity_grant": ref(grant_id), "case": ref(case_id), "resource": ref(resource_id),
            "purpose": purpose, "expires_at": expires_at.isoformat(),
            # The schema requires a timestamp.  The durable revocation record is
            # the authority; the gate only needs a non-null revoked marker.
            "revoked_at": now.isoformat() if revocation_id else None,
        }
        return CurrentIdentityLink(link=link, now=now.isoformat())


def read_current_identity_link(conn: Any, binding: Mapping[str, Any]) -> CurrentIdentityLink:
    """Convenience form for an immediate, fresh database read."""
    return PostgresIdentityLinkReader(conn, binding).read()

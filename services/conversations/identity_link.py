"""Fail-closed resource checks for a current ``ChannelIdentityLink``.

This module deliberately owns neither a grant store nor an identity resolver.
The caller supplies the server's current link snapshot and its trusted clock on
each use.  A binding that was valid when a draft was created consequently
cannot authorize a later submission or delivery after a revocation, expiry,
account switch, or revision change.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from jsonschema import ValidationError

from db.repository.conversation_repository import scope
from specs.full_v1.shared.thread_scope import _check_identity, _time, _validate


class IdentityLinkDenied(PermissionError):
    """The current server identity snapshot does not authorize this binding."""


@dataclass(frozen=True)
class CurrentIdentityLink:
    """A snapshot and its server-provided effective time.

    ``link`` must be the existing ``ChannelIdentityLink`` contract, not a
    client-supplied contact detail or a cached reconstruction.  ``now`` is
    supplied by the authority that read the snapshot; client clocks are never
    accepted here.
    """

    link: Mapping[str, Any]
    now: str


IdentityLinkReader = Callable[[], CurrentIdentityLink]


class PostgresIdentityLinkReader:
    """Read a current grant through the app-role repository boundary.

    The reader is deliberately constructed from a server-created binding.  It
    does not look up a traveler by a telephone number, email address, display
    name, or device identifier.  Its query joins the immutable grant to the
    exact link revision and rejects it as soon as a later (including REVOKED)
    revision exists.  A caller creates a fresh reader for every submit or
    delivery boundary, inside its existing short tenant transaction.
    """

    def __init__(self, conn: Any, *, binding: Mapping[str, Any], tenant_id: str):
        self._conn = conn
        self._binding = binding
        self._tenant_id = tenant_id

    @staticmethod
    def _ref(tenant_id: str, value: Any) -> dict[str, str]:
        return {"tenant_id": tenant_id, "id": str(value)}

    @staticmethod
    def _timestamp(value: Any) -> str:
        return value.isoformat() if hasattr(value, "isoformat") else str(value)

    def read(self) -> CurrentIdentityLink:
        """Return only a currently live, exact session grant.

        ``scope`` verifies the actual RLS-bound tenant for this app-role
        transaction before any identity data is materialized.  Selecting by
        every identity and resource component makes an account switch or
        resource substitution indistinguishable from an absent grant.
        """
        tenant_id, _ = scope(self._conn)
        if tenant_id != self._tenant_id:
            raise IdentityLinkDenied("tenant scope")
        try:
            b = self._binding
            row = self._conn.execute(
                """SELECT g.id,g.link_id,g.revision,g.conversation_id,g.channel_identity_id,
                          g.subject_id,g.case_id,g.resource_id,g.purpose,g.challenge_id,g.method,
                          g.issued_at,g.verified_at,g.challenge_expiry,g.expires_at,g.proof_id,
                          s.thread_id,statement_timestamp()
                     FROM session_grant g
                     JOIN identity_link l
                       ON (l.tenant_id,l.id,l.revision)=(g.tenant_id,g.link_id,g.revision)
                     JOIN channel_session s
                       ON (s.tenant_id,s.id)=(g.tenant_id,g.session_id)
                     JOIN thread_case c
                       ON (c.tenant_id,c.thread_id,c.case_id)=(s.tenant_id,s.thread_id,g.case_id)
                    WHERE g.tenant_id=%s AND g.id=%s AND g.session_id=%s
                      AND g.case_id=%s AND g.conversation_id=%s
                      AND g.channel_identity_id=%s AND g.subject_id=%s
                      AND g.resource_id=%s AND g.purpose=%s AND s.thread_id=%s
                      AND l.status='VERIFIED' AND l.proof_id=g.proof_id
                      AND g.verified_at<=statement_timestamp() AND g.expires_at>statement_timestamp()
                      AND NOT EXISTS (SELECT FROM identity_link n
                                      WHERE n.tenant_id=l.tenant_id AND n.id=l.id
                                        AND n.revision>l.revision)""",
                (tenant_id, b["identity_grant"]["id"], b["session"]["id"], b["case"]["id"],
                 b["conversation"]["id"], b["channel_identity"]["id"], b["subject"]["id"],
                 b["resource"]["id"], b["purpose"], b["thread"]["id"]),
            ).fetchone()
        except (KeyError, TypeError, ValueError):
            raise IdentityLinkDenied("identity binding") from None
        if row is None:
            raise IdentityLinkDenied("identity link is not currently authorized")
        (grant_id, link_id, revision, conversation_id, channel_identity_id, subject_id, case_id,
         resource_id, purpose, challenge_id, method, issued_at, verified_at, challenge_expiry,
         expires_at, proof_id, _thread_id, now) = row
        identity = {
            "schema_version": "1.0", "tenant_id": tenant_id,
            "link": self._ref(tenant_id, link_id), "revision": revision,
            "conversation": self._ref(tenant_id, conversation_id),
            "channel_identity": self._ref(tenant_id, channel_identity_id),
            "subject": self._ref(tenant_id, subject_id), "status": "VERIFIED",
            "proof": self._ref(tenant_id, proof_id),
        }
        link = {
            "schema_version": "1.1", "tenant_id": tenant_id, "identity": identity,
            "challenge": {
                "schema_version": "1.1", "tenant_id": tenant_id,
                "challenge": self._ref(tenant_id, challenge_id),
                "conversation": self._ref(tenant_id, conversation_id),
                "channel_identity": self._ref(tenant_id, channel_identity_id),
                "subject": self._ref(tenant_id, subject_id), "method": method,
                "issued_at": self._timestamp(issued_at), "verified_at": self._timestamp(verified_at),
                "expires_at": self._timestamp(challenge_expiry),
                "evidence_ref": self._ref(tenant_id, proof_id),
            },
            "identity_grant": self._ref(tenant_id, grant_id), "case": self._ref(tenant_id, case_id),
            "resource": self._ref(tenant_id, resource_id), "purpose": purpose,
            "expires_at": self._timestamp(expires_at), "revoked_at": None,
        }
        return CurrentIdentityLink(link, self._timestamp(now))


def authorize_current_link(
    binding: Mapping[str, Any], *, tenant_id: str, read_current: IdentityLinkReader,
) -> CurrentIdentityLink:
    """Read and validate the latest identity link for one restricted resource.

    The existing shared contract binds tenant, subject, channel identity,
    conversation, grant, Case, resource, purpose, link revision, verified
    challenge/evidence, revocation and validity interval.  Keeping that check
    in one place avoids a second identity interpretation in channel services.
    """
    current = read_current()
    if not isinstance(current, CurrentIdentityLink):
        raise IdentityLinkDenied("current identity snapshot")
    try:
        _validate("Binding", binding, tenant_id)
        _validate("ChannelIdentityLink", current.link, tenant_id)
        _check_identity(current.link, binding, _time(current.now))
    except (KeyError, TypeError, ValueError, ValidationError):
        raise IdentityLinkDenied("identity link is not currently authorized") from None
    return current


def submit_or_deliver(
    binding: Mapping[str, Any], *, tenant_id: str, read_current: IdentityLinkReader,
    perform: Callable[[], Any],
) -> Any:
    """Re-read authorization immediately before a submit or delivery effect.

    The callback is intentionally invoked only after a fresh successful
    authorization.  Callers use this function independently at each external
    boundary; its return value is only the callback result and no grant is
    retained between uses.
    """
    authorize_current_link(binding, tenant_id=tenant_id, read_current=read_current)
    return perform()

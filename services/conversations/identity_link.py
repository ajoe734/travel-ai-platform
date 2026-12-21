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

# Contact clues are deliberately not identity proof.  A caller that has only a
# phone number, e-mail address, display name or device correlation may ask
# public questions, but must not select a private resource by inference.
PUBLIC_IDENTITY_ACCESS = frozenset({"PUBLIC"})
PRIVATE_IDENTITY_ACCESS = frozenset({
    "ORDER", "PAYMENT", "ADDRESS", "RECORDING", "INTERNAL_NOTE",
})


def identity_challenge_state(
    challenge: Mapping[str, Any], *, tenant_id: str, now: str,
    expected: Mapping[str, Any] | None = None,
) -> str:
    """Classify one server-issued challenge without treating contact clues as proof.

    ``expected`` is the trusted channel/conversation/subject tuple.  Supplying
    an OTP or an authenticated-session assertion for another tuple is a
    mismatch, not a reusable verification.  The function has no persistence
    side effect: issuance, verification and revocation writers keep their
    append-only audit records, while every effect boundary recomputes this
    state from the current snapshot.
    """
    try:
        _validate("IdentityChallenge", challenge, tenant_id)
        instant = _time(now)
        if expected is not None and any(challenge[key] != expected[key] for key in
                                        ("conversation", "channel_identity", "subject")):
            return "MISMATCH"
        if instant >= _time(challenge["expires_at"]):
            return "EXPIRED"
        if challenge["verified_at"] is None or challenge["evidence_ref"] is None:
            return "ISSUED"
        if not _time(challenge["issued_at"]) <= _time(challenge["verified_at"]) < _time(challenge["expires_at"]):
            return "MISMATCH"
    except (KeyError, TypeError, ValueError, ValidationError):
        return "MISMATCH"
    return "VERIFIED"


def require_identity_access(
    access: str, *, challenge: Mapping[str, Any], tenant_id: str, now: str,
    expected: Mapping[str, Any] | None = None,
) -> None:
    """Enforce the pre-verification public-only gate.

    This is intentionally narrow: a verified challenge alone does not grant a
    resource.  Private access still requires ``authorize_current_link`` and
    its grant/case/resource/purpose binding immediately before the effect.
    """
    if access in PUBLIC_IDENTITY_ACCESS:
        return
    if access not in PRIVATE_IDENTITY_ACCESS:
        raise IdentityLinkDenied("identity access class")
    if identity_challenge_state(challenge, tenant_id=tenant_id, now=now,
                                expected=expected) != "VERIFIED":
        raise IdentityLinkDenied("unverified identity is public-only")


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

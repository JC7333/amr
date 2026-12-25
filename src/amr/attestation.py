"""Mandate attestations: a signed statement a third party checks offline.

An agent asks the registry for an attestation of its mandate (tool
``issue_mandate_attestation``) and shows it to whoever receives it: a seller, a
hospital, an insurer. The receiver checks it alone, with the registry's public key
obtained once (tool ``get_registry_public_key``), without an account and without
calling the registry: the mandate exists, who granted it, what it allows, until when,
and that it was active, along its whole delegation chain, when the attestation was
issued. When the mandate names its agent's public key, the attestation carries it
(``cnf``) and the receiver asks the agent to prove it holds the private key.

This module is the receiver's side. It reads no database and makes no network call.
See docs/mandate-attestation-spec.md.
"""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from amr.crypto.agent_key import (
    CHALLENGE_PATTERN,
    AgentKeyError,
    agent_key_from_metadata,
    cnf_claim,
    parse_agent_public_key,
    verify_agent_proof,
)
from amr.crypto.principal import (
    MANDATE_CONTEXT,
    PrincipalSignatureError,
    key_id,
    key_registration_payload,
    parse_public_key,
    parse_signature,
    verify,
)
from amr.delegation import MAX_DELEGATION_DEPTH
from amr.models.perimeter import Perimeter

ATTESTATION_TYP = "amr-attestation+jwt"
ATTESTATION_VERSION = "mandate.v1"
# EdDSA is the only algorithm accepted, in issuance and in verification.
ALGORITHM = "EdDSA"

_MANDATE_KEYS = (
    "id",
    "principal_id",
    "agent_id",
    "scope",
    "legal_basis",
    "status",
    "created_at",
    "expires_at",
    "parent_mandate_id",
    "perimeter",
    "perimeter_digest",
    "chain_hash",
    "principal_signature",
)
_LINK_KEYS = (
    "id",
    "principal_id",
    "agent_id",
    "status",
    "expires_at",
    "parent_mandate_id",
    "perimeter_digest",
)
_SIGNATURE_KEYS = ("key_id", "public_key", "signed_at")
_SIGNED_PAYLOAD_KEYS = ("signature", "payload")


class AttestationError(Exception):
    """An attestation failed a check. ``code`` is stable and machine-readable."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def registry_key_id(public_key: ed25519.Ed25519PublicKey) -> str:
    """Key identifier of the registry key: first 16 hex chars of SHA-256 of its raw bytes."""
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return hashlib.sha256(raw).hexdigest()[:16]


def claims_digest(claims: dict[str, Any]) -> str:
    """SHA-256 of the canonical JSON of the claims (kept in the issuance audit)."""
    canonical = json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _timestamp(moment: str) -> float:
    parsed = datetime.fromisoformat(moment)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _require_keys(obj: Any, keys: tuple[str, ...], what: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise AttestationError("claims_invalid", f"{what} must be an object")
    missing = [key for key in keys if key not in obj]
    if missing:
        raise AttestationError("claims_invalid", f"{what} lacks {', '.join(missing)}")
    return obj


def _perimeter_digest(perimeter: Any) -> str | None:
    if perimeter is None:
        return None
    try:
        return Perimeter.model_validate(perimeter).digest()
    except ValueError as exc:
        raise AttestationError("claims_invalid", "perimeter is not a valid perimeter") from exc


def _check_principal_signature(mandate: dict[str, Any]) -> bool:
    """Check the principal signature block; return True if it was re-checked here.

    The key must always match its key id. When the attestation carries the signed
    payload (issued with include_principal_payload), the receiver re-checks, without
    trusting the registry: the Ed25519 signature over the payload, the key's proof of
    possession when present, and that the payload names this principal, agent, scope,
    legal basis, parent, signed_at and duration (and, for a root mandate, this exact
    perimeter). Without the payload, the signature is vouched for by the registry only.
    """
    block = _require_keys(mandate["principal_signature"], _SIGNATURE_KEYS, "principal_signature")
    try:
        public_key_raw = parse_public_key(block["public_key"])
    except PrincipalSignatureError as exc:
        raise AttestationError("principal_signature_invalid", exc.code) from exc
    if key_id(public_key_raw) != block["key_id"]:
        raise AttestationError("principal_signature_invalid", "key_id does not match key")
    if not any(key in block for key in _SIGNED_PAYLOAD_KEYS):
        return False
    _require_keys(block, _SIGNED_PAYLOAD_KEYS, "principal_signature")
    try:
        signature_raw = parse_signature(block["signature"])
    except PrincipalSignatureError as exc:
        raise AttestationError("principal_signature_invalid", exc.code) from exc
    payload_text = block["payload"]
    if not isinstance(payload_text, str) or not verify(
        public_key_raw, payload_text.encode("utf-8"), signature_raw
    ):
        raise AttestationError("principal_signature_invalid", "signature does not verify")
    proof = block.get("key_proof_signature")
    if proof is not None:
        try:
            proof_raw = parse_signature(proof)
        except PrincipalSignatureError as exc:
            raise AttestationError("principal_signature_invalid", exc.code) from exc
        registration = key_registration_payload(mandate["principal_id"], block["public_key"])
        if not verify(public_key_raw, registration, proof_raw):
            raise AttestationError("principal_signature_invalid", "key proof does not verify")
    try:
        payload = json.loads(payload_text)
    except ValueError as exc:
        raise AttestationError("principal_signature_invalid", "payload is not JSON") from exc
    if not isinstance(payload, dict):
        raise AttestationError("principal_signature_invalid", "payload is not an object")
    expected = {
        "context": MANDATE_CONTEXT,
        "principal_id": mandate["principal_id"],
        "agent_id": mandate["agent_id"],
        "scope": mandate["scope"],
        "legal_basis": mandate["legal_basis"],
        "parent_mandate_id": mandate["parent_mandate_id"],
        "signed_at": block["signed_at"],
    }
    if mandate["parent_mandate_id"] is None:
        expected["perimeter"] = mandate["perimeter"]
    for field, value in expected.items():
        if payload.get(field) != value:
            raise AttestationError(
                "principal_signature_invalid", f"signed {field} differs from the mandate"
            )
    duration = payload.get("duration_hours")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        raise AttestationError("principal_signature_invalid", "signed duration missing")
    try:
        granted = _timestamp(mandate["expires_at"]) - _timestamp(mandate["created_at"])
    except (TypeError, ValueError) as exc:
        raise AttestationError("claims_invalid", "created_at is not ISO 8601") from exc
    if abs(granted - timedelta(hours=duration).total_seconds()) > 1:
        raise AttestationError(
            "principal_signature_invalid", "signed duration differs from the mandate"
        )
    return True


def _agent_key(claims: dict[str, Any]) -> str | None:
    """The agent key the attestation is bound to (cnf claim), or None without one.

    A cnf that is present but is not exactly an Ed25519 agent key is refused, never
    ignored: ignoring it would turn a bound attestation into a bearer document.
    """
    if "cnf" not in claims:
        return None
    try:
        public_key = parse_agent_public_key(claims["cnf"]["jwk"]["x"])
    except (AgentKeyError, KeyError, TypeError) as exc:
        raise AttestationError("claims_invalid", "cnf is not an Ed25519 agent key") from exc
    if claims["cnf"] != cnf_claim(public_key):
        raise AttestationError("claims_invalid", "cnf is not an Ed25519 agent key")
    return public_key


def _check_key_named_by_principal(mandate: dict[str, Any], agent_key: str | None) -> bool | None:
    """Compare the bound key with the one in the payload the principal signed.

    Call only when that payload was re-checked. None when neither names a key. A cnf the
    principal did not sign is refused. False when the principal named a key and the
    attestation carries none: a mandate created before the key was reserved, or a
    binding record deleted from the registry. The receiver decides.
    """
    metadata = json.loads(mandate["principal_signature"]["payload"]).get("metadata")
    try:
        named = agent_key_from_metadata(metadata) if isinstance(metadata, dict) else None
    except AgentKeyError:
        named = None
    if agent_key is not None and named != agent_key:
        raise AttestationError(
            "principal_signature_invalid", "signed agent_public_key differs from cnf"
        )
    return None if named is None else named == agent_key


def check_claims(claims: dict[str, Any], now: float, leeway: int = 0) -> dict[str, Any]:
    """Check the content of verified claims; return the receiver's summary or raise.

    The JWS signature must already have been verified (see verify_attestation). The
    summary always says agent_key_proven: false: only verify_attestation checks a proof.
    """
    for name in ("iss", "sub", "iat", "nbf", "exp", "jti"):
        if name not in claims:
            raise AttestationError("claims_invalid", f"missing claim {name}")
    if claims.get("amr_attestation") != ATTESTATION_VERSION:
        raise AttestationError("not_an_attestation", "amr_attestation claim missing or unknown")
    for name in ("iat", "nbf", "exp"):
        if isinstance(claims[name], bool) or not isinstance(claims[name], int):
            raise AttestationError("claims_invalid", f"{name} must be an integer")
    if claims["nbf"] > now + leeway:
        raise AttestationError("not_yet_valid", f"valid from {_iso(claims['nbf'])}")
    if claims["exp"] <= now - leeway:
        raise AttestationError("expired", f"expired at {_iso(claims['exp'])}")

    mandate = _require_keys(claims.get("amr_mandate"), _MANDATE_KEYS, "amr_mandate")
    chain = claims.get("amr_chain")
    if not isinstance(chain, list) or len(chain) > MAX_DELEGATION_DEPTH:
        raise AttestationError("claims_invalid", "amr_chain must be a list of parent mandates")
    links = [_require_keys(link, _LINK_KEYS, "amr_chain entry") for link in chain]

    if claims["sub"] != mandate["agent_id"]:
        raise AttestationError("claims_invalid", "sub differs from the mandate's agent")
    if _perimeter_digest(mandate["perimeter"]) != mandate["perimeter_digest"]:
        raise AttestationError("claims_invalid", "perimeter_digest does not match perimeter")

    # The chain must be complete and in order: mandate -> parent -> ... -> root, and
    # each mandate must have been granted by the agent of the mandate above it.
    expected_parent = mandate["parent_mandate_id"]
    delegator = mandate["principal_id"]
    for link in links:
        if link["id"] != expected_parent:
            raise AttestationError("claims_invalid", "amr_chain is incomplete or out of order")
        if link["agent_id"] != delegator:
            raise AttestationError("claims_invalid", "amr_chain link not granted by its agent")
        expected_parent = link["parent_mandate_id"]
        delegator = link["principal_id"]
    if expected_parent is not None:
        raise AttestationError("claims_invalid", "amr_chain does not reach a root mandate")

    # Active, and not expired before the attestation, at every level.
    for entry in (mandate, *links):
        if entry["status"] != "active":
            raise AttestationError("claims_invalid", f"mandate {entry['id']} is not active")
        try:
            entry_expiry = _timestamp(entry["expires_at"])
        except (TypeError, ValueError) as exc:
            raise AttestationError("claims_invalid", "expires_at is not ISO 8601") from exc
        if claims["exp"] > entry_expiry:
            raise AttestationError(
                "claims_invalid", f"attestation outlives mandate {entry['id']}"
            )

    agent_key = _agent_key(claims)
    rechecked = False
    if mandate["principal_signature"] is not None:
        rechecked = _check_principal_signature(mandate)
    matches_principal = _check_key_named_by_principal(mandate, agent_key) if rechecked else None

    signature = mandate["principal_signature"]
    return {
        "mandate_id": mandate["id"],
        "principal_id": mandate["principal_id"],
        "agent_id": mandate["agent_id"],
        "scope": mandate["scope"],
        "legal_basis": mandate["legal_basis"],
        "perimeter": mandate["perimeter"],
        "mandate_expires_at": mandate["expires_at"],
        "delegated": mandate["parent_mandate_id"] is not None,
        "delegation_chain": [
            {"mandate_id": link["id"], "principal_id": link["principal_id"],
             "agent_id": link["agent_id"]}
            for link in links
        ],
        "principal_signed": signature is not None,
        "principal_key_id": signature["key_id"] if signature is not None else None,
        "principal_signature_rechecked": rechecked,
        # did:web keys: where and when the registry saw the domain publish the key.
        # Not rechecked offline: fetch did_document_url again to see it today.
        "principal_key_domain": (
            signature.get("key_domain_proof") if signature is not None else None
        ),
        "principal_did_web_unverified": (
            bool(signature.get("did_web_unverified")) if signature is not None else False
        ),
        "agent_key_bound": agent_key is not None,
        "agent_public_key": agent_key,
        "agent_key_proven": False,
        # Null unless the principal's signed payload was re-checked here and names a key.
        "agent_key_matches_principal": matches_principal,
        "issuer": claims["iss"],
        "audience": claims.get("aud"),
        "status_checked_at": _iso(claims["iat"]),
        "attestation_expires_at": _iso(claims["exp"]),
        "jti": claims["jti"],
    }


def _load_public_key(public_key_pem: bytes | str) -> ed25519.Ed25519PublicKey:
    pem = public_key_pem.encode("ascii") if isinstance(public_key_pem, str) else public_key_pem
    try:
        key = serialization.load_pem_public_key(pem)
    except ValueError as exc:
        raise AttestationError("public_key_invalid", "not a PEM public key") from exc
    if not isinstance(key, ed25519.Ed25519PublicKey):
        raise AttestationError("public_key_invalid", "the registry key must be Ed25519")
    return key


def _check_agent_proof(
    claims: dict[str, Any],
    summary: dict[str, Any],
    agent_challenge: str | None,
    agent_proof: str | None,
    allow_unproven_agent: bool,
) -> bool:
    """Check that the agent holds the key the attestation is bound to; True if proven."""
    if (agent_challenge is None) != (agent_proof is None):
        raise AttestationError("invalid_input", "agent_challenge and agent_proof go together")
    asked = agent_challenge is not None and agent_proof is not None
    if not summary["agent_key_bound"]:
        if asked:
            raise AttestationError(
                "agent_key_not_bound", "the mandate names no agent key: nothing to prove"
            )
        return False
    if not asked:
        if allow_unproven_agent:
            return False
        raise AttestationError(
            "agent_proof_required",
            "bound to the agent's key: ask the agent to sign your challenge, then pass "
            "agent_challenge and agent_proof",
        )
    if claims.get("aud") is None:
        # A proof that names no receiver could be relayed from one receiver to another.
        raise AttestationError(
            "agent_proof_needs_audience", "ask the agent for an attestation addressed to you"
        )
    if not isinstance(agent_challenge, str) or not re.fullmatch(
        CHALLENGE_PATTERN, agent_challenge
    ):
        raise AttestationError("invalid_input", "agent_challenge must be 16 to 200 of A-Za-z0-9_-")
    try:
        proven = isinstance(agent_proof, str) and verify_agent_proof(
            summary["agent_public_key"], claims["jti"], claims["aud"], agent_challenge, agent_proof
        )
    except ValueError as exc:  # jti or aud that UTF-8 cannot encode
        raise AttestationError("claims_invalid", "jti or aud is not valid text") from exc
    if not proven:
        raise AttestationError("agent_proof_invalid", "not the agent's signature of your challenge")
    return True


def verify_attestation(
    attestation: str,
    public_key_pem: bytes | str,
    *,
    audience: str | None = None,
    issuer: str | None = None,
    now: float | None = None,
    leeway: int = 0,
    agent_challenge: str | None = None,
    agent_proof: str | None = None,
    allow_unproven_agent: bool = False,
) -> dict[str, Any]:
    """Verify a mandate attestation offline, with the registry's public key only.

    Checks, in order: the header (EdDSA only, attestation type, key id of this key),
    the Ed25519 signature, the issuer and audience when given (an attestation addressed
    to an audience is accepted only by a receiver that names that audience), the
    validity window, then the content (see check_claims), including the principal's
    own signature when the mandate carries one, and last the agent's proof.

    An attestation whose mandate names its agent's public key carries it in a cnf claim
    (RFC 7800). It is accepted only with the agent's proof that it holds the private key:
    without one the reason is agent_proof_required. Send the agent a fresh random
    challenge, used once; it signs it for this attestation and for you
    (amr.crypto.agent_key.sign_agent_proof with the attestation's jti and aud). This needs
    an attestation addressed to you (agent_proof_needs_audience). An attestation without
    cnf is a bearer document, as before.

    Args:
        attestation: The compact JWS returned by issue_mandate_attestation.
        public_key_pem: The registry's public key (PEM), from get_registry_public_key.
        audience: Who you are, if the attestation must be addressed to you.
        issuer: The registry you expect (its token_issuer), if you want it checked.
        now: Unix time to check against (default: the current time).
        leeway: Seconds of clock skew tolerated on nbf and exp.
        agent_challenge: The challenge you sent the agent (16 to 200 characters
            A-Z a-z 0-9 - _), with agent_proof. Giving both requires a bound
            attestation (else agent_key_not_bound).
        agent_proof: The agent's Ed25519 signature of it, base64url.
        allow_unproven_agent: Accept a bound attestation without a proof, to read the
            document only (an archive, a display); the summary then says
            agent_key_proven: false. Never use it to decide who is in front of you.

    Returns:
        {"valid": true, "reason": "ok", "attestation": {...summary}} or
        {"valid": false, "reason": "<code>", "detail": "..."}.
    """
    moment = datetime.now(UTC).timestamp() if now is None else now
    try:
        public_key = _load_public_key(public_key_pem)
        try:
            header = jwt.get_unverified_header(attestation)
        except jwt.InvalidTokenError as exc:
            raise AttestationError("malformed", "not a compact JWS") from exc
        if header.get("alg") != ALGORITHM:
            raise AttestationError("wrong_algorithm", "only EdDSA is accepted")
        if header.get("typ") != ATTESTATION_TYP:
            raise AttestationError("not_an_attestation", f"typ must be {ATTESTATION_TYP}")
        if header.get("kid") != registry_key_id(public_key):
            raise AttestationError("key_mismatch", "signed with another registry key")
        try:
            claims = jwt.decode(
                attestation,
                public_key,
                algorithms=[ALGORITHM],
                options={
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                    "verify_aud": False,
                    "verify_iss": False,
                },
            )
        except jwt.InvalidSignatureError as exc:
            raise AttestationError("bad_signature", "signature does not verify") from exc
        except jwt.InvalidTokenError as exc:
            raise AttestationError("malformed", str(exc)) from exc
        if issuer is not None and claims.get("iss") != issuer:
            raise AttestationError("wrong_issuer", "issued by another registry")
        token_audience = claims.get("aud")
        if token_audience is not None and token_audience != audience:
            raise AttestationError("wrong_audience", "addressed to another receiver")
        if audience is not None and token_audience is None:
            raise AttestationError("wrong_audience", "not addressed to any receiver")
        summary = check_claims(claims, moment, leeway)
        summary["agent_key_proven"] = _check_agent_proof(
            claims, summary, agent_challenge, agent_proof, allow_unproven_agent
        )
    except AttestationError as exc:
        return {"valid": False, "reason": exc.code, "detail": exc.detail}
    return {"valid": True, "reason": "ok", "attestation": summary}

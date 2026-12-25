"""Agent key binding: a mandate may name the public key of the agent it authorizes.

Without it, an action token is a bearer token: whoever holds it can present it. When the
principal writes the agent's Ed25519 public key into the mandate, the registry seals the
key into the mandate's chain hash, every action token issued under that mandate carries
it in a ``cnf`` claim (RFC 7800, a JWK of type OKP), and check_action_token asks the
agent to prove it holds the private key: the receiver sends a fresh challenge, the agent
signs it with this module's payload, and the receiver passes both to the check.
A mandate attestation carries the key too, and amr.attestation.verify_attestation checks
the same proof offline.

The key travels in the mandate metadata under the reserved key ``agent_public_key`` (32
raw Ed25519 bytes, base64url without padding), so a principal signature, when the
mandate has one, covers it; the chain hash seals its canonical form. The
registry also records it in the append-only table ``mandate_agent_keys``; only that
record binds tokens and attestations, so a mandate created before this feature, whatever
its metadata, keeps issuing the same ones as before. Mandates without the key keep their exact hash.
A key-bound mandate cannot be delegated (agent_key_delegation_unsupported): nothing yet
proves that the key holder, rather than someone with the agent's connection, asks.

What it does not do: prove who wrote or runs the agent, or what the agent does once the
check has passed. The registry never holds the agent's private key.
"""

import json
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ed25519

from amr.crypto.principal import (
    PrincipalSignatureError,
    b64url_encode,
    canonical_json,
    is_small_order,
    parse_public_key,
    parse_signature,
    verify,
)

AGENT_KEY_METADATA_KEY = "agent_public_key"
AGENT_PROOF_CONTEXT = "amr.agent_proof.v1"
CHALLENGE_PATTERN = r"^[A-Za-z0-9_-]{16,200}$"


class AgentKeyError(ValueError):
    """An agent key or proof problem, with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def parse_agent_public_key(public_key: str) -> str:
    """Return the canonical base64url form of an agent's Ed25519 public key, or raise.

    A key of small order is refused: a signature by such a "key" can be forged without
    any private key, so it would bind the token to no one.
    """
    try:
        raw = parse_public_key(public_key)
    except PrincipalSignatureError as exc:
        raise AgentKeyError(
            "agent_public_key_invalid",
            "agent_public_key must be 32 raw Ed25519 bytes in base64url",
        ) from exc
    if is_small_order(raw):
        raise AgentKeyError("agent_public_key_invalid", "agent_public_key is a weak key")
    return b64url_encode(raw)


def agent_key_from_metadata(metadata: dict[str, str]) -> str | None:
    """The agent public key requested in mandate metadata (canonical form), or None."""
    if AGENT_KEY_METADATA_KEY not in metadata:
        return None
    return parse_agent_public_key(metadata[AGENT_KEY_METADATA_KEY])


def cnf_claim(public_key: str) -> dict[str, Any]:
    """The RFC 7800 confirmation claim for an agent key (JWK, RFC 8037 OKP Ed25519)."""
    return {"jwk": {"crv": "Ed25519", "kty": "OKP", "x": public_key}}


def recorded_agent_key_intact(metadata_json: str, recorded_key: str | None) -> bool | None:
    """Whether the binding record matches the key in a stored mandate's metadata.

    None when neither names a key. False when they differ or one is missing: the record
    was added, changed or deleted after creation. A mandate created before the key was
    reserved, with a valid key as free metadata and so no record, also reads False.
    """
    try:
        metadata = json.loads(metadata_json)
        sealed = agent_key_from_metadata(metadata) if isinstance(metadata, dict) else None
    except (AgentKeyError, ValueError, TypeError):
        sealed = None
    if sealed is None and recorded_key is None:
        return None
    return sealed == recorded_key


def agent_proof_payload(jti: str, audience: str, challenge: str) -> bytes:
    """The bytes the agent signs to prove it holds the key a token is bound to.

    They name the token or attestation (jti), the receiver (audience) and the receiver's own fresh
    challenge, so a proof made for one token, receiver or challenge fits no other.
    """
    return canonical_json(
        {
            "context": AGENT_PROOF_CONTEXT,
            "jti": jti,
            "aud": audience,
            "challenge": challenge,
        }
    )


def sign_agent_proof(
    private_key: ed25519.Ed25519PrivateKey, jti: str, audience: str, challenge: str
) -> str:
    """Agent side: sign the proof payload with the agent's own key (base64url)."""
    return b64url_encode(private_key.sign(agent_proof_payload(jti, audience, challenge)))


def verify_agent_proof(
    public_key: str, jti: str, audience: str, challenge: str, proof: str
) -> bool:
    """Receiver side: True if proof is the agent key's signature of the payload."""
    try:
        raw_key = parse_public_key(public_key)
        signature = parse_signature(proof)
    except PrincipalSignatureError:
        return False
    return verify(raw_key, agent_proof_payload(jti, audience, challenge), signature)


def public_key_of(private_key: ed25519.Ed25519PrivateKey) -> str:
    """The base64url public key to write in the mandate for this agent private key."""
    return b64url_encode(private_key.public_key().public_bytes_raw())

"""Attestations bound to the agent's key: the receiver asks for the agent's proof, offline."""

import json
import shutil
import sqlite3
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from amr.attestation import ATTESTATION_TYP, registry_key_id, verify_attestation
from amr.crypto.agent_key import (
    AGENT_KEY_METADATA_KEY,
    cnf_claim,
    public_key_of,
    sign_agent_proof,
)
from amr.crypto.principal import b64url_encode, key_registration_payload
from amr.crypto.signing import generate_signing_key, load_signing_key
from amr.tools.create_mandate import create_mandate
from amr.tools.issue_mandate_attestation import (
    get_registry_public_key,
    issue_mandate_attestation,
)
from amr.tools.principal_keys import prepare_mandate_signature, register_principal_key
from amr.verify_attestation import main as cli_main
from tests._helpers import insert_mandate_directly

ROOT = Path(__file__).resolve().parent.parent
PRINCIPAL = "org:clinic"
AGENT = "agent:assistant"
RECEIVER = "seller:acme"
CHALLENGE = "c9f1d2e3a4b5c6d7e8f90a1b"
AGENT_KEY = ed25519.Ed25519PrivateKey.generate()
OTHER_KEY = ed25519.Ed25519PrivateKey.generate()
BOUND = {AGENT_KEY_METADATA_KEY: public_key_of(AGENT_KEY)}

BASE = {
    "principal_id": PRINCIPAL,
    "agent_id": AGENT,
    "scope": "Order medical supplies for the practice",
    "legal_basis_regulation": "Delegation of authority",
    "legal_basis_article": "Section 2",
    "duration_hours": 24.0,
    "allowed_actions": ["supplies.order"],
}


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv, pub = tmp_path / "registry_key.pem", tmp_path / "registry_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


async def _mandate(metadata: dict | None = BOUND, **overrides: object) -> str:
    result = json.loads(await create_mandate(**{**BASE, "metadata": metadata, **overrides}))
    assert "mandate_id" in result, result
    return result["mandate_id"]


async def _signed_mandate(metadata: dict | None) -> str:
    key = ed25519.Ed25519PrivateKey.generate()
    public = public_key_of(key)
    proof = b64url_encode(key.sign(key_registration_payload(PRINCIPAL, public)))
    assert "key_id" in json.loads(await register_principal_key(PRINCIPAL, public, proof))
    prepared = json.loads(await prepare_mandate_signature(**BASE, metadata=metadata))
    return await _mandate(
        metadata,
        principal_signature=b64url_encode(key.sign(prepared["payload"].encode("utf-8"))),
        signed_at=prepared["signed_at"],
    )


async def _issue(mandate_id: str, audience: str | None = RECEIVER, **kw: object) -> dict:
    return json.loads(await issue_mandate_attestation(mandate_id, AGENT, audience, **kw))


async def _attest(mandate_id: str, audience: str | None = RECEIVER, **kw: object) -> str:
    result = await _issue(mandate_id, audience, **kw)
    assert "attestation" in result, result
    return result["attestation"]


async def _verify(attestation: str, audience: str | None = RECEIVER, **kw: object) -> dict:
    pem = json.loads(await get_registry_public_key())["public_key_pem"]
    return verify_attestation(attestation, pem, audience=audience, **kw)


def _claims(attestation: str) -> dict:
    return jwt.decode(attestation, options={"verify_signature": False})


def _proof(attestation: str, key: ed25519.Ed25519PrivateKey = AGENT_KEY, **kw: str) -> str:
    fields = {"jti": _claims(attestation)["jti"], "audience": RECEIVER, "challenge": CHALLENGE}
    return sign_agent_proof(key, **{**fields, **kw})


def _resign(claims: dict) -> str:
    """Sign arbitrary claims with the registry key (a buggy or compromised issuer)."""
    key = load_signing_key()
    headers = {"kid": registry_key_id(key.public_key()), "typ": ATTESTATION_TYP}
    return jwt.encode(claims, key, algorithm="EdDSA", headers=headers)


def _sql(db_path: Path, statement: str, params: tuple = ()) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute("DROP TRIGGER IF EXISTS mandate_agent_keys_no_update")
        db.execute("DROP TRIGGER IF EXISTS mandate_agent_keys_no_delete")
        db.execute(statement, params)


# --- issuance ------------------------------------------------------------------------


async def test_the_attestation_carries_the_agent_key_in_cnf() -> None:
    claims = _claims(await _attest(await _mandate()))
    assert claims["cnf"] == cnf_claim(public_key_of(AGENT_KEY))


async def test_without_a_key_the_attestation_is_as_before() -> None:
    attestation = await _attest(await _mandate(None))
    assert set(_claims(attestation)) == {
        "iss", "sub", "aud", "iat", "nbf", "exp", "jti",
        "amr_attestation", "amr_mandate", "amr_chain",
    }
    result = await _verify(attestation)
    assert result["valid"] is True, result
    summary = result["attestation"]
    assert summary["agent_key_bound"] is False
    assert summary["agent_public_key"] is None
    assert summary["agent_key_proven"] is False
    assert summary["agent_key_matches_principal"] is None


async def test_free_metadata_of_an_older_mandate_does_not_bind(temp_db: Path) -> None:
    """A mandate created before the key was reserved has no record: still a bearer document."""
    mandate_id = await _mandate()
    _sql(temp_db, "DELETE FROM mandate_agent_keys")
    attestation = await _attest(mandate_id)
    assert "cnf" not in _claims(attestation)
    assert (await _verify(attestation))["valid"] is True


async def test_a_changed_binding_record_is_not_attested(temp_db: Path) -> None:
    mandate_id = await _mandate()
    _sql(temp_db, "UPDATE mandate_agent_keys SET public_key = ?", (public_key_of(OTHER_KEY),))
    result = await _issue(mandate_id)
    assert result["reason"] == "agent_key_record_mismatch"
    assert "refused_by" not in result


async def test_a_binding_record_added_afterwards_is_not_attested(temp_db: Path) -> None:
    mandate_id = await _mandate(None)
    _sql(
        temp_db,
        "INSERT INTO mandate_agent_keys (mandate_id, public_key, recorded_at) "
        "VALUES (?, ?, '2026-12-25T00:00:00+00:00')",
        (mandate_id, public_key_of(OTHER_KEY)),
    )
    assert (await _issue(mandate_id))["reason"] == "agent_key_record_mismatch"


async def test_a_sub_mandate_written_below_a_bound_mandate_is_not_attested(
    temp_db: Path,
) -> None:
    parent = await _mandate(agent_id="agent:lead", delegation_allowed=True)
    child = str(uuid4())
    await insert_mandate_directly(
        temp_db, child, principal_id="agent:lead", agent_id=AGENT, parent_mandate_id=parent
    )
    result = await _issue(child)
    assert result["reason"] == "agent_key_delegation_unsupported"
    assert result["refused_by"] == parent


# --- the receiver, offline ---------------------------------------------------------------


async def test_a_bound_attestation_without_proof_is_refused() -> None:
    result = await _verify(await _attest(await _mandate()))
    assert result["valid"] is False
    assert result["reason"] == "agent_proof_required"
    assert "attestation" not in result


async def test_a_bound_attestation_with_the_agent_proof_is_valid() -> None:
    attestation = await _attest(await _mandate())
    result = await _verify(
        attestation, agent_challenge=CHALLENGE, agent_proof=_proof(attestation)
    )
    assert result["valid"] is True, result
    summary = result["attestation"]
    assert summary["agent_key_bound"] is True
    assert summary["agent_key_proven"] is True
    assert summary["agent_public_key"] == public_key_of(AGENT_KEY)


async def test_whoever_copied_it_cannot_prove_it_with_another_key() -> None:
    attestation = await _attest(await _mandate())
    result = await _verify(
        attestation, agent_challenge=CHALLENGE, agent_proof=_proof(attestation, OTHER_KEY)
    )
    assert result["reason"] == "agent_proof_invalid"


@pytest.mark.parametrize(
    "made_for",
    [{"jti": str(uuid4())}, {"audience": "seller:other"}, {"challenge": "x" * 24}],
    ids=["another attestation", "another receiver", "another challenge"],
)
async def test_a_proof_made_for_something_else_is_refused(made_for: dict) -> None:
    attestation = await _attest(await _mandate())
    result = await _verify(
        attestation, agent_challenge=CHALLENGE, agent_proof=_proof(attestation, **made_for)
    )
    assert result["reason"] == "agent_proof_invalid"


@pytest.mark.parametrize("proof", ["", "not a signature", "A" * 86, 7])
async def test_a_malformed_proof_is_refused(proof: object) -> None:
    attestation = await _attest(await _mandate())
    result = await _verify(attestation, agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["reason"] == "agent_proof_invalid"


@pytest.mark.parametrize(
    "challenge", ["short", "x" * 201, "a space in the middle", "x" * 16 + "\n"]
)
async def test_a_challenge_out_of_format_is_refused(challenge: str) -> None:
    attestation = await _attest(await _mandate())
    proof = _proof(attestation, challenge=challenge)
    result = await _verify(attestation, agent_challenge=challenge, agent_proof=proof)
    assert result["reason"] == "invalid_input"


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("given", ["agent_challenge", "agent_proof"])
async def test_challenge_and_proof_go_together(given: str, bound: bool, allow: bool) -> None:
    attestation = await _attest(await _mandate(BOUND if bound else None))
    value = {"agent_challenge": CHALLENGE, "agent_proof": _proof(attestation)}[given]
    result = await _verify(attestation, **{given: value}, allow_unproven_agent=allow)
    assert result["reason"] == "invalid_input"


async def test_a_proof_needs_an_attestation_addressed_to_the_receiver() -> None:
    """Without aud, a proof names no receiver and could be relayed to another one."""
    attestation = await _attest(await _mandate(), audience=None)
    for audience in ("", "null", RECEIVER):
        result = await _verify(
            attestation,
            audience=None,
            agent_challenge=CHALLENGE,
            agent_proof=_proof(attestation, audience=audience),
        )
        assert result["reason"] == "agent_proof_needs_audience"


async def test_a_proof_for_an_unbound_attestation_is_not_silently_accepted() -> None:
    attestation = await _attest(await _mandate(None))
    result = await _verify(
        attestation, agent_challenge=CHALLENGE, agent_proof=_proof(attestation)
    )
    assert result["valid"] is False
    assert result["reason"] == "agent_key_not_bound"


async def test_reading_without_proof_is_explicit_and_says_so() -> None:
    attestation = await _attest(await _mandate())
    result = await _verify(attestation, allow_unproven_agent=True)
    assert result["valid"] is True, result
    assert result["attestation"]["agent_key_bound"] is True
    assert result["attestation"]["agent_key_proven"] is False


async def test_reading_without_proof_still_refuses_a_wrong_proof() -> None:
    attestation = await _attest(await _mandate())
    result = await _verify(
        attestation,
        agent_challenge=CHALLENGE,
        agent_proof=_proof(attestation, OTHER_KEY),
        allow_unproven_agent=True,
    )
    assert result["reason"] == "agent_proof_invalid"


async def test_a_stripped_cnf_breaks_the_registry_signature() -> None:
    attestation = await _attest(await _mandate())
    claims = _claims(attestation)
    del claims["cnf"]
    header, _, signature = attestation.split(".")
    body = b64url_encode(json.dumps(claims, separators=(",", ":")).encode())
    assert (await _verify(f"{header}.{body}.{signature}"))["reason"] == "bad_signature"


@pytest.mark.parametrize(
    "cnf",
    [
        None,
        {},
        "key",
        {"jwk": None},
        {"jwk": {"kty": "OKP", "crv": "Ed25519", "x": 7}},
        {"jwk": {"kty": "OKP", "crv": "X25519", "x": public_key_of(AGENT_KEY)}},
        {"jwk": {"kty": "OKP", "crv": "Ed25519", "x": public_key_of(AGENT_KEY) + "="}},
        {"jwk": {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(b"\x01" + b"\x00" * 31)}},
        {**cnf_claim(public_key_of(AGENT_KEY)), "kid": "other"},
    ],
    ids=["null", "empty", "text", "no jwk", "number", "curve", "padded", "weak key", "extra"],
)
@pytest.mark.parametrize("allow", [False, True])
async def test_a_cnf_that_is_not_an_agent_key_is_never_ignored(cnf: object, allow: bool) -> None:
    claims = _claims(await _attest(await _mandate()))
    result = await _verify(_resign({**claims, "cnf": cnf}), allow_unproven_agent=allow)
    assert result["reason"] == "claims_invalid"


async def test_a_claim_utf8_cannot_encode_is_refused_not_raised() -> None:
    claims = {**_claims(await _attest(await _mandate())), "jti": "\ud800"}
    result = await _verify(_resign(claims), agent_challenge=CHALLENGE, agent_proof="A" * 86)
    assert result["reason"] == "claims_invalid"


# --- the key the principal signed ----------------------------------------------------------


async def test_the_key_in_cnf_is_the_one_the_principal_signed() -> None:
    attestation = await _attest(await _signed_mandate(BOUND), include_principal_payload=True)
    proof = _proof(attestation)
    result = await _verify(attestation, agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is True, result
    assert result["attestation"]["agent_key_matches_principal"] is True


async def test_a_key_written_with_padding_still_matches() -> None:
    padded = {AGENT_KEY_METADATA_KEY: public_key_of(AGENT_KEY) + "="}
    attestation = await _attest(await _signed_mandate(padded), include_principal_payload=True)
    result = await _verify(attestation, allow_unproven_agent=True)
    assert result["valid"] is True, result
    assert result["attestation"]["agent_key_matches_principal"] is True


async def test_nothing_is_compared_without_the_signed_payload() -> None:
    result = await _verify(await _attest(await _signed_mandate(BOUND)), allow_unproven_agent=True)
    assert result["attestation"]["principal_signature_rechecked"] is False
    assert result["attestation"]["agent_key_matches_principal"] is None


@pytest.mark.parametrize("metadata", [BOUND, None], ids=["another key", "no key"])
async def test_a_cnf_the_principal_did_not_sign_is_refused(metadata: dict | None) -> None:
    attestation = await _attest(await _signed_mandate(metadata), include_principal_payload=True)
    forged = _resign({**_claims(attestation), "cnf": cnf_claim(public_key_of(OTHER_KEY))})
    result = await _verify(
        forged, agent_challenge=CHALLENGE, agent_proof=_proof(forged, OTHER_KEY)
    )
    assert result["reason"] == "principal_signature_invalid"


async def test_a_deleted_binding_shows_when_the_principal_signed_the_key(temp_db: Path) -> None:
    mandate_id = await _signed_mandate(BOUND)
    _sql(temp_db, "DELETE FROM mandate_agent_keys")
    result = await _verify(await _attest(mandate_id, include_principal_payload=True))
    assert result["valid"] is True, result
    assert result["attestation"]["agent_key_bound"] is False
    assert result["attestation"]["agent_key_matches_principal"] is False


async def test_a_signed_mandate_without_key_has_nothing_to_match() -> None:
    attestation = await _attest(
        await _signed_mandate({"client_ref": "C-0042"}), include_principal_payload=True
    )
    result = await _verify(attestation)
    assert result["valid"] is True, result
    assert result["attestation"]["agent_key_matches_principal"] is None


# --- the command -----------------------------------------------------------------------


async def test_the_command_asks_for_and_checks_the_proof(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    attestation = await _attest(await _mandate())
    pub = shutil.copy(tmp_path / "registry_key.pub", tmp_path / "pinned.pub")
    base = [attestation, "--public-key", str(pub), "--audience", RECEIVER]
    assert cli_main(base) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "agent_proof_required"
    asked = [*base, "--agent-challenge", CHALLENGE]
    # "=": a signature may start with "-", which argparse would read as an option.
    assert cli_main([*asked, f"--agent-proof={_proof(attestation)}"]) == 0
    assert json.loads(capsys.readouterr().out)["attestation"]["agent_key_proven"] is True
    assert cli_main([*asked, f"--agent-proof={_proof(attestation, OTHER_KEY)}"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "agent_proof_invalid"
    assert cli_main([*base, "--allow-unproven-agent"]) == 0
    assert json.loads(capsys.readouterr().out)["attestation"]["agent_key_proven"] is False


# --- what the documents say --------------------------------------------------------------


def test_the_documents_describe_the_binding() -> None:
    spec = (ROOT / "docs" / "mandate-attestation-spec.md").read_text(encoding="utf-8")
    for word in (
        "agent_proof_required", "agent_proof_invalid", "agent_proof_needs_audience",
        "agent_key_not_bound", "agent_key_record_mismatch", "agent_key_delegation_unsupported",
        "agent_key_matches_principal", "--allow-unproven-agent", "Older verifiers",
    ):
        assert word in spec, word
    for path in ("README.md", "docs/token-issuance-spec.md"):
        assert "stay bearer documents" not in (ROOT / path).read_text(encoding="utf-8")

"""Agent key binding: tokens of a mandate that names its agent's key need the agent's proof."""

import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from pydantic import ValidationError

from amr.crypto.agent_key import (
    AGENT_KEY_METADATA_KEY,
    agent_proof_payload,
    cnf_claim,
    public_key_of,
    sign_agent_proof,
    verify_agent_proof,
)
from amr.crypto.chain import compute_hash
from amr.crypto.principal import b64url_encode
from amr.crypto.signing import generate_signing_key, get_key_id, load_signing_key
from amr.db.engine import init_db
from amr.models.token import CheckTokenRequest
from amr.tools.check_action_token import check_action_token
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_action_token import issue_action_token
from tests._helpers import insert_mandate_directly

PRINCIPAL = "org:clinic"
AGENT = "agent:billing"
HELPER = "agent:helper"
AUDIENCE = "runtime://erp"
CHALLENGE = "c9f1d2e3a4b5c6d7e8f90a1b"

BASE = {
    "principal_id": PRINCIPAL,
    "agent_id": AGENT,
    "scope": "Handle supplier invoices",
    "legal_basis_regulation": "Mandate contract",
    "legal_basis_article": "Clause 1",
    "duration_hours": 24.0,
    "allowed_actions": ["invoice.*"],
}


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "test_key.pem"
    pub = tmp_path / "test_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


def _sql(db_path: Path, statement: str, params: tuple = ()) -> list:
    with sqlite3.connect(db_path) as db:
        rows = db.execute(statement, params).fetchall()
        db.commit()
    return rows


AGENT_KEY = ed25519.Ed25519PrivateKey.generate()
OTHER_KEY = ed25519.Ed25519PrivateKey.generate()


async def _mandate(key: ed25519.Ed25519PrivateKey | None = AGENT_KEY, **kw: object) -> dict:
    params: dict = {**BASE, **kw}
    if key is not None:
        params["metadata"] = {AGENT_KEY_METADATA_KEY: public_key_of(key)}
    result = json.loads(await create_mandate(**params))
    assert result.get("status") == "created", result
    return result


async def _token(mandate_id: str, agent_id: str = AGENT) -> dict:
    result = json.loads(
        await issue_action_token(
            mandate_id=mandate_id,
            agent_id=agent_id,
            action=f"pay {uuid4()}",
            audience=AUDIENCE,
            action_type="invoice.pay",
        )
    )
    assert "token" in result, result
    return result


def _claims(token: dict) -> dict:
    return jwt.decode(token["token"], options={"verify_signature": False})


async def _check(token: str, **kw: object) -> dict:
    return json.loads(await check_action_token(token, AUDIENCE, **kw))


def _resign(claims: dict) -> str:
    pem = load_signing_key().private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return jwt.encode(claims, pem, algorithm="EdDSA", headers={"kid": get_key_id(), "typ": "JWT"})


def _hash_data(row: tuple) -> dict:
    (mid, principal, agent, scope, legal, created, expires, parent, perimeter) = row
    legal_basis = json.loads(legal)
    return {
        "id": mid,
        "principal_id": principal,
        "agent_id": agent,
        "scope": scope,
        "legal_basis_regulation": legal_basis["regulation"],
        "legal_basis_article": legal_basis["article"],
        "legal_basis_jurisdiction": legal_basis["jurisdiction"],
        "duration_hours": 24.0,
        "created_at": created,
        "expires_at": expires,
        "parent_mandate_id": parent,
        "perimeter": json.loads(perimeter),
    }


def _row(db_path: Path, mandate_id: str) -> tuple:
    return _sql(
        db_path,
        "SELECT id, principal_id, agent_id, scope, legal_basis_json, created_at, "
        "expires_at, parent_mandate_id, perimeter_json FROM mandates WHERE id = ?",
        (mandate_id,),
    )[0]


# --- the mandate ---------------------------------------------------------------------


async def test_the_key_is_recorded_and_sealed_into_the_chain_hash(temp_db: Path) -> None:
    created = await _mandate()
    key = public_key_of(AGENT_KEY)
    assert created["agent_public_key"] == key
    data = _hash_data(_row(temp_db, created["mandate_id"]))
    assert compute_hash(data, "") != created["chain_hash"]
    assert compute_hash({**data, "agent_public_key": key}, "") == created["chain_hash"]
    recorded = _sql(temp_db, "SELECT mandate_id, public_key FROM mandate_agent_keys")
    assert recorded == [(created["mandate_id"], key)]


async def test_a_mandate_without_key_keeps_its_exact_hash(temp_db: Path) -> None:
    created = await _mandate(key=None)
    assert created["agent_public_key"] is None
    data = _hash_data(_row(temp_db, created["mandate_id"]))
    assert compute_hash(data, "") == created["chain_hash"]
    assert _sql(temp_db, "SELECT * FROM mandate_agent_keys") == []


async def test_a_padded_key_is_recorded_in_canonical_form(temp_db: Path) -> None:
    key = public_key_of(AGENT_KEY)
    created = json.loads(
        await create_mandate(**BASE, metadata={AGENT_KEY_METADATA_KEY: key + "="})
    )
    assert created["agent_public_key"] == key


@pytest.mark.parametrize(
    "bad",
    [
        "not a key",
        b64url_encode(bytes(31)),
        b64url_encode(bytes(32)),  # small order: anyone could sign for it
        b64url_encode(bytes([1]) + bytes(31)),  # identity point
        "",
    ],
)
async def test_a_bad_key_is_refused_and_nothing_is_written(temp_db: Path, bad: str) -> None:
    await init_db(temp_db)
    result = json.loads(await create_mandate(**BASE, metadata={AGENT_KEY_METADATA_KEY: bad}))
    assert result["code"] == "agent_public_key_invalid", result
    assert _sql(temp_db, "SELECT COUNT(*) FROM mandates") == [(0,)]


async def test_a_key_bound_mandate_cannot_be_delegated(temp_db: Path) -> None:
    # Whoever holds the agent's connection could otherwise pass the mandate on without
    # the key, to another agent or to the same agent name, and get unbound tokens.
    root = await _mandate(delegation_allowed=True, allowed_actions=["invoice.*", "agent.create"])
    for agent_id, metadata in [
        (HELPER, {}),
        (AGENT, {}),
        (HELPER, {AGENT_KEY_METADATA_KEY: public_key_of(OTHER_KEY)}),
    ]:
        child = json.loads(
            await create_mandate(
                principal_id=AGENT,
                agent_id=agent_id,
                scope="Pay invoices",
                legal_basis_regulation="Service contract",
                legal_basis_article="Clause 4",
                duration_hours=12.0,
                parent_mandate_id=root["mandate_id"],
                allowed_actions=["invoice.pay"],
                metadata=metadata,
            )
        )
        assert child["code"] == "agent_key_delegation_unsupported", child
    assert _sql(temp_db, "SELECT COUNT(*) FROM mandates") == [(1,)]


async def test_a_sub_mandate_under_an_unbound_mandate_may_name_a_key() -> None:
    root = await _mandate(
        key=None, delegation_allowed=True, allowed_actions=["invoice.*", "agent.create"]
    )
    child = json.loads(
        await create_mandate(
            principal_id=AGENT,
            agent_id=HELPER,
            scope="Pay invoices",
            legal_basis_regulation="Service contract",
            legal_basis_article="Clause 4",
            duration_hours=12.0,
            parent_mandate_id=root["mandate_id"],
            allowed_actions=["invoice.pay"],
            metadata={AGENT_KEY_METADATA_KEY: public_key_of(OTHER_KEY)},
        )
    )
    assert child.get("status") == "created", child
    token = await _token(child["mandate_id"], agent_id=HELPER)
    assert _claims(token)["cnf"] == cnf_claim(public_key_of(OTHER_KEY))
    proof = sign_agent_proof(OTHER_KEY, _claims(token)["jti"], AUDIENCE, CHALLENGE)
    result = await _check(token["token"], agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is True and result["agent_key_bound"] is True, result


async def test_a_sub_mandate_written_around_the_rule_is_refused_at_check(
    temp_db: Path,
) -> None:
    root = await _mandate(delegation_allowed=True, allowed_actions=["invoice.*", "agent.create"])
    child_id = str(uuid4())
    await insert_mandate_directly(
        temp_db,
        child_id,
        principal_id=AGENT,
        agent_id=HELPER,
        parent_mandate_id=root["mandate_id"],
        hours_until_expiry=12.0,
        perimeter_json=_sql(
            temp_db, "SELECT perimeter_json FROM mandates WHERE id = ?", (root["mandate_id"],)
        )[0][0],
    )
    token = await _token(child_id, agent_id=HELPER)
    result = await _check(token["token"])
    assert result["valid"] is False, result
    assert result["reason"] == "agent_key_delegation_unsupported", result
    assert result["refused_by"] == root["mandate_id"]


async def test_the_proof_pack_shows_the_agent_key() -> None:
    bound = await _mandate()
    free = await _mandate(key=None)
    pack = json.loads(await get_proof(bound["mandate_id"]))
    assert pack["mandate"]["agent_public_key"] == public_key_of(AGENT_KEY)
    assert pack["mandate"]["agent_key_intact"] is True
    free_pack = json.loads(await get_proof(free["mandate_id"]))["mandate"]
    assert free_pack["agent_public_key"] is None and free_pack["agent_key_intact"] is None


async def test_the_proof_pack_flags_a_deleted_or_changed_binding(temp_db: Path) -> None:
    bound = await _mandate()
    _sql(temp_db, "UPDATE mandate_agent_keys SET public_key = ?", (public_key_of(OTHER_KEY),))
    pack = json.loads(await get_proof(bound["mandate_id"]))["mandate"]
    assert pack["agent_key_intact"] is False
    _sql(temp_db, "DELETE FROM mandate_agent_keys")
    pack = json.loads(await get_proof(bound["mandate_id"]))["mandate"]
    assert pack["agent_public_key"] is None and pack["agent_key_intact"] is False


async def test_schema_version_17_is_recorded(temp_db: Path) -> None:
    await _mandate(key=None)
    assert (17,) in _sql(temp_db, "SELECT version FROM schema_version")


# --- the token -----------------------------------------------------------------------


async def test_the_token_carries_the_key_in_cnf() -> None:
    created = await _mandate()
    claims = _claims(await _token(created["mandate_id"]))
    assert claims["cnf"] == {
        "jwk": {"crv": "Ed25519", "kty": "OKP", "x": public_key_of(AGENT_KEY)}
    }


async def test_a_token_without_key_has_no_cnf_and_needs_no_proof() -> None:
    created = await _mandate(key=None)
    token = await _token(created["mandate_id"])
    assert "cnf" not in _claims(token)
    result = await _check(token["token"])
    assert result["valid"] is True and result["agent_key_bound"] is False, result
    # A proof sent for an unbound token is not needed and changes nothing.
    jti = _claims(token)["jti"]
    proof = sign_agent_proof(OTHER_KEY, jti, AUDIENCE, CHALLENGE)
    again = await _check(token["token"], agent_challenge=CHALLENGE, agent_proof=proof)
    assert again["valid"] is True and again["agent_key_bound"] is False, again


async def test_an_older_mandate_with_the_metadata_key_stays_a_bearer_mandate(
    temp_db: Path,
) -> None:
    # Before this feature the key was free metadata: only the registry's record binds.
    mandate_id = str(uuid4())
    await insert_mandate_directly(temp_db, mandate_id, agent_id=AGENT)
    _sql(
        temp_db,
        "UPDATE mandates SET metadata_json = ? WHERE id = ?",
        (json.dumps({AGENT_KEY_METADATA_KEY: public_key_of(AGENT_KEY)}), mandate_id),
    )
    token = await _token(mandate_id)
    assert "cnf" not in _claims(token)
    result = await _check(token["token"])
    assert result["valid"] is True and result["agent_key_bound"] is False, result


# --- the receiver's check -------------------------------------------------------------


async def test_a_bound_token_without_proof_is_refused() -> None:
    created = await _mandate()
    token = await _token(created["mandate_id"])
    result = await _check(token["token"])
    assert result["valid"] is False and result["reason"] == "agent_proof_required", result


async def test_a_bound_token_with_the_agent_proof_is_valid() -> None:
    created = await _mandate()
    token = await _token(created["mandate_id"])
    proof = sign_agent_proof(AGENT_KEY, _claims(token)["jti"], AUDIENCE, CHALLENGE)
    result = await _check(token["token"], agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is True and result["reason"] == "ok", result
    assert result["agent_key_bound"] is True


async def test_a_proof_by_another_key_is_refused() -> None:
    created = await _mandate()
    token = await _token(created["mandate_id"])
    proof = sign_agent_proof(OTHER_KEY, _claims(token)["jti"], AUDIENCE, CHALLENGE)
    result = await _check(token["token"], agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is False and result["reason"] == "agent_proof_invalid", result


@pytest.mark.parametrize("what", ["challenge", "audience", "jti"])
async def test_a_proof_made_for_something_else_is_refused(what: str) -> None:
    created = await _mandate()
    token = await _token(created["mandate_id"])
    jti = _claims(token)["jti"]
    args = {"challenge": CHALLENGE, "audience": AUDIENCE, "jti": jti}
    args[what] = {"challenge": CHALLENGE + "x", "audience": "runtime://other",
                  "jti": str(uuid4())}[what]
    proof = sign_agent_proof(AGENT_KEY, args["jti"], args["audience"], args["challenge"])
    result = await _check(token["token"], agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is False and result["reason"] == "agent_proof_invalid", result


async def test_a_malformed_proof_is_refused() -> None:
    created = await _mandate()
    token = await _token(created["mandate_id"])
    result = await _check(token["token"], agent_challenge=CHALLENGE, agent_proof="AAAA")
    assert result["valid"] is False and result["reason"] == "agent_proof_invalid", result


async def test_a_token_whose_cnf_names_another_key_is_refused() -> None:
    created = await _mandate()
    claims = _claims(await _token(created["mandate_id"]))
    claims["cnf"] = cnf_claim(public_key_of(OTHER_KEY))
    proof = sign_agent_proof(OTHER_KEY, claims["jti"], AUDIENCE, CHALLENGE)
    result = await _check(_resign(claims), agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is False and result["reason"] == "token_record_mismatch", result


async def test_a_bound_token_stripped_of_cnf_is_refused() -> None:
    created = await _mandate()
    claims = _claims(await _token(created["mandate_id"]))
    del claims["cnf"]
    result = await _check(_resign(claims))
    assert result["valid"] is False and result["reason"] == "token_record_mismatch", result


async def test_a_cnf_on_a_token_of_an_unbound_mandate_is_refused() -> None:
    created = await _mandate(key=None)
    claims = _claims(await _token(created["mandate_id"]))
    claims["cnf"] = cnf_claim(public_key_of(OTHER_KEY))
    proof = sign_agent_proof(OTHER_KEY, claims["jti"], AUDIENCE, CHALLENGE)
    result = await _check(_resign(claims), agent_challenge=CHALLENGE, agent_proof=proof)
    assert result["valid"] is False and result["reason"] == "token_record_mismatch", result


@pytest.mark.parametrize(
    ("challenge", "proof"),
    [(CHALLENGE, None), (None, "AAAA"), ("short", "AAAA"), ("has space in it 123", "AAAA")],
)
async def test_challenge_and_proof_input_rules(challenge: str | None, proof: str | None) -> None:
    created = await _mandate()
    token = await _token(created["mandate_id"])
    result = await _check(token["token"], agent_challenge=challenge, agent_proof=proof)
    assert result["valid"] is False and result["reason"] == "invalid_input", result
    with pytest.raises(ValidationError):
        CheckTokenRequest(
            token=CHALLENGE, audience=AUDIENCE, agent_challenge=challenge, agent_proof=proof
        )


# --- the helpers ---------------------------------------------------------------------


def test_the_proof_payload_is_canonical_json() -> None:
    assert agent_proof_payload("j", "a", "c") == (
        b'{"aud":"a","challenge":"c","context":"amr.agent_proof.v1","jti":"j"}'
    )


def test_sign_and_verify_round_trip() -> None:
    key = public_key_of(AGENT_KEY)
    proof = sign_agent_proof(AGENT_KEY, "j", "a", CHALLENGE)
    assert verify_agent_proof(key, "j", "a", CHALLENGE, proof) is True
    assert verify_agent_proof(key, "j", "a", CHALLENGE + "x", proof) is False
    assert verify_agent_proof("bad", "j", "a", CHALLENGE, proof) is False
    assert verify_agent_proof(key, "j", "a", CHALLENGE, "bad!") is False

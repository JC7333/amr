"""The health template's "Naming the agent as its publisher declares it" section, as code.

The section says a facility may use, as ``agent_id``, the identifier under which the
tool's publisher declares the agent, and what that does and does not bind: the registry
takes the identifier as written and compares it exactly, never reads the declaration,
keeps the template's perimeter, and binds tokens to the agent only through
``agent_public_key``. These tests hold the code to it.
"""

import json
import socket
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from amr.crypto.chain import compute_hash
from amr.crypto.principal import b64url_encode
from amr.crypto.signing import generate_signing_key
from amr.models.organ_decision import OrganDecision
from amr.templates import AGENT_SANTE_RGPD_ID, get_template
from amr.tools.check_action_token import check_action_token
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_action_token import issue_action_token
from amr.tools.verify_mandate import verify_mandate

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "templates" / "agent-sante-rgpd.md"
SECTION = "Naming the agent as its publisher declares it"
PRINCIPAL = "did:web:hopital-exemple.fr"
DECLARED = "https://publisher.invalid/agents/scheduling-assistant"
AUDIENCE = "https://dpi.hopital-exemple.fr"


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "registry_key.pem"
    pub = tmp_path / "registry_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


def _section(title: str) -> str:
    text = DOC.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index(f"## {title}\n")
    end = text.index("\n## ", start + 1)
    return " ".join(text[start:end].split())


def _pub(key: ed25519.Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return b64url_encode(raw)


def _args(agent_id: str = DECLARED, metadata: dict[str, str] | None = None) -> dict:
    template = get_template(AGENT_SANTE_RGPD_ID)
    decision = OrganDecision(
        body="Digital strategy committee",
        title="Use of the scheduling assistant in the outpatient department",
        decided_on="2026-10-01",
        authorized_personnel=("Head of outpatient department",),
    )
    return {
        "principal_id": PRINCIPAL,
        "agent_id": agent_id,
        "scope": template.summary,
        "legal_basis_regulation": "Decision of the digital strategy committee",
        "legal_basis_article": "Item 3",
        "duration_hours": template.default_duration_hours,
        **template.create_mandate_kwargs(organ_decision=decision, metadata=metadata),
    }


async def _created(agent_id: str = DECLARED, metadata: dict[str, str] | None = None) -> dict:
    created = json.loads(await create_mandate(**_args(agent_id, metadata)))
    assert created.get("status") == "created", created
    return created


async def _token(mandate_id: str, agent_id: str = DECLARED,
                 action_type: str = "appointment.propose") -> dict:
    return json.loads(
        await issue_action_token(
            mandate_id=mandate_id,
            agent_id=agent_id,
            action=f"{action_type} for the outpatient schedule",
            audience=AUDIENCE,
            action_type=action_type,
        )
    )


def test_section_says_what_the_registry_does_not_check() -> None:
    section = _section(SECTION)
    assert "the registry never reads the publisher's declaration" in section
    assert "A name alone binds nothing" in section
    assert "`agent_public_key`" in section
    assert "compares it character for character" in section
    assert "`verify_mandate` and `issue_action_token` answer only for that exact" in section
    assert "1 to 200 characters" in section
    assert "(`action_out_of_scope`)" in section
    # It follows the facility's page it refers to, and comes before the limits.
    text = DOC.read_text(encoding="utf-8")
    assert (
        text.index("## Publishing the mandate next to the decision")
        < text.index(f"## {SECTION}")
        < text.index("## Limits")
    )


def test_limits_repeat_that_the_declaration_is_not_checked() -> None:
    limits = _section("Limits")
    assert "does not check that a publisher declares an agent under that identifier" in limits
    assert f'section "{SECTION}"' in limits


async def test_declared_identifier_is_kept_as_written_and_sealed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed: list[tuple[dict, str]] = []

    def capture(data: dict, previous_hash: str = "") -> str:
        sealed.append((dict(data), previous_hash))
        return compute_hash(data, previous_hash)

    monkeypatch.setattr("amr.tools.create_mandate.compute_hash", capture)
    created = await _created()
    assert [data["agent_id"] for data, _ in sealed] == [DECLARED]
    proof = json.loads(await get_proof(created["mandate_id"]))
    assert proof["mandate"]["agent_id"] == DECLARED
    assert proof["mandate"]["chain_hash"] == compute_hash(*sealed[0])
    verified = json.loads(
        await verify_mandate(DECLARED, "appointment.propose", mandate_id=created["mandate_id"])
    )
    assert verified["authorized"] is True, verified


@pytest.mark.parametrize(
    "other",
    [DECLARED + "/", DECLARED.upper(), DECLARED.replace("https://", "http://")],
)
async def test_identifier_is_compared_character_for_character(other: str) -> None:
    created = await _created()
    verified = json.loads(
        await verify_mandate(other, "appointment.propose", mandate_id=created["mandate_id"])
    )
    assert verified["authorized"] is False, verified
    refused = await _token(created["mandate_id"], agent_id=other)
    assert "token" not in refused, refused
    assert refused.get("reason") == "agent_mismatch", refused


async def test_identifier_longer_than_200_characters_is_refused() -> None:
    longest = "https://publisher.invalid/" + "a" * (200 - len("https://publisher.invalid/"))
    assert len(longest) == 200
    assert "mandate_id" in await _created(longest)
    refused = json.loads(await create_mandate(**_args(longest + "a")))
    assert refused.get("status") != "created", refused
    assert "mandate_id" not in refused, refused


async def test_registry_never_reaches_the_publisher(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("the registry tried to reach the network")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    # publisher.invalid can never resolve: the mandate and its token exist anyway.
    created = await _created()
    token = await _token(created["mandate_id"])
    assert "token" in token, token


async def test_perimeter_stays_the_template_s_whatever_the_declaration_says() -> None:
    created = await _created()
    refused = await _token(created["mandate_id"], action_type="patient_record.write")
    assert "token" not in refused, refused
    assert refused.get("reason") == "action_out_of_scope", refused


async def test_name_alone_gives_a_bearer_token() -> None:
    created = await _created()
    token = await _token(created["mandate_id"])
    assert "token" in token, token
    assert "cnf" not in jwt.decode(token["token"], options={"verify_signature": False})


async def test_agent_public_key_binds_tokens_to_the_agent() -> None:
    agent_key = ed25519.Ed25519PrivateKey.generate()
    created = await _created(metadata={"agent_public_key": _pub(agent_key)})
    token = await _token(created["mandate_id"])
    assert "token" in token, token
    claims = jwt.decode(token["token"], options={"verify_signature": False})
    assert claims["cnf"]["jwk"]["x"] == _pub(agent_key)
    assert claims["sub"] == DECLARED
    proof = json.loads(await get_proof(created["mandate_id"]))
    assert proof["mandate"]["agent_public_key"] == _pub(agent_key)
    # The receiver requires the agent's proof of possession.
    checked = json.loads(await check_action_token(token["token"], AUDIENCE))
    assert checked["valid"] is False, checked
    assert checked["reason"] == "agent_proof_required", checked
    # A mandate bound to a key cannot be delegated.
    child = json.loads(
        await create_mandate(
            principal_id=DECLARED,
            agent_id="https://publisher.invalid/agents/sub-assistant",
            scope="Propose appointments",
            legal_basis_regulation="Decision of the digital strategy committee",
            legal_basis_article="Item 3",
            duration_hours=12.0,
            parent_mandate_id=created["mandate_id"],
            allowed_actions=["appointment.propose"],
        )
    )
    assert child.get("code") == "agent_key_delegation_unsupported", child

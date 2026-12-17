"""The health template's "Who signs the mandate" section, as code.

The section says who signs at a facility (a rule of practice) and what the registry
checks: the principal signature against the key registered for ``principal_id``, and
nothing about the signer's power or a delegation. These tests hold the code to it.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from amr.crypto.principal import b64url_encode, key_registration_payload
from amr.crypto.signing import generate_signing_key
from amr.models.organ_decision import OrganDecision
from amr.models.supporting_documents import SupportingDocument
from amr.templates import AGENT_SANTE_RGPD_ID, get_template
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.prepare_mandate_pdf import prepare_mandate_pdf
from amr.tools.principal_keys import register_principal_key
from amr.tools.verify_mandate import verify_mandate

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "templates" / "agent-sante-rgpd.md"
PRINCIPAL = "org:hopital-exemple"
AGENT = "agent:assistant-planification"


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


def _pieces(*, delegation: bool) -> tuple[SupportingDocument, ...]:
    pieces = [
        SupportingDocument(kind="dpo_opinion", holder="Data protection officer",
                           title="Opinion on the scheduling assistant", dated="2026-09-12"),
    ]
    if delegation:
        pieces.append(
            SupportingDocument(kind="delegation_of_signature", holder="Director",
                               title="Delegation to the head of outpatient department",
                               dated="2026-01-05")
        )
    return tuple(pieces)


def _args(*, delegation: bool = True, signed_at: str | None = None) -> dict:
    template = get_template(AGENT_SANTE_RGPD_ID)
    decision = OrganDecision(
        body="Digital strategy committee",
        title="Use of the scheduling assistant in the outpatient department",
        decided_on="2026-10-01",
        authorized_personnel=("Head of outpatient department", "Validating physician"),
    )
    args = {
        "principal_id": PRINCIPAL,
        "agent_id": AGENT,
        "scope": template.summary,
        "legal_basis_regulation": "Delegation of authority",
        "legal_basis_article": "Section 2",
        "duration_hours": template.default_duration_hours,
        **template.create_mandate_kwargs(
            organ_decision=decision, supporting_documents=_pieces(delegation=delegation)
        ),
    }
    if signed_at is not None:
        args["signed_at"] = signed_at
    return args


def _pub(key: ed25519.Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return b64url_encode(raw)


async def _register(key: ed25519.Ed25519PrivateKey) -> dict:
    proof = b64url_encode(key.sign(key_registration_payload(PRINCIPAL, _pub(key))))
    return json.loads(await register_principal_key(PRINCIPAL, _pub(key), proof))


async def _signed_with(key: ed25519.Ed25519PrivateKey, *, delegation: bool = True) -> dict:
    args = _args(delegation=delegation, signed_at=datetime.now(UTC).isoformat())
    pdf = json.loads(await prepare_mandate_pdf(**args))
    assert "error" not in pdf, pdf
    signature = b64url_encode(key.sign(pdf["payload"].encode("utf-8")))
    return json.loads(await create_mandate(**args, principal_signature=signature))


def test_section_says_it_is_practice_and_what_the_registry_does_not_check() -> None:
    section = _section("Who signs the mandate")
    assert "a rule of practice, not a rule of law" in section
    assert "the registry does not enforce it" in section
    assert "may bind the facility, or that a delegation exists" in section
    assert 'kind="dpo_opinion"' in section
    assert 'kind="delegation_of_signature"' in section
    assert "`authorized_personnel`" in section
    # It sits before the organ decision it refers to.
    text = DOC.read_text(encoding="utf-8")
    assert text.index("## Who signs the mandate") < text.index("## Decision of a body")


def test_limits_repeat_that_the_signer_power_is_not_checked() -> None:
    limits = _section("Limits")
    assert "does not check that the person who holds that key may bind the facility" in limits
    assert 'section "Who signs the mandate"' in limits


async def test_signature_by_the_registered_key_is_accepted_and_shown_valid() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    assert "key_id" in await _register(key)
    created = await _signed_with(key)
    assert "mandate_id" in created, created
    proof = json.loads(await get_proof(created["mandate_id"]))
    assert proof["chain_integrity"]["principal_signature_valid"] is True


async def test_signature_by_another_key_is_refused() -> None:
    registered = ed25519.Ed25519PrivateKey.generate()
    assert "key_id" in await _register(registered)
    created = await _signed_with(ed25519.Ed25519PrivateKey.generate())
    assert created.get("code") == "principal_signature_invalid", created


async def test_a_second_key_cannot_replace_the_first_for_an_ordinary_principal() -> None:
    first = ed25519.Ed25519PrivateKey.generate()
    assert "key_id" in await _register(first)
    second = ed25519.Ed25519PrivateKey.generate()
    refused = await _register(second)
    assert refused.get("code") == "principal_key_already_registered", refused
    created = await _signed_with(second)
    assert created.get("code") == "principal_signature_invalid", created


async def test_registry_does_not_ask_for_a_delegation() -> None:
    # The holder of the registered key signs without any delegation piece: the registry
    # accepts it, as the section says.
    key = ed25519.Ed25519PrivateKey.generate()
    assert "key_id" in await _register(key)
    created = await _signed_with(key, delegation=False)
    assert "mandate_id" in created, created


async def test_dpo_opinion_and_delegation_are_pieces_returned_to_the_receiver() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    assert "key_id" in await _register(key)
    created = await _signed_with(key)
    assert "mandate_id" in created, created
    verified = json.loads(
        await verify_mandate(AGENT, "appointment.propose", mandate_id=created["mandate_id"])
    )
    kinds = [piece["kind"] for piece in verified["supporting_documents"]]
    assert kinds == ["dpo_opinion", "delegation_of_signature"]
    decision = verified["organ_decision"]
    assert "Validating physician" in decision["authorized_personnel"]


async def test_unsigned_mandate_only_without_a_key_and_without_the_requirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("amr.config.settings.require_principal_signature", False)
    unsigned = json.loads(await create_mandate(**_args()))
    assert "mandate_id" in unsigned, unsigned
    monkeypatch.setattr("amr.config.settings.require_principal_signature", True)
    refused = json.loads(await create_mandate(**_args()))
    assert refused.get("code") == "principal_signature_required", refused


async def test_once_a_key_is_registered_every_mandate_must_be_signed() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    assert "key_id" in await _register(key)
    refused = json.loads(await create_mandate(**_args()))
    assert refused.get("code") == "principal_signature_required", refused

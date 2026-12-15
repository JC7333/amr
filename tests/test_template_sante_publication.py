"""The health template's "Publishing the mandate next to the decision" section, as code.

A facility publishes the fingerprint ``payload_sha256`` of its mandate next to the
committee's decision. A receiver must be able to recompute that value from what the
registry hands out (Proof Pack, attestation) and to see when it cannot.
"""

import base64
import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from amr import did_web
from amr.attestation import verify_attestation
from amr.crypto.principal import b64url_encode, key_registration_payload
from amr.crypto.signing import generate_signing_key
from amr.models.organ_decision import OrganDecision
from amr.models.supporting_documents import SupportingDocument
from amr.templates import AGENT_SANTE_RGPD_ID, get_template
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_mandate_attestation import (
    get_registry_public_key,
    issue_mandate_attestation,
)
from amr.tools.prepare_mandate_pdf import prepare_mandate_pdf
from amr.tools.principal_keys import register_principal_key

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


def _decision(decided_on: str = "2026-10-01") -> OrganDecision:
    return OrganDecision(
        body="Digital strategy committee",
        title="Use of the scheduling assistant in the outpatient department",
        decided_on=decided_on,
        authorized_personnel=("Head of outpatient department",),
    )


def _args(decided_on: str = "2026-10-01", signed_at: str | None = None) -> dict:
    template = get_template(AGENT_SANTE_RGPD_ID)
    pieces = (
        SupportingDocument(kind="impact_assessment", holder="Data protection officer",
                           title="Impact assessment of the scheduling assistant",
                           dated="2026-09-10"),
    )
    args = {
        "principal_id": PRINCIPAL,
        "agent_id": AGENT,
        "scope": template.summary,
        "legal_basis_regulation": "Delegation of authority",
        "legal_basis_article": "Section 2",
        "duration_hours": template.default_duration_hours,
        **template.create_mandate_kwargs(
            organ_decision=_decision(decided_on), supporting_documents=pieces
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


async def _register(key: ed25519.Ed25519PrivateKey) -> None:
    proof = b64url_encode(key.sign(key_registration_payload(PRINCIPAL, _pub(key))))
    result = json.loads(await register_principal_key(PRINCIPAL, _pub(key), proof))
    assert "key_id" in result, result


async def _published_and_signed() -> tuple[str, str, bytes]:
    """The facility's flow: PDF, published fingerprint, signed mandate."""
    key = ed25519.Ed25519PrivateKey.generate()
    await _register(key)
    args = _args(signed_at=datetime.now(UTC).isoformat())
    pdf = json.loads(await prepare_mandate_pdf(**args))
    assert "error" not in pdf, pdf
    published = pdf["payload_sha256"]
    signature = b64url_encode(key.sign(pdf["payload"].encode("utf-8")))
    created = json.loads(await create_mandate(**args, principal_signature=signature))
    assert "mandate_id" in created, created
    return created["mandate_id"], published, base64.b64decode(pdf["pdf_base64"])


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def test_receiver_recomputes_the_published_fingerprint_from_the_proof_pack() -> None:
    mandate_id, published, pdf = await _published_and_signed()
    proof = json.loads(await get_proof(mandate_id))
    signature = proof["mandate"]["principal_signature"]
    assert _sha256(signature["payload"]) == published
    assert proof["chain_integrity"]["principal_signature_valid"] is True
    # The same value is printed on the PDF generated at signing time.
    assert published.encode("ascii") in pdf


async def test_receiver_recomputes_it_from_an_attestation_with_the_payload() -> None:
    mandate_id, published, _ = await _published_and_signed()
    issued = json.loads(
        await issue_mandate_attestation(mandate_id, AGENT, include_principal_payload=True)
    )
    claims = json.loads(
        base64.urlsafe_b64decode(issued["attestation"].split(".")[1] + "==")
    )
    block = claims["amr_mandate"]["principal_signature"]
    assert _sha256(block["payload"]) == published
    public_pem = json.loads(await get_registry_public_key())["public_key_pem"]
    result = verify_attestation(issued["attestation"], public_pem)
    assert result["valid"] is True, result
    assert result["attestation"]["principal_signature_rechecked"] is True


async def test_default_attestation_carries_no_payload_to_compare() -> None:
    mandate_id, _, _ = await _published_and_signed()
    issued = json.loads(await issue_mandate_attestation(mandate_id, AGENT))
    claims = json.loads(
        base64.urlsafe_b64decode(issued["attestation"].split(".")[1] + "==")
    )
    assert "payload" not in claims["amr_mandate"]["principal_signature"]


async def test_fingerprint_covers_the_organ_decision() -> None:
    signed_at = "2026-12-15T21:00:00+00:00"
    first = json.loads(await prepare_mandate_pdf(**_args("2026-10-01", signed_at)))
    second = json.loads(await prepare_mandate_pdf(**_args("2026-10-02", signed_at)))
    assert "2026-10-01" in json.loads(first["payload"])["metadata"]["organ_decision"]
    assert first["payload_sha256"] != second["payload_sha256"]


async def test_unsigned_mandate_keeps_nothing_to_compare() -> None:
    created = json.loads(await create_mandate(**_args()))
    assert "mandate_id" in created, created
    proof = json.loads(await get_proof(created["mandate_id"]))
    assert proof["mandate"]["principal_signature"] is None
    assert proof["chain_integrity"]["principal_signature_valid"] is None


async def test_matching_fingerprint_is_not_enough_without_a_valid_signature(
    temp_db: Path,
) -> None:
    mandate_id, published, _ = await _published_and_signed()
    conn = sqlite3.connect(str(temp_db))
    conn.execute("UPDATE mandates SET scope = ? WHERE id = ?", ("Anything", mandate_id))
    conn.commit()
    conn.close()
    proof = json.loads(await get_proof(mandate_id))
    # The stored payload still hashes to the published value: only the signature check
    # tells the receiver that the mandate no longer matches it.
    assert _sha256(proof["mandate"]["principal_signature"]["payload"]) == published
    assert proof["chain_integrity"]["principal_signature_valid"] is False


async def test_did_web_flag_alone_does_not_name_the_facility() -> None:
    # The step 2 bypass: an ordinary principal also shows did_web_unverified false, so
    # the receiver must check principal_id before trusting the flag.
    mandate_id, _, _ = await _published_and_signed()
    signature = json.loads(await get_proof(mandate_id))["mandate"]["principal_signature"]
    assert signature["did_web_unverified"] is False
    assert signature["key_domain_proof"] is None


async def test_did_web_facility_key_is_shown_as_domain_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did = "did:web:hopital.example"
    key = ed25519.Ed25519PrivateKey.generate()
    document = json.dumps({"id": did, "verificationMethod": [{
        "id": f"{did}#key-1", "type": "JsonWebKey2020", "controller": did,
        "publicKeyJwk": {"kty": "OKP", "crv": "Ed25519", "x": _pub(key)},
    }]}).encode("utf-8")
    gets: list[str] = []

    def _get(host: str, address: str, path: str, deadline: float | None = None):
        gets.append(f"https://{host}{path}")
        return 200, None, document

    monkeypatch.setattr(did_web, "_resolve", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(did_web, "_get", _get)
    monkeypatch.setenv(did_web.RESOLVE_ENV, "1")
    proof = b64url_encode(key.sign(key_registration_payload(did, _pub(key))))
    registered = json.loads(await register_principal_key(did, _pub(key), proof))
    assert "key_id" in registered, registered
    assert gets == ["https://hopital.example/.well-known/did.json"]
    args = {**_args(signed_at=datetime.now(UTC).isoformat()), "principal_id": did}
    pdf = json.loads(await prepare_mandate_pdf(**args))
    signature = b64url_encode(key.sign(pdf["payload"].encode("utf-8")))
    created = json.loads(await create_mandate(**args, principal_signature=signature))
    assert "mandate_id" in created, created
    proof_pack = json.loads(await get_proof(created["mandate_id"]))
    block = proof_pack["mandate"]["principal_signature"]
    assert proof_pack["mandate"]["principal_id"] == did
    assert block["did_web_unverified"] is False
    assert block["key_domain_proof"]["did_document_url"] == gets[0]
    assert _sha256(block["payload"]) == pdf["payload_sha256"]
    assert proof_pack["chain_integrity"]["principal_signature_valid"] is True


async def test_published_fingerprint_needs_the_pdf_of_the_signing_moment() -> None:
    first = json.loads(await prepare_mandate_pdf(**_args(signed_at="2026-12-01T09:00:00+00:00")))
    later = json.loads(await prepare_mandate_pdf(**_args(signed_at="2026-12-15T21:00:00+00:00")))
    assert first["payload_sha256"] != later["payload_sha256"]
    # A PDF signed long before registration is refused: its fingerprint cannot be the
    # registered mandate's.
    key = ed25519.Ed25519PrivateKey.generate()
    await _register(key)
    signature = b64url_encode(key.sign(first["payload"].encode("utf-8")))
    refused = json.loads(
        await create_mandate(**_args(signed_at="2026-12-01T09:00:00+00:00"),
                             principal_signature=signature)
    )
    assert refused.get("code") == "principal_signature_stale", refused


def _section() -> str:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("## Publishing the mandate next to the decision")
    return text[start : text.index("\n## ", start + 1)]


def test_doc_section_names_only_fields_the_code_has() -> None:
    section = _section()
    source = "\n".join(
        p.read_text(encoding="utf-8") for p in (ROOT / "src" / "amr").rglob("*.py")
    )
    names = set(re.findall(r"`([a-z_][a-z0-9_]*)(?:: [a-z]+)?`", section))
    names |= set(re.findall(r"`(AMR_[A-Z_]+)(?:=1)?`", section))
    names |= set(re.findall(r"`[a-z_.]+\.([a-z_]+)`", section))
    assert {"payload_sha256", "include_principal_payload", "principal_signature_valid",
            "did_web_unverified", "register_principal_key", "prepare_mandate_pdf",
            "get_proof", "AMR_DID_WEB_RESOLVE", "principal_signature_rechecked",
            "principal_did_web_unverified", "attach_signed_mandate_pdf",
            "pdf_signatures_intact", "signed_at"} <= names
    for name in names:
        assert name in source, name
    assert "amr-mandate.json" in source
    assert "/.well-known/did.json" in source


def test_doc_says_what_the_registry_does_not_check() -> None:
    section = " ".join(_section().split())
    assert "the registry never reads the facility's page" in section
    assert "an unsigned mandate keeps no payload" in section
    assert "first checks that `principal_id` is exactly `did:web:`" in section
    assert "A matching fingerprint alone proves nothing" in section
    assert "`AMR_PRINCIPAL_SIGNATURE_MAX_AGE_SECONDS`" in section

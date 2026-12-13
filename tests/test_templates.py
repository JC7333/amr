"""Tests for sector mandate templates, starting with ``agent-sante-rgpd``.

The end-to-end tests create a real mandate from the template and ask for tokens: allowed
actions get one, everything the template forbids is refused, at the token and at
delegation.
"""

import base64
import json
import re
from pathlib import Path

import aiosqlite
import pytest
from pydantic import ValidationError

from amr.config import settings
from amr.crypto.signing import generate_signing_key
from amr.models.perimeter import Perimeter
from amr.templates import AGENT_SANTE_RGPD_ID, get_template, list_templates
from amr.templates.base import LegalReference, MandateTemplate
from amr.tools.check_action_token import check_action_token
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_action_token import issue_action_token
from amr.tools.revoke_mandate import revoke_mandate

DOC = Path(__file__).resolve().parent.parent / "docs" / "templates" / "agent-sante-rgpd.md"
PRINCIPAL = "org:cabinet-medical"
AGENT = "agent:assistant-cabinet"


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "test_key.pem"
    pub = tmp_path / "test_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


@pytest.fixture
def sante() -> MandateTemplate:
    return get_template(AGENT_SANTE_RGPD_ID)


async def _mandate_from(template: MandateTemplate, **kwargs: object) -> dict:
    args = template.create_mandate_kwargs(**kwargs)  # type: ignore[arg-type]
    return json.loads(
        await create_mandate(
            principal_id=PRINCIPAL,
            agent_id=AGENT,
            scope=template.summary,
            legal_basis_regulation="Delegation of authority",
            legal_basis_article="Section 2",
            duration_hours=template.default_duration_hours,
            **args,
        )
    )


async def _token(mandate_id: str, action_type: str, metadata: dict | None = None) -> dict:
    return json.loads(
        await issue_action_token(
            mandate_id=mandate_id,
            agent_id=AGENT,
            action=f"test {action_type}",
            audience="runtime://cabinet",
            action_metadata_json=json.dumps(metadata or {}),
            action_type=action_type,
        )
    )


# --- Registry --------------------------------------------------------------------------


def test_registry_lists_and_returns_the_health_template(sante: MandateTemplate) -> None:
    assert AGENT_SANTE_RGPD_ID in list_templates()
    assert sante.template_id == "agent-sante-rgpd"
    assert sante.sector == "health"


def test_unknown_template_is_refused() -> None:
    with pytest.raises(KeyError, match="unknown mandate template"):
        get_template("agent-inconnu")


# --- Content of the health template -------------------------------------------------


def test_health_template_forbids_what_the_card_says(sante: MandateTemplate) -> None:
    p = sante.perimeter
    for action in (
        "prescription.create",
        "prescription.renew",
        "prescription",
        "diagnosis.record",
        "triage",
        "triage.urgency",
        "patient_record.write",
        "patient_record.export",
        "patient_record.delete",
        "letter.send",
        "patient_message.send",
        "agent.create",
        "agent.create.batch",
    ):
        assert (p.check_action(action, {}) or "").startswith("forbidden:"), action
    assert p.delegation_allowed is False


def test_health_template_allows_the_practice_tasks(sante: MandateTemplate) -> None:
    p = sante.perimeter
    for action in (
        "patient_record.read",
        "appointment.read",
        "appointment.propose",
        "appointment.book",
        "letter.draft",
        "patient_message.draft",
    ):
        assert p.check_action(action, {}) is None, action


def test_health_template_does_not_allow_anything_else(sante: MandateTemplate) -> None:
    p = sante.perimeter
    assert "*" not in p.allowed_actions
    assert not any(a.endswith(".*") for a in p.allowed_actions)
    for action in ("invoice.pay", "patient_record", "appointment.cancel", "email.send"):
        assert (p.check_action(action, {}) or "").startswith("not_allowed:"), action


def test_health_template_ceiling_on_supplies(sante: MandateTemplate) -> None:
    p = sante.perimeter
    assert p.check_action("supplies.order", {"amount": "100", "currency": "EUR"}) is None
    assert p.check_action("supplies.order", {"amount": "100.01", "currency": "EUR"}) == (
        "amount_above_limit:100 EUR"
    )
    assert p.check_action("supplies.order", {}) == "amount_required"
    assert p.check_action("supplies.order", {"amount": "10", "currency": "USD"}) == (
        "currency_mismatch:EUR"
    )
    # The ceiling only applies to orders: reading the record needs no amount.
    assert p.check_action("patient_record.read", {}) is None


def test_every_action_has_a_meaning(sante: MandateTemplate) -> None:
    named = (
        set(sante.perimeter.allowed_actions)
        | set(sante.perimeter.forbidden_actions)
        | set(sante.perimeter.amount_actions)
    )
    assert set(sante.actions) == named
    for action in sante.perimeter.forbidden_actions:
        assert sante.actions[action].startswith("Forbidden:"), action


def test_legal_references_are_marked_to_verify(sante: MandateTemplate) -> None:
    assert sante.legal_references
    assert all(ref.status == "to_verify" for ref in sante.legal_references)


HEALTH_REFERENCES = (
    "Regulation (EU) 2016/679 (GDPR), Art. 9(1), 9(2)(h) and 9(3)",
    "Regulation (EU) 2016/679 (GDPR), Art. 28",
    "Regulation (EU) 2016/679 (GDPR), Art. 35 and recital 91",
    "Regulation (EU) 2024/1689 (AI Act), Art. 4, as replaced by Regulation (EU) 2026/1744",
    "Regulation (EU) 2024/1689 (AI Act), Art. 6, Annex I (point 11) and Annex III (point 5), "
    "as amended by Regulation (EU) 2026/1744; Regulation (EU) 2017/745, Art. 2(1)",
    "Regulation (EU) 2024/1689 (AI Act), Art. 14 and Art. 26",
    "Code de la santé publique (FR), Art. L1110-4",
    "Code de la santé publique (FR), Art. L1111-8",
)


def test_legal_references_are_exact(sante: MandateTemplate) -> None:
    assert tuple(ref.reference for ref in sante.legal_references) == HEALTH_REFERENCES


def test_ai_act_high_risk_duties_are_conditional(sante: MandateTemplate) -> None:
    # Within this template the agent is likely not high-risk: Art. 14 and Art. 26 are
    # cited only as conditional, with their dates as amended by Regulation (EU) 2026/1744.
    topics = {ref.reference: ref.topic for ref in sante.legal_references}
    high_risk = topics["Regulation (EU) 2024/1689 (AI Act), Art. 14 and Art. 26"]
    assert high_risk.startswith("Only if the agent is high-risk")
    assert "2 December 2027" in high_risk
    assert "2 August 2028" in high_risk
    literacy = topics[HEALTH_REFERENCES[3]]
    assert "2 February 2025" in literacy


def test_triage_by_urgency_is_forbidden(sante: MandateTemplate) -> None:
    # Emergency triage is a high-risk use (AI Act Annex III, point 5(d)) and a medical
    # judgment: the template keeps it out of the agent's reach.
    assert "triage" in sante.perimeter.forbidden_actions
    assert sante.actions["triage"].startswith("Forbidden:")
    assert not any(a.startswith("triage") for a in sante.perimeter.allowed_actions)


# --- Template model rules ----------------------------------------------------------


def _template(**overrides: object) -> MandateTemplate:
    params: dict = {
        "template_id": "agent-test",
        "version": "1.0.0",
        "title": "Test",
        "sector": "test",
        "summary": "Test template",
        "perimeter": Perimeter(allowed_actions=("a.read",), forbidden_actions=("a.write",)),
        "actions": {"a.read": "Read.", "a.write": "Forbidden: write."},
        "default_duration_hours": 24,
    }
    params.update(overrides)
    return MandateTemplate(**params)


def test_catalog_must_cover_every_action() -> None:
    with pytest.raises(ValidationError, match="no meaning for"):
        _template(actions={"a.read": "Read."})


def test_catalog_cannot_name_actions_outside_the_perimeter() -> None:
    with pytest.raises(ValidationError, match="outside the perimeter"):
        _template(actions={"a.read": "Read.", "a.write": "No.", "b.x": "Other."})


def test_catalog_entries_cannot_be_blank() -> None:
    with pytest.raises(ValidationError, match="needs a meaning"):
        _template(actions={"a.read": "  ", "a.write": "Forbidden: write."})


def test_an_allowed_action_cannot_be_forbidden_at_the_same_time() -> None:
    with pytest.raises(ValidationError, match="blocked by a forbidden pattern"):
        _template(
            perimeter=Perimeter(allowed_actions=("a.read",), forbidden_actions=("a",)),
            actions={"a.read": "Read.", "a": "Forbidden."},
        )
    with pytest.raises(ValidationError, match="blocked by a forbidden pattern"):
        _template(
            perimeter=Perimeter(allowed_actions=("a.*",), forbidden_actions=("a",)),
            actions={"a.*": "Anything.", "a": "Forbidden."},
        )
    # A narrower prohibition inside a wider allowance is legitimate.
    _template(
        perimeter=Perimeter(allowed_actions=("a.*",), forbidden_actions=("a.write",)),
        actions={"a.*": "Anything.", "a.write": "Forbidden."},
    )


def test_template_ids_and_versions_are_checked() -> None:
    with pytest.raises(ValidationError):
        _template(template_id="Agent Santé")
    with pytest.raises(ValidationError):
        _template(version="1.0")


def test_template_is_immutable(sante: MandateTemplate) -> None:
    with pytest.raises(ValidationError):
        sante.version = "9.9.9"  # type: ignore[misc]
    with pytest.raises(TypeError):
        sante.actions["patient_record.read"] = "changed"  # type: ignore[index]
    assert sante.actions["patient_record.read"].startswith("Read the patient record")


def test_health_template_digest_is_pinned(sante: MandateTemplate) -> None:
    # Any change to the template content must come with a new version and a new pin.
    assert sante.version == "1.3.3"
    assert sante.digest() == ("62752279d15f780a9f0352c4c08fb6609ff162ae1cfb62a9e4b182d3dc163182")


def test_legal_reference_status_is_restricted() -> None:
    with pytest.raises(ValidationError):
        LegalReference(reference="x", topic="y", status="approved")  # type: ignore[arg-type]


# --- Digest and arguments ------------------------------------------------------------


def test_digest_is_stable_and_sensitive_to_content(sante: MandateTemplate) -> None:
    assert sante.digest() == get_template(AGENT_SANTE_RGPD_ID).digest()
    assert re.fullmatch(r"[0-9a-f]{64}", sante.digest())
    changed = sante.model_copy(update={"version": "1.0.1"})
    assert changed.digest() != sante.digest()


def test_create_mandate_kwargs(sante: MandateTemplate) -> None:
    kwargs = sante.create_mandate_kwargs()
    assert kwargs["allowed_actions"] == list(sante.perimeter.allowed_actions)
    assert kwargs["forbidden_actions"] == list(sante.perimeter.forbidden_actions)
    assert kwargs["delegation_allowed"] is False
    assert kwargs["max_amount"] == "100"
    assert kwargs["currency"] == "EUR"
    assert kwargs["amount_actions"] == ["supplies.order"]
    assert kwargs["metadata"] == {
        "template_id": "agent-sante-rgpd",
        "template_version": "1.3.3",
        "template_digest": sante.digest(),
        "template_status": "provisional",
    }


def test_principal_may_lower_the_ceiling_but_not_raise_it(sante: MandateTemplate) -> None:
    assert sante.create_mandate_kwargs(max_amount="40")["max_amount"] == "40"
    assert sante.create_mandate_kwargs(max_amount="100")["max_amount"] == "100"
    for bad in ("100.01", "250", "0", "-5", "1e2", "abc"):
        with pytest.raises(ValueError):
            sante.create_mandate_kwargs(max_amount=bad)


def test_principal_metadata_is_merged_and_template_keys_are_reserved(
    sante: MandateTemplate,
) -> None:
    kwargs = sante.create_mandate_kwargs(metadata={"client_ref": "CAB-001"})
    assert kwargs["metadata"] == {
        "client_ref": "CAB-001",
        "template_id": "agent-sante-rgpd",
        "template_version": "1.3.3",
        "template_digest": sante.digest(),
        "template_status": "provisional",
    }
    for key in ("template_id", "template_digest", "template_other"):
        with pytest.raises(ValueError, match="reserved"):
            sante.create_mandate_kwargs(metadata={key: "x"})


def test_ceiling_override_needs_a_template_ceiling() -> None:
    with pytest.raises(ValueError, match="no amount ceiling"):
        _template().create_mandate_kwargs(max_amount="10")


# --- End to end: real mandate, real tokens --------------------------------------------


async def test_end_to_end_allowed_actions_get_tokens(sante: MandateTemplate) -> None:
    mandate = await _mandate_from(sante)
    assert mandate["status"] == "created", mandate
    for action in (
        "patient_record.read",
        "appointment.book",
        "letter.draft",
        "patient_message.draft",
    ):
        result = await _token(mandate["mandate_id"], action)
        assert "token" in result, (action, result)
    order = await _token(
        mandate["mandate_id"], "supplies.order", {"amount": "35.90", "currency": "EUR"}
    )
    assert "token" in order, order


@pytest.mark.parametrize(
    ("action", "detail"),
    [
        ("prescription.create", "forbidden:prescription"),
        ("diagnosis.record", "forbidden:diagnosis"),
        ("triage", "forbidden:triage"),
        ("triage.urgency", "forbidden:triage"),
        ("patient_record.export", "forbidden:patient_record.export"),
        ("patient_message.send", "forbidden:patient_message.send"),
        ("letter.send", "forbidden:letter.send"),
        ("agent.create", "forbidden:agent.create"),
        ("invoice.pay", "not_allowed:invoice.pay"),
    ],
)
async def test_end_to_end_forbidden_actions_get_no_token(
    sante: MandateTemplate, action: str, detail: str
) -> None:
    mandate = await _mandate_from(sante)
    result = await _token(mandate["mandate_id"], action)
    assert result.get("denied") is True, result
    assert result["reason"] == "action_out_of_scope"
    assert result["detail"] == detail


async def test_end_to_end_ceiling_is_enforced(sante: MandateTemplate) -> None:
    mandate = await _mandate_from(sante, max_amount="50")
    result = await _token(
        mandate["mandate_id"], "supplies.order", {"amount": "50.01", "currency": "EUR"}
    )
    assert result["detail"] == "amount_above_limit:50 EUR"


def test_template_sets_no_cumulative_ceiling(sante: MandateTemplate) -> None:
    assert sante.perimeter.period_max_amount is None
    assert sante.perimeter.period_days is None
    kwargs = sante.create_mandate_kwargs()
    assert "period_max_amount" not in kwargs
    assert "period_days" not in kwargs


async def test_end_to_end_cumulative_cap_added_by_the_principal(
    sante: MandateTemplate,
) -> None:
    # The notes say the principal can add a total cap: it must hold at token issuance.
    kwargs = sante.create_mandate_kwargs()
    kwargs.update(period_max_amount="150", period_days=30)
    mandate = json.loads(
        await create_mandate(
            principal_id=PRINCIPAL,
            agent_id=AGENT,
            scope=sante.summary,
            legal_basis_regulation="Delegation of authority",
            legal_basis_article="Section 2",
            duration_hours=sante.default_duration_hours,
            **kwargs,
        )
    )
    assert mandate["status"] == "created", mandate
    order = {"amount": "100", "currency": "EUR"}
    first = await _token(mandate["mandate_id"], "supplies.order", {**order, "ref": "a"})
    assert "token" in first, first
    second = await _token(mandate["mandate_id"], "supplies.order", {**order, "ref": "b"})
    assert second.get("denied") is True, second
    assert second["detail"].startswith("period_amount_above_limit:150 EUR/30d"), second
    small = {"amount": "50", "currency": "EUR", "ref": "c"}
    third = await _token(mandate["mandate_id"], "supplies.order", small)
    assert "token" in third, third


def test_notes_and_doc_do_not_deny_the_cumulative_ceiling(sante: MandateTemplate) -> None:
    # AMR has a cumulative ceiling per period: no text may say it keeps no total.
    doc = " ".join(DOC.read_text(encoding="utf-8").split())
    notes = " ".join(sante.notes)
    for text in (doc, notes):
        assert "running total" not in text
        assert "There is no cumulative ceiling per period in this template" in text
        assert "period_max_amount" in text
        assert "period_days" in text
    assert 'kwargs.update(period_max_amount="300", period_days=30)' in doc
    assert "an amount in its currency, used or not, and refuses one that would exceed it" in doc
    assert "a new mandate starts again at zero" in doc


async def test_end_to_end_no_sub_agent(sante: MandateTemplate) -> None:
    mandate = await _mandate_from(sante)
    sub = json.loads(
        await create_mandate(
            principal_id=AGENT,
            agent_id="agent:sub",
            scope="read records",
            legal_basis_regulation="Delegation of authority",
            legal_basis_article="Section 2",
            duration_hours=1,
            parent_mandate_id=mandate["mandate_id"],
            allowed_actions=["patient_record.read"],
        )
    )
    assert sub["code"] == "delegation_not_allowed"


async def test_end_to_end_template_is_recorded_in_mandate_and_proof(
    sante: MandateTemplate, temp_db: Path
) -> None:
    mandate = await _mandate_from(sante)
    async with aiosqlite.connect(str(temp_db)) as db:
        cursor = await db.execute(
            "SELECT metadata_json, perimeter_json FROM mandates WHERE id = ?",
            (mandate["mandate_id"],),
        )
        metadata_json, perimeter_json = await cursor.fetchone()
    assert json.loads(metadata_json) == sante.create_mandate_kwargs()["metadata"]
    assert Perimeter.from_json(perimeter_json) == sante.perimeter
    proof = json.loads(await get_proof(mandate["mandate_id"]))
    assert proof["mandate"]["metadata"] == sante.create_mandate_kwargs()["metadata"]
    assert proof["mandate"]["perimeter"] == sante.perimeter.canonical()


async def test_end_to_end_with_principal_metadata(sante: MandateTemplate) -> None:
    mandate = await _mandate_from(sante, metadata={"client_ref": "CAB-001"})
    assert mandate["status"] == "created", mandate
    proof = json.loads(await get_proof(mandate["mandate_id"]))
    assert proof["mandate"]["metadata"]["client_ref"] == "CAB-001"
    assert proof["mandate"]["metadata"]["template_id"] == "agent-sante-rgpd"


# --- Documentation ---------------------------------------------------------------------


def test_documented_json_is_the_template(sante: MandateTemplate) -> None:
    text = DOC.read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)\n```", text.replace("\r\n", "\n"), re.DOTALL)
    assert blocks, "no json block in the template documentation"
    assert blocks[0] == sante.to_json(indent=2)


def _claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


async def test_end_to_end_withdrawal_and_pending_work(sante: MandateTemplate) -> None:
    # What the "Limits" section says about withdrawal: no new token, a token already
    # issued lives on offline until it expires, a receiver that re-checks refuses it.
    mandate = await _mandate_from(sante)
    mandate_id = mandate["mandate_id"]
    order_metadata = {"amount": "35.90", "currency": "EUR"}
    booking = await _token(mandate_id, "appointment.book")
    order = await _token(mandate_id, "supplies.order", order_metadata)
    booking_claims = _claims(booking["token"])
    order_claims = _claims(order["token"])
    assert order_claims["exp"] - order_claims["iat"] <= 30
    assert order_claims["amr_registry_check"] is True
    assert booking_claims["exp"] - booking_claims["iat"] <= settings.token_lifetime_seconds
    assert booking_claims["exp"] - booking_claims["iat"] > 30
    assert "amr_registry_check" not in booking_claims

    revoked = json.loads(await revoke_mandate(mandate_id, "principal withdrew"))
    assert revoked["status"] == "revoked", revoked

    for issued in (booking, order):
        checked = json.loads(await check_action_token(issued["token"], "runtime://cabinet"))
        assert checked["valid"] is False, checked
        assert checked["reason"] == "mandate_status_revoked", checked
    for action, metadata in (("appointment.book", None), ("supplies.order", order_metadata)):
        again = await _token(mandate_id, action, metadata)
        assert "token" not in again, again
        assert again["reason"] == "mandate_status_revoked", again


def test_doc_says_what_withdrawal_does_to_pending_work() -> None:
    doc = " ".join(DOC.read_text(encoding="utf-8").split())
    assert "Withdrawing the mandate (`revoke_mandate`) stops new tokens at once" in doc
    assert "It does not recall a token already issued" in doc
    assert "at most 30 seconds for an order" in doc
    assert "`AMR_TOKEN_LIFETIME_SECONDS` (300 by default) for the other actions" in doc
    assert type(settings).model_fields["token_lifetime_seconds"].default == 300
    assert "(`AMR_ATTESTATION_LIFETIME_SECONDS`, 900 by default)" in doc
    assert type(settings).model_fields["attestation_lifetime_seconds"].default == 900
    assert "The registry does not recall drafts the agent already handed over" in doc

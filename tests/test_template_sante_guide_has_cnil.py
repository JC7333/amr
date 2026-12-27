"""The health template's section on the HAS and CNIL guide on AI in care, as code.

The section quotes the guide and says, for each item, what a mandate built from the
template carries and what stays with the facility. These tests hold the code to the
second part, and pin the quotes read in the guide on 27 December 2026.
"""

import hashlib
import json
import re
import socket
from pathlib import Path

import jwt
import pytest

from amr.crypto.signing import generate_signing_key
from amr.models.organ_decision import OrganDecision
from amr.models.supporting_documents import SupportingDocument
from amr.templates import AGENT_SANTE_RGPD_ID, get_template
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_action_token import issue_action_token
from amr.tools.verify_mandate import verify_mandate

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "templates" / "agent-sante-rgpd.md"
SECTION = "The HAS and CNIL guide on AI in care, and what a mandate carries"
PRINCIPAL = "org:hopital-exemple"
AGENT = "agent:assistant-rendez-vous"
AUDIENCE = "https://dpi.hopital-exemple.fr"
CONTENT = hashlib.sha256(b"slot 2027-01-12 09:00").hexdigest()

# Copied from the guide (version of 18 November 2026), typographic apostrophes made plain.
QUOTES = (
    "Il n'impose pas de nouvelles obligations.",
    "sans lien direct avec la prise en charge du patient ou les pratiques de soins "
    "(organisation du travail, facturation, etc.)",
    "La gouvernance d\u00e9di\u00e9e \u00e0 l'IA examine et valide chaque SIA avant son "
    "d\u00e9ploiement, via un comit\u00e9 pluridisciplinaire d\u00e9di\u00e9 \u00e0 l'IA ou "
    "le r\u00e9f\u00e9rent local des SIA.",
    "sur la base d'analyses r\u00e9alis\u00e9es par les fonctions comp\u00e9tentes de "
    "l'organisation de sant\u00e9 (RSSI, DPO, r\u00e9f\u00e9rent qualit\u00e9, responsable "
    "clinique ou technique concern\u00e9, etc.)",
    "d\u00e9finit les usages approuv\u00e9s et ceux interdits",
    "La supervision humaine est syst\u00e9matique.",
    "prend la forme d'une validation et d'une relecture des r\u00e9sultats d'un SIA",
    "toute d\u00e9cision enti\u00e8rement automatis\u00e9e est interdite en mati\u00e8re de "
    "prise en charge sanitaire",
    "IA en contexte de soins : accompagner le bon usage",
    "Garantir une validation par la gouvernance",
    "Formaliser et adopter une charte d'utilisation des SIA",
    "Cartographier les SIA",
    "Adapter le niveau de supervision humaine",
)

DECISION = OrganDecision(
    body="Digital strategy committee",
    title="Use of the scheduling assistant in the outpatient department",
    decided_on="2026-10-01",
    authorized_personnel=("Head of outpatient department",),
)
PIECES = (
    SupportingDocument(kind="security_opinion", holder="Security officer",
                       title="Security opinion on the scheduling assistant",
                       dated="2026-09-18"),
    SupportingDocument(kind="usage_charter", holder="Digital governance body",
                       title="Charter for the use of AI tools", dated="2026-06-30"),
)


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "registry_key.pem"
    pub = tmp_path / "registry_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


def _raw_section() -> str:
    text = DOC.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index(f"## {SECTION}\n")
    return text[start : text.index("\n## ", start + 1)]


def _section() -> str:
    return " ".join(_raw_section().split())


def _documented_validation_actions() -> list[str]:
    """The list the section's own example passes to create_mandate."""
    found = re.findall(r"validation_actions=(\[[^\]]*\])", _raw_section())
    assert len(found) == 1
    return json.loads(found[0])


async def _mandate(**extra: object) -> str:
    template = get_template(AGENT_SANTE_RGPD_ID)
    created = json.loads(
        await create_mandate(
            principal_id=PRINCIPAL,
            agent_id=AGENT,
            scope=template.summary,
            legal_basis_regulation="Decision of the digital strategy committee",
            legal_basis_article="Item 3",
            duration_hours=template.default_duration_hours,
            **extra,
            **template.create_mandate_kwargs(
                organ_decision=DECISION, supporting_documents=PIECES
            ),
        )
    )
    assert created.get("status") == "created", created
    return created["mandate_id"]


async def _token(mandate_id: str, action_type: str, **metadata: str) -> dict:
    return json.loads(
        await issue_action_token(
            mandate_id=mandate_id,
            agent_id=AGENT,
            action=f"act {action_type}",
            audience=AUDIENCE,
            action_metadata_json=json.dumps(metadata),
            action_type=action_type,
        )
    )


def _claims(answer: dict) -> dict:
    assert "token" in answer, answer
    return jwt.decode(answer["token"], options={"verify_signature": False})


# --- the text ---------------------------------------------------------------------------


@pytest.mark.parametrize("quote", QUOTES)
def test_the_section_keeps_the_quotes_and_headings_as_read(quote: str) -> None:
    assert f'"{quote}"' in _section()


def test_the_section_says_what_the_guide_is_not() -> None:
    text = _section()
    for sentence in (
        "It is not a law:",
        "It names neither AI agents nor mandates, and nothing in it asks for a registry "
        "of mandates.",
        "A mandate does not make a facility follow the guide.",
        "The registry does not watch the agent.",
        "it does not replace them.",
        "**the default alone does not meet this sheet**",
        "the same validation can back several tokens",
    ):
        assert sentence in text
    assert "https://www.cnil.fr/fr/ia-en-soins-guide-has-cnil" in text
    assert "complian" not in text.lower()


# --- what the mandate carries -------------------------------------------------------------


async def test_the_decision_and_one_line_per_analysis_come_back(temp_db: Path) -> None:
    mandate_id = await _mandate()
    seen = json.loads(await verify_mandate(AGENT, "book", mandate_id=mandate_id))
    assert seen["authorized"] is True
    assert seen["organ_decision"]["body"] == "Digital strategy committee"
    assert seen["organ_decision"]["decided_on"] == "2026-10-01"
    assert [
        (d["kind"], d["holder"], d["title"], d["dated"]) for d in seen["supporting_documents"]
    ] == [(d.kind, d.holder, d.title, d.dated) for d in PIECES]


@pytest.mark.parametrize("action_type", ["letter.send", "patient_message.send"])
async def test_a_letter_or_a_message_is_never_sent_by_the_agent(
    temp_db: Path, action_type: str
) -> None:
    answer = await _token(await _mandate(), action_type)
    assert "token" not in answer
    assert answer["reason"] == "action_out_of_scope"


@pytest.mark.parametrize(
    ("action_type", "metadata"),
    [("appointment.book", {}), ("supplies.order", {"amount": "20", "currency": "EUR"})],
)
async def test_without_validation_actions_no_human_validates_each_act(
    temp_db: Path, action_type: str, metadata: dict[str, str]
) -> None:
    claims = _claims(await _token(await _mandate(), action_type, **metadata))
    assert "amr_validation_required" not in claims


@pytest.mark.parametrize(
    ("action_type", "metadata"),
    [("appointment.book", {}), ("supplies.order", {"amount": "20", "currency": "EUR"})],
)
async def test_the_documented_call_asks_for_a_validation_of_each_act(
    temp_db: Path, action_type: str, metadata: dict[str, str]
) -> None:
    mandate_id = await _mandate(validation_actions=_documented_validation_actions())
    refused = await _token(mandate_id, action_type, **metadata)
    assert "token" not in refused
    assert refused["reason"] == "action_out_of_scope"
    assert refused["detail"].startswith("validation_required:")

    claims = _claims(
        await _token(mandate_id, action_type, validated_by="Care coordinator",
                     validated_content_sha256=CONTENT, **metadata)
    )
    assert claims["amr_validation_required"] is True
    assert claims["amr_validated_by"] == "Care coordinator"
    assert claims["amr_validated_content_sha256"] == CONTENT


async def test_the_documented_call_leaves_the_other_actions_as_they_are(temp_db: Path) -> None:
    mandate_id = await _mandate(validation_actions=_documented_validation_actions())
    for action_type in ("patient_record.read", "appointment.propose", "letter.draft"):
        assert "amr_validation_required" not in _claims(await _token(mandate_id, action_type))


async def test_the_validator_is_recorded_as_declared_and_not_checked(temp_db: Path) -> None:
    """Nobody by that name is known to the registry: the token is signed all the same."""
    mandate_id = await _mandate(validation_actions=_documented_validation_actions())
    _claims(
        await _token(mandate_id, "appointment.book", validated_by="Nobody At All",
                     validated_content_sha256=CONTENT)
    )
    proof = json.loads(await get_proof(mandate_id))
    assert [v["validated_by"] for v in proof["validated_actions"]] == ["Nobody At All"]


async def test_one_validation_can_back_two_tokens_as_the_section_warns(temp_db: Path) -> None:
    mandate_id = await _mandate(validation_actions=_documented_validation_actions())
    seen = {"validated_by": "Care coordinator", "validated_content_sha256": CONTENT}
    first = _claims(await _token(mandate_id, "appointment.book", slot="1", **seen))
    second = _claims(await _token(mandate_id, "appointment.book", slot="2", **seen))
    assert first["jti"] != second["jti"]


async def test_the_documented_call_runs_as_written(temp_db: Path) -> None:
    """The page's own code block, with its one comment replaced by the fields of "Use"."""
    code = _raw_section().split("```python\n")[1].split("```")[0]
    comment = (
        "    # scope, legal_basis_regulation, legal_basis_article, "
        'duration_hours as in "Use"\n'
    )
    assert code.startswith("await create_mandate(\n") and code.count(comment) == 1
    fields = (
        '    scope=template.summary, legal_basis_regulation="Delegation of authority",\n'
        '    legal_basis_article="Section 2", duration_hours=720,\n'
    )
    body = "".join(f"    {line}\n" for line in code.replace(comment, fields).splitlines())
    names = {
        "create_mandate": create_mandate, "decision": DECISION, "pieces": PIECES,
        "template": get_template(AGENT_SANTE_RGPD_ID),
    }
    exec("async def call():\n    return " + body.lstrip(), names)  # noqa: S102 - our own page
    assert json.loads(await names["call"]())["status"] == "created"


async def test_nothing_in_the_section_reaches_the_network(
    temp_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_network(*_: object, **__: object) -> None:
        raise AssertionError("network call")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    mandate_id = await _mandate(validation_actions=_documented_validation_actions())
    await verify_mandate(AGENT, "book", mandate_id=mandate_id)
    _claims(await _token(mandate_id, "appointment.book", validated_by="Care coordinator",
                         validated_content_sha256=CONTENT))
    await get_proof(mandate_id)

"""The docs say when a mandate stops something, and when it is only a written record.

A scribe that writes a text a doctor carries into the record meets no system that asks
for an authorization: its mandate stops nothing. It can start to when the tool
itself reaches another system that asks. These tests hold the English page, the French page and the
health template to that, and the example and the registry to what they say.
"""

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

import pytest

from amr.config import settings
from amr.crypto.signing import generate_signing_key, load_public_key
from amr.templates import AGENT_SANTE_RGPD_ID, get_template
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_action_token import issue_action_token

ROOT = Path(__file__).resolve().parent.parent
DOC_EN = ROOT / "docs" / "scribe-example.md"
DOC_FR = ROOT / "docs" / "scribe-example.fr.md"
TEMPLATE_DOC = ROOT / "docs" / "templates" / "agent-sante-rgpd.md"
TITLE_EN = "When a scribe's mandate stops nothing yet"
TITLE_FR = "Quand le mandat d'un scribe n'arrête encore rien"
TITLE_TEMPLATE = "When this mandate stops something"
AGENT = "agent:standalone-scribe"
AUDIENCE = "https://dpi.hopital-exemple.fr"


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "registry_key.pem"
    pub = tmp_path / "registry_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


def _raw_section(doc: Path, title: str) -> str:
    text = doc.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index(f"## {title}\n")
    return text[start : text.index("\n## ", start + 1)]


def _section(doc: Path, title: str) -> str:
    return " ".join(_raw_section(doc, title).split())


def _load(example: str) -> ModuleType:
    path = ROOT / "examples" / f"{example}.py"
    spec = importlib.util.spec_from_file_location(f"when_needed_{example}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("doc", "title", "sentences"),
    [
        (
            DOC_EN,
            TITLE_EN,
            (
                "It stops nothing: the registry answers when it is asked, and nothing obliges the "
                "tool to ask.",
                "It can start to stop something",
                "as the principal declares it",
                "Reading counts",
                "A system that accepts everything is protected by no registry",
                "does the tool act in another system, or does a person carry the "
                "tool's text there?",
                "a rule of practice, not a rule of law",
                "It says nothing about the other duties that apply to the tool",
            ),
        ),
        (
            DOC_FR,
            TITLE_FR,
            (
                "Il n'arrête rien : le registre répond quand on l'interroge, et rien n'oblige "
                "l'outil à l'interroger.",
                "Il peut commencer à arrêter quelque chose",
                "tel que le mandant le déclare",
                "Lire compte aussi",
                "Un système qui accepte tout n'est protégé par aucun registre",
                "l'outil agit-il dans un autre système, ou une personne y "
                "porte-t-elle le texte de l'outil ?",
                "une règle de pratique, pas une règle de droit",
                "Elle ne dit rien des autres obligations qui s'appliquent à l'outil",
            ),
        ),
        (
            TEMPLATE_DOC,
            TITLE_TEMPLATE,
            (
                "The registry answers when it is asked; it does not watch the agent.",
                "only where something requires the token before letting it through",
                "it does not replace the receiver's",
                "as the principal declares it",
                "and stops nothing",
            ),
        ),
    ],
)
def test_section_says_it(doc: Path, title: str, sentences: tuple[str, ...]) -> None:
    section = _section(doc, title)
    for sentence in sentences:
        assert sentence in section, sentence


def test_both_languages_name_the_same_acts_and_the_same_number_of_cases() -> None:
    english, french = _raw_section(DOC_EN, TITLE_EN), _raw_section(DOC_FR, TITLE_FR)
    acts = r"`([a-z_]+\.[a-z_]+)`"
    assert re.findall(acts, english) == re.findall(acts, french) == [
        "patient_record.read",
        "note.file",
    ]
    assert english.count("\n- ") == french.count("\n- ") == 3


@pytest.mark.parametrize(
    ("doc", "title", "links"),
    [(DOC_EN, TITLE_EN, 1), (DOC_FR, TITLE_FR, 1), (TEMPLATE_DOC, TITLE_TEMPLATE, 2)],
)
def test_links_of_the_section_resolve(doc: Path, title: str, links: int) -> None:
    targets = re.findall(r"\]\(([^)#]+)\)", _raw_section(doc, title))
    assert len(targets) == links
    for target in targets:
        assert (doc.parent / target).resolve().is_file(), target


def test_template_points_to_the_real_section_title() -> None:
    assert f'section "{TITLE_EN}"' in _section(TEMPLATE_DOC, TITLE_TEMPLATE)


def test_example_mandate_matches_the_three_cases() -> None:
    mandate = _load("scribe_consultation").MANDATE
    # Not listed, and not forbidden by name either: "the mandate does not list it".
    assert "patient_record.read" not in mandate["allowed_actions"]
    assert not {"patient_record.read", "patient_record.*"} & set(mandate["forbidden_actions"])
    assert "note.file" in mandate["allowed_actions"]
    assert {"letter.send", "patient_message.send"} <= set(mandate["forbidden_actions"])


async def _health_mandate() -> str:
    template = get_template(AGENT_SANTE_RGPD_ID)
    created = json.loads(
        await create_mandate(
            principal_id="org:hopital-exemple",
            agent_id=AGENT,
            scope=template.summary,
            legal_basis_regulation="Decision of the digital strategy committee",
            legal_basis_article="Item 3",
            duration_hours=template.default_duration_hours,
            **template.create_mandate_kwargs(),
        )
    )
    assert created["status"] == "created", created
    return created["mandate_id"]


async def test_a_mandate_stops_an_act_only_where_a_token_is_required() -> None:
    mandate_id = await _health_mandate()
    written: list[str] = []

    async def file_note(text: str) -> str:
        written.append(text)
        return "filed"

    # A system that accepts everything: the forbidden act goes through, and the registry
    # neither stops it nor knows about it.
    assert await file_note("ungated") == "filed"
    proof = json.loads(await get_proof(mandate_id))
    assert proof["mandate"]["status"] == "active"
    assert proof["actions"] == [] and proof["action_trail"] == []

    # The same system behind the receiver gate: no token, no act.
    module = _load("receiver_gate")
    gate = module.ReceiverGate(
        audience=AUDIENCE,
        issuer=settings.token_issuer,
        registry_public_key=load_public_key(),
        registry=module.RegistryClient(),
    )
    result = await gate.call(
        file_note,
        action="write the note in the record",
        action_type="patient_record.write",
        arguments={"text": "gated"},
        token=None,
    )
    assert (result.allowed, result.reason) == (False, "token_missing")
    assert written == ["ungated"]

    # And the registry gives the agent no token for it: the template forbids it.
    refused = json.loads(
        await issue_action_token(
            mandate_id=mandate_id,
            agent_id=AGENT,
            action="write the note in the record",
            audience=AUDIENCE,
            action_type="patient_record.write",
        )
    )
    assert refused["denied"] is True
    assert (refused["reason"], refused["detail"]) == (
        "action_out_of_scope",
        "forbidden:patient_record.write",
    )

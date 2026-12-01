"""The Proof Pack's compliance_notes describe evidence, never a compliance claim.

Every Proof Pack that get_proof returns carries two notes about the EU AI Act. They used to
say the pack documents the mandate chain "for AI Act Art.26 compliance", while the README
says mandatia does not by itself make a system compliant. The notes now say what the pack
records, that it can serve as evidence for the deployer's oversight and record-keeping
duties under Art.26, and what Art.26(6) asks about log retention, as the README does.

Text only: the keys of compliance_notes are unchanged, no stored field and no hash is
touched, and Proof Packs exported before this change are not re-signed or re-hashed.
"""

import json

from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools_list import tools_list


async def _proof_pack() -> dict:
    raw = await create_mandate(
        principal_id="user:principal",
        agent_id="agent:notes",
        scope="Book appointments",
        duration_hours=24.0,
        legal_basis_regulation="EU AI Act",
        legal_basis_article="Art.26(1)(a)",
        legal_basis_jurisdiction="EU",
    )
    mandate_id = json.loads(raw)["mandate_id"]
    return json.loads(await get_proof(mandate_id=mandate_id))


async def test_compliance_notes_keep_their_keys() -> None:
    pack = await _proof_pack()
    assert set(pack["compliance_notes"]) == {"ai_act_art26", "retention"}


async def test_art26_note_is_evidence_not_a_compliance_claim() -> None:
    note = (await _proof_pack())["compliance_notes"]["ai_act_art26"]
    assert "for AI Act Art.26 compliance" not in note
    assert "can serve as evidence" in note
    assert "human-oversight and record-keeping duties of deployers" in note
    assert note.endswith("it does not by itself make a system compliant.")
    assert "the actions the agent declared" in note


async def test_retention_note_follows_art26_6() -> None:
    note = (await _proof_pack())["compliance_notes"]["retention"]
    assert "Logs must be retained" not in note
    assert note.startswith("AI Act Art.26(6): deployers of high-risk AI systems")
    assert "to the extent they are under their control" in note
    assert "for at least six months" in note
    assert "unless other Union or national law provides otherwise" in note


def test_get_proof_description_makes_no_compliance_claim() -> None:
    for tool in tools_list("full")["tools"]:
        if tool["name"] == "get_proof":
            text = " ".join(tool["description"].split())
            break
    else:
        raise AssertionError("get_proof not listed")
    assert "for regulatory compliance" not in text
    assert "it does not by itself make a system compliant" in text


def test_readme_example_shows_the_same_notes() -> None:
    from pathlib import Path

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    assert "for AI Act Art.26 compliance" not in readme
    assert "Logs must be retained for minimum 6 months" not in readme
    assert "it does not by itself make a system compliant.\"," in readme
    assert "unless other Union or national law provides otherwise." in readme

"""log_action records what the agent declares; the texts never present it as proof of execution.

AMR keeps the trace of what was authorized, mandate by mandate and token by token. What an
agent says it did can be written in the registry, as its declaration: AMR does not watch the
agent while it acts. Two readers from the legal side pointed out that a trace of the
authorizations and a proof of execution are two different levels. The descriptions a client
reads (tools/list), the README and AGENTS.md therefore say so for log_action and get_proof.

Text only: no stored field and no hashing code is touched by this wording.
"""

import re
from pathlib import Path

from amr.tools_list import tools_list

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")


def _description(name: str) -> str:
    for tool in tools_list("full")["tools"]:
        if tool["name"] == name:
            return " ".join(tool["description"].split())
    raise AssertionError(f"{name} not listed")


def _readme_section(name: str) -> str:
    match = re.search(rf"^### `{name}`\n(.*?)(?=^### |\Z)", README, re.S | re.M)
    assert match, name
    return " ".join(match.group(1).split())


def test_log_action_description_says_it_is_the_agent_declaration() -> None:
    text = _description("log_action")
    assert text.startswith(
        "Record, under an active mandate, an action the AI agent declares it performed."
    )
    assert "The entry is the agent's declaration" in text
    assert "does not prove that the action took place" in text
    assert "record_action_receipt" in text
    assert "does not compare the action text with the token's action hash" in text
    assert "unless every later hash is recomputed" in text
    assert "not suspended" in text


def test_log_action_description_no_longer_reads_as_proof_or_compliance() -> None:
    text = _description("log_action")
    assert "for audit and compliance" not in text
    assert "action performed by an AI agent" not in text
    assert "the action was performed" not in text


def test_log_action_arguments_are_described_as_declared() -> None:
    text = _description("log_action")
    assert "under which the agent declares it acted" in text
    assert "Description of the action, as the agent declares it." in text


def test_get_proof_description_calls_the_actions_declarations() -> None:
    text = _description("get_proof")
    assert "the actions the agent declared with log_action" in text
    assert "its declarations, not a proof that they took place" in text
    assert "all logged actions" not in text
    assert "including all actions" not in text


def test_readme_log_action_section_says_declaration_not_proof() -> None:
    section = _readme_section("log_action")
    assert section.startswith(
        "Record, under an active mandate, an action the agent declares it performed."
    )
    assert (
        "mandatia does not watch the agent and does not prove that the action took place. "
        "What the registry proves is the authorization"
    ) in section
    assert "It does not compare the `action` text with the token's action hash" in section
    assert "unless every later hash is recomputed" in section
    assert "is detected." not in section
    assert "under which the agent declares it acted" in section
    assert "Description of the action, as the agent declares it" in section
    assert "Cryptographically chained to previous actions." not in section


def test_readme_get_proof_section_calls_the_actions_declarations() -> None:
    section = _readme_section("get_proof")
    assert "its declarations, not a proof that they took place" in section
    assert "including all actions" not in section


def test_agents_md_log_action_row_says_declaration() -> None:
    row = next(line for line in AGENTS.splitlines() if line.startswith("| `log_action` |"))
    assert "an action the agent declares it performed" in row
    assert "not a proof that it took place" in row


def test_readme_quickstart_logging_step_says_declaration() -> None:
    step = " ".join(
        README.split("4. `log_action(mandate_id, action, action_token=...)`")[1]
        .split("5. ")[0]
        .split()
    )
    assert (
        "the entry is the agent's declaration of what it did, not a proof that it took place"
        in step
    )
    assert "statement by the agent's operator" not in step


def test_agents_md_and_llms_txt_intros_say_declaration() -> None:
    intro = " ".join(AGENTS.split("Repository:")[0].split())
    assert "journal of what the agent declares it then did" in intro
    assert "not a proof that it took place" in intro
    llms = (ROOT / "llms.txt").read_text(encoding="utf-8").splitlines()[2]
    assert "journal of the actions the agent declares" in llms
    assert "journal of the agent's actions" not in llms

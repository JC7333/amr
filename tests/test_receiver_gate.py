"""The receiver gate example: a tool runs only with a token signed for that very action.

The demonstration runs end to end (each step checked), and the gate itself is tested
call by call: no token, the same token twice, forged or unsigned token, wrong audience
or issuer, expired token, token of another action, of other arguments or of another
action type, mandate withdrawn or suspended after the token was issued, and the receipt
left in the registry.
"""

import base64
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from amr.config import settings
from amr.crypto.signing import generate_signing_key, load_public_key
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.issue_action_token import issue_action_token
from amr.tools.revoke_mandate import revoke_mandate

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "receiver_gate.py"
DOC_EN = ROOT / "docs" / "receiver-gate.md"
DOC_FR = ROOT / "docs" / "receiver-gate.fr.md"

EXPECTED_STEPS = (
    "ok: a mandate for the billing agent is registered",
    "ok: a call with the token for this payment runs, and the receipt says executed",
    "ok: the same token a second time is refused (token_already_used)",
    "ok: a call without a token is refused (token_missing)",
    "ok: an expired token is refused (token_expired), and the refusal is recorded",
    "ok: a token for paying INV-1 does not pay INV-9 (action_mismatch)",
    "ok: a token for reading an invoice does not pay it (action_type_mismatch)",
    "ok: the mandate is withdrawn",
    "ok: a token issued before the withdrawal is refused by the registry check "
    "(mandate_status_revoked)",
    "ok: the tool ran once, for the only valid call",
)

spec = importlib.util.spec_from_file_location("receiver_gate", EXAMPLE)
assert spec is not None and spec.loader is not None
gate_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate_module)

RECEIVER = "receiver:test-erp"
AGENT = "agent:test-billing"


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "test_key.pem"
    pub = tmp_path / "test_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


class Recorder(gate_module.RegistryClient):
    """The in-process client, remembering what the gate asked the registry."""

    def __init__(self) -> None:
        self.checks: list[str] = []
        self.receipts: list[tuple[str, str | None]] = []

    async def check(self, token: str, audience: str, expected_action_hash: str) -> dict:
        self.checks.append(token)
        return await super().check(token, audience, expected_action_hash)

    async def receipt(self, token, audience, outcome, refusal_reason=None) -> dict:
        self.receipts.append((outcome, refusal_reason))
        return await super().receipt(token, audience, outcome, refusal_reason)


async def _mandate(**overrides: object) -> str:
    params: dict = {
        "principal_id": "org:test",
        "agent_id": AGENT,
        "scope": "Pay invoices",
        "legal_basis_regulation": "Internal delegation",
        "legal_basis_article": "Item 1",
        "duration_hours": 24,
        "allowed_actions": ["invoice.pay", "invoice.read"],
    }
    params.update(overrides)
    created = json.loads(await create_mandate(**params))
    assert created["status"] == "created", created
    return created["mandate_id"]


async def _token(mandate_id: str, action: str = "pay INV-1", action_type: str = "invoice.pay",
                 metadata: dict | None = None, **extra: object) -> str:
    answer = json.loads(await issue_action_token(
        mandate_id, AGENT, action, RECEIVER,
        action_metadata_json=json.dumps(metadata or {"invoice": "INV-1"}),
        action_type=action_type, **extra,
    ))
    assert "token" in answer, answer
    return answer["token"]


def _gate(registry=None, public_key=None, audience: str = RECEIVER, issuer=None):
    return gate_module.ReceiverGate(
        audience=audience,
        issuer=issuer or settings.token_issuer,
        registry_public_key=public_key or load_public_key(),
        registry=registry or Recorder(),
    )


class Tool:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, **arguments: str) -> str:
        self.calls.append(arguments)
        return "done"


async def _call(gate, token, tool=None, action="pay INV-1", action_type="invoice.pay",
                arguments=None, irreversible=True):
    return await gate.call(tool or Tool(), token=token, action=action, action_type=action_type,
                           arguments=arguments or {"invoice": "INV-1"},
                           irreversible=irreversible)


# --- the demonstration --------------------------------------------------------------


def test_the_demonstration_runs_and_checks_every_step() -> None:
    run = subprocess.run(  # noqa: S603  (our own example, run with this interpreter)
        [sys.executable, str(EXAMPLE)], capture_output=True, text=True, timeout=120, cwd=ROOT
    )
    assert run.returncode == 0, run.stdout + run.stderr
    lines = [line for line in run.stdout.splitlines() if line.startswith("ok: ")]
    assert tuple(lines) == EXPECTED_STEPS
    assert "All receiver gate steps behaved as documented." in run.stdout


@pytest.mark.parametrize("doc", [DOC_EN, DOC_FR])
def test_the_documentation_names_the_example_and_every_refusal(doc: Path) -> None:
    text = doc.read_text(encoding="utf-8")
    assert "examples/receiver_gate.py" in text
    for reason in ("token_missing", "token_already_used", "token_expired", "action_mismatch",
                   "action_type_mismatch", "mandate_status_revoked", "check_action_token",
                   "record_action_receipt"):
        assert reason in text, (doc.name, reason)


# --- the gate, call by call -----------------------------------------------------------


async def test_a_valid_call_runs_once_and_leaves_an_executed_receipt(temp_db: Path) -> None:
    mid = await _mandate()
    registry = Recorder()
    tool = Tool()
    result = await _call(_gate(registry), await _token(mid), tool)
    assert result.allowed and result.reason == "ok" and result.result == "done"
    assert tool.calls == [{"invoice": "INV-1"}]
    assert registry.receipts == [("executed", None)]
    assert result.receipt["outcome"] == "executed"
    proof = json.loads(await get_proof(mid))
    assert proof["chain_integrity"]["receipts_intact"] is True


async def test_no_token_no_call(temp_db: Path) -> None:
    tool = Tool()
    for token in (None, ""):
        result = await _call(_gate(), token, tool)
        assert not result.allowed and result.reason == "token_missing"
    assert tool.calls == []


async def test_a_token_signed_by_another_key_is_refused(temp_db: Path) -> None:
    mid = await _mandate()
    token = await _token(mid)
    other = ed25519.Ed25519PrivateKey.generate()
    claims = jwt.decode(token, options={"verify_signature": False})
    forged = jwt.encode(claims, other, algorithm="EdDSA")
    tool = Tool()
    for irreversible in (True, False):
        registry = Recorder()
        result = await _call(_gate(registry), forged, tool, irreversible=irreversible)
        assert not result.allowed and result.reason == "bad_signature"
        assert result.receipt is None and registry.checks == []
    assert tool.calls == []


async def test_an_unsigned_token_is_refused(temp_db: Path) -> None:
    mid = await _mandate()
    claims = jwt.decode(await _token(mid), options={"verify_signature": False})
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    tool = Tool()
    result = await _call(_gate(), f"{header}.{body}.", tool)
    assert not result.allowed and result.reason == "malformed"
    assert tool.calls == []


async def test_a_token_for_another_receiver_is_refused(temp_db: Path) -> None:
    mid = await _mandate()
    tool = Tool()
    result = await _call(_gate(audience="receiver:someone-else"), await _token(mid), tool)
    assert not result.allowed and result.reason == "wrong_audience"
    assert tool.calls == []


async def test_a_token_from_another_issuer_is_refused(temp_db: Path) -> None:
    mid = await _mandate()
    tool = Tool()
    result = await _call(_gate(issuer="amr://another-registry"), await _token(mid), tool)
    assert not result.allowed and result.reason == "wrong_issuer"
    assert tool.calls == []


async def test_an_expired_token_is_refused_and_recorded(temp_db: Path) -> None:
    import asyncio

    mid = await _mandate()
    token = await _token(mid, lifetime_override_seconds=1)
    await asyncio.sleep(2.2)
    registry = Recorder()
    tool = Tool()
    result = await _call(_gate(registry), token, tool)
    assert not result.allowed and result.reason == "token_expired"
    assert registry.receipts == [("refused", "token_expired")]
    assert result.receipt["outcome"] == "refused"
    # Offline alone, without asking the registry: still refused.
    offline = Recorder()
    result = await _call(_gate(offline), token, tool, irreversible=False)
    assert not result.allowed and result.reason == "token_expired"
    assert offline.checks == []
    assert tool.calls == []


async def test_a_token_for_another_action_is_refused(temp_db: Path) -> None:
    tool = Tool()
    for kwargs in ({"action": "pay INV-9"}, {"arguments": {"invoice": "INV-9"}},
                   {"arguments": {"invoice": "INV-1", "amount": "999"}}):
        for irreversible in (True, False):  # offline alone must see it too
            registry = Recorder()
            mid = await _mandate()  # one token per (mandate, action) at a time
            result = await _call(_gate(registry), await _token(mid), tool,
                                 irreversible=irreversible, **kwargs)
            assert not result.allowed and result.reason == "action_mismatch", kwargs
            assert registry.checks == []
    assert tool.calls == []


async def test_a_token_for_another_action_type_is_refused(temp_db: Path) -> None:
    mid = await _mandate()
    token = await _token(mid, action_type="invoice.read")
    tool = Tool()
    result = await _call(_gate(), token, tool)
    assert not result.allowed and result.reason == "action_type_mismatch"
    assert tool.calls == []


async def test_a_withdrawn_mandate_is_seen_before_an_irreversible_action(temp_db: Path) -> None:
    mid = await _mandate()
    token = await _token(mid)
    assert json.loads(await revoke_mandate(mid, "end"))["status"] == "revoked"
    registry = Recorder()
    tool = Tool()
    result = await _call(_gate(registry), token, tool)
    assert not result.allowed and result.reason == "mandate_status_revoked"
    assert registry.checks == [token]
    assert registry.receipts == [("refused", "mandate_status_revoked")]
    assert tool.calls == []


async def test_a_reversible_action_skips_the_registry_unless_the_token_asks(
    temp_db: Path,
) -> None:
    mid = await _mandate()
    registry = Recorder()
    result = await _call(_gate(registry), await _token(mid), irreversible=False)
    assert result.allowed and registry.checks == []
    risky = await _mandate(risk_classes=[{"name": "money", "actions": ["invoice.pay"],
                                          "max_token_seconds": 60, "registry_check": True}])
    token = await _token(risky)
    assert json.loads(await revoke_mandate(risky, "end"))["status"] == "revoked"
    result = await _call(_gate(registry), token, irreversible=False)
    assert not result.allowed and result.reason == "mandate_status_revoked"
    assert registry.checks == [token]


async def test_the_same_token_twice_runs_once(temp_db: Path) -> None:
    mid = await _mandate()
    token = await _token(mid)
    registry = Recorder()
    gate = _gate(registry)
    tool = Tool()
    first = await _call(gate, token, tool)
    second = await _call(gate, token, tool)
    assert first.allowed
    assert not second.allowed and second.reason == "token_already_used"
    assert tool.calls == [{"invoice": "INV-1"}]
    assert registry.receipts == [("executed", None)]


async def test_a_token_refused_once_stays_refused(temp_db: Path) -> None:
    """A refusal for another call must not leave the token usable later, nor a later
    'executed' receipt contradicted by the refusal recorded first."""
    mid = await _mandate()
    token = await _token(mid)
    registry = Recorder()
    gate = _gate(registry)
    tool = Tool()
    wrong = await _call(gate, token, tool, arguments={"invoice": "INV-X"})
    right = await _call(gate, token, tool)
    assert wrong.reason == "action_mismatch"
    assert not right.allowed and right.reason == "token_already_used"
    assert tool.calls == []
    assert registry.receipts == [("refused", "action_mismatch")]


async def test_the_tool_runs_with_the_hashed_arguments_only(temp_db: Path) -> None:
    mid = await _mandate()
    arguments = {"invoice": "INV-3", "amount": "80.00"}
    token = await _token(mid, metadata=arguments)
    tool = Tool()
    result = await _call(_gate(), token, tool, arguments=arguments)
    assert result.allowed
    assert tool.calls == [arguments]


async def test_arguments_must_be_strings(temp_db: Path) -> None:
    mid = await _mandate()
    tool = Tool()
    result = await _call(_gate(), await _token(mid), tool, arguments={"invoice": 1})
    assert not result.allowed and result.reason == "arguments_not_strings"
    assert tool.calls == []


async def test_a_suspended_mandate_is_seen_before_an_irreversible_action(
    temp_db: Path,
) -> None:
    from cryptography.hazmat.primitives import serialization

    from amr.crypto.principal import b64url_encode
    from amr.tools.suspend_mandate import prepare_suspension_signature, suspend_mandate

    officer = ed25519.Ed25519PrivateKey.generate()
    officer_pub = b64url_encode(officer.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    mid = await _mandate(suspension_keys=[officer_pub])
    token = await _token(mid)
    prepared = json.loads(await prepare_suspension_signature(mid, "suspend", "check", officer_pub))
    signature = b64url_encode(officer.sign(prepared["payload"].encode("utf-8")))
    suspended = json.loads(
        await suspend_mandate(mid, "check", officer_pub, signature, prepared["signed_at"])
    )
    assert suspended["status"] == "suspended", suspended
    registry = Recorder()
    tool = Tool()
    result = await _call(_gate(registry), token, tool)
    assert not result.allowed and result.reason == "mandate_status_suspended"
    assert registry.receipts == [("refused", "mandate_status_suspended")]
    assert tool.calls == []

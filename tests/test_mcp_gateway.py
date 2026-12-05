"""The MCP gateway and the pre-tool hook (examples/mcp_gateway.py, examples/pre_tool_hook.py).

The gateway puts the receiver gate in front of an existing MCP server; the hook asks the
registry before a coding agent's tool call. Both must refuse by default: a tool not
listed, a call without a token, a registry that fails.
"""

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from amr.config import settings
from amr.crypto.signing import generate_signing_key, load_public_key
from amr.tools.create_mandate import create_mandate
from amr.tools.issue_action_token import issue_action_token
from amr.tools.revoke_mandate import revoke_mandate

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = ROOT / "examples" / "mcp_gateway.py"
HOOK = ROOT / "examples" / "pre_tool_hook.py"
DOC_EN = ROOT / "docs" / "mcp-gateway.md"
DOC_FR = ROOT / "docs" / "mcp-gateway.fr.md"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gw = _load("mcp_gateway", GATEWAY)
hook = _load("pre_tool_hook", HOOK)
receiver_gate = sys.modules["receiver_gate"]

RECEIVER = "receiver:test-erp"
AGENT = "agent:test-billing"

GATEWAY_STEPS = (
    "ok: a mandate for the billing agent is registered",
    "ok: the agent sees the two gated tools only, each requiring amr_token",
    "ok: a call with the token for this payment reaches the invoice server",
    "ok: the same token a second time is refused (token_already_used)",
    "ok: a call without a token is refused (token_missing)",
    "ok: a token for paying INV-1 does not pay INV-9 (action_mismatch)",
    "ok: a tool the policy does not list is refused (tool_not_gated)",
    "ok: a reversible read with its own token goes through",
    "ok: the invoice server ran twice, for the two valid calls only",
    "ok: the gateway's log holds each refusal with its reason, in order",
    "ok: the registry holds two executed receipts and the refused one for INV-9",
)

HOOK_STEPS = (
    "ok: a mandate for the coding agent is registered",
    "ok: an edit inside the mandate runs (exit code 0)",
    "ok: the same allowed command twice runs twice (one token per call)",
    "ok: a deployment the mandate forbids is blocked (exit code 2, action_out_of_scope)",
    "ok: a tool the policy does not list is blocked (tool_not_in_policy)",
    "ok: after the mandate is withdrawn, even a read is blocked (mandate_status_revoked)",
    "ok: the hook's log holds every decision with its reason, in order",
)


@pytest.fixture(autouse=True)
def isolated_signing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv = tmp_path / "test_key.pem"
    pub = tmp_path / "test_key.pub"
    monkeypatch.setattr("amr.config.settings.signing_key_path", priv)
    monkeypatch.setattr("amr.config.settings.public_key_path", pub)
    generate_signing_key(priv, pub)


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


async def _token(mandate_id: str, action: str, action_type: str, metadata: dict) -> str:
    answer = json.loads(await issue_action_token(
        mandate_id, AGENT, action, RECEIVER,
        action_metadata_json=json.dumps(metadata), action_type=action_type,
    ))
    assert "token" in answer, answer
    return answer["token"]


def _string_tool(name: str, *args: str) -> dict:
    return {
        "name": name,
        "description": f"{name} tool",
        "inputSchema": {
            "type": "object",
            "properties": {a: {"type": "string"} for a in args},
            "required": list(args),
        },
    }


UPSTREAM_TOOLS = [
    _string_tool("pay_invoice", "invoice", "amount"),
    _string_tool("read_invoice", "invoice"),
    _string_tool("delete_ledger"),
]


def _policy_data(tmp_path: Path, **overrides: object) -> dict:
    data: dict = {
        "audience": RECEIVER,
        "issuer": "amr://localhost",
        "registry_public_key_path": str(tmp_path / "test_key.pub"),
        "registry": {"command": "amr", "args": [], "env": {}},
        "upstream": {"command": "erp", "args": ["--stdio"]},
        "tools": {
            "pay_invoice": {"action_type": "invoice.pay", "irreversible": True},
            "read_invoice": {"action_type": "invoice.read", "irreversible": False},
        },
    }
    data.update(overrides)
    return data


class FakeResult:
    def __init__(self, text: str, is_error: bool = False) -> None:
        self.text = text
        self.is_error = is_error

    def model_dump(self, by_alias: bool = False, exclude_none: bool = False) -> dict:
        return {"content": [{"type": "text", "text": self.text}], "isError": self.is_error}


class FakeUpstream:
    """The receiver's own MCP server, as the gateway's client session sees it."""

    def __init__(self, error: bool = False, raises: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.error = error
        self.raises = raises

    async def call_tool(self, name: str, arguments: dict) -> FakeResult:
        if self.raises:
            raise RuntimeError("upstream down")
        self.calls.append((name, dict(arguments)))
        return FakeResult("refused by the ERP" if self.error else f"{name} done", self.error)


class Recorder(receiver_gate.RegistryClient):
    """The in-process registry client, remembering what the gate asked."""

    def __init__(self) -> None:
        self.checks: list[str] = []
        self.receipts: list[tuple[str, str | None]] = []

    async def check(self, token: str, audience: str, expected_action_hash: str) -> dict:
        self.checks.append(token)
        return await super().check(token, audience, expected_action_hash)

    async def receipt(self, token, audience, outcome, refusal_reason=None) -> dict:
        self.receipts.append((outcome, refusal_reason))
        return await super().receipt(token, audience, outcome, refusal_reason)


def _gateway(tmp_path: Path, upstream=None, registry=None):
    policy = gw.parse_policy(_policy_data(tmp_path, log_path=str(tmp_path / "decisions.jsonl")))
    registry = registry or Recorder()
    gate = receiver_gate.ReceiverGate(
        audience=RECEIVER,
        issuer=settings.token_issuer,
        registry_public_key=load_public_key(),
        registry=registry,
    )
    gateway = gw.Gateway(
        policy=policy, gate=gate, upstream=upstream or FakeUpstream(),
        tools=gw.gated_tool_definitions(UPSTREAM_TOOLS, policy),
        log=gw.DecisionLog(policy.log_path),
    )
    return gateway, registry


def _reason(result: dict) -> str:
    assert result["isError"] is True
    return json.loads(result["content"][0]["text"])["reason"]


def _log(tmp_path: Path) -> list[dict]:
    path = tmp_path / "decisions.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --- the demonstrations and the documentation --------------------------------------------


@pytest.mark.parametrize(("example", "steps", "last"), [
    (GATEWAY, GATEWAY_STEPS, "All gateway steps behaved as documented."),
    (HOOK, HOOK_STEPS, "All hook steps behaved as documented."),
])
def test_the_demonstration_runs_and_checks_every_step(example, steps, last) -> None:
    run = subprocess.run(  # noqa: S603 - this repository's own example
        [sys.executable, str(example), "--demo"],
        capture_output=True, text=True, timeout=240, cwd=ROOT, check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    lines = [line for line in run.stdout.splitlines() if line.startswith("ok: ")]
    assert lines == list(steps)
    assert run.stdout.rstrip().endswith(last)


@pytest.mark.parametrize("doc", [DOC_EN, DOC_FR])
def test_the_documentation_names_both_examples_and_their_own_refusals(doc: Path) -> None:
    text = doc.read_text(encoding="utf-8")
    for needle in (
        "examples/mcp_gateway.py", "examples/pre_tool_hook.py", "--demo",
        "tool_not_gated", "token_missing", "action_missing", "token_already_used",
        "argument_not_declared", "upstream_error", "upstream_failed", "bad_signature",
        "wrong_audience", "token_expired", "additionalProperties", "patternProperties",
        '"timeout"',
        "action_mismatch", "action_type_mismatch", "tool_not_in_policy",
        "action_out_of_scope", "mandate_status_revoked", "AMR_TOOL_PROFILE=receiver",
        "amr_token", "amr_action", "PreToolUse", '"unlisted": "deny"',
    ):
        assert needle in text, f"{doc.name} does not mention {needle}"
    other = DOC_FR.name if doc == DOC_EN else DOC_EN.name
    assert f"({other})" in text


def test_the_receiver_gate_pages_point_to_the_gateway() -> None:
    assert "(mcp-gateway.md)" in (ROOT / "docs" / "receiver-gate.md").read_text("utf-8")
    assert "(mcp-gateway.fr.md)" in (ROOT / "docs" / "receiver-gate.fr.md").read_text("utf-8")


# --- the gateway policy ------------------------------------------------------------------


def test_a_complete_policy_is_read_and_irreversible_is_the_default(tmp_path: Path) -> None:
    data = _policy_data(tmp_path)
    data["tools"]["pay_invoice"] = {"action_type": "invoice.pay"}
    policy = gw.parse_policy(data)
    assert policy.tools["pay_invoice"].irreversible is True
    assert policy.tools["read_invoice"].irreversible is False
    assert policy.log_path is None


@pytest.mark.parametrize("change", [
    {"tools": {}},
    {"tools": None},
    {"audience": ""},
    {"issuer": None},
    {"registry": None},
    {"upstream": {"command": "erp", "args": "--stdio"}},
    {"upstream": {"command": "erp", "env": {"A": 1}}},
    {"tools": {"pay_invoice": {"action_type": "invoice.pay", "irreversible": "yes"}}},
    {"tools": {"pay_invoice": {"irreversible": True}}},
    {"tools": {"pay_invoice": "invoice.pay"}},
    {"log_path": 3},
    {"tools": {"pay_invoice": {"action_type": "invoice.pay"},
               "refund_invoice": {"action_type": "invoice.pay"}}},
])
def test_an_incomplete_policy_stops_the_gateway(tmp_path: Path, change: dict) -> None:
    with pytest.raises(gw.GatewayConfigError):
        gw.parse_policy(_policy_data(tmp_path, **change))


def test_an_unreadable_policy_file_stops_the_gateway(tmp_path: Path) -> None:
    bad = tmp_path / "policy.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(gw.GatewayConfigError):
        gw.load_policy(bad)
    with pytest.raises(gw.GatewayConfigError):
        gw.load_policy(tmp_path / "absent.json")


def test_only_listed_tools_are_published_each_requiring_token_and_action(tmp_path) -> None:
    policy = gw.parse_policy(_policy_data(tmp_path))
    original = json.dumps(UPSTREAM_TOOLS, sort_keys=True)
    tools = gw.gated_tool_definitions(UPSTREAM_TOOLS, policy)
    assert sorted(tools) == ["pay_invoice", "read_invoice"]
    schema = tools["pay_invoice"]["inputSchema"]
    assert schema["required"] == ["invoice", "amount", "amr_token", "amr_action"]
    assert schema["properties"]["amr_token"]["type"] == "string"
    assert schema["properties"]["amr_action"]["type"] == "string"
    assert "invoice.pay" in tools["pay_invoice"]["description"]
    assert schema["additionalProperties"] is False
    assert json.dumps(UPSTREAM_TOOLS, sort_keys=True) == original  # upstream left untouched


@pytest.mark.parametrize("upstream", [
    [_string_tool("read_invoice", "invoice")],  # pay_invoice missing upstream
    [_string_tool("pay_invoice", "invoice", "amr_token"), _string_tool("read_invoice")],
    [_string_tool("pay_invoice", "amr_action"), _string_tool("read_invoice")],
    [{"name": "pay_invoice", "inputSchema": {"type": "object", "properties": {
        "amount": {"type": "number"}}}}, _string_tool("read_invoice")],
    [{"name": "pay_invoice", "inputSchema": {"type": "object", "properties": {
        "amount": {}}}}, _string_tool("read_invoice")],
    [{"name": "pay_invoice", "inputSchema": {"type": "object", "properties": {},
        "additionalProperties": {"type": "integer"}}}, _string_tool("read_invoice")],
    [{"name": "pay_invoice", "inputSchema": {"type": "object", "properties": {},
        "additionalProperties": True}}, _string_tool("read_invoice")],
    [{"name": "pay_invoice", "inputSchema": {"type": "object", "properties": {},
        "patternProperties": {"^x": {"type": "string"}}}}, _string_tool("read_invoice")],
])
def test_a_tool_that_cannot_be_gated_safely_stops_the_gateway(tmp_path, upstream) -> None:
    policy = gw.parse_policy(_policy_data(tmp_path))
    with pytest.raises(gw.GatewayConfigError):
        gw.gated_tool_definitions(upstream, policy)


# --- the gateway, call by call -------------------------------------------------------------


async def test_a_valid_call_is_forwarded_without_the_amr_arguments(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, registry = _gateway(tmp_path, upstream)
    args = {"invoice": "INV-1", "amount": "120.00"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    result = await gateway.call("pay_invoice", {**args, "amr_token": token,
                                                "amr_action": "pay INV-1"})
    assert result["isError"] is False and result["content"][0]["text"] == "pay_invoice done"
    assert upstream.calls == [("pay_invoice", args)]
    assert registry.receipts == [("executed", None)]
    assert registry.checks == [token]  # irreversible: the registry was asked again
    entry = _log(tmp_path)[-1]
    assert entry["allowed"] is True and entry["reason"] == "ok" and entry["jti"]
    assert entry["receipt"] == "recorded"


async def test_an_argument_the_tool_does_not_declare_is_refused(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, registry = _gateway(tmp_path, upstream)
    args = {"invoice": "INV-1", "amount": "1", "amount_override": "99999"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    result = await gateway.call("pay_invoice", {**args, "amr_token": token,
                                                "amr_action": "pay INV-1"})
    assert _reason(result) == "argument_not_declared"
    assert upstream.calls == [] and registry.receipts == []


async def test_a_value_that_is_not_a_string_is_refused(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream)
    token = await _token(mandate_id, "pay INV-1", "invoice.pay",
                         {"invoice": "INV-1", "amount": "1"})
    result = await gateway.call("pay_invoice", {"invoice": "INV-1", "amount": 1,
                                                "amr_token": token, "amr_action": "pay INV-1"})
    assert _reason(result) == "arguments_not_strings" and upstream.calls == []


class ReceiptDown(Recorder):
    async def receipt(self, token, audience, outcome, refusal_reason=None) -> dict:
        self.receipts.append((outcome, refusal_reason))
        return {"error": "registry_unreachable"}


async def test_a_receipt_the_registry_does_not_take_is_written_in_the_log(tmp_path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream, ReceiptDown())
    args = {"invoice": "INV-2"}
    token = await _token(mandate_id, "read INV-2", "invoice.read", args)
    result = await gateway.call("read_invoice", {**args, "amr_token": token,
                                                 "amr_action": "read INV-2"})
    assert result["isError"] is False and len(upstream.calls) == 1
    entry = _log(tmp_path)[-1]
    assert entry["allowed"] is True and entry["receipt"] == "failed"


async def test_a_tool_not_listed_is_refused_and_never_reached(tmp_path: Path) -> None:
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream)
    assert _reason(await gateway.call("delete_ledger", {})) == "tool_not_gated"
    assert upstream.calls == []
    assert _log(tmp_path)[-1]["reason"] == "tool_not_gated"


@pytest.mark.parametrize("token", [None, "", 7])
async def test_no_token_no_call(tmp_path: Path, token) -> None:
    upstream = FakeUpstream()
    gateway, registry = _gateway(tmp_path, upstream)
    args: dict = {"invoice": "INV-1", "amount": "1", "amr_action": "pay INV-1"}
    if token is not None:
        args["amr_token"] = token
    assert _reason(await gateway.call("pay_invoice", args)) == "token_missing"
    assert upstream.calls == [] and registry.receipts == []
    assert _log(tmp_path)[-1] == {**_log(tmp_path)[-1], "allowed": False,
                                  "reason": "token_missing"}


async def test_a_token_without_its_action_text_is_refused(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream)
    args = {"invoice": "INV-1", "amount": "1"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    assert _reason(await gateway.call("pay_invoice", {**args, "amr_token": token})) == (
        "action_missing"
    )
    assert upstream.calls == []


async def test_the_same_token_twice_reaches_the_server_once(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream)
    args = {"invoice": "INV-1", "amount": "1"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    call = {**args, "amr_token": token, "amr_action": "pay INV-1"}
    assert (await gateway.call("pay_invoice", call))["isError"] is False
    assert _reason(await gateway.call("pay_invoice", call)) == "token_already_used"
    assert len(upstream.calls) == 1


async def test_a_token_for_other_arguments_is_refused_with_a_receipt(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, registry = _gateway(tmp_path, upstream)
    token = await _token(mandate_id, "pay INV-1", "invoice.pay",
                         {"invoice": "INV-1", "amount": "1"})
    result = await gateway.call("pay_invoice", {"invoice": "INV-9", "amount": "1",
                                                "amr_token": token, "amr_action": "pay INV-1"})
    assert _reason(result) == "action_mismatch"
    assert upstream.calls == [] and registry.receipts == [("refused", "action_mismatch")]


async def test_a_read_token_does_not_pay(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream)
    args = {"invoice": "INV-1", "amount": "1"}
    token = await _token(mandate_id, "pay INV-1", "invoice.read", args)
    result = await gateway.call("pay_invoice", {**args, "amr_token": token,
                                                "amr_action": "pay INV-1"})
    assert _reason(result) == "action_type_mismatch" and upstream.calls == []


async def test_a_withdrawn_mandate_stops_an_irreversible_call(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    upstream = FakeUpstream()
    gateway, _ = _gateway(tmp_path, upstream)
    args = {"invoice": "INV-1", "amount": "1"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    await revoke_mandate(mandate_id, "End of the trial")
    result = await gateway.call("pay_invoice", {**args, "amr_token": token,
                                                "amr_action": "pay INV-1"})
    assert _reason(result) == "mandate_status_revoked" and upstream.calls == []


async def test_a_reversible_tool_is_not_rechecked_with_the_registry(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    gateway, registry = _gateway(tmp_path)
    args = {"invoice": "INV-2"}
    token = await _token(mandate_id, "read INV-2", "invoice.read", args)
    result = await gateway.call("read_invoice", {**args, "amr_token": token,
                                                 "amr_action": "read INV-2"})
    assert result["isError"] is False and registry.checks == []


async def test_an_upstream_error_is_passed_on_without_an_executed_receipt(tmp_path) -> None:
    mandate_id = await _mandate()
    gateway, registry = _gateway(tmp_path, FakeUpstream(error=True))
    args = {"invoice": "INV-1", "amount": "1"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    result = await gateway.call("pay_invoice", {**args, "amr_token": token,
                                                "amr_action": "pay INV-1"})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "refused by the ERP"
    assert registry.receipts == []
    entry = _log(tmp_path)[-1]
    assert entry["reason"] == "upstream_error" and entry["allowed"] is True
    assert entry["jti"] and entry["receipt"] == "none"


async def test_an_upstream_that_fails_gives_a_refusal(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    gateway, registry = _gateway(tmp_path, FakeUpstream(raises=True))
    args = {"invoice": "INV-1", "amount": "1"}
    token = await _token(mandate_id, "pay INV-1", "invoice.pay", args)
    result = await gateway.call("pay_invoice", {**args, "amr_token": token,
                                                "amr_action": "pay INV-1"})
    assert _reason(result) == "upstream_failed" and registry.receipts == []
    entry = _log(tmp_path)[-1]
    assert entry["allowed"] is True and entry["jti"] and entry["receipt"] == "none"


async def test_the_log_keeps_neither_the_token_nor_the_arguments(tmp_path: Path) -> None:
    mandate_id = await _mandate()
    gateway, _ = _gateway(tmp_path)
    args = {"invoice": "INV-SECRET-77", "amount": "999.99"}
    token = await _token(mandate_id, "pay it", "invoice.pay", args)
    await gateway.call("pay_invoice", {**args, "amr_token": token, "amr_action": "pay it"})
    raw = (tmp_path / "decisions.jsonl").read_text(encoding="utf-8")
    assert token not in raw and "INV-SECRET-77" not in raw and "999.99" not in raw
    assert len(json.loads(raw.splitlines()[-1])["arguments_sha256"]) == 64


# --- the registry over MCP ---------------------------------------------------------------


class FakeRegistrySession:
    def __init__(self, answer=None, raises: bool = False) -> None:
        self.answer = answer
        self.raises = raises
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict) -> FakeResult:
        self.calls.append((name, arguments))
        if self.raises:
            raise ConnectionError("registry down")
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return FakeResult(text)


@pytest.mark.parametrize("session", [
    FakeRegistrySession(raises=True),
    FakeRegistrySession(answer="not json"),
    FakeRegistrySession(answer=[1, 2]),
    FakeRegistrySession(answer={"valid": "yes"}),
    FakeRegistrySession(answer={"error": "invalid_input"}),
])
async def test_a_registry_that_fails_refuses_the_check(session) -> None:
    answer = await gw.McpRegistryClient(session).check("t", RECEIVER, "h")
    assert answer["valid"] is False and answer["reason"]


async def test_the_registry_check_sends_the_expected_hash_and_passes_a_valid_answer() -> None:
    session = FakeRegistrySession(answer={"valid": True, "jti": "j"})
    answer = await gw.McpRegistryClient(session).check("t", RECEIVER, "h")
    assert answer == {"valid": True, "jti": "j"}
    assert session.calls == [("check_action_token", {
        "token": "t", "audience": RECEIVER, "expected_action_hash": "h"})]


async def test_a_receipt_carries_the_refusal_reason_only_when_there_is_one() -> None:
    session = FakeRegistrySession(answer={"outcome": "executed"})
    client = gw.McpRegistryClient(session)
    await client.receipt("t", RECEIVER, "executed")
    await client.receipt("t", RECEIVER, "refused", "action_mismatch")
    assert session.calls == [
        ("record_action_receipt", {"token": "t", "audience": RECEIVER, "outcome": "executed"}),
        ("record_action_receipt", {"token": "t", "audience": RECEIVER, "outcome": "refused",
                                   "refusal_reason": "action_mismatch"}),
    ]


# --- starting the servers ----------------------------------------------------------------


async def test_the_registry_is_always_started_with_the_receiver_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list = []

    def fake_stdio_client(params):
        seen.append(params)
        raise RuntimeError("stop here")

    monkeypatch.setattr(gw, "stdio_client", fake_stdio_client)
    data = _policy_data(tmp_path)
    data["registry"]["env"] = {"AMR_TOOL_PROFILE": "full"}
    with pytest.raises(RuntimeError, match="stop here"):
        await gw.serve(gw.parse_policy(data))
    assert seen[0].command == "amr" and seen[0].env["AMR_TOOL_PROFILE"] == "receiver"


async def test_a_registry_without_the_receiver_tools_stops_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_connect(stack, command, **env):
        return object()

    async def fake_list(session):
        return [{"name": "check_action_token"}]

    monkeypatch.setattr(gw, "connect", fake_connect)
    monkeypatch.setattr(gw, "list_all_tools", fake_list)
    with pytest.raises(gw.GatewayConfigError, match="record_action_receipt"):
        await gw.serve(gw.parse_policy(_policy_data(tmp_path)))


async def test_an_unreadable_public_key_stops_the_gateway(tmp_path: Path) -> None:
    data = _policy_data(tmp_path, registry_public_key_path=str(tmp_path / "absent.pub"))
    with pytest.raises(gw.GatewayConfigError):
        await gw.serve(gw.parse_policy(data))


def test_the_gateway_refuses_to_start_without_a_policy(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not started"):
        gw.main([str(tmp_path / "absent.json")])
    with pytest.raises(SystemExit, match="usage"):
        gw.main([])


# --- the pre-tool hook -------------------------------------------------------------------


def _hook_policy(mandate_id: str, **overrides: object) -> dict:
    data: dict = {
        "mandate_id": mandate_id,
        "agent_id": AGENT,
        "audience": "workstation:test",
        "tools": {"Bash": "invoice.read", "Deploy": "invoice.delete"},
    }
    data.update(overrides)
    return data


def _event(tool: str, **extra: object) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_input": {"command": "pytest"}, **extra}


@pytest.mark.parametrize("change", [
    {"mandate_id": ""}, {"agent_id": None}, {"audience": 3},
    {"tools": None}, {"tools": {"Bash": ""}}, {"tools": {"Bash": 1}},
    {"unlisted": "maybe"}, {"log_path": 5},
])
def test_an_incomplete_hook_policy_is_refused(change: dict) -> None:
    with pytest.raises(hook.HookPolicyError):
        hook.parse_policy({**_hook_policy("m"), **change})


def test_a_hook_policy_denies_unlisted_tools_by_default() -> None:
    assert hook.parse_policy(_hook_policy("m"))["unlisted"] == "deny"


async def test_a_listed_tool_inside_the_mandate_is_allowed_twice() -> None:
    mandate_id = await _mandate()
    policy = hook.parse_policy(_hook_policy(mandate_id))
    first = await hook.decide(policy, _event("Bash"))
    second = await hook.decide(policy, _event("Bash"))
    assert first[:2] == (True, "ok") and second[:2] == (True, "ok")
    assert first[2] and second[2] and first[2] != second[2]


async def test_a_listed_tool_outside_the_perimeter_is_refused() -> None:
    mandate_id = await _mandate(forbidden_actions=["invoice.delete"])
    policy = hook.parse_policy(_hook_policy(mandate_id))
    allowed, reason, jti = await hook.decide(policy, _event("Deploy"))
    assert (allowed, reason, jti) == (False, "action_out_of_scope", None)


async def test_an_unlisted_tool_is_refused_unless_the_policy_allows_it() -> None:
    mandate_id = await _mandate()
    deny = hook.parse_policy(_hook_policy(mandate_id))
    allow = hook.parse_policy(_hook_policy(mandate_id, unlisted="allow"))
    assert await hook.decide(deny, _event("WebFetch")) == (False, "tool_not_in_policy", None)
    assert await hook.decide(allow, _event("WebFetch")) == (True, "unlisted_allowed", None)


@pytest.mark.parametrize("event", [None, [], {"tool_input": {}}, {"tool_name": 3}])
async def test_a_malformed_event_is_refused(event) -> None:
    policy = hook.parse_policy(_hook_policy("m"))
    assert await hook.decide(policy, event) == (False, "malformed_event", None)


async def test_a_call_id_given_twice_is_not_a_second_authorization() -> None:
    mandate_id = await _mandate()
    policy = hook.parse_policy(_hook_policy(mandate_id))
    assert (await hook.decide(policy, _event("Bash", tool_use_id="call-1")))[0] is True
    assert (await hook.decide(policy, _event("Bash", tool_use_id="call-1")))[0] is False


def _write_policy(tmp_path: Path, data: dict) -> str:
    path = tmp_path / "hook-policy.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_run_hook_allows_and_logs(tmp_path: Path) -> None:
    mandate_id = asyncio.run(_mandate())
    log = tmp_path / "hook.jsonl"
    policy = _write_policy(tmp_path, _hook_policy(mandate_id, log_path=str(log)))
    assert hook.run_hook(policy, json.dumps(_event("Bash"))) == (hook.ALLOW, "")
    entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["allowed"] is True and entry["tool"] == "Bash" and entry["jti"]


def test_run_hook_blocks_with_the_reason_and_logs_it(tmp_path: Path) -> None:
    mandate_id = asyncio.run(_mandate())
    asyncio.run(revoke_mandate(mandate_id, "End"))
    log = tmp_path / "hook.jsonl"
    policy = _write_policy(tmp_path, _hook_policy(mandate_id, log_path=str(log)))
    code, message = hook.run_hook(policy, json.dumps(_event("Bash")))
    assert code == hook.BLOCK and message.endswith("mandate_status_revoked")
    assert json.loads(log.read_text(encoding="utf-8"))["reason"] == "mandate_status_revoked"


@pytest.mark.parametrize("stdin", ["", "{not json", "null"])
def test_run_hook_blocks_an_unreadable_call(tmp_path: Path, stdin: str) -> None:
    policy = _write_policy(tmp_path, _hook_policy("m"))
    assert hook.run_hook(policy, stdin)[0] == hook.BLOCK


def test_run_hook_blocks_with_a_missing_or_invalid_policy(tmp_path: Path) -> None:
    assert hook.run_hook(str(tmp_path / "absent.json"), json.dumps(_event("Bash")))[0] == (
        hook.BLOCK
    )
    bad = _write_policy(tmp_path, _hook_policy("m", tools=["Bash"]))
    code, message = hook.run_hook(bad, json.dumps(_event("Bash")))
    assert code == hook.BLOCK and "policy_invalid" in message


def test_run_hook_blocks_when_the_registry_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args, **kwargs):
        raise OSError("database locked")

    monkeypatch.setattr("amr.tools.issue_action_token.issue_action_token", broken)
    policy = _write_policy(tmp_path, _hook_policy(asyncio.run(_mandate())))
    code, message = hook.run_hook(policy, json.dumps(_event("Bash")))
    assert code == hook.BLOCK and "hook_error" in message


def test_run_hook_blocks_when_the_log_cannot_be_written(tmp_path: Path) -> None:
    mandate_id = asyncio.run(_mandate())
    log = tmp_path / "no-such-dir" / "hook.jsonl"
    policy = _write_policy(tmp_path, _hook_policy(mandate_id, log_path=str(log)))
    code, message = hook.run_hook(policy, json.dumps(_event("Bash")))
    assert code == hook.BLOCK and message.endswith("log_unwritable")


def _hook_process(policy: str, data: bytes, **env: str) -> subprocess.CompletedProcess:
    import os

    return subprocess.run(  # noqa: S603 - this repository's own example
        [sys.executable, str(HOOK), policy], input=data, capture_output=True, timeout=120,
        env={**os.environ, "AMR_DB_PATH": str(settings.db_path),
             "AMR_SIGNING_KEY_PATH": str(settings.signing_key_path),
             "AMR_PUBLIC_KEY_PATH": str(settings.public_key_path), **env},
        check=False,
    )


def test_the_hook_reads_utf8_input_whatever_the_console_encoding(tmp_path: Path) -> None:
    mandate_id = asyncio.run(_mandate())
    policy = _write_policy(tmp_path, _hook_policy(mandate_id))
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo Ł"}},
                       ensure_ascii=False).encode("utf-8")
    run = _hook_process(policy, event, PYTHONIOENCODING="cp1252")
    assert run.returncode == hook.ALLOW, run.stderr


@pytest.mark.parametrize("data", [b"\xff\xfe{", b"", b"[1, 2]"])
def test_the_hook_process_blocks_input_it_cannot_read(tmp_path: Path, data: bytes) -> None:
    policy = _write_policy(tmp_path, _hook_policy("m", unlisted="allow"))
    run = _hook_process(policy, data)
    assert run.returncode == hook.BLOCK, run.stderr

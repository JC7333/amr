"""MCP gateway: the receiver gate in front of an existing MCP server, without writing code.

The receiver gate (examples/receiver_gate.py) is a check to copy into your own service.
This gateway puts the same check in front of an MCP server you already run, as a proxy:
the agent connects to the gateway instead of your server, and the gateway

    1. starts your server and the AMR registry (receiver profile), each over stdio;
    2. republishes only the tools your policy lists, each with two more required
       arguments, amr_token and amr_action; a tool the policy does not list is not
       shown, and a call to it is refused (tool_not_gated);
    3. runs the receiver gate on every call: token required, Ed25519 signature checked
       offline (EdDSA only), one use, the action hash rebuilt from the very arguments it
       forwards, the registry asked again before an irreversible action;
    4. forwards the call to your server only when the gate lets it through, then leaves
       the receipt in the registry (executed, or refused and why);
    5. writes every decision, accepted or refused and why, as one JSON line in its own
       log, including the refusals the registry cannot take a receipt for (no token,
       bad signature, token already used).

    uv run python examples/mcp_gateway.py policy.json      # serve (stdio)
    uv run python examples/mcp_gateway.py --demo           # play the demonstration

The policy is a JSON file:

    {
      "audience": "receiver:example-erp",
      "issuer": "amr://localhost",
      "registry_public_key_path": "/path/to/amr_signing_key.pub",
      "registry": {"command": "uvx", "args": ["mandatia"], "env": {"AMR_DB_PATH": "..."}},
      "upstream": {"command": "python", "args": ["erp_server.py"]},
      "tools": {
        "pay_invoice": {"action_type": "invoice.pay", "irreversible": true},
        "read_invoice": {"action_type": "invoice.read", "irreversible": false}
      },
      "log_path": "/path/to/gateway-decisions.jsonl"
    }

The registry is always started with AMR_TOOL_PROFILE=receiver, whatever the policy
says. The agent asks for its token (issue_action_token) with the tool's arguments as
action_metadata_json, the same action text as amr_action, the policy's action type and
audience. Every argument of a gated tool must be declared as a string, and its schema
must accept no other argument (no additionalProperties, no patternProperties): any other
schema stops the gateway at start. A call that carries an argument the schema does not
declare is refused (argument_not_declared). Two gated tools may not share an action
type: the token's hash does not name the tool, so the action type does.

The demonstration starts the gateway as a separate process, in front of a made-up
invoice server, and plays six calls through it as the agent would. Nothing leaves the
machine. Exit code 0 only if every step behaved as written.
"""

import asyncio
import hashlib
import inspect
import json
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt
import mcp.types as types
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from receiver_gate import ReceiverGate  # noqa: E402  (copy both files together)

TOKEN_ARG = "amr_token"  # noqa: S105 - an argument name, not a password
ACTION_ARG = "amr_action"
RESERVED_ARGS = (TOKEN_ARG, ACTION_ARG)
REGISTRY_TOOLS = ("check_action_token", "record_action_receipt")


class GatewayConfigError(Exception):
    """The policy or the upstream server cannot be served safely: the gateway does not start."""


# --- the policy -------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerCommand:
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class GatedTool:
    action_type: str
    irreversible: bool = True


@dataclass(frozen=True)
class GatewayPolicy:
    audience: str
    issuer: str
    registry_public_key_path: Path
    registry: ServerCommand
    upstream: ServerCommand
    tools: dict[str, GatedTool]
    log_path: Path | None = None


def _text(data: dict, key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise GatewayConfigError(f"{where}: '{key}' must be a non-empty string")
    return value


def _command(data: Any, where: str) -> ServerCommand:
    if not isinstance(data, dict):
        raise GatewayConfigError(f"'{where}' must be an object with a command")
    args = data.get("args", [])
    env = data.get("env", {})
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise GatewayConfigError(f"{where}: 'args' must be a list of strings")
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise GatewayConfigError(f"{where}: 'env' must map strings to strings")
    return ServerCommand(_text(data, "command", where), list(args), dict(env))


def parse_policy(data: Any) -> GatewayPolicy:
    """Read a policy; anything missing or of the wrong type stops the gateway."""
    if not isinstance(data, dict):
        raise GatewayConfigError("the policy must be a JSON object")
    tools = data.get("tools")
    if not isinstance(tools, dict) or not tools:
        raise GatewayConfigError("'tools' must list at least one tool to gate")
    gated: dict[str, GatedTool] = {}
    for name, entry in tools.items():
        if not isinstance(entry, dict):
            raise GatewayConfigError(f"tool {name}: must be an object with an action_type")
        irreversible = entry.get("irreversible", True)
        if not isinstance(irreversible, bool):
            raise GatewayConfigError(f"tool {name}: 'irreversible' must be true or false")
        action_type = _text(entry, "action_type", f"tool {name}")
        if any(other.action_type == action_type for other in gated.values()):
            raise GatewayConfigError(
                f"tool {name}: action_type {action_type} already gates another tool "
                "(a token would run either)"
            )
        gated[name] = GatedTool(action_type, irreversible)
    log_path = data.get("log_path")
    if log_path is not None and not isinstance(log_path, str):
        raise GatewayConfigError("'log_path' must be a string")
    return GatewayPolicy(
        audience=_text(data, "audience", "policy"),
        issuer=_text(data, "issuer", "policy"),
        registry_public_key_path=Path(_text(data, "registry_public_key_path", "policy")),
        registry=_command(data.get("registry"), "registry"),
        upstream=_command(data.get("upstream"), "upstream"),
        tools=gated,
        log_path=Path(log_path) if log_path else None,
    )


def load_policy(path: Path) -> GatewayPolicy:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GatewayConfigError(f"cannot read the policy {path}: {exc}") from exc
    return parse_policy(data)


def gated_tool_definitions(upstream_tools: list[dict], policy: GatewayPolicy) -> dict[str, dict]:
    """The tools the agent sees: the listed ones only, each with amr_token and amr_action.

    Stops the gateway when a listed tool does not exist upstream, already has an argument
    named amr_token or amr_action, or declares an argument that is not a string (the gate
    hashes arguments as strings).
    """
    by_name = {tool["name"]: tool for tool in upstream_tools}
    published: dict[str, dict] = {}
    for name in policy.tools:
        if name not in by_name:
            raise GatewayConfigError(f"tool {name}: listed in the policy, absent upstream")
        tool = json.loads(json.dumps(by_name[name]))  # a deep copy, never the original
        schema = tool.get("inputSchema") or {"type": "object"}
        if schema.get("additionalProperties", False) is not False or "patternProperties" in schema:
            raise GatewayConfigError(
                f"tool {name}: its schema accepts arguments it does not declare"
            )
        properties = dict(schema.get("properties") or {})
        for arg, spec in properties.items():
            if arg in RESERVED_ARGS:
                raise GatewayConfigError(f"tool {name}: upstream already has '{arg}'")
            if not isinstance(spec, dict) or spec.get("type") != "string":
                raise GatewayConfigError(
                    f"tool {name}: argument '{arg}' is not declared as a string"
                )
        properties[TOKEN_ARG] = {
            "type": "string",
            "description": "AMR action token issued for exactly this call (issue_action_token).",
        }
        properties[ACTION_ARG] = {
            "type": "string",
            "description": "The action text given to issue_action_token for this token.",
        }
        required = [r for r in schema.get("required") or [] if r not in RESERVED_ARGS]
        schema = {
            **schema,
            "properties": properties,
            "required": [*required, *RESERVED_ARGS],
            "additionalProperties": False,
        }
        tool["inputSchema"] = schema
        tool["description"] = (
            (tool.get("description") or "").rstrip()
            + f"\n\nBehind an AMR gateway: needs {TOKEN_ARG}, a token for this exact call "
            f"(action_type {policy.tools[name].action_type}, audience {policy.audience}, "
            "metadata = the other arguments)."
        ).lstrip()
        published[name] = tool
    return published


# --- the registry, over MCP -------------------------------------------------------------


class McpRegistryClient:
    """The gate's two registry calls, over an MCP session to the registry (receiver profile).

    Any failure of the registry reads as a refusal of the check (fail closed).
    """

    def __init__(self, session: Any) -> None:
        self.session = session

    async def _call(self, name: str, arguments: dict) -> dict:
        try:
            result = await self.session.call_tool(name, arguments)
            dumped = result.model_dump(by_alias=True)
            text = "".join(
                c.get("text", "") for c in dumped.get("content") or [] if c.get("type") == "text"
            )
            answer = json.loads(text)
        except Exception as exc:  # noqa: BLE001 - the registry's failure, reported as such
            return {"error": "registry_unreachable", "detail": type(exc).__name__}
        if not isinstance(answer, dict):
            return {"error": "registry_unreachable", "detail": "not a JSON object"}
        return answer

    async def check(self, token: str, audience: str, expected_action_hash: str) -> dict:
        answer = await self._call(
            "check_action_token",
            {"token": token, "audience": audience, "expected_action_hash": expected_action_hash},
        )
        if answer.get("valid") is not True:
            reason = answer.get("reason") or answer.get("error") or "registry_refused"
            return {**answer, "valid": False, "reason": reason}
        return answer

    async def receipt(
        self, token: str, audience: str, outcome: str, refusal_reason: str | None = None
    ) -> dict:
        arguments = {"token": token, "audience": audience, "outcome": outcome}
        if refusal_reason is not None:
            arguments["refusal_reason"] = refusal_reason
        return await self._call("record_action_receipt", arguments)


# --- the gateway ------------------------------------------------------------------------


class DecisionLog:
    """One JSON line per decision. Never the token, never the arguments: their SHA-256."""

    def __init__(self, path: Path | None) -> None:
        self.path = path

    def write(self, entry: dict) -> None:
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        if self.path is None:
            print(line, file=sys.stderr, flush=True)
            return
        with self.path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")


class UpstreamToolError(Exception):
    """The upstream tool answered with an error: no executed receipt is left."""

    def __init__(self, result: dict) -> None:
        super().__init__("upstream tool error")
        self.result = result


def refusal(reason: str, tool: str) -> dict:
    """What the agent receives when the gateway refuses a call (MCP CallToolResult)."""
    body = {"allowed": False, "reason": reason, "tool": tool}
    return {"content": [{"type": "text", "text": json.dumps(body)}], "isError": True}


class Gateway:
    """Checks each call with the receiver gate, then forwards it upstream or refuses it."""

    def __init__(
        self,
        *,
        policy: GatewayPolicy,
        gate: ReceiverGate,
        upstream: Any,
        tools: dict[str, dict],
        log: DecisionLog,
    ) -> None:
        self.policy = policy
        self.gate = gate
        self.upstream = upstream
        self.tools = tools
        self.log = log

    def list_tools(self) -> list[dict]:
        return list(self.tools.values())

    def _record(
        self, tool: str, allowed: bool, reason: str, arguments: dict, jti=None, receipt=None
    ) -> None:
        canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
        self.log.write({
            "at": datetime.now(UTC).isoformat(),
            "tool": tool,
            "allowed": allowed,
            "reason": reason,
            "jti": jti,
            "receipt": receipt,
            "arguments_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        })

    async def call(self, name: str, arguments: dict | None) -> dict:
        arguments = dict(arguments or {})
        token = arguments.pop(TOKEN_ARG, None)
        action = arguments.pop(ACTION_ARG, None)
        if name not in self.tools:
            self._record(name, False, "tool_not_gated", arguments)
            return refusal("tool_not_gated", name)
        if not isinstance(token, str) or not token:
            token = None
        if token is not None and (not isinstance(action, str) or not action):
            self._record(name, False, "action_missing", arguments)
            return refusal("action_missing", name)
        declared = self.tools[name]["inputSchema"]["properties"]
        undeclared = [arg for arg in arguments if arg not in declared]
        if undeclared:
            self._record(name, False, "argument_not_declared", arguments)
            return refusal("argument_not_declared", name)
        gated = self.policy.tools[name]
        forwarded_jti: list[str | None] = []

        async def forward(**forwarded: str) -> dict:
            # Reached only once the gate has accepted the token: note its id for the log.
            forwarded_jti.append(jwt.decode(token, options={"verify_signature": False})["jti"])
            result = await self.upstream.call_tool(name, forwarded)
            dumped = result.model_dump(by_alias=True, exclude_none=True)
            if dumped.get("isError"):
                raise UpstreamToolError(dumped)
            return dumped

        try:
            outcome = await self.gate.call(
                forward,
                token=token,
                action=action or "",
                action_type=gated.action_type,
                arguments=arguments,
                irreversible=gated.irreversible,
            )
        except UpstreamToolError as exc:
            # The gate let the call through; the server answered with an error. No receipt.
            self._record(name, True, "upstream_error", arguments, forwarded_jti[0], "none")
            return exc.result
        except Exception:  # noqa: BLE001 - the call may or may not have reached the server
            jti = forwarded_jti[0] if forwarded_jti else None
            self._record(name, bool(forwarded_jti), "upstream_failed", arguments, jti, "none")
            return refusal("upstream_failed", name)
        jti = outcome.claims.get("jti") if outcome.claims else None
        receipt = None
        if outcome.receipt is not None:
            receipt = "failed" if "error" in outcome.receipt else "recorded"
        self._record(name, outcome.allowed, outcome.reason, arguments, jti, receipt)
        if not outcome.allowed:
            return refusal(outcome.reason, name)
        return outcome.result


# --- MCP plumbing, for version 1 and version 2 of the MCP Python SDK ----------------------


def low_level_server(
    name: str,
    list_tools: Callable[[], list[dict]],
    call_tool: Callable[[str, dict | None], Awaitable[dict]],
) -> Server:
    """A low-level MCP server whose tools are given as plain dicts (camelCase keys)."""

    def tools_result() -> types.ListToolsResult:
        return types.ListToolsResult.model_validate({"tools": list_tools()})

    async def call_result(tool: str, arguments: dict | None) -> types.CallToolResult:
        return types.CallToolResult.model_validate(await call_tool(tool, arguments))

    if "on_call_tool" in inspect.signature(Server.__init__).parameters:  # mcp 2.x

        async def on_list_tools(ctx, params) -> types.ListToolsResult:
            return tools_result()

        async def on_call_tool(ctx, params) -> types.CallToolResult:
            return await call_result(params.name, params.arguments)

        return Server(name, on_list_tools=on_list_tools, on_call_tool=on_call_tool)

    server = Server(name)  # mcp 1.x

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return tools_result().tools

    @server.call_tool(validate_input=False)
    async def _call_tool(tool: str, arguments: dict | None) -> types.CallToolResult:
        return await call_result(tool, arguments)

    return server


async def serve_stdio(server: Server) -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


async def connect(stack: AsyncExitStack, command: ServerCommand, **env: str) -> ClientSession:
    params = StdioServerParameters(
        command=command.command, args=command.args, env={**os.environ, **command.env, **env}
    )
    read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def list_all_tools(session: ClientSession) -> list[dict]:
    tools: list[dict] = []
    cursor = None
    while True:
        if cursor is None:
            page = await session.list_tools()
        else:
            page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
        dumped = page.model_dump(by_alias=True, exclude_none=True)
        tools.extend(dumped.get("tools") or [])
        cursor = dumped.get("nextCursor")
        if not cursor:
            return tools


async def serve(policy: GatewayPolicy) -> None:
    """Start the upstream server and the registry, then serve the gated tools on stdio."""
    try:
        public_key = load_pem_public_key(policy.registry_public_key_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise GatewayConfigError(f"cannot read the registry public key: {exc}") from exc
    async with AsyncExitStack() as stack:
        registry = await connect(stack, policy.registry, AMR_TOOL_PROFILE="receiver")
        offered = {tool["name"] for tool in await list_all_tools(registry)}
        missing = [name for name in REGISTRY_TOOLS if name not in offered]
        if missing:
            raise GatewayConfigError(f"the registry does not offer {', '.join(missing)}")
        upstream = await connect(stack, policy.upstream)
        tools = gated_tool_definitions(await list_all_tools(upstream), policy)
        gate = ReceiverGate(
            audience=policy.audience,
            issuer=policy.issuer,
            registry_public_key=public_key,
            registry=McpRegistryClient(registry),
        )
        gateway = Gateway(
            policy=policy, gate=gate, upstream=upstream, tools=tools,
            log=DecisionLog(policy.log_path),
        )
        await serve_stdio(low_level_server("amr-gateway", gateway.list_tools, gateway.call))


# --- the demonstration ------------------------------------------------------------------

TIMEOUT = 60  # seconds, per step
PRINCIPAL = "org:example-clinic/head-of-billing"
AGENT = "agent:example-billing"
RECEIVER = "receiver:example-erp"
SERVER_CODE = "from amr.server import main; main()"


def _string_tool(name: str, description: str, *args: str) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {arg: {"type": "string"} for arg in args},
            "required": list(args),
        },
    }


async def demo_upstream(ledger: Path) -> None:
    """A made-up invoice server: the system behind the gateway. It writes what it did."""
    tools = [
        _string_tool("pay_invoice", "Pay a supplier invoice.", "invoice", "amount"),
        _string_tool("read_invoice", "Read an invoice.", "invoice"),
        _string_tool("delete_ledger", "Delete the whole ledger (never gated)."),
    ]

    async def call(name: str, arguments: dict | None) -> dict:
        with ledger.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"tool": name, "arguments": arguments or {}}) + "\n")
        return {"content": [{"type": "text", "text": f"{name} done"}], "isError": False}

    await serve_stdio(low_level_server("example-erp", lambda: tools, call))


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print(f"ok: {message}")


def _answer(result: Any) -> dict:
    dumped = result.model_dump(by_alias=True)
    content = dumped.get("content") or []
    text = "".join(c.get("text", "") for c in content if c.get("type") == "text")
    try:
        body = json.loads(text)
    except ValueError:
        body = {"text": text}
    return {"is_error": bool(dumped.get("isError")), **body}


async def run_demo(workdir: Path) -> None:
    env = {
        "AMR_DB_PATH": str(workdir / "registry.db"),
        "AMR_SIGNING_KEY_PATH": str(workdir / "registry_key.pem"),
        "AMR_PUBLIC_KEY_PATH": str(workdir / "registry_key.pub"),
    }
    os.environ.update(env)
    from amr.config import settings

    settings.db_path = workdir / "registry.db"
    settings.signing_key_path = workdir / "registry_key.pem"
    settings.public_key_path = workdir / "registry_key.pub"

    from amr.crypto.signing import ensure_signing_key_exists
    from amr.tools.create_mandate import create_mandate
    from amr.tools.issue_action_token import issue_action_token

    ensure_signing_key_exists()
    created = json.loads(await create_mandate(
        principal_id=PRINCIPAL,
        agent_id=AGENT,
        scope="Pay supplier invoices up to 500 EUR",
        legal_basis_regulation="Internal delegation",
        legal_basis_article="Item 1",
        duration_hours=24,
        allowed_actions=["invoice.pay", "invoice.read"],
    ))
    check(created.get("status") == "created", "a mandate for the billing agent is registered")
    mandate_id = created["mandate_id"]

    ledger = workdir / "ledger.jsonl"
    decisions = workdir / "gateway-decisions.jsonl"
    policy = workdir / "policy.json"
    policy.write_text(json.dumps({
        "audience": RECEIVER,
        "issuer": settings.token_issuer,
        "registry_public_key_path": env["AMR_PUBLIC_KEY_PATH"],
        "registry": {"command": sys.executable, "args": ["-c", SERVER_CODE], "env": env},
        "upstream": {
            "command": sys.executable,
            "args": [str(Path(__file__).resolve()), "--demo-upstream", str(ledger)],
        },
        "tools": {
            "pay_invoice": {"action_type": "invoice.pay", "irreversible": True},
            "read_invoice": {"action_type": "invoice.read", "irreversible": False},
        },
        "log_path": str(decisions),
    }), encoding="utf-8")

    async def token_for(action: str, action_type: str, metadata: dict) -> str:
        answer = json.loads(await issue_action_token(
            mandate_id, AGENT, action, RECEIVER,
            action_metadata_json=json.dumps(metadata), action_type=action_type,
        ))
        if "token" not in answer:
            raise SystemExit(f"FAILED: no token: {answer}")
        return answer["token"]

    gateway = ServerCommand(sys.executable, [str(Path(__file__).resolve()), str(policy)])
    async with AsyncExitStack() as stack:
        agent = await asyncio.wait_for(connect(stack, gateway), TIMEOUT)

        async def call(name: str, arguments: dict) -> dict:
            return _answer(await asyncio.wait_for(agent.call_tool(name, arguments), TIMEOUT))

        listed = {t["name"]: t for t in await list_all_tools(agent)}
        check(sorted(listed) == ["pay_invoice", "read_invoice"]
              and "amr_token" in listed["pay_invoice"]["inputSchema"]["required"],
              "the agent sees the two gated tools only, each requiring amr_token")

        inv1 = {"invoice": "INV-1", "amount": "120.00"}
        token1 = await token_for("pay invoice INV-1", "invoice.pay", inv1)
        paid = await call("pay_invoice", {**inv1, "amr_token": token1,
                                          "amr_action": "pay invoice INV-1"})
        check(not paid["is_error"] and paid.get("text") == "pay_invoice done",
              "a call with the token for this payment reaches the invoice server")

        again = await call("pay_invoice", {**inv1, "amr_token": token1,
                                           "amr_action": "pay invoice INV-1"})
        check(again["is_error"] and again["reason"] == "token_already_used",
              "the same token a second time is refused (token_already_used)")

        missing = await call("pay_invoice", inv1)
        check(missing["is_error"] and missing["reason"] == "token_missing",
              "a call without a token is refused (token_missing)")

        token9 = await token_for("pay invoice INV-1 (2)", "invoice.pay", inv1)
        other = await call("pay_invoice", {"invoice": "INV-9", "amount": "120.00",
                                           "amr_token": token9,
                                           "amr_action": "pay invoice INV-1 (2)"})
        check(other["is_error"] and other["reason"] == "action_mismatch",
              "a token for paying INV-1 does not pay INV-9 (action_mismatch)")

        hidden = await call("delete_ledger", {})
        check(hidden["is_error"] and hidden["reason"] == "tool_not_gated",
              "a tool the policy does not list is refused (tool_not_gated)")

        read2 = {"invoice": "INV-2"}
        read_token = await token_for("read invoice INV-2", "invoice.read", read2)
        read = await call("read_invoice", {**read2, "amr_token": read_token,
                                           "amr_action": "read invoice INV-2"})
        check(not read["is_error"], "a reversible read with its own token goes through")

    done = [json.loads(line)["tool"] for line in ledger.read_text().splitlines()]
    check(done == ["pay_invoice", "read_invoice"],
          "the invoice server ran twice, for the two valid calls only")
    logged = [json.loads(line) for line in decisions.read_text().splitlines()]
    reasons = [entry["reason"] for entry in logged if not entry["allowed"]]
    check(reasons == ["token_already_used", "token_missing", "action_mismatch",
                      "tool_not_gated"],
          "the gateway's log holds each refusal with its reason, in order")

    from amr.tools.get_proof import get_proof

    proof = json.loads(await get_proof(mandate_id))
    outcomes = sorted(
        line["receiver_receipt"]["outcome"]
        for line in proof.get("action_trail", [])
        if line.get("receiver_receipt")
    )
    check(outcomes == ["executed", "executed", "refused"],
          "the registry holds two executed receipts and the refused one for INV-9")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--demo"]:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run_demo(Path(tmp)))
        print("All gateway steps behaved as documented.")
        return
    if argv[:1] == ["--demo-upstream"] and len(argv) == 2:
        asyncio.run(demo_upstream(Path(argv[1])))
        return
    if len(argv) != 1:
        raise SystemExit("usage: mcp_gateway.py policy.json | --demo")
    try:
        policy = load_policy(Path(argv[0]))
        asyncio.run(serve(policy))
    except GatewayConfigError as exc:
        raise SystemExit(f"amr gateway not started: {exc}") from exc


if __name__ == "__main__":
    main()

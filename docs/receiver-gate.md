# Receiver gate: require the token before the tool runs

[Version française](receiver-gate.fr.md)

The registry signs or refuses. It does not stand between the agent and your system: an
agent that calls your tool without asking the registry first is not stopped by the
registry. What stops it is the receiver, when it requires a token signed by the
registry for that very call before it acts.

[`examples/receiver_gate.py`](../examples/receiver_gate.py) is that check, short enough
to copy: `ReceiverGate` wraps a tool, `RegistryClient` holds the two calls it makes to
the registry. Run it on your machine:

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/receiver_gate.py
```

It plays seven calls to a payment tool on a throw-away registry and checks each one.
The clinic, the agent and the invoices are made up; nothing leaves the machine.

## What the gate does, in order

1. **No token, no call** (`token_missing`). The tool's arguments must be strings
   (`arguments_not_strings`).
2. **Offline**, with the registry's public key: Ed25519 signature, algorithm fixed to
   EdDSA (never read from the token), `iss`, `aud` (you), `exp`, `nbf`. Refusals:
   `bad_signature`, `malformed`, `wrong_audience`, `wrong_issuer`, `token_expired`,
   `token_not_yet_valid`.
3. **One token, one use.** A token this gate has already seen, accepted or refused, is
   refused (`token_already_used`).
4. **Offline**: the action type sealed in the token (`amr_action_type`) is the one this
   tool performs (`action_type_mismatch`), and `amr_action_hash` equals the hash the
   gate rebuilds from the very arguments the tool is about to run with
   (`action_mismatch`).
5. **Before an irreversible action**, or when the token asks for it
   (`amr_registry_check`), the gate asks the registry again with `check_action_token`:
   a mandate withdrawn or suspended after the token was issued is refused here
   (`mandate_status_revoked`, `mandate_status_suspended`, and the other reasons of
   `check_action_token`).
6. The tool runs, then the gate leaves its receipt with `record_action_receipt`:
   `executed`, or `refused` with the reason (from step 4 on, and for an expired token).

## What to adapt

- `RegistryClient`. The example calls the AMR tools in the same process. In
  production, call `check_action_token` and `record_action_receipt` over your own MCP
  channel to the registry, started with the receiver profile
  (`AMR_TOOL_PROFILE=receiver`), never through the agent: a check result relayed by
  the agent proves nothing.
- The store of used tokens. The example keeps them in memory. With several processes,
  or across a restart, use a shared table where `jti` is unique.
- What the gate hashes. You fix `action_type` for each tool. `arguments` are the exact
  arguments the tool runs with: the agent must ask for its token with these same
  arguments as `metadata`. `action` is the text the agent sent with its call; the hash
  binds it, but it carries no meaning for you. Every argument that matters (an amount,
  a recipient) must be a tool argument, so that it is in the hash.

## Limits

- The gate protects the tools it wraps. A tool left outside it is not protected.
- Between two registry checks, a token stays valid until its `exp` (five minutes by
  default, `AMR_TOKEN_LIFETIME_SECONDS`, never beyond the end of the mandate). Mark an
  action irreversible to have the registry asked at the moment of acting.
- If the tool raises, no receipt is left; the token is used all the same. If the
  registry refuses the receipt, its answer is in `GateResult.receipt`.
- No clock leeway by default (`leeway_seconds=0`): set it if your clock and the
  registry's drift.
- A receipt is what the receiver declares; it is not signed (see
  `docs/action-receipt-spec.md`).
- `examples/scribe_consultation.py` shows the same checks over MCP, with three servers.
- Without writing code: [`docs/mcp-gateway.md`](mcp-gateway.md) puts this gate in front
  of an MCP server as a gateway, and gives a pre-tool hook for coding agents.

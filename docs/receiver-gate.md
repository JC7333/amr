# Receiver gate: require the token before the tool runs

[Version française](receiver-gate.fr.md)

The registry signs or refuses. It does not stand between the agent and your system: an
agent that calls your tool without asking the registry first is not stopped by the
registry. What stops it is the receiver, when it requires a token signed by the
registry for that very action before it acts.

[`examples/receiver_gate.py`](../examples/receiver_gate.py) is that check, short enough
to copy: `ReceiverGate` wraps a tool, `RegistryClient` holds the two calls it makes to
the registry. Run it on your machine:

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/receiver_gate.py
```

It plays six calls to a payment tool on a throw-away registry and checks each one. The
clinic, the agent and the invoices are made up; nothing leaves the machine.

## What the gate does, in order

1. **No token, no call** (`token_missing`).
2. **Offline**, with the registry's public key: Ed25519 signature, algorithm fixed to
   EdDSA (never read from the token), `iss`, `aud` (you), `exp`, `nbf`. Refusals:
   `bad_signature`, `malformed`, `wrong_audience`, `wrong_issuer`, `token_expired`,
   `token_not_yet_valid`.
3. **Offline**: the action type sealed in the token (`amr_action_type`) is the one this
   tool performs (`action_type_mismatch`), and `amr_action_hash` equals the hash the
   gate rebuilds from what it is about to do, written by you from the call, never taken
   from what the agent says (`action_mismatch`).
4. **Before an irreversible action**, or when the token asks for it
   (`amr_registry_check`), the gate asks the registry again with `check_action_token`:
   a mandate withdrawn or suspended after the token was issued is refused here
   (`mandate_status_revoked`, `mandate_status_suspended`, and the other reasons of
   `check_action_token`).
5. The tool runs, then the gate leaves its receipt with `record_action_receipt`:
   `executed`, or `refused` with the reason when the token was one the registry signed.

## What to adapt

Only `RegistryClient`. The example calls the AMR tools in the same process. In
production, call `check_action_token` and `record_action_receipt` over your own MCP
channel to the registry, started with the receiver profile (`AMR_TOOL_PROFILE=receiver`),
never through the agent: a check result relayed by the agent proves nothing. Write
`action`, `action_type` and `metadata` from your side of the call; they must be the
values the agent used when it asked for the token.

## Limits

- The gate protects the tools it wraps. A tool left outside it is not protected.
- Between two registry checks, a token stays valid until its `exp` (five minutes by
  default, `AMR_TOKEN_LIFETIME_SECONDS`, never beyond the end of the mandate). Mark an
  action irreversible to have the registry asked at the moment of acting.
- A receipt is what the receiver declares; it is not signed (see
  `docs/action-receipt-spec.md`).
- `examples/scribe_consultation.py` shows the same checks over MCP, with three servers.

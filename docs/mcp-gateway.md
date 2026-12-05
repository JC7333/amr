# Put the token check in front of your tools without writing code

[Version française](mcp-gateway.fr.md)

The registry signs or refuses; it does not stand between an agent and your tools. The
[receiver gate](receiver-gate.md) is the check that does, as code to copy into your
service. This page gives two ready-made forms of the same idea, for when you would
rather configure than code:

- [`examples/mcp_gateway.py`](../examples/mcp_gateway.py): an **MCP gateway** in front
  of an MCP server you already run. The agent connects to the gateway, never to your
  server.
- [`examples/pre_tool_hook.py`](../examples/pre_tool_hook.py): a **pre-tool hook** for
  a coding agent on a workstation (Claude Code `PreToolUse`). The agent's client asks
  the hook before every tool call.

Both run on your machine and play their own demonstration:

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/mcp_gateway.py --demo
uv run python examples/pre_tool_hook.py --demo
```

The clinic, the agents, the invoices and the laptop are made up; nothing leaves the
machine.

## The MCP gateway (receiver side)

Started with a JSON policy (`uv run python examples/mcp_gateway.py policy.json`), it:

1. starts your MCP server (`upstream`) and the AMR registry (`registry`), each over
   stdio; the registry is always started with `AMR_TOOL_PROFILE=receiver`, whatever the
   policy says;
2. republishes **only the tools the policy lists**, each with two more required
   arguments, `amr_token` and `amr_action`. A tool the policy does not list is not
   shown, and a call to it is refused (`tool_not_gated`);
3. runs the receiver gate on every call (`token_missing`, `bad_signature`,
   `wrong_audience`, `token_expired`, `token_already_used`, `action_type_mismatch`,
   `action_mismatch`, and the registry's own reasons before an irreversible action,
   such as `mandate_status_revoked`). A token given without its `amr_action` is refused
   (`action_missing`), and so is a call with an argument the tool does not declare
   (`argument_not_declared`);
4. forwards the call to your server only when the gate lets it through, and leaves the
   receipt in the registry: `executed`, or `refused` with the reason;
5. writes every decision as one JSON line in its log (`log_path`, or standard error):
   time, tool, allowed or not, reason, token id, whether the registry took the receipt
   (`receipt`: `recorded`, `failed` or `none`), and the SHA-256 of the arguments, never
   the token nor the arguments themselves. A call the gate let through but the server
   answered with an error (`upstream_error`), or that failed on the way
   (`upstream_failed`), is written as allowed, with its token id. This log also keeps the refusals the
   registry cannot take a receipt for (no token, a token it did not sign, a token
   already used).

The policy:

```json
{
  "audience": "receiver:example-erp",
  "issuer": "amr://localhost",
  "registry_public_key_path": "/path/to/amr_signing_key.pub",
  "registry": {"command": "uvx", "args": ["mandatia"], "env": {"AMR_DB_PATH": "/path/to/amr_mandates.db"}},
  "upstream": {"command": "python", "args": ["erp_server.py"]},
  "tools": {
    "pay_invoice": {"action_type": "invoice.pay", "irreversible": true},
    "read_invoice": {"action_type": "invoice.read", "irreversible": false}
  },
  "log_path": "/path/to/gateway-decisions.jsonl"
}
```

`irreversible` is true unless you write false: the registry is then asked again at the
moment of acting. The agent asks for its token with `issue_action_token`: the policy's
`audience` and `action_type`, the tool's arguments (without `amr_token` and
`amr_action`) as `action_metadata_json`, and the same action text it then sends as
`amr_action`.

The gateway does not start (and says why) when the policy is incomplete, when a listed
tool is absent from your server, when one of its arguments is already called
`amr_token` or `amr_action`, when it declares an argument that is not a string (the
gate hashes arguments as strings), when its schema accepts arguments it does not
declare (`additionalProperties` other than false, `patternProperties`), when two tools
share an action type (the token's hash names the action type, not the tool, so one
token would run either), or when the registry does not offer `check_action_token` and
`record_action_receipt`.

## The pre-tool hook (deployer side, coding agents)

The hook reads the tool call on standard input, maps the tool name to an action type
with its policy, and asks the local registry for a token for this very call
(`issue_action_token`: mandate active, unexpired, action type allowed and not forbidden,
along the whole delegation chain). Token issued: exit code 0, the call runs. Otherwise:
exit code 2, the call is blocked, and the reason goes to standard error, which the
client shows to the agent (`action_out_of_scope`, `mandate_status_revoked`,
`tool_not_in_policy`, ...). Any failure (unreadable policy or input, registry error,
log that cannot be written) blocks the call. Each decision is one JSON line in its log.

```json
{
  "mandate_id": "...",
  "agent_id": "agent:example-coder",
  "audience": "workstation:example-laptop",
  "tools": {"Bash": "shell.run", "Edit": "file.write", "Write": "file.write", "Read": "file.read"},
  "unlisted": "deny",
  "log_path": "/path/to/hook-decisions.jsonl"
}
```

In Claude Code, in `.claude/settings.json`:

```json
{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
  "command": "uv run --directory /path/to/amr python examples/pre_tool_hook.py /path/to/hook-policy.json",
  "timeout": 30}]}]}}
```

The registry is the one named by `AMR_DB_PATH` and `AMR_SIGNING_KEY_PATH` in the
hook's environment. Each call gets its own token (the action text carries the call's
`tool_use_id`, or a random id), so the same command can run twice.

## Limits

- The gateway protects the tools it serves. An agent that can reach your server
  without the gateway is not stopped by it: keep the server reachable only through the
  gateway.
- The store of used tokens is in memory: a token used before a restart of the gateway
  can be used again after it, until its `exp`. With several gateways, use a shared
  store where `jti` is unique (see the receiver gate).
- If your tool answers with an error, or the call fails on the way, the gateway passes
  the error on and leaves no receipt; the token is used all the same. If the registry
  does not take an `executed` receipt, the call has run: the log says `"receipt":
  "failed"`.
- The hook blocks only through its exit code 2. Claude Code runs the call when the
  hook cannot start (wrong command, missing Python) or exceeds its `timeout`: test the
  command once by hand, and keep the `timeout`.
- The hook checks the mandate on the agent's side; it does not replace the receiver's
  check. It holds only as long as the agent cannot change the hook settings or the
  policy: give `file.write` on those files to no agent.
- The hook binds the token to the SHA-256 of the tool input, not to its meaning: the
  action type comes from the tool name alone (`Bash` is `shell.run`, whatever the
  command).
- Both logs are files that you keep; they are not chained or signed. The receipts the
  gateway leaves are in the registry's chain (`get_proof`, `action_trail`).

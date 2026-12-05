"""Pre-tool hook: a coding agent on a workstation runs a tool only if its mandate allows it.

For a coding agent that runs tools on a developer's machine (shell, file edits, MCP
tools). The agent's client calls this hook before every tool call, with the call as JSON
on standard input (Claude Code: a PreToolUse hook). The hook

    1. maps the tool name to an action type, as the hook policy says; a tool the policy
       does not list is refused (tool_not_in_policy), unless the policy sets
       "unlisted": "allow";
    2. asks the local AMR registry for an action token for this very call
       (issue_action_token: the mandate must be active, unexpired, and allow the action
       type in its perimeter, along the whole delegation chain);
    3. lets the call run (exit code 0) only if the registry issued the token; otherwise
       blocks it (exit code 2) and writes the reason on standard error, which the client
       shows to the agent (Claude Code runs the call on any other exit code, and when the
       hook times out: give the hook an explicit "timeout");
    4. writes every decision, allowed or refused and why, as one JSON line in its log;
    5. refuses when anything goes wrong: unreadable policy or input, registry error
       (fail closed).

Hook policy (JSON):

    {
      "mandate_id": "...",
      "agent_id": "agent:example-coder",
      "audience": "workstation:example-laptop",
      "tools": {"Bash": "shell.run", "Edit": "file.write", "Write": "file.write",
                "Read": "file.read"},
      "unlisted": "deny",
      "log_path": "/path/to/hook-decisions.jsonl"
    }

The registry is the one of AMR_DB_PATH and AMR_SIGNING_KEY_PATH, on this machine. In
Claude Code (.claude/settings.json):

    {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
      "command": "uv run --directory /path/to/amr python examples/pre_tool_hook.py
                  /path/to/hook-policy.json"}]}]}}

    uv run python examples/pre_tool_hook.py --demo    # play the demonstration

Nothing leaves the machine.
"""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ALLOW = 0
BLOCK = 2  # Claude Code: the call is blocked and standard error is shown to the agent


class HookPolicyError(Exception):
    """The hook policy is unusable: every call is refused."""


def parse_policy(data: Any) -> dict:
    if not isinstance(data, dict):
        raise HookPolicyError("the policy must be a JSON object")
    for key in ("mandate_id", "agent_id", "audience"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise HookPolicyError(f"'{key}' must be a non-empty string")
    tools = data.get("tools")
    if not isinstance(tools, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in tools.items()
    ):
        raise HookPolicyError("'tools' must map tool names to action types")
    unlisted = data.get("unlisted", "deny")
    if unlisted not in ("deny", "allow"):
        raise HookPolicyError("'unlisted' must be \"deny\" or \"allow\"")
    log_path = data.get("log_path")
    if log_path is not None and not isinstance(log_path, str):
        raise HookPolicyError("'log_path' must be a string")
    return {**data, "unlisted": unlisted}


async def decide(policy: dict, event: Any) -> tuple[bool, str, str | None]:
    """(allowed, reason, jti) for one tool call, as the registry answers."""
    if not isinstance(event, dict) or not isinstance(event.get("tool_name"), str):
        return False, "malformed_event", None
    tool = event["tool_name"]
    action_type = policy["tools"].get(tool)
    if action_type is None:
        if policy["unlisted"] == "allow":
            return True, "unlisted_allowed", None
        return False, "tool_not_in_policy", None
    tool_input = event.get("tool_input", {})
    canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), default=str)
    call_id = event.get("tool_use_id")
    if not isinstance(call_id, str) or not call_id:
        call_id = uuid.uuid4().hex  # one token per call: the same command twice is two calls
    from amr.tools.issue_action_token import issue_action_token

    answer = json.loads(await issue_action_token(
        policy["mandate_id"],
        policy["agent_id"],
        f"{tool} call {call_id}",
        policy["audience"],
        action_metadata_json=json.dumps({
            "tool": tool,
            "tool_input_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        }),
        action_type=action_type,
    ))
    if isinstance(answer, dict) and isinstance(answer.get("token"), str):
        return True, "ok", answer.get("jti")
    reason = answer.get("reason") if isinstance(answer, dict) else None
    return False, str(reason or "registry_refused"), None


def write_log(path: str | None, entry: dict) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")


def run_hook(policy_path: str, stdin_data: bytes | str) -> tuple[int, str]:
    """The hook itself: (exit code, message for standard error)."""
    log_path = None
    tool = None
    try:
        policy = parse_policy(json.loads(Path(policy_path).read_text(encoding="utf-8")))
        log_path = policy.get("log_path")
        if isinstance(stdin_data, bytes):
            stdin_data = stdin_data.decode("utf-8")  # the hook input is UTF-8 JSON
        event = json.loads(stdin_data)
        tool = event.get("tool_name") if isinstance(event, dict) else None
        allowed, reason, jti = asyncio.run(decide(policy, event))
    except HookPolicyError as exc:
        allowed, reason, jti = False, f"policy_invalid: {exc}", None
    except Exception as exc:  # noqa: BLE001 - any failure refuses the call (fail closed)
        allowed, reason, jti = False, f"hook_error: {type(exc).__name__}", None
    try:
        write_log(log_path, {
            "at": datetime.now(UTC).isoformat(),
            "tool": tool,
            "allowed": allowed,
            "reason": reason,
            "jti": jti,
        })
    except OSError:
        allowed, reason = False, "log_unwritable"
    if allowed:
        return ALLOW, ""
    return BLOCK, f"Refused by the AMR mandate registry: {reason}"


# --- the demonstration ------------------------------------------------------------------


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print(f"ok: {message}")


def demo(workdir: Path) -> None:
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
    from amr.tools.revoke_mandate import revoke_mandate

    ensure_signing_key_exists()
    created = json.loads(asyncio.run(create_mandate(
        principal_id="person:example-developer",
        agent_id="agent:example-coder",
        scope="Read and edit the project files, run the tests",
        legal_basis_regulation="Internal delegation",
        legal_basis_article="Item 1",
        duration_hours=8,
        allowed_actions=["file.read", "file.write", "shell.run"],
        forbidden_actions=["shell.deploy"],
    )))
    check(created.get("status") == "created", "a mandate for the coding agent is registered")
    log = workdir / "hook-decisions.jsonl"
    policy = workdir / "hook-policy.json"
    policy.write_text(json.dumps({
        "mandate_id": created["mandate_id"],
        "agent_id": "agent:example-coder",
        "audience": "workstation:example-laptop",
        "tools": {"Read": "file.read", "Edit": "file.write", "Bash": "shell.run",
                  "mcp__deploy__release": "shell.deploy"},
        "log_path": str(log),
    }), encoding="utf-8")

    def hook(tool: str, tool_input: dict) -> subprocess.CompletedProcess:
        event = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}
        return subprocess.run(  # noqa: S603 - this very file, with the demo's own inputs
            [sys.executable, str(Path(__file__).resolve()), str(policy)],
            input=json.dumps(event), capture_output=True, text=True, timeout=60,
            env={**os.environ, **env}, check=False,
        )

    edit = hook("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"})
    check(edit.returncode == ALLOW, "an edit inside the mandate runs (exit code 0)")
    tests = [hook("Bash", {"command": "pytest -q"}) for _ in range(2)]
    check(all(r.returncode == ALLOW for r in tests),
          "the same allowed command twice runs twice (one token per call)")
    deploy = hook("mcp__deploy__release", {"target": "production"})
    check(deploy.returncode == BLOCK and "action_out_of_scope" in deploy.stderr,
          "a deployment the mandate forbids is blocked (exit code 2, action_out_of_scope)")
    web = hook("WebFetch", {"url": "https://example.org"})
    check(web.returncode == BLOCK and "tool_not_in_policy" in web.stderr,
          "a tool the policy does not list is blocked (tool_not_in_policy)")
    asyncio.run(revoke_mandate(created["mandate_id"], "End of the session"))
    after = hook("Read", {"file_path": "README.md"})
    check(after.returncode == BLOCK and "mandate_status_revoked" in after.stderr,
          "after the mandate is withdrawn, even a read is blocked (mandate_status_revoked)")
    reasons = [json.loads(line)["reason"] for line in log.read_text().splitlines()]
    check(reasons == ["ok", "ok", "ok", "action_out_of_scope", "tool_not_in_policy",
                      "mandate_status_revoked"],
          "the hook's log holds every decision with its reason, in order")


def main() -> None:
    if sys.argv[1:2] == ["--demo"]:
        with tempfile.TemporaryDirectory() as tmp:
            demo(Path(tmp))
        print("All hook steps behaved as documented.")
        return
    if len(sys.argv) != 2:
        print("usage: pre_tool_hook.py hook-policy.json | --demo", file=sys.stderr)
        sys.exit(BLOCK)
    try:
        code, message = run_hook(sys.argv[1], sys.stdin.buffer.read())
    except BaseException as exc:  # noqa: BLE001 - whatever happens, the call is blocked
        code, message = BLOCK, f"Refused by the AMR mandate registry: hook_error: {exc!r}"
    if message:
        print(message, file=sys.stderr)
    sys.exit(code)


if __name__ == "__main__":
    main()

# AMR — Agent Mandate Registry

AMR is an open-source MCP server that registers and verifies mandates for AI agents: the written
authorization a person or a body gives for its agent (it binds the one who gives it, not the agent).
It provides a cryptographically chained audit trail of agent authorizations and of the actions the agent declares,
designed with EU AI Act Art.26 and eIDAS 2.0 in mind; it does not by itself make a system compliant.

---

## Architecture Decisions

| Decision | Choice | Justification |
|---|---|---|
| MCP framework | FastMCP (mcp[cli]) | Official Python MCP SDK; generates tool schemas from type hints + docstrings |
| Database | SQLite + aiosqlite | Zero-dependency, file-based, ACID, WAL mode for concurrent reads |
| Validation | Pydantic v2 | Fast, strict, native type hints, `extra="forbid"` prevents unknown fields |
| SQL security | Parameterized `?` only | Prevents SQL injection (ruff S608 enforced) |
| Integrity | SHA-256 chain | Git-style tamper-evident chain; no blockchain overhead |
| Tables | Append-only | No UPDATE/DELETE on mandates/action_logs; immutable audit trail |
| License | Apache-2.0 | Permissive, compatible with commercial use and AI Act open-source provisions |
| Package manager | uv | Fast, reproducible, PEP 517 compliant, lockfile included |
| Linter | ruff | Blazing fast, replaces flake8 + isort + bandit (S rules for security) |

---

## Project Structure

```
src/amr/
├── __init__.py
├── config.py          # Settings via pydantic-settings (env prefix: AMR_)
├── server.py          # FastMCP server entrypoint (stdio transport)
├── models/
│   ├── __init__.py
│   ├── mandate.py     # Pydantic models: MandateCreate, Mandate, ActionLog, VerifyResult
│   ├── perimeter.py   # Structured perimeter: allowed/forbidden action types, delegation, limit
│   └── token.py       # Token request and result models
├── crypto/
│   ├── __init__.py
│   └── chain.py       # compute_hash() and verify_chain() — stdlib only
├── db/
│   ├── __init__.py
│   └── engine.py      # init_db(), get_db(), get_last_mandate_hash(), get_last_action_hash()
├── tools/
│   ├── __init__.py
│   ├── create_mandate.py   # Tool: register a new agent mandate
│   ├── verify_mandate.py   # Tool: check if an agent has an active mandate
│   ├── log_action.py       # Tool: log an agent action under a mandate
│   ├── get_proof.py        # Tool: generate a Proof Pack (full audit bundle)
│   └── report_issue.py     # Tool: report a problem with AMR (only network call, opt-in)
└── proof/
    └── __init__.py    # Reserved for future proof format extensions
tests/
├── __init__.py
└── conftest.py
```

---

## Security Rules (Non-Negotiable)

1. **Parameterized SQL only** — All queries use `?` placeholders. Never f-strings or `.format()` in SQL.
2. **Pydantic validation first** — All tool inputs are validated via Pydantic models before DB interaction.
3. **Append-only tables** — `mandates` and `action_logs` are never UPDATEd or DELETEd. Status changes use `mandate_events`.
4. **No secrets in code** — All config via env vars (prefix `AMR_`). Never hardcode credentials.
5. **No network calls** — AMR is a local MCP server. Zero outbound HTTP from tools, with one exception: `report_issue` may send one HTTPS POST to the GitHub issues API, only when the operator sets `AMR_ISSUE_TOKEN` in the process environment (never read from `.env`), redirects refused; without it, it returns a pre-filled link and makes no call. No other tool may reach the network.
6. **Chain hash linking** — Every mandate and action log entry is linked via SHA-256 to the previous entry.
7. **ruff S rules** — Security linting enforced. `ruff check src/` must pass before any commit.
8. **Algorithm confusion prevention** — EdDSA is hardcoded in both encode and decode. Never accept algorithm=None or RS256 substitution.

---

## Commands

```powershell
# Start the MCP server (stdio transport for Claude Desktop / MCP clients)
uv run amr

# Run the test suite
uv run pytest -v

# Lint and security check
uv run ruff check src/

# Auto-fix safe issues
uv run ruff check --fix src/

# Validate imports work
uv run python -c "from amr.config import settings; print(settings.server_name)"
```

---

## Regulatory Context

| Regulation | Relevance |
|---|---|
| **EU AI Act Art.26** | Deployers of high-risk AI systems must assign human oversight and keep the logs the system generates. AMR records the mandate behind each agent and the actions the agent declares, as evidence for that oversight. Applies from 2 December 2027 (Annex III) and 2 August 2028 (Annex I), Regulation (EU) 2026/1744. |
| **EU AI Act Art.26(6)** | Deployers keep the logs the system automatically generates, to the extent they are under their control, for a period appropriate to its intended purpose of at least six months, unless Union or national law, in particular on personal data protection, provides otherwise. AMR's append-only journal and Proof Pack complement those logs; they do not replace them. |
| **eIDAS 2.0** | Electronic identification and representation of natural and legal persons; relevant to agents acting on their behalf. AMR is designed with eIDAS 2.0 in mind; it is not a qualified trust service and not part of the eIDAS trust framework. |
| **Fines** | Non-compliance with Art.26 can be fined up to €15 million or 3% of worldwide annual turnover, whichever is higher (Art. 99(4) of Regulation (EU) 2024/1689; for SMEs and start-ups, whichever is lower, Art. 99(6)). Never write €30M or 6% (2021 proposal, not the adopted text). |

---

## MCP Tool Reference

| Tool | Description |
|---|---|
| `create_mandate` | Register a new mandate for an AI agent (principal → agent) |
| `verify_mandate` | Check if an agent has an active, non-expired mandate |
| `log_action` | Log an agent action under an active mandate (append-only, chained) |
| `get_proof` | Generate a full Proof Pack JSON for a mandate (mandate + actions + integrity) |
| `report_issue` | Report a problem with AMR itself: pre-filled GitHub link, or the issue filed when `AMR_ISSUE_TOKEN` is set (the only network call) |
| `issue_action_token` | Issue a signed action token if and only if a valid mandate authorizes the action (hard-stop enforcement), inside its structured perimeter and along its whole delegation chain |

---

## Token Issuance Architecture

AMR v1 adds a structural enforcement layer on top of the mandate registry.

**Format:** JWS Compact Serialization (RFC 7515) with Ed25519 signature (EdDSA).

**Key claims:** `jti` (replay prevention), `amr_mandate_id` (which mandate authorized),
`amr_action_hash` (SHA-256 of canonical action — prevents token reuse for other actions),
`aud` (audience — consumers must verify this to prevent confusion attacks).

**Replay prevention:** The `issued_tokens` table stores every issued `jti` with its
expiration. A token for the same `(mandate_id, action_hash)` pair cannot be issued twice
within the active window. After expiry, re-issuance is allowed.

**Consumer verification contract:** Consumers MUST verify signature, `iss`, `aud`, `exp`,
`nbf`, and `amr_action_hash`. See `docs/token-issuance-spec.md` for the full specification.

**Key management:** Ed25519 keypair generated on first use, stored at `signing_key_path`
(default: `amr_signing_key.pem`). Private key excluded from git via `.gitignore`.

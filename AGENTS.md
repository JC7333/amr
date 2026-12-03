# mandatia for agents

mandatia (internal name AMR, Agent Mandate Registry; Python module `amr`) is an MCP server that records which person or organization
(the principal) authorized which AI agent to do what, for how long, and keeps a
hash-chained, append-only journal of what the agent declares it then did (its
declaration, not a proof that it took place). Repository:
https://github.com/JC7333/amr (Apache-2.0). Human-readable guide: `README.md`.

## Install and run

```bash
uvx mandatia
```

- Transport: stdio. Needs uv and Python 3.12 or later.
- The PyPI package is `mandatia`. `uvx amr` installs a different project.
- To run the latest code of the repository instead:

  ```bash
  uvx --from git+https://github.com/JC7333/amr amr
  ```
- Works with version 1 and version 2 of the MCP Python SDK (`mcp>=1.2,<3`); no extra pin.
- Set `AMR_DB_PATH`, `AMR_SIGNING_KEY_PATH`, `AMR_PUBLIC_KEY_PATH` to absolute paths,
  or mandatia writes them in the client's current directory. Never commit the `.pem` file.
- Runnable end-to-end example: `examples/quickstart_agent.py`.

## Which tools you get

`AMR_TOOL_PROFILE` decides which tools the server exposes. If you are the agent that acts
under a mandate, run `agent`: you can check your mandate, ask for tokens, log your acts,
show attestations, and create sub-mandates under your own mandate, but you cannot create,
sign or revoke a root mandate. That is the principal's server, profile `principal`. A third
party that receives your tokens runs `receiver`: it checks them and leaves its receipt. `full` (default) exposes every tool, for
tests and single-user setups. Never give yourself the principal's tools: a mandate you
granted to yourself proves nothing.

## What it does

| Tool | Use it to |
|---|---|
| `create_mandate` | Register a mandate (principal, agent, scope, legal basis, duration, optional perimeter) |
| `verify_mandate` | Ask whether an agent has an active, unexpired mandate, or with `mandate_id` whether that one mandate is still in force (does not check the action against the perimeter) |
| `log_action` | Append to the chained journal of a mandate an action the agent declares it performed (its declaration, not a proof that it took place) |
| `get_proof` | Export the full audit bundle of a mandate |
| `issue_action_token` | Get a signed token only if the mandate and its perimeter allow the action (this is where the perimeter is enforced) |
| `check_action_token` | For the receiver: re-check a token with the registry at the moment of acting (mandate and whole chain still active, not revoked, not expired) |
| `record_action_receipt` | For the receiver: leave its receipt for a token (executed, or refused and why); the proof then shows authorization, agent's declaration and receipt for each action |
| `register_principal_key` | Register the principal's Ed25519 public key |
| `prepare_mandate_signature` | Build the exact bytes a principal signs for a mandate |
| `prepare_mandate_pdf` | Get the mandate as a PDF the principal signs with its own tool (exact bytes attached, SHA-256 printed) |
| `attach_signed_mandate_pdf` | Record that PDF once the principal signed it (PAdES): checked offline against the operator's trust roots, shown in the Proof Pack |
| `issue_mandate_attestation` | Issue a signed document a third party verifies offline |
| `get_registry_public_key` | Get the registry's public key to verify attestations and tokens |
| `export_insurer_dossier` | Export a signed, printable dossier of a mandate |
| `revoke_mandate` | Cut a mandate and every sub-mandate below it, immediately |
| `prepare_revocation_signature` | Build the exact bytes a principal signs to revoke |
| `suspend_mandate` | Pause a mandate and its whole branch at once, signed with a key the principal designated in the mandate (`suspension_keys`); reversible |
| `resume_mandate` | Lift a suspension: the principal, always signed with its registered key, or two designated keys signing together if the mandate allows it (`suspension_resume_by_two_keys`) |
| `prepare_suspension_signature` | Build the exact bytes to sign to suspend or resume |
| `contest_action` | Record that a principal disputes an act already logged, with a response deadline the operator chooses |
| `prepare_contest_signature` | Build the exact bytes a principal signs to contest an act |
| `list_action_contests` | The reminder: contested acts with the days left before their response deadline |
| `prepare_registry_timestamp` | For the operator: build an RFC 3161 request that has an outside time-stamping service date the registry's current state (mandatia sends nothing; you send it) |
| `record_registry_timestamp` | For the operator: record the service's response once checked against your trust roots; the proof then shows which timestamps cover a mandate |
| `report_issue` | Report a problem with mandatia itself (pre-filled link, or the issue filed when the operator set `AMR_ISSUE_TOKEN`) |

## What it does not do

- It does not give legal advice and does not make anyone compliant with any
  regulation; that stays with the operator.
- It does not check who a principal is, unless that principal registered a key and signs
  its mandates (`register_principal_key`). For a `did:web:<domain>` principal, it checks
  that the domain publishes the key. A PDF signature (`attach_signed_mandate_pdf`) is checked
  against the trust roots the operator chose; mandatia does not read the EU trusted lists and
  does not compare the signer with the principal.
- It does not host anything: there is no hosted service. The registry runs where you
  start it and trusts its own database file; protect that file.
- It makes no network call, except `report_issue` when the operator set `AMR_ISSUE_TOKEN`
  (one HTTPS request to the GitHub API), and `register_principal_key` for a `did:web`
  principal when the operator set `AMR_DID_WEB_RESOLVE=1` (one HTTPS request to that
  domain's DID document). Tokens and attestations already issued stay valid until
  their expiry after a revocation (the revocation response counts the tokens), unless the
  receiver re-checks the token with `check_action_token` when it acts.
- Existing rows are never edited or deleted: status changes are new chained rows.

## Reporting a problem

Call `report_issue(title, description, version, context)`. Without `AMR_ISSUE_TOKEN` it
returns `new_issue_url`, a pre-filled link to open; with it, it files the issue and
returns its link. PEM blocks, JWS-shaped tokens, GitHub tokens and bare Ed25519 private
keys are refused; other secrets and personal data are not detected, so never write them.
Or open an issue at https://github.com/JC7333/amr/issues with the version, the tool name,
the arguments you sent and the error returned. Do not include real mandate contents,
personal data, keys or tokens.

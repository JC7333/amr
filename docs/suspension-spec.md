# Mandate suspension

Status: v1 (schema v15); lifting by two keys, schema v16. A pause that the principal can lift, next to revocation, which
stays final. Asked by a consultant in agent security (23 and 25/11/2026): cutting must
be easier than granting, with a key designated in advance.

## Who may suspend, who may resume

- **Suspend**: only a key the mandate designates. The principal lists, in
  `create_mandate`, up to five Ed25519 public keys (`suspension_keys`, base64url): a
  security officer, an on-call person. Any one of them suspends alone. The list is part
  of the structured perimeter, so it is sealed in the mandate's `chain_hash` and covered
  by the principal's signature when the mandate is signed. It needs `allowed_actions`.
- **Resume**: only the mandate's own principal, with `resume_mandate`, always signed
  with its registered key (`register_principal_key`), whatever
  `AMR_REQUIRE_PRINCIPAL_SIGNATURE` says. A key holder runs the same `principal`
  profile as the principal, so this signature is what keeps it from lifting the
  suspension it made. A principal without a registered key cannot resume
  (`principal_key_not_registered`); it can revoke and grant a new mandate.
- **Resume by two key holders** (opt-in, asked by the same consultant on 26/11/2026):
  when the principal sets `suspension_resume_by_two_keys: true` in `create_mandate`
  (it needs at least two `suspension_keys`), two different designated keys, signing
  the same resumption, lift the suspension in one `resume_mandate` call
  (`holder_signatures`: exactly two `{public_key, signature, signed_at}`). One key
  alone never lifts it, the same key twice is refused (`suspension_keys_not_distinct`),
  and so is a key the mandate does not designate. The key that suspended may be one of
  the two. The option is sealed in the perimeter (present only when true, so a mandate
  without it keeps its exact form and hash) and covered by the principal's signature;
  it is not inherited by sub-mandates. Without it, holder signatures are refused
  (`suspension_resume_by_two_keys_not_allowed`) and only the principal lifts a
  suspension, as before. A holder signature outside the freshness window is refused
  with `suspension_signature_stale`.
- A suspension key must be a real Ed25519 key: the small-order points, whose
  signatures anyone can forge, are refused (`perimeter_invalid`). The registry asks
  for no proof that someone holds the key.
- A mandate without `suspension_keys` keeps its exact perimeter, hash and behaviour,
  and cannot be suspended (`suspension_not_designated`); its principal can still revoke
  it.
- Sub-mandates do not inherit the keys: suspending a mandate already cuts every
  sub-mandate below it. A sub-mandate may designate its own keys.

## Signed payloads

Canonical JSON (sorted keys, no whitespace, UTF-8), built by
`prepare_suspension_signature(mandate_id, action, reason, public_key="", signed_at=None)`:

```json
{"action":"suspend","context":"amr.suspension.v1","key_id":"...","mandate_id":"...","principal_id":"...","reason":"...","signed_at":"2026-11-26T21:30:00+00:00"}
```

`action` is `suspend` (signed by the designated key, whose `key_id` is in the payload)
or `resume` (signed by the principal's registered key, or by each of the two designated
keys, each with its own `key_id` and `signed_at`, built with
`prepare_suspension_signature(..., "resume", reason, public_key)`). `signed_at` must be within
`AMR_PRINCIPAL_SIGNATURE_MAX_AGE_SECONDS` (default 900) of the registry clock. A
signature binds the action, the mandate, the principal, the reason and the key: it
cannot be reused for another mandate, another reason or the other action, and a
signature is recorded once (`suspension_signature_replayed`,
`principal_signature_replayed`).

## What is recorded

Nothing is updated in place. Each suspension or resumption appends:

- one row to `mandate_suspensions` (`action` = `suspend` or `resume`, reason, time,
  key id, public key, signature, signed payload), chained with SHA-256 to the previous
  row of that table and anchored to the mandate's own `chain_hash`;
- one `suspended` or `resumed` row to `mandate_events`;
- for a resumption by two keys, the first key's signature in the `mandate_suspensions`
  row and the second key's in `mandate_suspension_cosignatures` (one row, keyed by the
  suspension row's id); the second signature is sealed in the row's `chain_hash`
  (field `cosignature`, present only then, so older rows keep their hash). A signature
  already recorded in either table is refused, on both paths
  (`suspension_signature_replayed` for two keys, `principal_signature_replayed` for the
  principal): if the principal's own key is also a suspension key, its resume bytes are
  the same as a holder's. `get_proof` reads a signature recorded twice for a mandate as
  `suspensions_valid: false`.

The latest row of a mandate says whether the suspension is in force. The `mandates`
row keeps its stored status.

## Effect while suspended

| Reader | Effect |
|---|---|
| `issue_action_token`, `issue_mandate_attestation` | `{"denied": true, "reason": "mandate_status_suspended"}`; on a sub-mandate below, `parent_mandate_suspended` |
| `check_action_token` | `valid: false`, `mandate_status_suspended` or `parent_mandate_suspended` |
| `log_action` | refused, `mandate_status_suspended` (below: `parent_mandate_suspended`) |
| `verify_mandate` | without `mandate_id`, the suspended mandate is skipped (an older valid mandate of the agent, if any, is returned); with it, `authorized: false`, `Mandate suspended` |
| `create_mandate` with it as parent | `parent_mandate_suspended` |
| `get_proof` | `mandate.status = "suspended"` (stored value in `mandate.stored_status`), `mandate.suspension`, the history in `suspensions`, `chain_integrity.suspensions_valid` |
| `export_insurer_dossier` | not in force, `mandate_suspended`; its branch is cut |
| public registry export | `recorded_status: "suspended"`, so a verifier answers `inactive`, `mandate_suspended` (below: `parent_mandate_suspended`) |

A revoked mandate cannot be suspended or resumed (`mandate_already_revoked`): its
status stays `revoked`.

`suspensions_valid` is `null` when the mandate was never suspended, and `true` only if
the records alternate (suspend, resume, ...), each `chain_hash` recomputes, each
suspension is signed by a key the mandate designates, each resumption is signed by the
principal's registered key or, if the mandate allows it, by two different designated
keys (both re-verified), and every `suspended` and
`resumed` event still has its record.

## Errors

`invalid_input`, `mandate_not_found`, `mandate_already_revoked`,
`mandate_already_suspended`, `mandate_not_suspended`, `suspension_not_designated`,
`suspension_key_not_designated`, `suspension_signature_invalid`,
`suspension_signature_replayed`, `suspension_resume_by_two_keys_not_allowed`,
`suspension_keys_not_distinct`, `suspension_signature_stale`, `public_key_invalid`, and the principal signature codes
of `revoke_mandate` (`principal_signature_required`, `principal_signature_incomplete`,
`principal_signature_invalid`, `principal_signature_stale`,
`principal_key_not_registered`, `principal_signature_replayed`, `signed_at_invalid`).

## Known limits

- Tokens and attestations already issued are signed JWS: they stay valid until their
  `exp` for a receiver that does not re-check with `check_action_token`, as after a
  revocation.
- The registry checks that the key is designated and that it signed; it does not know
  who holds the key. Designating a key is the principal's decision.
- Two holders sign in one call: the registry does not collect the two signatures over
  two separate calls. Each signature must be within the freshness window when the call
  is made.
- `get_proof` and the insurer dossier show who lifted a suspension; the public registry
  export shows the status only (active again) and the option in the perimeter, not the
  history.
- A registry timestamp covers `mandate_suspensions` and
  `mandate_suspension_cosignatures` since anchor version 2 (10/12/2026). A timestamp
  recorded with a version 1 anchor does not cover them: a suspension changed after it
  is not detected by that timestamp, nor by a version 2 timestamp whose anchor stops
  below those rows (see `docs/registry-timestamp-spec.md`, Limits).
- A row deleted from `mandate_suspensions` lifts the suspension for every reader;
  `get_proof` then shows `suspensions_valid: false` (the event remains), and deleting a
  row of another mandate breaks the recomputed chain of the next one.
- A token, attestation or log entry whose check passed just before a suspension was
  committed by another process can still be written after `suspend_mandate` returns
  (no exclusive transaction around those checks), as for a revocation.
- The designated public keys are published with the perimeter (Proof Pack, public
  registry export): the same key used on several mandates links them.
- A public registry snapshot is a photograph: a suspension made after `generated_at` is
  not shown until the next export.

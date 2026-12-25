"""AMR tool: get_proof - Generate a cryptographic Proof Pack for a mandate."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import aiosqlite

from amr.config import settings
from amr.crypto.agent_key import recorded_agent_key_intact
from amr.crypto.chain import compute_hash, verify_chain
from amr.crypto.principal import (
    KEY_REGISTRATION_CONTEXT,
    MANDATE_CONTEXT,
    PrincipalSignatureError,
    key_id,
    key_registration_payload,
    parse_public_key,
    parse_signature,
    verify,
)
from amr.db.engine import (
    get_agent_key,
    get_db,
    get_principal_key,
    get_principal_key_domain_proof,
    get_revocation,
    get_suspensions,
    init_db,
)
from amr.delegation import load_ancestors
from amr.did_web import DidWebError, is_did_web, key_published, parse
from amr.models.organ_decision import recorded_organ_decision
from amr.models.perimeter import Perimeter
from amr.models.supporting_documents import recorded_supporting_documents
from amr.tools.contest_action import (
    CONTEST_EVENT,
    contest_hash_valid,
    contest_record,
    contest_signature_valid,
    mandate_contests,
)
from amr.tools.record_action_receipt import mandate_receipts, registry_receipts_chain_valid
from amr.tools.registry_timestamp import mandate_timestamps
from amr.tools.revoke_mandate import revocation_signature_valid
from amr.tools.suspend_mandate import (
    cosignature_record,
    designated_keys,
    resume_by_two_keys_allowed,
    suspension_record_hash,
    suspension_signature_valid,
)


def _aware(moment: str) -> datetime:
    parsed = datetime.fromisoformat(moment)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _suspension_status(
    db: aiosqlite.Connection, mandate_row: Any, key_row: Any
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool | None]:
    """The suspension in force (or None), every suspension record, and their integrity.

    Integrity is None when the mandate was never suspended, else True only if the
    records alternate (suspend, resume, ...), each chain_hash recomputes, each
    suspension is signed by a key the mandate designates, each resumption is signed by
    the principal's registered key or, when the mandate allows it, by two different
    designated keys, and every
    "suspended" and "resumed" event has its record (none deleted).
    """
    rows = [dict(row) for row in await get_suspensions(db, mandate_row["id"])]
    cursor = await db.execute(
        "SELECT event_type, COUNT(*) AS n FROM mandate_events "
        "WHERE mandate_id = ? AND event_type IN (?, ?) GROUP BY event_type",
        (mandate_row["id"], "suspended", "resumed"),
    )
    events = {row["event_type"]: row["n"] for row in await cursor.fetchall()}
    history = [
        {
            "action": row["action"],
            "reason": row["reason"],
            "recorded_at": row["recorded_at"],
            "signature": (
                {
                    "signature": row["signature"],
                    "signed_at": row["signed_at"],
                    "key_id": row["key_id"],
                    "public_key": row["public_key"],
                    "payload": row["signed_payload"],
                    "algorithm": "Ed25519",
                }
                if row["signature"] is not None
                else None
            ),
            **(
                {
                    "resumed_by": (
                        "two_suspension_keys" if row["co_signature"] is not None else "principal"
                    )
                }
                if row["action"] == "resume"
                else {}
            ),
            **(
                {
                    "cosignature": {
                        "signature": row["co_signature"],
                        "signed_at": row["co_signed_at"],
                        "key_id": row["co_key_id"],
                        "public_key": row["co_public_key"],
                        "payload": row["co_signed_payload"],
                        "algorithm": "Ed25519",
                    }
                }
                if row["co_signature"] is not None
                else {}
            ),
            "chain_hash": row["chain_hash"],
        }
        for row in rows
    ]
    if not rows and not events:
        return None, history, None
    try:
        keys = designated_keys(mandate_row["perimeter_json"])
        two_keys_allowed = resume_by_two_keys_allowed(mandate_row["perimeter_json"])
    except ValueError:
        keys = ()
        two_keys_allowed = False
    valid = events.get("suspended", 0) == sum(r["action"] == "suspend" for r in rows)
    # A signature recorded twice (first or second one) is a replay the registry refuses.
    recorded = [s for r in rows for s in (r["signature"], r["co_signature"]) if s is not None]
    valid = valid and len(recorded) == len(set(recorded))
    valid = valid and events.get("resumed", 0) == sum(r["action"] == "resume" for r in rows)
    for index, row in enumerate(rows):
        expected_action = "suspend" if index % 2 == 0 else "resume"
        cursor = await db.execute(
            "SELECT chain_hash FROM mandate_suspensions WHERE id < ? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        )
        previous = await cursor.fetchone()
        recomputed = suspension_record_hash(
            row, mandate_row["chain_hash"], previous["chain_hash"] if previous else ""
        )
        if row["action"] != expected_action or recomputed != row["chain_hash"]:
            valid = False
        elif row["action"] == "suspend":
            valid = valid and row["public_key"] in keys and suspension_signature_valid(
                row, mandate_row["principal_id"], row["public_key"]
            )
        elif row["co_signature"] is not None:
            # Lifted by two designated keys: allowed by the mandate, two different
            # designated keys, each signature re-verified against its own key.
            second = cosignature_record(row)
            valid = valid and (
                two_keys_allowed
                and second is not None
                and row["public_key"] in keys
                and second["public_key"] in keys
                and row["key_id"] != second["key_id"]
                and suspension_signature_valid(
                    row, mandate_row["principal_id"], row["public_key"]
                )
                and suspension_signature_valid(
                    second, mandate_row["principal_id"], second["public_key"]
                )
            )
        elif row["signature"] is not None:
            valid = valid and (
                key_row is not None
                and key_row["key_id"] == row["key_id"]
                and _key_row_valid(key_row)
                and suspension_signature_valid(
                    row, mandate_row["principal_id"], key_row["public_key"]
                )
            )
        else:
            # resume_mandate always signs: an unsigned resumption was not written by it.
            valid = False
    current = None
    if rows and rows[-1]["action"] == "suspend":
        last = history[-1]
        current = {
            "suspended_at": last["recorded_at"],
            "reason": last["reason"],
            "key_id": rows[-1]["key_id"],
            "chain_hash": last["chain_hash"],
        }
    return current, history, valid


def _key_row_valid(key_row: Any) -> bool:
    """The registered key still carries its own proof of possession and key id."""
    try:
        public_key_raw = parse_public_key(key_row["public_key"])
        proof_raw = parse_signature(key_row["proof_signature"])
    except PrincipalSignatureError:
        return False
    payload = key_registration_payload(key_row["principal_id"], key_row["public_key"])
    return key_row["key_id"] == key_id(public_key_raw) and verify(
        public_key_raw, payload, proof_raw
    )


def _principal_signature_valid(
    mandate: dict[str, Any], signature: dict[str, Any], parent_perimeter_json: str | None
) -> bool:
    """Re-verify the principal's signature and that it covers this very mandate.

    The signed payload must match the stored mandate: principal, agent, scope, legal
    basis, parent, metadata, signed_at, the duration (created_at + duration_hours ==
    expires_at, to the second) and the perimeter (for a sub-mandate, the signed
    perimeter narrowed by the parent's). Any damaged field reads as invalid.
    """
    try:
        return _signature_matches(mandate, signature, parent_perimeter_json)
    except (ValueError, TypeError, KeyError, AttributeError, PrincipalSignatureError):
        return False


def _signature_matches(
    mandate: dict[str, Any], signature: dict[str, Any], parent_perimeter_json: str | None
) -> bool:
    public_key_raw = parse_public_key(signature["public_key"])
    signature_raw = parse_signature(signature["signature"])
    payload_text = signature["payload"]
    if not verify(public_key_raw, payload_text.encode("utf-8"), signature_raw):
        return False
    return payload_matches_mandate(
        mandate, payload_text, signature["signed_at"], parent_perimeter_json
    )


def payload_matches_mandate(
    mandate: dict[str, Any],
    payload_text: str,
    signed_at: str | None,
    parent_perimeter_json: str | None,
) -> bool:
    """True if a mandate payload (prepare_mandate_signature) describes this mandate.

    Compares principal, agent, scope, legal basis, parent, metadata, the duration
    (created_at + duration_hours == expires_at, to the second), the perimeter (for a
    sub-mandate, the payload's perimeter narrowed by the parent's) and, unless signed_at
    is None (a mandate registered without a principal signature), signed_at.
    Raises ValueError, TypeError, KeyError or AttributeError on a damaged field.
    """
    payload = json.loads(payload_text)
    if not isinstance(payload, dict):
        return False
    expected = {
        "context": MANDATE_CONTEXT,
        "principal_id": mandate["principal_id"],
        "agent_id": mandate["agent_id"],
        "scope": mandate["scope"],
        "legal_basis": mandate["legal_basis"],
        "parent_mandate_id": mandate["parent_mandate_id"],
        "metadata": mandate["metadata"],
    }
    if signed_at is not None:
        expected["signed_at"] = signed_at
    if any(payload.get(key) != value for key, value in expected.items()):
        return False
    if mandate["parent_mandate_id"] is None:
        if payload.get("perimeter") != mandate["perimeter"]:
            return False
    else:
        if payload.get("perimeter") is None or parent_perimeter_json is None:
            return False
        effective = Perimeter.model_validate(payload["perimeter"]).narrowed_by(
            Perimeter.from_json(parent_perimeter_json)
        )
        if effective.canonical() != mandate["perimeter"]:
            return False
    duration = payload.get("duration_hours")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return False
    granted = _aware(mandate["expires_at"]) - _aware(mandate["created_at"])
    return abs(granted - timedelta(hours=duration)) <= timedelta(seconds=1)


PDF_SIGNATURE_EVENT = "pdf_signature_attached"


def pdf_signature_hash_data(row: Any) -> dict[str, Any]:
    """The fields of a mandate_pdf_signatures row sealed into its chain_hash."""
    return {
        "mandate_id": row["mandate_id"],
        "mandate_chain_hash": row["mandate_chain_hash"],
        "payload_sha256": row["payload_sha256"],
        "pdf_sha256": row["pdf_sha256"],
        "signed_pdf_sha256": row["signed_pdf_sha256"],
        "signers": json.loads(row["signers_json"]),
        "trust_roots_sha256": row["trust_roots_sha256"],
        "checked_at": row["checked_at"],
    }


async def _pdf_signatures(
    db: aiosqlite.Connection, mandate_row: Any, events: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool | None]:
    """The signed mandate PDFs recorded for a mandate, and whether they are intact.

    Intact is None when there is none (and no event says there was one); False when a
    record's chain_hash does not recompute from its row and the previous record, its
    stored file does not hash to signed_pdf_sha256, it names another mandate hash or
    payload, or a record and its "pdf_signature_attached" event do not match.
    """
    cursor = await db.execute(
        """
        SELECT s.mandate_id, s.mandate_chain_hash, s.payload_sha256, s.pdf_sha256,
               s.signed_pdf_sha256, s.signed_pdf, s.signers_json, s.trust_roots_sha256,
               s.checked_at, s.chain_hash,
               (SELECT p.chain_hash FROM mandate_pdf_signatures p WHERE p.rowid < s.rowid
                ORDER BY p.rowid DESC LIMIT 1) AS previous_hash
        FROM mandate_pdf_signatures s WHERE s.mandate_id = ? ORDER BY s.rowid
        """,
        (mandate_row["id"],),
    )
    rows = await cursor.fetchall()
    named = {
        str(event["reason"]).removeprefix("signed PDF ")
        for event in events
        if event["event_type"] == PDF_SIGNATURE_EVENT
    }
    if not rows and not named:
        return [], None
    stored_payload = mandate_row["principal_signed_payload"]
    intact = True
    records = []
    for row in rows:
        try:
            signers = json.loads(row["signers_json"])
            hash_ok = compute_hash(
                pdf_signature_hash_data(row), row["previous_hash"] or ""
            ) == row["chain_hash"]
        except (ValueError, TypeError):
            signers, hash_ok = None, False
        if not (
            hash_ok
            and hashlib.sha256(row["signed_pdf"]).hexdigest() == row["signed_pdf_sha256"]
            and row["mandate_chain_hash"] == mandate_row["chain_hash"]
            and (
                stored_payload is None
                or hashlib.sha256(stored_payload.encode("utf-8")).hexdigest()
                == row["payload_sha256"]
            )
        ):
            intact = False
        records.append(
            {
                "payload_sha256": row["payload_sha256"],
                "pdf_sha256": row["pdf_sha256"],
                "signed_pdf_sha256": row["signed_pdf_sha256"],
                "signers": signers,
                "trust_roots_sha256": row["trust_roots_sha256"],
                "checked_at": row["checked_at"],
                "chain_hash": row["chain_hash"],
            }
        )
    if named != {record["signed_pdf_sha256"] for record in records}:
        # attach_signed_mandate_pdf writes the record and its event together.
        intact = False
    return records, intact


async def _key_hash_seals(db: aiosqlite.Connection, key_row: Any, proof_row: Any) -> bool:
    """True if the key's chain_hash is the hash of its record with this domain proof."""
    cursor = await db.execute(
        "SELECT chain_hash FROM principal_keys WHERE rowid < "
        "(SELECT rowid FROM principal_keys WHERE principal_id = ?) "
        "ORDER BY rowid DESC LIMIT 1",
        (key_row["principal_id"],),
    )
    previous = await cursor.fetchone()
    record = {
        "context": KEY_REGISTRATION_CONTEXT,
        "principal_id": key_row["principal_id"],
        "public_key": key_row["public_key"],
        "key_id": key_row["key_id"],
        "proof_signature": key_row["proof_signature"],
        "registered_at": key_row["registered_at"],
        "domain_proof": {
            "did_document_url": proof_row["document_url"],
            "did_document_sha256": proof_row["document_sha256"],
            "verified_at": proof_row["verified_at"],
        },
    }
    previous_hash = previous["chain_hash"] if previous is not None else ""
    return compute_hash(record, previous_hash) == key_row["chain_hash"]


async def key_domain_proof(
    db: aiosqlite.Connection, key_row: Any
) -> dict[str, Any] | None:
    """The did:web domain proof of a registered key, rechecked, or None if it has none.

    rechecked is true when: the key record, rebuilt with this proof, gives the key's
    stored chain_hash (so the proof is the one sealed at registration); the URL is the
    one the identifier names; the time is the registration time; the stored document
    hashes to the stored SHA-256, names the key's principal and lists the registered
    key. It cannot say whether the domain still publishes the key today: fetch
    did_document_url again for that.
    """
    if key_row is None:
        return None
    row = await get_principal_key_domain_proof(db, key_row["principal_id"])
    if row is None:
        return None
    rechecked = False
    raw = row["document"].encode("utf-8")
    try:
        expected_url = parse(key_row["principal_id"]).url
    except DidWebError:
        expected_url = None
    if (
        row["key_id"] == key_row["key_id"]
        and row["document_url"] == expected_url
        and row["verified_at"] == key_row["registered_at"]
        and hashlib.sha256(raw).hexdigest() == row["document_sha256"]
        and await _key_hash_seals(db, key_row, row)
    ):
        try:
            document = json.loads(raw)
            public_key_raw = parse_public_key(key_row["public_key"])
        except (ValueError, PrincipalSignatureError):
            document = None
        rechecked = (
            isinstance(document, dict)
            and document.get("id") == key_row["principal_id"]
            and key_published(document, public_key_raw)
        )
    return {
        "did_document_url": row["document_url"],
        "did_document_sha256": row["document_sha256"],
        "verified_at": row["verified_at"],
        "document": row["document"],
        "rechecked": rechecked,
    }


async def principal_signature_status(
    db: aiosqlite.Connection, mandate_row: Any, mandate_dict: dict[str, Any]
) -> tuple[dict[str, Any] | None, bool | None]:
    """Return the principal's signature block of a mandate and whether it is valid.

    The block is None for an unsigned mandate. Validity is None for an unsigned mandate
    whose principal had no key when it was created, False if the signature does not
    verify or was stripped (the principal already had a key), True otherwise.
    ``mandate_dict`` is the decoded mandate (legal_basis, metadata and perimeter as
    objects), as in the Proof Pack.
    """
    key_row = await get_principal_key(db, mandate_row["principal_id"])
    if mandate_row["principal_signature"] is not None:
        signature = {
            "signature": mandate_row["principal_signature"],
            "signed_at": mandate_row["principal_signed_at"],
            "key_id": mandate_row["principal_key_id"],
            "public_key": key_row["public_key"] if key_row is not None else None,
            "key_proof_signature": (
                key_row["proof_signature"] if key_row is not None else None
            ),
            "key_domain_proof": await key_domain_proof(db, key_row),
            "key_chain_hash": key_row["chain_hash"] if key_row is not None else None,
            "payload": mandate_row["principal_signed_payload"],
            "algorithm": "Ed25519",
        }
        # A did:web-named principal whose key has no valid domain proof (registered
        # before did:web checks, or proof failing its recheck): consumers must not
        # treat it as domain-verified.
        domain = signature["key_domain_proof"]
        signature["did_web_unverified"] = is_did_web(mandate_row["principal_id"]) and (
            domain is None or not domain["rechecked"]
        )
        parent_perimeter_json = None
        if mandate_row["parent_mandate_id"] is not None:
            parent_cursor = await db.execute(
                "SELECT perimeter_json FROM mandates WHERE id = ?",
                (mandate_row["parent_mandate_id"],),
            )
            parent_row = await parent_cursor.fetchone()
            if parent_row is not None:
                parent_perimeter_json = parent_row["perimeter_json"]
        valid = (
            key_row is not None
            and key_row["key_id"] == signature["key_id"]
            and _key_row_valid(key_row)
            and _principal_signature_valid(mandate_dict, signature, parent_perimeter_json)
        )
        return signature, valid
    if key_row is not None and _aware(key_row["registered_at"]) <= _aware(
        mandate_row["created_at"]
    ):
        # The principal had a key when this mandate was created, so it was signed:
        # a missing signature means it was stripped.
        return None, False
    return None, None


def _action_trail(
    actions: list[dict[str, Any]],
    token_links: dict[str, Any],
    issued: dict[str, dict[str, Any]],
    receipts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """For each action, its three lines and which ones are missing, oldest first.

    One entry per token issued under the mandate, plus one per action logged without a
    token. authorization: the token the registry issued; agent_declaration: the action
    the agent logged with it; receiver_receipt: what the receiver declared it did.
    """
    action_by_jti = {link["jti"]: action_id for action_id, link in token_links.items()}
    actions_by_id = {action["id"]: action for action in actions}
    entries: list[tuple[datetime, dict[str, Any]]] = []
    for jti, token_row in issued.items():
        action = actions_by_id.get(action_by_jti.get(jti, ""))
        receipt = receipts.get(jti)
        entry = {
            "jti": jti,
            "authorization": {
                "issued_at": token_row["issued_at"],
                "expires_at": token_row["expires_at"],
                "audience": token_row["audience"],
                "action_hash": token_row["action_hash"],
            },
            "agent_declaration": _declaration(action),
            "receiver_receipt": (
                {
                    "outcome": receipt["outcome"],
                    "refusal_reason": receipt["refusal_reason"] or None,
                    "received_content_sha256": receipt["received_content_sha256"],
                    "recorded_at": receipt["recorded_at"],
                    "audience": receipt["audience"],
                    "chain_hash": receipt["chain_hash"],
                }
                if receipt is not None
                else None
            ),
        }
        entries.append((_aware(token_row["issued_at"]), entry))
    for action in actions:
        if action["id"] not in token_links:
            entry = {
                "jti": None,
                "authorization": None,
                "agent_declaration": _declaration(action),
                "receiver_receipt": None,
            }
            entries.append((_aware(action["timestamp"]), entry))
    entries.sort(key=lambda pair: pair[0])
    trail = []
    for _, entry in entries:
        entry["missing"] = [
            line
            for line in ("authorization", "agent_declaration", "receiver_receipt")
            if entry[line] is None
        ]
        trail.append(entry)
    return trail


def _declaration(action: dict[str, Any] | None) -> dict[str, Any] | None:
    if action is None:
        return None
    return {
        "action_id": action["id"],
        "timestamp": action["timestamp"],
        "chain_hash": action["chain_hash"],
    }


async def get_proof(
    mandate_id: str,
    format: str = "json",  # noqa: A002
) -> str:
    """Generate a complete Proof Pack for a mandate: authorization, declared actions, integrity.

    The Proof Pack documents the full mandate chain as evidence for oversight and record-keeping
    under EU AI Act Art.26; it does not by itself make a system compliant. It
    includes the mandate details, the actions the agent declared with log_action (its
    declarations, not a proof that they took place), mandate events, and
    cryptographic chain integrity verification.

    Args:
        mandate_id: UUID of the mandate to generate a proof pack for.
                    Example: "550e8400-e29b-41d4-a716-446655440000"
        format: Output format. Currently only "json" is supported.
                Example: "json"

    Returns:
        JSON string (Proof Pack) with keys:
          - proof_pack_version: str
          - generated_at: ISO datetime string
          - mandate: dict with full mandate details, including principal_signature
            ({signature, signed_at, key_id, public_key, key_proof_signature, payload,
            algorithm} or null), organ_decision (the decision of the body that
            authorized the agent, or null), supporting_documents (the pieces behind
            the authorization as the principal declared them, or null),
            agent_public_key (the agent key its tokens and attestations are
            bound to, or null),
            agent_key_intact (false when that record and the key in the metadata
            differ, one missing; null when neither names a key), status
            ("revoked" once revoke_mandate ran, whatever the stored status, which
            stays in stored_status) and revocation
            ({revoked_at, reason, principal_signature, chain_hash} or null); status is
            "suspended" while a suspension is in force (suspend_mandate), with
            suspension ({suspended_at, reason, key_id, chain_hash} or null)
          - suspensions: every suspension and resumption of the mandate, oldest first
            (action, reason, recorded_at, signature, chain_hash; a resumption also
            has resumed_by, "principal" or "two_suspension_keys", and then the
            second key's signature in cosignature); chain_integrity
            gains suspensions_valid (null when never suspended)
          - delegation_chain: dict with broken (bool: true when a mandate above this
            sub-mandate is revoked, expired, not active or missing, so the mandate is
            not in force whatever its own status), reason (parent_mandate_revoked,
            parent_mandate_suspended,
            parent_mandate_expired, parent_mandate_<status>, parent_mandate_not_found,
            delegation_chain_too_deep, or null) and refused_by (the mandate that broke
            the chain, or null); always unbroken for a root mandate
          - actions: list of action log entries
          - events: list of mandate events
          - action_contests: list of the actions contested under this mandate
            (contest_action), oldest first, each with action_id, action_chain_hash,
            contested_by, reason, response_days, contested_at, reminder {respond_by,
            days_left, deadline_passed}, principal_signature, chain_hash and
            principal_signature_valid (null when unsigned and the contesting principal
            had no key then); empty when nothing is contested
          - pdf_signatures: the signed PDFs of this mandate recorded by
            attach_signed_mandate_pdf (signers under the operator's trust roots; AMR
            does not check that a signer is the principal), oldest first, each with
            payload_sha256, pdf_sha256, signed_pdf_sha256, signers, trust_roots_sha256,
            checked_at (the signatures are as checked then, not re-checked now) and
            chain_hash; empty when none
          - chain_integrity: dict with actions_chain_valid (bool),
            principal_signature_valid (bool; null for an unsigned mandate whose
            principal had no key when it was created), revocation_signature_valid
            (bool; null when the mandate is not revoked or was revoked without a
            signature by a principal that had no key; false when a "revoked" event
            has lost its revocation record),
            contests_intact (bool: false when an "action_contested" event has lost
            its contest record or a contest record has lost its event, when a
            contest's chain_hash does not recompute from
            its row and the previous contest, when a contest names an action that is
            not in this mandate's log or whose hash changed, or when a contest
            signature does not verify), pdf_signatures_intact (null when no signed
            PDF was recorded; false when a record does not recompute from its row and
            the previous record, its stored file does not hash to signed_pdf_sha256,
            it names another mandate hash or payload, or records and their
            "pdf_signature_attached" events do not match), total_actions,
            actions_with_token (actions logged under an action token: they carry
            action_token_jti and action_token_action_hash, sealed into their
            chain_hash; other actions do not have these keys), total_events
          - validated_actions (only when there is at least one): the action tokens
            issued under this mandate for an action its perimeter (or a perimeter
            above it) lists in validation_actions, each {jti, action_type,
            validated_by, validated_content_sha256, issued_at, action_id}; action_id
            is the logged action the token covered (log_action with action_token), or
            null. validated_by is the validator the agent declared: the registry does
            not authenticate it. These rows are not hash-chained; the same values are
            sealed in each signed token
          - action_trail: for each action, oldest first, its three separate lines:
            one entry per action token issued under this mandate, plus one per
            action logged without a token, each {jti, authorization {issued_at,
            expires_at, audience, action_hash} (the token the registry issued, or
            null), agent_declaration {action_id, timestamp, chain_hash} (the action
            the agent logged with that token, or null), receiver_receipt {outcome,
            refusal_reason, received_content_sha256, recorded_at, audience,
            chain_hash} (what the receiver declared it did, record_action_receipt,
            or null), missing (the names of the null lines)}. A receipt is the
            receiver's declaration, not signed: it does not prove the content.
            chain_integrity also gains receipts_intact (null when the mandate has
            no receipt and the registry's receipt chain is whole; false when a
            receipt's chain_hash does not recompute from its row and the previous
            receipt, when it names a token, action hash, agent or audience the
            registry did not issue under this mandate, or when the receipt chain of
            the whole registry is broken, which shows a receipt deleted or edited
            anywhere but the very last one, possibly one of this mandate) and
            actions_with_receipt
          - registry_timestamps: the outside time-stamping services' responses
            (record_registry_timestamp) whose anchor covers this mandate, oldest
            first, each {anchor_sha256, gen_time (the service's date), tsa,
            serial_number, recorded_at, actions_covered (this mandate's actions
            logged up to the anchor), anchor_intact (the registry still holds the
            anchored rows unchanged), signature_valid (re-checked against
            AMR_TIMESTAMP_TRUST_ROOTS_PATH; null when it is not set),
            timestamp_response (base64 DER, to check without AMR), anchor}.
            chain_integrity also gains timestamps_intact (null when no timestamp
            covers the mandate and the timestamp chain is whole; false when an
            anchor no longer matches, a signature no longer verifies or the
            timestamp chain of the registry is broken). A timestamp covers only the
            tables and rows its anchor lists: an anchor of version 1 does not cover
            the suspensions, and an anchor may stop below a table's last row (see
            docs/registry-timestamp-spec.md, Limits)
          - compliance_notes: dict with ai_act_art26 and retention notes
        On error: {"error": "..."}.
    """
    db = None
    try:
        # Validate mandate_id format
        try:
            UUID(mandate_id)
        except ValueError:
            return json.dumps(
                {
                    "error": f"Invalid mandate_id format: '{mandate_id}'",
                    "code": "invalid_input",
                    "field": "mandate_id",
                }
            )

        await init_db(settings.db_path)
        db = await get_db(settings.db_path)

        # Fetch the mandate
        cursor = await db.execute(
            """
            SELECT id, principal_id, agent_id, scope, legal_basis_json,
                   status, created_at, expires_at, parent_mandate_id,
                   metadata_json, chain_hash, perimeter_json,
                   principal_signature, principal_signed_at, principal_key_id,
                   principal_signed_payload
            FROM mandates
            WHERE id = ?
            """,
            (mandate_id,),
        )
        mandate_row = await cursor.fetchone()

        if mandate_row is None:
            return json.dumps(
                {
                    "error": f"Mandate '{mandate_id}' not found",
                    "code": "mandate_not_found",
                    "field": "mandate_id",
                }
            )

        # The record that binds tokens must match the key sealed with the mandate.
        agent_key = await get_agent_key(db, mandate_row["id"])
        agent_key_intact = recorded_agent_key_intact(mandate_row["metadata_json"], agent_key)

        mandate_dict = {
            "id": mandate_row["id"],
            "principal_id": mandate_row["principal_id"],
            "agent_id": mandate_row["agent_id"],
            "scope": mandate_row["scope"],
            "legal_basis": json.loads(mandate_row["legal_basis_json"]),
            "status": mandate_row["status"],
            "created_at": mandate_row["created_at"],
            "expires_at": mandate_row["expires_at"],
            "parent_mandate_id": mandate_row["parent_mandate_id"],
            "metadata": json.loads(mandate_row["metadata_json"]),
            "perimeter": (
                json.loads(mandate_row["perimeter_json"])
                if mandate_row["perimeter_json"]
                else None
            ),
            "principal_signature": None,
            "organ_decision": recorded_organ_decision(mandate_row["metadata_json"]),
            "supporting_documents": recorded_supporting_documents(
                mandate_row["metadata_json"]
            ),
            "agent_public_key": agent_key,
            "agent_key_intact": agent_key_intact,
            "chain_hash": mandate_row["chain_hash"],
        }

        # The principal's signature, if any, with the key it was checked against.
        signature, principal_signature_valid = await principal_signature_status(
            db, mandate_row, mandate_dict
        )
        mandate_dict["principal_signature"] = signature

        # A revocation (revoke_mandate) overrides the stored status.
        key_row = await get_principal_key(db, mandate_row["principal_id"])
        mandate_dict["revocation"] = None
        revocation_valid = None
        revocation_row = await get_revocation(db, mandate_row["id"])
        mandate_dict["stored_status"] = mandate_row["status"]
        if revocation_row is not None:
            mandate_dict["status"] = "revoked"
            revocation = dict(revocation_row)
            mandate_dict["revocation"] = {
                "revoked_at": revocation["revoked_at"],
                "reason": revocation["reason"],
                "principal_signature": (
                    {
                        "signature": revocation["principal_signature"],
                        "signed_at": revocation["principal_signed_at"],
                        "key_id": revocation["principal_key_id"],
                        "payload": revocation["principal_signed_payload"],
                        "algorithm": "Ed25519",
                    }
                    if revocation["principal_signature"] is not None
                    else None
                ),
                "chain_hash": revocation["chain_hash"],
            }
            if revocation["principal_signature"] is not None:
                revocation_valid = (
                    key_row is not None
                    and key_row["key_id"] == revocation["principal_key_id"]
                    and _key_row_valid(key_row)
                    and revocation_signature_valid(revocation, key_row["public_key"])
                )
            elif key_row is not None and _aware(key_row["registered_at"]) <= _aware(
                revocation["revoked_at"]
            ):
                # The principal had a key when it revoked, so the revocation was signed.
                revocation_valid = False
        else:
            # revoke_mandate writes the record and a "revoked" event together: an event
            # without its record means the record was deleted.
            cursor = await db.execute(
                "SELECT 1 FROM mandate_events WHERE mandate_id = ? AND event_type = ? LIMIT 1",
                (mandate_row["id"], "revoked"),
            )
            if await cursor.fetchone() is not None:
                revocation_valid = False

        # A suspension in force (suspend_mandate) shows in the status, unless revoked.
        suspension, suspensions, suspensions_valid = await _suspension_status(
            db, mandate_row, key_row
        )
        mandate_dict["suspension"] = suspension
        if suspension is not None and revocation_row is None and mandate_row["status"] == "active":
            mandate_dict["status"] = "suspended"

        # The chain above a sub-mandate: its own status does not show a cut parent.
        generated_at = datetime.now(UTC)
        _, refusal = await load_ancestors(db, mandate_row["parent_mandate_id"], generated_at)
        delegation_chain = {
            "broken": refusal is not None,
            "reason": refusal.reason if refusal is not None else None,
            "refused_by": refusal.refused_by if refusal is not None else None,
        }

        # Fetch all action logs for this mandate
        actions_cursor = await db.execute(
            """
            SELECT id, mandate_id, agent_id, action, evidence, result, timestamp, chain_hash
            FROM action_logs
            WHERE mandate_id = ?
            ORDER BY timestamp ASC
            """,
            (mandate_id,),
        )
        action_rows = await actions_cursor.fetchall()
        actions = [dict(row) for row in action_rows]

        # The action token that covers an action (log_action with action_token), sealed
        # into its chain_hash: the two keys appear only on covered actions, so an action
        # logged without a token keeps exactly the fields (and hash) it always had.
        links_cursor = await db.execute(
            "SELECT action_id, jti, action_hash FROM action_log_tokens WHERE mandate_id = ?",
            (mandate_id,),
        )
        token_links = {row["action_id"]: row for row in await links_cursor.fetchall()}
        actions_with_token = 0
        for action in actions:
            link = token_links.get(action["id"])
            if link is not None:
                action["action_token_jti"] = link["jti"]
                action["action_token_action_hash"] = link["action_hash"]
                actions_with_token += 1

        # Human validations the action tokens of this mandate were issued with
        # (validation_actions): one per token, with the logged action it covered if any.
        validations_cursor = await db.execute(
            "SELECT jti, action_type, validated_by, validated_content_sha256, issued_at "
            "FROM token_validations WHERE mandate_id = ? ORDER BY issued_at ASC, jti ASC",
            (mandate_id,),
        )
        action_by_jti = {link["jti"]: action_id for action_id, link in token_links.items()}
        validated_actions = [
            {**dict(row), "action_id": action_by_jti.get(row["jti"])}
            for row in await validations_cursor.fetchall()
        ]

        # The receivers' receipts (record_action_receipt), each re-checked against its
        # chain and the token the registry issued; then, for each action, the three
        # lines: authorization (token), agent's declaration (log_action), receipt.
        tokens_cursor = await db.execute(
            "SELECT jti, agent_id, action_hash, audience, issued_at, expires_at "
            "FROM issued_tokens WHERE mandate_id = ? ORDER BY issued_at ASC, jti ASC",
            (mandate_id,),
        )
        issued = {row["jti"]: dict(row) for row in await tokens_cursor.fetchall()}
        receipts: dict[str, dict[str, Any]] = {}
        receipts_intact: bool | None = None
        for receipt in await mandate_receipts(db, mandate_id):
            token_row = issued.get(receipt["jti"])
            intact = (
                token_row is not None
                and token_row["action_hash"] == receipt["action_hash"]
                and token_row["agent_id"] == receipt["agent_id"]
                and token_row["audience"] == receipt["audience"]
            )
            receipts_intact = intact and receipts_intact is not False
            receipts[receipt["jti"]] = receipt
        # Each receipt's hash is checked with the whole receipt chain of the registry: a
        # receipt deleted or edited anywhere (it may have been this mandate's) breaks it.
        if not await registry_receipts_chain_valid(db):
            receipts_intact = False
        action_trail = _action_trail(actions, token_links, issued, receipts)

        # Fetch all mandate events
        events_cursor = await db.execute(
            """
            SELECT id, mandate_id, event_type, timestamp, reason
            FROM mandate_events
            WHERE mandate_id = ?
            ORDER BY timestamp ASC
            """,
            (mandate_id,),
        )
        event_rows = await events_cursor.fetchall()
        events = [dict(row) for row in event_rows]

        # Contested actions (contest_action), each re-checked against its action and
        # the contesting principal's key.
        contests_intact = True
        action_hashes = {action["id"]: action["chain_hash"] for action in actions}
        action_contests: list[dict[str, Any]] = []
        for row, previous_hash in await mandate_contests(db, mandate_row["id"]):
            record = contest_record(row, generated_at)
            contest = dict(row)
            if not contest_hash_valid(contest, mandate_row["chain_hash"], previous_hash):
                contests_intact = False
            contester_key = await get_principal_key(db, contest["contested_by"])
            signature_ok: bool | None = None
            if contest["principal_signature"] is not None:
                signature_ok = (
                    contester_key is not None
                    and contester_key["key_id"] == contest["principal_key_id"]
                    and _key_row_valid(contester_key)
                    and contest_signature_valid(contest, contester_key["public_key"])
                )
            elif contester_key is not None and _aware(
                contester_key["registered_at"]
            ) <= _aware(contest["contested_at"]):
                # The contesting principal had a key, so the contest was signed.
                signature_ok = False
            record["principal_signature_valid"] = signature_ok
            if signature_ok is False:
                contests_intact = False
            if action_hashes.get(contest["action_id"]) != contest["action_chain_hash"]:
                contests_intact = False
            action_contests.append(record)
        contested_ids = {record["action_id"] for record in action_contests}
        event_ids: set[str] = set()
        for event in events:
            if event["event_type"] == CONTEST_EVENT:
                named = str(event["reason"]).split(":", 1)[0].removeprefix("action ")
                event_ids.add(named)
                if named not in contested_ids:
                    contests_intact = False
        if contested_ids - event_ids:
            # contest_action writes the record and its event together.
            contests_intact = False

        # Signed mandate PDFs (attach_signed_mandate_pdf), as checked when attached.
        pdf_signatures, pdf_signatures_intact = await _pdf_signatures(
            db, mandate_row, events
        )

        # Outside timestamps (record_registry_timestamp) whose anchor covers this mandate.
        timestamps, timestamps_intact = await mandate_timestamps(db, mandate_id)

        # Verify the action chain integrity
        # Action chains are anchored to the mandate's chain_hash (not "")
        actions_chain_valid = verify_chain(
            actions,
            hash_field="chain_hash",
            initial_hash=mandate_dict["chain_hash"],
        )

        proof_pack = {
            "proof_pack_version": "0.1.0",
            "generated_at": generated_at.isoformat(),
            "mandate": mandate_dict,
            "delegation_chain": delegation_chain,
            "actions": actions,
            "events": events,
            "action_contests": action_contests,
            "pdf_signatures": pdf_signatures,
            **({"validated_actions": validated_actions} if validated_actions else {}),
            "action_trail": action_trail,
            "registry_timestamps": timestamps,
            "suspensions": suspensions,
            "chain_integrity": {
                "actions_chain_valid": actions_chain_valid,
                "principal_signature_valid": principal_signature_valid,
                "revocation_signature_valid": revocation_valid,
                "suspensions_valid": suspensions_valid,
                "contests_intact": contests_intact,
                "pdf_signatures_intact": pdf_signatures_intact,
                "total_actions": len(actions),
                "actions_with_token": actions_with_token,
                "receipts_intact": receipts_intact,
                "actions_with_receipt": len(receipts),
                "timestamps_intact": timestamps_intact,
                "total_events": len(events),
            },
            "compliance_notes": {
                "ai_act_art26": (
                    "This Proof Pack records the principal's authorization, the agent's scope, "
                    "the stated legal basis, and the actions the agent declared, in a "
                    "cryptographically chained log. It can serve as evidence for the "
                    "human-oversight and record-keeping duties of deployers under AI Act "
                    "Art.26; it does not by itself make a system compliant."
                ),
                "retention": (
                    "AI Act Art.26(6): deployers of high-risk AI systems keep the logs "
                    "automatically generated by the system, to the extent they are under their "
                    "control, for a period appropriate to its intended purpose, of at least six "
                    "months, unless Union or national law, in particular on personal data "
                    "protection, provides otherwise. This Proof Pack complements those logs, "
                    "it does not replace them; archive it securely."
                ),
            },
        }

        return json.dumps(proof_pack, default=str)

    except Exception as exc:
        return json.dumps({"error": str(exc)})

    finally:
        if db is not None:
            await db.close()

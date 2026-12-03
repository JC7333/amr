"""Tests for lifting a suspension with two designated keys together.

The principal may allow it when granting the mandate (suspension_resume_by_two_keys):
two different keys of the mandate's suspension_keys sign the same resumption, in one
resume_mandate call. One key alone never lifts a suspension; the principal still can.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest

from amr import public_registry as pr
from amr.crypto.principal import b64url_encode, canonical_json, key_id, parse_public_key
from amr.models.perimeter import Perimeter
from amr.tools.create_mandate import create_mandate
from amr.tools.export_insurer_dossier import export_insurer_dossier
from amr.tools.principal_keys import prepare_mandate_signature
from amr.tools.revoke_mandate import prepare_revocation_signature, revoke_mandate
from amr.tools.suspend_mandate import (
    prepare_suspension_signature,
    resume_mandate,
    suspension_record_hash,
)
from tests.test_suspend_mandate import (
    OFFICER,
    ONCALL,
    PRINCIPAL_KEY,
    ROOT,
    _create,
    _new_key,
    _proof,
    _pub,
    _register,
    _resume,
    _sql,
    _sub,
    _suspend,
    _token,
    isolated_signing_keys,  # noqa: F401  (autouse fixture)
)

THIRD = _new_key()
REASON = "review done by two officers"


async def _two_key_mandate(**overrides: object) -> dict:
    params: dict = {
        "suspension_keys": [_pub(OFFICER), _pub(ONCALL), _pub(THIRD)],
        "suspension_resume_by_two_keys": True,
    }
    params.update(overrides)
    return await _create(**params)


async def _holder(mandate_id: str, key, reason: str = REASON,
                  signed_at: str | None = None) -> dict:
    prepared = json.loads(
        await prepare_suspension_signature(mandate_id, "resume", reason, _pub(key), signed_at)
    )
    assert "payload" in prepared, prepared
    return {
        "public_key": _pub(key),
        "signature": b64url_encode(key.sign(prepared["payload"].encode("utf-8"))),
        "signed_at": prepared["signed_at"],
    }


def _signed_by(mandate_id: str, key, reason: str = REASON) -> dict:
    """A holder's resume signature built without the registry (it may refuse to prepare)."""
    signed_at = datetime.now(UTC).isoformat()
    payload = canonical_json(
        {
            "context": "amr.suspension.v1",
            "action": "resume",
            "mandate_id": mandate_id,
            "principal_id": ROOT["principal_id"],
            "reason": reason,
            "key_id": key_id(parse_public_key(_pub(key))),
            "signed_at": signed_at,
        }
    )
    return {
        "public_key": _pub(key),
        "signature": b64url_encode(key.sign(payload)),
        "signed_at": signed_at,
    }


async def _resume_two(mandate_id: str, first=OFFICER, second=ONCALL,
                      reason: str = REASON) -> dict:
    holders = [await _holder(mandate_id, first, reason), await _holder(mandate_id, second, reason)]
    return json.loads(await resume_mandate(mandate_id, reason, holder_signatures=holders))


# --- the option is the principal's, sealed in the mandate ---------------------------


async def test_without_the_option_the_perimeter_and_hash_are_unchanged() -> None:
    plain = Perimeter(allowed_actions=("invoice.*",), suspension_keys=(_pub(OFFICER),))
    assert "suspension_resume_by_two_keys" not in plain.canonical()
    # The exact canonical form a perimeter with keys had before the option existed.
    before = json.dumps(
        {"allowed_actions": ["invoice.*"], "amount_actions": [], "currency": "EUR",
         "delegation_allowed": False, "forbidden_actions": [], "max_amount": None,
         "suspension_keys": [_pub(OFFICER)]},
        sort_keys=True, separators=(",", ":"),
    )
    assert plain.to_json() == before
    created = await _create()
    assert "suspension_resume_by_two_keys" not in created["perimeter"]


async def test_the_option_is_in_the_perimeter_and_changes_its_digest() -> None:
    keys = (_pub(OFFICER), _pub(ONCALL))
    plain = Perimeter(allowed_actions=("invoice.*",), suspension_keys=keys)
    two = Perimeter(
        allowed_actions=("invoice.*",), suspension_keys=keys, suspension_resume_by_two_keys=True
    )
    assert two.canonical()["suspension_resume_by_two_keys"] is True
    assert plain.digest() != two.digest()
    created = await _two_key_mandate()
    assert created["perimeter"]["suspension_resume_by_two_keys"] is True


async def test_the_option_needs_two_keys() -> None:
    result = json.loads(
        await create_mandate(
            **ROOT, suspension_keys=[_pub(OFFICER)], suspension_resume_by_two_keys=True
        )
    )
    assert result["code"] == "perimeter_invalid", result
    alone = json.loads(await create_mandate(**ROOT, suspension_resume_by_two_keys=True))
    assert alone["code"] == "perimeter_invalid", alone


async def test_the_principal_signature_covers_the_option() -> None:
    params = {**ROOT, "suspension_keys": [_pub(OFFICER), _pub(ONCALL)]}
    moment = "2026-12-03T21:00:00+00:00"
    plain = json.loads(await prepare_mandate_signature(**params, signed_at=moment))
    two = json.loads(
        await prepare_mandate_signature(
            **params, suspension_resume_by_two_keys=True, signed_at=moment
        )
    )
    assert plain["payload"] != two["payload"]
    assert '"suspension_resume_by_two_keys":true' in two["payload"]


async def test_a_sub_mandate_does_not_inherit_the_option() -> None:
    root = await _two_key_mandate()
    child = await _sub(root["mandate_id"])
    assert "suspension_resume_by_two_keys" not in child["perimeter"], child
    with_keys = await _sub(root["mandate_id"], suspension_keys=[_pub(OFFICER), _pub(THIRD)])
    assert "suspension_resume_by_two_keys" not in with_keys["perimeter"], with_keys


# --- lifting with two keys ----------------------------------------------------------


async def test_two_designated_keys_lift_the_suspension() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    assert (await _token(mid))["reason"] == "mandate_status_suspended"
    resumed = await _resume_two(mid)
    assert resumed["status"] == "resumed", resumed
    assert resumed["resumed_by"] == "two_suspension_keys"
    assert resumed["principal_signature"] is None
    assert len(set(resumed["holder_key_ids"])) == 2
    assert "token" in await _token(mid)


async def test_the_key_that_suspended_can_be_one_of_the_two() -> None:
    root = await _two_key_mandate()
    await _suspend(root["mandate_id"], OFFICER)
    assert (await _resume_two(root["mandate_id"], OFFICER, THIRD))["status"] == "resumed"


async def test_one_key_alone_never_lifts_it() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    one = [await _holder(mid, OFFICER)]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=one))
    assert result["code"] == "invalid_input", result
    # Nor as if it were the principal.
    prepared = json.loads(await prepare_suspension_signature(mid, "resume", REASON, _pub(OFFICER)))
    signature = b64url_encode(OFFICER.sign(prepared["payload"].encode("utf-8")))
    as_principal = json.loads(await resume_mandate(mid, REASON, signature, prepared["signed_at"]))
    assert as_principal["code"] == "principal_key_not_registered", as_principal
    await _register(PRINCIPAL_KEY)
    as_principal = json.loads(await resume_mandate(mid, REASON, signature, prepared["signed_at"]))
    assert as_principal["code"] == "principal_signature_invalid", as_principal
    assert (await _token(mid))["reason"] == "mandate_status_suspended"


async def test_the_same_signature_twice_is_refused() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    first = await _holder(mid, OFFICER)
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=[first, first]))
    assert result["code"] == "suspension_keys_not_distinct", result
    assert (await _token(mid))["reason"] == "mandate_status_suspended"


async def test_the_same_key_with_two_different_signatures_is_refused() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    later = (datetime.now(UTC) + timedelta(seconds=5)).isoformat()
    first = await _holder(mid, OFFICER)
    second = await _holder(mid, OFFICER, signed_at=later)
    assert first["signature"] != second["signature"]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=[first, second]))
    assert result["code"] == "suspension_keys_not_distinct", result


async def test_a_key_the_mandate_does_not_designate_is_refused() -> None:
    root = await _two_key_mandate(suspension_keys=[_pub(OFFICER), _pub(ONCALL)])
    mid = root["mandate_id"]
    await _suspend(mid)
    stranger = _new_key()
    prepared = json.loads(await prepare_suspension_signature(mid, "resume", REASON, _pub(stranger)))
    assert prepared["code"] == "suspension_key_not_designated"
    for pair in ([await _holder(mid, OFFICER), _signed_by(mid, stranger)],
                 [_signed_by(mid, stranger), await _holder(mid, ONCALL)]):
        result = json.loads(await resume_mandate(mid, REASON, holder_signatures=pair))
        assert result["code"] == "suspension_key_not_designated", result
    assert (await _token(mid))["reason"] == "mandate_status_suspended"


async def test_a_signature_for_another_reason_is_refused() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    holders = [await _holder(mid, OFFICER), await _holder(mid, ONCALL, "another reason")]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert result["code"] == "suspension_signature_invalid", result


async def test_a_suspend_signature_cannot_serve_to_resume() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    prepared = json.loads(await prepare_suspension_signature(mid, "suspend", REASON, _pub(ONCALL)))
    suspend_sig = b64url_encode(ONCALL.sign(prepared["payload"].encode("utf-8")))
    await _suspend(mid, OFFICER)
    holders = [
        await _holder(mid, OFFICER),
        {"public_key": _pub(ONCALL), "signature": suspend_sig, "signed_at": prepared["signed_at"]},
    ]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert result["code"] == "suspension_signature_invalid", result


async def test_a_signature_is_used_once() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid, reason="first")
    holders = [await _holder(mid, OFFICER), await _holder(mid, ONCALL)]
    first = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert first["status"] == "resumed", first
    await _suspend(mid, reason="second")
    replayed = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert replayed["code"] == "suspension_signature_replayed", replayed
    # Each one alone, paired with a fresh signature, is still refused, in either slot.
    fresh = await _holder(mid, THIRD)
    # The first signature in either slot, the second one in either slot.
    for pair in ([holders[0], fresh], [fresh, holders[0]], [holders[1], fresh],
                 [fresh, holders[1]]):
        result = json.loads(await resume_mandate(mid, REASON, holder_signatures=pair))
        assert result["code"] == "suspension_signature_replayed", result
    assert (await _token(mid))["reason"] == "mandate_status_suspended"


async def test_a_cosignature_cannot_be_replayed_as_the_principal_signature() -> None:
    """When the principal's own key is also a suspension key, its resume bytes and a
    holder's are the same bytes: a signature recorded as the second one of a lift by
    two keys must not serve again as the principal's signature."""
    root = await _two_key_mandate(suspension_keys=[_pub(OFFICER), _pub(PRINCIPAL_KEY)])
    mid = root["mandate_id"]
    await _register(PRINCIPAL_KEY)
    await _suspend(mid, reason="first")
    holders = [await _holder(mid, OFFICER), await _holder(mid, PRINCIPAL_KEY)]
    first = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert first["status"] == "resumed", first
    await _suspend(mid, reason="second")
    replayed = json.loads(
        await resume_mandate(mid, REASON, holders[1]["signature"], holders[1]["signed_at"])
    )
    assert replayed["code"] == "principal_signature_replayed", replayed
    assert (await _token(mid))["reason"] == "mandate_status_suspended"


async def test_a_principal_signature_cannot_be_replayed_as_a_cosignature() -> None:
    root = await _two_key_mandate(suspension_keys=[_pub(OFFICER), _pub(PRINCIPAL_KEY)])
    mid = root["mandate_id"]
    await _register(PRINCIPAL_KEY)
    await _suspend(mid, reason="first")
    own = await _holder(mid, PRINCIPAL_KEY)
    resumed = json.loads(await resume_mandate(mid, REASON, own["signature"], own["signed_at"]))
    assert resumed["status"] == "resumed", resumed
    await _suspend(mid, reason="second")
    replayed = json.loads(
        await resume_mandate(mid, REASON, holder_signatures=[await _holder(mid, OFFICER), own])
    )
    assert replayed["code"] == "suspension_signature_replayed", replayed


async def test_a_signature_recorded_twice_shows_in_the_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if a replay got in (an older registry, a database written by hand), the
    proof sees the same signature recorded twice."""
    from amr.tools import suspend_mandate as module

    async def never_used(db, signatures):  # the registry's own check, switched off
        return False

    monkeypatch.setattr(module, "_signature_used", never_used)
    root = await _two_key_mandate(suspension_keys=[_pub(OFFICER), _pub(PRINCIPAL_KEY)])
    mid = root["mandate_id"]
    await _register(PRINCIPAL_KEY)
    await _suspend(mid, reason="first")
    holders = [await _holder(mid, OFFICER), await _holder(mid, PRINCIPAL_KEY)]
    assert json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))["status"]
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is True
    await _suspend(mid, reason="second")
    replayed = json.loads(
        await resume_mandate(mid, REASON, holders[1]["signature"], holders[1]["signed_at"])
    )
    assert replayed["status"] == "resumed", replayed
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


async def test_a_stale_signature_is_refused() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    old = await _holder(mid, ONCALL, signed_at="2020-01-01T00:00:00+00:00")
    result = json.loads(
        await resume_mandate(mid, REASON, holder_signatures=[await _holder(mid, OFFICER), old])
    )
    assert result["code"] == "suspension_signature_stale", result


async def test_without_the_option_two_keys_cannot_lift_it() -> None:
    root = await _create()  # two suspension keys, option not given
    mid = root["mandate_id"]
    await _suspend(mid)
    prepared = json.loads(await prepare_suspension_signature(mid, "resume", REASON, _pub(OFFICER)))
    assert prepared["code"] == "suspension_resume_by_two_keys_not_allowed"
    holders = [_signed_by(mid, OFFICER), _signed_by(mid, ONCALL)]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert result["code"] == "suspension_resume_by_two_keys_not_allowed", result
    assert (await _token(mid))["reason"] == "mandate_status_suspended"


async def test_no_lift_after_revocation() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _register(PRINCIPAL_KEY)
    prepared = json.loads(await prepare_revocation_signature(mid, "ended"))
    signature = b64url_encode(PRINCIPAL_KEY.sign(prepared["payload"].encode("utf-8")))
    revoked = json.loads(await revoke_mandate(mid, "ended", signature, prepared["signed_at"]))
    assert revoked.get("status") == "revoked", revoked
    result = await _resume_two(mid)
    assert result["code"] == "mandate_already_revoked", result


async def test_not_suspended_is_refused() -> None:
    root = await _two_key_mandate()
    assert (await _resume_two(root["mandate_id"]))["code"] == "mandate_not_suspended"


async def test_principal_and_holder_signatures_together_are_refused() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    holders = [await _holder(mid, OFFICER), await _holder(mid, ONCALL)]
    result = json.loads(
        await resume_mandate(mid, REASON, "sig", "2026-12-03T21:00:00+00:00", holders)
    )
    assert result["code"] == "invalid_input", result
    extra = [{**holders[0], "role": "officer"}, holders[1]]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=extra))
    assert result["code"] == "invalid_input", result


async def test_the_principal_still_lifts_it_alone() -> None:
    root = await _two_key_mandate()
    await _suspend(root["mandate_id"])
    resumed = await _resume(root["mandate_id"])
    assert resumed["status"] == "resumed", resumed
    assert resumed["resumed_by"] == "principal"
    assert resumed["holder_key_ids"] is None


# --- what the proof, the insurer dossier and the public export show ------------------


async def test_the_proof_shows_who_lifted_it(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid)
    await _suspend(mid, reason="again")
    await _resume(mid)
    proof = await _proof(mid)
    suspend1, by_two, suspend2, by_principal = proof["suspensions"]
    assert by_two["resumed_by"] == "two_suspension_keys"
    assert by_two["signature"]["public_key"] == _pub(OFFICER)
    assert by_two["cosignature"]["public_key"] == _pub(ONCALL)
    assert by_principal["resumed_by"] == "principal"
    assert "cosignature" not in by_principal and "resumed_by" not in suspend1
    assert proof["chain_integrity"]["suspensions_valid"] is True
    versions = {row[0] for row in _sql(temp_db, "SELECT version FROM schema_version")}
    assert 16 in versions


async def test_an_altered_cosignature_shows_in_the_proof(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid)
    _sql(temp_db, "UPDATE mandate_suspension_cosignatures SET signed_at = ?",
         ("2026-01-01T00:00:00+00:00",))
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


async def test_a_deleted_cosignature_shows_in_the_proof(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid)
    _sql(temp_db, "DELETE FROM mandate_suspension_cosignatures")
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


async def test_a_cosignature_swapped_for_the_first_key_shows_in_the_proof(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid)
    first = _sql(temp_db, "SELECT key_id, public_key, signature, signed_at, signed_payload "
                          "FROM mandate_suspensions WHERE action = 'resume'")[0]
    _sql(temp_db, "UPDATE mandate_suspension_cosignatures SET key_id = ?, public_key = ?, "
                  "signature = ?, signed_at = ?, signed_payload = ?", first)
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


def _rewrite_cosignature(db_path: Path, mandate_id: str, holder: dict) -> None:
    """Replace the stored second signature and recompute the row's chain_hash, as
    someone with write access to the database could: only the re-verification of the
    signatures can catch it."""
    _sql(db_path, "UPDATE mandate_suspension_cosignatures SET key_id = ?, public_key = ?, "
                  "signature = ?, signed_at = ?, signed_payload = ?",
         (holder["key_id"], holder["public_key"], holder["signature"], holder["signed_at"],
          holder["payload"]))
    row = _sql(db_path, "SELECT s.id, s.mandate_id, s.action, s.reason, s.recorded_at, "
                        "s.key_id, s.signature, s.signed_at, m.chain_hash "
                        "FROM mandate_suspensions s JOIN mandates m ON m.id = s.mandate_id "
                        "WHERE s.mandate_id = ? AND s.action = 'resume'", (mandate_id,))[0]
    previous = _sql(db_path, "SELECT chain_hash FROM mandate_suspensions WHERE id < ? "
                             "ORDER BY id DESC LIMIT 1", (row[0],))[0][0]
    record = {
        "mandate_id": row[1], "action": row[2], "reason": row[3], "recorded_at": row[4],
        "key_id": row[5], "signature": row[6], "signed_at": row[7],
        "co_key_id": holder["key_id"], "co_signature": holder["signature"],
        "co_signed_at": holder["signed_at"],
    }
    _sql(db_path, "UPDATE mandate_suspensions SET chain_hash = ? WHERE id = ?",
         (suspension_record_hash(record, row[8], previous), row[0]))


def _holder_record(mandate_id: str, key, signed_at: str, signature: bytes | None = None) -> dict:
    payload = canonical_json({
        "context": "amr.suspension.v1", "action": "resume", "mandate_id": mandate_id,
        "principal_id": ROOT["principal_id"], "reason": REASON,
        "key_id": key_id(parse_public_key(_pub(key))), "signed_at": signed_at,
    })
    return {
        "key_id": key_id(parse_public_key(_pub(key))),
        "public_key": _pub(key),
        "signature": b64url_encode(signature if signature is not None else key.sign(payload)),
        "signed_at": signed_at,
        "payload": payload.decode("utf-8"),
    }


async def test_a_rewritten_cosignature_still_has_to_hold(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid, OFFICER, ONCALL)
    later = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    # A valid signature of a third designated key, sealed again: still a lift by two.
    _rewrite_cosignature(temp_db, mid, _holder_record(mid, THIRD, later))
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is True
    # The first key signing a second time: one key alone.
    _rewrite_cosignature(temp_db, mid, _holder_record(mid, OFFICER, later))
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False
    # A signature that does not verify.
    _rewrite_cosignature(temp_db, mid, _holder_record(mid, ONCALL, later, bytes(64)))
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


async def test_a_cosignature_swapped_without_resealing_shows(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid, OFFICER, ONCALL)
    third = _holder_record(mid, THIRD, (datetime.now(UTC) + timedelta(seconds=1)).isoformat())
    _sql(temp_db, "UPDATE mandate_suspension_cosignatures SET key_id = ?, public_key = ?, "
                  "signature = ?, signed_at = ?, signed_payload = ?",
         (third["key_id"], third["public_key"], third["signature"], third["signed_at"],
          third["payload"]))
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


async def test_a_lift_by_two_needs_the_option_in_the_proof(temp_db: Path) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid)
    stripped = json.loads(_sql(temp_db, "SELECT perimeter_json FROM mandates WHERE id = ?",
                               (mid,))[0][0])
    del stripped["suspension_resume_by_two_keys"]
    _sql(temp_db, "UPDATE mandates SET perimeter_json = ? WHERE id = ?",
         (json.dumps(stripped, sort_keys=True, separators=(",", ":")), mid))
    assert (await _proof(mid))["chain_integrity"]["suspensions_valid"] is False


async def test_the_insurer_dossier_counts_the_lifts_by_two_keys() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    await _resume_two(mid)
    result = json.loads(await export_insurer_dossier(mid, format="html"))
    dossier = result["dossier"]
    assert dossier["integrity"]["resumptions_by_two_suspension_keys"] == 1
    assert dossier["integrity"]["suspensions_valid"] is True
    assert dossier["status"]["in_force"] is True
    assert "two of them together, or the principal, may lift a suspension" in result["html"]
    assert "Suspensions lifted by two designated keys together" in result["html"]


async def test_the_public_export_shows_the_mandate_active_again() -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    snapshot = jwt.decode(await pr.build_export(), options={"verify_signature": False})
    mandates = {m["id"]: m for m in snapshot["amr_public_registry"]["mandates"]}
    assert mandates[mid]["recorded_status"] == "suspended"
    await _resume_two(mid)
    snapshot = jwt.decode(await pr.build_export(), options={"verify_signature": False})
    mandates = {m["id"]: m for m in snapshot["amr_public_registry"]["mandates"]}
    assert mandates[mid]["recorded_status"] == "active"
    assert mandates[mid]["perimeter"]["suspension_resume_by_two_keys"] is True


async def test_the_pdf_says_who_lifts_a_suspension() -> None:
    from amr.tools.prepare_mandate_pdf import prepare_mandate_pdf

    keys = [_pub(OFFICER), _pub(ONCALL)]
    two = json.loads(
        await prepare_mandate_pdf(**ROOT, suspension_keys=keys, suspension_resume_by_two_keys=True)
    )
    plain = json.loads(await prepare_mandate_pdf(**ROOT, suspension_keys=keys))
    assert "error" not in two and "error" not in plain
    assert '"suspension_resume_by_two_keys":true' in two["payload"]
    assert "suspension_resume_by_two_keys" not in plain["payload"]
    from amr.mandate_pdf import _summary

    def lift_text(prepared: dict) -> str:
        rows = dict(_summary(json.loads(prepared["payload"])))
        return rows["May suspend this mandate"]

    assert "two of these keys signing together" in lift_text(two)
    assert lift_text(plain).endswith("only the principal lifts a suspension")


@pytest.mark.parametrize("count", [0, 1, 3])
async def test_exactly_two_signatures(count: int) -> None:
    root = await _two_key_mandate()
    mid = root["mandate_id"]
    await _suspend(mid)
    holders = [await _holder(mid, k) for k in (OFFICER, ONCALL, THIRD)][:count]
    result = json.loads(await resume_mandate(mid, REASON, holder_signatures=holders))
    assert result["code"] == "invalid_input", result

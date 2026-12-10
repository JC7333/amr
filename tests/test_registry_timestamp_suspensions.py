"""Registry timestamps, anchor version 2: the suspensions are dated too.

Version 1 of the anchor left out mandate_suspensions and mandate_suspension_cosignatures
(docs/suspension-spec.md, Known limits). Version 2 covers them; an anchor of version 1
already recorded is still re-checked on the tables it covered.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from amr import registry_timestamp as rt
from amr.db.engine import get_db
from amr.registry_timestamp import (
    ANCHOR_COLUMNS,
    ANCHOR_V1_COLUMNS,
    ANCHOR_V2_COLUMNS,
    ANCHOR_VERSION,
    TimestampError,
    anchor_intact,
    anchors_intact,
    check_anchor_shape,
)
from amr.tools.registry_timestamp import record_registry_timestamp
from tests.test_registry_timestamp import _b64, _prepare, _record, _stamp, trusted  # noqa: F401
from tests.test_suspend_mandate import (
    _create,
    _proof,
    _sql,
    _suspend,
    isolated_signing_keys,  # noqa: F401  (autouse fixture)
)
from tests.test_suspension_two_keys import _resume_two, _two_key_mandate

SUSPENSION_TABLES = {"mandate_suspensions", "mandate_suspension_cosignatures"}

# The fourteen tables version 1 has always covered: an old anchor is re-checked on these.
V1_TABLES = {
    "mandates",
    "action_logs",
    "mandate_events",
    "mandate_revocations",
    "issued_tokens",
    "principal_keys",
    "issued_attestations",
    "token_amounts",
    "action_contests",
    "principal_key_domain_proofs",
    "mandate_pdf_signatures",
    "action_log_tokens",
    "token_validations",
    "action_receipts",
}


async def _suspended_and_lifted_by_two() -> dict:
    """A mandate suspended by one key, then lifted by two designated keys signing together:
    one row in mandate_suspensions per step, one second signature in the cosignatures."""
    mandate = await _two_key_mandate()
    suspended = await _suspend(mandate["mandate_id"])
    assert suspended.get("status") == "suspended", suspended
    resumed = await _resume_two(mandate["mandate_id"])
    assert resumed.get("status") == "resumed", resumed
    return mandate


def _count(db_path: Path, table: str) -> int:
    return _sql(db_path, f"SELECT COUNT(*) FROM {table}")[0][0]  # noqa: S608


def _write(db_path: Path, statement: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(statement, params)
    conn.commit()
    conn.close()


# --- version 2 ----------------------------------------------------------------------


def test_version_2_is_version_1_plus_the_two_suspension_tables() -> None:
    assert ANCHOR_VERSION == 2
    assert set(ANCHOR_V1_COLUMNS) == V1_TABLES
    assert set(ANCHOR_V2_COLUMNS) == V1_TABLES | SUSPENSION_TABLES
    for table in V1_TABLES:
        assert ANCHOR_V2_COLUMNS[table] == ANCHOR_V1_COLUMNS[table]
    assert ANCHOR_COLUMNS == {1: ANCHOR_V1_COLUMNS, 2: ANCHOR_V2_COLUMNS}


def test_version_2_covers_every_column_of_the_suspension_tables(temp_db: Path) -> None:
    import asyncio

    from amr.db.engine import init_db

    asyncio.run(init_db(temp_db))
    for table in SUSPENSION_TABLES:
        columns = tuple(row[1] for row in _sql(temp_db, f"PRAGMA table_info({table})"))
        assert ANCHOR_V2_COLUMNS[table] == columns


async def test_prepare_builds_a_version_2_anchor_counting_the_suspensions(temp_db: Path) -> None:
    await _suspended_and_lifted_by_two()
    anchor = (await _prepare())["anchor"]
    assert anchor["anchor_version"] == 2
    assert set(anchor["tables"]) == V1_TABLES | SUSPENSION_TABLES
    assert anchor["tables"]["mandate_suspensions"]["rows"] == 2
    assert anchor["tables"]["mandate_suspension_cosignatures"]["rows"] == 1
    assert _count(temp_db, "mandate_suspensions") == 2


async def test_the_suspension_digest_follows_the_specification(temp_db: Path) -> None:
    """Recompute the two new digests the way docs/registry-timestamp-spec.md says."""
    await _suspended_and_lifted_by_two()
    anchor = (await _prepare())["anchor"]
    for table in SUSPENSION_TABLES:
        columns = ", ".join(ANCHOR_V2_COLUMNS[table])
        rows = _sql(temp_db, f"SELECT rowid, {columns} FROM {table} ORDER BY rowid")  # noqa: S608
        digest = hashlib.sha256()
        for row in rows:
            line = json.dumps(list(row), separators=(",", ":"))
            digest.update(hashlib.sha256(line.encode()).digest())
        entry = anchor["tables"][table]
        assert entry["sha256"] == digest.hexdigest()
        assert entry["rows"] == len(rows)
        assert entry["last_rowid"] == rows[-1][0]


# --- a suspension changed after the timestamp is detected ---------------------------


async def test_a_timestamp_over_suspensions_is_intact_until_they_change(
    trusted: Path,  # noqa: F811
) -> None:
    mandate = await _suspended_and_lifted_by_two()
    recorded = await _record(await _stamp())
    assert "chain_hash" in recorded, recorded
    proof = await _proof(mandate["mandate_id"])
    assert proof["registry_timestamps"][0]["anchor"]["anchor_version"] == 2
    assert proof["registry_timestamps"][0]["anchor_intact"] is True
    assert proof["chain_integrity"]["timestamps_intact"] is True


@pytest.mark.parametrize(
    "statement",
    [
        # The reason of the suspension rewritten.
        "UPDATE mandate_suspensions SET reason = 'nothing happened' WHERE action = 'suspend'",
        # Who lifted it: the first holder's key id replaced.
        "UPDATE mandate_suspensions SET key_id = 'other' WHERE action = 'resume'",
        # The lifting deleted: the mandate would read as suspended again.
        "DELETE FROM mandate_suspensions WHERE action = 'resume'",
        # The second holder's signature rewritten.
        "UPDATE mandate_suspension_cosignatures SET signed_at = '2020-01-01T00:00:00+00:00'",
        # The second signature deleted: the lifting would look like one key's.
        "DELETE FROM mandate_suspension_cosignatures",
    ],
)
async def test_a_suspension_changed_after_the_timestamp_is_detected(
    trusted: Path,  # noqa: F811
    temp_db: Path,
    statement: str,
) -> None:
    mandate = await _suspended_and_lifted_by_two()
    await _record(await _stamp())
    _write(temp_db, statement)
    proof = await _proof(mandate["mandate_id"])
    assert proof["registry_timestamps"][0]["anchor_intact"] is False
    assert proof["chain_integrity"]["timestamps_intact"] is False


async def test_a_suspension_written_after_the_timestamp_is_not_a_change(
    trusted: Path,  # noqa: F811
) -> None:
    mandate = await _suspended_and_lifted_by_two()
    await _record(await _stamp())
    again = await _suspend(mandate["mandate_id"])
    assert again.get("status") == "suspended", again
    proof = await _proof(mandate["mandate_id"])
    assert proof["registry_timestamps"][0]["anchor_intact"] is True


async def test_a_suspension_replaced_under_the_same_id_is_detected(
    trusted: Path,  # noqa: F811
    temp_db: Path,
) -> None:
    """The anchored row removed and another put back under the same id."""
    mandate = await _create()
    suspended = await _suspend(mandate["mandate_id"])
    assert suspended.get("status") == "suspended", suspended
    await _record(await _stamp())
    row = _sql(temp_db, "SELECT * FROM mandate_suspensions")[0]
    _write(temp_db, "DELETE FROM mandate_suspensions")
    _write(
        temp_db,
        "INSERT INTO mandate_suspensions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (row[0], row[1], row[2], "a softer reason", *row[4:]),
    )
    proof = await _proof(mandate["mandate_id"])
    assert proof["registry_timestamps"][0]["anchor_intact"] is False


async def test_a_suspension_inserted_below_the_anchored_rowid_is_detected(
    trusted: Path,  # noqa: F811
    temp_db: Path,
) -> None:
    """A new row slipped in at a free rowid under the anchored last one (here 0)."""
    mandate = await _create()
    suspended = await _suspend(mandate["mandate_id"])
    assert suspended.get("status") == "suspended", suspended
    await _record(await _stamp())
    row = _sql(temp_db, "SELECT * FROM mandate_suspensions")[0]
    assert row[0] >= 1
    _write(
        temp_db,
        "INSERT INTO mandate_suspensions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (0, row[1], "resume", "lifted earlier", row[4], None, None, None, None, None, row[10]),
    )
    proof = await _proof(mandate["mandate_id"])
    assert proof["registry_timestamps"][0]["anchor_intact"] is False


async def test_a_shortened_anchor_covers_only_what_it_lists(
    trusted: Path,  # noqa: F811
    temp_db: Path,
) -> None:
    """The limit written in docs/registry-timestamp-spec.md: the registry checks the rows
    an anchor lists, not that it lists every row. An anchor whose suspension entries stop
    at 0 is recorded, and a later change to the suspensions is not detected by it; the
    Proof Pack shows what it covered."""
    mandate = await _suspended_and_lifted_by_two()
    prepared = await _prepare()
    empty = {"last_rowid": 0, "rows": 0, "sha256": hashlib.sha256().hexdigest()}
    for table in SUSPENSION_TABLES:
        prepared["anchor"]["tables"][table] = dict(empty)
    from amr.registry_timestamp import timestamp_request

    request = timestamp_request(prepared["anchor"])
    import asyncio

    from tests.test_registry_timestamp import TRUSTED

    response = await asyncio.to_thread(TRUSTED.respond, request, None)
    recorded = json.loads(
        await record_registry_timestamp(json.dumps(prepared["anchor"]), _b64(response))
    )
    assert recorded.get("status") == "recorded", recorded
    _write(temp_db, "UPDATE mandate_suspensions SET reason = 'nothing happened'")
    proof = await _proof(mandate["mandate_id"])
    [stamp] = proof["registry_timestamps"]
    assert stamp["anchor_intact"] is True
    assert stamp["anchor"]["tables"]["mandate_suspensions"]["rows"] == 0


# --- version 1 anchors keep their meaning -------------------------------------------


async def _record_version_1(monkeypatch: pytest.MonkeyPatch) -> dict:
    """A timestamp recorded by an AMR that still built version 1."""
    with monkeypatch.context() as patch:
        patch.setattr(rt, "ANCHOR_VERSION", 1)
        prepared = await _stamp()
        assert prepared["anchor"]["anchor_version"] == 1
        assert set(prepared["anchor"]["tables"]) == V1_TABLES
        recorded = await _record(prepared)
        assert "chain_hash" in recorded, recorded
    return prepared


async def test_a_recorded_version_1_anchor_is_still_re_checked(
    trusted: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mandate = await _suspended_and_lifted_by_two()
    await _record_version_1(monkeypatch)
    proof = await _proof(mandate["mandate_id"])
    [stamp] = proof["registry_timestamps"]
    assert stamp["anchor"]["anchor_version"] == 1
    assert stamp["anchor_intact"] is True
    assert proof["chain_integrity"]["timestamps_intact"] is True


async def test_a_version_1_anchor_still_detects_a_change_in_its_tables(
    trusted: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    temp_db: Path,
) -> None:
    mandate = await _suspended_and_lifted_by_two()
    await _record_version_1(monkeypatch)
    _write(temp_db, "UPDATE mandates SET scope = 'rewritten'")
    proof = await _proof(mandate["mandate_id"])
    assert proof["registry_timestamps"][0]["anchor_intact"] is False
    assert proof["chain_integrity"]["timestamps_intact"] is False


async def test_a_version_1_anchor_does_not_cover_the_suspensions(
    trusted: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    temp_db: Path,
) -> None:
    """The limit version 2 lifts, written as a test: an old anchor stays intact when a
    suspension changes, and the new anchor next to it does not."""
    mandate = await _suspended_and_lifted_by_two()
    await _record_version_1(monkeypatch)
    await _record(await _stamp())
    proof = await _proof(mandate["mandate_id"])
    assert [s["anchor_intact"] for s in proof["registry_timestamps"]] == [True, True]
    _write(temp_db, "UPDATE mandate_suspensions SET reason = 'nothing happened'")
    proof = await _proof(mandate["mandate_id"])
    versions = [s["anchor"]["anchor_version"] for s in proof["registry_timestamps"]]
    assert versions == [1, 2]
    assert [s["anchor_intact"] for s in proof["registry_timestamps"]] == [True, False]
    assert proof["chain_integrity"]["timestamps_intact"] is False


async def test_mixed_versions_read_together_give_the_answers_of_each_alone(
    trusted: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    temp_db: Path,
) -> None:
    await _suspended_and_lifted_by_two()
    old = (await _record_version_1(monkeypatch))["anchor"]
    new = (await _stamp())["anchor"]
    _write(temp_db, "DELETE FROM mandate_suspension_cosignatures")
    db = await get_db(temp_db)
    try:
        together = await anchors_intact(db, [old, new, old])
        alone = [await anchor_intact(db, a) for a in (old, new, old)]
    finally:
        await db.close()
    assert together == alone == [True, False, True]


# --- what record_registry_timestamp accepts -----------------------------------------


async def test_record_refuses_a_version_1_anchor_from_a_client(
    trusted: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An anchor of version 1 is true but covers fewer tables: a client cannot choose to
    leave the suspensions out of a new timestamp."""
    await _suspended_and_lifted_by_two()
    with monkeypatch.context() as patch:
        patch.setattr(rt, "ANCHOR_VERSION", 1)
        prepared = await _stamp()
    body = json.loads(
        await record_registry_timestamp(
            json.dumps(prepared["anchor"]), _b64(prepared["response"])
        )
    )
    assert body["code"] == "anchor_invalid"
    assert "prepare a new timestamp request" in body["error"]


def test_the_shape_check_knows_each_version_and_its_tables() -> None:
    def anchor(version: object, tables: set[str]) -> dict:
        entry = {"last_rowid": 0, "rows": 0, "sha256": "0" * 64}
        return {
            "anchor_version": version,
            "computed_at": "2026-12-10T21:00:00+00:00",
            "nonce": 1,
            "tables": {table: dict(entry) for table in tables},
        }

    both = V1_TABLES | SUSPENSION_TABLES
    assert check_anchor_shape(anchor(1, V1_TABLES))["anchor_version"] == 1
    assert check_anchor_shape(anchor(2, both))["anchor_version"] == 2
    assert check_anchor_shape(anchor(2, both), current_only=True)["anchor_version"] == 2
    refused = [
        (anchor(1, V1_TABLES), {"current_only": True}),  # older version, for a new record
        (anchor(1, both), {}),  # version 1 with the tables of version 2
        (anchor(2, V1_TABLES), {}),  # version 2 without the suspensions
        (anchor(3, both), {}),  # a version AMR does not know
        (anchor(True, V1_TABLES), {}),  # True == 1 in Python, not an integer version
        (anchor("2", both), {}),
    ]
    for candidate, options in refused:
        with pytest.raises(TimestampError) as caught:
            check_anchor_shape(candidate, **options)
        assert caught.value.code == "anchor_invalid"

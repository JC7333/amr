"""Proof Packs re-check every covering timestamp reading each table once.

get_proof re-checks, for every timestamp that covers the mandate, that the registry
still holds what was anchored. These tests hold the one-pass check to the same answers
as checking each anchor on its own, and to reading each row once however many
timestamps there are. The time-stamping service is the test one of
test_registry_timestamp (no network call).
"""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

import amr.registry_timestamp as rt
from amr.db.engine import get_db, init_db
from amr.registry_timestamp import (
    ANCHOR_V1_COLUMNS,
    anchor_intact,
    anchors_intact,
    compute_anchor,
)
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.log_action import log_action
from tests.test_registry_timestamp import BASE, _record, _stamp, trusted  # noqa: F401


async def _fill(actions: int) -> str:
    mandate = json.loads(await create_mandate(**BASE))
    for _ in range(actions):
        await log_action(mandate["mandate_id"], BASE["agent_id"], "note.write", "{}")
    return mandate["mandate_id"]


async def _anchor() -> dict:
    await init_db()
    db = await get_db()
    try:
        return await compute_anchor(db, datetime.now(UTC))
    finally:
        await db.close()


async def _check(anchors: list[dict]) -> tuple[list[bool], list[bool]]:
    db = await get_db()
    try:
        together = await anchors_intact(db, anchors)
        alone = [await anchor_intact(db, anchor) for anchor in anchors]
    finally:
        await db.close()
    return together, alone


def _tamper(temp_db: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(temp_db))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


async def test_one_pass_gives_the_digest_of_each_prefix() -> None:
    """Every last_rowid, in any order, repeated, between rows or past the end."""
    mandate_id = await _fill(6)
    db = await get_db()
    try:
        for table in ANCHOR_V1_COLUMNS:
            wanted = [9, 0, 3, 3, 1, 7, 2, 100, 5]
            together = await rt._table_digests(db, table, wanted)
            assert set(together) == set(wanted)
            for last_rowid in wanted:
                assert together[last_rowid] == await rt._table_digest(db, table, last_rowid)
        assert await rt._table_digests(db, "action_logs", []) == {}
    finally:
        await db.close()
    assert mandate_id


def _reference_digest(temp_db: Path, table: str, last_rowid: int) -> tuple[int, str]:
    """The digest as the specification defines it, computed apart from AMR's code."""
    conn = sqlite3.connect(str(temp_db))
    try:
        rows = conn.execute(rt._ANCHOR_V1_SQL[table], (last_rowid,)).fetchall()
    finally:
        conn.close()
    digest = hashlib.sha256()
    for row in rows:
        cells = [{"hex": bytes(v).hex()} if isinstance(v, bytes) else v for v in row]
        line = json.dumps(cells, separators=(",", ":"), ensure_ascii=True)
        digest.update(hashlib.sha256(line.encode("utf-8")).digest())
    return len(rows), digest.hexdigest()


async def test_one_pass_matches_an_independent_reference_on_every_table(temp_db: Path) -> None:
    """Rowid gaps (a deleted row) and a negative rowid included."""
    await _fill(5)
    await _anchor()
    _tamper(temp_db, "DELETE FROM action_logs WHERE rowid = 3")
    conn = sqlite3.connect(str(temp_db))
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM action_logs WHERE rowid = 1").fetchone())
    conn.close()
    row["id"] = "negative-rowid"
    columns = ", ".join(["rowid", *row])
    marks = ", ".join("?" * (len(row) + 1))
    _tamper(
        temp_db,
        f"INSERT INTO action_logs ({columns}) VALUES ({marks})",  # noqa: S608 - test, fixed columns
        (-2, *row.values()),
    )
    wanted = [0, 1, 2, 3, 4, 5, 6, 50, 2]
    db = await get_db()
    try:
        for table in ANCHOR_V1_COLUMNS:
            together = await rt._table_digests(db, table, wanted)
            for last_rowid in wanted:
                assert together[last_rowid] == _reference_digest(temp_db, table, last_rowid)
    finally:
        await db.close()


async def test_the_prefix_digest_is_the_one_the_specification_defines() -> None:
    """rows and SHA-256 over the SHA-256 of each row line, as written in the spec."""
    await _fill(3)
    db = await get_db()
    try:
        together = await rt._table_digests(db, "action_logs", [2, 3])
        cursor = await db.execute(rt._ANCHOR_V1_SQL["action_logs"], (3,))
        lines = [
            json.dumps([rt._cell(v) for v in tuple(row)], separators=(",", ":"), ensure_ascii=True)
            for row in await cursor.fetchall()
        ]
    finally:
        await db.close()
    for last_rowid in (2, 3):
        digest = hashlib.sha256()
        for line in lines[:last_rowid]:
            digest.update(hashlib.sha256(line.encode("utf-8")).digest())
        assert together[last_rowid] == (last_rowid, digest.hexdigest())


async def test_rows_after_an_anchor_do_not_count_for_it() -> None:
    await _fill(2)
    first = await _anchor()
    await _fill(3)
    second = await _anchor()
    assert first["tables"]["action_logs"]["rows"] == 2
    assert second["tables"]["action_logs"]["rows"] == 5
    together, alone = await _check([first, second])
    assert together == alone == [True, True]


async def test_answers_come_back_in_the_order_given() -> None:
    await _fill(1)
    first = await _anchor()
    await _fill(1)
    second = await _anchor()
    stale = json.loads(json.dumps(first))
    stale["tables"]["action_logs"]["sha256"] = "0" * 64
    together, alone = await _check([second, stale, first])
    assert together == alone == [True, False, True]
    assert await _check([]) == ([], [])


async def test_an_anchor_with_another_row_count_is_broken() -> None:
    """The anchored row count is checked too, not only the digest."""
    await _fill(2)
    first = await _anchor()
    await _fill(1)
    second = await _anchor()
    for table in ("action_logs", "mandates"):
        miscounted = json.loads(json.dumps(second))
        miscounted["tables"][table]["rows"] -= 1
        together, alone = await _check([first, miscounted])
        assert together == alone == [True, False]


async def test_a_row_changed_between_two_anchors_breaks_only_the_later_one(
    temp_db: Path,
) -> None:
    await _fill(2)
    first = await _anchor()
    await _fill(2)
    second = await _anchor()
    _tamper(temp_db, "UPDATE action_logs SET evidence = '{\"x\":1}' WHERE rowid = 4")
    together, alone = await _check([first, second])
    assert together == alone == [True, False]


async def test_a_row_changed_before_both_anchors_breaks_both(temp_db: Path) -> None:
    await _fill(2)
    first = await _anchor()
    await _fill(2)
    second = await _anchor()
    _tamper(temp_db, "UPDATE action_logs SET result = 'rewritten' WHERE rowid = 1")
    together, alone = await _check([first, second])
    assert together == alone == [False, False]


async def test_a_row_deleted_between_two_anchors_breaks_only_the_later_one(
    temp_db: Path,
) -> None:
    await _fill(2)
    first = await _anchor()
    await _fill(2)
    second = await _anchor()
    _tamper(temp_db, "DELETE FROM action_logs WHERE rowid = 3")
    together, alone = await _check([first, second])
    assert together == alone == [True, False]


async def test_a_row_inserted_below_an_anchor_breaks_it(temp_db: Path) -> None:
    """A row slipped in at a rowid below an anchored one, even a negative rowid."""
    await _fill(2)
    first = await _anchor()
    await _fill(2)
    second = await _anchor()
    conn = sqlite3.connect(str(temp_db))
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM action_logs WHERE rowid = 1").fetchone())
    conn.close()
    row["id"] = "forged-action"
    columns = ", ".join(["rowid", *row])
    marks = ", ".join("?" * (len(row) + 1))
    _tamper(
        temp_db,
        f"INSERT INTO action_logs ({columns}) VALUES ({marks})",  # noqa: S608 - test, fixed columns
        (-1, *row.values()),
    )
    together, alone = await _check([first, second])
    assert together == alone == [False, False]


async def test_a_change_in_another_table_is_seen_by_every_anchor_that_covers_it(
    temp_db: Path,
) -> None:
    await _fill(1)
    first = await _anchor()
    await _fill(1)
    second = await _anchor()
    _tamper(temp_db, "UPDATE mandates SET scope = 'Send notes' WHERE rowid = 2")
    together, alone = await _check([first, second])
    assert together == alone == [True, False]


async def test_each_row_is_hashed_once_whatever_the_number_of_anchors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchors = []
    for _ in range(5):
        await _fill(3)
        anchors.append(await _anchor())
    db = await get_db()
    try:
        cursor = await db.execute("SELECT COUNT(*) AS n FROM action_logs")
        action_rows = (await cursor.fetchone())["n"]
        cursor = await db.execute("SELECT COUNT(*) AS n FROM mandates")
        mandate_rows = (await cursor.fetchone())["n"]
    finally:
        await db.close()
    calls = 0
    real = rt._row_sha256

    def counting(values: tuple) -> bytes:
        nonlocal calls
        calls += 1
        return real(values)

    monkeypatch.setattr(rt, "_row_sha256", counting)
    db = await get_db()
    try:
        assert await anchors_intact(db, anchors) == [True] * 5
    finally:
        await db.close()
    # One hash per row of each table up to the last anchor, not one per row and anchor.
    assert calls == action_rows + mandate_rows + _other_rows(anchors[-1])


def _other_rows(anchor: dict) -> int:
    return sum(
        entry["rows"]
        for table, entry in anchor["tables"].items()
        if table not in ("action_logs", "mandates")
    )


async def test_the_proof_marks_each_timestamp_on_its_own(trusted: Path, temp_db: Path) -> None:  # noqa: F811
    mandate_id = await _fill(1)
    await _record(await _stamp())
    await log_action(mandate_id, BASE["agent_id"], "note.write", "{}")
    await _record(await _stamp())
    await log_action(mandate_id, BASE["agent_id"], "note.write", "{}")
    await _record(await _stamp())
    proof = json.loads(await get_proof(mandate_id))
    assert [s["anchor_intact"] for s in proof["registry_timestamps"]] == [True] * 3
    assert [s["actions_covered"] for s in proof["registry_timestamps"]] == [1, 2, 3]
    assert proof["chain_integrity"]["timestamps_intact"] is True
    _tamper(temp_db, "UPDATE action_logs SET result = 'rewritten' WHERE rowid = 2")
    proof = json.loads(await get_proof(mandate_id))
    assert [s["anchor_intact"] for s in proof["registry_timestamps"]] == [True, False, False]
    assert proof["chain_integrity"]["timestamps_intact"] is False

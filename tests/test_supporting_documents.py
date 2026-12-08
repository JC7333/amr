"""Tests for supporting documents: the pieces behind the authorization of an agent.

Covers the model (form, canonical JSON list), templates (reserved key, keyword argument,
health template note), create_mandate (validation, sealing into the chain hash, unchanged
hash without it, root mandates only, principal signature coverage), what verify_mandate
and get_proof return, and the mandate PDF summary.
"""

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from pydantic import ValidationError

from amr.crypto.chain import compute_hash
from amr.crypto.principal import MANDATE_CONTEXT, b64url_encode, key_registration_payload
from amr.db.engine import init_db
from amr.mandate_pdf import build_mandate_pdf
from amr.models.organ_decision import ORGAN_DECISION_KEY, OrganDecision
from amr.models.perimeter import Perimeter
from amr.models.supporting_documents import (
    MAX_DOCUMENTS,
    SUPPORTING_DOCUMENTS_KEY,
    SupportingDocument,
    SupportingDocumentsError,
    recorded_supporting_documents,
    supporting_documents_from_metadata,
    supporting_documents_from_metadata_value,
    supporting_documents_to_metadata_value,
)
from amr.templates import AGENT_SANTE_RGPD_ID, get_template
from amr.tools.create_mandate import create_mandate
from amr.tools.get_proof import get_proof
from amr.tools.principal_keys import prepare_mandate_signature, register_principal_key
from amr.tools.verify_mandate import verify_mandate

PRINCIPAL = "org:chu-exemple"
AGENT = "agent:assistant-planification"

BASE = {
    "principal_id": PRINCIPAL,
    "agent_id": AGENT,
    "scope": "Handle the outpatient schedule",
    "legal_basis_regulation": "Delegation of authority",
    "legal_basis_article": "Section 2",
    "duration_hours": 24.0,
    "allowed_actions": ["appointment.book"],
}

PIECE = {
    "kind": "impact_assessment",
    "holder": "Data protection officer",
    "title": "Impact assessment of the scheduling assistant",
    "dated": "2026-09-10",
    "reference": "DPIA-2026-07",
}


def _piece(**changes: object) -> SupportingDocument:
    return SupportingDocument(**{**PIECE, **changes})  # type: ignore[arg-type]


def _four() -> tuple[SupportingDocument, ...]:
    return (
        _piece(kind="record_of_processing", title="Entry in the record", reference=None),
        _piece(),
        _piece(kind="security_opinion", holder="Security officer", title="Security opinion"),
        _piece(kind="usage_charter", holder="Governance body", title="Charter", reference=None),
    )


def _value(pieces: tuple[SupportingDocument, ...] | None = None) -> str:
    return supporting_documents_to_metadata_value(pieces if pieces is not None else _four())


async def _create(**kwargs: object) -> dict:
    return json.loads(await create_mandate(**{**BASE, **kwargs}))  # type: ignore[arg-type]


def _row(db_path: Path, mandate_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM mandates WHERE id = ?", (mandate_id,)).fetchone()
    finally:
        conn.close()


def _count(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("SELECT COUNT(*) FROM mandates").fetchone()[0]
    finally:
        conn.close()


def _hash_data(row: sqlite3.Row) -> dict:
    legal = json.loads(row["legal_basis_json"])
    data = {
        "id": row["id"],
        "principal_id": row["principal_id"],
        "agent_id": row["agent_id"],
        "scope": row["scope"],
        "legal_basis_regulation": legal["regulation"],
        "legal_basis_article": legal["article"],
        "legal_basis_jurisdiction": legal["jurisdiction"],
        "duration_hours": BASE["duration_hours"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "parent_mandate_id": row["parent_mandate_id"],
    }
    if row["perimeter_json"]:
        data["perimeter"] = Perimeter.from_json(row["perimeter_json"]).canonical()
    return data


# --- Model ---------------------------------------------------------------------------


def test_list_round_trips_through_canonical_json_in_the_given_order() -> None:
    pieces = _four()
    raw = _value(pieces)
    assert [d["kind"] for d in json.loads(raw)] == [
        "record_of_processing",
        "impact_assessment",
        "security_opinion",
        "usage_charter",
    ]
    assert json.loads(raw)[1] == PIECE
    assert supporting_documents_from_metadata_value(raw) == pieces
    assert raw == json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"))


def test_reference_is_optional() -> None:
    piece = _piece(reference=None)
    assert piece.canonical()["reference"] is None
    assert supporting_documents_from_metadata_value(_value((piece,))) == (piece,)


@pytest.mark.parametrize("field", ["kind", "holder", "title", "reference"])
@pytest.mark.parametrize("bad", ["", "   ", " padded", "padded "])
def test_text_fields_cannot_be_blank_or_padded(field: str, bad: str) -> None:
    with pytest.raises(ValidationError):
        _piece(**{field: bad})


@pytest.mark.parametrize(
    "field,limit", [("kind", 100), ("holder", 200), ("title", 300), ("reference", 200)]
)
def test_text_fields_have_a_length_limit(field: str, limit: int) -> None:
    assert _piece(**{field: "x" * limit})
    with pytest.raises(ValidationError):
        _piece(**{field: "x" * (limit + 1)})


@pytest.mark.parametrize(
    "bad", ["2026-9-10", "10/09/2026", "2026-09-10T00:00:00", "2026-02-30", "20260910", 20260910]
)
def test_dated_is_a_real_iso_date(bad: object) -> None:
    with pytest.raises(ValidationError):
        _piece(dated=bad)


def test_unknown_fields_and_wrong_types_are_refused() -> None:
    with pytest.raises(ValidationError):
        SupportingDocument(**{**PIECE, "content": "the text"})  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        _piece(holder=42)


def test_piece_is_immutable() -> None:
    piece = _piece()
    with pytest.raises(ValidationError):
        piece.title = "Another"  # type: ignore[misc]


def test_list_holds_one_to_twenty_unique_pieces() -> None:
    with pytest.raises(SupportingDocumentsError) as empty:
        supporting_documents_to_metadata_value(())
    assert empty.value.code == "supporting_documents_invalid"
    many = tuple(_piece(title=f"Opinion {n}") for n in range(MAX_DOCUMENTS))
    assert len(json.loads(supporting_documents_to_metadata_value(many))) == MAX_DOCUMENTS
    with pytest.raises(SupportingDocumentsError):
        supporting_documents_to_metadata_value((*many, _piece(title="One more")))
    with pytest.raises(SupportingDocumentsError) as twice:
        supporting_documents_to_metadata_value((_piece(), _piece()))
    assert "unique" in twice.value.message


@pytest.mark.parametrize(
    "raw,code",
    [
        ("not json", "supporting_documents_invalid"),
        ('{"kind":"x"}', "supporting_documents_invalid"),
        ("[]", "supporting_documents_invalid"),
        ('["text"]', "supporting_documents_invalid"),
        ('[{"kind":"x"}]', "supporting_documents_invalid"),
    ],
)
def test_metadata_value_must_be_a_valid_list(raw: str, code: str) -> None:
    with pytest.raises(SupportingDocumentsError) as excinfo:
        supporting_documents_from_metadata_value(raw)
    assert excinfo.value.code == code


def test_metadata_value_must_be_canonical() -> None:
    loose = json.dumps([PIECE], indent=1)
    with pytest.raises(SupportingDocumentsError) as excinfo:
        supporting_documents_from_metadata_value(loose)
    assert excinfo.value.code == "supporting_documents_not_canonical"


def test_metadata_without_the_key_has_no_pieces() -> None:
    assert supporting_documents_from_metadata({"client_ref": "x"}) is None
    assert recorded_supporting_documents('{"client_ref": "x"}') is None


@pytest.mark.parametrize("metadata_json", ["not json", '{"supporting_documents": "[1]"}', "[]"])
def test_recorded_pieces_read_anything_else_as_none(metadata_json: str) -> None:
    assert recorded_supporting_documents(metadata_json) is None


# --- Templates -------------------------------------------------------------------------


def test_any_template_takes_the_pieces_as_a_keyword() -> None:
    sante = get_template(AGENT_SANTE_RGPD_ID)
    kwargs = sante.create_mandate_kwargs(supporting_documents=_four())
    assert kwargs["metadata"][SUPPORTING_DOCUMENTS_KEY] == _value()
    without = sante.create_mandate_kwargs()
    assert SUPPORTING_DOCUMENTS_KEY not in without["metadata"]


def test_template_takes_any_iterable_of_pieces() -> None:
    sante = get_template(AGENT_SANTE_RGPD_ID)
    kwargs = sante.create_mandate_kwargs(supporting_documents=(d for d in _four()))
    assert kwargs["metadata"][SUPPORTING_DOCUMENTS_KEY] == _value()


def test_supporting_documents_key_is_reserved_in_principal_metadata() -> None:
    sante = get_template(AGENT_SANTE_RGPD_ID)
    with pytest.raises(ValueError, match="reserved"):
        sante.create_mandate_kwargs(metadata={SUPPORTING_DOCUMENTS_KEY: _value()})


@pytest.mark.parametrize("bad", [(), "text", [PIECE]])
def test_template_refuses_anything_but_a_list_of_pieces(bad: object) -> None:
    sante = get_template(AGENT_SANTE_RGPD_ID)
    with pytest.raises(ValueError):
        sante.create_mandate_kwargs(supporting_documents=bad)  # type: ignore[arg-type]


def test_health_template_names_the_four_pieces_and_the_limit() -> None:
    notes = " ".join(get_template(AGENT_SANTE_RGPD_ID).notes)
    for words in (
        "supporting_documents",
        "impact assessment",
        "security opinion",
        "usage charter",
        "does not check that they exist",
    ):
        assert words in notes


# --- create_mandate --------------------------------------------------------------------


async def test_mandate_records_and_returns_the_pieces(temp_db: Path) -> None:
    result = await _create(metadata={SUPPORTING_DOCUMENTS_KEY: _value()})
    assert result["status"] == "created", result
    expected = [d.canonical() for d in _four()]
    assert result["supporting_documents"] == expected
    verified = json.loads(await verify_mandate(AGENT, "appointment.book"))
    assert verified["supporting_documents"] == expected
    named = json.loads(
        await verify_mandate(AGENT, "appointment.book", mandate_id=result["mandate_id"])
    )
    assert named["supporting_documents"] == expected
    proof = json.loads(await get_proof(result["mandate_id"]))
    assert proof["mandate"]["supporting_documents"] == expected


async def test_pieces_are_sealed_into_the_chain_hash(temp_db: Path) -> None:
    result = await _create(metadata={SUPPORTING_DOCUMENTS_KEY: _value()})
    row = _row(temp_db, result["mandate_id"])
    data = _hash_data(row)
    assert result["chain_hash"] != compute_hash(data, "")
    data["supporting_documents"] = [d.canonical() for d in _four()]
    assert result["chain_hash"] == compute_hash(data, "") == row["chain_hash"]


async def test_pieces_and_decision_are_both_sealed(temp_db: Path) -> None:
    decision = OrganDecision(
        body="Digital strategy committee",
        title="Use of the scheduling assistant",
        decided_on="2026-10-01",
        authorized_personnel=("Head of outpatient department",),
    )
    result = await _create(
        metadata={
            ORGAN_DECISION_KEY: decision.to_metadata_value(),
            SUPPORTING_DOCUMENTS_KEY: _value(),
        }
    )
    row = _row(temp_db, result["mandate_id"])
    data = _hash_data(row)
    data["organ_decision"] = decision.canonical()
    data["supporting_documents"] = [d.canonical() for d in _four()]
    assert row["chain_hash"] == compute_hash(data, "")
    assert result["organ_decision"] == decision.canonical()


async def test_mandate_without_pieces_keeps_its_exact_hash(temp_db: Path) -> None:
    result = await _create(metadata={"client_ref": "x"})
    assert result["supporting_documents"] is None
    row = _row(temp_db, result["mandate_id"])
    assert result["chain_hash"] == compute_hash(_hash_data(row), "")
    assert (
        json.loads(await verify_mandate(AGENT, "appointment.book"))["supporting_documents"] is None
    )
    proof = json.loads(await get_proof(result["mandate_id"]))
    assert proof["mandate"]["supporting_documents"] is None


async def test_template_mandate_with_pieces_end_to_end(temp_db: Path) -> None:
    sante = get_template(AGENT_SANTE_RGPD_ID)
    kwargs = sante.create_mandate_kwargs(supporting_documents=_four())
    result = await _create(**kwargs)
    assert result["status"] == "created", result
    assert [d["kind"] for d in result["supporting_documents"]] == [d.kind for d in _four()]


@pytest.mark.parametrize("raw", ["not json", "[]", json.dumps([PIECE], indent=1)])
async def test_malformed_pieces_are_refused_and_nothing_is_written(temp_db: Path, raw: str) -> None:
    await init_db(temp_db)
    result = await _create(metadata={SUPPORTING_DOCUMENTS_KEY: raw})
    assert result["code"].startswith("supporting_documents_"), result
    assert _count(temp_db) == 0


async def test_piece_dated_after_today_utc_is_refused(temp_db: Path) -> None:
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
    pieces = (_piece(), _piece(kind="usage_charter", dated=tomorrow))
    await init_db(temp_db)
    result = await _create(metadata={SUPPORTING_DOCUMENTS_KEY: _value(pieces)})
    assert result["code"] == "supporting_documents_invalid", result
    assert "future" in result["error"]
    assert _count(temp_db) == 0


async def test_piece_dated_today_utc_is_accepted(temp_db: Path) -> None:
    today = datetime.now(UTC).date().isoformat()
    result = await _create(metadata={SUPPORTING_DOCUMENTS_KEY: _value((_piece(dated=today),))})
    assert result["status"] == "created", result


async def test_pieces_on_a_sub_mandate_are_refused(temp_db: Path) -> None:
    parent = await _create(allowed_actions=["appointment.book"], delegation_allowed=True)
    assert parent["status"] == "created", parent
    result = await _create(
        principal_id=AGENT,
        agent_id="agent:sub",
        parent_mandate_id=parent["mandate_id"],
        allowed_actions=["appointment.book"],
        duration_hours=1.0,
        metadata={SUPPORTING_DOCUMENTS_KEY: _value()},
    )
    assert result["code"] == "supporting_documents_on_sub_mandate", result
    assert _count(temp_db) == 1


async def test_pieces_need_no_perimeter(temp_db: Path) -> None:
    result = await _create(allowed_actions=None, metadata={SUPPORTING_DOCUMENTS_KEY: _value()})
    assert result["status"] == "created", result
    assert result["perimeter"] is None


# --- Principal signature covers the pieces -----------------------------------------------


def _pub(key: ed25519.Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return b64url_encode(raw)


async def _register(key: ed25519.Ed25519PrivateKey) -> None:
    proof = b64url_encode(key.sign(key_registration_payload(PRINCIPAL, _pub(key))))
    registered = json.loads(await register_principal_key(PRINCIPAL, _pub(key), proof))
    assert "key_id" in registered, registered


async def _signed(key: ed25519.Ed25519PrivateKey, metadata: dict[str, str]) -> dict:
    args = {**BASE, "metadata": metadata}
    prepared = json.loads(await prepare_mandate_signature(**args))  # type: ignore[arg-type]
    signature = b64url_encode(key.sign(prepared["payload"].encode("utf-8")))
    return {**args, "principal_signature": signature, "signed_at": prepared["signed_at"]}


async def test_signed_mandate_with_pieces_is_valid_in_the_proof(temp_db: Path) -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    await _register(key)
    signed = await _signed(key, {SUPPORTING_DOCUMENTS_KEY: _value()})
    result = json.loads(await create_mandate(**signed))  # type: ignore[arg-type]
    assert result["status"] == "created", result
    proof = json.loads(await get_proof(result["mandate_id"]))
    assert proof["chain_integrity"]["principal_signature_valid"] is True
    assert proof["mandate"]["supporting_documents"] == [d.canonical() for d in _four()]


@pytest.mark.parametrize("tampered", ["added", "changed"])
async def test_signature_covers_the_pieces_so_adding_or_changing_them_fails(
    temp_db: Path, tampered: str
) -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    await _register(key)
    signed = await _signed(key, {} if tampered == "added" else {SUPPORTING_DOCUMENTS_KEY: _value()})
    signed["metadata"] = {SUPPORTING_DOCUMENTS_KEY: _value((_piece(holder="Anyone"),))}
    result = json.loads(await create_mandate(**signed))  # type: ignore[arg-type]
    assert result["code"] == "principal_signature_invalid"
    assert _count(temp_db) == 0


# --- Mandate PDF ------------------------------------------------------------------------


def _pdf_text(metadata: dict[str, str]) -> str:
    payload = json.dumps(
        {
            "context": MANDATE_CONTEXT,
            "principal_id": PRINCIPAL,
            "agent_id": AGENT,
            "scope": "Handle the outpatient schedule",
            "metadata": metadata,
            "signed_at": "2026-11-06T21:00:00+00:00",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    pdf = build_mandate_pdf(payload)
    shown = []
    for stream in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf, re.DOTALL):
        for raw in re.findall(rb"\(((?:\\.|[^\\()])*)\) Tj", stream):
            shown.append(re.sub(rb"\\(.)", rb"\1", raw).decode("cp1252"))
    return "\n".join(shown)


def test_pdf_summary_shows_one_line_per_piece_and_the_limit() -> None:
    text = _pdf_text({SUPPORTING_DOCUMENTS_KEY: _value()})
    head = text.split("Exact content of the mandate")[0]
    assert "Supporting document 2: impact_assessment: Impact assessment of the scheduling" in head
    assert "Supporting document 1: record_of_processing: Entry in the record, held by" in head
    assert "Supporting document 4: usage_charter" in head
    assert "Supporting document 5" not in head
    assert "ref. DPIA-2026-07" in head
    assert "the registry does not check that" in head


def test_pdf_without_pieces_or_with_a_malformed_list_has_no_piece_row() -> None:
    for metadata in ({}, {SUPPORTING_DOCUMENTS_KEY: "not json"}):
        head = _pdf_text(metadata).split("Exact content of the mandate")[0]
        assert "Supporting document" not in head
        assert "About these documents" not in head

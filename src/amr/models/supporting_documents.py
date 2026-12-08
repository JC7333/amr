"""Supporting documents: the pieces behind the authorization of an agent.

In an organization, the decision to let an AI agent act rarely rests on one paper. A
facility typically holds several opinions and records before a tool is authorized: an
entry in the record of processing activities and an impact assessment (data protection
officer), a security opinion (security officer), the validation of the digital governance
body, and a usage charter. Each has its own holder and its own date.

The mandate can list them, one line per piece: its kind, who holds it, its title, its
date and an optional reference. The list travels in the mandate metadata under the
reserved key ``supporting_documents``, as the compact canonical JSON produced by
``supporting_documents_to_metadata_value()``. Because it is metadata, a principal
signature covers it; ``create_mandate`` also seals it into the mandate's chain hash.
Mandates without it keep their exact hash.

The registry records what the principal declares: it does not check that a piece exists,
that its holder issued it, or what it says. A piece does not widen or narrow the
perimeter. The list is recorded on root mandates only: an agent cannot declare one for
its own sub-agent.
"""

import json
import re
from collections.abc import Sequence
from datetime import date
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

SUPPORTING_DOCUMENTS_KEY = "supporting_documents"
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
MAX_DOCUMENTS = 20


class SupportingDocumentsError(ValueError):
    """A supporting documents list is malformed. ``code`` is a stable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _clean(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be blank")
    if stripped != value:
        raise ValueError("must not start or end with whitespace")
    return value


class SupportingDocument(BaseModel):
    """One piece behind the mandate (an opinion, a record, a charter). Immutable."""

    model_config = {"extra": "forbid", "frozen": True}

    kind: str = Field(..., min_length=1, max_length=100)
    holder: str = Field(..., min_length=1, max_length=200)
    title: str = Field(..., min_length=1, max_length=300)
    dated: str
    reference: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("kind", "holder", "title", "reference")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        return None if value is None else _clean(value)

    @field_validator("dated")
    @classmethod
    def _iso_date(cls, value: str) -> str:
        if not isinstance(value, str) or not DATE_RE.fullmatch(value):
            raise ValueError("dated must be a date written YYYY-MM-DD")
        date.fromisoformat(value)
        return value

    @property
    def dated_date(self) -> date:
        return date.fromisoformat(self.dated)

    def canonical(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "holder": self.holder,
            "title": self.title,
            "dated": self.dated,
            "reference": self.reference,
        }


def _check_list(documents: Sequence[SupportingDocument]) -> None:
    if not 1 <= len(documents) <= MAX_DOCUMENTS:
        raise SupportingDocumentsError(
            "supporting_documents_invalid",
            f"supporting_documents must list 1 to {MAX_DOCUMENTS} pieces",
        )
    canon = [json.dumps(d.canonical(), sort_keys=True) for d in documents]
    if len(set(canon)) != len(canon):
        raise SupportingDocumentsError(
            "supporting_documents_invalid", "supporting_documents entries must be unique"
        )


def supporting_documents_to_metadata_value(documents: Sequence[SupportingDocument]) -> str:
    """Compact canonical JSON, the only accepted form of the ``supporting_documents`` key.

    The pieces keep the order the principal gave.
    """
    _check_list(documents)
    return json.dumps(
        [d.canonical() for d in documents],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def supporting_documents_from_metadata_value(raw: str) -> tuple[SupportingDocument, ...]:
    """Parse the ``supporting_documents`` metadata value; raise SupportingDocumentsError."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise SupportingDocumentsError(
            "supporting_documents_invalid", "supporting_documents must be a JSON list"
        ) from None
    if not isinstance(data, list):
        raise SupportingDocumentsError(
            "supporting_documents_invalid", "supporting_documents must be a JSON list"
        )
    documents = []
    for entry in data:
        if not isinstance(entry, dict):
            raise SupportingDocumentsError(
                "supporting_documents_invalid", "each supporting document must be a JSON object"
            )
        try:
            documents.append(SupportingDocument.model_validate(entry))
        except ValidationError as exc:
            raise SupportingDocumentsError("supporting_documents_invalid", str(exc)) from None
    if supporting_documents_to_metadata_value(documents) != raw:
        raise SupportingDocumentsError(
            "supporting_documents_not_canonical",
            "supporting_documents must be the exact output of "
            "supporting_documents_to_metadata_value()",
        )
    return tuple(documents)


def supporting_documents_from_metadata(
    metadata: dict[str, str],
) -> tuple[SupportingDocument, ...] | None:
    """Return the pieces carried by mandate metadata, or None if there are none."""
    if SUPPORTING_DOCUMENTS_KEY not in metadata:
        return None
    return supporting_documents_from_metadata_value(metadata[SUPPORTING_DOCUMENTS_KEY])


def recorded_supporting_documents(metadata_json: str) -> list[dict[str, Any]] | None:
    """The pieces recorded in a stored mandate's metadata JSON, or None.

    A value that is not a valid canonical list (possible only for a mandate created
    before the key was reserved) is reported as no pieces.
    """
    try:
        documents = supporting_documents_from_metadata(json.loads(metadata_json))
    except (SupportingDocumentsError, ValueError, TypeError):
        return None
    return [d.canonical() for d in documents] if documents is not None else None

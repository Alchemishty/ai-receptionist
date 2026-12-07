"""Parse contact exports (CSV, vCard) and import them, queueing unseen name tokens."""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass

from receptionist.brain.ports.storage import (
    ContactEdit,
    ContactImportRow,
    ContactWriter,
    JobKind,
    JobQueue,
    NameTokenStore,
)
from receptionist.core.ids import ContactId, NumberE164
from receptionist.core.names import tokenize_name
from receptionist.core.phone import Parsed, normalize_number

TRANSLITERATION_BATCH_SIZE = 200
_TRUE_VALUES = frozenset({"true", "yes", "y", "1"})


@dataclass(frozen=True)
class RowError:
    row_number: int
    message: str


@dataclass(frozen=True)
class ParsedContacts:
    rows: tuple[ContactImportRow, ...]
    errors: tuple[RowError, ...]


@dataclass(frozen=True)
class ImportReport:
    imported: int
    errors: tuple[RowError, ...]
    duplicate_numbers: tuple[NumberE164, ...]
    new_tokens: tuple[str, ...]


def _numbers(raw_numbers: Sequence[str]) -> tuple[tuple[NumberE164, ...], list[str]]:
    numbers: list[NumberE164] = []
    invalid: list[str] = []
    for raw in (r.strip() for r in raw_numbers):
        if not raw:
            continue
        normalized = normalize_number(raw)
        if isinstance(normalized, Parsed):
            numbers.append(NumberE164(normalized.number_e164))
        else:
            invalid.append(raw)
    return tuple(dict.fromkeys(numbers)), invalid


def _row(
    name: str,
    raw_numbers: Sequence[str],
    relationship: str | None,
    tags: Sequence[str],
    is_vip: bool,
    notes: str | None,
    row_number: int,
    errors: list[RowError],
) -> ContactImportRow | None:
    if not name.strip():
        errors.append(RowError(row_number, "missing contact name"))
        return None
    numbers, invalid = _numbers(raw_numbers)
    shown = ", ".join(f"'{raw}'" for raw in invalid)
    if not numbers:
        detail = f" (invalid: {shown})" if invalid else ""
        errors.append(RowError(row_number, f"'{name.strip()}' has no valid phone number{detail}"))
        return None
    if invalid:
        errors.append(RowError(row_number, f"'{name.strip()}': skipped invalid numbers {shown}"))
    clean_tags = tuple(t.strip() for t in tags if t.strip())
    return ContactImportRow(
        name.strip(), numbers, relationship or None, clean_tags, is_vip, notes or None
    )


def parse_contacts_csv(text: str) -> ParsedContacts:
    """Columns: name, phones (';'-separated), relationship, tags (';'), is_vip, notes."""
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or not {"name", "phones"} <= set(reader.fieldnames):
        raise ValueError("contacts CSV needs at least the columns 'name' and 'phones'")
    rows: list[ContactImportRow] = []
    errors: list[RowError] = []
    for index, record in enumerate(reader, start=2):
        row = _row(
            record.get("name") or "",
            (record.get("phones") or "").split(";"),
            (record.get("relationship") or "").strip(),
            (record.get("tags") or "").split(";"),
            (record.get("is_vip") or "").strip().casefold() in _TRUE_VALUES,
            (record.get("notes") or "").strip(),
            index,
            errors,
        )
        if row is not None:
            rows.append(row)
    return ParsedContacts(tuple(rows), tuple(errors))


def parse_vcards(text: str) -> ParsedContacts:
    """vCard 3.0/4.0: FN, TEL (many), CATEGORIES (a 'VIP' category marks a VIP), NOTE."""
    unfolded = text.replace("\r\n", "\n").replace("\n ", "").replace("\n\t", "")
    rows: list[ContactImportRow] = []
    errors: list[RowError] = []
    card: dict[str, list[str]] = {}
    for line in unfolded.split("\n"):
        key, _, value = line.partition(":")
        field = key.split(";")[0].upper()
        if field == "BEGIN":
            card = {}
        elif field == "END":
            categories = [c.strip() for c in ",".join(card.get("CATEGORIES", [])).split(",")]
            is_vip = any(c.casefold() == "vip" for c in categories)
            tags = [c for c in categories if c and c.casefold() != "vip"]
            notes = " ".join(card.get("NOTE", []))
            row = _row(
                " ".join(card.get("FN", [])),
                card.get("TEL", []),
                None,
                tags,
                is_vip,
                notes,
                len(rows) + len(errors) + 1,
                errors,
            )
            if row is not None:
                rows.append(row)
        elif field:
            card.setdefault(field, []).append(value)
    return ParsedContacts(tuple(rows), tuple(errors))


async def import_contacts(
    parsed: ParsedContacts, writer: ContactWriter, tokens: NameTokenStore, jobs: JobQueue
) -> ImportReport:
    result = await writer.upsert_contacts(parsed.rows)
    new_tokens = await queue_new_tokens([row.display_name for row in parsed.rows], tokens, jobs)
    return ImportReport(result.imported, parsed.errors, result.duplicate_numbers, new_tokens)


async def edit_contact(
    contact_id: ContactId,
    edit: ContactEdit,
    writer: ContactWriter,
    tokens: NameTokenStore,
    jobs: JobQueue,
) -> tuple[str, ...]:
    """The owner's edit of one contact. A renamed contact's unseen name tokens are queued for
    transliteration, as an import's are; returns them. Raises as `update_contact` does."""
    await writer.update_contact(contact_id, edit)
    return await queue_new_tokens([edit.display_name], tokens, jobs)


async def queue_new_tokens(
    names: Sequence[str], tokens: NameTokenStore, jobs: JobQueue
) -> tuple[str, ...]:
    """Queue transliteration for the names' tokens not yet stored; returns them, sorted."""
    all_tokens = sorted({t for name in names for t in tokenize_name(name).name_tokens})
    known = await tokens.known(all_tokens)
    new_tokens = [t for t in all_tokens if t not in known]
    for start in range(0, len(new_tokens), TRANSLITERATION_BATCH_SIZE):
        batch = new_tokens[start : start + TRANSLITERATION_BATCH_SIZE]
        await jobs.enqueue(JobKind.TRANSLITERATE, {"tokens": "\n".join(batch)})
    return tuple(new_tokens)

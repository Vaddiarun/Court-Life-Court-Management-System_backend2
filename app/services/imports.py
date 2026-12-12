"""Bulk case import: find CNR numbers in any uploaded file or pasted text, then add the cases
in the background a few at a time (court lookups are slow and rate-limited).

Each row moves: pending -> (waiting: asked the court site to fetch a new case) -> added,
exists, not_found or failed. The cron tick ("collect") and the local scheduler call
process_imports() every minute.
"""

import csv
import io
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Case, CaseImport, CaseImportItem, User
from app.models.enums import CaseSource, Role
from app.providers.court.base import (
    CaseNotFound,
    ProviderError,
    ProviderRateLimited,
    is_valid_cnr,
    normalize_cnr,
)

log = logging.getLogger("courtlife.imports")

MAX_CNRS = 2000
PER_TICK = 15  # rows fetched per minute; keeps well inside provider rate limits
RETRY_NOT_FOUND = [timedelta(minutes=2), timedelta(minutes=5), timedelta(minutes=15)]

# 4 letters + 12 digits, allowing the spaces / dashes / slashes people type or portals print
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{4}(?:[ \t\-/]?\d){12})(?![0-9])")


class UnreadableFile(ValueError):
    pass


def extract_cnrs(text: str) -> list[str]:
    """Every valid CNR in the text, uppercased, in first-seen order, without repeats."""
    seen: dict[str, None] = {}
    for m in _CANDIDATE.finditer(text or ""):
        cnr = normalize_cnr(m.group(1))
        if is_valid_cnr(cnr):
            seen.setdefault(cnr, None)
    return list(seen)


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="ignore")


def file_to_text(filename: str, data: bytes) -> str:
    """Plain text of a CSV, TXT, Excel (.xlsx) or PDF file, enough to find CNRs in it."""
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        from openpyxl import load_workbook

        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as e:
            raise UnreadableFile("This Excel file could not be opened. Please save it again as .xlsx or .csv.") from e
        lines = []
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                lines.append(" ".join("" if v is None else str(v) for v in row))
        return "\n".join(lines)
    if name.endswith(".xls"):
        raise UnreadableFile("Old Excel (.xls) files are not supported. Please open it and save as .xlsx or .csv.")
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(data))
            return "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception as e:
            raise UnreadableFile("This PDF could not be read. If it is a scanned image, please upload a CSV or Excel list instead.") from e
    text = _decode(data)
    if name.endswith(".csv"):
        # join cells so a CNR split across odd quoting still reads as one token
        try:
            return "\n".join(" ".join(row) for row in csv.reader(io.StringIO(text)))
        except csv.Error:
            return text
    return text


async def existing_cnrs(db: AsyncSession, tenant_id, cnrs: list[str]) -> dict[str, tuple[uuid.UUID, str]]:
    if not cnrs:
        return {}
    rows = await db.execute(select(Case.cnr, Case.id, Case.title).where(Case.tenant_id == tenant_id, Case.cnr.in_(cnrs)))
    return {cnr: (cid, title) for cnr, cid, title in rows.all()}


async def start_import(
    db: AsyncSession, user: User, cnrs: list[str], source_name: str | None, lead_lawyer_id, sync_enabled: bool
) -> CaseImport:
    batch = CaseImport(
        tenant_id=user.tenant_id,
        created_by_id=user.id,
        source_name=(source_name or "")[:300] or None,
        lead_lawyer_id=lead_lawyer_id,
        sync_enabled=sync_enabled,
        total=len(cnrs),
    )
    db.add(batch)
    await db.flush()
    already = await existing_cnrs(db, user.tenant_id, cnrs)
    now = datetime.now(UTC)
    for cnr in cnrs:
        item = CaseImportItem(import_id=batch.id, tenant_id=user.tenant_id, cnr=cnr, next_try_at=now)
        if cnr in already:
            item.status, item.case_id, item.title = "exists", already[cnr][0], already[cnr][1]
            item.message = "Already in your cases"
        db.add(item)
    await db.flush()
    return batch


async def _add_one(db: AsyncSession, item: CaseImportItem, batch: CaseImport, provider) -> None:
    from app.api.v1.cases import _fetch_record_quick, create_case_from_record

    if existing := (await existing_cnrs(db, item.tenant_id, [item.cnr])).get(item.cnr):
        item.status, item.case_id, item.title, item.message = "exists", existing[0], existing[1], "Already in your cases"
        return
    item.attempts += 1
    try:
        record = await _fetch_record_quick(db, provider, item.tenant_id, item.cnr, ask_live=item.attempts == 1)
    except CaseNotFound:
        if item.attempts <= len(RETRY_NOT_FOUND):
            item.status = "waiting"
            item.message = "Fetching from the court website - this can take a few minutes for new cases"
            item.next_try_at = datetime.now(UTC) + RETRY_NOT_FOUND[item.attempts - 1]
        else:
            item.status = "not_found"
            item.message = "No record found on eCourts for this CNR. Please check the number."
        return
    except ProviderRateLimited:
        item.attempts -= 1  # not the case's fault; try again shortly
        item.status = "pending"
        item.next_try_at = datetime.now(UTC) + timedelta(minutes=2)
        raise
    except ProviderError as e:
        if item.attempts < 3:
            item.next_try_at = datetime.now(UTC) + timedelta(minutes=5)
            item.message = "Court website did not respond - will try again"
        else:
            item.status = "failed"
            item.message = str(e)[:500] or "Could not fetch this case"
        return
    creator = await db.get(User, batch.created_by_id) if batch.created_by_id else None
    lead = batch.lead_lawyer_id or (creator.id if creator and creator.role == Role.LAWYER else None)
    case = await create_case_from_record(
        db,
        tenant_id=item.tenant_id,
        cnr=item.cnr,
        record=record,
        provider_name=provider.name,
        actor=creator,
        lead_lawyer_id=lead,
        sync_enabled=batch.sync_enabled,
        source=CaseSource.PROVIDER,
    )
    item.status, item.case_id, item.title, item.message = "added", case.id, case.title, None


async def process_imports(db: AsyncSession, limit: int = PER_TICK) -> dict:
    """Work through due import rows (oldest first). Safe to call every minute."""
    from app.api.v1.cases import get_court_provider_or_none

    provider = get_court_provider_or_none()
    if provider is None:
        return {"processed": 0, "reason": "court provider not configured"}
    now = datetime.now(UTC)
    items = (
        (
            await db.execute(
                select(CaseImportItem)
                .where(CaseImportItem.status.in_(("pending", "waiting")), CaseImportItem.next_try_at <= now)
                .order_by(CaseImportItem.next_try_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    done = 0
    touched: set[uuid.UUID] = set()
    for item in items:
        batch = await db.get(CaseImport, item.import_id)
        touched.add(item.import_id)
        try:
            async with db.begin_nested():
                await _add_one(db, item, batch, provider)
        except ProviderRateLimited:
            log.info("import paused: provider rate limit")
            break
        except Exception as e:
            log.exception("import row %s failed", item.cnr)
            item.status, item.message = "failed", f"Could not add this case ({type(e).__name__})"
        done += 1
    for batch_id in touched:
        left = await db.scalar(
            select(func.count())
            .select_from(CaseImportItem)
            .where(CaseImportItem.import_id == batch_id, CaseImportItem.status.in_(("pending", "waiting")))
        )
        if not left:
            batch = await db.get(CaseImport, batch_id)
            batch.finished_at = batch.finished_at or datetime.now(UTC)
    await db.flush()
    return {"processed": done}

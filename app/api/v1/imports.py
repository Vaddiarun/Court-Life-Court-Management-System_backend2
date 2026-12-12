"""Bulk import of existing cases: upload a file (CSV, Excel, text, PDF) or paste text,
preview the CNR numbers found, then add them all in the background."""

import uuid
from datetime import datetime

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import DB, Manager, audit, get_tenant_member
from app.models import CaseImport, CaseImportItem
from app.models.enums import Role
from app.providers.court.base import is_valid_cnr, normalize_cnr
from app.services.billing import ensure_can_add
from app.services.imports import MAX_CNRS, UnreadableFile, existing_cnrs, extract_cnrs, file_to_text, process_imports, start_import

router = APIRouter(prefix="/imports", tags=["imports"])

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


class ExistingCase(BaseModel):
    cnr: str
    case_id: uuid.UUID
    title: str


class PreviewOut(BaseModel):
    source_name: str | None
    found: int
    new: list[str]
    existing: list[ExistingCase]
    too_many: bool = False


class ImportIn(BaseModel):
    cnrs: list[str] = Field(min_length=1)
    source_name: str | None = None
    lead_lawyer_id: uuid.UUID | None = None
    sync_enabled: bool = True


class ImportItemOut(BaseModel):
    cnr: str
    status: str
    case_id: uuid.UUID | None
    title: str | None
    message: str | None

    model_config = {"from_attributes": True}


class ImportOut(BaseModel):
    id: uuid.UUID
    source_name: str | None
    total: int
    created_at: datetime
    finished_at: datetime | None
    counts: dict[str, int]
    items: list[ImportItemOut] | None = None


async def _counts(db, import_id) -> dict[str, int]:
    rows = await db.execute(
        select(CaseImportItem.status, func.count()).where(CaseImportItem.import_id == import_id).group_by(CaseImportItem.status)
    )
    counts = {"pending": 0, "waiting": 0, "added": 0, "exists": 0, "not_found": 0, "failed": 0}
    counts.update({k: v for k, v in rows.all()})
    return counts


async def _out(db, batch: CaseImport, with_items: bool) -> ImportOut:
    items = None
    if with_items:
        rows = (
            (await db.execute(select(CaseImportItem).where(CaseImportItem.import_id == batch.id).order_by(CaseImportItem.cnr)))
            .scalars()
            .all()
        )
        items = [ImportItemOut.model_validate(r) for r in rows]
    return ImportOut(
        id=batch.id,
        source_name=batch.source_name,
        total=batch.total,
        created_at=batch.created_at,
        finished_at=batch.finished_at,
        counts=await _counts(db, batch.id),
        items=items,
    )


@router.post("/preview", response_model=PreviewOut)
async def preview_import(
    user: Manager,
    db: DB,
    file: UploadFile | None = File(None),
    text: str | None = Form(None),
):
    """Find CNR numbers in an uploaded file or pasted text. Nothing is saved yet."""
    if file is None and not (text or "").strip():
        raise HTTPException(422, "Upload a file or paste some text that contains CNR numbers")
    content = text or ""
    source_name = "Pasted text"
    if file is not None:
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "This file is larger than 10 MB. Please split it into smaller files.")
        try:
            content = file_to_text(file.filename or "", data) + "\n" + content
        except UnreadableFile as e:
            raise HTTPException(422, str(e)) from None
        source_name = file.filename
    cnrs = extract_cnrs(content)
    if not cnrs:
        raise HTTPException(
            422,
            "No CNR numbers were found. A CNR has 16 characters: 4 letters and 12 numbers, e.g. APAN150001142026.",
        )
    too_many = len(cnrs) > MAX_CNRS
    cnrs = cnrs[:MAX_CNRS]
    already = await existing_cnrs(db, user.tenant_id, cnrs)
    return PreviewOut(
        source_name=source_name,
        found=len(cnrs),
        new=[c for c in cnrs if c not in already],
        existing=[ExistingCase(cnr=c, case_id=already[c][0], title=already[c][1]) for c in cnrs if c in already],
        too_many=too_many,
    )


@router.post("", response_model=ImportOut, status_code=201)
async def create_import(body: ImportIn, user: Manager, db: DB, request: Request):
    """Start adding the cases. Rows are fetched in the background; poll GET /imports/{id}."""
    cnrs = list(dict.fromkeys(c for c in (normalize_cnr(x) for x in body.cnrs) if is_valid_cnr(c)))
    if not cnrs:
        raise HTTPException(422, "No valid CNR numbers to import")
    if len(cnrs) > MAX_CNRS:
        raise HTTPException(422, f"Please import at most {MAX_CNRS} cases at a time")
    await ensure_can_add(db, user.tenant_id, "cases", len(cnrs))
    lead = None
    if body.lead_lawyer_id:
        member = await get_tenant_member(db, user.tenant_id, body.lead_lawyer_id)
        if member.role not in (Role.LAWYER, Role.FIRM_ADMIN):
            raise HTTPException(422, "Lead lawyer must be a lawyer or firm admin")
        lead = member.id
    batch = await start_import(db, user, cnrs, body.source_name, lead, body.sync_enabled)
    await audit(db, user, "cases.import_started", "case_import", batch.id, {"total": len(cnrs)}, request)
    await db.commit()
    # start straight away so the first few appear at once; the rest continue every minute
    try:
        await process_imports(db, limit=3)
        await db.commit()
    except Exception:  # noqa: BLE001 - the background run will pick them up
        await db.rollback()
    await db.refresh(batch)
    return await _out(db, batch, with_items=True)


@router.get("", response_model=list[ImportOut])
async def list_imports(user: Manager, db: DB):
    rows = (
        (
            await db.execute(
                select(CaseImport).where(CaseImport.tenant_id == user.tenant_id).order_by(CaseImport.created_at.desc()).limit(20)
            )
        )
        .scalars()
        .all()
    )
    return [await _out(db, b, with_items=False) for b in rows]


@router.get("/{import_id}", response_model=ImportOut)
async def get_import(import_id: uuid.UUID, user: Manager, db: DB):
    batch = await db.get(CaseImport, import_id)
    if batch is None or batch.tenant_id != user.tenant_id:
        raise HTTPException(404, "Import not found")
    return await _out(db, batch, with_items=True)


@router.post("/{import_id}/retry", response_model=ImportOut)
async def retry_import(import_id: uuid.UUID, user: Manager, db: DB):
    """Try the 'not found' and 'failed' rows again (e.g. after correcting a provider issue)."""
    batch = await db.get(CaseImport, import_id)
    if batch is None or batch.tenant_id != user.tenant_id:
        raise HTTPException(404, "Import not found")
    rows = (
        (
            await db.execute(
                select(CaseImportItem).where(CaseImportItem.import_id == batch.id, CaseImportItem.status.in_(("not_found", "failed")))
            )
        )
        .scalars()
        .all()
    )
    for r in rows:
        r.status, r.attempts, r.message, r.next_try_at = "pending", 0, None, datetime.now(r.next_try_at.tzinfo)
    batch.finished_at = None
    await db.flush()
    return await _out(db, batch, with_items=True)

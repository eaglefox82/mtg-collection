from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app import collection, db
from app.api.deps import get_conn, get_rates, get_user, paging
from app.auth import Identity
from app.availability import AVAILABILITY_FILTERS
from app.availability import usage as availability_usage
from app.importers import csv as csv_import
from app.pricing.fx import Rates
from app.pricing.snapshots import value_history

router = APIRouter(prefix="/api/v1", tags=["collection"])


class EntryCreate(BaseModel):
    card_id: str
    finish: str = "nonfoil"
    condition: str = "NM"
    language: str | None = None
    quantity: int = Field(1, ge=1, le=10000)
    notes: str | None = None
    tags: list[str] | None = None
    location: str = ""
    location_detail: str | None = None


class EntryUpdate(BaseModel):
    quantity: int | None = Field(None, ge=0, le=10000)
    finish: str | None = None
    condition: str | None = None
    language: str | None = None
    notes: str | None = None
    tags: list[str] | None = None
    location: str | None = None
    location_detail: str | None = None


class SaleRequest(BaseModel):
    quantity: int = Field(1, ge=1, le=10000)
    note: str | None = None


@router.get("/collection")
def list_entries(
    q: str | None = None,
    set: str | None = None,  # noqa: A002
    colors: str | None = None,
    identity: str | None = None,
    type: str | None = None,  # noqa: A002
    rarity: str | None = None,
    finish: str | None = None,
    condition: str | None = None,
    language: str | None = None,
    tag: str | None = None,
    format: str | None = None,  # noqa: A002
    availability: str | None = None,
    location: str | None = None,
    cmc_min: float | None = None,
    cmc_max: float | None = None,
    sort: str = "name",
    pages: tuple[int, int] = Depends(paging),
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
):
    page, per_page = pages
    if availability and availability not in AVAILABILITY_FILTERS:
        raise HTTPException(
            status_code=422,
            detail=f"availability must be one of {', '.join(AVAILABILITY_FILTERS)}",
        )
    rows, total = collection.list_entries(
        conn,
        q=q,
        set_code=set,
        colors=colors,
        identity=identity,
        type_line=type,
        rarity=rarity,
        finish=finish,
        condition=condition,
        language=language,
        tag=tag,
        legal_in=format,
        availability=availability,
        location=location,
        cmc_min=cmc_min,
        cmc_max=cmc_max,
        sort=sort,
        page=page,
        per_page=per_page,
    )
    usage = availability_usage(conn, [r["oracle_id"] for r in rows])
    return {
        "items": [collection.entry_view(r, rates, usage.get(r["oracle_id"])) for r in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


@router.post("/collection", status_code=201)
def add_entry(
    body: EntryCreate,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    user: Identity = Depends(get_user),
):
    try:
        row = collection.add(conn, source="manual", added_by=user.label, **body.model_dump())
    except collection.CollectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return collection.entry_view(
        row, rates, availability_usage(conn, [row["oracle_id"]]).get(row["oracle_id"])
    )


@router.get("/collection/summary")
def summary(
    group_by: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
):
    groups = [g.strip() for g in group_by.split(",")] if group_by else None
    return collection.summary(conn, rates, groups)


@router.get("/collection/value-history")
def history(
    days: int = 365, conn: sqlite3.Connection = Depends(get_conn), _: Identity = Depends(get_user)
):
    return {"items": value_history(conn, days)}


@router.get("/collection/export.csv")
def export(conn: sqlite3.Connection = Depends(get_conn), _: Identity = Depends(get_user)):
    return PlainTextResponse(
        collection.export_csv(conn),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="collection.csv"'},
    )


@router.post("/collection/import")
async def import_csv(
    request: Request,
    file: UploadFile = File(...),
    format: str = Form("auto"),  # noqa: A002
    dry_run: bool = Form(True),
    conn: sqlite3.Connection = Depends(get_conn),
    user: Identity = Depends(get_user),
):
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV is larger than 20 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    try:
        fmt, rows = csv_import.parse(text, format)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    csv_import.resolve(conn, rows, request.app.state.name_index)
    out = csv_import.preview(rows, fmt)
    if not dry_run:
        out["applied"] = csv_import.apply(conn, rows, fmt, added_by=user.label)
    return out


@router.get("/tags")
def tags(conn: sqlite3.Connection = Depends(get_conn), _: Identity = Depends(get_user)):
    return {"items": collection.list_tags(conn)}


@router.get("/deletions")
def deletions(
    limit: int = 200,
    oracle_id: str | None = None,
    card_id: str | None = None,
    reason: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    _: Identity = Depends(get_user),
):
    """Rows that left the collection, with a snapshot of each — newest first."""
    items = collection.deletions_log(
        conn, limit=limit, oracle_id=oracle_id, card_id=card_id, reason=reason
    )
    return {"items": items, "rows": len(items), "total": sum(i["quantity"] for i in items)}


@router.get("/sales")
def sales(
    limit: int = 200,
    oracle_id: str | None = None,
    card_id: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    _: Identity = Depends(get_user),
):
    """Every recorded sale, newest first — kept even after the last copy left the collection."""
    items = collection.sales_log(conn, limit=limit, oracle_id=oracle_id, card_id=card_id)
    return {
        "items": items,
        "total": sum(i["quantity"] for i in items),
        "sales": len(items),
    }


@router.get("/collection/{entry_id}")
def get_entry(
    entry_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
):
    row = collection.get_entry(conn, entry_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No such entry")
    return collection.entry_view(
        row, rates, availability_usage(conn, [row["oracle_id"]]).get(row["oracle_id"])
    )


@router.patch("/collection/{entry_id}")
def patch_entry(
    entry_id: int,
    body: EntryUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
):
    if collection.get_entry(conn, entry_id) is None:
        raise HTTPException(status_code=404, detail="No such entry")
    try:
        row = collection.update(conn, entry_id, **body.model_dump())
    except collection.CollectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if row is None:
        return {"deleted": True}
    return collection.entry_view(
        row, rates, availability_usage(conn, [row["oracle_id"]]).get(row["oracle_id"])
    )


class SuggestExclude(BaseModel):
    note: str | None = None


@router.post("/suggestions/exclude/{oracle_id}", status_code=201)
def exclude_from_suggestions(
    oracle_id: str,
    body: SuggestExclude,
    conn: sqlite3.Connection = Depends(get_conn),
    _: Identity = Depends(get_user),
):
    """Never offer this card in deck suggestions again."""
    if (
        conn.execute("SELECT 1 FROM cards WHERE oracle_id = ? LIMIT 1", (oracle_id,)).fetchone()
        is None
    ):
        raise HTTPException(status_code=404, detail="No card with that oracle id")
    conn.execute(
        "INSERT INTO suggestion_excludes (oracle_id, created_at, note) VALUES (?, ?, ?) "
        "ON CONFLICT(oracle_id) DO UPDATE SET note = excluded.note",
        (oracle_id, db.now_iso(), body.note),
    )
    conn.commit()
    return {"oracle_id": oracle_id, "excluded": True}


@router.delete("/suggestions/exclude/{oracle_id}")
def allow_suggestions_again(
    oracle_id: str, conn: sqlite3.Connection = Depends(get_conn), _: Identity = Depends(get_user)
):
    cur = conn.execute("DELETE FROM suggestion_excludes WHERE oracle_id = ?", (oracle_id,))
    conn.commit()
    return {"oracle_id": oracle_id, "excluded": cur.rowcount == 0}


@router.get("/suggestions/exclude")
def list_excludes(conn: sqlite3.Connection = Depends(get_conn), _: Identity = Depends(get_user)):
    rows = conn.execute(
        "SELECT x.oracle_id, x.created_at, x.note, "
        "(SELECT name FROM cards c WHERE c.oracle_id = x.oracle_id LIMIT 1) AS name "
        "FROM suggestion_excludes x ORDER BY x.created_at DESC"
    ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/collection/{entry_id}/sell")
def sell_entry(
    entry_id: int,
    body: SaleRequest,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    user: Identity = Depends(get_user),
):
    """Record copies as sold: they leave the collection and land in the sales log."""
    result = collection.sell(conn, entry_id, body.quantity, by=user.label, note=body.note)
    if result is None:
        raise HTTPException(status_code=404, detail="No such entry")
    row = result["entry"]
    if row is None:
        return {"sold": result["quantity"], "deleted": True, "sale_id": result["sale_id"]}
    view = collection.entry_view(
        row, rates, availability_usage(conn, [row["oracle_id"]]).get(row["oracle_id"])
    )
    view["sale_id"] = result["sale_id"]
    return view


@router.delete("/collection/{entry_id}")
def delete_entry(
    entry_id: int,
    note: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    user: Identity = Depends(get_user),
):
    if not collection.remove(conn, entry_id, by=user.label, note=note):
        raise HTTPException(status_code=404, detail="No such entry")
    return {"deleted": True}

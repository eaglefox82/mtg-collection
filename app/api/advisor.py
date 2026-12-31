"""Deck advice endpoints: upgrades, building from the collection, purchases, brackets."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import advisor, brackets, llm
from app.api.deps import get_conn, get_rates, get_user
from app.auth import Identity
from app.pricing.fx import Rates

router = APIRouter(prefix="/api/v1/advisor", tags=["advisor"])


@router.get("/status")
def status(_: Identity = Depends(get_user)) -> dict[str, Any]:
    """Is the local model up, and which bracket list is bundled."""
    health = llm.health()
    return {
        "llm": health,
        "game_changers": {"count": len(brackets.GAME_CHANGERS), "refreshed": brackets.GC_REFRESHED},
        "brackets": brackets.BRACKETS,
    }


@router.get("/decks/{deck_id}/summary")
def deck_summary(
    deck_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
) -> dict[str, Any]:
    try:
        return advisor.summary(conn, deck_id, rates)
    except LookupError:
        raise HTTPException(status_code=404, detail="No such deck") from None


@router.get("/decks/{deck_id}/upgrades")
def upgrades(
    deck_id: int,
    limit: int = 6,
    llm_off: bool = False,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
) -> dict[str, Any]:
    try:
        return advisor.upgrades(
            conn, deck_id, rates, limit=max(1, min(limit, 12)), use_llm=not llm_off
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="No such deck") from None


@router.get("/decks/{deck_id}/bracket")
def bracket(
    deck_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    _: Identity = Depends(get_user),
) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM decks WHERE id = ?", (deck_id,)).fetchone() is None:
        raise HTTPException(status_code=404, detail="No such deck")
    return brackets.evaluate(conn, deck_id)


@router.get("/decks/{deck_id}/purchases")
def purchases(
    deck_id: int,
    limit: int = 15,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
) -> dict[str, Any]:
    try:
        return advisor.purchases(conn, deck_id, rates, limit=max(1, min(limit, 40)))
    except LookupError:
        raise HTTPException(status_code=404, detail="No such deck") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


class BuildRequest(BaseModel):
    theme: str = Field(min_length=2, max_length=200)
    format: str = "commander"
    colours: str | None = Field(default=None, max_length=5)
    commander_id: str | None = None
    # Land type -> card id of the printing he wants for art. Types left out are just a count.
    basic_art: dict[str, str] | None = None
    llm_off: bool = False


@router.post("/build")
def build(
    body: BuildRequest,
    conn: sqlite3.Connection = Depends(get_conn),
    rates: Rates = Depends(get_rates),
    _: Identity = Depends(get_user),
) -> dict[str, Any]:
    try:
        return advisor.build(
            conn,
            rates,
            theme=body.theme.strip(),
            format_key=body.format,
            colours=body.colours,
            commander_id=body.commander_id,
            basic_art=body.basic_art or {},
            use_llm=not body.llm_off,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

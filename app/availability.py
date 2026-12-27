"""Live deck usage per card: owned, used, loose, and which decks use it.

Everything here is calculated from ``collection_entries`` and ``deck_cards`` on every read.
Nothing is stored as a tag, because a tag goes stale the moment a deck changes, is archived
or is deleted.

Usage is per ``oracle_id`` (the card), not per printing, matching how ownership already
works elsewhere: any owned printing satisfies a deck slot. Totals are therefore shared by
every printing of a card, and which printing is sleeved is never guessed.

Used = copies across all non-archived decks in the roles that hold real cards (commander,
companion, main, sideboard). Maybeboards are ideas, so they are ignored.
Loose = owned − used, floored at zero.
"""

from __future__ import annotations

import sqlite3
from typing import Any

USED_ROLES: tuple[str, ...] = ("main", "commander", "companion", "sideboard")
AVAILABILITY_FILTERS: tuple[str, ...] = ("any", "loose", "used")

_ROLE_LIST = ", ".join(f"'{role}'" for role in USED_ROLES)

# Correlated subqueries, written against the outer query's ``cards c`` alias so that a
# filter can be dropped straight into a WHERE clause and paging totals stay correct.
OWNED_SQL = (
    "(SELECT COALESCE(SUM(e2.quantity), 0) FROM collection_entries e2 "
    "JOIN cards c2 ON c2.id = e2.card_id WHERE c2.oracle_id = c.oracle_id)"
)
USED_SQL = (
    "(SELECT COALESCE(SUM(dc2.quantity), 0) FROM deck_cards dc2 "
    "JOIN decks d2 ON d2.id = dc2.deck_id "
    "JOIN cards c2 ON c2.id = dc2.card_id "
    f"WHERE d2.archived = 0 AND dc2.role IN ({_ROLE_LIST}) "
    "AND c2.oracle_id = c.oracle_id)"
)


def normalise(availability: str | None) -> str:
    """'' and None mean 'any'; anything else must be a known filter."""
    key = (availability or "any").strip().lower()
    if key not in AVAILABILITY_FILTERS:
        raise ValueError(f"availability must be one of {', '.join(AVAILABILITY_FILTERS)}")
    return key


def filter_clause(availability: str | None) -> str | None:
    """SQL predicate for the availability filter, or None for 'any'."""
    key = normalise(availability)
    if key == "loose":
        return f"{USED_SQL} < {OWNED_SQL}"
    if key == "used":
        return f"{USED_SQL} > 0"
    return None


def usage(
    conn: sqlite3.Connection, oracle_ids: list[str] | tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    """``{oracle_id: {owned, used, loose, used_in}}`` for the ids asked about.

    Every id comes back, even with zeroes, so callers never have to guard for a miss.
    """
    wanted = [oid for oid in dict.fromkeys(oracle_ids) if oid]
    if not wanted:
        return {}
    marks = ",".join("?" * len(wanted))
    out: dict[str, dict[str, Any]] = {
        oid: {"owned": 0, "used": 0, "loose": 0, "used_in": []} for oid in wanted
    }
    for row in conn.execute(
        "SELECT c.oracle_id AS oracle_id, COALESCE(SUM(e.quantity), 0) AS owned "
        "FROM collection_entries e JOIN cards c ON c.id = e.card_id "
        f"WHERE c.oracle_id IN ({marks}) GROUP BY c.oracle_id",
        wanted,
    ):
        out[row["oracle_id"]]["owned"] = int(row["owned"])
    for row in conn.execute(
        "SELECT c.oracle_id AS oracle_id, d.id AS deck_id, d.name AS name, "
        "SUM(dc.quantity) AS quantity FROM deck_cards dc "
        "JOIN cards c ON c.id = dc.card_id JOIN decks d ON d.id = dc.deck_id "
        f"WHERE d.archived = 0 AND dc.role IN ({_ROLE_LIST}) AND c.oracle_id IN ({marks}) "
        "GROUP BY c.oracle_id, d.id ORDER BY d.name COLLATE NOCASE",
        [*wanted],
    ):
        slot = out[row["oracle_id"]]
        slot["used"] += int(row["quantity"])
        slot["used_in"].append(
            {"deck_id": int(row["deck_id"]), "name": row["name"], "quantity": int(row["quantity"])}
        )
    for slot in out.values():
        slot["loose"] = max(0, slot["owned"] - slot["used"])
    return out


def for_oracle(conn: sqlite3.Connection, oracle_id: str | None) -> dict[str, Any]:
    """Usage for a single card (empty shape when it has no oracle id)."""
    if not oracle_id:
        return {"owned": 0, "used": 0, "loose": 0, "used_in": []}
    return usage(conn, [oracle_id])[oracle_id]


def deck_names(slot: dict[str, Any]) -> list[str]:
    """The deck names from a usage slot, in the order decks were matched."""
    return [d["name"] for d in slot.get("used_in") or []]

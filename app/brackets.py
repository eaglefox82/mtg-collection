"""Commander bracket estimate from the Dec 2026 rules. No model involved.

Rules as published by Wizards on 14 Dec 2026:

    Bracket 1 Exhibition   no Game Changers, no mass land denial, no two-card combos, ≤1 extra turn
    Bracket 2 Battlecruiser  same restrictions as 1
    Bracket 3 Clash        up to 3 Game Changers, none from Permanent Fast Mana, no mass land denial,
                           no two-card combos, ≤1 extra turn
    Bracket 4 High-Power   up to 6 Game Changers including up to 3 Permanent Fast Mana, no mass land
                           denial, extra turns and two-card combos allowed
    Bracket 5 Unlimited    no restrictions

Only card-text rules can be checked from a decklist. Intent cannot: a deck that technically fits
Bracket 2 can play like a Bracket 4 deck, and Bracket 1 is defined by a table agreeing the deck is
thematic. So the number here is a floor with its evidence shown, never a verdict.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

_DATA = Path(__file__).with_name("data") / "game_changers.json"

with _DATA.open() as fh:
    _RAW = json.load(fh)

GAME_CHANGERS: dict[str, dict[str, str]] = {
    c["oracle_id"]: {"name": c["name"], "category": c["category"]}
    for c in _RAW["cards"]
    if c.get("oracle_id")
}
GC_BY_NAME: dict[str, dict[str, str]] = {v["name"].lower(): v for v in GAME_CHANGERS.values()}
GC_REFRESHED: str = _RAW.get("_refreshed", "")
GC_SOURCE: str = _RAW.get("_source", "")

BRACKETS = {
    1: "Exhibition",
    2: "Battlecruiser",
    3: "Clash",
    4: "High-Power",
    5: "Unlimited",
}

EXTRA_TURN = re.compile(r"takes? an extra turn|an additional turn after this one", re.I)
MLD_TEXT = re.compile(
    r"destroy all lands|each player sacrifices (a|all|\d+|that many) lands?|"
    r"lands don't untap|lands do not untap|each player's lands",
    re.I,
)
MLD_NAMES = {
    "armageddon",
    "ravages of war",
    "catastrophe",
    "cataclysm",
    "decree of annihilation",
    "jokulhaups",
    "obliterate",
    "apocalypse",
    "devastation",
    "impending disaster",
    "sunder",
    "winter orb",
    "static orb",
    "rising waters",
    "storm cauldron",
    "mana breach",
    "desolation",
    "stasis",
    "wildfire",
    "burning of xinye",
    "global ruin",
    "boom // bust",
}
TUTOR = re.compile(
    r"search your library for (a|an|up to|any|\w+)? ?(card|creature|land|instant|sorcery)", re.I
)

# Two-card combos we can recognise by name. Not exhaustive — the point is to flag the obvious ones
# rather than claim the deck is combo-free.
TWO_CARD_COMBOS: list[tuple[str, str, str]] = [
    ("Thassa's Oracle", "Demonic Consultation", "mill your library, win on an empty one"),
    ("Thassa's Oracle", "Tainted Pact", "mill your library, win on an empty one"),
    ("Exquisite Blood", "Sanguine Bond", "drain loops off any life change"),
    ("Sanguine Bond", "Exquisite Blood", "drain loops off any life change"),
    ("Exquisite Blood", "Vito, Thorn of the Dusk Rose", "drain loops off any life change"),
    ("Mikaeus, the Unhallowed", "Triskelion", "undying counters, infinite damage"),
    ("Kiki-Jiki, Mirror Breaker", "Zealous Conscripts", "infinite hasty tokens"),
    ("Kiki-Jiki, Mirror Breaker", "Deceiver Exarch", "infinite tapped tokens"),
    ("Kiki-Jiki, Mirror Breaker", "Pestermite", "infinite tapped tokens"),
    ("Heliod, Sun-Crowned", "Walking Ballista", "infinite damage"),
    ("Dramatic Reversal", "Isochron Scepter", "infinite mana with 3+ mana rocks"),
    ("Niv-Mizzet, Parun", "Curiosity", "draw your library for damage"),
    ("Niv-Mizzet, the Firemind", "Curiosity", "draw your library for damage"),
    ("Niv-Mizzet, Parun", "Ophidian Eye", "draw your library for damage"),
    ("Godo, Bandit Warlord", "Helm of the Host", "infinite combat steps"),
    ("Painter's Servant", "Grindstone", "mill every library"),
    ("Worldgorger Dragon", "Animate Dead", "infinite mana and ETBs"),
    ("Devoted Druid", "Vizier of Remedies", "infinite green mana"),
    ("Kinnan, Bonder Prodigy", "Basalt Monolith", "infinite colourless mana"),
    ("Basalt Monolith", "Rings of Brighthearth", "infinite colourless mana"),
    ("Selvala, Heart of the Wilds", "Umbral Mantle", "infinite mana and draw"),
]


def _deck_cards(conn: sqlite3.Connection, deck_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.name, c.oracle_id, c.oracle_text, c.type_line, c.cmc, dc.quantity, dc.role "
        "FROM deck_cards dc JOIN cards c ON c.id = dc.card_id "
        "WHERE dc.deck_id = ? AND dc.role IN ('commander','companion','main')",
        (deck_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def evaluate(conn: sqlite3.Connection, deck_id: int) -> dict[str, Any]:
    """Bracket floor for a Commander deck, with the evidence that set it."""
    deck = conn.execute("SELECT * FROM decks WHERE id = ?", (deck_id,)).fetchone()
    format_key = deck["format"] if deck else "commander"
    cards = _deck_cards(conn, deck_id)

    game_changers, fast_mana, extra_turns, mld, tutors = [], [], [], [], []
    names = {c["name"].lower(): c for c in cards}

    for c in cards:
        info = GAME_CHANGERS.get(c["oracle_id"] or "")
        if info is None:
            info = GC_BY_NAME.get(c["name"].lower())
        if info:
            game_changers.append({"name": c["name"], "category": info["category"]})
            if info["category"] == "Permanent Fast Mana":
                fast_mana.append({"name": c["name"]})
        text = c["oracle_text"] or ""
        if EXTRA_TURN.search(text):
            extra_turns.append({"name": c["name"]})
        if MLD_TEXT.search(text) or c["name"].lower() in MLD_NAMES:
            mld.append({"name": c["name"]})
        if TUTOR.search(text):
            tutors.append({"name": c["name"]})

    combos = []
    for a, b, why in TWO_CARD_COMBOS:
        if a.lower() in names and b.lower() in names:
            pair = tuple(sorted((a, b)))
            if pair not in {(x["a"], x["b"]) for x in combos}:
                combos.append({"a": pair[0], "b": pair[1], "why": why})

    floor, evidence = 2, []

    def raise_to(level: int, rule: str, detail: str, cards_in: list[str]) -> None:
        nonlocal floor
        if level > floor:
            floor = level
        evidence.append({"rule": rule, "detail": detail, "cards": cards_in, "sets": level})

    if game_changers:
        raise_to(
            3,
            "Game Changers at all",
            f"{len(game_changers)} Game Changer{'s' if len(game_changers) != 1 else ''} — Bracket 2 allows none",
            [g["name"] for g in game_changers],
        )
    if len(game_changers) > 3:
        raise_to(
            4,
            "More than three Game Changers",
            "Bracket 3 allows up to three",
            [g["name"] for g in game_changers[3:]],
        )
    if len(game_changers) > 6:
        raise_to(
            5,
            "More than six Game Changers",
            "Bracket 4 allows up to six",
            [g["name"] for g in game_changers[6:]],
        )
    if fast_mana:
        raise_to(
            4,
            "Permanent fast mana",
            "Bracket 3 allows none of these; only Bracket 4+ may run them",
            [f["name"] for f in fast_mana],
        )
    if len(fast_mana) > 3:
        raise_to(
            5,
            "More than three fast mana",
            "Bracket 4 allows up to three",
            [f["name"] for f in fast_mana[3:]],
        )
    if combos:
        raise_to(
            4,
            "Two-card combo",
            "Brackets 2 and 3 bar two-card combos you built for",
            [f"{c['a']} + {c['b']}" for c in combos],
        )
    if len(extra_turns) > 1:
        raise_to(
            4,
            "More than one extra-turn card",
            "Intent to take more than one extra turn; Bracket 3 and below want at most one",
            [e["name"] for e in extra_turns],
        )
    if mld:
        raise_to(
            5, "Mass land denial", "Barred in every bracket except 5", [m["name"] for m in mld]
        )

    to_lower: list[str] = []
    if game_changers:
        excess = game_changers[3:]
        if excess:
            to_lower.append(
                "Bracket 3 allows three Game Changers: cut "
                + ", ".join(g["name"] for g in excess)
                + " to get there."
            )
        elif fast_mana:
            to_lower.append(
                "Bracket 3 allows no permanent fast mana: cut "
                + ", ".join(f["name"] for f in fast_mana)
                + " to get there."
            )
        else:
            to_lower.append(
                "Bracket 2 allows no Game Changers: cut "
                + ", ".join(g["name"] for g in game_changers)
                + " to get there."
            )
    if combos:
        to_lower.append(
            "Break "
            + " and ".join(f"{c['a']} + {c['b']}" for c in combos)
            + " to be eligible for Bracket 3, which bars two-card combos."
        )
    if len(extra_turns) > 1:
        to_lower.append(
            "Keep at most one extra-turn card for Brackets 3 and below: drop "
            + ", ".join(e["name"] for e in extra_turns[1:])
            + "."
        )
    if mld:
        to_lower.append(
            "Mass land denial belongs in Bracket 5 only: remove "
            + ", ".join(m["name"] for m in mld)
            + "."
        )

    return {
        "deck_id": deck_id,
        "format": format_key,
        "is_commander": format_key == "commander",
        "bracket": floor,
        "label": BRACKETS[floor],
        "evidence": evidence,
        "game_changers": game_changers,
        "game_changer_count": len(game_changers),
        "fast_mana": fast_mana,
        "extra_turns": extra_turns,
        "mass_land_denial": mld,
        "two_card_combos": combos,
        "tutors": tutors,
        "to_lower": to_lower,
        "list_version": GC_REFRESHED,
        "caveat": (
            "A floor from card text, not a verdict: brackets describe intent and play pattern. "
            "Bracket 1 needs a thematic deck the table agrees on."
        ),
    }

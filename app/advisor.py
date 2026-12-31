"""Deck advice built on the collection.

Three jobs:

* ``upgrades()``   — what to add and what to cut in a deck that exists
* ``build()``      — a decklist from cards Brendan already owns, around a theme
* ``purchases()``  — what to buy to upgrade, priced in AUD

The division of labour is deliberate. Card legality, ownership, colour identity, quantities and
prices come from the database and from ``rules``/``brackets``. The local model is only asked to
rank the candidates this code already vetted and to explain the choice in a sentence; its answer is
matched back against real card names, and anything it invents is discarded (``dropped`` in the
response). If the model is unreachable the deterministic ordering stands on its own and the response
says ``llm.used: false``.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from app import availability, brackets, catalogue, decks, llm, rules, suggest
from app.pricing.fx import Rates

LAND_TARGET = {"commander": 37, "paupercommander": 37}
CURVE_BUCKETS = ("0", "1", "2", "3", "4", "5", "6", "7+")
BUILD_FORMATS = ("standard", "pauper", "commander")

# Share of the non-land slots each job should get. Rough on purpose: a starting skeleton, not a rule.
CATEGORY_TARGETS = {
    "commander": {
        "creatures": 0.46,
        "ramp": 0.10,
        "draw": 0.09,
        "removal": 0.11,
        "wipes": 0.03,
        "counters": 0.03,
        "tutor": 0.02,
        "other": 0.16,
    },
    "default": {
        "creatures": 0.50,
        "ramp": 0.06,
        "draw": 0.10,
        "removal": 0.14,
        "wipes": 0.02,
        "counters": 0.04,
        "tutor": 0.00,
        "other": 0.14,
    },
}


def _bucket(cmc: float | None) -> str:
    value = cmc or 0
    return "7+" if value >= 7 else str(int(value))


def _identity(*values: str | None) -> str:
    joined = "".join(v or "" for v in values)
    return "".join(ch for ch in "WUBRG" if ch in joined.upper())


def summary(conn: sqlite3.Connection, deck_id: int, rates: Rates) -> dict[str, Any]:
    """What is actually in the deck: counts, curve, colour spread and job coverage."""
    deck = decks.get(conn, deck_id, rates, with_validation=False)
    if deck is None:
        raise LookupError("no such deck")
    cards = [c for role in ("commander", "companion", "main") for c in deck["cards"][role]]
    lands = [c for c in cards if "Land" in (c["type_line"] or "")]
    nonlands = [c for c in cards if c not in lands]
    copies = sum(c["quantity"] for c in cards)
    nonland_copies = sum(c["quantity"] for c in nonlands)

    curve = {b: 0 for b in CURVE_BUCKETS}
    categories: dict[str, int] = {}
    colours = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0}
    for card in nonlands:
        curve[_bucket(card.get("cmc"))] += card["quantity"]
        categories[suggest.categorise(card)] = (
            categories.get(suggest.categorise(card), 0) + card["quantity"]
        )
        for letter in card.get("colors") or "":
            if letter in colours:
                colours[letter] += card["quantity"]
    land_copies = sum(c["quantity"] for c in lands)
    avg_cmc = (
        round(sum((c.get("cmc") or 0) * c["quantity"] for c in nonlands) / nonland_copies, 2)
        if nonland_copies
        else 0.0
    )
    return {
        "deck_id": deck_id,
        "name": deck["name"],
        "format": deck["format"],
        "format_name": deck.get("format_name"),
        "description": deck.get("description") or "",
        "copies": copies,
        "nonland_copies": nonland_copies,
        "land_copies": land_copies,
        "avg_cmc": avg_cmc,
        "curve": curve,
        "categories": categories,
        "colours": colours,
        "commander": [c["name"] for c in deck["cards"]["commander"]],
        "commander_id": deck["cards"]["commander"][0]["id"] if deck["cards"]["commander"] else None,
        "colour_identity": _identity(
            deck["cards"]["commander"][0]["color_identity"] if deck["cards"]["commander"] else None,
            *(c["color_identity"] for c in nonlands[:40]),
        )
        if deck["format"] in ("commander", "paupercommander")
        else _identity(*(c["color_identity"] for c in nonlands[:40])),
        "value_aud": deck["value"]["aud"],
    }


def _cut_candidates(cards: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Non-land cards that look most disposable: expensive, unfocused, or over-represented jobs."""
    scored: list[tuple[float, dict[str, Any], list[str]]] = []
    for card in cards:
        if "Land" in (card["type_line"] or ""):
            continue
        category = suggest.categorise(card)
        cmc = card.get("cmc") or 0
        score, why = 0.0, []
        if category == "other":
            score += 3.0
            why.append("no clear job")
        if cmc >= 6:
            score += 2.0 + (cmc - 6)
            why.append(f"{cmc:g} mana")
        elif cmc >= 4:
            score += 1.0
            why.append(f"{cmc:g} mana")
        if not (card.get("oracle_text") or "").strip():
            score += 1.5
            why.append("vanilla")
        rank = card.get("edhrec_rank")
        if rank:
            score += min(3.0, rank / 2000.0)
            why.append(f"EDHREC {rank}")
        scored.append((score, card, why))
    scored.sort(key=lambda s: (-s[0], s[1]["name"]))
    return [
        {
            "card": suggest._trim(card),
            "score": round(score, 2),
            "why": "; ".join(why) or "low impact",
        }
        for score, card, why in scored[:limit]
    ]


def _pair_up(
    adds: list[dict[str, Any]],
    cuts: list[dict[str, Any]],
    info: dict[str, Any],
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Say what each addition displaces, and why.

    A suggestion that only says "add this" is half an answer: a deck is a fixed size, so every add
    costs a cut. Cuts arrive sorted worst-first, so the honest partner for an addition is the
    weakest card overall, or the weakest card in the same job when that job is already full.
    """
    targets = _category_quotas(info["format"], info["nonland_copies"])
    remaining = list(cuts)
    pairs: list[dict[str, Any]] = []
    for add in adds[:limit] if limit else adds:
        category = add.get("category") or suggest.categorise(add["card"])
        same = [c for c in remaining if suggest.categorise(c["card"]) == category]
        full = info["categories"].get(category, 0) >= max(1.0, targets.get(category, 0))
        pick = None
        if full and same:
            pick = same[0]
            why = f"swaps a weaker {category} card for a better one ({pick['why']})"
        elif remaining:
            pick = remaining[0]
            why = f"fills a {category} slot by cutting the deck's weakest card ({pick['why']})"
        if pick is not None:
            remaining.remove(pick)
        pairs.append(
            {
                "add": add["card"],
                "cut": pick["card"] if pick else None,
                "category": category,
                "why": why if pick else "no obvious cut — this deck has room for it",
            }
        )
    return pairs


def _card_line(card: dict[str, Any]) -> str:
    text = re.sub(r"\s+", " ", (card.get("oracle_text") or ""))[:180]
    return f"- {card['name']} ({card.get('mana_cost') or 'no cost'}, {card.get('type_line') or ''}): {text}"


def _match(name: str, pool: list[dict[str, Any]]) -> dict[str, Any] | None:
    target = (name or "").strip().lower()
    for item in pool:
        if item["card"]["name"].lower() == target:
            return item
    return None


def upgrades(
    conn: sqlite3.Connection, deck_id: int, rates: Rates, *, limit: int = 6, use_llm: bool = True
) -> dict[str, Any]:
    """Adds and cuts for an existing deck, from cards already owned."""
    info = summary(conn, deck_id, rates)
    pool = suggest.suggest(
        conn,
        rates,
        commander_id=info["commander_id"],
        color_identity=info["colour_identity"],
        # No theme filter here: the description is prose, and suggest() treats a theme as a hard
        # filter that would silently empty the pool. The description still goes to the prompt.
        theme=None,
        format_key=info["format"],
        exclude_deck_id=deck_id,
        limit=40,
    )
    adds = pool["candidates"]
    deck = decks.get(conn, deck_id, rates, with_validation=False) or {
        "cards": {"commander": [], "companion": [], "main": []}
    }
    all_cards = [c for role in ("commander", "companion", "main") for c in deck["cards"][role]]
    cuts = _cut_candidates(all_cards, 8)

    result: dict[str, Any] = {
        "deck": {
            "id": deck_id,
            "name": info["name"],
            "format": info["format"],
            "format_name": info["format_name"],
        },
        "summary": info,
        "adds": [
            {"card": a["card"], "category": a["category"], "why": a["why"]} for a in adds[:limit]
        ],
        "cuts": [{"card": c["card"], "why": c["why"]} for c in cuts[:limit]],
        "pairs": [],
        "considered": pool["considered"],
        "llm": {"used": False, "model": None, "ms": None, "error": None},
        "dropped": [],
        "note": "Owned cards only, loose copies only. Nothing here changes the deck until you add it.",
    }
    result["pairs"] = _pair_up(
        [{"card": a["card"], "category": a["category"], "why": a["why"]} for a in result["adds"]],
        [{"card": c["card"], "why": c["why"]} for c in cuts],
        info,
        limit=limit,
    )
    if not use_llm:
        return result

    prompt = _upgrade_prompt(info, adds[:14], cuts[:8], limit)
    parsed, meta = llm.ask_json(prompt, system=_SYSTEM, num_predict=900)
    result["llm"] = {
        "used": meta["used"],
        "model": meta["model"],
        "ms": meta["ms"],
        "error": meta["error"],
    }
    if not parsed:
        return result

    picked_adds, dropped = [], []
    for item in parsed.get("adds") or []:
        name = item.get("name") if isinstance(item, dict) else item
        match = _match(str(name or ""), adds)
        if match is None:
            if name:
                dropped.append(str(name))
            continue
        picked_adds.append(
            {
                "card": match["card"],
                "category": match["category"],
                "why": (item.get("why") if isinstance(item, dict) else None) or match["why"],
            }
        )
    cut_pool = [{"card": c["card"], "why": c["why"]} for c in cuts]
    picked_cuts = []
    for item in parsed.get("cuts") or []:
        name = item.get("name") if isinstance(item, dict) else item
        match = _match(str(name or ""), cut_pool)
        if match is None:
            if name:
                dropped.append(str(name))
            continue
        picked_cuts.append(
            {
                "card": match["card"],
                "why": (item.get("why") if isinstance(item, dict) else None) or match["why"],
            }
        )

    # The model is now asked for swaps; older prompt shapes (adds/cuts) still work, silently.
    picked_pairs, seen_cuts = [], set()
    for item in parsed.get("pairs") or []:
        if not isinstance(item, dict):
            continue
        add_match = _match(str(item.get("add") or ""), adds)
        cut_match = _match(str(item.get("cut") or ""), cut_pool)
        if add_match is None:
            if item.get("add"):
                dropped.append(str(item.get("add")))
            continue
        if cut_match is None:
            if item.get("cut"):
                dropped.append(str(item.get("cut")))
            continue
        if cut_match["card"]["id"] in seen_cuts:
            continue  # two additions cannot cost the same card
        seen_cuts.add(cut_match["card"]["id"])
        picked_pairs.append(
            {
                "add": add_match["card"],
                "cut": cut_match["card"],
                "category": add_match["category"],
                "why": str(item.get("why") or "")[:400] or f"replaces {cut_match['card']['name']}",
            }
        )

    if picked_pairs:
        result["pairs"] = picked_pairs
        result["adds"] = [
            {"card": p["add"], "category": p["category"], "why": p["why"]} for p in picked_pairs
        ]
        result["cuts"] = [{"card": p["cut"], "why": p["why"]} for p in picked_pairs]
    else:
        if picked_adds:
            result["adds"] = picked_adds
        if picked_cuts:
            result["cuts"] = picked_cuts
        result["pairs"] = _pair_up(result["adds"], cut_pool, info, limit=limit)
    if parsed.get("summary"):
        result["plan"] = str(parsed["summary"])[:600]
    result["dropped"] = dropped
    return result


_SYSTEM = (
    "You are a Magic: The Gathering deck adviser for a Commander and 60-card player. "
    "You may only recommend cards from the candidate lists given to you, by exact name. "
    "Answer with JSON only."
)


def _upgrade_prompt(
    info: dict[str, Any], adds: list[dict[str, Any]], cuts: list[dict[str, Any]], limit: int
) -> str:
    curve = ", ".join(f"{k}:{v}" for k, v in info["curve"].items() if v)
    jobs = ", ".join(
        f"{k} x{v}" for k, v in sorted(info["categories"].items(), key=lambda x: -x[1])
    )
    about = f" ({info['description']})" if info["description"] else ""
    return f"""A {info["format_name"]} deck called "{info["name"]}"{about}.
Commander: {", ".join(info["commander"]) or "none"}. Colour identity: {info["colour_identity"] or "colourless"}.
{info["nonland_copies"]} non-land cards plus {info["land_copies"]} lands. Average mana value {info["avg_cmc"]}.
Mana curve (non-land): {curve}.
Jobs in the deck: {jobs}.

Candidate cards Brendan already owns, legal in the format and inside the colour identity:
{chr(10).join(_card_line(a["card"]) for a in adds)}

Cards that could be cut:
{chr(10).join("- " + c["card"]["name"] + " (" + (c["card"].get("type_line") or "") + "): " + c["why"] for c in cuts)}

Choose the {max(1, limit)} best additions. For each one, name the single card it replaces from the
cut list, and say why that trade is right — a deck is a fixed size, so every add costs a cut.
Prefer fixing the deck's weakest jobs and its mana curve. Reply as JSON:
{{"pairs": [{{"add": "<exact name from the candidate list>",
            "cut": "<exact name from the cut list>",
            "why": "<one sentence on why this card comes out for that one>"}}],
  "summary": "<two sentences on what this deck wants>"}}"""


def _owned_oracle_ids(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT DISTINCT c.oracle_id FROM collection_entries e JOIN cards c ON c.id = e.card_id "
        "WHERE c.oracle_id IS NOT NULL"
    ).fetchall()
    return {r[0] for r in rows}


def purchases(
    conn: sqlite3.Connection, deck_id: int, rates: Rates, *, limit: int = 15
) -> dict[str, Any]:
    """Cards to buy for a deck: legal, in colour, not owned, cheapest-first among the strongest."""
    info = summary(conn, deck_id, rates)
    fmt = rules.FORMATS.get(info["format"])
    if fmt is None:
        raise ValueError(f"unknown format {info['format']}")
    owned = _owned_oracle_ids(conn)
    deck_oracles = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT c.oracle_id FROM deck_cards dc JOIN cards c ON c.id = dc.card_id "
            "WHERE dc.deck_id = ?",
            (deck_id,),
        ).fetchall()
        if r[0]
    }
    where = [
        "c.paper = 1",
        "json_extract(c.legalities, ?) IN ('legal','restricted')",
        "c.oracle_id NOT IN (SELECT oracle_id FROM suggestion_excludes)",
    ]
    params: list[Any] = [f"$.{info['format']}"]
    identity = (
        info["colour_identity"] if fmt.colour_identity or info["format"] == "commander" else "WUBRG"
    )
    for letter in "WUBRG":
        if letter not in identity:
            where.append(f"instr(c.color_identity, '{letter}') = 0")
    if fmt.rarity_limit:
        where.append("c.rarity = ?")
        params.append(fmt.rarity_limit)
    rows = conn.execute(
        "SELECT c.*, s.name AS set_name FROM cards c JOIN sets s ON s.code = c.set_code "
        f"WHERE {' AND '.join(where)} AND c.is_canonical = 1 ORDER BY c.edhrec_rank IS NULL, c.edhrec_rank LIMIT 400",
        params,
    ).fetchall()

    # Weight towards the deck's weakest jobs so the shopping list is not just "the best cards".
    targets = _category_quotas(info["format"], info["nonland_copies"])
    shortfall = {k: max(0.0, targets.get(k, 0) - info["categories"].get(k, 0)) for k in targets}
    scored: list[tuple[float, dict[str, Any], str]] = []
    for r in rows:
        card = catalogue.card_view(r, rates)
        if card["oracle_id"] in owned or card["oracle_id"] in deck_oracles:
            continue
        category = suggest.categorise(card)
        score = shortfall.get(category, 0) * 2.0
        rank = card.get("edhrec_rank")
        if rank:
            score += max(0.0, 6.0 - rank / 3000.0)
        gc = brackets.GAME_CHANGERS.get(card["oracle_id"] or "")
        if gc:
            score -= 6.0  # buying Game Changers changes the bracket; never a casual "upgrade"
        reason = []
        if category in shortfall and shortfall[category] >= 2:
            reason.append(f"the deck is short on {category}")
        if rank:
            reason.append(f"EDHREC {rank}")
        if gc:
            reason.append(f"Game Changer ({gc['category']}) — raises the bracket")
        scored.append((score, card, "; ".join(reason)))
    scored.sort(key=lambda s: (-s[0], s[1].get("name") or ""))
    picks = scored[:limit]
    total_aud = round(sum((c.get("prices") or {}).get("aud") or 0 for _, c, _ in picks), 2)

    # Buying a card only helps if something comes out for it — same rule as the owned suggestions.
    deck = decks.get(conn, deck_id, rates, with_validation=False) or {
        "cards": {"commander": [], "companion": [], "main": []}
    }
    deck_cards = [c for role in ("commander", "companion", "main") for c in deck["cards"][role]]
    cuts = _cut_candidates(deck_cards, 12)
    pairs = _pair_up(
        [
            {"card": card, "category": suggest.categorise(card), "why": why}
            for _, card, why in picks
        ],
        [{"card": c["card"], "why": c["why"]} for c in cuts],
        info,
        limit=len(picks),
    )

    return {
        "deck": {
            "id": deck_id,
            "name": info["name"],
            "format": info["format"],
            "format_name": info["format_name"],
        },
        "items": [
            {
                "card": suggest._trim(card),
                "category": suggest.categorise(card),
                "why": why or "strong for the format",
                "price_aud": (card.get("prices") or {}).get("aud"),
                "replaces": pair["cut"],
                "replaces_why": pair["why"],
            }
            for (_, card, why), pair in zip(picks, pairs, strict=True)
        ],
        "total_aud": total_aud,
        "searched": len(rows),
        "note": "Unpriced cards show no price; the total only adds what has one.",
    }


def _category_quotas(format_key: str, nonland_copies: int) -> dict[str, float]:
    key = "commander" if format_key in ("commander", "paupercommander") else "default"
    base = CATEGORY_TARGETS[key]
    return {k: v * max(nonland_copies, 1) for k, v in base.items()}


BASIC_TYPES = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}


def resolve_basic(
    conn: sqlite3.Connection, rates: Rates, land_type: str, card_id: str | None = None
) -> dict[str, Any] | None:
    """Pick the printing for a basic land.

    An explicit choice wins. Otherwise it is the printing he owns **the most copies of** — the old
    query grouped by oracle, so it reported the total for every Swamp (46) against whichever
    printing SQLite happened to return, when the real answer was 38 of one and 8 of another.
    """
    if card_id:
        row = conn.execute(
            "SELECT c.*, s.name AS set_name, COALESCE(("
            "SELECT SUM(e.quantity) FROM collection_entries e WHERE e.card_id = c.id), 0) AS owned "
            "FROM cards c JOIN sets s ON s.code = c.set_code WHERE c.id = ?",
            (card_id,),
        ).fetchone()
        if row is not None and row["name"] == land_type:
            view = catalogue.card_view(row, rates)
            view["owned_quantity"] = int(row["owned"])
            return view
    row = conn.execute(
        "SELECT c.*, s.name AS set_name, SUM(e.quantity) AS owned "
        "FROM collection_entries e JOIN cards c ON c.id = e.card_id "
        "JOIN sets s ON s.code = c.set_code WHERE c.name = ? "
        "GROUP BY c.id ORDER BY SUM(e.quantity) DESC, c.released_at DESC LIMIT 1",
        (land_type,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT c.*, s.name AS set_name, 0 AS owned FROM cards c JOIN sets s ON s.code = c.set_code "
            "WHERE c.name = ? AND c.paper = 1 ORDER BY c.released_at DESC LIMIT 1",
            (land_type,),
        ).fetchone()
    if row is None:
        return None
    view = catalogue.card_view(row, rates)
    view["owned_quantity"] = int(row["owned"])
    return view


def basic_usage(conn: sqlite3.Connection, land_type: str) -> dict[str, int]:
    """Owned / used / loose across every printing of one basic type.

    A new deck needs **loose** copies: a Swamp sleeved in a deck is not available to a second one,
    which is why 46 owned can still mean 0 loose.
    """
    oracle_ids = [
        r["oracle_id"]
        for r in conn.execute(
            "SELECT DISTINCT c.oracle_id FROM cards c WHERE c.name = ? AND c.oracle_id IS NOT NULL",
            (land_type,),
        )
    ]
    totals = {"owned": 0, "used": 0, "loose": 0}
    for slot in availability.usage(conn, oracle_ids).values():
        for key in totals:
            totals[key] += int(slot[key])
    return totals


def _pips(cards: list[dict[str, Any]]) -> dict[str, float]:
    """Colour weight of the spells, counted from mana costs — lands follow what the deck casts."""
    weights = {c: 0.0 for c in "WUBRG"}
    for item in cards:
        cost = item["card"].get("mana_cost") or ""
        for letter in re.findall(r"\{([WUBRG])\}", cost):
            weights[letter] += item["quantity"]
    return weights


def _land_plan(
    conn: sqlite3.Connection,
    rates: Rates,
    *,
    slots: int,
    identity: str,
    spells: list[dict[str, Any]],
    art: dict[str, str] | None,
) -> list[dict[str, Any]]:
    """Basic lands as a count per type, with an optional chosen printing for art."""
    colours = [ch for ch in "WUBRG" if ch in identity] or ["C"]
    weights = _pips(spells)
    if colours == ["C"]:
        colours, weights = ["C"], {"C": 1.0}
    weight_total = sum(weights.get(ch, 0.0) for ch in colours)
    if weight_total <= 0:
        # Nothing to go on (no spells, or only colourless ones): split the base evenly.
        base, extra = divmod(slots, len(colours))
        counts = {ch: base + (1 if index < extra else 0) for index, ch in enumerate(colours)}
    else:
        raw = {ch: slots * weights.get(ch, 0.0) / weight_total for ch in colours}
        counts = {ch: int(raw[ch]) for ch in colours}
        # Leftovers follow the largest fractional parts, cycling when there are more than colours.
        order = sorted(colours, key=lambda c: raw[c] - int(raw[c]), reverse=True)
        for index in range(max(0, slots - sum(counts.values()))):
            counts[order[index % len(order)]] += 1

    plan: list[dict[str, Any]] = []
    for ch in colours:
        qty = counts[ch]
        if qty <= 0:
            continue
        land_type = BASIC_TYPES.get(ch, "Wastes")
        chosen = (art or {}).get(land_type) or (art or {}).get(ch)
        printing = resolve_basic(conn, rates, land_type, chosen)
        usage = basic_usage(conn, land_type)
        plan.append(
            {
                "type": land_type,
                "colour": None if ch == "C" else ch,
                "quantity": qty,
                "art": chosen,
                "card": printing,
                "generic": chosen is None,
                "owned": usage["owned"],
                "used": usage["used"],
                # A new deck can only sleeve what is loose; owned-but-sleeved is not available.
                "loose": usage["loose"],
                # Informational, never a blocker: he can buy basics or move them between decks.
                "shortfall": max(0, qty - usage["loose"]),
            }
        )
    return plan


def _deck_names_by_oracle(conn: sqlite3.Connection, oracle_ids: set[str]) -> dict[str, list[str]]:
    """Which active decks are holding each oracle — why a build would call a card borrowed."""
    if not oracle_ids:
        return {}
    marks = ",".join("?" * len(oracle_ids))
    rows = conn.execute(
        f"SELECT DISTINCT c.oracle_id, d.name FROM deck_cards dc JOIN cards c ON c.id = dc.card_id "
        f"JOIN decks d ON d.id = dc.deck_id WHERE d.archived = 0 AND c.oracle_id IN ({marks}) "
        f"ORDER BY d.name",
        list(oracle_ids),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r[0], []).append(r[1])
    return out


def _owned_commanders(conn: sqlite3.Connection, rates: Rates) -> list[dict[str, Any]]:
    """Legendary creatures Brendan owns that can head a Commander deck."""
    rows = conn.execute(
        "SELECT c.*, s.name AS set_name, SUM(e.quantity) AS owned_quantity "
        "FROM collection_entries e CROSS JOIN cards c ON c.id = e.card_id "
        "JOIN sets s ON s.code = c.set_code "
        "WHERE c.type_line LIKE '%Legendary%Creature%' "
        "AND json_extract(c.legalities, '$.commander') IN ('legal','restricted') "
        "AND c.oracle_id NOT IN (SELECT oracle_id FROM suggestion_excludes) "
        "GROUP BY c.oracle_id",
    ).fetchall()
    return [catalogue.card_view(r, rates, owned_quantity=r["owned_quantity"]) for r in rows]


def _pick_commander(
    commanders: list[dict[str, Any]],
    pool: list[dict[str, Any]],
    theme: str | None,
    colour_identity: str,
) -> dict[str, Any] | None:
    """The owned commander that actually covers the most of the theme.

    Picking on EDHREC rank alone produced nonsense — a mono-red commander for a vampire theme,
    with nothing legal to put in the deck. Score instead by how much of the theme fits its colours.
    """
    if not pool:
        return None
    tokens = suggest._tokens(theme) if theme else set()
    best, best_score = None, -1.0
    for candidate in commanders:
        identity = _identity(candidate.get("color_identity"))
        if colour_identity and any(ch not in colour_identity for ch in identity):
            continue
        covered = sum(
            1
            for item in pool
            if item["card"]["oracle_id"] != candidate["oracle_id"]
            and all(ch in identity for ch in _identity(item["card"].get("color_identity")))
        )
        own_tokens = 0
        if tokens:
            own_tokens = len(
                tokens
                & suggest._tokens(
                    f"{candidate['name']} {candidate.get('type_line') or ''} "
                    f"{candidate.get('oracle_text') or ''}"
                )
            )
        score = covered + 3.0 * own_tokens
        if score > best_score:
            best, best_score = candidate, score
    return best


def build(
    conn: sqlite3.Connection,
    rates: Rates,
    *,
    theme: str,
    format_key: str,
    colours: str | None = None,
    commander_id: str | None = None,
    basic_art: dict[str, str] | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """A decklist from cards Brendan owns, around a theme, legal in the chosen format.

    Sleeved cards count: a card in an active deck can be proposed, but it is labelled ``borrowed``
    so the deck never pretends two copies exist. Loose copies are preferred everywhere.
    """
    if format_key not in BUILD_FORMATS:
        raise ValueError(f"build supports {', '.join(BUILD_FORMATS)}")
    fmt = rules.FORMATS[format_key]
    identity = _identity(colours)

    # One pool, every colour: the commander is chosen from what the theme can actually support.
    pool = suggest.suggest(
        conn,
        rates,
        color_identity="WUBRG",
        theme=theme or None,
        format_key=format_key,
        include_used=True,
        limit=400,
    )["candidates"]
    if not pool:
        raise ValueError(f'nothing you own matches "{theme}" and is legal in {fmt.name}')

    commander = None
    if format_key == "commander":
        if commander_id:
            commander = catalogue.get_card(conn, commander_id)
            if commander is None:
                raise ValueError("no such commander")
        else:
            commanders = _owned_commanders(conn, rates)
            commander = _pick_commander(commanders, pool, theme, identity)
            if commander is None:
                raise ValueError(
                    "no commander you own covers that theme — name one, or widen the colours"
                )
        identity = _identity(commander.get("color_identity"))

    pool = [
        item
        for item in pool
        # An empty identity means "no colour choice made" (60-card formats), not "colourless only".
        if (
            not identity
            or all(ch in identity for ch in _identity(item["card"].get("color_identity")))
        )
        and item["card"]["oracle_id"] != (commander or {}).get("oracle_id")
    ]

    need = 100 if format_key == "commander" else fmt.min_main
    land_target = LAND_TARGET.get(format_key, 24)
    nonland_need = need - land_target - (1 if commander else 0)

    lands = [p for p in pool if "Land" in (p["card"].get("type_line") or "")]
    spells = [p for p in pool if "Land" not in (p["card"].get("type_line") or "")]
    # Loose copies first at equal score, so a build prefers cards that are not doing other work.
    spells.sort(key=lambda p: (0 if (p["card"].get("loose_quantity") or 0) > 0 else 1, -p["score"]))
    lands.sort(key=lambda p: (0 if (p["card"].get("loose_quantity") or 0) > 0 else 1, -p["score"]))

    quotas = _category_quotas(format_key, nonland_need)
    taken: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    seen: set[str] = set()
    max_copies = fmt.max_copies

    def take(item: dict[str, Any], quantity: int) -> None:
        card = item["card"]
        borrowed = (card.get("loose_quantity") or 0) == 0
        taken.append(
            {
                "card": card,
                "quantity": quantity,
                "category": item["category"],
                "why": item["why"],
                "borrowed": borrowed,
            }
        )
        counts[item["category"]] = counts.get(item["category"], 0) + quantity
        seen.add(card["oracle_id"])

    for category, quota in sorted(quotas.items(), key=lambda kv: -kv[1]):
        for item in spells:
            if counts.get(category, 0) >= quota or sum(counts.values()) >= nonland_need:
                break
            if item["category"] != category or item["card"]["oracle_id"] in seen:
                continue
            room = int(quota - counts.get(category, 0))
            copies = (
                1 if fmt.singleton else min(max_copies, item["card"].get("owned_quantity") or 1)
            )
            take(item, max(1, min(copies, room)))

    for item in spells:
        if sum(counts.values()) >= nonland_need:
            break
        if item["card"]["oracle_id"] in seen:
            continue
        copies = 1 if fmt.singleton else min(max_copies, item["card"].get("owned_quantity") or 1)
        take(item, max(1, min(copies, nonland_need - sum(counts.values()))))

    # Non-basic lands he owns (duals, utility) are taken as themselves; the rest of the mana base
    # is planned by basic type, so it can be counted generically or pinned to a set for art.
    nonbasics = [p for p in lands if "Basic Land" not in (p["card"].get("type_line") or "")]
    basic_slots = land_target
    nonbasic_cap = max(0, int(land_target * 0.30))
    land_taken = 0
    for item in nonbasics:
        if land_taken >= nonbasic_cap:
            break
        if item["card"]["oracle_id"] in seen:
            continue
        take(item, 1)
        land_taken += 1
    basic_slots = land_target - land_taken
    land_identity = identity or _identity(*[t["card"].get("colors") for t in taken])
    if not land_identity:
        land_identity = _identity(*[t["card"].get("color_identity") for t in taken])
    if not identity:
        identity = land_identity  # 60-card builds: report what the mana base actually covers
    land_plan = _land_plan(
        conn,
        rates,
        slots=basic_slots,
        identity=land_identity,
        spells=[t for t in taken if "Land" not in (t["card"].get("type_line") or "")],
        art=basic_art,
    )
    land_taken += sum(entry["quantity"] for entry in land_plan)

    basic_copies = sum(entry["quantity"] for entry in land_plan)
    total = sum(t["quantity"] for t in taken) + basic_copies + (1 if commander else 0)
    borrowed = [t for t in taken if t["borrowed"]]
    by_oracle = _deck_names_by_oracle(conn, {t["card"]["oracle_id"] for t in borrowed})
    result: dict[str, Any] = {
        "theme": theme,
        "format": format_key,
        "format_name": fmt.name,
        "colour_identity": identity,
        "commander": commander,
        "deck": taken,
        "lands": land_plan,
        "counts": {
            "total": total,
            "nonland": sum(counts.values()),
            "lands": land_taken,
            "jobs": counts,
            "borrowed": sum(t["quantity"] for t in borrowed),
        },
        "borrowed": [
            {
                "name": t["card"]["name"],
                "quantity": t["quantity"],
                "in_decks": by_oracle.get(t["card"]["oracle_id"], []),
            }
            for t in borrowed
        ],
        "need": {"total": need, "nonland": nonland_need, "lands": land_target},
        "shortfall": {
            "nonland": max(0, nonland_need - sum(counts.values())),
            "lands": max(0, land_target - land_taken),
            "basics": sum(entry["shortfall"] for entry in land_plan),
        },
        "complete": total == need and sum(counts.values()) >= nonland_need,
        "pool": {"considered": len(pool), "spells": len(spells), "lands": len(lands)},
        "llm": {"used": False, "model": None, "ms": None, "error": None},
        "note": (
            'Built from cards you own. "borrowed" means the copy is sleeved in another deck, so '
            "building this would mean moving it. Basic lands are reported as a count, not added."
        ),
    }
    if not use_llm:
        return result

    prompt = f"""Theme: {theme}. Format: {fmt.name}. Colour identity: {identity or "colourless"}.
Commander: {commander["name"] if commander else "none"}.
The build: {", ".join(f"{t['quantity']}x {t['card']['name']}" for t in taken[:60])}.
Jobs: {", ".join(f"{k} {v}" for k, v in counts.items())}. Lands so far: {land_taken}.

Give the deck a name and a two-sentence plan. Reply as JSON:
{{"name": "<deck name, max 5 words>", "plan": "<two sentences>"}}"""
    parsed, meta = llm.ask_json(prompt, system=_SYSTEM, num_predict=300)
    result["llm"] = {
        "used": meta["used"],
        "model": meta["model"],
        "ms": meta["ms"],
        "error": meta["error"],
    }
    if parsed and parsed.get("name"):
        result["suggested_name"] = str(parsed["name"])[:60]
        result["suggested_plan"] = str(parsed.get("plan") or "")[:400]
    return result

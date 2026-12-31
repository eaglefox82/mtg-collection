"""MCP server: the collection and deck tools, served at /mcp over Streamable HTTP.

Authentication sits in front of the transport as ASGI middleware. A request passes with
a verified Cloudflare Access JWT (a signed-in person or a service token) or with the
app-issued bearer token; see ARCHITECTURE.md section 10 for why both exist.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import catalogue, collection, db, decks, rules, suggest
from app.auth import ACCESS_COOKIE, ACCESS_HEADER, AccessError, AccessVerifier, Identity
from app.availability import AVAILABILITY_FILTERS
from app.availability import for_oracle as availability_for_oracle
from app.availability import usage as availability_usage
from app.config import Settings
from app.importers import csv as csv_import
from app.pricing import fx
from app.pricing.fx import Rates
from app.pricing.snapshots import card_price_history

log = logging.getLogger(__name__)

INSTRUCTIONS = """This server exposes one person's paper Magic: The Gathering collection.

- search_collection and collection_summary cover cards they own; search_cards covers every
  Magic card in the local Scryfall catalogue and marks how many copies are owned.
- Prices are Scryfall's daily values: USD (TCGplayer), EUR (Cardmarket) and an AUD
  conversion at the stored exchange rate. They refresh once a day.
- Decks are saved in the same database and appear in the web app immediately. Ownership
  matches on the card, not the printing: any owned printing satisfies a deck slot.
- Changing the collection: import_collection (a CSV, preview by default), add_owned_cards
  (one or many copies), update_owned_copy (printing, quantity, finish, condition, language,
  location, notes, tags) and set_suggestion_exclusion. location is '' or folder/binder/box/trade.
- used_quantity, loose_quantity and used_in (the decks using it) are live per card. Used
  counts copies in all non-archived decks in commander, companion, main and sideboard;
  maybeboards do not count. availability filters search_collection to loose or used cards,
  and suggestions only offer loose copies unless include_used is set.
- validate_deck is rule-based (deck size, copy limits, commander and colour identity,
  format legality from Scryfall). Check rulings yourself for unusual cards.
- suggest_from_collection is a heuristic ranking (colour identity, EDHREC rank, theme
  words, role classification), not a judgement of card quality.
- deck_conflicts lists cards that more decks need than copies owned; decks are lists,
  not reservations, so this is a warning rather than a block.
Tools cost nothing to call; there is no external API behind them.
"""

READ = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)


# --- auth --------------------------------------------------------------------------------------


class MCPAuthError(Exception):
    pass


def _bearer_ok(headers: Mapping[str, str], settings: Settings) -> bool:
    if not settings.mcp_bearer_token:
        return False
    auth = headers.get("authorization") or ""
    if not auth.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(auth[7:].strip(), settings.mcp_bearer_token)


def resolve_mcp_identity(
    headers: Mapping[str, str], settings: Settings, verifier: AccessVerifier
) -> Identity:
    """Who may use the MCP endpoint. Raises MCPAuthError otherwise."""
    if _bearer_ok(headers, settings):
        return Identity(email=None, common_name="mcp-bearer", via="bearer")
    token = headers.get(ACCESS_HEADER.lower()) or headers.get(ACCESS_HEADER)
    if not token:
        for part in (headers.get("cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == ACCESS_COOKIE and value:
                token = value
    if token and verifier.enabled:
        try:
            return verifier.verify(token)
        except AccessError as exc:
            raise MCPAuthError(str(exc)) from exc
    if settings.dev_mode:
        return Identity(email=settings.dev_user_email, via="dev")
    raise MCPAuthError("Not authenticated: send a Cloudflare Access token or the MCP bearer token")


class MCPAuthMiddleware:
    """Rejects unauthenticated requests before they reach the MCP transport."""

    def __init__(self, app: ASGIApp, settings: Settings, verifier: AccessVerifier) -> None:
        self.app = app
        self.settings = settings
        self.verifier = verifier

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        try:
            identity = resolve_mcp_identity(headers, self.settings, self.verifier)
        except MCPAuthError as exc:
            response = JSONResponse({"error": "unauthorized", "detail": str(exc)}, status_code=401)
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})["mcp_identity"] = identity
        await self.app(scope, receive, send)


# --- helpers -----------------------------------------------------------------------------------


def mcp_card(view: dict[str, Any]) -> dict[str, Any]:
    """The trimmed card shape every tool returns."""
    legal = sorted(
        k for k, v in (view.get("legalities") or {}).items() if v in ("legal", "restricted")
    )
    return {
        "id": view["id"],
        "oracle_id": view.get("oracle_id"),
        "name": view["name"],
        "set_code": view["set_code"],
        "set_name": view.get("set_name"),
        "collector_number": view["collector_number"],
        "rarity": view.get("rarity"),
        "type_line": view.get("type_line"),
        "mana_cost": view.get("mana_cost"),
        "cmc": view.get("cmc"),
        "colors": view.get("colors"),
        "color_identity": view.get("color_identity"),
        "oracle_text": view.get("oracle_text"),
        "keywords": view.get("keywords"),
        "power": view.get("power"),
        "toughness": view.get("toughness"),
        "loyalty": view.get("loyalty"),
        "legal_in": legal,
        "prices": {
            "usd": view["prices"].get("usd"),
            "usd_foil": view["prices"].get("usd_foil"),
            "aud": view["prices"].get("aud"),
            "aud_foil": view["prices"].get("aud_foil"),
        },
        "edhrec_rank": view.get("edhrec_rank"),
        "owned_quantity": view.get("owned_quantity", 0),
        "image": view.get("image_normal"),
        "scryfall_uri": view.get("scryfall_uri"),
    }


def _deck_out(conn: sqlite3.Connection, deck_id: int, rates: Rates) -> dict[str, Any]:
    deck = decks.get(conn, deck_id, rates)
    if deck is None:
        raise ToolError(f"No deck with id {deck_id}")
    cards = {
        role: [{**mcp_card(c), "quantity": c["quantity"], "role": role} for c in items]
        for role, items in deck["cards"].items()
        if items
    }
    return {
        "id": deck["id"],
        "name": deck["name"],
        "format": deck["format"],
        "format_name": deck["format_name"],
        "description": deck["description"],
        "archived": deck["archived"],
        "updated_at": deck["updated_at"],
        "counts": deck["counts"],
        "total": deck["total"],
        "value": deck["value"],
        "cards": cards,
        "validation": deck["validation"],
    }


def _resolve_card(
    conn: sqlite3.Connection, ref: str, index: catalogue.NameIndex, prefer_owned: bool = True
) -> sqlite3.Row:
    """A card id, or a name (fuzzy), to a printing row."""
    row = catalogue.get_card(conn, ref) if len(ref) == 36 and ref.count("-") == 4 else None
    if row is None:
        row = decks.resolve_name(conn, ref, index, prefer_owned=prefer_owned)
    if row is None:
        raise ToolError(f"Could not find a card matching {ref!r}")
    return row


# --- server ------------------------------------------------------------------------------------


def build_mcp_server(
    settings: Settings, name_index: catalogue.NameIndex | None = None, version: str = ""
) -> MCPServer:
    index = name_index or catalogue.NameIndex()
    server = MCPServer("mtg-collection", instructions=INSTRUCTIONS, version=version)

    def connect() -> sqlite3.Connection:
        return db.connect(settings.db_path)

    async def run(fn: Callable[[sqlite3.Connection, Rates], Any]) -> Any:
        def work() -> Any:
            conn = connect()
            try:
                return fn(conn, fx.current_rates(conn, settings))
            finally:
                conn.close()

        return await asyncio.to_thread(work)

    def _page(limit: int, offset: int) -> tuple[int, int]:
        limit = max(1, min(int(limit), 200))
        return limit, max(0, int(offset)) // limit + 1

    @server.tool(annotations=READ)
    async def search_collection(
        query: str | None = None,
        colors: str | None = None,
        color_identity: str | None = None,
        type: str | None = None,  # noqa: A002 - tool parameter name
        set: str | None = None,  # noqa: A002
        rarity: str | None = None,
        format: str | None = None,  # noqa: A002
        tag: str | None = None,
        min_cmc: float | None = None,
        max_cmc: float | None = None,
        availability: str | None = None,
        location: str | None = None,
        sort: str = "name",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search the cards you own. Returns one row per owned printing, finish and condition.

        query matches name, type line and rules text. colors is an exact colour set (e.g. "UG");
        color_identity keeps cards whose identity fits within those colours (for a commander
        deck). format keeps cards legal in that format (commander, modern, pauper...). sort is
        one of name, value, price, edhrec, added, released, cmc — price ranks by the per-copy
        AUD price, value by quantity times that price. offset is rounded down to a multiple of
        limit. availability is any (default), loose (owned copies not in an active deck) or
        used (copies in an active deck); a card with both matches both. location filters by
        where the copy is filed: folder, binder, box, trade, or "none" for unrecorded.
        used_quantity, loose_quantity and used_in (deck names) are per card, shared by every
        printing.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            per_page, page = _page(limit, offset)
            if availability and availability not in AVAILABILITY_FILTERS:
                raise ToolError(f"availability must be one of {', '.join(AVAILABILITY_FILTERS)}")
            rows, total = collection.list_entries(
                conn,
                q=query,
                colors=colors,
                identity=color_identity,
                type_line=type,
                set_code=set,
                rarity=rarity,
                legal_in=format,
                tag=tag,
                availability=availability,
                location=location,
                cmc_min=min_cmc,
                cmc_max=max_cmc,
                sort=sort,
                page=page,
                per_page=per_page,
            )
            usage = availability_usage(conn, [r["oracle_id"] for r in rows])
            items = []
            for r in rows:
                e = collection.entry_view(r, rates, usage.get(r["oracle_id"]))
                items.append(
                    {
                        **mcp_card({**e["card"], "owned_quantity": None}),
                        "owned_quantity": e["quantity"],
                        "used_quantity": e["used_quantity"],
                        "loose_quantity": e["loose_quantity"],
                        "used_in": e["used_in"],
                        "finish": e["finish"],
                        "condition": e["condition"],
                        "language": e["language"],
                        "tags": e["tags"],
                        "location": e["location"],
                        "value_aud": e["value"]["aud"],
                        "value_usd": e["value"]["usd"],
                    }
                )
            return {"total": total, "items": items}

        return await run(go)

    @server.tool(annotations=READ)
    async def search_cards(
        query: str | None = None,
        colors: str | None = None,
        color_identity: str | None = None,
        type: str | None = None,  # noqa: A002
        set: str | None = None,  # noqa: A002
        rarity: str | None = None,
        format: str | None = None,  # noqa: A002
        min_cmc: float | None = None,
        max_cmc: float | None = None,
        owned_only: bool = False,
        unique: str = "cards",
        sort: str = "name",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search every Magic card in the catalogue (paper printings). owned_quantity says how
        many copies of that card, in any printing, are owned. unique is "cards" (one row per
        card) or "prints" (every printing). Filters and sort as in search_collection; sort
        also accepts usd.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            per_page, page = _page(limit, offset)
            rows, total = catalogue.search(
                conn,
                q=query,
                colors=colors,
                identity=color_identity,
                type_line=type,
                set_code=set,
                rarity=rarity,
                cmc_min=min_cmc,
                cmc_max=max_cmc,
                legal_in=format,
                owned=owned_only,
                unique=unique,
                sort=sort,
                page=page,
                per_page=per_page,
            )
            return {
                "total": total,
                "items": [mcp_card(catalogue.card_view(r, rates)) for r in rows],
            }

        return await run(go)

    @server.tool(annotations=WRITE)
    async def import_collection(
        csv_text: str, dry_run: bool = True, location: str = "", location_detail: str | None = None
    ) -> dict[str, Any]:
        """Load a CSV of owned cards (ManaBox, Moxfield, Deckbox, Archidekt, TCGplayer,
        Dragon Shield, MTGGoldfish or generic). Returns the preview: rows, how many resolved,
        problems, sample rows. dry_run is true by default — nothing is written until it is
        false, so show Brendan the preview and let him decide. location (folder/binder/box/trade)
        and location_detail (free text such as "Red folder, page 1") file the whole batch at once.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            try:
                fmt, rows = csv_import.parse(csv_text, "auto")
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            csv_import.resolve(conn, rows, index)
            out = csv_import.preview(rows, fmt)
            problems = [r for r in rows if r.problem]
            out["problems"] = len(problems)
            if problems:
                out["problem_rows"] = [
                    {
                        "line": r.line,
                        "name": r.name,
                        "set": r.set_code,
                        "number": r.number,
                        "problem": r.problem,
                    }
                    for r in problems[:20]
                ]
            if dry_run:
                out["dry_run"] = True
            elif problems:
                raise ToolError(
                    f"{len(problems)} row(s) could not be resolved; nothing was imported. "
                    "Fix them or drop them, then call again."
                )
            else:
                out["applied"] = csv_import.apply(
                    conn,
                    rows,
                    fmt,
                    added_by="mcp",
                    location=location,
                    location_detail=location_detail,
                )
                out["dry_run"] = False
            return out

        return await run(go)

    @server.tool(annotations=WRITE)
    async def add_owned_cards(cards: list[dict[str, Any]]) -> dict[str, Any]:
        """Add owned copies to the collection. Each item: {card, quantity, finish, condition,
        language, location, tags, notes}. `card` is a card id, or a name, or set_code plus
        collector_number; a name resolves to the printing already owned when there is one.
        finish is nonfoil/foil/etched, condition NM/LP/MP/HP/DMG, location is '' or
        folder/binder/box/trade. Quantities merge into an existing row with the same card,
        finish, condition and language. Returns what was added.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            added, failed = [], []
            for item in cards:
                ref = str(item.get("card") or item.get("card_id") or item.get("name") or "").strip()
                set_code = (item.get("set_code") or "").strip().lower() or None
                number = (item.get("collector_number") or item.get("number") or "").strip() or None
                try:
                    if set_code and number:
                        row = catalogue.by_set_and_number(conn, set_code, str(number))
                        if row is None:
                            raise ToolError(f"No printing {set_code} {number}")
                    elif ref:
                        row = _resolve_card(conn, ref, index, prefer_owned=True)
                    else:
                        raise ToolError("each item needs card, or set_code and collector_number")
                    entry = collection.add(
                        conn,
                        card_id=row["id"],
                        finish=item.get("finish") or "nonfoil",
                        condition=item.get("condition") or "NM",
                        language=item.get("language"),
                        quantity=int(item.get("quantity") or 1),
                        notes=item.get("notes"),
                        tags=item.get("tags") or None,
                        source="mcp",
                        location=item.get("location") or "",
                        location_detail=item.get("location_detail"),
                    )
                except (ToolError, collection.CollectionError) as exc:
                    failed.append({"item": item, "error": str(exc)})
                    continue
                usage = availability_usage(conn, [entry["oracle_id"]])
                added.append(collection.entry_view(entry, rates, usage.get(entry["oracle_id"])))
            return {"added": added, "failed": failed}

        return await run(go)

    @server.tool(annotations=WRITE)
    async def update_owned_copy(
        entry_id: int,
        set_code: str | None = None,
        collector_number: str | None = None,
        quantity: int | None = None,
        finish: str | None = None,
        condition: str | None = None,
        language: str | None = None,
        location: str | None = None,
        location_detail: str | None = None,
        notes: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Edit one owned row: which printing, quantity, finish, condition, language, location
        ('' clears it, or folder/binder/box/trade), location_detail (free text, e.g. "Red
        folder, page 1"), notes and tags. Only the arguments you pass change, except tags,
        which replace the whole set when given.

        quantity means two things: alongside set_code/collector_number it is how many copies
        move to the new printing (so one copy can be re-homed and the rest left where they
        are); on its own it sets the row's quantity. Find entry_id with search_collection.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            target_id = entry_id  # closure-local: never rebind the parameter inside go()
            move_qty = quantity if (set_code and collector_number) else None
            if collection.get_entry(conn, target_id) is None:
                raise ToolError(f"No collection entry {target_id}")
            if set_code or collector_number:
                if not (set_code and collector_number):
                    raise ToolError("give both set_code and collector_number to change printing")
                target = catalogue.by_set_and_number(conn, set_code.lower(), collector_number)
                if target is None:
                    raise ToolError(f"No printing {set_code} {collector_number}")
                try:
                    row = collection.change_printing(
                        conn, target_id, target["id"], quantity=move_qty
                    )
                except collection.CollectionError as exc:
                    raise ToolError(str(exc)) from exc
                target_id = int(row["id"]) if row else target_id
            try:
                row = collection.update(
                    conn,
                    target_id,
                    # quantity is spent on the move when a printing was given
                    quantity=None if move_qty is not None else quantity,
                    finish=finish,
                    condition=condition,
                    language=language,
                    location=location,
                    location_detail=location_detail,
                    notes=notes,
                    tags=tags,
                )
            except collection.CollectionError as exc:
                raise ToolError(str(exc)) from exc
            if row is None:
                return {"deleted": True, "entry_id": target_id}
            usage = availability_usage(conn, [row["oracle_id"]])
            return collection.entry_view(row, rates, usage.get(row["oracle_id"]))

        return await run(go)

    @server.tool(annotations=WRITE)
    async def change_entry_printing(
        entry_id: int, set_code: str, collector_number: str, quantity: int | None = None
    ) -> dict[str, Any]:
        """Point copies at a different printing of the same card — how a wrong printing gets
        corrected. quantity moves only that many copies and leaves the rest on the old printing,
        so one copy can change without disturbing copies used elsewhere; omit it to move the
        whole row. Use search_collection to find the entry id.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            target = catalogue.by_set_and_number(conn, set_code.lower(), collector_number)
            if target is None:
                raise ToolError(f"No printing {set_code} {collector_number}")
            try:
                row = collection.change_printing(conn, entry_id, target["id"], quantity=quantity)
            except collection.CollectionError as exc:
                raise ToolError(str(exc)) from exc
            if row is None:
                raise ToolError(f"No collection entry {entry_id}")
            usage = availability_usage(conn, [row["oracle_id"]])
            return collection.entry_view(row, rates, usage.get(row["oracle_id"]))

        return await run(go)

    @server.tool(annotations=WRITE)
    async def set_suggestion_exclusion(
        exclude: bool = True, oracle_id: str | None = None, name: str | None = None
    ) -> dict[str, Any]:
        """Stop (or allow again) a card being offered by suggest_from_collection. Give an
        oracle_id or a card name.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            oid = oracle_id
            if oid is None:
                if not name:
                    raise ToolError("Give an oracle_id or a name")
                row = catalogue.fuzzy_name(conn, index, name)
                if row is None or not row["oracle_id"]:
                    raise ToolError(f"No card matching {name!r}")
                oid = row["oracle_id"]
            if exclude:
                conn.execute(
                    "INSERT INTO suggestion_excludes (oracle_id, created_at, note) VALUES (?, ?, ?) "
                    "ON CONFLICT(oracle_id) DO NOTHING",
                    (oid, db.now_iso(), "set by MCP"),
                )
            else:
                conn.execute("DELETE FROM suggestion_excludes WHERE oracle_id = ?", (oid,))
            conn.commit()
            return {"oracle_id": oid, "excluded": exclude}

        return await run(go)

    @server.tool(annotations=READ)
    async def get_card(
        card_id: str | None = None,
        name: str | None = None,
        set_code: str | None = None,
        collector_number: str | None = None,
    ) -> dict[str, Any]:
        """One card in full: rules text, every owned printing with finish and condition, and
        30 days of price history. Give a card_id, a name (misspellings tolerated), or set_code
        plus collector_number. availability gives owned, used, loose and used_in for the card
        (per card, shared by every printing).
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            row = None
            if card_id:
                row = catalogue.get_card(conn, card_id)
            elif set_code and collector_number:
                row = catalogue.by_set_and_number(conn, set_code, collector_number)
            elif name:
                row = catalogue.fuzzy_name(conn, index, name, set_code)
            else:
                raise ToolError("Give card_id, name, or set_code and collector_number")
            if row is None:
                raise ToolError("No such card")
            view = catalogue.card_view(row, rates)
            out = mcp_card(view)
            out["printings_owned"] = (
                collection.owned_printings(conn, row["oracle_id"]) if row["oracle_id"] else []
            )
            out["price_history_30d"] = [
                {
                    "day": p["day"],
                    "aud": p.get("aud"),
                    "usd": p["usd"],
                    "usd_foil": p["usd_foil"],
                    "aud_foil": p.get("aud_foil"),
                }
                for p in card_price_history(conn, row["id"], 30, rates)
            ]
            out["printings_count"] = conn.execute(
                "SELECT COUNT(*) FROM cards WHERE oracle_id = ? AND paper = 1", (row["oracle_id"],)
            ).fetchone()[0]
            out["availability"] = availability_for_oracle(conn, row["oracle_id"])
            out["excluded_from_suggestions"] = (
                conn.execute(
                    "SELECT 1 FROM suggestion_excludes WHERE oracle_id = ?", (row["oracle_id"],)
                ).fetchone()
                is not None
            )
            return out

        return await run(go)

    @server.tool(annotations=READ)
    async def collection_summary(group_by: list[str] | None = None) -> dict[str, Any]:
        """Totals (cards, copies, value in USD, EUR and AUD with the rate used) and breakdowns.
        group_by may list any of color_identity, type, set, rarity, finish, condition, language;
        all of them by default. Includes the 20 most valuable rows.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            s = collection.summary(conn, rates, group_by)
            s["top_cards"] = [
                {
                    "name": t["card"]["name"],
                    "set_code": t["card"]["set_code"],
                    "finish": t["finish"],
                    "quantity": t["quantity"],
                    "value_aud": t["value"]["aud"],
                    "value_usd": t["value"]["usd"],
                }
                for t in s["top_cards"]
            ]
            return s

        return await run(go)

    @server.tool(annotations=READ)
    async def list_decks(include_archived: bool = False) -> dict[str, Any]:
        """Every saved deck with its format, card count, share of cards owned and value (USD
        and AUD, non-foil, for the printings in the deck)."""

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            return {"items": decks.list_all(conn, rates, include_archived=include_archived)}

        return await run(go)

    @server.tool(annotations=READ)
    async def get_deck(deck_id: int) -> dict[str, Any]:
        """A deck with its cards grouped by role (commander, companion, main, sideboard,
        maybeboard), owned quantities, totals and the current validation report."""
        return await run(lambda conn, rates: _deck_out(conn, deck_id, rates))

    @server.tool(annotations=WRITE)
    async def create_deck(
        name: str,
        format: str,
        description: str | None = None,  # noqa: A002
        commander: str | None = None,
        cards: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a deck. format is a Scryfall format key (commander, modern, standard, pioneer,
        legacy, vintage, pauper, paupercommander, brawl, standardbrawl, oathbreaker, duel).
        commander is a card id or name. cards is a list of {card, quantity, role} where card is
        an id or name and role defaults to main. Owned printings are preferred when a name is
        given. Returns the deck as get_deck does, plus any names that could not be resolved.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            try:
                deck_id = decks.create(
                    conn, name=name, format_key=format, description=description, created_by="mcp"
                )
            except decks.DeckError as exc:
                raise ToolError(str(exc)) from exc
            unresolved = _add(
                conn,
                deck_id,
                ([{"card": commander, "quantity": 1, "role": "commander"}] if commander else [])
                + (cards or []),
            )
            out = _deck_out(conn, deck_id, rates)
            out["unresolved"] = unresolved
            return out

        return await run(go)

    def _add(
        conn: sqlite3.Connection,
        deck_id: int,
        items: list[dict[str, Any]],
        prefer_owned: bool = True,
    ) -> list[str]:
        unresolved: list[str] = []
        resolved: list[dict[str, Any]] = []
        for item in items:
            ref = str(item.get("card") or item.get("card_id") or item.get("name") or "").strip()
            if not ref:
                continue
            try:
                row = _resolve_card(conn, ref, index, prefer_owned)
            except ToolError:
                unresolved.append(ref)
                continue
            resolved.append(
                {
                    "card_id": row["id"],
                    "quantity": int(item.get("quantity", 1)),
                    "role": item.get("role") or "main",
                }
            )
        if resolved:
            try:
                decks.set_cards(conn, deck_id, resolved, mode="add")
            except decks.DeckError as exc:
                raise ToolError(str(exc)) from exc
        return unresolved

    @server.tool(annotations=WRITE)
    async def update_deck(
        deck_id: int,
        name: str | None = None,
        format: str | None = None,  # noqa: A002
        description: str | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        """Rename a deck, change its format or description, or archive it."""

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            try:
                ok = decks.update(
                    conn,
                    deck_id,
                    name=name,
                    format_key=format,
                    description=description,
                    archived=archived,
                )
            except decks.DeckError as exc:
                raise ToolError(str(exc)) from exc
            if not ok:
                raise ToolError(f"No deck with id {deck_id}")
            return _deck_out(conn, deck_id, rates)

        return await run(go)

    @server.tool(annotations=WRITE)
    async def add_cards_to_deck(
        deck_id: int, cards: list[dict[str, Any]], prefer_owned: bool = True
    ) -> dict[str, Any]:
        """Add cards: a list of {card, quantity, role}. card is a card id or a name; quantity
        defaults to 1; role is main (default), commander, companion, sideboard or maybeboard.
        Quantities add to what is already there. Returns the deck plus unresolved names.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            if not decks.exists(conn, deck_id):
                raise ToolError(f"No deck with id {deck_id}")
            unresolved = _add(conn, deck_id, cards, prefer_owned)
            out = _deck_out(conn, deck_id, rates)
            out["unresolved"] = unresolved
            return out

        return await run(go)

    @server.tool(annotations=WRITE)
    async def remove_cards_from_deck(deck_id: int, cards: list[dict[str, Any]]) -> dict[str, Any]:
        """Remove cards: a list of {card, quantity, role}. Without quantity every copy goes;
        without role the card is removed from every role."""

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            if not decks.exists(conn, deck_id):
                raise ToolError(f"No deck with id {deck_id}")
            deck = decks.get(conn, deck_id, rates, with_validation=False)
            in_deck = {c["id"]: c for items in deck["cards"].values() for c in items}  # type: ignore[index]
            by_name = {c["name"].lower(): c["id"] for c in in_deck.values()}
            items = []
            for item in cards:
                ref = str(item.get("card") or item.get("card_id") or item.get("name") or "").strip()
                cid = ref if ref in in_deck else by_name.get(ref.lower())
                if cid is None:
                    row = decks.resolve_name(conn, ref, index, prefer_owned=False)
                    cid = by_name.get(row["name"].lower()) if row else None
                if cid is None:
                    continue
                items.append(
                    {"card_id": cid, "quantity": item.get("quantity"), "role": item.get("role")}
                )
            decks.remove_cards(conn, deck_id, items)
            return _deck_out(conn, deck_id, rates)

        return await run(go)

    @server.tool(annotations=READ)
    async def validate_deck(deck_id: int) -> dict[str, Any]:
        """Format legality (deck size, copy limits, commander, colour identity, banned and
        not-legal cards) plus an owned-versus-missing report with the estimated cost of the
        missing cards and which other decks share them."""

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            deck = decks.get(conn, deck_id, rates)
            if deck is None:
                raise ToolError(f"No deck with id {deck_id}")
            return deck["validation"]

        return await run(go)

    @server.tool(annotations=READ)
    async def suggest_from_collection(
        commander: str | None = None,
        color_identity: str | None = None,
        theme: str | None = None,
        format: str = "commander",
        exclude_deck_id: int | None = None,
        include_used: bool = False,
        limit: int = 40,  # noqa: A002
    ) -> dict[str, Any]:
        """Owned cards that fit a commander (id or name) or a colour identity, ranked by theme
        words, overlap with the commander's text, EDHREC rank and role (ramp, draw, removal,
        wipes, counters). Heuristic, not a quality judgement. exclude_deck_id skips cards already
        in that deck. Only loose copies are offered: cards already in another active deck are
        left out unless include_used is true.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            if format not in rules.FORMATS:
                raise ToolError(f"Unknown format {format!r}")
            commander_id = (
                _resolve_card(conn, commander, index, prefer_owned=True)["id"]
                if commander
                else None
            )
            if commander_id is None and not color_identity:
                raise ToolError("Give a commander or a color_identity")
            return suggest.suggest(
                conn,
                rates,
                commander_id=commander_id,
                color_identity=color_identity,
                theme=theme,
                format_key=format,
                exclude_deck_id=exclude_deck_id,
                include_used=include_used,
                limit=max(1, min(int(limit), 200)),
            )

        return await run(go)

    @server.tool(annotations=READ)
    async def list_deletions(
        limit: int = 100,
        oracle_id: str | None = None,
        card_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Rows that have left the collection, newest first, with a full snapshot of each (card,
        printing, finish, condition, language, location, tags, source) and why: deleted,
        quantity-zero, merged or sold. Use it to check or reconstruct something that vanished.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            items = collection.deletions_log(
                conn,
                limit=max(1, min(int(limit), 1000)),
                oracle_id=oracle_id,
                card_id=card_id,
                reason=reason,
            )
            return {"items": items, "rows": len(items), "total": sum(i["quantity"] for i in items)}

        return await run(go)

    @server.tool(annotations=DESTRUCTIVE)
    async def delete_owned_copy(entry_id: int, reason: str) -> dict[str, Any]:
        """Delete one owned row completely. `reason` is required and recorded in the deletions
        log with a snapshot of the row. To remove only some copies, use update_owned_copy with
        quantity; to record a sale, use the sales path instead.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            row = collection.get_entry(conn, entry_id)
            if row is None:
                raise ToolError(f"No collection entry {entry_id}")
            snapshot = {
                "card": row["name"],
                "set_code": row["set_code"],
                "collector_number": row["collector_number"],
                "quantity": row["quantity"],
            }
            if not collection.remove(conn, entry_id, by="mcp", note=reason):
                raise ToolError(f"No collection entry {entry_id}")
            return {"deleted": True, "entry_id": entry_id, "snapshot": snapshot, "reason": reason}

        return await run(go)

    @server.tool(annotations=READ)
    async def list_sales(
        limit: int = 100, oracle_id: str | None = None, card_id: str | None = None
    ) -> dict[str, Any]:
        """The sales log, newest first: what was sold (card, printing, finish, condition,
        language, where it was filed), how many, when and by whom. Rows survive after the last
        copy has left the collection, so history is never lost by selling out.
        """

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            items = collection.sales_log(
                conn, limit=max(1, min(int(limit), 1000)), oracle_id=oracle_id, card_id=card_id
            )
            return {
                "items": items,
                "sales": len(items),
                "total": sum(i["quantity"] for i in items),
            }

        return await run(go)

    @server.tool(annotations=READ)
    async def deck_conflicts(include_acknowledged: bool = False) -> dict[str, Any]:
        """Cards that active decks need more copies of than are owned, with the decks involved."""

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            items = decks.conflicts(conn, rates, include_acknowledged=include_acknowledged)
            return {
                "items": [
                    {**c, "card": mcp_card(c["card"]) if "name" in c["card"] else c["card"]}
                    for c in items
                ]
            }

        return await run(go)

    @server.tool(annotations=DESTRUCTIVE)
    async def delete_deck(deck_id: int) -> dict[str, Any]:
        """Delete a deck permanently. Prefer update_deck with archived=true unless asked to delete."""

        def go(conn: sqlite3.Connection, rates: Rates) -> dict[str, Any]:
            if not decks.delete(conn, deck_id):
                raise ToolError(f"No deck with id {deck_id}")
            return {"deleted": True, "deck_id": deck_id}

        return await run(go)

    return server


def mcp_asgi_app(server: MCPServer, settings: Settings, verifier: AccessVerifier) -> ASGIApp:
    """The /mcp endpoint: auth middleware in front of the Streamable HTTP transport.

    ``streamable_http_app`` is called for its side effect of creating the session manager
    (stateless, JSON responses); the host app routes ``StreamableHTTPASGIApp`` directly so
    there is no trailing-slash redirect.
    """
    server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    inner = StreamableHTTPASGIApp(server.session_manager)
    return MCPAuthMiddleware(inner, settings, verifier)

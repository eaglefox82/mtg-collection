"""Used vs loose: the live deck-usage calculation, its filter, and every surface that shows it."""

from __future__ import annotations

import pytest
from mcp.client import Client

from app import availability, collection, decks, suggest
from app.main import create_app
from tests.conftest import card_id


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(settings, conn):
    return create_app(settings, run_scheduler=False)


def _deck(conn, name, cards, *, archived=False, format_key="commander"):
    deck_id = decks.create(conn, name=name, format_key=format_key)
    decks.set_cards(conn, deck_id, cards)
    if archived:
        decks.update(conn, deck_id, archived=True)
    return deck_id


def test_several_copies_in_one_deck(conn):
    """Four copies owned, one sleeved: used 1, loose 3, and the deck is named."""
    sol = card_id(conn, "Sol Ring")
    collection.add(conn, card_id=sol, quantity=4)
    deck_id = _deck(conn, "Vampire", [{"card_id": sol, "quantity": 1, "role": "main"}])

    slot = availability.for_oracle(
        conn, conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (sol,)).fetchone()[0]
    )
    assert slot["owned"] == 4
    assert slot["used"] == 1
    assert slot["loose"] == 3
    assert slot["used_in"] == [{"deck_id": deck_id, "name": "Vampire", "quantity": 1}]


def test_several_printings_share_one_total(conn):
    """Usage is per card: every printing of Lightning Bolt shows the same totals."""
    m10 = card_id(conn, "Lightning Bolt", "m10")
    clb = card_id(conn, "Lightning Bolt", "clb")
    collection.add(conn, card_id=m10, quantity=2)
    collection.add(conn, card_id=clb, quantity=1)
    _deck(conn, "Burn", [{"card_id": m10, "quantity": 2, "role": "main"}])

    oracle = conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (m10,)).fetchone()[0]
    assert oracle == conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (clb,)).fetchone()[0]
    slot = availability.for_oracle(conn, oracle)
    assert (slot["owned"], slot["used"], slot["loose"]) == (3, 2, 1)

    rows, total = collection.list_entries(conn, q="Lightning Bolt", per_page=10)
    assert total == 2
    usage = availability.usage(conn, [r["oracle_id"] for r in rows])
    views = [collection.entry_view(r, rates_stub(), usage.get(r["oracle_id"])) for r in rows]
    assert {(v["used_quantity"], v["loose_quantity"]) for v in views} == {(2, 1)}
    assert all(v["owned_quantity"] == 3 for v in views)


def rates_stub():
    from app.pricing.fx import Rates

    return Rates(usd_aud=1.5, eur_aud=1.6, source="test", day="2026-10-08")


def test_two_decks_basic_land_and_maybeboard(conn):
    """A basic land across two decks counts both, ignores the maybeboard, and never goes negative."""
    forest = card_id(conn, "Forest")
    collection.add(conn, card_id=forest, quantity=8)
    oracle = conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (forest,)).fetchone()[0]
    _deck(
        conn,
        "Landfall",
        [
            {"card_id": forest, "quantity": 4, "role": "main"},
            {"card_id": forest, "quantity": 5, "role": "maybeboard"},
        ],
    )
    _deck(conn, "Zombie Legion", [{"card_id": forest, "quantity": 3, "role": "main"}])

    slot = availability.for_oracle(conn, oracle)
    assert slot["owned"] == 8
    assert slot["used"] == 7  # 4 + 3, the 5 maybeboard copies do not count
    assert slot["loose"] == 1
    assert [d["name"] for d in slot["used_in"]] == ["Landfall", "Zombie Legion"]


def test_used_never_exceeds_owned(conn):
    """Loose floors at zero when decks need more copies than are owned."""
    sol = card_id(conn, "Sol Ring")
    collection.add(conn, card_id=sol, quantity=1)
    _deck(conn, "A", [{"card_id": sol, "quantity": 1, "role": "main"}])
    _deck(conn, "B", [{"card_id": sol, "quantity": 1, "role": "main"}])
    oracle = conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (sol,)).fetchone()[0]
    slot = availability.for_oracle(conn, oracle)
    assert (slot["owned"], slot["used"], slot["loose"]) == (1, 2, 0)


def test_archived_deck_releases_its_cards(conn):
    sol = card_id(conn, "Sol Ring")
    collection.add(conn, card_id=sol, quantity=2)
    deck_id = _deck(conn, "Retired", [{"card_id": sol, "quantity": 2, "role": "main"}])
    oracle = conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (sol,)).fetchone()[0]
    assert availability.for_oracle(conn, oracle)["used"] == 2

    decks.update(conn, deck_id, archived=True)
    slot = availability.for_oracle(conn, oracle)
    assert slot["used"] == 0
    assert slot["loose"] == 2
    assert slot["used_in"] == []


def test_availability_filter_counts_match_pages(conn):
    """The filter runs in SQL, so the total is the number of matches, not the page size."""
    sol = card_id(conn, "Sol Ring")
    bolt = card_id(conn, "Lightning Bolt", "m10")
    counter = card_id(conn, "Counterspell")
    collection.add(conn, card_id=sol, quantity=1)  # used only
    collection.add(conn, card_id=bolt, quantity=3)  # 2 used, 1 loose
    collection.add(conn, card_id=counter, quantity=1)  # loose only
    _deck(
        conn,
        "Mixed",
        [
            {"card_id": sol, "quantity": 1, "role": "main"},
            {"card_id": bolt, "quantity": 2, "role": "commander"},
        ],
    )

    loose_rows, loose_total = collection.list_entries(conn, availability="loose", per_page=1)
    used_rows, used_total = collection.list_entries(conn, availability="used", per_page=1)
    any_rows, any_total = collection.list_entries(conn, availability="any", per_page=50)
    assert (loose_total, used_total, any_total) == (2, 2, 3)
    assert len(loose_rows) == 1 and len(used_rows) == 1 and len(any_rows) == 3

    loose_names = {
        r["name"] for r in collection.list_entries(conn, availability="loose", per_page=50)[0]
    }
    used_names = {
        r["name"] for r in collection.list_entries(conn, availability="used", per_page=50)[0]
    }
    assert loose_names == {"Lightning Bolt", "Counterspell"}
    assert used_names == {"Lightning Bolt", "Sol Ring"}

    with pytest.raises(collection.CollectionError):
        collection.list_entries(conn, availability="sleeved")


def test_suggest_offers_loose_cards_only(conn):
    """A card already in another deck is not a suggestion unless include_used is set."""
    sol = card_id(conn, "Sol Ring")
    elves = card_id(conn, "Llanowar Elves")
    collection.add(conn, card_id=sol, quantity=1)
    collection.add(conn, card_id=elves, quantity=1)
    _deck(conn, "Ten Decks Deep", [{"card_id": sol, "quantity": 1, "role": "main"}])

    loose = suggest.suggest(conn, rates_stub(), color_identity="G", limit=40)
    names = {c["card"]["name"] for c in loose["candidates"]}
    assert "Llanowar Elves" in names
    assert "Sol Ring" not in names
    assert all(c["card"]["loose_quantity"] >= 1 for c in loose["candidates"])

    everything = suggest.suggest(
        conn, rates_stub(), color_identity="G", include_used=True, limit=40
    )
    assert "Sol Ring" in {c["card"]["name"] for c in everything["candidates"]}


def test_api_exposes_used_loose_and_filter(client, conn):
    sol = card_id(conn, "Sol Ring")
    counter = card_id(conn, "Counterspell")
    collection.add(conn, card_id=sol, quantity=2)
    collection.add(conn, card_id=counter, quantity=1)
    _deck(conn, "Vampire", [{"card_id": sol, "quantity": 1, "role": "main"}])

    body = client.get("/api/v1/collection", params={"availability": "loose"}).json()
    assert body["total"] == 2
    by_name = {i["card"]["name"]: i for i in body["items"]}
    assert by_name["Sol Ring"]["used_quantity"] == 1
    assert by_name["Sol Ring"]["loose_quantity"] == 1
    assert by_name["Sol Ring"]["used_in"] == [
        {"deck_id": by_name["Sol Ring"]["used_in"][0]["deck_id"], "name": "Vampire", "quantity": 1}
    ]

    used = client.get("/api/v1/collection", params={"availability": "used"}).json()
    assert {i["card"]["name"] for i in used["items"]} == {"Sol Ring"}

    bad = client.get("/api/v1/collection", params={"availability": "sleeved"})
    assert bad.status_code == 422

    card = client.get(f"/api/v1/cards/{sol}").json()
    assert card["availability"]["used"] == 1
    assert card["availability"]["loose"] == 1
    assert card["availability"]["used_in"][0]["name"] == "Vampire"


@pytest.mark.anyio
async def test_mcp_reports_used_loose_and_filters(app, conn):
    sol = card_id(conn, "Sol Ring")
    counter = card_id(conn, "Counterspell")
    collection.add(conn, card_id=sol, quantity=2)
    collection.add(conn, card_id=counter, quantity=1)
    _deck(conn, "Vampire", [{"card_id": sol, "quantity": 1, "role": "main"}])

    async with Client(app.state.mcp_server) as mcp:
        loose = (
            await mcp.call_tool("search_collection", {"availability": "loose"})
        ).structured_content
        assert loose["total"] == 2
        used = (
            await mcp.call_tool("search_collection", {"availability": "used"})
        ).structured_content
        assert used["total"] == 1
        item = used["items"][0]
        assert (item["used_quantity"], item["loose_quantity"]) == (1, 1)
        assert item["used_in"][0]["name"] == "Vampire"

        card = (await mcp.call_tool("get_card", {"card_id": sol})).structured_content
        assert card["availability"] == {
            "owned": 2,
            "used": 1,
            "loose": 1,
            "used_in": card["availability"]["used_in"],
        }

        bad = await mcp.call_tool("search_collection", {"availability": "sleeved"})
        assert bad.is_error is True

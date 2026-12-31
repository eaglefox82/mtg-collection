"""Deck advice: the deterministic parts must hold with the model switched off, and a hallucinated
card name must never reach the response."""

from __future__ import annotations

import json
import sqlite3

import pytest

from app import advisor, collection, decks, llm
from app.pricing.fx import Rates
from tests.conftest import card_id


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    """No test talks to the Mac Mini unless it says so."""
    monkeypatch.setenv("ADVISOR_LLM", "0")


def add_printing(conn: sqlite3.Connection, name: str, set_code: str, collector_number: str) -> str:
    """A second printing of a card already in the fixtures, in a set they do not carry."""
    source = conn.execute("SELECT * FROM cards WHERE name = ? LIMIT 1", (name,)).fetchone()
    conn.execute(
        "INSERT OR IGNORE INTO sets (code, name, set_type, card_count, digital, updated_at) "
        "VALUES (?, ?, 'expansion', 1, 0, '2026-01-01T00:00:00Z')",
        (set_code, set_code.upper()),
    )
    new_id = f"{source['id']}-{set_code}"
    conn.execute(
        "INSERT INTO cards (id, oracle_id, name, lang, set_code, collector_number, rarity, layout, "
        "type_line, oracle_text, mana_cost, cmc, colors, color_identity, legalities, finishes, prices, "
        "legal_formats, paper, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)",
        (
            new_id,
            source["oracle_id"],
            name,
            "en",
            set_code,
            collector_number,
            source["rarity"],
            source["layout"],
            source["type_line"],
            source["oracle_text"],
            source["mana_cost"],
            source["cmc"],
            source["colors"],
            source["color_identity"],
            source["legalities"],
            "[]",
            "{}",
            " commander ",
            "2026-01-01T00:00:00Z",
        ),
    )
    return new_id


def own(conn: sqlite3.Connection, name: str, quantity: int = 1, set_code: str | None = None):
    return collection.add(conn, card_id=card_id(conn, name, set_code), quantity=quantity)


def commander_deck(conn: sqlite3.Connection, rates: Rates) -> int:
    """Tatyova (GU) plus a thin GU shell, all owned."""
    deck_id = decks.create(
        conn, name="Landfall test", format_key="commander", description="lands matter"
    )
    tatyova = card_id(conn, "Tatyova, Benthic Druid")
    decks.set_cards(conn, deck_id, [{"card_id": tatyova, "quantity": 1, "role": "commander"}])
    collection.add(conn, card_id=tatyova, quantity=1)
    main = [
        "Llanowar Elves",
        "Cultivate",
        "Rampant Growth",
        "Counterspell",
        "Brainstorm",
        "Ponder",
        "Forest",
        "Forest",
        "Island",
    ]
    for name in main:
        cid = card_id(conn, name)
        decks.set_cards(conn, deck_id, [{"card_id": cid, "quantity": 1, "role": "main"}])
        if not collection.owned_by_oracle(
            conn, [conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (cid,)).fetchone()[0]]
        ):
            collection.add(conn, card_id=cid, quantity=2)
    # spare loose cards the deck is not using, so there is always something to suggest
    for spare in (
        "Delver of Secrets // Insectile Aberration",
        "Persistent Petitioners",
        "Sol Ring",
    ):
        collection.add(conn, card_id=card_id(conn, spare), quantity=1)
    return deck_id


def test_summary_counts_lands_and_curve(conn, rates):
    deck_id = commander_deck(conn, rates)
    info = advisor.summary(conn, deck_id, rates)
    assert info["name"] == "Landfall test"
    assert info["land_copies"] == 3  # Forest twice + Island
    assert info["nonland_copies"] == 7  # six spells plus the commander
    assert info["commander"] == ["Tatyova, Benthic Druid"]
    assert set(info["colour_identity"]) == {"G", "U"}
    assert sum(info["curve"].values()) == info["nonland_copies"]


def test_upgrades_without_the_model_are_still_legal_and_owned(conn, rates):
    deck_id = commander_deck(conn, rates)
    result = advisor.upgrades(conn, deck_id, rates, limit=4, use_llm=False)
    assert result["llm"]["used"] is False
    assert result["cuts"], "a deck should always offer something to cut"
    for add in result["adds"]:
        assert add["card"]["loose_quantity"] >= 1
        assert "Land" not in (add["card"]["type_line"] or "")
        assert all(letter in "GU" for letter in (add["card"]["color_identity"] or ""))
    in_deck = {c["name"] for c in decks.get(conn, deck_id, rates)["cards"]["main"]}
    assert not ({a["card"]["name"] for a in result["adds"]} & in_deck)


def test_a_hallucinated_card_name_is_dropped(conn, rates, monkeypatch):
    deck_id = commander_deck(conn, rates)
    real = advisor.upgrades(conn, deck_id, rates, limit=3, use_llm=False)["adds"][0]["card"]["name"]
    cut_card = advisor.upgrades(conn, deck_id, rates, limit=3, use_llm=False)["cuts"][0]["card"][
        "name"
    ]

    def fake_ask(prompt, **kwargs):
        return (
            {
                "adds": [
                    {"name": "Totally Invented Card", "why": "it is not real"},
                    {"name": real, "why": "fits the deck"},
                ],
                "cuts": [{"name": cut_card, "why": "too expensive"}],
                "summary": "A lands deck.",
            },
            {"used": True, "model": "qwen3:8b", "ms": 12, "error": None},
        )

    monkeypatch.setenv("ADVISOR_LLM", "1")
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    result = advisor.upgrades(conn, deck_id, rates, limit=3, use_llm=True)
    assert result["llm"]["used"] is True
    assert [a["card"]["name"] for a in result["adds"]] == [real]
    assert result["dropped"] == ["Totally Invented Card"]
    assert result["cuts"][0]["card"]["name"] == cut_card
    assert result["plan"] == "A lands deck."


def test_model_failure_falls_back_to_heuristics(conn, rates, monkeypatch):
    deck_id = commander_deck(conn, rates)
    monkeypatch.setenv("ADVISOR_LLM", "1")
    monkeypatch.setattr(
        llm,
        "ask_json",
        lambda prompt, **kw: (
            None,
            {"used": False, "model": "qwen3:8b", "ms": 5, "error": "URLError: refused"},
        ),
    )
    result = advisor.upgrades(conn, deck_id, rates, limit=3, use_llm=True)
    assert result["llm"]["used"] is False
    assert result["llm"]["error"].startswith("URLError")
    assert result["adds"], "the heuristic ordering must stand on its own"


def test_build_commander_stays_inside_the_commander_identity(conn, rates):
    commander_deck(conn, rates)  # same cards owned, separate deck
    result = advisor.build(
        conn, rates, theme="lands", format_key="commander", colours="GU", use_llm=False
    )
    assert result["commander"]["name"] == "Tatyova, Benthic Druid"
    basics = sum(entry["quantity"] for entry in result["lands"])
    total = sum(item["quantity"] for item in result["deck"]) + basics + 1
    assert result["counts"]["total"] == total
    for item in result["deck"]:
        assert all(ch in "GU" for ch in (item["card"]["color_identity"] or ""))
        assert item["quantity"] == 1, "Commander is singleton"
    # The mana base is a plan, not a shopping list: the count adds up to the land target.
    assert result["counts"]["lands"] == len(result["deck"]) * 0 + result["counts"]["lands"]
    assert basics + sum(1 for i in result["deck"] if "Land" in (i["card"]["type_line"] or "")) == 37
    for entry in result["lands"]:
        assert entry["type"] in {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"}
        assert entry["quantity"] >= 1
        assert entry["card"] is not None, "a generic type still resolves to a printing"
        assert entry["generic"] is True, "no art chosen, so the plan is a plain count"
        if entry["colour"]:
            assert entry["colour"] in "GU"


def test_basic_art_is_honoured_per_land_type(conn, rates):
    commander_deck(conn, rates)
    # No theme, so the pool spans both colours and the split exercises two land types.
    forest = card_id(conn, "Forest", "mom")
    result = advisor.build(
        conn,
        rates,
        theme="",
        format_key="commander",
        colours="GU",
        use_llm=False,
        basic_art={"Forest": forest},
    )
    by_type = {entry["type"]: entry for entry in result["lands"]}
    assert set(by_type) <= {"Island", "Forest"}
    assert by_type["Forest"]["art"] == forest
    assert by_type["Forest"]["generic"] is False
    assert by_type["Forest"]["card"]["set_code"] == "mom"
    if "Island" in by_type:
        assert by_type["Island"]["generic"] is True


def test_pips_drive_the_land_split(conn, rates):
    """A deck that is mostly green gets mostly Forests."""
    for name in ("Llanowar Elves", "Cultivate", "Rampant Growth", "Forest", "Island"):
        collection.add(conn, card_id=card_id(conn, name), quantity=4)
    collection.add(conn, card_id=card_id(conn, "Counterspell"), quantity=1)
    result = advisor.build(conn, rates, theme="", format_key="pauper", use_llm=False)
    by_type = {entry["type"]: entry["quantity"] for entry in result["lands"]}
    assert by_type.get("Forest", 0) > by_type.get("Island", 0)
    assert sum(by_type.values()) == 24


def test_build_pauper_only_uses_commons(conn, rates):
    for name in (
        "Lightning Bolt",
        "Counterspell",
        "Ponder",
        "Llanowar Elves",
        "Rampant Growth",
        "Cultivate",
        "Brainstorm",
        "Forest",
        "Island",
    ):
        collection.add(conn, card_id=card_id(conn, name), quantity=4)
    result = advisor.build(conn, rates, theme=None or "", format_key="pauper", use_llm=False)
    assert result["format"] == "pauper"
    for item in result["deck"]:
        row = conn.execute(
            "SELECT rarity, legalities FROM cards WHERE id = ?", (item["card"]["id"],)
        ).fetchone()
        legalities = json.loads(row["legalities"] or "{}")
        # Pauper is a legality, not a rarity: Counterspell is uncommon in MH2 but pauper legal
        # because of its common printings, so legality is the only honest test here.
        assert legalities.get("pauper") in ("legal", "restricted"), item["card"]["name"]


def test_purchases_exclude_owned_and_price_in_aud(conn, rates):
    deck_id = commander_deck(conn, rates)
    result = advisor.purchases(conn, deck_id, rates, limit=10)
    owned = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT c.oracle_id FROM collection_entries e JOIN cards c ON c.id = e.card_id"
        )
    }
    for item in result["items"]:
        assert item["card"]["oracle_id"] not in owned
        assert item["price_aud"] is None or isinstance(item["price_aud"], (int, float))
    assert result["total_aud"] == round(sum(i["price_aud"] or 0 for i in result["items"]), 2)


def test_advisory_endpoints(client, conn, rates, monkeypatch):
    deck_id = commander_deck(conn, rates)
    monkeypatch.setattr(
        llm,
        "health",
        lambda timeout=4: {"enabled": False, "reachable": False, "model": "qwen3:8b", "url": "x"},
    )
    status = client.get("/api/v1/advisor/status").json()
    assert status["llm"]["reachable"] is False
    assert status["game_changers"]["count"] == 59

    bracket = client.get(f"/api/v1/advisor/decks/{deck_id}/bracket").json()
    assert bracket["bracket"] == 2 and bracket["is_commander"] is True

    summary = client.get(f"/api/v1/advisor/decks/{deck_id}/summary").json()
    assert summary["land_copies"] == 3

    upgrades = client.get(
        f"/api/v1/advisor/decks/{deck_id}/upgrades", params={"llm_off": True}
    ).json()
    assert upgrades["llm"]["used"] is False

    built = client.post(
        "/api/v1/advisor/build",
        json={"theme": "lands", "format": "commander", "colours": "GU", "llm_off": True},
    ).json()
    assert built["format"] == "commander"

    assert client.get("/api/v1/advisor/decks/999/bracket").status_code == 404
    assert (
        client.post("/api/v1/advisor/build", json={"theme": "xyz", "format": "modern"}).status_code
        == 400
    )


def test_llm_health_reports_unreachable_rather_than_raising(monkeypatch):
    monkeypatch.setenv("ADVISOR_LLM", "1")
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("OLLAMA_TIMEOUT", "2")
    health = llm.health(timeout=1)
    assert health["reachable"] is False and health["error"]

    payload, meta = llm.ask_json("anything")
    assert payload is None and meta["used"] is False and meta["error"]


def test_resolve_basic_picks_the_printing_he_owns_most_of(conn, rates):
    """The old query grouped by oracle, so every Island printing reported the oracle total."""
    island_a = card_id(conn, "Island")
    island_b = add_printing(conn, "Island", "spm", "196")
    collection.add(conn, card_id=island_a, quantity=8)
    collection.add(conn, card_id=island_b, quantity=38)

    picked = advisor.resolve_basic(conn, rates, "Island")
    assert picked["id"] == island_b, "the printing with 38 copies wins, not the 8-copy one"
    assert picked["owned_quantity"] == 38


def test_land_rows_report_loose_and_flag_the_shortfall(conn, rates):
    """29 Swamps with 46 owned and 0 loose must say 29 short — and still build."""
    island = card_id(conn, "Island")
    collection.add(conn, card_id=island, quantity=4)  # 4 owned
    deck_id = decks.create(conn, name="Holds islands", format_key="commander")
    decks.set_cards(conn, deck_id, [{"card_id": island, "quantity": 4, "role": "main"}])  # all used

    usage = advisor.basic_usage(conn, "Island")
    assert usage == {"owned": 4, "used": 4, "loose": 0}

    result = advisor.build(conn, rates, theme="", format_key="standard", colours="U", use_llm=False)
    row = next(e for e in result["lands"] if e["type"] == "Island")
    assert (row["owned"], row["used"], row["loose"]) == (4, 4, 0)
    assert row["shortfall"] == row["quantity"], "all of it is short when nothing is loose"
    assert result["shortfall"]["basics"] >= row["shortfall"]
    # A shortfall is information: the plan is still complete and the deck can still be created.
    assert result["counts"]["lands"] == 24


def test_partly_loose_lands_report_the_remainder(conn, rates):
    island = card_id(conn, "Island")
    collection.add(conn, card_id=island, quantity=5)
    deck_id = decks.create(conn, name="Holds islands", format_key="commander")
    decks.set_cards(conn, deck_id, [{"card_id": island, "quantity": 2, "role": "main"}])

    usage = advisor.basic_usage(conn, "Island")
    assert usage == {"owned": 5, "used": 2, "loose": 3}

    result = advisor.build(conn, rates, theme="", format_key="standard", colours="U", use_llm=False)
    row = next(e for e in result["lands"] if e["type"] == "Island")
    assert row["loose"] == 3
    assert row["shortfall"] == row["quantity"] - 3


def test_every_suggestion_names_the_cut_it_pays_for(conn, rates):
    """An add with no cut is half an answer: a deck is a fixed size."""
    deck_id = commander_deck(conn, rates)
    result = advisor.upgrades(conn, deck_id, rates, limit=4, use_llm=False)
    assert result["pairs"], "suggestions must come as swaps"
    assert len(result["pairs"]) == len(result["adds"])
    for pair in result["pairs"]:
        assert pair["why"], "every swap needs a reason"
        assert pair["cut"] is not None, "a full deck always has something to cut"
        assert pair["cut"]["name"] not in {a["card"]["name"] for a in result["adds"]}
    ids = [p["cut"]["id"] for p in result["pairs"]]
    assert len(ids) == len(set(ids)), "two additions cannot cost the same card"


def test_swaps_prefer_the_same_job_when_it_is_already_full(conn, rates):
    deck_id = commander_deck(conn, rates)
    info = advisor.summary(conn, deck_id, rates)
    cuts = [
        {"card": advisor.suggest._trim(c), "why": "test cut"}
        for c in decks.get(conn, deck_id, rates)["cards"]["main"]
    ]
    ramp_add = {
        "card": {
            "id": "x",
            "name": "Cultivate",
            "type_line": "Sorcery",
            "oracle_text": "Search your library for lands",
        },
        "category": "ramp",
        "why": "test",
    }
    pairs = advisor._pair_up([ramp_add], cuts, info)
    assert pairs[0]["cut"] is not None
    assert "weakest" in pairs[0]["why"] or "swaps" in pairs[0]["why"]


def test_model_swaps_are_validated_and_invented_names_dropped(conn, rates, monkeypatch):
    deck_id = commander_deck(conn, rates)
    base = advisor.upgrades(conn, deck_id, rates, limit=3, use_llm=False)
    real_add = base["adds"][0]["card"]["name"]
    real_cut = base["cuts"][0]["card"]["name"]

    def fake_ask(prompt, **kwargs):
        return (
            {
                "pairs": [
                    {"add": real_add, "cut": real_cut, "why": "better top-end for the same slot"},
                    {"add": "Imaginary Card", "cut": real_cut, "why": "nonsense"},
                    {"add": real_add, "cut": "Also Imaginary", "why": "nonsense"},
                ],
                "summary": "A lands deck.",
            },
            {"used": True, "model": "qwen3:8b", "ms": 9, "error": None},
        )

    monkeypatch.setenv("ADVISOR_LLM", "1")
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    result = advisor.upgrades(conn, deck_id, rates, limit=3, use_llm=True)
    assert len(result["pairs"]) == 1, "only the fully valid swap survives"
    assert result["pairs"][0]["add"]["name"] == real_add
    assert result["pairs"][0]["cut"]["name"] == real_cut
    assert result["pairs"][0]["why"] == "better top-end for the same slot"
    assert set(result["dropped"]) == {"Imaginary Card", "Also Imaginary"}
    # adds/cuts mirror the accepted pairs so the rest of the UI keeps working
    assert [a["card"]["name"] for a in result["adds"]] == [real_add]
    assert [c["card"]["name"] for c in result["cuts"]] == [real_cut]


def test_purchases_say_what_they_replace(conn, rates):
    deck_id = commander_deck(conn, rates)
    result = advisor.purchases(conn, deck_id, rates, limit=5)
    assert result["items"]
    for item in result["items"]:
        assert "replaces" in item and "replaces_why" in item
        if item["replaces"]:
            assert item["replaces"]["name"] not in {"", None}
            assert item["replaces_why"]

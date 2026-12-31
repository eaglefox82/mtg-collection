"""Bracket floors from the Dec 2026 rules — each rule tested on its own trigger."""

from __future__ import annotations

import sqlite3

from app import brackets, decks
from tests.conftest import card_id


def add_card(
    conn: sqlite3.Connection,
    name: str,
    *,
    text: str = "",
    type_line: str = "Creature — Human",
    rarity: str = "rare",
    legal: str = "legal",
) -> str:
    """Insert a card the fixtures don't carry, named so the Game Changer name lookup can match it."""
    slug = name.lower().replace(" ", "-").replace("'", "")
    ident = f"test-{slug}-{abs(hash(name)) % 9999}"
    conn.execute(
        "INSERT INTO cards (id, oracle_id, name, lang, set_code, collector_number, rarity, layout, "
        "type_line, oracle_text, cmc, colors, color_identity, legalities, finishes, prices, "
        "legal_formats, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ident,
            None,
            name,
            "en",
            "cmm",
            "1",
            rarity,
            "normal",
            type_line,
            text,
            3,
            "",
            "",
            f'{{"commander":"{legal}"}}',
            "[]",
            "{}",
            " commander ",
            "2026-01-01T00:00:00Z",
        ),
    )
    return ident


def make_deck(conn: sqlite3.Connection, name: str = "Test deck") -> int:
    return decks.create(conn, name=name, format_key="commander")


def test_plain_deck_is_bracket_two(conn):
    deck_id = make_deck(conn)
    decks.set_cards(
        conn,
        deck_id,
        [
            {"card_id": card_id(conn, "Sol Ring"), "quantity": 1, "role": "main"},
            {"card_id": card_id(conn, "Counterspell"), "quantity": 1, "role": "main"},
        ],
    )
    result = brackets.evaluate(conn, deck_id)
    assert result["bracket"] == 2
    assert result["label"] == "Battlecruiser"
    assert result["game_changer_count"] == 0
    assert result["evidence"] == []


def test_one_game_changer_makes_it_three(conn):
    deck_id = make_deck(conn)
    rift = add_card(
        conn,
        "Cyclonic Rift",
        text="Return each nonland permanent you don't control to its owner's hand.",
        type_line="Instant",
    )
    decks.set_cards(conn, deck_id, [{"card_id": rift, "quantity": 1, "role": "main"}])
    result = brackets.evaluate(conn, deck_id)
    assert result["bracket"] == 3
    assert result["label"] == "Clash"
    assert [g["name"] for g in result["game_changers"]] == ["Cyclonic Rift"]
    assert result["fast_mana"] == []
    assert result["evidence"][0]["rule"] == "Game Changers at all"


def test_fast_mana_alone_forces_four_and_more_than_three_forces_five(conn):
    deck_id = make_deck(conn)
    cards = [
        {
            "card_id": add_card(conn, n, type_line="Artifact" if n != "Ancient Tomb" else "Land"),
            "quantity": 1,
            "role": "main",
        }
        for n in ("Mana Vault", "Chrome Mox", "Mox Diamond")
    ]
    decks.set_cards(conn, deck_id, cards)
    result = brackets.evaluate(conn, deck_id)
    assert result["bracket"] == 4
    assert "Permanent fast mana" in [e["rule"] for e in result["evidence"]]

    decks.set_cards(
        conn,
        deck_id,
        [
            {
                "card_id": add_card(conn, "Grim Monolith", type_line="Artifact"),
                "quantity": 1,
                "role": "main",
            }
        ],
    )
    four_plus = brackets.evaluate(conn, deck_id)
    assert four_plus["bracket"] == 5
    assert len(four_plus["fast_mana"]) == 4


def test_two_card_combo_is_recognised(conn):
    deck_id = make_deck(conn)
    decks.set_cards(
        conn,
        deck_id,
        [
            {"card_id": card_id(conn, "Thassa's Oracle"), "quantity": 1, "role": "main"},
            {
                "card_id": add_card(
                    conn, "Demonic Consultation", text="Name a card, then mill six."
                ),
                "quantity": 1,
                "role": "main",
            },
        ],
    )
    result = brackets.evaluate(conn, deck_id)
    assert result["bracket"] == 4
    assert result["two_card_combos"][0]["a"] == "Demonic Consultation"
    assert any("combo" in line.lower() for line in result["to_lower"])


def test_two_extra_turn_cards_force_four(conn):
    deck_id = make_deck(conn)
    warp = add_card(
        conn,
        "Time Warp",
        text="Target player takes an extra turn after this one.",
        type_line="Sorcery",
    )
    nexus = add_card(
        conn, "Beacon of Tomorrows", text="Take an extra turn after this one.", type_line="Sorcery"
    )
    decks.set_cards(
        conn,
        deck_id,
        [
            {"card_id": warp, "quantity": 1, "role": "main"},
            {"card_id": nexus, "quantity": 1, "role": "main"},
        ],
    )
    result = brackets.evaluate(conn, deck_id)
    assert result["bracket"] == 4
    assert len(result["extra_turns"]) == 2


def test_one_extra_turn_is_fine(conn):
    deck_id = make_deck(conn)
    warp = add_card(
        conn,
        "Time Warp",
        text="Target player takes an extra turn after this one.",
        type_line="Sorcery",
    )
    decks.set_cards(conn, deck_id, [{"card_id": warp, "quantity": 1, "role": "main"}])
    assert brackets.evaluate(conn, deck_id)["bracket"] == 2


def test_mass_land_denial_is_five(conn):
    deck_id = make_deck(conn)
    geddon = add_card(conn, "Armageddon", text="Destroy all lands.", type_line="Sorcery")
    decks.set_cards(conn, deck_id, [{"card_id": geddon, "quantity": 1, "role": "main"}])
    result = brackets.evaluate(conn, deck_id)
    assert result["bracket"] == 5
    assert [m["name"] for m in result["mass_land_denial"]] == ["Armageddon"]
    assert "mass land denial" in result["to_lower"][0].lower()


def test_bundle_is_the_published_list(conn):
    assert len(brackets.GAME_CHANGERS) == 59
    fast = [v for v in brackets.GAME_CHANGERS.values() if v["category"] == "Permanent Fast Mana"]
    assert len(fast) == 12
    assert brackets.GC_REFRESHED == "2026-12-31"

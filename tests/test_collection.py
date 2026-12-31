import csv
import io

import pytest

from app import collection
from tests.conftest import card_id


def test_add_merges_same_key(conn, rates):
    bolt = card_id(conn, "Lightning Bolt", "m10")
    a = collection.add(conn, card_id=bolt, quantity=2, tags=["binder"])
    b = collection.add(conn, card_id=bolt, quantity=3)
    assert a["id"] == b["id"] and b["quantity"] == 5
    foil = collection.add(conn, card_id=bolt, finish="foil", quantity=1)
    assert foil["id"] != a["id"]
    view = collection.entry_view(b, rates)
    assert view["tags"] == ["binder"] and view["value"]["aud"] == round(
        float(view["unit_price"]["usd"]) * 1.5 * 5, 2
    )


def test_update_merges_into_existing_key(conn):
    bolt = card_id(conn, "Lightning Bolt", "m10")
    nm = collection.add(conn, card_id=bolt, condition="NM", quantity=2)
    lp = collection.add(conn, card_id=bolt, condition="LP", quantity=1)
    merged = collection.update(conn, lp["id"], condition="NM")
    assert merged["id"] == nm["id"] and merged["quantity"] == 3
    assert collection.get_entry(conn, lp["id"]) is None


def test_update_quantity_zero_deletes_and_prunes_tags(conn):
    sol = card_id(conn, "Sol Ring")
    e = collection.add(conn, card_id=sol, tags=["commander staples"])
    assert collection.list_tags(conn) == [{"name": "commander staples", "entries": 1}]
    assert collection.update(conn, e["id"], quantity=0) is None
    assert collection.list_tags(conn) == []


def test_validation(conn):
    with pytest.raises(collection.CollectionError):
        collection.add(conn, card_id=card_id(conn, "Sol Ring"), condition="Mint")
    with pytest.raises(collection.CollectionError):
        collection.add(conn, card_id="nope")


def test_list_filters_and_summary(conn, rates):
    collection.add(conn, card_id=card_id(conn, "Lightning Bolt", "m10"), quantity=4, tags=["burn"])
    collection.add(conn, card_id=card_id(conn, "Forest"), quantity=10)
    collection.add(conn, card_id=card_id(conn, "Sol Ring"), finish="foil", quantity=1)
    rows, total = collection.list_entries(conn, tag="burn")
    assert total == 1 and rows[0]["name"] == "Lightning Bolt"
    rows, total = collection.list_entries(conn, finish="foil")
    assert total == 1
    rows, total = collection.list_entries(conn, type_line="Land")
    assert total == 1 and rows[0]["quantity"] == 10
    s = collection.summary(conn, rates)
    assert s["totals"]["copies"] == 15 and s["totals"]["cards"] == 3
    assert {g["k"] for g in s["by_color_identity"]} == {"R", "G", "C"}
    assert any(t["k"] == "Land" and t["copies"] == 10 for t in s["by_type"])
    assert s["top_cards"][0]["card"]["name"] in {"Sol Ring", "Lightning Bolt"}


def test_export_csv_round_trips_through_importer(conn):
    collection.add(
        conn,
        card_id=card_id(conn, "Lightning Bolt", "m10"),
        quantity=4,
        condition="LP",
        tags=["burn"],
    )
    text = collection.export_csv(conn)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert (
        rows[0]["Name"] == "Lightning Bolt"
        and rows[0]["Quantity"] == "4"
        and rows[0]["Condition"] == "lightly_played"
    )
    from app import catalogue
    from app.importers import csv as imp

    fmt, parsed = imp.parse(text)
    assert fmt == "manabox"
    imp.resolve(conn, parsed, catalogue.NameIndex())
    assert (
        parsed[0].card_id == card_id(conn, "Lightning Bolt", "m10") and parsed[0].condition == "LP"
    )


def test_sort_by_aud_price(conn):
    """Price sorting uses the AUD figure the screen shows, not raw USD/EUR."""
    bolt = card_id(conn, "Lightning Bolt", "m10")
    forest = card_id(conn, "Forest")
    counter = card_id(conn, "Counterspell")
    collection.add(conn, card_id=bolt, quantity=1)
    collection.add(conn, card_id=forest, quantity=1)
    collection.add(conn, card_id=counter, quantity=2)
    # Forest is priced only in EUR: 10 EUR x 1.6 = 16 AUD, dearer than anything in USD here.
    conn.execute("UPDATE cards SET usd = NULL, eur = '10.00' WHERE id = ?", (forest,))
    conn.commit()

    rows, _ = collection.list_entries(conn, sort="price", per_page=10)
    assert [r["name"] for r in rows][0] == "Forest"

    # Value sorts by copies x AUD price, so 10 x 1.6 outranks 1 x 16.
    conn.execute("UPDATE collection_entries SET quantity = 10 WHERE card_id = ?", (forest,))
    conn.commit()
    rows, _ = collection.list_entries(conn, sort="value", per_page=10)
    assert [r["name"] for r in rows][0] == "Forest"

    # An unknown sort still falls back to name order rather than erroring.
    rows, _ = collection.list_entries(conn, sort="nonsense", per_page=10)
    assert [r["name"] for r in rows] == sorted(r["name"] for r in rows)


def test_location_is_an_option_that_filters(conn, rates):
    """Location is a choice per copy (folder, binder, box, trade), filterable and clearable."""
    from app.availability import usage as usage_of

    bolt = card_id(conn, "Lightning Bolt", "m10")
    counter = card_id(conn, "Counterspell")
    filed = collection.add(conn, card_id=bolt, quantity=1, location="folder")
    other = collection.add(conn, card_id=counter, quantity=1, location="binder")
    collection.add(conn, card_id=card_id(conn, "Forest"), quantity=1)
    assert filed["location"] == "folder" and other["location"] == "binder"

    view = collection.entry_view(
        collection.get_entry(conn, filed["id"]),
        rates,
        usage_of(conn, [filed["oracle_id"]])[filed["oracle_id"]],
    )
    assert view["location"] == "folder" and view["sold_quantity"] == 0

    assert collection.list_entries(conn, location="folder")[1] == 1
    assert collection.list_entries(conn, location="binder")[1] == 1
    assert collection.list_entries(conn, location="none")[1] == 1
    assert collection.list_entries(conn, location=None)[1] == 3

    collection.update(conn, filed["id"], location="")
    assert collection.list_entries(conn, location="folder")[1] == 0
    with pytest.raises(collection.CollectionError):
        collection.add(conn, card_id=bolt, location="shoebox")


def test_suggestion_exclusion_removes_a_card_from_suggestions(conn, rates):
    """A card flagged 'don't suggest' never comes back from suggest()."""
    from app import suggest

    sol = card_id(conn, "Sol Ring")
    elves = card_id(conn, "Llanowar Elves")
    collection.add(conn, card_id=sol, quantity=1)
    collection.add(conn, card_id=elves, quantity=1)
    oid = conn.execute("SELECT oracle_id FROM cards WHERE id = ?", (sol,)).fetchone()[0]

    names = {
        c["card"]["name"] for c in suggest.suggest(conn, rates, color_identity="G")["candidates"]
    }
    assert "Sol Ring" in names

    conn.execute(
        "INSERT INTO suggestion_excludes (oracle_id, created_at) VALUES (?, '2026-12-31T00:00:00Z')",
        (oid,),
    )
    conn.commit()
    names = {
        c["card"]["name"] for c in suggest.suggest(conn, rates, color_identity="G")["candidates"]
    }
    assert "Sol Ring" not in names and "Llanowar Elves" in names


def test_change_printing_moves_the_copies(conn, rates):
    m10 = card_id(conn, "Lightning Bolt", "m10")
    clb = card_id(conn, "Lightning Bolt", "clb")
    row = collection.add(conn, card_id=m10, quantity=2, location="folder")
    moved = collection.change_printing(conn, row["id"], clb)
    assert moved["card_id"] == clb and moved["quantity"] == 2 and moved["location"] == "folder"
    assert collection.get_entry(conn, row["id"])["card_id"] == clb

    # A different card is refused.
    with pytest.raises(collection.CollectionError):
        collection.change_printing(conn, row["id"], card_id(conn, "Sol Ring"))


def test_selling_copies_removes_them_and_records_the_sale(conn, rates):
    bolt = card_id(conn, "Lightning Bolt", "m10")
    row = collection.add(conn, card_id=bolt, quantity=3)

    after = collection.sell(conn, row["id"], 1)
    assert after is not None and after["quantity"] == 2
    assert after["sold_quantity"] == 1 and after["sold_at"]

    after = collection.sell(conn, row["id"], 1)
    assert after["quantity"] == 1 and after["sold_quantity"] == 2

    # Selling the last copy removes the row entirely.
    assert collection.sell(conn, row["id"], 1) is None
    assert collection.get_entry(conn, row["id"]) is None
    assert collection.list_entries(conn)[1] == 0


def test_selling_more_than_owned_sells_what_is_left(conn):
    bolt = card_id(conn, "Lightning Bolt", "m10")
    row = collection.add(conn, card_id=bolt, quantity=2)
    assert collection.sell(conn, row["id"], 99) is None
    assert collection.get_entry(conn, row["id"]) is None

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


def test_selling_copies_removes_them_and_writes_the_sales_log(conn, rates):
    bolt = card_id(conn, "Lightning Bolt", "m10")
    row = collection.add(
        conn, card_id=bolt, quantity=3, location="folder", location_detail="Red folder"
    )
    oid = row["oracle_id"]

    first = collection.sell(conn, row["id"], 1, by="brendan", note="traded")
    assert first["entry"]["quantity"] == 2 and first["entry"]["sold_quantity"] == 1

    second = collection.sell(conn, row["id"], 1)
    assert second["entry"]["quantity"] == 1

    # Selling the last copy deletes the row but the sale is still on the log.
    third = collection.sell(conn, row["id"], 1)
    assert third["entry"] is None
    assert collection.get_entry(conn, row["id"]) is None

    log = collection.sales_log(conn, oracle_id=oid)
    assert [s["quantity"] for s in log] == [1, 1, 1]
    assert all(s["card_name"] == "Lightning Bolt" for s in log)
    assert log[-1]["sold_by"] == "brendan" and log[-1]["note"] == "traded"
    assert log[-1]["location"] == "folder" and log[-1]["location_detail"] == "Red folder"
    assert collection.list_entries(conn)[1] == 0


def test_printing_change_moves_only_the_copies_asked_for(conn):
    """One copy can change printing while the others stay — a deck slot is not disturbed."""
    from app import decks

    m10 = card_id(conn, "Lightning Bolt", "m10")
    clb = card_id(conn, "Lightning Bolt", "clb")
    row = collection.add(conn, card_id=m10, quantity=3, location="folder")
    deck_id = decks.create(conn, name="Burn", format_key="commander")
    decks.set_cards(conn, deck_id, [{"card_id": m10, "quantity": 1, "role": "main"}])

    moved = collection.change_printing(conn, row["id"], clb, quantity=1)
    assert moved["card_id"] == clb and moved["quantity"] == 1 and moved["location"] == "folder"

    source = collection.get_entry(conn, row["id"])
    assert source["card_id"] == m10 and source["quantity"] == 2

    # The deck still points at the printing it was built from.
    deck_cards = conn.execute(
        "SELECT card_id, quantity FROM deck_cards WHERE deck_id = ?", (deck_id,)
    ).fetchall()
    assert [(r["card_id"], r["quantity"]) for r in deck_cards] == [(m10, 1)]


def test_import_can_file_a_whole_batch(conn):
    from app.importers import csv as csv_import

    text = (
        "Name,Set code,Collector number,Quantity,Foil,Condition,Language\n"
        "Sol Ring,cmm,410,2,normal,near_mint,en\n"
        "Lightning Bolt,m10,146,1,normal,near_mint,en\n"
    )
    fmt, rows = csv_import.parse(text, "auto")
    from app import catalogue

    csv_import.resolve(conn, rows, catalogue.NameIndex())
    assert not [r for r in rows if r.problem]
    applied = csv_import.apply(
        conn, rows, fmt, location="folder", location_detail="Box 2, red folder"
    )
    assert applied["copies"] == 3
    filed = [r for r in conn.execute("SELECT location, location_detail FROM collection_entries")]
    assert {r["location"] for r in filed} == {"folder"}
    assert {r["location_detail"] for r in filed} == {"Box 2, red folder"}


def test_deleting_a_row_keeps_a_snapshot(conn):
    bolt = card_id(conn, "Lightning Bolt", "m10")
    row = collection.add(
        conn,
        card_id=bolt,
        quantity=2,
        location="folder",
        location_detail="Red folder, page 1",
        tags=["burn"],
        notes="mint",
    )
    assert collection.remove(conn, row["id"], by="brendan", note="duplicate row") is True
    assert collection.get_entry(conn, row["id"]) is None

    log = collection.deletions_log(conn, oracle_id=row["oracle_id"])
    assert len(log) == 1
    snap = log[0]
    assert (snap["card_name"], snap["set_code"], snap["collector_number"]) == (
        "Lightning Bolt",
        "m10",
        "146",
    )
    assert (snap["quantity"], snap["finish"], snap["condition"], snap["language"]) == (
        2,
        "nonfoil",
        "NM",
        "en",
    )
    assert snap["location"] == "folder" and snap["location_detail"] == "Red folder, page 1"
    assert snap["tags"] == "burn" and snap["notes"] == "mint"
    assert snap["reason"] == "deleted" and snap["deleted_by"] == "brendan"
    assert snap["note"] == "duplicate row" and snap["deleted_at"]


def test_every_disappearing_row_is_logged(conn):
    """quantity-zero, merge and selling out all leave a snapshot, with distinct reasons."""
    bolt = card_id(conn, "Lightning Bolt", "m10")
    zeroed = collection.add(conn, card_id=bolt, quantity=2, condition="LP")
    collection.update(conn, zeroed["id"], quantity=0)  # quantity-zero

    # A foil row folded into an existing non-foil row disappears by merging, not deleting.
    collection.add(conn, card_id=bolt, quantity=1)
    foil = collection.add(conn, card_id=bolt, quantity=1, finish="foil", condition="NM")
    merged = collection.update(conn, foil["id"], finish="nonfoil", condition="NM")
    assert merged["id"] != foil["id"]

    sold = collection.add(conn, card_id=card_id(conn, "Sol Ring"), quantity=1)
    collection.sell(conn, sold["id"], 1, by="brendan")  # sold out

    log = collection.deletions_log(conn)
    assert sorted(x["reason"] for x in log) == ["merged", "quantity-zero", "sold"]
    merged_snap = next(x for x in log if x["reason"] == "merged")
    assert merged_snap["finish"] == "foil" and "merged into entry" in (merged_snap["note"] or "")

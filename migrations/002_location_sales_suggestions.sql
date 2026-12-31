-- Where a copy physically lives, a record of sales, and cards that must never be suggested.
--
-- location:    '' = not recorded, otherwise one of the LOCATIONS the app offers (folder,
--              binder, box, trade). A column rather than a tag, so it filters in SQL and
--              cannot drift the way free text does. Folder is one option among them.
-- sold_at / sold_quantity: set when copies are recorded as sold. The row is deleted once its
--              quantity reaches zero; while copies remain, the last sale date and the running
--              sold count stay on the row.
-- suggestion_excludes: cards (by oracle_id, like deck_conflict_acks) that must never appear in
--              deck suggestions — a keeper, a card reserved for another deck, or one Brendan
--              simply does not want offered.

ALTER TABLE collection_entries ADD COLUMN location TEXT NOT NULL DEFAULT '';
ALTER TABLE collection_entries ADD COLUMN sold_at TEXT;
ALTER TABLE collection_entries ADD COLUMN sold_quantity INTEGER NOT NULL DEFAULT 0;

CREATE INDEX entries_location ON collection_entries(location);

CREATE TABLE suggestion_excludes (
  oracle_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  note TEXT
);

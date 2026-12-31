-- A log of every owned row that leaves the collection, whatever the reason.
--
-- sales already records money-changing exits. This records *every* disappearance — a manual
-- delete, a quantity set to zero, a row folded into another printing, and the row a sale
-- finally removes — with a full snapshot of the row as it was, so anything can be reconstructed
-- without reaching for a backup. Card name, set and collector number are denormalised on
-- purpose: a log must outlive the catalogue.

CREATE TABLE deletions (
  id INTEGER PRIMARY KEY,
  entry_id INTEGER,                 -- the collection_entries.id that disappeared
  card_id TEXT NOT NULL,
  oracle_id TEXT,
  card_name TEXT NOT NULL,
  set_code TEXT,
  collector_number TEXT,
  finish TEXT NOT NULL,
  condition TEXT NOT NULL,
  language TEXT NOT NULL,
  quantity INTEGER NOT NULL,
  location TEXT,
  location_detail TEXT,
  notes TEXT,
  tags TEXT,                        -- space-joined, as they were
  source TEXT,
  added_by TEXT,
  added_at TEXT,
  reason TEXT NOT NULL,             -- deleted | quantity-zero | merged | sold
  note TEXT,
  deleted_at TEXT NOT NULL,
  deleted_by TEXT
);

CREATE INDEX deletions_day ON deletions(deleted_at);
CREATE INDEX deletions_card ON deletions(card_id);
CREATE INDEX deletions_oracle ON deletions(oracle_id);

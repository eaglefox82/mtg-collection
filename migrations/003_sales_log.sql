-- Sales become a log of their own, and location gains a free-text detail.
--
-- sales: one row per sale, written when copies leave the collection, so selling the last copy
--        of a printing no longer loses the record. Card name, set and collector number are
--        denormalised into the row on purpose: the catalogue changes, a sales record must not.
-- location_detail: free text beside the location enum, e.g. "Red folder, page 1".

ALTER TABLE collection_entries ADD COLUMN location_detail TEXT;

CREATE TABLE sales (
  id INTEGER PRIMARY KEY,
  card_id TEXT NOT NULL,
  oracle_id TEXT,
  card_name TEXT NOT NULL,
  set_code TEXT,
  collector_number TEXT,
  finish TEXT NOT NULL,
  condition TEXT NOT NULL,
  language TEXT NOT NULL,
  location TEXT,
  location_detail TEXT,
  quantity INTEGER NOT NULL CHECK (quantity > 0),
  sold_at TEXT NOT NULL,
  sold_by TEXT,
  note TEXT
);

CREATE INDEX sales_card ON sales(card_id);
CREATE INDEX sales_oracle ON sales(oracle_id);
CREATE INDEX sales_day ON sales(sold_at);

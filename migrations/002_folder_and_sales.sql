-- Where a copy physically lives, and a record of copies that have left the collection.
--
-- in_folder: 1 when the copy is filed in a folder/binder, 0 when it is loose or elsewhere.
--            A flag rather than a tag, so it can be filtered and toggled in one click and
--            cannot drift the way free-text tags do.
-- sold_at:   set when a copy is recorded as sold. Sold copies are removed from the collection
--            (the row is deleted) once its quantity reaches zero; the column exists so a
--            quantity reduction can be attributed to a sale rather than a correction, and so
--            the last sale date survives on a row that still has copies left.

ALTER TABLE collection_entries ADD COLUMN in_folder INTEGER NOT NULL DEFAULT 0;
ALTER TABLE collection_entries ADD COLUMN sold_at TEXT;
ALTER TABLE collection_entries ADD COLUMN sold_quantity INTEGER NOT NULL DEFAULT 0;

CREATE INDEX entries_folder ON collection_entries(in_folder);

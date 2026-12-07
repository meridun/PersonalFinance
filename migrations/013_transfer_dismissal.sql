-- 013_transfer_dismissal: candidate pairs the owner dismissed as not a transfer (#63;
-- docs/Architecture.md, "Transfers").
--
-- `pf transfer candidates` suggests any two rows with opposite amounts in different accounts
-- within the window, so a coincidence (a card charge and an unrelated deposit of the same
-- amount) would be suggested on every run. `pf transfer dismiss` records the pair here and the
-- candidate search leaves it out before the bipartite graph is built, so it is gone from
-- unambiguous pairs and from ambiguous groups alike. `pf transfer undismiss` deletes the row.
-- Transaction rows, categories, tags and transfer_link are never changed by a dismissal.
--
-- The pair is unordered and stored once, in one canonical orientation: low_txn_id is the lower
-- txn id. No amount or date is stored. An explicit `pf transfer confirm` of a dismissed pair
-- still links it; the dismissal row then stays, inert while the pair is linked.
--
--   (a) transfer_dismissal_immutable (BEFORE UPDATE) refuses every update: undismissing is a
--       DELETE and dismissing again a new INSERT (the pattern of 005 (b)).
--
-- The UNIQUE index on (low_txn_id, high_txn_id) serves the candidate lookup. Deleting a
-- dismissed txn is refused by the foreign keys, as for a linked one. Forward-only: never edit
-- this file once applied.

CREATE TABLE transfer_dismissal (
  transfer_dismissal_id INTEGER PRIMARY KEY,
  low_txn_id            INTEGER NOT NULL REFERENCES txn(txn_id),
  high_txn_id           INTEGER NOT NULL REFERENCES txn(txn_id),
  created_at            TEXT NOT NULL,
  UNIQUE (low_txn_id, high_txn_id),
  CHECK (low_txn_id < high_txn_id)
) STRICT;

-- (a)
CREATE TRIGGER transfer_dismissal_immutable BEFORE UPDATE ON transfer_dismissal
BEGIN
  SELECT RAISE(ABORT, 'a transfer dismissal cannot change - undismiss it and dismiss again');
END;

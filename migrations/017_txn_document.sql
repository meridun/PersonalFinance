-- 017_txn_document: the FilingCabinet document, such as a receipt, behind a transaction
-- (#105; docs/Architecture.md, "Transaction documents"; docs/Architecture_Integrations.md,
-- FilingCabinet).
--
-- A reference is an external_ref row (001) with entity_type 'txn', entity_id the txn_id, system
-- 'filingcabinet', ref_kind 'sha256' and ref_value the document's lowercase sha256. A
-- transaction may hold several; the same document may back several transactions (one receipt
-- paid with two cards). No document bytes or paths are stored, and the hash is not verified
-- against FilingCabinet. txn_document_note adds an optional note to one reference (the
-- balance_document_note pattern of 011): at most one note per reference, never blank.
--
--   (a) external_ref_txn_document_target (BEFORE INSERT ON external_ref) refuses a
--       filingcabinet reference on a transaction that does not exist. Another system's txn
--       references are not checked here.
--   (b) txn_document_note_target (BEFORE INSERT) refuses a note whose external_ref row is
--       missing or is not a transaction's filingcabinet reference.
--   (c) txn_document_note_immutable (BEFORE UPDATE) refuses every update: a note is corrected
--       by detaching the reference and recording it again.
--   (d) txn_references_removed (AFTER DELETE ON txn) deletes the removed transaction's notes,
--       then its references of every system, in the same statement. Without it a reused txn_id
--       (INTEGER PRIMARY KEY, no AUTOINCREMENT) would inherit an orphan reference.
--
-- The engine enforces what the CHECK cannot: a note follows the transaction-note rules (trimmed,
-- no control or format characters, no run of 9 or more digits).
--
-- New table and triggers only: nothing is rebuilt or backfilled, and txn is untouched. Not
-- counted by `status`. Forward-only: never edit this file once applied.

CREATE TABLE txn_document_note (
  txn_document_note_id INTEGER PRIMARY KEY,
  external_ref_id      INTEGER NOT NULL UNIQUE REFERENCES external_ref(external_ref_id),
  note                 TEXT NOT NULL CHECK (length(trim(note)) > 0 AND length(note) <= 200),
  created_at           TEXT NOT NULL
) STRICT;

-- (a)
CREATE TRIGGER external_ref_txn_document_target BEFORE INSERT ON external_ref
WHEN NEW.entity_type = 'txn' AND NEW.system = 'filingcabinet'
 AND NOT EXISTS (SELECT 1 FROM txn WHERE txn_id = NEW.entity_id)
BEGIN
  SELECT RAISE(ABORT, 'a transaction document reference needs an existing transaction');
END;

-- (b)
CREATE TRIGGER txn_document_note_target BEFORE INSERT ON txn_document_note
WHEN NOT EXISTS (SELECT 1 FROM external_ref
                 WHERE external_ref_id = NEW.external_ref_id
                   AND entity_type = 'txn' AND system = 'filingcabinet')
BEGIN
  SELECT RAISE(ABORT, 'a transaction document note needs a transaction document reference');
END;

-- (c)
CREATE TRIGGER txn_document_note_immutable BEFORE UPDATE ON txn_document_note
BEGIN
  SELECT RAISE(ABORT, 'a transaction document note never changes - detach and record again');
END;

-- (d)
CREATE TRIGGER txn_references_removed AFTER DELETE ON txn
BEGIN
  DELETE FROM txn_document_note
   WHERE external_ref_id IN (SELECT external_ref_id FROM external_ref
                             WHERE entity_type = 'txn' AND entity_id = OLD.txn_id);
  DELETE FROM external_ref WHERE entity_type = 'txn' AND entity_id = OLD.txn_id;
END;

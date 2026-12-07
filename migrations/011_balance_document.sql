-- 011_balance_document: the FilingCabinet document behind a hand-entered or backfilled balance
-- (docs/Architecture.md, "Balance snapshots"; docs/Architecture_Integrations.md, FilingCabinet).
--
-- A reference is an external_ref row (001) with entity_type 'balance_snapshot', entity_id the
-- balance_snapshot_id, system 'filingcabinet', ref_kind 'sha256' and ref_value the document's
-- lowercase sha256. A balance may hold several; the same document may back several balances.
-- No document bytes or paths are stored, and the hash is not verified against FilingCabinet.
-- balance_document_note adds an optional note to one reference (the account_rebind pattern of
-- 006): external_ref_id is that reference, at most one note per reference, never blank.
--
--   (a) external_ref_balance_snapshot_source (BEFORE INSERT ON external_ref) refuses a
--       balance_snapshot reference unless that snapshot exists and is 'manual' or 'backfill':
--       a 'statement' balance's document is its import batch's.
--   (b) balance_document_note_target (BEFORE INSERT) refuses a note whose external_ref row is
--       missing or is not a balance_snapshot reference.
--   (c) balance_document_note_immutable (BEFORE UPDATE) refuses every update: a note is
--       corrected by detaching the reference and attaching it again.
--   (d) balance_snapshot_documents_removed (AFTER DELETE ON balance_snapshot) deletes the
--       removed snapshot's notes, then its references, in the same statement. Without it a
--       reused balance_snapshot_id (INTEGER PRIMARY KEY, no AUTOINCREMENT) would inherit an
--       orphan reference.
--
-- New table only: nothing is rebuilt or backfilled. Not counted by `status`.

CREATE TABLE balance_document_note (
  balance_document_note_id INTEGER PRIMARY KEY,
  external_ref_id          INTEGER NOT NULL UNIQUE REFERENCES external_ref(external_ref_id),
  note                     TEXT NOT NULL CHECK (length(trim(note)) > 0),
  created_at               TEXT NOT NULL
) STRICT;

-- (a)
CREATE TRIGGER external_ref_balance_snapshot_source BEFORE INSERT ON external_ref
WHEN NEW.entity_type = 'balance_snapshot'
 AND NOT EXISTS (SELECT 1 FROM balance_snapshot
                 WHERE balance_snapshot_id = NEW.entity_id
                   AND source IN ('manual', 'backfill'))
BEGIN
  SELECT RAISE(ABORT, 'a balance document reference needs a manual or backfill balance');
END;

-- (b)
CREATE TRIGGER balance_document_note_target BEFORE INSERT ON balance_document_note
WHEN NOT EXISTS (SELECT 1 FROM external_ref
                 WHERE external_ref_id = NEW.external_ref_id
                   AND entity_type = 'balance_snapshot')
BEGIN
  SELECT RAISE(ABORT, 'a balance document note needs a balance document reference');
END;

-- (c)
CREATE TRIGGER balance_document_note_immutable BEFORE UPDATE ON balance_document_note
BEGIN
  SELECT RAISE(ABORT, 'a balance document note never changes - detach and attach again');
END;

-- (d)
CREATE TRIGGER balance_snapshot_documents_removed AFTER DELETE ON balance_snapshot
BEGIN
  DELETE FROM balance_document_note
   WHERE external_ref_id IN (SELECT external_ref_id FROM external_ref
                             WHERE entity_type = 'balance_snapshot'
                               AND entity_id = OLD.balance_snapshot_id);
  DELETE FROM external_ref
   WHERE entity_type = 'balance_snapshot' AND entity_id = OLD.balance_snapshot_id;
END;

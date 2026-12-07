-- 012_import_batch_account: one statement document may hold statements for several accounts
-- (#58), so an agent extraction's batch identity becomes (document sha256, account).
--
-- What changes on import_batch:
--   * account_id: the account the batch was imported into. Nullable, because a batch from
--     before this migration whose account cannot be derived keeps NULL (unknown).
--   * Identity: a file format (ofx, qfx, csv, ...) keeps one batch per source_sha256; an
--     extraction is one batch per (source_sha256, account_id), and must name its account.
--
-- Why a table rebuild: 001_init declares source_sha256 UNIQUE inline, and SQLite cannot drop
-- that constraint (its autoindex is undroppable), so the table is recreated. 002_owner's
-- header explains why the runner never rebuilt a table: DROP TABLE of a table that txn and
-- balance_snapshot reference fails with foreign keys on, and the pragma is a no-op inside the
-- runner's transaction. The directive line below opts this one file into db.migrate's checked
-- rebuild path: foreign keys off for the script, then PRAGMA foreign_key_check must find no
-- violation before the commit, or the whole migration rolls back. Every other migration still
-- runs with foreign keys on. import_batch_id values are kept, so every txn, balance_snapshot
-- and external_ref (FilingCabinet reference) link stays valid. No trigger or view referenced
-- import_batch before this file (001-011), so nothing else is recreated.
--
-- Backfill of account_id: the single distinct txn.account_id of the batch; else the single
-- distinct balance_snapshot.account_id recorded by the batch; else NULL (a batch with no rows,
-- e.g. every row was a duplicate). Forward-only: never edit this file once applied.
-- pf:foreign-keys-off

CREATE TABLE import_batch_new (
  import_batch_id   INTEGER PRIMARY KEY,
  source_sha256     TEXT NOT NULL,             -- the source file's sha256; identity below
  format            TEXT NOT NULL,             -- e.g. 'csv', 'ofx', 'qfx', 'extraction'; no
                                               -- CHECK, so a new importer needs no migration
  original_filename TEXT,
  imported_at       TEXT NOT NULL,
  account_id        INTEGER REFERENCES account(account_id)  -- NULL: legacy, account unknown
) STRICT;

INSERT INTO import_batch_new
  (import_batch_id, source_sha256, format, original_filename, imported_at, account_id)
SELECT b.import_batch_id, b.source_sha256, b.format, b.original_filename, b.imported_at,
       CASE
         WHEN (SELECT COUNT(DISTINCT t.account_id) FROM txn t
               WHERE t.import_batch_id = b.import_batch_id) = 1
           THEN (SELECT MIN(t.account_id) FROM txn t
                 WHERE t.import_batch_id = b.import_batch_id)
         WHEN (SELECT COUNT(DISTINCT s.account_id) FROM balance_snapshot s
               WHERE s.import_batch_id = b.import_batch_id) = 1
           THEN (SELECT MIN(s.account_id) FROM balance_snapshot s
                 WHERE s.import_batch_id = b.import_batch_id)
       END
FROM import_batch b;

DROP TABLE import_batch;
ALTER TABLE import_batch_new RENAME TO import_batch;

-- A file format: re-importing the same file is detectable, whatever the account.
CREATE UNIQUE INDEX idx_import_batch_file_identity ON import_batch(source_sha256)
WHERE format <> 'extraction';
-- An agent extraction: one batch per document and account.
CREATE UNIQUE INDEX idx_import_batch_extraction_identity
ON import_batch(source_sha256, account_id) WHERE format = 'extraction';

CREATE TRIGGER import_batch_extraction_account_required BEFORE INSERT ON import_batch
WHEN NEW.format = 'extraction' AND NEW.account_id IS NULL
BEGIN
  SELECT RAISE(ABORT, 'an extraction import_batch needs its account_id');
END;

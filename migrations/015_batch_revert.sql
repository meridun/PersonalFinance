-- 015_batch_revert: let `pf batch revert` remove a statement balance together with its import
-- batch (#97; docs/Architecture.md, "Reverting a batch").
--
-- 008 (c) balance_snapshot_statement_kept refuses every DELETE of a 'statement' row, and a
-- statement balance references the import batch that recorded it, so a revert could never
-- remove the batch. The trigger is recreated under the same name with the same message, now
-- refusing the delete unless the row's import batch is already gone:
--
--   (a) balance_snapshot_statement_kept (BEFORE DELETE) refuses deleting a 'statement' row
--       whose import_batch_id is NULL or names an import_batch row that still exists.
--
-- With foreign keys on, an import_batch row cannot be deleted while a balance_snapshot row
-- references it, except inside a transaction with PRAGMA defer_foreign_keys=ON, which checks
-- at COMMIT; that is the revert's transaction (personalfinance/ledger.py,
-- revert_import_batch), which deletes the batch row and then its statement balances. Every
-- other delete of a statement balance (`pf balance remove`, a direct DELETE) stays refused.
-- 011 (d) still deletes the removed snapshot's document references. No table changes, and
-- foreign keys stay on for this file. Forward-only: never edit this file once applied.

DROP TRIGGER balance_snapshot_statement_kept;

-- (a)
CREATE TRIGGER balance_snapshot_statement_kept BEFORE DELETE ON balance_snapshot
WHEN OLD.source = 'statement'
 AND (OLD.import_batch_id IS NULL
      OR EXISTS (SELECT 1 FROM import_batch WHERE import_batch_id = OLD.import_batch_id))
BEGIN
  SELECT RAISE(ABORT, 'a statement balance snapshot cannot be removed');
END;

-- 008_balance_snapshot: what an account was worth on a date (docs/Architecture.md, "Schema").
--
-- A balance snapshot is a stored record, never derived from transactions and never creating or
-- changing one. Each row says: account_id held balance_minor (INTEGER minor units, ledger
-- sign - a card balance owed is negative) at the end of as_of (an ISO-8601 date), according
-- to source:
--
--   * 'statement' - the ledger balance an imported statement stated (OFX/QFX LEDGERBAL, or an
--     agent extraction's closing balance); import_batch_id is the batch that recorded it.
--   * 'manual'    - entered by the owner (`pf balance add`).
--   * 'backfill'  - from a historical balance file (a later issue writes it).
--
-- The source values are checked in Python (personalfinance/balances.py), not by a CHECK list,
-- so a later source needs no table rebuild. At most one row per (account, date, source).
--
--   (a) balance_snapshot_insert_guard (BEFORE INSERT) refuses a taken id or a taken
--       (account_id, as_of, source) key. Doing it here also refuses INSERT OR REPLACE /
--       REPLACE INTO / upserts, whose implicit delete would otherwise overwrite a stored
--       balance silently (the pattern of 003 (d) and 005 (a)).
--   (b) balance_snapshot_immutable (BEFORE UPDATE) refuses every update: a correction is a
--       removal and a new insert.
--   (c) balance_snapshot_statement_kept (BEFORE DELETE) refuses deleting a 'statement' row;
--       only 'manual' and 'backfill' rows can be removed (`pf balance remove`).
--
-- A new table only: nothing is rebuilt or backfilled, and txn is untouched. The UNIQUE key's
-- prefix serves per-account lookups, so there is no further index. Not counted by `status`.

CREATE TABLE balance_snapshot (
  balance_snapshot_id INTEGER PRIMARY KEY,
  account_id          INTEGER NOT NULL REFERENCES account(account_id),
  as_of               TEXT NOT NULL CHECK (date(as_of) IS NOT NULL AND date(as_of) = as_of),
  balance_minor       INTEGER NOT NULL,
  source              TEXT NOT NULL CHECK (length(trim(source)) > 0),
  import_batch_id     INTEGER REFERENCES import_batch(import_batch_id),
  created_at          TEXT NOT NULL,
  CHECK (import_batch_id IS NULL OR source = 'statement'),
  UNIQUE (account_id, as_of, source)
) STRICT;

-- (a)
CREATE TRIGGER balance_snapshot_insert_guard BEFORE INSERT ON balance_snapshot
WHEN EXISTS (SELECT 1 FROM balance_snapshot
             WHERE balance_snapshot_id = NEW.balance_snapshot_id
                OR (account_id = NEW.account_id AND as_of = NEW.as_of
                    AND source = NEW.source))
BEGIN
  SELECT RAISE(ABORT, 'UNIQUE constraint failed: balance_snapshot (never replaced)');
END;

-- (b)
CREATE TRIGGER balance_snapshot_immutable BEFORE UPDATE ON balance_snapshot
BEGIN
  SELECT RAISE(ABORT, 'a balance snapshot never changes - remove it and add it again');
END;

-- (c)
CREATE TRIGGER balance_snapshot_statement_kept BEFORE DELETE ON balance_snapshot
WHEN OLD.source = 'statement'
BEGIN
  SELECT RAISE(ABORT, 'a statement balance snapshot cannot be removed');
END;

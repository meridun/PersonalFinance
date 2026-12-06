-- 009_investment: what an investment-statement transaction was (docs/Architecture.md, "Schema").
--
-- A side table beside txn, one row per txn that an investment statement (OFX/QFX INVSTMTRS)
-- imported, and no row for any other txn. Each row says what the entry was:
--
--   * action    - 'buy' | 'sell' | 'reinvest' | 'income' | 'expense' | 'cash'. The values are
--                 checked in Python (personalfinance/importer.py), not by a CHECK list, so a
--                 later action needs no table rebuild (the pattern of 008's source).
--   * internal  - 1 when the entry only moves money between cash and holdings inside the
--                 account (a buy, a sell, a reinvestment); reports leave those rows out of
--                 spending and cash flow. 0 for contributions, withdrawals, income and fees.
--   * units_text, unit_price_text - the entry's UNITS and UNITPRICE exactly as the file wrote
--                 them (sanitised decimal text, or NULL). Opaque: never REAL and never used in
--                 arithmetic; a later stage reads them without a re-import.
--
--   (a) txn_investment_immutable (BEFORE UPDATE) refuses every update: the row records what the
--       file said.
--
-- Only investment imports write it. A new table only: nothing is rebuilt or backfilled, and txn
-- is untouched, so no existing transaction or report result changes. Not counted by `status`.

CREATE TABLE txn_investment (
  txn_id          INTEGER PRIMARY KEY REFERENCES txn(txn_id),
  action          TEXT NOT NULL CHECK (length(trim(action)) > 0),
  internal        INTEGER NOT NULL CHECK (internal IN (0, 1)),
  units_text      TEXT,
  unit_price_text TEXT,
  created_at      TEXT NOT NULL
) STRICT;

-- (a)
CREATE TRIGGER txn_investment_immutable BEFORE UPDATE ON txn_investment
BEGIN
  SELECT RAISE(ABORT, 'an investment transaction record never changes');
END;

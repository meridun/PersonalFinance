-- 010_account_group: account groups for the net-worth report, and valuation-only accounts
-- (docs/Architecture.md, "Schema").
--
--   * account_group  - an owner-defined group name (for example 'liquid', 'property'), or NULL
--                      for the account type's default group. The defaults live in Python
--                      (personalfinance/accounts.py, DEFAULT_GROUPS), so changing one needs no
--                      migration. A blank name is refused.
--   * valuation_only - 1 for an account that is only valued, never transacted (a house, a car):
--                      it holds no transactions and takes only 'manual' and 'backfill' balance
--                      snapshots. It keeps an existing account type (for example 'other').
--
-- Like 002, nothing is rebuilt (see 002's header for why): both columns are added in place, and
-- the valuation-only rules are kept by the triggers below. 001-009 and their triggers are
-- untouched, and no existing row changes: every account gets account_group NULL and
-- valuation_only 0.
--
--   (a) txn_valuation_only_insert (BEFORE INSERT ON txn) refuses a transaction in a
--       valuation-only account. This also covers REPLACE and upserts.
--   (b) txn_valuation_only_account_update (BEFORE UPDATE OF account_id ON txn) refuses moving a
--       transaction into a valuation-only account.
--   (c) account_valuation_only_set (BEFORE UPDATE OF valuation_only ON account) refuses setting
--       the flag on an account that has any transaction or any 'statement' balance snapshot.
--   (d) account_valuation_only_insert (BEFORE INSERT ON account) refuses a valuation-only account
--       row whose account_id already has a transaction or a 'statement' snapshot: a REPLACE
--       over an existing account, or rows left behind under deferred foreign keys (as 003 (a)).
--   (e) balance_snapshot_valuation_only_source (BEFORE INSERT ON balance_snapshot) refuses any
--       source but 'manual' and 'backfill' on a valuation-only account.

ALTER TABLE account ADD COLUMN account_group TEXT
  CHECK (account_group IS NULL OR length(trim(account_group)) > 0);
ALTER TABLE account ADD COLUMN valuation_only INTEGER NOT NULL DEFAULT 0
  CHECK (valuation_only IN (0, 1));

-- (a)
CREATE TRIGGER txn_valuation_only_insert BEFORE INSERT ON txn
WHEN EXISTS (SELECT 1 FROM account WHERE account_id = NEW.account_id AND valuation_only = 1)
BEGIN
  SELECT RAISE(ABORT, 'a valuation-only account holds no transactions');
END;

-- (b)
CREATE TRIGGER txn_valuation_only_account_update BEFORE UPDATE OF account_id ON txn
WHEN EXISTS (SELECT 1 FROM account WHERE account_id = NEW.account_id AND valuation_only = 1)
BEGIN
  SELECT RAISE(ABORT, 'a valuation-only account holds no transactions');
END;

-- (c)
CREATE TRIGGER account_valuation_only_set BEFORE UPDATE OF valuation_only ON account
WHEN NEW.valuation_only = 1 AND OLD.valuation_only = 0
 AND (EXISTS (SELECT 1 FROM txn WHERE account_id = NEW.account_id)
      OR EXISTS (SELECT 1 FROM balance_snapshot
                 WHERE account_id = NEW.account_id AND source = 'statement'))
BEGIN
  SELECT RAISE(ABORT, 'a valuation-only account holds no transactions or statement balances');
END;

-- (d)
CREATE TRIGGER account_valuation_only_insert BEFORE INSERT ON account
WHEN NEW.valuation_only = 1
 AND (EXISTS (SELECT 1 FROM txn WHERE account_id = NEW.account_id)
      OR EXISTS (SELECT 1 FROM balance_snapshot
                 WHERE account_id = NEW.account_id AND source = 'statement'))
BEGIN
  SELECT RAISE(ABORT, 'a valuation-only account holds no transactions or statement balances');
END;

-- (e)
CREATE TRIGGER balance_snapshot_valuation_only_source BEFORE INSERT ON balance_snapshot
WHEN NEW.source NOT IN ('manual', 'backfill')
 AND EXISTS (SELECT 1 FROM account WHERE account_id = NEW.account_id AND valuation_only = 1)
BEGIN
  SELECT RAISE(ABORT, 'a valuation-only account takes only manual or backfill balances');
END;

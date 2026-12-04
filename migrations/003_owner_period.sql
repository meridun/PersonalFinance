-- 003_owner_period: an account's owner can change on a date (docs/Architecture.md, "Owners").
--
-- One real account stays one app account (import binding and dedup depend on it), but it can
-- change hands: from a date on, it holds someone else's money. account_owner_period records who
-- owned the account from which date. It is the source of truth; account.owner_id (002) stays and
-- is maintained here as the CURRENT owner, the owner of the account's latest period.
--
--   * Every account has an initial period whose effective_from is the sentinel '0001-01-01'
--     ("from the beginning"). This file creates one for every existing account, with its
--     current owner.
--   * A transaction's owner is derived, never stored: txn.owner_override_id when set, else the
--     owner of the account's period with the greatest effective_from <= posted_on (a date
--     before the sentinel, which 001 allows, counts as the beginning). A
--     transaction posted ON a boundary date belongs to the new owner; the override is the
--     escape hatch for exceptions. The txn_owner view is the one implementation of that rule.
--
-- Like 002, nothing is rebuilt (see 002's header): txn gains a nullable column in place, and the
-- invariants (every account has an initial period; account.owner_id equals its latest period's
-- owner) are kept by the triggers below. They are tested against the raw-SQL writes listed in
-- tests/test_owner_period.py (REPLACE, upserts, UPDATE OR REPLACE, deletes, deferred foreign
-- keys, recursive_triggers on and off); with foreign keys off, nothing is guaranteed.
--
--   (a) account_new_initial_period (AFTER INSERT ON account) creates the initial period of a
--       new account from its owner_id, so a raw INSERT INTO account (..., owner_id) still
--       works. If periods for that account_id already exist (a REPLACE rewriting the row in
--       place, or periods left behind by a deleted account under deferred foreign keys), it
--       creates nothing: it refuses them if there is no initial period among them, and refuses
--       an owner_id that differs from the latest period's.
--   (b) account_owner_matches_period (BEFORE UPDATE OF owner_id ON account) refuses any
--       owner_id other than the latest period's. This covers plain UPDATE, UPDATE OR REPLACE
--       and the DO UPDATE branch of an upsert, so account.owner_id can only follow the periods.
--   (c) account_id_immutable (BEFORE UPDATE ON account) refuses renumbering an account, which
--       would otherwise detach it from its periods (and, with UPDATE OR REPLACE, take over
--       another account's periods). It is deliberately not "UPDATE OF account_id": such a
--       trigger does not fire when the key is changed through an alias (rowid, _rowid_, oid).
--   (d) account_owner_period_account_exists and account_owner_period_insert_guard (BEFORE
--       INSERT) refuse a period for an account that does not exist (not left to a possibly
--       deferred foreign key), and a period whose id or (account_id, effective_from) is
--       already taken. Duplicates are rejected anyway; doing it here also refuses INSERT OR
--       REPLACE / REPLACE INTO / upserts, whose implicit deletes would fire no delete trigger
--       while recursive_triggers is off. With (e) a period row is never removed except by an
--       explicit DELETE, which always fires (g).
--   (e) account_owner_period_key_immutable (BEFORE UPDATE) refuses changing a period's id,
--       account_id or effective_from; only owner_id (and created_at) may change. Moving a
--       boundary is a delete plus an insert.
--   (f) account_owner_period_sync_{insert,update,delete} (AFTER each change) set the account's
--       owner_id to its latest period's owner, which (b) accepts because the change is already
--       visible.
--   (g) account_owner_period_initial_kept (BEFORE DELETE) refuses deleting an initial period
--       while its account exists. An account can therefore be deleted only under PRAGMA
--       defer_foreign_keys: delete the account, then all its periods, in one transaction. Any
--       period left behind fails the deferred foreign key check at COMMIT, unless an account
--       with that id is inserted again, which (a) checks.
-- None of these triggers fires itself, so recursive_triggers on or off makes no difference to
-- them; with it on, a REPLACE-delete would additionally fire (g), and (d) prevents those anyway.

CREATE TABLE account_owner_period (
  account_owner_period_id INTEGER PRIMARY KEY,
  account_id              INTEGER NOT NULL REFERENCES account(account_id),
  owner_id                INTEGER NOT NULL REFERENCES owner(owner_id),
  effective_from          TEXT NOT NULL
                            CHECK (date(effective_from) IS NOT NULL
                                   AND date(effective_from) = effective_from
                                   AND effective_from >= '0001-01-01'),
  created_at              TEXT NOT NULL,
  UNIQUE (account_id, effective_from)
) STRICT;
CREATE INDEX idx_account_owner_period_owner ON account_owner_period(owner_id);

INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at)
SELECT account_id, owner_id, '0001-01-01', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
FROM account ORDER BY account_id;

-- (a)
CREATE TRIGGER account_new_initial_period AFTER INSERT ON account
BEGIN
  SELECT RAISE(ABORT, 'owner periods exist for this account_id but none is the initial period')
  WHERE EXISTS (SELECT 1 FROM account_owner_period WHERE account_id = NEW.account_id)
    AND NOT EXISTS (SELECT 1 FROM account_owner_period
                    WHERE account_id = NEW.account_id AND effective_from = '0001-01-01');
  INSERT INTO account_owner_period (account_id, owner_id, effective_from, created_at)
  SELECT NEW.account_id, NEW.owner_id, '0001-01-01', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
  WHERE NOT EXISTS (SELECT 1 FROM account_owner_period WHERE account_id = NEW.account_id);
  SELECT RAISE(ABORT, 'account.owner_id must equal the owner of the latest owner period')
  WHERE NEW.owner_id IS NOT (SELECT owner_id FROM account_owner_period
                             WHERE account_id = NEW.account_id
                             ORDER BY effective_from DESC LIMIT 1);
END;

-- (b)
CREATE TRIGGER account_owner_matches_period BEFORE UPDATE OF owner_id ON account
WHEN NEW.owner_id IS NOT (SELECT owner_id FROM account_owner_period
                          WHERE account_id = NEW.account_id
                          ORDER BY effective_from DESC LIMIT 1)
BEGIN
  SELECT RAISE(ABORT, 'account.owner_id must equal the owner of the latest owner period');
END;

-- (c)
CREATE TRIGGER account_id_immutable BEFORE UPDATE ON account
WHEN NEW.account_id IS NOT OLD.account_id
BEGIN
  SELECT RAISE(ABORT, 'account.account_id cannot change');
END;

-- (d)
CREATE TRIGGER account_owner_period_account_exists BEFORE INSERT ON account_owner_period
WHEN NOT EXISTS (SELECT 1 FROM account WHERE account_id = NEW.account_id)
BEGIN
  SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed: no account for this owner period');
END;

CREATE TRIGGER account_owner_period_insert_guard BEFORE INSERT ON account_owner_period
WHEN EXISTS (SELECT 1 FROM account_owner_period
             WHERE account_owner_period_id = NEW.account_owner_period_id
                OR (account_id = NEW.account_id AND effective_from = NEW.effective_from))
BEGIN
  SELECT RAISE(ABORT, 'UNIQUE constraint failed: account_owner_period (never replaced)');
END;

-- (e)
CREATE TRIGGER account_owner_period_key_immutable BEFORE UPDATE ON account_owner_period
WHEN NEW.account_owner_period_id IS NOT OLD.account_owner_period_id
  OR NEW.account_id IS NOT OLD.account_id
  OR NEW.effective_from IS NOT OLD.effective_from
BEGIN
  SELECT RAISE(ABORT, 'an owner period''s account and effective_from cannot change');
END;

-- (f)
CREATE TRIGGER account_owner_period_sync_insert AFTER INSERT ON account_owner_period
BEGIN
  UPDATE account SET owner_id = (SELECT owner_id FROM account_owner_period
                                 WHERE account_id = NEW.account_id
                                 ORDER BY effective_from DESC LIMIT 1)
  WHERE account_id = NEW.account_id;
END;

CREATE TRIGGER account_owner_period_sync_update AFTER UPDATE ON account_owner_period
BEGIN
  UPDATE account SET owner_id = (SELECT owner_id FROM account_owner_period
                                 WHERE account_id = NEW.account_id
                                 ORDER BY effective_from DESC LIMIT 1)
  WHERE account_id = NEW.account_id;
END;

CREATE TRIGGER account_owner_period_sync_delete AFTER DELETE ON account_owner_period
BEGIN
  UPDATE account SET owner_id = (SELECT owner_id FROM account_owner_period
                                 WHERE account_id = OLD.account_id
                                 ORDER BY effective_from DESC LIMIT 1)
  WHERE account_id = OLD.account_id;
END;

-- (g)
CREATE TRIGGER account_owner_period_initial_kept BEFORE DELETE ON account_owner_period
WHEN OLD.effective_from = '0001-01-01'
 AND EXISTS (SELECT 1 FROM account WHERE account_id = OLD.account_id)
BEGIN
  SELECT RAISE(ABORT, 'an account''s initial owner period cannot be deleted');
END;

-- Per-transaction owner override (NULL = derive from the account's owner periods).
ALTER TABLE txn ADD COLUMN owner_override_id INTEGER REFERENCES owner(owner_id);
CREATE INDEX idx_txn_owner_override ON txn(owner_override_id);

-- The derived owner of every transaction (see the header).
CREATE VIEW txn_owner AS
SELECT t.txn_id,
       COALESCE(t.owner_override_id,
                (SELECT p.owner_id FROM account_owner_period p
                 WHERE p.account_id = t.account_id
                   AND p.effective_from <= max(t.posted_on, '0001-01-01')
                 ORDER BY p.effective_from DESC LIMIT 1)) AS owner_id,
       t.owner_override_id IS NOT NULL AS owner_overridden
FROM txn t;

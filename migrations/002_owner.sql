-- 002_owner: owners (entities) as a first-class table; every account has exactly one owner
-- (docs/Architecture.md, "Owners").
--
-- One install may track accounts that hold money for someone other than the primary user.
-- Totals are per owner, so every account must name its owner. A default owner, 'Primary', is
-- created here and every existing account is assigned to it; the install can rename it with
-- `pf owner rename`.
--
-- Why ADD COLUMN + triggers and not a table rebuild: the runner (db.migrate) applies each file
-- inside one BEGIN ... COMMIT on a connection with PRAGMA foreign_keys=ON, and that pragma is
-- a no-op inside a transaction. A rebuild (create account_new, copy, DROP account, rename)
-- therefore cannot run safely: DROP TABLE account with foreign keys on is an implicit DELETE
-- that txn.account_id still references, so it fails (and defer_foreign_keys does not help,
-- because the violations recorded by the drop are never cleared by the rename). Turning foreign
-- keys off for migrations would weaken every future migration. So the column is added in place
-- (SQLite requires an added REFERENCES column to default to NULL), backfilled, and the NOT NULL
-- rule is enforced by the two triggers below, which reject a NULL owner on INSERT and UPDATE
-- exactly as a NOT NULL constraint would. The table stays STRICT and keeps every 001 constraint
-- and index, because it is never recreated.

CREATE TABLE owner (
  owner_id   INTEGER PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
  is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
  created_at TEXT NOT NULL
) STRICT;
-- At most one default owner (the one `pf account add` uses when --owner is omitted).
CREATE UNIQUE INDEX idx_owner_one_default ON owner(is_default) WHERE is_default = 1;

INSERT INTO owner (name, is_default, created_at)
VALUES ('Primary', 1, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));

ALTER TABLE account ADD COLUMN owner_id INTEGER REFERENCES owner(owner_id);
UPDATE account SET owner_id = (SELECT owner_id FROM owner WHERE is_default = 1);
CREATE INDEX idx_account_owner ON account(owner_id);

-- account.owner_id is NOT NULL in effect (see the header for why it is not declared so).
CREATE TRIGGER account_owner_required_insert BEFORE INSERT ON account
WHEN NEW.owner_id IS NULL
BEGIN
  SELECT RAISE(ABORT, 'NOT NULL constraint failed: account.owner_id');
END;

CREATE TRIGGER account_owner_required_update BEFORE UPDATE OF owner_id ON account
WHEN NEW.owner_id IS NULL
BEGIN
  SELECT RAISE(ABORT, 'NOT NULL constraint failed: account.owner_id');
END;

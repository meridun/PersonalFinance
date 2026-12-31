-- 018_unsettled_charge: a purchase the owner writes down before its transaction is imported,
-- matched to that transaction later (#136; docs/Architecture.md, "Unsettled charges").
--
-- A charge is never a txn row, and no report, balance, dedup or reconciliation query reads these
-- tables, so posted figures cannot change. Its state is derived, never stored: a charge with a
-- charge_match row is `posted`, any other is `recorded`. (A later migration can add the bank's
-- `pending` items in a table of their own that points at a charge, without rewriting one.)
--
--   * charge is one purchase: a date, a signed non-zero amount in integer minor units (positive =
--     into the account, negative = out), a currency, a description and, all optional, the account
--     it was paid from, a category and a note. Without an account it has no owner.
--   * charge_tag, charge_part, charge_part_tag and charge_document_note mirror txn_tag, txn_part
--     (016), txn_part_tag and txn_document_note (017); a charge's tags and parts are the
--     owner's, so there is no source or rule column.
--   * A receipt or a retailer order on a charge is an external_ref row (001) with entity_type
--     'charge' and the same system, ref_kind and ref_value as a transaction's.
--   * charge_match is one confirmed match: at most one transaction per charge and one charge per
--     transaction. The engine copies the details to the transaction and the charge keeps its own
--     copy, so deleting the row returns the charge to `recorded` complete.
--   * charge_owner (view) is the account's owner on the charge date, by the period rule of
--     txn_owner (003); NULL without an account.
--
--   (a) charge_match_insert_guard (BEFORE INSERT) refuses a match unless both rows exist, with
--       the same currency and sign, neither amount zero, the charge's account (when set) the
--       transaction's, and the transaction not an internal investment row; and refuses a side
--       that is already matched, which also stops REPLACE from taking over a match.
--   (b) charge_match_immutable (BEFORE UPDATE) refuses every update: a match is deleted and made
--       again.
--   (c) charge_matched_frozen (BEFORE UPDATE ON charge) refuses every update of a matched charge.
--       The engine enforces the same for its tags, parts and references.
--   (d) external_ref_charge_target (BEFORE INSERT ON external_ref) refuses a reference, of any
--       system, on a charge that does not exist.
--   (e) charge_document_note_target and charge_document_note_immutable are 017's (b) and (c).
--   (f) charge_references_removed (AFTER DELETE ON charge) is 017's (d).
--
-- Deleting a matched transaction or charge without deleting the match first fails its foreign
-- key, so a forgotten path cannot lose a match silently.
--
-- The engine enforces what the CHECKs cannot: the parts of a charge sum exactly to its amount,
-- the currency is the account's when there is one, a charge is not dated in the future, and text
-- follows the transaction-note rules (trimmed, no control or format characters, no run of 9 or
-- more digits).
--
-- New tables, triggers and a view only: nothing is rebuilt or backfilled, and txn is untouched.
-- No new table is counted by `status` (its external_ref count does include a charge's
-- references). Forward-only: never edit this file once applied.

CREATE TABLE charge (
  charge_id    INTEGER PRIMARY KEY,
  account_id   INTEGER REFERENCES account(account_id),
  charged_on   TEXT NOT NULL
                 CHECK (date(charged_on) IS NOT NULL AND date(charged_on) = charged_on),
  amount_minor INTEGER NOT NULL CHECK (amount_minor <> 0),
  currency     TEXT NOT NULL CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
  description  TEXT NOT NULL CHECK (length(trim(description)) > 0 AND length(description) <= 200),
  category_id  INTEGER REFERENCES category(category_id),
  note         TEXT CHECK (note IS NULL OR length(note) BETWEEN 1 AND 200),
  created_at   TEXT NOT NULL
) STRICT;

CREATE TABLE charge_tag (
  charge_id  INTEGER NOT NULL REFERENCES charge(charge_id),
  tag_id     INTEGER NOT NULL REFERENCES tag(tag_id),
  created_at TEXT NOT NULL,
  PRIMARY KEY (charge_id, tag_id)
) STRICT;

CREATE TABLE charge_part (
  charge_part_id INTEGER PRIMARY KEY,
  charge_id      INTEGER NOT NULL REFERENCES charge(charge_id),
  position       INTEGER NOT NULL CHECK (position BETWEEN 1 AND 500),
  amount_minor   INTEGER NOT NULL CHECK (amount_minor <> 0),
  category_id    INTEGER NOT NULL REFERENCES category(category_id),
  label          TEXT CHECK (label IS NULL OR length(label) BETWEEN 1 AND 200),
  created_at     TEXT NOT NULL,
  UNIQUE (charge_id, position)
) STRICT;

CREATE TABLE charge_part_tag (
  charge_part_id INTEGER NOT NULL REFERENCES charge_part(charge_part_id),
  tag_id         INTEGER NOT NULL REFERENCES tag(tag_id),
  created_at     TEXT NOT NULL,
  PRIMARY KEY (charge_part_id, tag_id)
) STRICT;

CREATE TABLE charge_document_note (
  charge_document_note_id INTEGER PRIMARY KEY,
  external_ref_id         INTEGER NOT NULL UNIQUE REFERENCES external_ref(external_ref_id),
  note                    TEXT NOT NULL CHECK (length(trim(note)) > 0 AND length(note) <= 200),
  created_at              TEXT NOT NULL
) STRICT;

CREATE TABLE charge_match (
  charge_id  INTEGER PRIMARY KEY REFERENCES charge(charge_id),
  txn_id     INTEGER NOT NULL UNIQUE REFERENCES txn(txn_id),
  created_at TEXT NOT NULL
) STRICT;

-- (a)
CREATE TRIGGER charge_match_insert_guard BEFORE INSERT ON charge_match
BEGIN
  SELECT RAISE(ABORT, 'UNIQUE constraint failed: charge_match (never replaced)')
  WHERE EXISTS (SELECT 1 FROM charge_match
                WHERE charge_id = NEW.charge_id OR txn_id = NEW.txn_id);
  SELECT RAISE(ABORT, 'a charge matches an existing transaction of its currency, sign and account that is not an internal investment row')
  WHERE NOT EXISTS (
    SELECT 1 FROM charge c JOIN txn t ON t.txn_id = NEW.txn_id
    WHERE c.charge_id = NEW.charge_id
      AND t.currency = c.currency
      AND ((t.amount_minor < 0 AND c.amount_minor < 0)
           OR (t.amount_minor > 0 AND c.amount_minor > 0))
      AND (c.account_id IS NULL OR c.account_id = t.account_id)
      AND NOT EXISTS (SELECT 1 FROM txn_investment v
                      WHERE v.txn_id = t.txn_id AND v.internal = 1));
END;

-- (b)
CREATE TRIGGER charge_match_immutable BEFORE UPDATE ON charge_match
BEGIN
  SELECT RAISE(ABORT, 'a charge match never changes - delete it and match again');
END;

-- (c)
CREATE TRIGGER charge_matched_frozen BEFORE UPDATE ON charge
WHEN EXISTS (SELECT 1 FROM charge_match WHERE charge_id = OLD.charge_id)
BEGIN
  SELECT RAISE(ABORT, 'a posted charge never changes - undo its match first');
END;

-- (d)
CREATE TRIGGER external_ref_charge_target BEFORE INSERT ON external_ref
WHEN NEW.entity_type = 'charge'
 AND NOT EXISTS (SELECT 1 FROM charge WHERE charge_id = NEW.entity_id)
BEGIN
  SELECT RAISE(ABORT, 'a charge reference needs an existing charge');
END;

-- (e)
CREATE TRIGGER charge_document_note_target BEFORE INSERT ON charge_document_note
WHEN NOT EXISTS (SELECT 1 FROM external_ref
                 WHERE external_ref_id = NEW.external_ref_id
                   AND entity_type = 'charge' AND system = 'filingcabinet')
BEGIN
  SELECT RAISE(ABORT, 'a charge document note needs a charge document reference');
END;

CREATE TRIGGER charge_document_note_immutable BEFORE UPDATE ON charge_document_note
BEGIN
  SELECT RAISE(ABORT, 'a charge document note never changes - detach and record again');
END;

-- (f)
CREATE TRIGGER charge_references_removed AFTER DELETE ON charge
BEGIN
  DELETE FROM charge_document_note
   WHERE external_ref_id IN (SELECT external_ref_id FROM external_ref
                             WHERE entity_type = 'charge' AND entity_id = OLD.charge_id);
  DELETE FROM external_ref WHERE entity_type = 'charge' AND entity_id = OLD.charge_id;
END;

-- The derived owner of every charge (see the header).
CREATE VIEW charge_owner AS
SELECT c.charge_id,
       (SELECT p.owner_id FROM account_owner_period p
        WHERE p.account_id = c.account_id
          AND p.effective_from <= max(c.charged_on, '0001-01-01')
        ORDER BY p.effective_from DESC LIMIT 1) AS owner_id
FROM charge c;

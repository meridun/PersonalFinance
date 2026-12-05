-- 005_transfer_link: confirmed transfers between two of the owner's own accounts
-- (docs/Architecture.md, "Transfers").
--
-- A movement between two tracked accounts is two txn rows, one per account. transfer_link pairs
-- them once the owner confirms the pair (`pf transfer confirm`), so reports can tell a transfer
-- from spending and income. Transaction rows are never changed by linking: a link is only a row
-- here, and unlinking deletes that row, which restores the prior state exactly.
--
-- Each pair is stored in one orientation: out_txn_id is the leg with the negative amount (money
-- out of its account), in_txn_id the leg with the positive amount. A txn is in at most one link,
-- on either side.
--
--   (a) transfer_link_insert_guard (BEFORE INSERT) refuses a pair unless both txns exist, the
--       out amount is negative and the in amount is its negation, the currencies are equal and
--       the accounts differ. transfer_link_unique_leg (BEFORE INSERT) refuses a link id, or a
--       txn, that is already in a link on either side. Doing it here also refuses INSERT OR
--       REPLACE / REPLACE INTO / upserts, whose implicit delete would otherwise move a link
--       silently (the pattern of 003 (d)).
--   (b) transfer_link_immutable (BEFORE UPDATE) refuses every update: unlinking is a DELETE and
--       relinking a new INSERT.
--   (c) txn_linked_immutable (BEFORE UPDATE OF account_id, amount_minor, currency ON txn)
--       refuses changing those columns of a linked txn, and txn_linked_not_replaced (BEFORE
--       INSERT ON txn) refuses a REPLACE that would rewrite a linked txn in place, so a stored
--       link never becomes invalid. posted_on is not guarded: the date window only filters
--       suggestions. Deleting or renumbering a linked txn is refused by the foreign keys.
--
-- idx_txn_amount serves the candidate search, which looks a leg's counterpart up by
-- amount_minor = -x.

CREATE TABLE transfer_link (
  transfer_link_id INTEGER PRIMARY KEY,
  out_txn_id       INTEGER NOT NULL UNIQUE REFERENCES txn(txn_id),
  in_txn_id        INTEGER NOT NULL UNIQUE REFERENCES txn(txn_id),
  created_at       TEXT NOT NULL,
  CHECK (out_txn_id <> in_txn_id)
) STRICT;

-- (a)
CREATE TRIGGER transfer_link_insert_guard BEFORE INSERT ON transfer_link
WHEN NOT EXISTS (SELECT 1 FROM txn o, txn i
                 WHERE o.txn_id = NEW.out_txn_id AND i.txn_id = NEW.in_txn_id
                   AND o.amount_minor < 0 AND i.amount_minor = -o.amount_minor
                   AND o.currency = i.currency AND o.account_id <> i.account_id)
BEGIN
  SELECT RAISE(ABORT, 'transfer_link: out < 0, in = -out, same currency, other account');
END;

CREATE TRIGGER transfer_link_unique_leg BEFORE INSERT ON transfer_link
WHEN EXISTS (SELECT 1 FROM transfer_link
             WHERE transfer_link_id = NEW.transfer_link_id
                OR out_txn_id IN (NEW.out_txn_id, NEW.in_txn_id)
                OR in_txn_id IN (NEW.out_txn_id, NEW.in_txn_id))
BEGIN
  SELECT RAISE(ABORT, 'UNIQUE constraint failed: transfer_link (txn already linked; never replaced)');
END;

-- (b)
CREATE TRIGGER transfer_link_immutable BEFORE UPDATE ON transfer_link
BEGIN
  SELECT RAISE(ABORT, 'a transfer link cannot change - unlink it and link again');
END;

-- (c)
CREATE TRIGGER txn_linked_immutable BEFORE UPDATE OF account_id, amount_minor, currency ON txn
WHEN (NEW.account_id IS NOT OLD.account_id OR NEW.amount_minor IS NOT OLD.amount_minor
      OR NEW.currency IS NOT OLD.currency)
 AND EXISTS (SELECT 1 FROM transfer_link
             WHERE out_txn_id = OLD.txn_id OR in_txn_id = OLD.txn_id)
BEGIN
  SELECT RAISE(ABORT, 'a linked txn keeps its account, amount, currency - unlink first');
END;

CREATE TRIGGER txn_linked_not_replaced BEFORE INSERT ON txn
WHEN EXISTS (SELECT 1 FROM transfer_link
             WHERE out_txn_id = NEW.txn_id OR in_txn_id = NEW.txn_id)
BEGIN
  SELECT RAISE(ABORT, 'a linked txn cannot be replaced - unlink it first');
END;

CREATE INDEX idx_txn_amount ON txn(amount_minor);

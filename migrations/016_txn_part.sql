-- 016_txn_part: optional parts of a transaction, so one posted row can hold several categories
-- (#103; docs/Architecture.md, "Transaction parts").
--
-- A transaction keeps its own amount, category, tags and note; parts are stored beside it and
-- never replace it. Parts are owner-approved only, written by `pf txn split` or the MCP tool
-- txn_split and removed by `pf txn unsplit` (or a forced `pf batch revert`), never by an
-- import, a rule or `pf categorize`, so they survive a re-import and every categorize run.
--
--   * txn_part is one part: its 1-based position within the transaction, a non-zero amount in
--     integer minor units (positive = into the account, negative = out; a part may have the
--     opposite sign to its transaction), an existing category and an optional label.
--   * txn_part_tag links a part to an existing tag, at most once per pair. It has no source or
--     rule column: parts are manual only, so every link is the owner's.
--
-- The engine enforces what the CHECKs cannot: the parts of a transaction sum exactly to its
-- amount_minor, 1..500 parts per transaction, a label follows the note rules (trimmed, no
-- control or format characters, no run of 9 or more digits), and a confirmed transfer leg or an
-- investment-statement row is never split. The CHECKs repeat the position range, the non-zero
-- amount and the label length as defense in depth.
--
-- New tables only: nothing is rebuilt or backfilled, txn is untouched, and neither table is
-- counted by `status`. No trigger. Forward-only: never edit this file once applied.

CREATE TABLE txn_part (
  txn_part_id  INTEGER PRIMARY KEY,
  txn_id       INTEGER NOT NULL REFERENCES txn(txn_id),
  position     INTEGER NOT NULL CHECK (position BETWEEN 1 AND 500),
  amount_minor INTEGER NOT NULL CHECK (amount_minor <> 0),
  category_id  INTEGER NOT NULL REFERENCES category(category_id),
  label        TEXT CHECK (label IS NULL OR length(label) BETWEEN 1 AND 200),
  created_at   TEXT NOT NULL,
  UNIQUE (txn_id, position)
) STRICT;

CREATE TABLE txn_part_tag (
  txn_part_id INTEGER NOT NULL REFERENCES txn_part(txn_part_id),
  tag_id      INTEGER NOT NULL REFERENCES tag(tag_id),
  created_at  TEXT NOT NULL,
  PRIMARY KEY (txn_part_id, tag_id)
) STRICT;

CREATE INDEX idx_txn_part_tag_tag ON txn_part_tag(tag_id);

-- 007_tag: transaction tags, a second dimension orthogonal to the category tree
-- (docs/Architecture.md, "Categories and rules").
--
-- A transaction keeps exactly one category (or none) and may carry any number of tags. Tags are
-- flat names (no hierarchy; a ':' is an ordinary character), created only by the owner
-- (`pf tag add`) and never deleted.
--
--   * tag.name is the cleaned display spelling; tag.name_key is its casefold, UNIQUE, so two
--     tags never differ by case alone (also for non-ASCII names, unlike COLLATE NOCASE).
--   * txn_tag links a txn to a tag, at most once per pair. source is 'manual' (set by the owner:
--     `pf txn set-tags`, which rules never add over, remove or relabel) or 'rule' (derived from
--     the owner's rules file: `pf categorize`, or an import); rule is the label of the rule that
--     supplied it, set exactly when source is 'rule' - the pattern of 004's category_source and
--     category_rule.
--
-- New tables only: nothing is rebuilt or backfilled, and txn is untouched. Neither table is
-- counted by `status`.

CREATE TABLE tag (
  tag_id     INTEGER PRIMARY KEY,
  name       TEXT NOT NULL CHECK (length(trim(name)) > 0),
  name_key   TEXT NOT NULL UNIQUE CHECK (length(name_key) > 0),
  created_at TEXT NOT NULL
) STRICT;

CREATE TABLE txn_tag (
  txn_id     INTEGER NOT NULL REFERENCES txn(txn_id),
  tag_id     INTEGER NOT NULL REFERENCES tag(tag_id),
  source     TEXT NOT NULL CHECK (source IN ('manual', 'rule')),
  rule       TEXT CHECK (rule IS NULL OR length(trim(rule)) > 0),
  created_at TEXT NOT NULL,
  PRIMARY KEY (txn_id, tag_id),
  CHECK ((rule IS NOT NULL) = (source = 'rule'))
) STRICT;

CREATE INDEX idx_txn_tag_tag ON txn_tag(tag_id);

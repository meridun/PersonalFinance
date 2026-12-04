-- 004_category_source: where a transaction's category came from, and category paths
-- (docs/Architecture.md, "Categories and rules").
--
--   * txn.category_source is 'manual' (set by the owner: `pf txn set-category`) or 'rule' (set
--     by the first matching rule of the owner's private rules file: `pf categorize`, or an
--     import); NULL exactly when txn.category_id is NULL (uncategorized).
--   * txn.category_rule is the label of the rule that assigned the category: set exactly when
--     category_source is 'rule', NULL otherwise.
--
-- Like 002 and 003, nothing is rebuilt (see 002's header): the two columns are added in place.
-- Each carries a CHECK on its own values. The rules that tie them to each other and to
-- category_id are enforced by the two triggers below (BEFORE INSERT and BEFORE UPDATE, so plain
-- writes, REPLACE, upserts and UPDATE OR REPLACE are all covered) rather than by a CHECK,
-- because a CHECK on an added column is tested against the existing rows at ADD time, before
-- they can be backfilled. Before 004 nothing in the engine assigned categories, so a row that
-- already has one was set by hand: it is backfilled as 'manual', which the rules never touch.
--
-- category_path (view) is the one implementation of category paths: every category reachable
-- from a top-level category, with its path ("Food:Groceries"; names cannot contain ':'), its
-- depth (0 at the top) and a sort key that lists parents before their children and siblings by
-- name (char(1) sorts before any character a cleaned name can hold).

ALTER TABLE txn ADD COLUMN category_source TEXT
  CHECK (category_source IS NULL OR category_source IN ('manual', 'rule'));
ALTER TABLE txn ADD COLUMN category_rule TEXT
  CHECK (category_rule IS NULL OR length(trim(category_rule)) > 0);

UPDATE txn SET category_source = 'manual' WHERE category_id IS NOT NULL;

CREATE TRIGGER txn_category_provenance_insert BEFORE INSERT ON txn
WHEN (NEW.category_id IS NULL) IS NOT (NEW.category_source IS NULL)
  OR (NEW.category_rule IS NOT NULL) IS NOT (NEW.category_source IS 'rule')
BEGIN
  SELECT RAISE(ABORT, 'txn category_source/category_rule do not match category_id');
END;

CREATE TRIGGER txn_category_provenance_update BEFORE UPDATE ON txn
WHEN (NEW.category_id IS NULL) IS NOT (NEW.category_source IS NULL)
  OR (NEW.category_rule IS NOT NULL) IS NOT (NEW.category_source IS 'rule')
BEGIN
  SELECT RAISE(ABORT, 'txn category_source/category_rule do not match category_id');
END;

CREATE VIEW category_path AS
WITH RECURSIVE tree (category_id, parent_id, name, kind, path, sort_key, depth) AS (
  SELECT category_id, parent_id, name, kind, name, name, 0
  FROM category WHERE parent_id IS NULL
  UNION ALL
  SELECT c.category_id, c.parent_id, c.name, c.kind, tree.path || ':' || c.name,
         tree.sort_key || char(1) || c.name, tree.depth + 1
  FROM category c JOIN tree ON c.parent_id = tree.category_id
)
SELECT category_id, parent_id, name, kind, path, sort_key, depth FROM tree;

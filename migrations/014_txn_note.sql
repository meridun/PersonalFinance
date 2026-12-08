-- 014_txn_note: an optional owner-written note on a transaction (#78; docs/Architecture.md,
-- "Transaction notes").
--
-- txn.note is free text from the owner, set only by `pf txn set-note` or the MCP tool
-- txn_set_note (owner-approved text only), and never by a rule, an import or `pf categorize`,
-- so it survives a re-import of the same statement and every categorize run, like a manual
-- category. NULL means no note. The engine trims it, refuses control and format characters
-- and any run of 9 or more digits (an account or card number), and bounds it at 200
-- characters; the column CHECK repeats the length bound as defense in depth.
--
-- Like 004, nothing is rebuilt: the column is added in place, and every existing row gets
-- NULL, which the CHECK accepts. No index (the `has_note` filter is an IS NOT NULL test on a
-- household-size table), no trigger. Forward-only: never edit this file once applied.

ALTER TABLE txn ADD COLUMN note TEXT
  CHECK (note IS NULL OR length(note) BETWEEN 1 AND 200);

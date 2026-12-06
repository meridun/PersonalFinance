-- 006_account_rebind: the owner's note on a rebind, such as an institution change
-- (docs/Architecture.md, "Account binding").
--
-- An account's binding history is its set of acct_fingerprint external_ref rows: the first
-- import adds one, and each `pf import --rebind-account` that accepts a new statement account
-- adds another. None is ever removed or overwritten, so files from the old platform keep
-- matching. account_rebind adds an optional note to a rebind: a label (why) and an effective
-- date (from when), e.g. "the institution moved the account to a new platform from 2026-01-08".
--
--   * external_ref_id is the fingerprint row the rebind added; at most one note per rebind.
--   * label, when present, is not blank; effective_from, when present, is an ISO-8601 date
--     (YYYY-MM-DD). A note holds at least one of the two: a rebind without either has no row.
--
-- New table only: nothing is rebuilt or backfilled (earlier rebinds simply have no note).

CREATE TABLE account_rebind (
  account_rebind_id INTEGER PRIMARY KEY,
  account_id        INTEGER NOT NULL REFERENCES account(account_id),
  external_ref_id   INTEGER NOT NULL UNIQUE REFERENCES external_ref(external_ref_id),
  label             TEXT CHECK (label IS NULL OR length(trim(label)) > 0),
  effective_from    TEXT CHECK (effective_from IS NULL
                      OR (date(effective_from) IS NOT NULL
                          AND date(effective_from) = effective_from)),
  created_at        TEXT NOT NULL,
  CHECK (label IS NOT NULL OR effective_from IS NOT NULL)
) STRICT;

-- 001_init: the core ledger schema (docs/Architecture.md).
--
-- Hard conventions, enforced here where SQLite can:
--   * Every table is STRICT (SQLite >= 3.37): a value that cannot be stored losslessly in the
--     declared column type is rejected instead of being kept under another type.
--   * Money is INTEGER minor units (cents) - never REAL. STRICT rejects 12.5 / 'abc' / blobs;
--     a lossless 12.0 or '12' is stored as the exact integer 12.
--   * Sign: positive = money INTO the account, negative = money OUT of it.
--   * Dates are real calendar dates in ISO-8601 TEXT 'YYYY-MM-DD' (`date(x) = x`); timestamps
--     are ISO-8601 TEXT (UTC).
--   * Names are non-blank; currencies are three upper-case letters (ISO 4217 shape).
--   * Foreign keys are enforced: db.connect() sets PRAGMA foreign_keys=ON.
-- Migrations are forward-only: never edit this file once applied; add 002_*.sql instead.

CREATE TABLE institution (
  institution_id INTEGER PRIMARY KEY,
  name           TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
  created_at     TEXT NOT NULL
) STRICT;

CREATE TABLE account (
  account_id     INTEGER PRIMARY KEY,
  institution_id INTEGER REFERENCES institution(institution_id),
  name           TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),  -- owner's label
  type           TEXT NOT NULL CHECK (type IN (
                   'checking', 'savings', 'credit_card', 'investment',
                   'retirement', 'loan', 'cash', 'other')),
  currency       TEXT NOT NULL DEFAULT 'USD' CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
  opened_on      TEXT CHECK (opened_on IS NULL
                   OR (date(opened_on) IS NOT NULL AND date(opened_on) = opened_on)),
  closed_on      TEXT CHECK (closed_on IS NULL
                   OR (date(closed_on) IS NOT NULL AND date(closed_on) = closed_on)),
  created_at     TEXT NOT NULL,
  CHECK (opened_on IS NULL OR closed_on IS NULL OR closed_on >= opened_on)
) STRICT;

-- Hierarchical: a NULL parent_id is a top-level category.
CREATE TABLE category (
  category_id INTEGER PRIMARY KEY,
  parent_id   INTEGER REFERENCES category(category_id),
  name        TEXT NOT NULL CHECK (length(trim(name)) > 0),
  kind        TEXT NOT NULL CHECK (kind IN ('income', 'expense', 'transfer'))
) STRICT;
-- Sibling names are unique; COALESCE because SQLite treats NULL parents as distinct.
CREATE UNIQUE INDEX idx_category_sibling_name ON category(COALESCE(parent_id, 0), name);

-- One row per imported source file. The file itself stays outside the repo (and, for PDFs,
-- in FilingCabinet); only its identity is recorded here.
CREATE TABLE import_batch (
  import_batch_id   INTEGER PRIMARY KEY,
  source_sha256     TEXT NOT NULL UNIQUE,      -- re-importing the same file is detectable
  format            TEXT NOT NULL,             -- e.g. 'csv', 'ofx', 'qfx'; no CHECK, so a new
                                               -- importer needs no migration
  original_filename TEXT,
  imported_at       TEXT NOT NULL
) STRICT;

CREATE TABLE txn (
  txn_id          INTEGER PRIMARY KEY,
  account_id      INTEGER NOT NULL REFERENCES account(account_id),
  posted_on       TEXT NOT NULL
                    CHECK (date(posted_on) IS NOT NULL AND date(posted_on) = posted_on),
  amount_minor    INTEGER NOT NULL,
  currency        TEXT NOT NULL DEFAULT 'USD' CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
  description     TEXT,
  payee           TEXT,
  category_id     INTEGER REFERENCES category(category_id),
  import_batch_id INTEGER REFERENCES import_batch(import_batch_id),
  dedup_key       TEXT NOT NULL,               -- computed by the importer; stable per txn
  created_at      TEXT NOT NULL,
  UNIQUE (account_id, dedup_key)
) STRICT;
CREATE INDEX idx_txn_account_posted ON txn(account_id, posted_on);
CREATE INDEX idx_txn_category ON txn(category_id);
CREATE INDEX idx_txn_import_batch ON txn(import_batch_id);

-- The integration seam (docs/Architecture_Integrations.md): any local row can point at a
-- record in another app without a schema change per app. Polymorphic by design, so there
-- is no foreign key on (entity_type, entity_id).
CREATE TABLE external_ref (
  external_ref_id INTEGER PRIMARY KEY,
  entity_type     TEXT NOT NULL,   -- local table name: 'txn', 'account', 'import_batch', ...
  entity_id       INTEGER NOT NULL,
  system          TEXT NOT NULL,   -- e.g. 'filingcabinet', 'pemr'
  ref_kind        TEXT NOT NULL,   -- e.g. 'sha256', 'document_id', 'procedure_id'
  ref_value       TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  UNIQUE (entity_type, entity_id, system, ref_kind, ref_value)
) STRICT;
CREATE INDEX idx_external_ref_target ON external_ref(system, ref_kind, ref_value);

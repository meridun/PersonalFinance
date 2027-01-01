# Architecture

Hub doc for PersonalFinance. Subsystem pages:
[Architecture_Integrations.md](Architecture_Integrations.md) (sibling apps).

## Decisions

| Area | Choice |
|---|---|
| Store | SQLite is the source of truth; one database file, outside the repo |
| Interface | Python CLI engine (`pf`, `personalfinance`) + thin MCP wrapper (`personalfinance-mcp`) |
| Money | INTEGER minor units (cents); never REAL |
| Sign | positive = money into the account, negative = money out |
| Dates | ISO-8601 TEXT (`YYYY-MM-DD`; timestamps ISO-8601 UTC) |
| Schema evolution | forward-only numbered `.sql` migrations |
| Ingest | files the owner downloads (CSV, OFX/QFX; PDFs via FilingCabinet); no credentials, no aggregator API |
| Integrations | one generic `external_ref` table, not a schema change per app |
| Owners | first-class `owner` table; every account has one owner at a time, which can change on a date; totals are per owner (see "Owners") |
| Categories | hierarchical, addressed by `:` paths; assigned by hand or by the owner's private rules file (first match wins), never stored in the repo (see "Categories and rules") |
| Tags | flat labels orthogonal to the category tree: a transaction keeps one category and may carry any number of tags, set by hand or added by every matching rule; grouping by tag is non-additive (see "Categories and rules") |
| CLI layout | one `personalfinance/cli.py`, not split by command group: declined; handlers are thin and delegate to domain modules, so a split is churn with no behaviour gain (reviewed 2026-12-09) |
| Rule matching | substring plus account, owner, direction and amount bounds, first match in file order; regular-expression matching declined (reviewed 2026-12-09) |
| Report scope | single-period, grouped by currency, never converted; period-over-period comparison and currency conversion declined for now, no demand (reviewed 2026-12-09) |
| Not planned | parent-category roll-up in reports and rule suggestions mined from manual categorizations; reasonable future candidates if demand appears (reviewed 2026-12-09) |

## Layout

```
personalfinance/        Python package (the engine)
  config.py             config + database path resolution
  db.py                 connect (rw / read-only), migrations runner (sets WAL), gates, status
  accounts.py           owner add|list|rename; account/institution add, list, set-owner,
                        set-group, rename, set-dates, owner history, unset-owner-change;
                        account groups
  categories.py         category paths; category add|list|rename
  rules.py              the private rules file: load + validate, apply, categorize
  transfers.py          transfer candidates (unambiguous / ambiguous), link, bulk link,
                        unlink, list links; dismiss / undismiss / list dismissed pairs
  backup.py             verified snapshots, retention pruning, restore
  money.py              exact decimal text <-> integer minor units
  ofx.py                OFX 1.x/2.x statement parser (untrusted input; no database)
  importer.py           statement import engine: guards, account binding, dedup, one transaction
  reinvest.py           a REINVEST and the INCOME entry that pays for it: pairing at import;
                        list, drop and restore of income rows stored twice
  charges.py            unsettled charges: record, details, list, candidates, match, unmatch
  ledger.py             read queries: transactions (derived owner, category), import
                        batches; the per-transaction owner override; manual categories;
                        transaction documents and orders
  filing.py             FilingCabinet export manifest: load + validate, reconcile with the
                        recorded references (no FilingCabinet code, CLI or database)
  cli.py                argparse entry: pf migrate | status | owner add|list|rename
                        | account add|list|set-owner|set-group|rename|set-dates
                        | owner-history
                        | unset-owner-change
                        | category add|list|rename | categorize
                        | backup | restore | import | check-extraction
                        | txn list|count|set-owner|set-category
                        | txn record-filed|detach-filed|record-order|detach-order|lookup
                        | txn list-doubled-income|drop-doubled-income|restore-reinvest-income
                        | transfer candidates|confirm|unlink|dismiss|undismiss|list
                        | batch list|lookup|record-filed|reconcile-filed|detach|revert
                        | charge record|update|split|unsplit|record-filed|detach-filed
                        | charge record-order|detach-order|list|candidates|match|unmatch|remove
  mcp_server.py         FastMCP wrapper (read tools + confined write tools); `mcp` SDK
                        imported lazily (optional extra)
AGENTS.md               the contract for any agent operating the app
migrations/NNN_*.sql    forward-only schema migrations
tests/                  pytest suite; tests/fixtures/ is the only place synthetic statements live
config.example.toml     copy to config.toml (gitignored)
rules.example.toml      the rules file format, with invented rules (the real file is private)
```

## Configuration

- Config file: `--config` flag > `PF_CONFIG` env var > `./config.toml`. A config named by flag
  or env var must exist; a missing implicit `./config.toml` is fine.
- Database: `--db` flag > `PF_DB` env var > `[paths].data_dir` + `/personalfinance.db`. A
  relative `data_dir` resolves against the config file's directory.
- Backup directory: `--backup-dir` flag > `PF_BACKUP_DIR` env var > `[paths].backup_dir`. A
  relative `[paths].backup_dir` resolves against the config file's directory; a relative
  `--backup-dir` / `PF_BACKUP_DIR` resolves against the current directory, like `--db` /
  `PF_DB`. Retention: `[backup].keep_last` (integer, at least 1, default 14).
- Inbox (the folder downloaded statement files are dropped into): `--inbox-dir` flag >
  `PF_INBOX_DIR` env var > `[paths].inbox_dir`, with the same relative-path rule as the backup
  directory. It lives outside the repository.
- Documents (statement PDFs and other account documents kept as the institution's record):
  `--documents-dir` flag > `PF_DOCUMENTS_DIR` env var > `[paths].documents_dir`, with the same
  relative-path rule. It lives outside the repository and is separate from the inbox: nothing
  in it is ever imported, and no engine command reads it; unset, resolving it raises an error
  naming all three sources.
- Playbooks (the owner's private notes on how retrieval works at each institution, one
  `<slug>.md` per institution, read and updated by the `pf-fetch-records` skill):
  `--playbooks-dir` flag > `PF_PLAYBOOKS_DIR` env var > `[paths].playbooks_dir`, with the same
  relative-path rule. It lives outside the repository, typically in the owner's private data
  repository; institution-specific knowledge never enters this repo.
- Rules file (the owner's private categorization rules; see "Categories and rules"):
  `--rules-file` flag > `PF_RULES_FILE` env var > `[paths].rules_file`, with the same
  relative-path rule. Optional; it lives outside the repository.
- CSV profiles file (the owner's private CSV mapping profiles; see "Ingest", CSV):
  `--profiles-file` flag > `PF_PROFILES_FILE` env var > `[paths].profiles_file`, with the same
  relative-path rule. Needed only for CSV imports; it lives outside the repository, and the repo
  ships only the fabricated `profiles.example.toml`.
- `pf paths [--json]` (MCP read tool `paths`) reports where `db`, `inbox_dir`,
  `documents_dir`, `backup_dir`, `playbooks_dir` and `rules_file` resolve to (an absolute
  path, or null when not configured) and whether each exists. It opens no database, so it
  works before `pf migrate`, and it never lists the key file.
- The MCP server has no per-call flags, so it resolves exactly as the CLI does with none.
- Bad input (missing explicit config, malformed TOML, wrong value types, a non-SQLite file,
  schema rejections) prints one `error: ...` line and exits 1; MCP tools raise a tool error.
- An unwritable stdout or stderr (closed, absent, or a broken pipe) never changes a command's
  exit status: the output is discarded, a committed write still exits 0 and a real error still
  exits 1, with no traceback.

## Database access

- **Only `pf migrate` writes schema.** It alone creates the file, sets WAL journal mode, and
  creates `schema_migrations`. It refuses a non-SQLite file and a database that has tables but no
  `schema_migrations` (foreign or half-migrated), changing nothing. `pf restore` is the one
  other command that changes the database file: it replaces it wholesale with a verified
  snapshot and never migrates (see "Storage and backups").
- **A database is migrated** when `schema_migrations` records every file in `migrations/`. Any
  other state (missing, empty, foreign, half-migrated, behind) fails every other command and
  every MCP tool with a clear message, with these exceptions: `pf paths` and its MCP tool need
  no database; `pf backup` accepts a database whose schema is behind, but still refuses a
  missing or foreign one; `pf restore` works without a migrated database.
- **Read paths cannot write.** Read commands and MCP read tools check the database on a
  read-only connection (URI `mode=ro`) and read through it; pointing them at the wrong file
  never converts or decorates it. Write commands and MCP write tools run the same checks
  read-only first, and open read-write only after they pass; the dry run of `pf batch
  reconcile-filed` stays on the read-only connection. The exceptions: `pf migrate` and
  `pf restore` follow the first bullet; `pf paths` and its MCP tool open no database;
  `pf backup` reads the live database on a read-only connection and writes its snapshot to the
  backup directory. [Gate tiers](../AGENTS.md#gate-tiers) is the complete list of CLI verbs and
  MCP tools with their tiers; a tier is an approval level, not a connection mode.
- **SQLite 3.37 or newer** is required (STRICT tables); `migrate` checks and says so. Python
  3.11+ builds normally bundle a newer SQLite, but Linux builds use the system library.

## Data model

`migrations/001_init.sql`, `migrations/002_owner.sql`, `migrations/003_owner_period.sql`,
`migrations/004_category_source.sql`, `migrations/005_transfer_link.sql`,
`migrations/006_account_rebind.sql`, `migrations/007_tag.sql`,
`migrations/008_balance.sql`, `migrations/009_investment.sql`,
`migrations/010_account_group.sql`, `migrations/011_balance_document.sql`,
`migrations/012_import_batch_account.sql`, `migrations/013_transfer_dismissal.sql`,
`migrations/016_txn_part.sql`, `migrations/017_txn_document.sql`,
`migrations/018_unsettled_charge.sql`:

| Table | Purpose |
|---|---|
| `owner` | whose money an account holds (unique non-blank name); at most one row has `is_default = 1` (partial unique index); 002 creates `Primary` as the default |
| `institution` | bank, card issuer, broker (unique name) |
| `account` | one account (unique name); `owner_id` (required; the current owner, kept equal to the latest owner period's); `type` in `checking`, `savings`, `credit_card`, `investment`, `retirement`, `loan`, `cash`, `other`; `currency` (default `USD`); `opened_on` / `closed_on`; `account_group` (the owner's net-worth group, non-blank, or NULL for the default: see "Reports"); `valuation_only` (0/1: an account that is only valued, see "Balance snapshots") |
| `account_owner_period` | who owns an account from which date: `account_id`, `owner_id`, `effective_from`; `UNIQUE(account_id, effective_from)`; every account has an initial period from `0001-01-01` (see "Owners") |
| `category` | hierarchical via `parent_id`; `kind` in `income`, `expense`, `transfer` (a child has its parent's kind); sibling names unique; names never contain `:` |
| `import_batch` | one imported source file: `source_sha256`, `format`, `original_filename`, `imported_at`, `account_id` (the account it was imported into; NULL only for a batch from before migration `012_import_batch_account` whose account could not be derived). Identity: one batch per `source_sha256` for a file format; one per (`source_sha256`, `account_id`) for `extraction`, which must name its account |
| `txn` | one posted transaction: `account_id`, `posted_on`, `amount_minor`, `currency`, `description`, `payee`, `category_id`, `import_batch_id`, `dedup_key`, `owner_override_id` (usually NULL), `category_source` (`manual`, `rule`, or NULL when uncategorized), `category_rule` (the assigning rule's label when `rule`); `UNIQUE(account_id, dedup_key)` |
| `external_ref` | the integration seam (below) |
| `transfer_link` | one confirmed transfer: `out_txn_id` (the negative leg) and `in_txn_id` (its negation, same currency, another account), each unique, so a txn is in at most one link; never updated, removed by `DELETE` (see "Transfers") |
| `transfer_dismissal` | one pair the owner dismissed as not a transfer (013): `low_txn_id` < `high_txn_id` (the unordered pair, stored once), `created_at`; `UNIQUE(low_txn_id, high_txn_id)`; no amount or date stored; never updated, removed by `DELETE`; not counted by `status` (see "Transfers") |
| `account_rebind` | the owner's optional note on a rebind (see "Ingest", account binding): `account_id`, `external_ref_id` (the fingerprint the rebind added; unique), `label` (non-blank) and/or `effective_from` (ISO date), `created_at`; at least one of the two is set; not counted by `status` |
| `tag` | a flat label (see "Categories and rules"): `name` (non-blank; `:` is an ordinary character), `name_key` (its casefold, unique, so names never differ by case alone), `created_at`; not counted by `status` |
| `txn_tag` | one tag on one transaction, `PRIMARY KEY (txn_id, tag_id)`: `source` (`manual` or `rule`), `rule` (the supplying rule's label, set exactly when `rule`), `created_at`; not counted by `status` |
| `txn_part` | one part of an itemized transaction (016; see "Categories and rules", transaction parts): `txn_id`, `position` (1..500, `UNIQUE(txn_id, position)`), `amount_minor` (INTEGER, non-zero, either sign), `category_id` (required), `label` (optional, 1..200 characters), `created_at`; the parts of a transaction sum exactly to its `amount_minor` (enforced by the engine); `txn` itself is never changed; not counted by `status` |
| `txn_part_tag` | one existing tag on one part, `PRIMARY KEY (txn_part_id, tag_id)`, `created_at`; no `source` / `rule` (parts are manual only); separate from `txn_tag`; not counted by `status` |
| `txn_document_note` | the optional note on one transaction document reference (017; see "Categories and rules", transaction documents): `external_ref_id` (unique; a `txn` reference with system `filingcabinet`), `note` (non-blank, at most 200 characters), `created_at`; never updated; deleted with its reference or its transaction; not counted by `status` |
| `balance_snapshot` | what an account held at the end of a date, stored and never derived (see "Balance snapshots"): `account_id`, `as_of` (ISO date), `balance_minor` (INTEGER, ledger sign: a card balance owed is negative), `source` (`statement`, `manual`, `backfill`), `import_batch_id` (set for `statement` rows); `UNIQUE(account_id, as_of, source)`; not counted by `status`. A `manual` or `backfill` row's FilingCabinet documents are `external_ref` rows (`entity_type='balance_snapshot'`, see "Balance snapshots") |
| `balance_document_note` | the optional note on one balance document reference (011): `external_ref_id` (unique; a `balance_snapshot` reference), `note` (non-blank), `created_at`; never updated; deleted with its reference or its balance; not counted by `status` |
| `txn_investment` | what an investment-statement transaction was (see "Ingest", investment statements), one row per such `txn` and none for any other: `txn_id` (primary key), `action` (`buy`, `sell`, `reinvest`, `income`, `expense`, `cash`; checked in Python), `internal` (1 for buys, sells and reinvestments, which reports exclude), `units_text` and `unit_price_text` (the file's or the extraction submission's decimal text, never REAL and never used in arithmetic), `created_at`; never updated; not counted by `status` |
| `charge` | one purchase recorded before its transaction is imported (018; see "Unsettled charges"): `account_id` (NULL when not known), `charged_on`, `amount_minor` (INTEGER, non-zero, ledger sign), `currency`, `description` (required, at most 200 characters), `category_id`, `note`, `created_at`; no state column; its receipts and orders are `external_ref` rows (`entity_type='charge'`); not counted by `status` |
| `charge_tag`, `charge_part`, `charge_part_tag`, `charge_document_note` | a charge's tags, parts, part tags and document notes, shaped as `txn_tag` (without `source` / `rule`), `txn_part`, `txn_part_tag` and `txn_document_note`; not counted by `status` |
| `charge_match` | one confirmed match: `charge_id` (primary key), `txn_id` (unique), `created_at`; never updated; its presence is what makes a charge `posted`; not counted by `status` |
| `schema_migrations` | applied migration filenames and when |
| `txn_owner` (view) | each transaction's derived owner and whether it is overridden (see "Owners") |
| `charge_owner` (view) | each charge's owner: its account's owner on `charged_on`, NULL with no account |
| `category_path` (view) | each category's `path` (`Food:Groceries`), depth and tree sort key (see "Categories and rules") |

Deliberately absent for now: securities, positions, holdings/lots, budgets. Each arrives as a new migration when a need is discovered. Categorization rules are
not in the database at all: they live in the owner's private rules file.

## Balance snapshots

A snapshot records what an account held at the end of a date. It is a stored fact, never derived
from transactions, and it never creates or changes one.

- **Sources.** `statement`: the ledger balance an import stated (OFX/QFX `LEDGERBAL`; for an
  investment statement, its total market value as of `DTASOF`: every `INVPOSLIST` position's
  `MKTVAL` plus `INVBAL` `AVAILCASH`, unless the broker also lists that cash as a position, per
  the cash rule under "Market value" in "Statement import"; or the closing balance, or for an
  investment or retirement account the `market_value`, and period end of an agent extraction
  passed to `import_extraction`), recorded
  inside the import's write transaction, so a failed import leaves none; re-imports and dry runs
  record none. `manual`: `pf balance add --account --date --amount [--filed SHA256 [--note
  TEXT]]` (amount in the account's currency, ledger sign, date not in the future; `--filed`
  under "Documents" below). `backfill`: `pf balance backfill FILE [--apply] [--json]` (below).
- **Backfill.** A one-time, owner-run load of historical balances from a CSV file, CLI-only (no
  MCP tool) and a dry run unless `--apply`. The file is UTF-8 (a BOM allowed, undecodable bytes
  refused), at most 5 MB and 10 000 data rows, fields at most 1000 characters; its header is
  `account,date,balance`, optionally followed by `sha256` and then `note` (any case, trimmed),
  blank lines are skipped and every other row has exactly the header's number of fields. Each
  row names an existing account, a real ISO date not in the future and a balance in the
  account's currency, parsed by `money.parse_amount` into minor units (ledger sign, never REAL).
  The file is read and checked before any database work, then every row is validated inside one
  `BEGIN IMMEDIATE` before the first write: any bad row (an unknown account, a bad or future
  date, an amount the currency refuses, the same account and date with a different balance on
  two lines) fails naming its line and records nothing, even with `--apply`. An identical
  repeated line is collapsed and counted as a duplicate row. Rows are recorded as `backfill`
  snapshots; a different balance for a stored (account, date, `backfill`) key is reported as a
  conflict and the stored value is kept (it is not an error; correct it with `pf balance remove
  --source backfill`, then run the file again), and the same value is `unchanged`. A
  `statement` or `manual` row on the same date is not a conflict: the report's same-date
  precedence decides. The optional columns name a FilingCabinet document per row (an empty
  cell: none; see "Documents"), so an owner's existing sidecar file loads once: a malformed
  sha256, a note without a sha256 or one document given two different notes fails naming its
  line; a collapsed repeat line keeps its document; documents are attached to recorded and
  unchanged balances (never to a conflict) in the same transaction, and a different note than
  a stored one fails naming its line. A dry run rolls back. The report (`--json`: the same
  dict) lists what was (or would be) recorded, unchanged rows and conflicts, each with its
  documents, and how many documents were (or would be) recorded.
- **Documents.** A `manual` or `backfill` balance can name the FilingCabinet documents it was
  read from (a tax notice, an appraisal, a lender statement), by sha256 only: one
  `external_ref` row each (`entity_type='balance_snapshot'`, `system='filingcabinet'`,
  `ref_kind='sha256'`, the lowercase hash) with an optional note in `balance_document_note`
  (trimmed, at most 200 characters, no control or format characters). Several documents may back
  one balance and one document several balances. The app never reads, moves or deletes a file
  and does not check the hash when it records it (the agent confirms with FilingCabinet first,
  `AGENTS.md`). `pf balance record-filed --account --date [--source manual|backfill] --sha256
  [--note]` (also the MCP write tool `balance_record_filed`) attaches one to a stored balance
  without changing it: attaching a stored reference again is a no-op, adding a note to one that
  has none adds it, and a different note is refused, never overwritten. `pf balance detach
  --account --date [--source] --sha256` (CLI-only) removes exactly that reference and its note
  in one transaction, leaving the balance and its other documents; the same document can then
  be attached again with another note, which is how a wrong reference or note is corrected.
  `pf balance lookup --sha256` (and the MCP read tool `balance_lookup`) lists the balances a
  document backs. A `statement` balance takes none (its document is its import batch's, `pf
  batch record-filed`; `pf batch detach --batch N --sha256 HEX`, CLI-only, removes that
  reference and keeps the batch and its rows). Triggers (011) refuse a reference on a missing or
  `statement` balance, a note on anything but a balance reference and every note update, and
  delete a balance's notes and references with it (also covering a reused snapshot id).
- **Never overwritten.** At most one row per account, date and source, and the first one wins.
  A different balance for a taken key is refused (hand entry) or kept with a warning (import);
  the same value is a no-op. Triggers refuse every update and every replace.
- **Valuation-only accounts.** `pf account add --valuation-only` makes an account that is only
  valued, never transacted (a house, a car); it keeps an existing type (for example `other`).
  It takes only `manual` and `backfill` balances, and every transaction import into it (OFX/QFX,
  CSV, extraction, CLI and MCP) is refused before the file is read. Triggers (010) refuse a
  transaction in it, moving one into it, a `statement` balance on it, and setting the flag on an
  account that already has transactions or statement balances. There is no verb to clear the
  flag.
- **Removal.** `pf balance remove --account --date [--source manual|backfill]` removes a
  hand-entered or backfilled row (and its documents) so it can be entered again. A `statement`
  row can never be removed or changed (a trigger enforces it) while its import batch exists;
  it goes only with its batch, through `pf batch revert` (see "Reverting a batch" under
  "Ingest"), so a wrong balance from a statement import is corrected by reverting the batch or
  restoring a backup. Removal is CLI-only: there is no MCP tool for it.
- **Reading.** `pf balance list [--account]` (read-only connection): each row's `documents`
  (`[{"sha256", "note"}]`), and an `undocumented` marker on a manual or backfill balance with
  none; `report_net_worth` carries the chosen balance's `documents` per account the same way.
  The import result carries a
  `balance_snapshot` key (also through the MCP import tools) with the account id, date, minor
  units, source and snapshot id, never an account number.

## Owners

One install may track accounts that hold money for someone other than the primary user (for
example funds managed for a family member). Those accounts are tracked like any other but must
stay out of the primary user's income and spending.

- **Owners are a first-class table** (`owner`), not a text label on the account. Migration
  `002_owner` creates one default owner, `Primary`, and assigns every existing account to it;
  `pf owner rename` renames it. There is no delete verb.
- **Every account has exactly one owner at a time.** `account.owner_id` references `owner` and
  may never be NULL. 002 adds the column in place and enforces "not NULL" with `BEFORE INSERT` /
  `BEFORE UPDATE OF owner_id` triggers rather than a table rebuild: the runner applies each
  migration in one transaction with foreign keys on, where SQLite cannot drop and recreate
  `account` while `txn` references it (the migration header has the details). Since
  `012_import_batch_account`, a migration can opt into a checked rebuild instead (see "Foreign
  keys are enforced" below); 002 predates it and stays as it is.
- **An account's owner can change on a date (owner periods).** One real account stays one app
  account (import binding and dedup depend on it), but it can change hands: from a date on it
  holds someone else's money. `account_owner_period` (migration `003_owner_period`) is the
  source of truth: one row per (account, `effective_from`) naming the owner from that date.
  Every account has an initial period whose `effective_from` is the sentinel `0001-01-01`
  ("from the beginning"; `pf account owner-history` shows it as `beginning`, JSON as `null`);
  003 created one for every existing account with its owner, and a trigger creates it for every
  new account. `account.owner_id` stays as the maintained **current owner**, the owner of the
  latest period. With foreign keys on, triggers keep the two in step and keep every account's
  initial period; the migration header explains each one. They are tested against the engine
  and a listed set of raw-SQL writes (`REPLACE`, upserts, `UPDATE OR REPLACE`, deletes,
  renumbering an account, deferred foreign keys, either `recursive_triggers` setting), not
  against every conceivable statement, and with foreign keys off nothing is guaranteed. An
  account can be deleted by raw SQL only under `PRAGMA defer_foreign_keys`, together with all
  of its periods in the same transaction.
- **A transaction's owner is derived, never stored**: `txn.owner_override_id` when set, else the
  owner of the account's period with the greatest `effective_from <= posted_on` (a
  transaction dated before the sentinel counts as from the beginning). The
  **boundary-date rule**: a transaction posted on the date of an owner change belongs to the
  new owner. The **override** (`pf txn set-owner --txn ID --owner NAME`, removed with
  `--clear`) is the escape hatch for a boundary-day exception or any one-off; it pins the
  owner even if the account's history changes later. The `txn_owner` view is the one
  implementation of the rule; every query that needs a transaction's owner uses it. Imports
  write no override, so imported rows follow the periods.
- **Changing an owner.** `pf account set-owner --account A --owner O --from DATE` records that A
  belongs to O from DATE (a new period, or a new owner for the period starting on exactly that
  date). `--from-beginning` (exclusive with `--from`) changes only the initial period's owner.
  With neither, the owner applies to the whole history, which is allowed only while the account
  has just its initial period (afterwards the command refuses and points at `--from`,
  `--from-beginning` and `pf account owner-history`). Refused: a future or invalid date, a
  `--from` at or before the sentinel, a no-op (the owner already in effect on that date), and a
  redundant boundary (the same owner as the period just before or just after; the message
  names the `pf account unset-owner-change` to run instead). `pf account unset-owner-change
  --account A --from DATE` removes a mistaken change; the initial period cannot be removed.
  When the periods either side of the removed one name the same owner, the later boundary is
  removed too, in the same transaction, so the history never holds a redundant boundary; the
  output says so (`merged_boundary` in `--json`, beside `removed`). `pf txn set-owner`
  likewise refuses setting the override a transaction already has, and clearing one it does not
  have.
- **Carried balance.** The account balance carried across an owner-change boundary is treated
  as a cross-owner transfer from the old owner to the new owner, unless it is zero. It is
  derived in reports, never stored as a row: `pf report owner-ledger` shows it as a `carried`
  row dated on the boundary (see "Reports"). The amount is the sum of every transaction posted
  before the boundary, whatever its owner override; an override moves only its own transaction
  and never changes the carried amount. No opening balance is stored, so when an account's
  history starts after it was opened the carried amount omits that unknown opening balance.
- **Owners are never created implicitly.** `pf account add --owner NAME` and every `--owner`
  filter require an existing owner; an unknown name is an error (it lists no other owners), so
  a typo cannot start a new owner. Omitting `--owner` on `account add` means the default owner.
- **Listings span all owners unless filtered.** `pf account list`, `pf txn list` and their MCP
  tools take an optional `owner` filter. Account rows carry and filter by the **current**
  owner; transaction rows carry and filter by the **derived** owner (plus `owner_overridden`).
  On `txn list` the `owner` and `account` filters are combined with AND, so naming an account
  none of whose transactions belong to that owner returns no rows rather than an error. Reports
  filter by the derived owner too (see "Reports").
- **A transfer between accounts of different owners is still a transfer**, never income or
  expense for either owner. It is identified as cross-owner by derivation, by comparing the two
  legs' derived owners, not by a stored flag. Pairing the two legs is described under
  "Transfers"; each pair reports `cross_owner`.
- **Owner writes are CLI-only.** `pf owner add|rename`, `pf account
  add|set-owner|unset-owner-change` and `pf txn set-owner` are owner decisions; the MCP surface
  only lists (`owner_list`, `account_owner_history`) and filters.

## Transfers

A movement between two tracked accounts is two transactions, one per account. Counted naively
it inflates both spending and income, so the owner links the two legs (`transfers.py`,
migration `005_transfer_link`); reports exclude linked transfers (see "Reports").

- **Candidates** (`pf transfer candidates [--window-days N]`, MCP `transfer_candidates`): an out
  leg and an in leg, neither linked, with `amount_minor` summing to zero (out negative; zero
  never pairs), the same currency, different accounts, and posting dates at most N days apart
  (default 3, 0..31). Cross-owner pairs are candidates too, flagged `cross_owner`. A row with
  `txn_investment.internal = 1` (a buy, a sale, a reinvestment) only moves money between cash and
  holdings inside one account, so it is left out before components are formed: it is neither
  offered nor able to make another pair ambiguous.
- **Ambiguity is reported, never guessed.** Candidate pairs form a bipartite graph; a component
  with exactly one pair is unambiguous, any other is reported whole as an ambiguous group with
  every leg and every possible pair. `pf transfer confirm --all-unambiguous` links only
  unambiguous pairs, recomputed inside its own write transaction; an ambiguous leg is linked only
  by an explicit `pf transfer confirm --txn A --txn B`.
- **Explicit confirm ignores the window**, which only filters suggestions; it refuses a missing
  or already-linked transaction, the same account on both legs, differing currencies,
  amounts that are not opposite, and an internal investment row on either leg.
- **Parts and links exclude each other.** A transaction with parts is never linked: an explicit
  `pf transfer confirm --txn A --txn B` refuses it (unsplit it first: `pf txn unsplit --txn N`)
  and links nothing, and `--all-unambiguous` skips such a pair and reports the count as
  `parts_skipped`, apart from `ambiguous_skipped`. Both checks run inside the link's write
  transaction. A confirmed leg is never split. Candidates still list a pair with parts, and a
  dismissal is unaffected.
- **One-sided transfers stay visible.** When the other account is not tracked there is no
  candidate and no link; the transaction is an ordinary row in `pf txn list`. Reports read it
  by its category: in a transfer-kind category it is not spending, income or an expense, and
  `pf report cashflow` shows it as a transfer in or out; uncategorized, it counts by sign.
- **Reversible; transactions are never changed.** A link is one `transfer_link` row;
  `pf transfer unlink --txn ID` (either leg) deletes it, which restores the prior state exactly.
  Triggers refuse invalid or duplicate links (including `REPLACE` and upserts), any update of a
  link, and changing the account, amount or currency of a linked transaction; `posted_on` stays
  editable. `pf transfer list` lists the links; `pf transfer list --non-cash` (CLI only) lists
  only those with a leg whose investment action is not `cash`, with each leg's action, so the
  owner can find links made by coincidence. A link already on an internal row is kept until the
  owner unlinks it, and unlinking it is final: `confirm` refuses to make it again.
- **Dismissing a pair that is not a transfer** (`pf transfer dismiss --txn A --txn B`, migration
  `013_transfer_dismissal`): a coincidence (a card charge and an unrelated deposit of the same
  amount) is recorded once as one `transfer_dismissal` row, whichever order the ids are given;
  repeating it is a no-op. It is validated like an explicit confirm (the window does not apply),
  except that it accepts a leg with parts or an internal investment row, and changes no
  transaction, category, tag or link. Candidates leave dismissed pairs out of the graph before
  components are formed, so a dismissed pair is gone from unambiguous pairs and ambiguous groups
  alike, and a group it shrinks to one pair is unambiguous (also for
  `confirm --all-unambiguous`). `pf transfer undismiss --txn A --txn B` deletes the row (the pair
  is suggested again when it still meets the candidate rule; undismissing a pair that is not
  dismissed is an error); `pf transfer list --dismissed` lists dismissals, newest first. An explicit
  `pf transfer confirm --txn A --txn B` still links a dismissed pair unless a leg is internal:
  the owner's override; the dismissal stays, inert while the pair is linked.
- **Transfer writes are CLI-only**, like owner writes (`pf transfer confirm|unlink|dismiss|
  undismiss`): the MCP surface only lists (`transfer_candidates`, `transfer_list`; the latter
  lists links only).

## Unsettled charges

A purchase the owner knows about before its transaction is imported (`charges.py`, migration 018).
It has one of three states, and **unsettled** covers the first two:

| State | Where it comes from | Account | How it ends |
|---|---|---|---|
| **Recorded** | the owner writes it down | optional | it is matched, or the owner removes it |
| **Pending** (not built) | the bank lists it, not posted yet | always known | it posts, or it disappears |
| **Posted** | an imported transaction | always known | it does not |

States can be skipped: a recorded charge goes straight to posted, and a pending item can exist with
nothing recorded. One purchase is one charge in whichever state, never two.

- **Never a `txn` row.** Charges have their own tables, and no report, balance, reconciliation,
  dedup or `txn` query reads them: posted figures are the same with or without them.
  `pf charge list` (MCP `charge_list`) shows them apart, with their state, age and a count and total
  per currency.
- **The state is derived, never stored** (`charges._state`): a charge with a `charge_match` row is
  `posted`, any other is `recorded`. Nothing creates or accepts `pending`.
- **Recording.** A date (not in the future), a non-zero amount, a currency, a description and, all
  optional, an account, category, tags, note, parts, receipts and orders, under the rules a
  transaction's follow. With an account the currency is the account's; without one it must be given.
  A charge with no account has no owner, never the default one, and an account or owner filter
  leaves it out and says so. The same date, amount and currency as another unsettled charge is
  reported, not refused.
- **Candidates** (`pf charge candidates`, MCP `charge_candidates`): the charge's currency and sign,
  its account when it has one (else every account), posted from 3 days before to 14 days after the
  charge date, within 25% of its amount. When the row was imported does not matter. Matched rows,
  confirmed transfer legs and internal investment rows are left out. These limits only filter
  suggestions; the owner can match a row outside them. Nothing matches without the owner, not even
  a single candidate, and no import path calls this module. A charge with no candidates gets
  `opposite_sign_count` when rows would fit if its sign were reversed, since it may have been
  entered the wrong way round; opposite signs still never match.
- **Matching** (`pf charge match`, MCP `charge_match`) is one-to-one. Another currency, sign or
  known account, an internal investment row and a side already matched are always refused, by the
  engine and by `charge_match_insert_guard`. It copies the details to the transaction, whose date,
  amount, currency, description, payee, dedup key and owner are never written:

  | Detail | Result |
  |---|---|
  | Category | set as manual when the transaction has none or a rule set it (the replaced one is named); another one set by hand is a conflict |
  | Note, parts | set when the transaction has none; different ones are a conflict |
  | Tags, orders | added; none is removed |
  | Documents | added with their note; a different note on the same document is a conflict |

  An unanswered conflict refuses the match; the owner answers each with `--keep-category`,
  `--keep-note`, `--keep-parts` or `--keep-document-notes` (`transaction` or `charge`), and a choice
  with no conflict is refused. `--dry-run` shows the difference, what is carried, every conflict and
  why a real run would refuse. A category carried to a transaction that was already split is stored
  but changes no figure, because reports use the parts; `category_unused` and the CLI say so.
- **A different amount** is shown, never fitted. Parts must sum to the posted amount before they are
  carried: the owner settles that on the charge with `pf charge split --amount`. Parts are refused
  on a confirmed transfer leg and an investment row, as for `pf txn split`.
- **A posted charge is frozen** and keeps its own copy of the details, so undoing the match returns
  it to recorded complete. Later edits on the transaction are not copied back. `pf charge unmatch`
  (CLI-only) undoes a wrong match: it deletes only the match, and lists what is still on the
  transaction, without knowing which of it was there before. A rule's category that the match
  replaced is not put back. `pf batch revert --force` and `pf txn drop-doubled-income --force` undo
  it as they delete the transaction; any other delete of a matched transaction fails its foreign
  key.
- **Removing** (`pf charge remove`, CLI-only) deletes a recorded charge, takes no snapshot and prints
  everything it held. A charge never posts or expires by itself.

**Room for pending.** Importing the bank's pending items is a later change that only adds to the
schema: a table `pending_item` with its account (NOT NULL), date, current amount, currency,
description and a nullable unique `charge_id`. No charge is rewritten.

- *Linked*: an unsettled charge with a linked item shows as `pending`. It is one purchase, counted
  once, and the charge row is not written.
- *Standing alone*: an item with no charge is its own row in the list, with a null `charge_id`.
- *Amount changes*: only the item is updated; the recorded amount stays on the charge.
- *Posts*: a linked item's charge gets a `charge_match` row and the item is deleted, so a later
  revert returns the charge to `recorded`, not to a hold that no longer exists. An item standing
  alone is deleted when its posted row is identified, and the transaction is then the only one
  counted.
- *Disappears*: the item is deleted, and its charge is `recorded` again exactly as it was.

Which amount an unsettled total uses for a linked item is left to that change.

## Reports

Read-only reports over the ledger (`reports.py`), each with `--json` and a read-only MCP tool
taking the same parameters (`report_spending`, `report_cashflow`, `report_owner_ledger`,
`report_net_worth`). They
never write. Every amount is integer minor units, grouped by currency and never summed across
currencies or converted. Each result carries `notes` stating what it excludes.

- **Filters.** `--month YYYY-MM`, or `--from DATE` / `--to DATE` (inclusive on `posted_on`,
  either alone is open-ended, neither means all time); `--month` with `--from`/`--to` is
  refused. `--owner NAME` filters by the derived owner (`txn_owner`, so owner periods and
  per-transaction overrides count) and needs an existing owner.
- **Linked transfers are excluded** (both legs) from spending and cash flow. An unlinked
  one-sided transfer is read by its category. While it is uncategorized it counts by sign (an
  outflow as spending and a cash-flow expense, an inflow as cash-flow income); giving it a
  transfer-kind category moves it out of those figures.
- **Internal investment movements are excluded** from spending and cash flow, whatever their
  category: the buys, sells and reinvestments an investment statement imported
  (`txn_investment.internal = 1`), which only move money between cash and holdings inside the
  account. Its contributions, withdrawals, income and fees stay ordinary rows.
- **`--tag NAME`** (spending and cash flow; MCP `tag`) keeps only the transactions carrying
  that existing tag (any case); the inclusion rules are otherwise unchanged.
- **`pf report spending --by category`** (the default): per exact category path (no
  roll-up to parents), the negated sum of unlinked transactions in expense-kind categories (a
  refund reduces its category, which may go to zero or below) plus uncategorized outflows as an
  explicit `(uncategorized)` row, with a share of the total. Excluded: income-kind categories
  (even an outflow), transfer-kind categories and uncategorized inflows (cash-flow income).
- **`pf report cashflow`**: per currency and month, income (positive amounts), expenses
  (negative, kept signed) and net, over the unlinked transactions that are uncategorized or in
  an income-kind or expense-kind category. Those in transfer-kind categories are reported apart,
  as `transfers_in_minor`, `transfers_out_minor` (kept signed) and `transfer_line_count`, and
  `net_minor` does not include them: `net_minor + transfers_in_minor + transfers_out_minor` is
  the figure the report gave as net before it separated them. They are in no income or expense
  figure of any report, so the count is where a row categorized as a transfer by mistake shows.
- **`--by tag`** (spending and cash flow): the same inclusion rules, one row per tag plus
  `(untagged)` last; cash flow then lists `tags` instead of `months`. Grouping by tag is
  **non-additive**: a transaction with several tags is in each of their rows, so the rows may
  sum to more than the total. The total (`total_minor`, `totals`) is always the de-duplicated
  total of the ungrouped report with the same filters, and a note says so. Without `--by tag`
  category totals are unchanged and still sum to 100%.
- **Itemized transactions** (see "Transaction parts") are read by their parts in spending and
  cash flow; one without parts is read as before. Each part is a line with its own amount and
  category, and its tags are its own plus the transaction's. Spending applies the category-kind
  rules above to each part (a refund part reduces its category; income-kind and transfer-kind
  parts are excluded), cash flow puts a transfer-kind part in the transfer figures only and
  classifies the others by sign, `--tag` keeps the parts carrying the tag, and `--by tag` counts
  a part's amount, never the whole transaction's, under each of its tags (where the bullets
  above say transaction, read part). A row's `txn_count` counts each transaction once. Period,
  owner and the linked-transfer and internal-movement exclusions apply to the transaction, so its
  parts go with it. The notes mention parts only when a part was read into the result.
- **`pf report owner-ledger`**: linked transfers whose legs have different derived owners,
  dated by the out leg, one row each (from owner, to owner, amount), grouped by currency and
  owner pair (names sorted: first, second). The running balance starts at 0 at the start of the
  period; positive means the first-named owner is owed. `--owner` keeps the pairs involving
  that owner. Rows are labelled `kind`: `transfer` for a linked transfer, `carried` for the
  balance carried at an owner change (one row per boundary and currency, dated on the boundary,
  naming the account, with no transaction ids; a negative balance runs from the new owner to
  the old). Spending and cash flow are flows and have no carried rows.
- **`pf report net-worth [--as-of DATE] [--every month|quarter] [--from DATE] [--owner NAME]
  [--household NAME ...] [--stale-days DAYS]`** (MCP `report_net_worth`, parameters `as_of`,
  `every`, `from_date`, `owner`, `household`, `stale_days`) takes its balances from balance
  snapshots, never from transactions. Per account in
  scope on a date (not closed on or before it; with `--owner`, the owner on that date is that
  owner): its latest balance on or before the date (same date: statement, then manual, then
  backfill) with that balance's own date, source and age in days, or "no balance", which
  contributes nothing. Balances are subtotalled per **account group** and totalled per
  currency, as Python ints; debts keep their negative ledger sign and are summed signed.
  `--as-of` defaults to today. The group is the account's `account_group` (`pf account add
  --group`, `pf account set-group --account A --group G | --clear`, CLI-only), else its type's
  default: checking, savings, cash `liquid`; investment `investment`; retirement
  `retirement`; credit_card, loan `debt`; other `other`; a valuation-only account `property`.
  `--household` names the owners whose accounts make up the total; the others' accounts are
  listed, marked outside, and summed per owner in `outside_household`, never in the total
  (per call; nothing is stored). The `series` is each month or quarter end from `--from` (else
  the first in-scope balance date) up to `--as-of`, then `--as-of` itself; without `--every`,
  each date from `--from` on which an in-scope account has a balance.
  **Staleness:** at `--as-of` each account is flagged `stale` when its balance is more than
  `--stale-days` (default 45, at least 0; a negative value is refused) days old; an account
  with no balance is not stale. **Reconciliation:** for each account in scope at `--as-of`
  other than investment, retirement and valuation-only ones (their value moves with the
  market, without transactions), each pair of consecutive balances d1 < d2 on or before
  `--as-of` (d1 on or after `--from` when given; the same-date precedence winner on each date)
  is compared with the sum of every transaction on the account with d1 < `posted_on` <= d2
  (a balance is end of day; linked transfers, refunds and every category included). A pair is
  listed in `reconciliation` only when it has transactions and they do not sum to the balance
  change (missing or duplicated rows), with both balances, the change, the transaction count
  and total, and the difference; sums are Python ints per currency. **Boundary
  explanation:** a listed pair may also carry `explained_by` when rows dated near one or both
  of its dates account exactly for the difference, as when a statement prints transaction
  dates (a purchase dated before the previous closing date) or a downloaded balance is stamped
  after rows it leaves out. Candidate groups are taken per date within 3 days on each side
  (a side never crosses the other balance date): for the j nearest posting dates, every row
  on them, then each import batch's rows on them; a row inside the pair's window contributes
  minus its amount, one outside plus its amount. First a single group whose contribution
  equals the difference (the first by j, then d1 before d2, before side before after side, day
  group before batch groups); only when none fits, one group at d1 plus a disjoint one at d2,
  accepted only when exactly one distinct row set matches (two or more is treated as
  coincidence). `explained_by` is a list of one or two parts `{boundary_as_of, counted, rows:
  [{txn_id, posted_on, amount_minor}]}` (`counted` true when the rows are inside the window);
  the pair stays listed, and a pair without the key has no boundary explanation. It means the
  difference *may* be a timing effect, not that no row is missing: a genuinely missing row
  whose amount happens to equal a unique boundary combination is shown with a note, so check
  the named rows.

## Categories and rules

- **Categories are hierarchical and addressed by path**: the names from the top down joined by
  `:`, e.g. `Food:Groceries`. Names go through the same cleaning as other names (trimmed,
  non-blank, no control/format characters) and cannot contain `:`; whitespace around each level
  of a path is ignored. The `category_path` view (migration `004_category_source`) is the one
  implementation of paths and of tree order (parents before children, siblings by name).
- **Category verbs are CLI-only owner decisions.** `pf category add --name N --kind K` adds a
  top-level category; with `--parent PATH` the parent must exist (nothing is created
  implicitly) and the child takes the parent's kind (`--kind` may be omitted; a different one
  is refused). `pf category rename --category PATH --to NAME` keeps the parent. There is no
  delete verb. `pf category list [--json]` lists `category_id`, `path`, `name`, `kind`,
  `parent` and `txn_count` (transactions assigned to exactly that category).
- **Provenance.** `txn.category_source` is `manual` (the owner chose it: `pf txn set-category`
  or the MCP `txn_set_category`), `rule` (a rule assigned it; `txn.category_rule` holds the
  rule's label) or NULL (uncategorized). 004 adds both columns in place and enforces with
  `BEFORE INSERT` / `BEFORE UPDATE` triggers that `category_source` is NULL exactly when
  `category_id` is, and that `category_rule` is set exactly when the source is `rule`; a CHECK
  on an added column would be tested against existing rows before they could be backfilled. A
  category set by hand before 004 is backfilled as `manual`.
- **Rules live outside the repository**, in the owner's private TOML file (see
  "Configuration"; `rules.example.toml` shows the format with invented content). Each
  `[[rule]]` has a unique `label`, usually a `match` text and an existing `category` path, and
  optionally `account`, `owner` (the transaction's derived owner, so a rule follows owner
  changes and overrides) and `direction` (`in`: amount > 0, `out`: amount < 0). `match` is a
  case-insensitive (`casefold`) substring of the payee or the description; imported
  descriptions are often one long raw string, so substrings, not equality. `match` is used
  exactly as written: leading and trailing spaces are significant (`"merchant1 "` does not
  match `merchant10`), and it may not be blank. `match` is optional when the rule has another
  condition (`account`, `owner`, `direction`, `min_amount` or `max_amount`): such a rule
  matches whatever the payee and description, even none; a rule with neither is refused.
  `account` is one account name or a list of names (`["Everyday checking", "Rewards card"]`):
  the rule applies when the transaction's account is any of them. Every listed name must
  exist, and repeated names are harmless. Category paths, unlike `match`, are
  case-sensitive (`Food:Coffee` is not `food:coffee`), as are account and owner names.
- **Amount bounds.** Optional `min_amount` and `max_amount` test the transaction's absolute
  amount: the rule matches only when `abs(amount) >= min_amount` (inclusive) and
  `abs(amount) < max_amount` (exclusive), so two rules sharing a boundary (`max_amount = "20.00"`
  on one, `min_amount = "20.00"` on the other) never overlap and leave no gap. The sign is
  ignored; `direction` is what tells purchases from refunds, and the two combine. An amount of
  0 matches `min_amount = 0` or a rule with only `max_amount`. Bounds are major units written
  as a TOML integer (`20`) or a TOML string parsed exactly by the money parser
  (`money.parse_scaled`, the core of `parse_amount`): an optional leading `+`, ASCII digits,
  at most one `.` or `,` separator with at most 3 digits after it (`.50` and `12.` are
  accepted), surrounding whitespace ignored. Refused: TOML floats (`20.0`, inexact), booleans,
  arrays, tables, dates, negative values (in a string any leading `-`, including `"-0"`),
  empty or non-numeric text, and in a string thousands separators, exponents, currency
  symbols, inner whitespace and more than 3 decimal places; also values of 10**12 or more,
  `max_amount` of 0 (nothing could match) and `min_amount >= max_amount`. A TOML integer may
  use any TOML integer notation (`1_000`, `0x14`); the TOML integer `-0` is 0. Bounds are converted once at load
  time to integer thousandths of a major unit (3 is the largest currency exponent in
  `money.CURRENCY_EXPONENTS`); each transaction's `amount_minor` is scaled from its own
  currency's exponent (2 unless listed there, as on import), so the comparison is exact
  integer arithmetic for every currency.
- **First match wins.** Rules are tried in file order; the first one whose filters and match
  fit assigns the category.
- **Validated whole, before anything is applied**: a regular file (devices, pipes and
  directories are refused without being opened), UTF-8 (a leading BOM is accepted), TOML
  syntax (including nesting too deep to parse), unknown keys, missing, empty, duplicate or
  non-string fields, unknown category, account or owner, a bad direction, and bad amount
  bounds.
  Errors name the rule by position and label and never echo unsanitised text; nothing is
  written.
- **Rule-assigned categories are derived; manual ones are never overwritten.** `pf categorize
  [--dry-run] [--account NAME] [--since DATE] [--until DATE] [--json]` (MCP `categorize`)
  re-evaluates every transaction in scope whose source is NULL or `rule`, in one transaction:
  a category is assigned, changed when another rule (or category) now wins, and cleared when
  no rule matches any more. `manual` rows are only counted (`manual_skipped`). It reports
  `assigned`, `changed`, `cleared`, `unchanged` (including rows that stay uncategorized),
  `manual_skipped` and `uncategorized_remaining`, plus each rule's match count. Without a
  configured rules file it is an error. A dry run also returns `rows`: each row whose category
  or rule tags would change, with its id, account, date, payee and description, the old and
  new category path and rule, and the tag changes (cleared and changed rows first). The CLI
  text lists the first 50, `--json` lists all, and MCP lists 200 plus `rows_truncated`. A real
  run returns counts only.
- **Manual assignment.** `pf txn set-category --txn ID [--txn ID ...] --category PATH`
  (source `manual`) or `--clear` (back to uncategorized, so the rules may assign it again);
  up to 500 ids, all or nothing. Clearing an uncategorized transaction and setting the manual
  category it already has are refused as no-ops, like `pf txn set-owner`.
- **At import**, when a rules file is configured, the new rows are categorized inside the
  import's own transaction (also on `--dry-run`), and the result's `categorized` count says
  how many. A rules file that is configured but missing or invalid does not stop the import:
  the rows stay uncategorized and the result's `warnings` (CLI `warning:` lines, also in
  `--json` and the MCP payload) say why. A wrong-typed `[paths].rules_file` in the config is a
  config error like any other.
- **Listing.** `pf txn list` (MCP `txn_list`) rows carry `category` (the path),
  `category_source` and `category_rule`, and filter by `--uncategorized` or `--category PATH`
  (exact; `--include-children` adds its descendants). A listing returns at most `--limit` rows
  (default 100, max 1000; page with `--offset`); the text output ends with a
  `showing a-b of N (truncated; …)` line when rows were left out, and `pf txn count` (MCP
  `txn_count`, `{"total": N}` in JSON) gives the exact total for the same filters, ignoring
  paging. The list and the count share one filter builder, so they cannot disagree.
- **MCP.** `category_list` (read), `categorize` and `txn_set_category` (write). Adding and
  renaming categories stay CLI-only, and no tool edits the rules file.
- **Tags** (migration `007_tag`) are a second, independent dimension: a transaction keeps one
  category and may carry any number of flat tags, for questions that cut across the tree
  (eligibility, who owes whom, a trip). Tags are not hierarchical; a `:` in a name is an
  ordinary character (`for:alex` is one name, never parsed). Names are unique regardless of
  case, and every lookup ignores case. `pf tag add --name N`, `pf tag rename --tag N --to M`
  (links are kept; a case-only rename is allowed) and `pf tag list [--json]` (`tag_id`,
  `name`, `txn_count`) are CLI-only owner verbs; there is no delete.
- **Rule tags.** A rule may have `tags = ["..."]` (existing tag names) as well as, or instead
  of, `category`; a rule needs at least one of the two. The category is still decided by the
  first matching rule *that has a category*, so a tag-only rule never blocks a category rule
  below it. Tags are additive: every matching rule with `tags` adds them, each labelled by the
  first rule that supplies it (`txn_tag.rule`). Rule tag links are derived like rule
  categories: on each run a link no matching rule still produces is removed, a missing one
  added and a changed label updated (`tag_counts`: `added`, `removed`, `relabelled`,
  `unchanged`, `manual_kept`; the CLI prints the line only when a count is non-zero). Tags are
  derived on manually categorized transactions too: a manual category protects the category,
  not the tags. Imports tag their new rows the same way.
- **Manual tags win.** `pf txn set-tags --txn ID [--txn ID ...] [--add NAME]... [--remove
  NAME]...` (MCP `txn_set_tags`; up to 500 ids, all or nothing, never changes the category)
  makes an added link `manual`, converting a rule link; rules never add over, remove or
  relabel a manual link. Removing deletes the link whatever its source, so a rule that still
  matches adds it back on the next `pf categorize` (the CLI says so); suppressing a rule tag
  on one transaction is not supported. A call that changes nothing, or names a tag in both
  lists, is refused. `pf txn list --tag NAME` (MCP `txn_list` `tag`) filters, combined with
  every other filter, and each row carries `tags` (`name`, `source`, `rule`). MCP has
  `tag_list` (read) and `txn_set_tags` (write); no tool creates or renames a tag.
- **Transaction notes.** `txn.note` (migration 014) is optional free text the owner writes on
  one transaction: `pf txn set-note --txn ID --note TEXT` sets or replaces it, `--clear`
  removes it (MCP `txn_set_note`, only for text the owner approved). Only the note changes,
  never the category, tags, owner or amount. Rules, imports and `pf categorize` never write
  it, so it survives a re-import and every categorize run. A note is trimmed, at most 200
  characters, free of control and format characters, and holds no run of 9 or more digits
  (any script), so an account or card number cannot be stored; refusals never echo the text.
  Each `txn list` row carries `note`, and `pf txn list|count --has-note` (MCP `has_note`)
  keeps only rows with one. Reports do not show notes.
- **Transaction parts.** A transaction may be itemized into parts (migration 016: `txn_part`,
  `txn_part_tag`), stored beside it; its own amount, date, description, owner, category, tags
  and note never change, and its category stays the fallback. `pf txn split --txn ID
  --submission FILE [--dry-run] [--json]` (MCP `txn_split`, `dry_run` a parameter, only for
  parts the owner approved) sets or replaces every part at once, all or nothing, from a JSON
  file `{"parts": [{"amount", "category", "label"?, "tags"?}]}` (read with the 1 MB
  submission loader, never echoed). Amounts are decimal text in the transaction's currency,
  non-zero, either sign (a refund line, a net salary's tax), and must sum exactly to the
  transaction's amount; the engine never invents a remainder. Categories of different kinds may
  mix. 1..500 parts; a label follows the note rules; part tags are existing tags only and are
  separate from the transaction's tags. Refused, with nothing stored: a sum mismatch, an
  unknown category or tag, a bad label, 0 or more than 500 parts, an identical replacement, a
  confirmed transfer leg and an investment-statement row. `pf txn unsplit --txn ID` removes
  them (CLI-only; there is no MCP unsplit). Split and unsplit check and write inside one
  `BEGIN IMMEDIATE`; no snapshot is taken, as for a note. Rules, imports and `pf categorize`
  never write parts, so they survive a re-import and every categorize run. A `txn list` row
  (CLI `--json`, MCP `txn_list`) carries `parts` only when the transaction has some, and the
  text line ends `(k parts)`; `pf txn show --txn ID` lists them. Reports read parts as
  "Reports" (**Itemized transactions**) states. `pf txn list|count` `--category` (with
  `--include-children`) and `--tag` also match a part's category or tags, `--uncategorized`
  treats an itemized transaction as categorized, and `--has-parts` (MCP `has_parts`) keeps only
  itemized ones. Under a category or tag filter an itemized row also carries `matched_parts`
  (the matching part positions, `[]` when only the transaction itself matched), and its text
  line ends `(k parts; matched 1, 2)` or `(k parts; matched none)`. A ledger without parts gives
  byte-identical list and report output.
- **Transaction documents.** A transaction may name the FilingCabinet documents its detail came
  from (a receipt), by sha256 only: one `external_ref` row each (`entity_type='txn'`,
  `system='filingcabinet'`, `ref_kind='sha256'`, the lowercase hash) with an optional note in
  `txn_document_note` (migration 017) under the transaction-note rules, including the refusal of
  a run of 9 or more digits. Several documents may back one transaction and one document several
  transactions; documents and parts are independent. The transaction itself never changes. The
  app never reads, moves or deletes a file, does not check the hash when it records it, and
  cannot tell whether a document belongs to a transaction, so the owner confirms each pairing
  first (`AGENTS.md`, "Documenting a transaction"). `pf txn record-filed --txn ID --sha256 HEX
  [--note TEXT]` (MCP `txn_record_filed`) records one: a stored reference again is a no-op
  (`unchanged`), a note on one that has none is added (`note_added`), and a different note is
  refused, never overwritten. `pf txn detach-filed --txn ID --sha256 HEX` (CLI-only) removes
  exactly that reference and its note, so the document can be recorded again; an absent one is
  refused. Both check and write inside one `BEGIN IMMEDIATE`; no snapshot is taken. `pf txn
  lookup --sha256 HEX` (MCP `txn_lookup`) lists the transactions a document is recorded against,
  newest first, and nothing (not an error) when there are none. A transaction row carries
  `documents` (`sha256`, `note`) only when it has some, `pf txn list`, `show` and `lookup` print
  each as a `filed <sha256>` line under the transaction, and `pf txn list|count --has-receipt`
  (MCP `has_receipt`) keeps only transactions with one. Triggers (017) refuse a `filingcabinet`
  reference on a missing transaction, a note on anything but such a reference and every note
  update, and delete a transaction's notes and its references of every system with it (also
  covering a reused transaction id). A ledger without references gives byte-identical output.
- **Transaction orders.** A transaction may name the retailer orders it paid for, as references
  only: one `external_ref` row each (`entity_type='txn'`, `system='order'`, the owner's source
  name in `ref_kind`, the retailer's order id in `ref_value`), with no migration, no note and no
  order contents. Several orders may be on one transaction and one order on several transactions
  (a charge per shipment, a later refund). The source is trimmed and lower-cased, at most 32
  characters matching `[a-z0-9][a-z0-9._-]*`, with no run of 9 or more digits. The order id is
  trimmed, at most 64 characters with no control or format characters, keeps its case (ids differing
  in case are different orders) and is stored as plain text; many ids are long digit runs, so only
  a run of 13 or more digits (card-number length) is refused. That rule sees unbroken runs only: a
  card number typed with separators is not caught. No engine refusal echoes the source or the id.
  The transaction itself never changes, and nothing can tell whether an order belongs to it, so
  the owner confirms each pairing first (`AGENTS.md`, "Documenting a transaction"). `pf txn
  record-order --txn ID --source NAME --order ID` (MCP `txn_record_order`) records one, and again
  is a no-op (`unchanged`); `pf txn detach-order` with the same arguments (CLI-only) removes
  exactly that reference, and an absent one is refused. The schema does not check that an `order`
  reference names an existing transaction, so both check and write inside one `BEGIN IMMEDIATE`;
  trigger `txn_references_removed` (017) deletes the references with their transaction. No
  snapshot is taken. `pf txn lookup --source NAME --order ID` (MCP `txn_lookup`) lists the
  transactions holding an order; a lookup takes `--sha256` or that pair, and both, neither or half
  a pair is an error (exit 1). A transaction row carries `orders` (`source`, `order`) only when it
  has some, `pf txn list`, `show` and `lookup` print each as an `order <source> <id>` line, and `pf
  txn list|count --has-order` (MCP `has_order`) keeps only transactions with one.

## Conventions (enforced in the schema where SQLite can)

- **Every table is STRICT**: a value that cannot be stored losslessly in the declared column type
  is rejected rather than kept under another type.
- **Money is integer minor units.** `amount_minor` is `INTEGER` in a STRICT table, so `12.5`,
  `'abc'` and blobs are rejected; a lossless `12.0` or `'12'` is converted and stored as the
  exact integer `12` (SQLite's STRICT rule; the engine stores nothing but integers). Write paths
  must pass Python `int`s; convert at the edges only.
- **Sign is account-relative.** Positive = money into the account (deposit, paycheck, card
  payment received); negative = money out (purchase, withdrawal, card charge). An importer
  normalises each source's sign convention to this one.
- **Dates are real calendar dates in ISO-8601 TEXT.** Date columns carry
  `CHECK (date(x) IS NOT NULL AND date(x) = x)`, so only canonical `YYYY-MM-DD` values naming a
  real day pass (`2024-13-45` and `2024-02-30` fail); the Python layer validates the same way with
  a friendly error. `*_at` timestamps are UTC ISO-8601.
- **Names are non-blank and trimmed**: `CHECK (length(trim(name)) > 0)` on `owner`,
  `institution`, `account` and `category`; the Python layer trims before writing.
- **Currency codes are three upper-case letters**: `CHECK (currency GLOB '[A-Z][A-Z][A-Z]')`; the
  CLI upper-cases input and rejects anything else.
- **Foreign keys are enforced**: `PRAGMA foreign_keys=ON` on every read-write connect, and for
  every migration but one that contains the exact line `-- pf:foreign-keys-off`
  (`db.FOREIGN_KEYS_OFF_DIRECTIVE`). Such a file runs SQLite's table-rebuild procedure with
  foreign keys off: the runner refuses it if the pragma did not take effect (a transaction was
  open), runs the script in one transaction, and commits only when `PRAGMA foreign_key_check`
  finds no violation in the whole database; otherwise everything rolls back. Foreign keys are
  switched back on on every path. `012_import_batch_account` is the first such file.
- **Migrations are forward-only.** Each `migrations/NNN_*.sql` runs once, in lexicographic order,
  in its own transaction, recorded in `schema_migrations`. Never edit an applied file; add the
  next number.
- **Canonical test pins.** Each surface has exactly one literal pin in the tests. Migrations:
  `ALL_MIGRATIONS` and the `migrations_applied` count in `tests/test_db.py` (guarded by
  `test_migrations_dir_matches_canonical_pin`). MCP tools: `test_tool_registry_canonical_pin` in
  `tests/test_hardening.py` (`READ_ONLY_TOOLS`, `WRITE_TOOLS`, `TOOL_NAMES`). Adding a migration
  or an MCP tool updates only those pins; every other test reads `conftest.all_migrations()` or
  the `mcp_server` constants, and never adds a new literal list.

## Data outside the repo

The repository is public and framework-only. The database (`[paths].data_dir`, local-only — not
a cloud-synced folder, because WAL sidecars corrupt under sync), downloaded statements, exports
and backups never enter the tree. `.gitignore` blocks `data/`, `inbox/`, `exports/`, `backups/`,
`config.toml`, SQLite files and sidecars, and `*.csv *.ofx *.qfx *.qif *.pdf *.xlsx`, with an
allow-list for `tests/fixtures/**` so fabricated fixtures can be committed. Encryption at rest
is not built; backups are described below.

## Storage and backups

The live database stays on a local disk, outside any cloud-synced folder. It runs in WAL mode,
and a sync client that copies or replaces the main file and its `-wal`/`-shm` sidecars at
different moments can leave a corrupt or silently rolled-back database.

Backups go the other way: `pf backup` writes a snapshot into the backup directory, which is
normally a cloud-synced folder. A snapshot is a single finished file
named `personalfinance-YYYYMMDDTHHMMSSZ.db` (UTC; `-1`, `-2`, ... is added rather than
overwriting an existing name). It is made with SQLite's online backup API from a read-only
connection, so the live database is never altered and committed WAL content is included. The
copy is written under a temporary `*.partial` name, must pass `PRAGMA integrity_check` and have
`schema_migrations`, and only then is renamed to its snapshot name; a failed backup leaves no
snapshot-named file. The backup directory may not be the live database's directory.
Snapshot files keep a WAL-mode header, so do not open them with other SQLite tools inside the
synced folder (that would create `-wal`/`-shm` files there); copy the file out first, or use
`pf restore`.

`pf migrate` takes the same snapshot automatically before applying pending migrations to an
existing database, and refuses to migrate if the snapshot fails or no backup directory is
configured (`--no-backup` opts out explicitly). Creating a new database, or running `migrate`
on an up-to-date one, takes no snapshot.

Retention runs after every successful, verified snapshot (`pf backup --no-prune` skips it): the
newest `[backup].keep_last` snapshots (default 14) are kept, plus the newest snapshot of every
calendar month (UTC, from the file name) forever. Pruning only ever deletes files whose names
match the snapshot pattern, directly inside the backup directory; it never descends into
subdirectories or touches any other file.

To restore, run `pf restore <snapshot>` (a bare file name is looked up in the backup
directory). The snapshot is verified first, copied to a temporary file beside the target,
verified again, and moved into place. If a database (or a stray `-wal`, `-shm` or `-journal`
sidecar) already exists at the target, restore refuses unless `--force` is given; with it the
old files are renamed, not deleted, to `<name>.replaced-<UTC timestamp>` plus the same sidecar
suffix, because restore is most often needed when the old database is damaged. If anything
fails after that rename, the old files are renamed back, so the result is either fully old or
fully new. Restore does not migrate: a snapshot from an older schema restores as-is, and
`pf status` then reports that the schema is behind until `pf migrate` is run. Delete the
`.replaced-*` files by hand once the restored database is confirmed good.

To undo a restore, run `pf restore <name>.replaced-<UTC timestamp> --force`. A source with
`-wal`/`-shm` sidecars beside it, such as an aside file, is read together with its WAL (through
a read-only connection and the online backup API), so commits that existed only in the WAL are
kept; the copy is still verified before it replaces anything. A source with a `-journal`
sidecar, which may be a hot rollback journal that a read-only reader cannot apply, is refused.

Snapshots are not encrypted, by the owner's decision (2026-12-03). The database is also largely
rebuildable: raw import files will live in FilingCabinet and text configuration in a future
private repository, so the snapshots are not the only copy of the source data.

## Ingest

`pf import <file> --account <name> [--profile <name>]` (and the MCP tool `import_file`) turns
one OFX/QFX or CSV statement file into ledger rows: deterministically, idempotently, and with guards against wrong
amounts and the wrong account. Statement files are untrusted input. For `pf import`, a path with
a directory part is used as given; a bare file name is taken from the current directory if it
exists there, otherwise from the inbox directory (the same rule `pf restore` applies to the
backup directory). For `import_file`, a relative name is always relative to the inbox.
Statement files reach the inbox through owner-directed retrieval (the `pf-fetch-records` skill:
the owner signs in, the agent finds the export, asks before each download, files it in the inbox,
dry-runs, and imports only after the owner agrees); an agent learns the inbox, documents and
playbooks locations from `paths`. The same skill keeps statement PDFs and other account
documents, with the owner's approval, in the documents directory; they are never imported.

`importer.import_statement` picks the format: a `.csv` file (any case) must come with a
`--profile` and is read by `import_csv`; any other file must not, and is read by `import_ofx`.
A CSV is never handed to the OFX parser or the reverse.

Pipeline (`importer.import_ofx`; CSV differences below):

1. **Read and hash.** The file must be a regular file of at most 20 MB. Its sha256 is the
   batch identity: a hash already in `import_batch.source_sha256` returns `already_imported`
   and writes nothing, whatever the account (an agent extraction is keyed by hash and account
   instead, below). Every batch records the account it was imported into. That result names where the earlier import went (`batch_accounts`,
   empty when all its rows were duplicates) and sets `account_matches` to false when that is
   not the requested account (null when unknown); the CLI also prints a `warning:` then. For
   `imported` and `dry_run`, `batch_accounts` is the account the new rows went or would go
   into (empty when there are none).
2. **Parse** (`ofx.py`). One small tokenizer handles OFX 1.x SGML (header block, unclosed
   leaf elements) and OFX 2.x XML, with no `xml` module, no DTDs and no entity expansion (only
   the five basic entities and numeric references are unescaped; `<!DOCTYPE>` is refused). The
   bytes are UTF-8 when they are valid UTF-8 containing any non-ASCII byte, whatever the header
   says (institutions mislabel; a multi-byte UTF-8 sequence is not plausible cp1252 text);
   otherwise the header charset is tried, then UTF-8, then cp1252, every decode strict: bytes
   that none of them can decode refuse the file with nothing imported (no replacement
   decoding, no silent fallback). Input is bounded (size,
   50,000 transactions, 1,000,000 elements, nesting depth), and truncated or unbalanced markup
   is refused. An element read singly (`TRNAMT`, `FITID`, `CURDEF`, `ACCTID`, the account
   block, `BANKTRANLIST`, `LEDGERBAL`, ...) that occurs twice in its parent, or a `STMTTRN`
   outside a statement's `BANKTRANLIST`, is refused rather than guessed at. Control, format
   (bidi overrides, zero-width), surrogate, private-use and unassigned characters in text
   become spaces, so a payee cannot disguise what a terminal shows; other scripts are kept.
   U+FFFD (the replacement character, which a lossy export can carry as bytes or as
   `&#xFFFD;`) in display text (a name, memo, security name, ticker or income type) also
   becomes a space, a run of them one space, since the original character cannot be recovered;
   identifiers (`FITID`, `UNIQUEID`, ...) are kept as written, so dedup keys never change.
   Bank (`STMTRS`), credit-card (`CCSTMTRS`) and investment (`INVSTMTRS`, see below)
   statements are read. Missing `FITID`, `DTPOSTED`, `TRNAMT`, `ACCTID` or `CURDEF` is an
   error naming the field and the transaction's position.
   Dates are the calendar date as written (first eight digits), validated, never converted
   between timezones. A transaction carrying its own `<CURRENCY>` aggregate is refused when
   that currency differs from the statement's `CURDEF` (its amount would be in another
   currency); one that repeats `CURDEF` is accepted.
3. **Guards, before any write.** Exactly one statement per file; statement `CURDEF` equals the
   account's currency; a credit-card statement goes only into a `credit_card` account and a
   bank statement never into one; an investment statement goes only into an `investment` or
   `retirement` account, and a bank or credit-card statement never into one; no `FITID` occurs twice in the file (some institutions emit
   bad ids, and merging or doubling would both be wrong); every amount converts exactly
   (`money.parse_amount`: `Decimal`, `.` or `,` separator, no rounding, no exponents, bounded
   magnitude).
4. **Account binding.** The fingerprint `HMAC-SHA256(key, BANKID + "|" + ACCTID)` (hex) is
   stored as an `external_ref` (`entity_type='account'`, `system='ofx'`,
   `ref_kind='acct_fingerprint'`) on the first import into an account. A later file must match
   one of the account's fingerprints, and a fingerprint bound to one account is refused for
   every other. The CLI-only `--rebind-account` (an owner decision, e.g. after a card is
   reissued) adds the new fingerprint to the account; while the key is intact it never binds a
   fingerprint to a second account (see the key paragraph below for what a lost key changes). Raw account and routing numbers are never stored, and messages show at most the
   last four characters. A rebind never removes or overwrites an earlier fingerprint, so the
   account's fingerprints (both systems) are its **binding history** and a file matching any of
   them imports without another rebind. An institution change (a merger, acquisition or
   platform conversion) is recorded as a rebind with the owner's note: `--rebind-label TEXT`
   (why) and `--rebind-from YYYY-MM-DD` (from when, not in the future), stored in
   `account_rebind` against the fingerprint row the rebind added. A note is accepted only with
   `--rebind-account` and only when the import actually adds a fingerprint (`added`); on a
   first binding, a match, or an unbound CSV import it is refused with nothing written. The
   import result carries it as `rebind_note`; `pf account binding-history --account NAME
   [--json]` lists each binding's date, system, `first`/`rebind` and note, never the
   fingerprint. The note is CLI-only, like the rebind.
5. **Dedup and conflicts.** Each transaction is keyed by `(account_id, 'ofx:' + FITID)`. An
   absent key is inserted (`new`); a present key with the same date and amount is a
   `duplicate` and skipped, and listed in the result's `duplicates` (ordinal, date, amount,
   description and the matched `txn_id`; every format); a present key with a different date or amount is a `conflict`:
   skipped, never overwritten, and reported with the existing row's id and both versions for
   the owner to decide. A re-import never rewrites an existing row's payee or description:
   a row whose text differs only in the file (a changed name, or one imported with a U+FFFD
   before the replacement character was cleaned) stays as it was stored, and changing stored
   text is not an import's job. **Possible duplicates across platforms:** the old and new platform's
   exports of the same period can carry different FITIDs, so they cannot be deduplicated by id.
   When the import adds a fingerprint (a rebind) or the account has more than one fingerprint,
   each row inserted as `new` is compared with the account's rows from other batches on
   `(posted_on, amount_minor)`; matches are listed in `possible_duplicates` (`ordinal`,
   `posted_on`, `amount_minor`, the matching `txn_ids`) with one warning giving the count, the
   date span and a `pf txn list` command to review them. The rows are still inserted (a dry
   run reports the same); nothing is dropped or merged. CSV imports share the check.
6. **One transaction.** The binding, the `import_batch` row, the `txn` rows (with their
   `txn_investment` rows) and the statement balance snapshot commit together or not at all (`BEGIN IMMEDIATE`). A file whose rows are all duplicates still records its
   batch, so its hash is remembered. `--dry-run` runs every step and rolls back.

**The fingerprint key.** Account and routing numbers have little entropy, so a plain hash
of them could be reversed by brute force from the database alone. The fingerprint is therefore
keyed with 32 random bytes kept in `personalfinance.key` (hex text) in the same directory as
the database file (it follows `--db` / `PF_DB`). The key is never stored in the database, and
so deliberately never reaches a snapshot: a copy of the database or a synced snapshot does not
reveal account numbers. The first real import that needs a binding creates the key exclusively
(never overwriting an existing file; owner-only permissions on POSIX, the folder's inherited
access rules on Windows); a dry run never creates it. A malformed key file is an error, never
silently replaced. `pf restore` leaves it alone.

If the key file is missing while any account is already bound, every import is refused, into
bound and unbound accounts alike (dry runs too): without the key the "fingerprint already bound
to another account" guard cannot recognise any old binding, so creating a fresh key silently
would let one account's statements into another. The remedy is to put the owner's copy of
`personalfinance.key` back, or for the owner to pass `--rebind-account` (CLI only, so an MCP
import is always refused in this state), which creates a new key and binds that account; each
other bound account then needs `--rebind-account` once on its next import, and until it has
been rebound the cross-account guard cannot protect it. In particular, after a key loss the
guarantee that a statement account is never bound to two ledger accounts no longer holds:
fingerprints made under the old key are unrecognisable, so `--rebind-account` cannot tell that
the same statement account is already bound to another account. The owner must check the
account name on each such rebind. If the key is replaced by a different
one, existing bindings simply stop matching: each bound account's next import is refused with
a message naming both causes (a file for another account, or a lost or replaced key) until it
is rebound. The owner may keep a copy of the key file in a password manager to avoid all of
this.

Sign: OFX `TRNAMT` is already account-relative for bank and credit-card statements alike
(negative = money out, e.g. a purchase or card charge; positive = money in, e.g. a deposit or
card payment), so amounts are stored as written.

**Investment statements** (`INVSTMTMSGSRSV1`/`INVSTMTRS`) are imported at cash level, through
the same pipeline and guarantees (sha256, binding, dedup, conflicts, one transaction, dry run,
CLI and MCP alike); securities, positions and holdings are not stored yet.

- **Account.** `INVACCTFROM` `BROKERID` + `ACCTID` stand in for `BANKID` + `ACCTID` in the
  fingerprint; neither is ever stored or shown.
- **Entries.** Each `INVTRANLIST` entry becomes one `txn` with its cash `TOTAL` as written
  (account-relative like `TRNAMT`), dated by `INVTRAN` `DTTRADE`, keyed `ofx:` + `FITID`:
  `BUY*` (`buy`), `SELL*` (`sell`), `REINVEST`, `INCOME` and `RETOFCAP` (`income`),
  `INVEXPENSE` and `MARGININTEREST` (`expense`), and `INVBANKTRAN`, whose `STMTTRN` is read as
  in a bank statement (`cash`: contributions and withdrawals). A `BUY*` total above zero or a
  `SELL*` total below zero is refused. Each new row also gets a `txn_investment` row with its
  action, whether it is internal, and `UNITS` / `UNITPRICE` as text (plain decimal shape, else
  refused).
- **Reinvestment** is income paid and spent inside the account, so it becomes two rows netting
  to zero: income of `+|TOTAL|` (key `ofx:<FITID>#income`, counted) and the internal
  reinvestment of `-|TOTAL|` (key `ofx:<FITID>`), whatever sign the file wrote.
- **Reinvestment with its own `INCOME` entry.** Some files report the same distribution as an
  `INCOME` entry too, so the two income rows would count it twice. The import pairs a `REINVEST`
  with an `INCOME` entry (not `RETOFCAP`) of the same `SECID` and the same absolute amount, at
  most 5 calendar days apart either way (`reinvest.PAIR_DAYS`), and leaves out the `#income` row.
  Each entry is used once: nearest date first, then file order. `INCOMETYPE` is not compared, and
  an entry without a `SECID` never pairs. Pairing runs inside the write transaction, because what
  the account already stores decides (first match wins):

  | Stored already | Its `INCOME` in the file | The import | `state` |
  |---|---|---|---|
  | `#income` row | none | today's two rows (duplicates) | not listed |
  | `#income` row | stored | nothing new; warns | `both_stored` |
  | `#income` row | not stored | leaves out the `INCOME` row | `kept_synthesized` |
  | reinvestment only | any | leaves out `#income` | `single` |
  | reinvestment only | none | leaves out `#income` | `reinvest_stored_alone` |
  | neither | none | two rows | not listed |
  | neither | new or an exact duplicate | leaves out `#income` | `single` |
  | neither | conflicts with its stored row | two rows, plus the conflict | `income_conflict` |

  Every import result carries `income_pairs` (`state`, `reinvest_ordinal`, `reinvest_posted_on`,
  `income_ordinal`, `income_posted_on`, `amount_minor`; empty for other formats and for
  `already_imported`), in the dry run too, and the CLI prints one `income pair:` line each. A
  left-out row is in none of `counts`. When an entry of the file belongs to a reinvestment whose
  income is stored twice, `warnings` says so (see "Doubled reinvestment income").
- **Refused entry types.** `TRANSFER` (shares in or out), `SPLIT`, `JRNLSEC`, `JRNLFUND` and
  `CLOSUREOPT` carry no cash amount (or none with a net effect on the account), and an unknown
  entry type cannot be read safely: either refuses the whole file, naming the entry and its
  position. Such a statement cannot be imported until positions are modelled.
- **Text.** The payee is the security's `SECLIST` `SECNAME` (with its ticker) when the entry's
  `SECID` resolves, else the identifier; the description is the entry type, its `INCOMETYPE`
  and `": "` + the `INVTRAN` `MEMO` (`BUYMF: Purchase`, `INCOME DIV: Quarterly dividend`,
  `INCOME DIV (reinvested)`), stable so rules files can match it. Contributions, withdrawals,
  income and fees categorize through the rules file as usual; a contribution's leg in a bank
  account pairs with it through the usual transfer candidates. Employer money with no bank leg
  is income in the reports unless it has a transfer-kind category.
- **Market value.** The statement's total market value (each position's `MKTVAL` plus
  `INVBAL` `AVAILCASH`, 0 when absent, per the cash rule below) as of `DTASOF` is the import's
  `ledger_balance` (the CLI's "ledger balance" line) and is recorded as a `statement` balance
  snapshot. With no `DTASOF`, no positions and no cash balance, or an amount that does not
  convert exactly, no snapshot is recorded and `warnings` says why; the file is still
  imported. Market movement is never a `txn`: it shows only as the difference between
  snapshots.
- **Cash rule.** Some brokers list the account's cash (a sweep or settlement money-market fund)
  both as a position and as `AVAILCASH`, so adding both would overstate the immutable snapshot.
  `AVAILCASH` is left out (`omitted`) only when a position has `UNITPRICE` 1, a `MKTVAL` equal
  to a non-zero `AVAILCASH`, and a `SECID` naming a `SECLIST` security whose OFX asset class is
  money market (`ASSETCLASS` `MONEYMRKT`, or an `MFINFO` `MFASSETCLASS` whose every `PORTION`
  is `MONEYMRKT`; institution-defined classes and names are ignored), with a warning. Otherwise
  it is `added` (`none` without `AVAILCASH`). A position whose `MKTVAL` equals a non-zero
  `AVAILCASH` but that fails the unit price or asset class test is ambiguous: the dry run adds
  the cash and warns, and a real import (CLI or MCP) is refused with nothing written until the
  owner chooses with the CLI-only `pf import <file> --account <name> --avail-cash add|omit`,
  which forces either treatment on any investment statement (refused for other statements).
  Every investment import result carries `balance_parts` (`cash_minor`, null without
  `AVAILCASH`; `positions_minor`; `total_minor`; `cash_rule`; `cash_rule_source` `auto` or
  `override`; `cash_fund_positions`, the detected cash-fund positions), printed by the CLI as
  a "balance parts" line; other results carry it as null. No schema change: the rule only
  decides the snapshot amount.
- **Known limitations.** A plan that reports payroll contributions only as `BUY*` entries shows
  internal buys and no contribution income. An income or fee row of an investment account can
  still pair with an unrelated equal amount elsewhere: dismiss such a pair. Find one already
  linked with `pf transfer list --non-cash`; unlink it and then dismiss the pair, or it is
  offered again. An `INCOME` and its `REINVEST` in two
  different files are both counted: the import warns and `pf txn list-doubled-income` shows them,
  unless the two files name the security differently. A reversal `REINVEST` is stored like a
  normal one, since files disagree on the sign. Reverting a batch can remove the only income row
  of a pair whose other half is in another batch: revert both and import again, or use
  `pf txn restore-reinvest-income`.

After an import that inserted at least one row, the CLI and the MCP tool take a snapshot and
prune (as `pf backup` does). The import is already committed at that point, so a missing
backup directory or a failed snapshot is a warning (stderr for the CLI, and `warnings` in the
`--json` output and the MCP payload), not an error. With a rules file configured, the new
rows are categorized inside the import transaction (see "Categories and rules").

**MCP confinement.** `import_file` reads only a regular file that, after resolving symlinks,
junctions and `..`, lies inside the configured inbox directory; with no inbox configured it
refuses. It opens the database read-write only after the "exists and fully migrated" gate, and
does not expose `--rebind-account`.

### CSV

A CSV export has no standard columns, sign convention or transaction id, so `import_csv` reads
every file through a named **mapping profile** (`csvfile.py`) from the owner's private profiles
file (see "Configuration"; the keys are documented in `profiles.example.toml`). A profile names
the date column and `strptime` format, either one signed `amount` column with `positive_means`
(`in` or `out`, no default) or `debit` and `credit` columns of unsigned magnitudes (debit
stored negative), the description and optional payee and id columns, an optional currency
(which must equal the account's; the account's currency is used), and the encoding (decoded
strictly, no fallback), delimiter, skipped rows and header flag. Columns are a header name or a
1-based position. The whole profiles file is validated on every import.

Amounts are read in `money.parse_amount`'s strict shape unless the profile opts in to
currency formatting with any of three keys, which apply to `amount`, `debit` and `credit`:
`currency_symbol` (1 to 3 characters, stripped only as a prefix: at the start, after the sign
or after the opening parenthesis), `thousands_separator` (`","` or `"."`; grouping must be
strict, 1 to 3 leading digits then groups of exactly 3, and the other character becomes the only
decimal separator) and `negative_parentheses` (`(12.34)` wrapping the whole value means
`-12.34`). `money.unformat_amount` rewrites such a cell to plain decimal text before the usual
exact conversion, so no float is used and the magnitude bound is unchanged; the sign from
parentheses is applied before `positive_means` or the debit sign. Dedup keys hash the parsed
`amount_minor`, so a plain and a currency-formatted export of the same rows match. Without the
keys a formatted amount is refused as before.

`amount_decimals = <N>` (an integer from 1 to 9; opt-in, CSV only) declares that the export
writes every amount with exactly N decimal places, as some investment-activity exports pad
`250.000000`. With it, an amount with any other count is refused (naming `amount_decimals`),
and places beyond the currency's must be zeros, which are dropped (`250.000000` with N = 6 is
25000 USD minor units); a non-zero extra digit (`250.001000`) is still refused with "refusing
to round". It applies after the format keys, to the plain text `unformat_amount` produced and
in whichever column carries the amount, and never to a row `skip_rows_where` leaves out.
Without the key nothing changes: the strict shape's decimal-places check is the only guard
against a thousands-grouped whole amount read through a profile with no `thousands_separator`
(`1,000` or `1.000` USD, `12,000` JPY is refused rather than read as 1.00 or 12), so OFX
`TRNAMT`, balance snapshots, agent extraction and rules bounds never take a declared count.
The exact count keeps that guard for every N but 3, because a single thousands group always
has exactly 3 digits after its separator; `amount_decimals = 3` is therefore refused when the
profiles file is checked unless `thousands_separator` is set, which fixes the decimal
separator. Do not set the key for a file whose amounts may carry thousands grouping unless
`thousands_separator` is declared.

`skip_rows_where = { column = <header name or position>, equals = [...], starts_with = [...],
ends_with = [...] }` (opt-in; not to be confused with `skip_rows`, the count of preamble
records) leaves rows out by one column's value, for exports that list each event twice (a fund
row and a mirror cash row). At least one list is required; each holds 1 to 50 non-blank texts.
A row is left out when its cell, trimmed and sanitised like other cells, equals, starts with or
ends with any entry: case-sensitive, compared verbatim, no regular expressions. The column may
be the description column. A skipped row is checked only for its field count and field length,
so a malformed file is still refused whole; its date, amount, description, id and account
identifier are not read or validated. Skipped rows are dropped before de-duplication, so
occurrence numbers count kept rows only and a file imports identically with or without
unrelated skipped rows between them. The result carries `skipped_rows` (the number left out;
None for an `already_imported` result, whose file is not parsed) beside `counts`, which they
are in none of; the CLI prints `skipped <n> (skip_rows_where)` when it is above zero.

The pipeline is the OFX one with these differences:

- **Refused whole.** A required column missing or ambiguous, a row with the wrong number of
  fields (including a blank line between data rows; trailing blank lines are ignored), an
  unparseable date, an amount `money.parse_amount` refuses, a currency-formatted amount the
  profile's format keys do not allow (a misplaced grouping character, an unbalanced
  parenthesis, another symbol, a parenthesised value that also has a sign), debit and credit
  both filled or both blank, a signed or parenthesised debit or credit, a blank required field,
  a repeated id, a field over 1,000 characters, malformed quoting or no data rows; under
  `amount_decimals`, an amount with another number of places or a non-zero extra digit; under
  `skip_rows_where`, a skipped row with the wrong field count or an over-long field, a skip
  column missing from the file, or every data row skipped: nothing is
  written, and the message names the data row, line and column but never echoes a description,
  id or account identifier.
- **Dedup key.** With an id column, `csv:id:<id>`. Without one,
  `csv:<sha256 of "<ISO date>|<amount_minor>|<normalised description>">#<n>`, where `<n>` is the
  0-based occurrence of that triple among the file's kept rows (those `skip_rows_where` does not
  leave out), in file order, and normalisation is Unicode
  NFKC, case-fold, and whitespace collapsed. A hash key embeds date and amount, so it can only be
  `new` or `duplicate`; a `conflict` can come only from an id key. The key, not the file hash,
  is what lets an overlapping export re-import without duplicates.
- **Account binding.** Where the profile names an identifier (`account_id_column`, one value on
  every row, or `account_id_cell` in the skipped rows), the fingerprint
  `HMAC-SHA256(key, "|" + identifier)` is bound exactly as for OFX but under `system='csv'`, so
  a card tail in a CSV never collides with the full `ACCTID` an OFX file bound; each format binds
  independently, and the lost-key guard counts both systems. With no identifier the import is
  `unbound`: no fingerprint, no key needed, and `--account` is the only guard, which the CLI
  prints and the MCP result lists in `warnings`.
- `format` is `csv`; `date_range` and `ledger_balance` are null.

**Documented limits** of the no-id key, each pinned by a test (`tests/test_import_csv.py`):

- (a) **A boundary day split across exports.** The occurrence index assumes both exports list a
  day's identical rows (same date, amount and description) in a stable order. For such rows
  the stored count for that day is the larger of the two exports' counts: when an export window
  cuts the day so that both files hold a different part of it, the rows only one of them holds
  beyond that count are silently taken as duplicates and missed.
- (b) **A description the institution changes between exports** (pending then posted, trailing
  reference numbers) makes a new key, so the row is imported again.
- (c) Two genuinely identical rows are told apart from a re-listed one only by their index.
- (d) A repeated id inside one file is refused, as a repeated `FITID` is.
- (e) Rows imported once from OFX and once from CSV get `ofx:` and `csv:` keys that never
  match; import an account from one format.

### Agent extraction

Some accounts (commonly loans and credit lines) offer no OFX/QFX or CSV export, only a
statement document. For those, `pf import-extraction <document> --account <name> --submission
<file.json>` (and the MCP tool `import_extraction`) imports rows an agent read from the
document (`importer.import_extraction`, validated by `extraction.py`). The engine never parses
the document: it is only read and hashed (same 20 MB cap, inbox lookup and, for MCP, inbox
confinement as `import_file`). The batch identity is (its sha256, the account): one document
holding statements for several accounts imports once per account, each a batch sharing the
hash, and re-submitting the same document for the same account is `already_imported`. A
batch from before migration `012_import_batch_account` whose account is unknown matches every
account, so it is never imported twice. `pf batch lookup --sha256 <hash> --account <name>`
(`import_batch_lookup(sha256, account)`) chooses among the batches linked to one document; by
hash alone with several linked, the lookup refuses and names each. The pipeline is the CSV one
with these differences:

- **The submission** is one JSON object (the CLI reads it from a file of at most 1 MB; the MCP
  tool takes the same fields as arguments): `rows` (1 to 50,000), each `posted_on`
  (`YYYY-MM-DD`), `amount` (decimal **text**, account-relative; a JSON number is refused, so no
  float reaches the engine), `description`, optional `payee` and `currency`; and optional
  `currency`, `period_start`/`period_end`, `opening_balance`/`closing_balance` (both or
  neither, ledger sign: a debt owed is negative) and `period_total`; for an investment or
  retirement account also a row `investment` object and `market_value` (below). Unknown keys,
  a bad date, an amount `money.parse_amount` refuses, a currency other than the account's, a blank
  description, a field over 1,000 characters, a row outside the stated period or a start after
  the end refuse the whole submission with nothing written. Messages name the row and field,
  never a description, payee, amount or date.
- **Account numbers.** There is no account-number field, and a description or payee holding a
  run of 9 or more ASCII digits (longer than any date or amount) is refused: the agent masks
  account and card numbers to their last 4 digits. The guard is a heuristic: a number written
  with separators (`1234-5678-9012`) or in non-ASCII digits is not caught, so the masking rule
  is the primary control.
- **Reconciliation.** The row sum in minor units must equal `closing - opening` and/or
  `period_total`, whichever are given; a mismatch is refused, with the expected and actual
  totals in the message, and there is no override. With no stated totals the import proceeds,
  `reconciliation.status` is `not_reconciled`, and `warnings` says so (the CLI prints it).
  Reconciliation checks the submitted rows, not the stored ones, so `reconciliation` also
  carries `stored_sum_minor` (the rows counted `new`) and `not_stored` (`duplicate` +
  `conflict`): a reconciled submission with rows not stored gets a not-stored warning (also
  when the dropped rows net to zero), and a `not_reconciled` one with duplicates a warning that
  they may be real repeated rows. The result's `date_range` is the stated period and `ledger_balance` the closing balance (or the
  `market_value`) as of the period end, with `balance_source` naming which.
- **Investment statements.** A broker's download often reaches back only a limited time, so
  an `investment` or `retirement` account's older history is extracted too. Each row may carry
  an `investment` object, on every row or on none (a partial set is refused naming the first
  row without one): `action` (`buy`, `sell`, `reinvest`, `income`, `expense`, `cash`, the OFX
  path's vocabulary; `extraction.ACTION_INTERNAL`), optional `units` and `unit_price` as
  decimal text, sanitised and checked as in the OFX path and never converted. `internal` is
  derived from the action (buy, sell, reinvest) and refused if submitted; the row gets a
  `txn_investment` row, so the reports leave it out exactly as an OFX one. A `buy` with a
  positive amount or a `sell` with a negative one is refused (as for OFX); zero and the other
  actions are not checked. The object on any other account type refuses the submission.
  `market_value` (decimal text, ledger sign) needs `period_end`, is refused with
  `closing_balance` (one statement balance per batch) and for any other account type, and is
  recorded as the batch's first-wins `statement` snapshot; it never enters reconciliation, so
  these statements reconcile through `period_total`, the net cash movement. The result adds
  `internal_rows` and `balance_source` (both None for `already_imported`). The dedup key is
  unchanged (the action is not in it). Internal rows count in `stored_sum_minor` and are listed
  in `duplicates` when dropped, and `--add-missing` gives an added row its `txn_investment`
  row. An OFX download later imported over the same dates is the owner's concern: `ext:`
  and `ofx:` keys never match, so overlapping rows import twice.
- **Dedup key.** `ext:<sha256 of "<ISO date>|<amount_minor>|<normalised description>">#<n>`,
  exactly the CSV no-id key under its own prefix, so it can only be `new` or `duplicate`, an
  overlapping statement re-imports without duplicates, and the CSV limits (a), (b) and (c)
  above apply (a changed description and a shifted occurrence count are pinned by
  `tests/test_import_extraction.py`). An `ext:` key never matches a
  `csv:` or `ofx:` key: import an account from one source kind. Dedup spans the account's
  batches, and the occurrence count only separates identical rows inside one submission, so a
  row a later statement repeats is a `duplicate` even when it is a real new row (a disputed
  charge billed again with its original date and text): the statement totals cannot tell it
  from an overlapping period, so it is listed in `duplicates`, warned about, and left to the
  owner.
- **Adding missing rows.** `pf import-extraction <document> --account A --submission S
  --add-missing` (CLI only, the owner's decision) adds to the document's existing batch for
  the account exactly the submission's rows the batch lacks, matched by `extraction.key_hash`
  (the key before `#<n>`) as a multiset. It is refused, writing nothing, when the document has
  no extraction batch for this account, the submission states no totals (`market_value` alone
  does not count) or does not reconcile, or it does not hold every row the batch stored. An
  added row takes the account's next free occurrence for its hash and joins the batch; no
  statement balance is recorded (`ledger_balance` / `balance_source` None), the result's
  status is `missing_added` with the rows in `added`, and a second run adds nothing.
- **Provenance** is batch-level: the batch's `format` is `extraction`, so every row of such a
  batch is agent-extracted, and `pf batch list` / `import_batch_list` tell it from `ofx` and
  `csv`. No migration was needed (`import_batch.format` has no CHECK).
- **Unbound.** A submission carries no account identifier, so no fingerprint is bound and no
  key file is read; `--account` is the only guard, which the CLI prints and the MCP result
  lists in `warnings`. The owner reviews a dry run before any commit (`AGENTS.md`, Extraction
  procedure).

### Checking a statement against an account

A download can leave out rows that the statement for the same period prints. `pf check-extraction
--account <name> --submission <file.json> [--json]` and the MCP tool `check_extraction`
(`importer.check_extraction`) list the submitted rows the account lacks. The submission is the one
`import-extraction` takes, validated and reconciled by the same code with the same refusals; a
valuation-only account is refused. No document is needed. Both surfaces use a read-only connection,
and nothing is written: no row, batch, balance, binding or key file.

- **Matching.** A row is matched by a transaction of the account with the same date and amount,
  whatever imported it and whatever its description, internal investment rows included; an itemized
  transaction counts by its own amount. Matching is one-to-one.
- **Near date.** After every exact match is taken, a missing row may name the date of an unmatched
  transaction of the same amount at most 5 days away (`importer.NEAR_DATE_DAYS`). Per amount, rows in
  date order each take the earliest unused date in reach, which names as many rows as possible but
  not always the nearest date. The row still counts as missing.
- **Result.** `counts` (`submitted`, `matched`, `missing`, `near`), `missing` (`ordinal`,
  `posted_on`, `amount_minor`, `description`, `near_date` or null), `date_range`, `reconciliation`
  and `warnings`: one when no totals are stated, and one when no row matches, since reversed signs
  can still reconcile. Missing rows are a result, not an error: the CLI exits 0.

Limits:

- Dates are exact, so a row the download dates differently is listed as missing, and a near date is
  only a hint. With several equal amounts it may name the wrong row.
- An unrelated transaction of the same date and amount counts as a match, and among equal submitted
  rows the earlier ones match first.
- A recorded unsettled charge is not a transaction, so its row is missing until it is imported.
- Transactions that the statement lacks are not reported.
- Importing the checked submission into an account fed by a download stores the rows it already
  holds twice, because `ext:` keys never match `ofx:` or `csv:` ones. A missing row added by
  extraction is stored twice too, with no warning, if a later download includes it.

### Reverting a batch

`pf batch revert <id> [--dry-run] [--force] [--json]` (CLI-only, like `pf restore`; there is no
MCP tool) removes one import batch and the rows it created, leaving the rest of the database
intact, so recovering from a wrong import no longer means restoring a whole snapshot.

- **What goes.** The batch's `txn` rows and, for those rows, their `txn_tag`, `txn_part`,
  `txn_part_tag`, `txn_investment`,
  `transfer_link` and `transfer_dismissal` rows; the batch's `balance_snapshot` rows (a
  statement balance, or an investment import's market value); every `external_ref` row on a
  removed transaction, the batch (its FilingCabinet reference) or a removed balance, with the
  `txn_document_note` rows on those references (a receipt or a retailer order is not a refusal
  reason: it goes without `--force`); and the `import_batch` row itself. Rows of other batches,
  and the account (with its fingerprint binding), are never touched. Rule categories and rule tags
  are derived data and go with their rows.
- **Refusals.** Without `--force` the revert is refused, naming each reason and its txn ids,
  when a batch transaction carries an owner edit (a manual category, a note, an owner
  override, a manual tag, parts) or is in a transfer link or dismissal. `--force` removes them with
  the batch; the other leg of a transfer, in another batch, stays and is simply unlinked.
- **Matched charges.** A batch transaction matched to an unsettled charge is a refusal reason too,
  even when only a receipt or an order was carried over. The dry run names the charge (JSON key
  `charges`, present only when there is one). `--force` deletes the match, and the charge is
  recorded again with its own copy of the details (see "Unsettled charges").
- **Dry run.** `--dry-run` lists, per table, the count and ids that would go, plus the
  refusals, and writes nothing (no snapshot either). It is what a real revert then removes.
- **Snapshot first.** A real revert needs the backup directory: it snapshots the database
  before any write (`backup.create_backup`, then pruning under the same retention rules as
  `pf backup`), and a missing backup directory or a failed snapshot refuses with nothing
  changed. There is no opt-out.
- **Atomic.** The removal is one `BEGIN IMMEDIATE` transaction with foreign-key checks deferred
  to its COMMIT; the plan and the refusals are recomputed inside it. Any failure rolls the
  whole revert back. Migration `015_batch_revert` lets a statement balance be deleted only
  once its batch row is gone, which only this transaction reaches.
- **No marker.** The batch row is deleted, not marked, so the same source file imports again
  (both batch identity indexes are freed), and a second revert of the id, like any unknown id,
  exits 1 (`unknown, or already reverted`). The audit trail is the pre-revert snapshot and the
  printed report.
- **Overlapping batches.** Rows a later overlapping batch skipped as duplicates of the
  reverted batch's rows are not re-created, and that later file still reads as
  `already_imported`. Recover by reverting both batches and importing again, by `pf
  import-extraction --add-missing` for an extraction batch (it re-adds the rows the batch
  lacks), or by `pf restore`.

### Doubled reinvestment income

Reinvestments imported before the pairing above, or whose `INCOME` arrived in a later file, have
their income stored twice. Three CLI-only verbs (no MCP tool) find and correct that; each names a
reinvestment by its own txn id, which none of them changes.

- **Listing.** `pf txn list-doubled-income [--account NAME] [--json]` (read-only) pairs the stored
  rows by the import's rule. Stored rows carry no `SECID`, so the same payee (the security's name)
  within one account stands in for it; two securities sharing a name could be confused, so nothing
  is removed automatically. An `INCOME` row that already pays for a reinvestment stored without an
  `#income` row is used up and makes no other one a double.
- **Removing.** `pf txn drop-doubled-income --txn ID [--txn ID ...] [--dry-run] [--force] [--json]`
  removes only the `#income` row of each named reinvestment, with the rows hanging off it (a
  receipt or order reference is listed and goes with it), all or nothing. The other rows, the
  batch and the balances stay. A reinvestment without an `#income` row is reported as
  `already_single`, so a second run does nothing, takes no snapshot and exits 0. An id that is not
  an OFX reinvestment, or whose `#income` row is its only income, refuses the whole run.
- **Refusals.** Owner edits and transfer pairing, the same list as `pf batch revert`, on the row to
  remove or on the `INCOME` row that stays refuse without `--force`. So does an unsettled charge
  matched to the row to remove, which `--force` returns to recorded; one matched to the row that
  stays is unaffected. When the row that stays does
  not count as income (a category that is not an income one, on it or on a part, or a transfer
  link), the run refuses even with `--force`, because the income would be counted zero times:
  correct that row first. The same check covers the `INCOME` rows of equal distributions of the
  security within 15 days that are already single, since rows are paired anew on every run. When
  the removed row has a category and the row that stays has none, the dry run and the result name
  the latter (`kept_uncategorized`).
- **Snapshot and atomicity** are those of `pf batch revert`: a snapshot before any write, no
  opt-out, and one `BEGIN IMMEDIATE` transaction that recomputes the plan and the refusals.
- **Restoring.** `pf txn restore-reinvest-income --txn ID [--dry-run] [--json]` puts the `#income`
  row back as an import without an `INCOME` entry would have stored it, in the reinvestment's
  batch: the remedy for a wrong pair at import, or for a wrong removal. The row has no category
  until `pf categorize`. A second run does nothing. It only adds one row, so it takes no snapshot.
- **Limits.** Nothing records the owner's decision, so a restored row is listed as doubled again
  and overlapping files warn about it.

Not built yet: other formats (XLSX, QIF), and PDFs, which are stored in FilingCabinet with the
batch pointing at them through `external_ref` (by sha256) rather than copying bytes.

## Integrations

`external_ref (entity_type, entity_id, system, ref_kind, ref_value)`, unique across all five, lets
any local row reference a record in another app (`system` = `filingcabinet`, `pemr`, ...; `ref_kind`
= `sha256`, `document_id`, ...) without a schema change per app. It is polymorphic, so it has no
foreign key. FilingCabinet references sit on import batches (the statement file), on `manual` /
`backfill` balance snapshots (the document a balance was read from; see "Balance snapshots"), on
transactions (a receipt) and on unsettled charges. Retailer orders on transactions and unsettled
charges use the same table with `system='order'`, which is not an app (see "Categories and rules",
transaction orders). Details and the verified facts about each sibling:
[Architecture_Integrations.md](Architecture_Integrations.md).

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

## Layout

```
personalfinance/        Python package (the engine)
  config.py             config + database path resolution
  db.py                 connect (rw / read-only), migrations runner (sets WAL), gates, status
  accounts.py           owner add|list|rename; account/institution add, list, set-owner,
                        owner history, unset-owner-change
  backup.py             verified snapshots, retention pruning, restore
  money.py              exact decimal text <-> integer minor units
  ofx.py                OFX 1.x/2.x statement parser (untrusted input; no database)
  importer.py           statement import engine: guards, account binding, dedup, one transaction
  ledger.py             read queries: transactions (derived owner), import batches; the
                        per-transaction owner override
  cli.py                argparse entry: pf migrate | status | owner add|list|rename
                        | account add|list|set-owner|owner-history|unset-owner-change
                        | backup | restore | import | txn list|set-owner
                        | batch list
  mcp_server.py         FastMCP wrapper (read tools + one confined write tool); `mcp` SDK
                        imported lazily (optional extra)
AGENTS.md               the contract for any agent operating the app
migrations/NNN_*.sql    forward-only schema migrations
tests/                  pytest suite; tests/fixtures/ is the only place synthetic statements live
config.example.toml     copy to config.toml (gitignored)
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
- Playbooks (the owner's private notes on how retrieval works at each institution, one
  `<slug>.md` per institution, read and updated by the `pf-fetch-records` skill):
  `--playbooks-dir` flag > `PF_PLAYBOOKS_DIR` env var > `[paths].playbooks_dir`, with the same
  relative-path rule. It lives outside the repository, typically in the owner's private data
  repository; institution-specific knowledge never enters this repo.
- `pf paths [--json]` (MCP read tool `paths`) reports where `db`, `inbox_dir`, `backup_dir` and
  `playbooks_dir` resolve to (an absolute path, or null when not configured) and whether each
  exists. It opens no database, so it works before `pf migrate`, and it never lists the key
  file.
- The MCP server has no per-call flags, so it resolves exactly as the CLI does with none.
- Bad input (missing explicit config, malformed TOML, wrong value types, a non-SQLite file,
  schema rejections) prints one `error: ...` line and exits 1; MCP tools raise a tool error.

## Database access

- **Only `pf migrate` writes schema.** It alone creates the file, sets WAL journal mode, and
  creates `schema_migrations`. It refuses a non-SQLite file and a database that has tables but no
  `schema_migrations` (foreign or half-migrated), changing nothing. `pf restore` is the one
  other command that changes the database file: it replaces it wholesale with a verified
  snapshot and never migrates (see "Storage and backups").
- **A database is migrated** when `schema_migrations` records every file in `migrations/`. Any
  other state (missing, empty, foreign, half-migrated, behind) fails every other command and
  every MCP tool with a clear message.
- **Read paths cannot write.** `pf status`, `pf owner list`, `pf account list|owner-history`,
  `pf txn list`, `pf batch list` and the MCP read tools check the database on a read-only connection (URI
  `mode=ro`) and read through it; pointing them at the wrong file never converts or decorates
  it. Write commands (`pf owner add|rename`, `pf account add|set-owner|unset-owner-change`,
  `pf txn set-owner`, `pf import`) and the
  MCP write tool `import_file` run the same checks
  read-only first, then open read-write.
- **SQLite 3.37 or newer** is required (STRICT tables); `migrate` checks and says so. Python
  3.11+ builds normally bundle a newer SQLite, but Linux builds use the system library.

## Data model

`migrations/001_init.sql`, `migrations/002_owner.sql`, `migrations/003_owner_period.sql`:

| Table | Purpose |
|---|---|
| `owner` | whose money an account holds (unique non-blank name); at most one row has `is_default = 1` (partial unique index); 002 creates `Primary` as the default |
| `institution` | bank, card issuer, broker (unique name) |
| `account` | one account (unique name); `owner_id` (required; the current owner, kept equal to the latest owner period's); `type` in `checking`, `savings`, `credit_card`, `investment`, `retirement`, `loan`, `cash`, `other`; `currency` (default `USD`); `opened_on` / `closed_on` |
| `account_owner_period` | who owns an account from which date: `account_id`, `owner_id`, `effective_from`; `UNIQUE(account_id, effective_from)`; every account has an initial period from `0001-01-01` (see "Owners") |
| `category` | hierarchical via `parent_id`; `kind` in `income`, `expense`, `transfer`; sibling names unique |
| `import_batch` | one imported source file: `source_sha256` (unique), `format`, `original_filename`, `imported_at` |
| `txn` | one posted transaction: `account_id`, `posted_on`, `amount_minor`, `currency`, `description`, `payee`, `category_id`, `import_batch_id`, `dedup_key`, `owner_override_id` (usually NULL); `UNIQUE(account_id, dedup_key)` |
| `external_ref` | the integration seam (below) |
| `schema_migrations` | applied migration filenames and when |
| `txn_owner` (view) | each transaction's derived owner and whether it is overridden (see "Owners") |

Deliberately absent for now: balances/snapshots, holdings/lots, budgets, splits, transfer
pairing, rules. Each arrives as a new migration when a need is discovered.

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
  `account` while `txn` references it (the migration header has the details).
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
  `pf txn set-owner` likewise refuses setting the override a transaction already has, and
  clearing one it does not have.
- **Carried balance (decided; for reports, issue #12, to implement).** The account balance
  carried across an owner-change boundary is treated as a cross-owner transfer from the old
  owner to the new owner, unless it is zero. It is derived in reports, never stored as a row.
- **Owners are never created implicitly.** `pf account add --owner NAME` and every `--owner`
  filter require an existing owner; an unknown name is an error (it lists no other owners), so
  a typo cannot start a new owner. Omitting `--owner` on `account add` means the default owner.
- **Listings span all owners unless filtered.** `pf account list`, `pf txn list` and their MCP
  tools take an optional `owner` filter. Account rows carry and filter by the **current**
  owner; transaction rows carry and filter by the **derived** owner (plus `owner_overridden`).
  On `txn list` the `owner` and `account` filters are combined with AND, so naming an account
  none of whose transactions belong to that owner returns no rows rather than an error. Totals and
  reports (not built yet) are to be computed per owner.
- **A transfer between accounts of different owners is still a transfer**, never income or
  expense for either owner. It is identified as cross-owner by derivation, by comparing the two
  legs' derived owners, not by a stored flag. Pairing the two legs is the transfer-matching work
  (issue #7).
- **Owner writes are CLI-only.** `pf owner add|rename`, `pf account
  add|set-owner|unset-owner-change` and `pf txn set-owner` are owner decisions; the MCP surface
  only lists (`owner_list`, `account_owner_history`) and filters.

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
- **Foreign keys are enforced**: `PRAGMA foreign_keys=ON` on every read-write connect.
- **Migrations are forward-only.** Each `migrations/NNN_*.sql` runs once, in lexicographic order,
  in its own transaction, recorded in `schema_migrations`. Never edit an applied file; add the
  next number.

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

`pf import <file> --account <name>` (and the MCP tool `import_file`) turns one OFX/QFX
statement file into ledger rows: deterministically, idempotently, and with guards against wrong
amounts and the wrong account. Statement files are untrusted input. For `pf import`, a path with
a directory part is used as given; a bare file name is taken from the current directory if it
exists there, otherwise from the inbox directory (the same rule `pf restore` applies to the
backup directory). For `import_file`, a relative name is always relative to the inbox.
Statement files reach the inbox through owner-directed retrieval (the `pf-fetch-records` skill:
the owner signs in, the agent finds the export, asks before each download, files it in the inbox,
dry-runs, and imports only after the owner agrees); an agent learns the inbox and playbooks
locations from `paths`.

Pipeline (`importer.import_ofx`):

1. **Read and hash.** The file must be a regular file of at most 20 MB. Its sha256 is the
   batch identity: a hash already in `import_batch.source_sha256` returns `already_imported`
   and writes nothing. That result names where the earlier import went (`batch_accounts`,
   empty when all its rows were duplicates) and sets `account_matches` to false when that is
   not the requested account (null when unknown); the CLI also prints a `warning:` then. For
   `imported` and `dry_run`, `batch_accounts` is the account the new rows went or would go
   into (empty when there are none).
2. **Parse** (`ofx.py`). One small tokenizer handles OFX 1.x SGML (header block, unclosed
   leaf elements) and OFX 2.x XML, with no `xml` module, no DTDs and no entity expansion (only
   the five basic entities and numeric references are unescaped; `<!DOCTYPE>` is refused). The
   bytes are UTF-8 when they are valid UTF-8 containing any non-ASCII byte, whatever the header
   says (institutions mislabel; a multi-byte UTF-8 sequence is not plausible cp1252 text);
   otherwise the header charset is tried, then UTF-8, then cp1252. Input is bounded (size,
   50,000 transactions, 1,000,000 elements, nesting depth), and truncated or unbalanced markup
   is refused. An element read singly (`TRNAMT`, `FITID`, `CURDEF`, `ACCTID`, the account
   block, `BANKTRANLIST`, `LEDGERBAL`, ...) that occurs twice in its parent, or a `STMTTRN`
   outside a statement's `BANKTRANLIST`, is refused rather than guessed at. Control, format
   (bidi overrides, zero-width), surrogate, private-use and unassigned characters in text
   become spaces, so a payee cannot disguise what a terminal shows; other scripts are kept.
   Bank (`STMTRS`) and credit-card (`CCSTMTRS`) statements
   are read; investment statements are refused explicitly. Missing `FITID`, `DTPOSTED`,
   `TRNAMT`, `ACCTID` or `CURDEF` is an error naming the field and the transaction's position.
   Dates are the calendar date as written (first eight digits), validated, never converted
   between timezones. A transaction carrying its own `<CURRENCY>` aggregate is refused when
   that currency differs from the statement's `CURDEF` (its amount would be in another
   currency); one that repeats `CURDEF` is accepted.
3. **Guards, before any write.** Exactly one statement per file; statement `CURDEF` equals the
   account's currency; a credit-card statement goes only into a `credit_card` account and a
   bank statement never into one; no `FITID` occurs twice in the file (some institutions emit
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
   last four characters.
5. **Dedup and conflicts.** Each transaction is keyed by `(account_id, 'ofx:' + FITID)`. An
   absent key is inserted (`new`); a present key with the same date and amount is a
   `duplicate` and skipped; a present key with a different date or amount is a `conflict`:
   skipped, never overwritten, and reported with the existing row's id and both versions for
   the owner to decide.
6. **One transaction.** The binding, the `import_batch` row and the `txn` rows commit together
   or not at all (`BEGIN IMMEDIATE`). A file whose rows are all duplicates still records its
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

After an import that inserted at least one row, the CLI and the MCP tool take a snapshot and
prune (as `pf backup` does). The import is already committed at that point, so a missing
backup directory or a failed snapshot is a warning (stderr for the CLI, `warnings` in the MCP
payload), not an error.

**MCP confinement.** `import_file` reads only a regular file that, after resolving symlinks,
junctions and `..`, lies inside the configured inbox directory; with no inbox configured it
refuses. It opens the database read-write only after the "exists and fully migrated" gate, and
does not expose `--rebind-account`.

Not built yet: CSV and other formats, an undo verb (recovery from a wrong import is
`pf restore`), and PDFs, which are stored in FilingCabinet with the batch pointing at them
through `external_ref` (by sha256) rather than copying bytes.

## Integrations

`external_ref (entity_type, entity_id, system, ref_kind, ref_value)`, unique across all five,
lets any local row reference a record in another app (`system` = `filingcabinet`, `pemr`, ...;
`ref_kind` = `sha256`, `document_id`, ...) without a schema change per app. It is polymorphic,
so it has no foreign key. Details and the verified facts about each sibling:
[Architecture_Integrations.md](Architecture_Integrations.md).

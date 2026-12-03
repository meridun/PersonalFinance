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

## Layout

```
personalfinance/        Python package (the engine)
  config.py             config + database path resolution
  db.py                 connect (rw / read-only), migrations runner (sets WAL), gates, status
  accounts.py           account/institution add + list
  backup.py             verified snapshots, retention pruning, restore
  cli.py                argparse entry: pf migrate | status | account add|list | backup | restore
  mcp_server.py         FastMCP wrapper; `mcp` SDK imported lazily (optional extra)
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
- **Read paths cannot write.** `pf status`, `pf account list` and both MCP tools check the
  database on a read-only connection (URI `mode=ro`) and read through it; pointing them at the
  wrong file never converts or decorates it. Write commands (`pf account add`) run the same
  checks read-only first, then open read-write.
- **SQLite 3.37 or newer** is required (STRICT tables); `migrate` checks and says so. Python
  3.11+ builds normally bundle a newer SQLite, but Linux builds use the system library.

## Data model

`migrations/001_init.sql`:

| Table | Purpose |
|---|---|
| `institution` | bank, card issuer, broker (unique name) |
| `account` | one account (unique name); `type` in `checking`, `savings`, `credit_card`, `investment`, `retirement`, `loan`, `cash`, `other`; `currency` (default `USD`); `opened_on` / `closed_on` |
| `category` | hierarchical via `parent_id`; `kind` in `income`, `expense`, `transfer`; sibling names unique |
| `import_batch` | one imported source file: `source_sha256` (unique), `format`, `original_filename`, `imported_at` |
| `txn` | one posted transaction: `account_id`, `posted_on`, `amount_minor`, `currency`, `description`, `payee`, `category_id`, `import_batch_id`, `dedup_key`; `UNIQUE(account_id, dedup_key)` |
| `external_ref` | the integration seam (below) |
| `schema_migrations` | applied migration filenames and when |

Deliberately absent for now: balances/snapshots, holdings/lots, budgets, splits, transfer
pairing, rules. Each arrives as a new migration when a need is discovered.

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
- **Names are non-blank and trimmed**: `CHECK (length(trim(name)) > 0)` on `institution`,
  `account` and `category`; the Python layer trims before writing.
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

## Import seam (not built)

Each statement file the owner downloads becomes one `import_batch` row identified by the file's
sha256, so re-importing the same file is detectable. Each parsed row becomes a `txn` with a
`dedup_key` computed by the importer, so overlapping statement downloads do not double-count;
`UNIQUE(account_id, dedup_key)` makes that a database guarantee. PDFs are stored in
FilingCabinet, and the batch points at them through `external_ref` (by sha256) rather than
copying bytes. Per-format importers and the dedup-key recipe are open design work.

## Integrations

`external_ref (entity_type, entity_id, system, ref_kind, ref_value)`, unique across all five,
lets any local row reference a record in another app (`system` = `filingcabinet`, `pemr`, ...;
`ref_kind` = `sha256`, `document_id`, ...) without a schema change per app. It is polymorphic,
so it has no foreign key. Details and the verified facts about each sibling:
[Architecture_Integrations.md](Architecture_Integrations.md).

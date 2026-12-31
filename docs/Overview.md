# Overview

**PersonalFinance** aggregates income and expenditures — bank accounts, credit cards, investment
and retirement accounts, and expense records — for personal accounting and budgeting. It is
local-first: a **SQLite database is the source of truth**, and deterministic work lives in a
**Python CLI engine** (`pf <cmd>`) wrapped by a thin **MCP server**, so AI agents call typed tools
instead of re-deriving logic on every request.

Who it's for: one household, one machine. It is expected to grow as needs are discovered, and to
interoperate with sibling local-first apps — FilingCabinet (document storage), pemr (medical
records), and later others whose costs or income it tracks.

## Main subsystems

- **Engine** (`personalfinance/` Python package) — `cli.py` entry point, `config.py` (config and
  database path resolution), `db.py` (connection, pragmas, forward-only migrations), `accounts.py`,
  `categories.py` / `rules.py` (categories and the private categorization rules), `ofx.py` /
  `csvfile.py` / `importer.py` (statement import), `ledger.py`, `charges.py` (unsettled charges),
  and `mcp_server.py` (read tools plus an inbox-confined import tool, categorization tools and
  FilingCabinet filing-reference tools; see [AGENTS.md](../AGENTS.md)).
- **Schema** (`migrations/*.sql`) — `owner`, `institution`, `account`, `account_owner_period` (an
  account's owners over time), `category`, `import_batch`, `txn`, `charge` (a purchase recorded
  before its transaction is imported), and the `external_ref` integration seam. See
  [Architecture.md](Architecture.md#data-model).
- **Ingest** — statements the owner downloads are recorded per file in `import_batch` and
  deduplicated per transaction by `dedup_key`. OFX/QFX import and CSV import through the
  owner's private mapping profiles are built (see [Architecture.md](Architecture.md#ingest));
  PDFs (via FilingCabinet) are not yet.
- **Categorization** — hierarchical categories addressed by path (`Food:Groceries`), assigned
  by hand or by first-match substring rules from the owner's private rules file, which lives
  outside the repo. See [Architecture.md](Architecture.md#categories-and-rules).
- **Integrations** — `external_ref` rows point at records in other apps; see
  [Architecture_Integrations.md](Architecture_Integrations.md).

## No data in this repo

This repository is **framework + documentation only**. The live database, downloaded statements,
exports, and backups all live outside the tree; `.gitignore` hard-blocks databases and common
statement formats as a backstop.

## Where to go next

- [Architecture.md](Architecture.md) — data model, conventions, posture, seams
- [Development_InstallAdoption.md](Development_InstallAdoption.md) — set up a private install
  where an agent operates the app
- [Development_AgenticSDLC.md](Development_AgenticSDLC.md) — the issue-driven pipeline this repo
  is built with
- [Documentation.md](Documentation.md) — L3 doc governance

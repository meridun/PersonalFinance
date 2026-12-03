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
  database path resolution), `db.py` (connection, pragmas, forward-only migrations),
  `accounts.py`, and `mcp_server.py` (read-only tools so far).
- **Schema** (`migrations/*.sql`) — `institution`, `account`, `category`, `import_batch`, `txn`,
  and the `external_ref` integration seam. See [Architecture.md](Architecture.md#data-model).
- **Import seam** — statements the owner downloads (CSV, OFX/QFX; PDFs via FilingCabinet) are
  recorded per file in `import_batch` and deduplicated per transaction by `dedup_key`. No
  importer is built yet.
- **Integrations** — `external_ref` rows point at records in other apps; see
  [Architecture_Integrations.md](Architecture_Integrations.md).

## No data in this repo

This repository is **framework + documentation only**. The live database, downloaded statements,
exports, and backups all live outside the tree; `.gitignore` hard-blocks databases and common
statement formats as a backstop.

## Where to go next

- [Architecture.md](Architecture.md) — data model, conventions, posture, seams
- [Development_AgenticSDLC.md](Development_AgenticSDLC.md) — the issue-driven pipeline this repo
  is built with
- [Documentation.md](Documentation.md) — L3 doc governance

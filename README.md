# PersonalFinance

**Personal accounting and budgeting**, local-first. Aggregates income and expenditures — bank
accounts, credit cards, investment and retirement accounts, and expense records — into one
**SQLite database that is the source of truth**. Deterministic work lives in a **Python CLI
engine** (`pf`) wrapped by a **thin MCP server**, so AI agents call typed tools instead of
re-inventing the logic on every request.

> ⚠️ **This repository is framework + documentation only. No personal or financial data lives
> here.** The live database, downloaded statements, exports, and backups reside outside the repo
> in a local data directory. `.gitignore` hard-blocks databases, statement formats (CSV, OFX,
> QFX, QIF, PDF, XLSX), and the `data/ inbox/ exports/ backups/` dirs as a backstop.

## What it does

- **One ledger for every account** — checking, savings, credit card, investment, retirement,
  loan, cash — with institutions and hierarchical income/expense/transfer categories.
- **Categories and rules** — hierarchical categories addressed by path (`Food:Groceries`),
  assigned by hand or by substring rules from the owner's private rules file (first match
  wins; outside this repo, see `rules.example.toml`); hand-set categories are never overwritten.
  Flat **tags** cut across the tree (a transaction keeps one category and may carry any number
  of tags), set by hand or by every matching rule, and filter or group the reports.
- **Owners** — every account belongs to one owner (default `Primary`) at a time, and can change
  hands on a date (earlier transactions stay with the earlier owner), so money held for someone
  else is tracked separately and listings can be filtered by owner.
- **Import without double-counting** (OFX/QFX and CSV) — each downloaded
  statement file is recorded by sha256; each transaction carries a `dedup_key` unique per
  account, so overlapping downloads collapse. Imports are atomic, refuse the wrong currency,
  statement kind or account, and report conflicting rows instead of overwriting them.
- **Reports** — spending, cash flow, money moved between owners, and net worth. Cash flow's
  income, expenses and net leave out linked transfers and everything in a transfer-kind
  category; the latter is shown beside them as transfers in and out, with a count.
- **Link to sibling apps** — an `external_ref` table lets any row point at a record in
  FilingCabinet (documents), pemr (medical records), or later apps, without a schema change per
  app.

Full design — data model, conventions, data posture, ingest — in
[docs/Architecture.md](docs/Architecture.md); integrations in
[docs/Architecture_Integrations.md](docs/Architecture_Integrations.md). Agents operating the
app follow [AGENTS.md](AGENTS.md). To set up a private place where an agent operates it
over many sessions, follow
[docs/Development_InstallAdoption.md](docs/Development_InstallAdoption.md).

## Design decisions

| Area | Choice |
|---|---|
| Structured store | SQLite (source of truth), outside the repo |
| Money | INTEGER minor units (cents), never REAL; positive = into the account, negative = out |
| Dates | ISO-8601 TEXT |
| Schema evolution | Forward-only numbered migrations (`migrations/NNN_*.sql`) |
| Ingest | Files the owner downloads (CSV, OFX/QFX; PDFs via FilingCabinet); no credentials, no aggregator API |
| Interface | Python CLI engine (`pf` / `personalfinance`) + thin MCP wrapper (`personalfinance-mcp`) |
| Integrations | Generic `external_ref` (system, ref_kind, ref_value); references only, never copies |

## Status

**Ingest core.** Package layout, `migrations/` (`001_init`, `002_owner`, `003_owner_period`,
`004_category_source`, `005_transfer_link`, `006_account_rebind`, `007_tag`, `008_balance`,
`009_investment`, `010_account_group`, `011_balance_document`, `012_import_batch_account`,
`013_transfer_dismissal`, `014_txn_note`, `015_batch_revert`, `016_txn_part`,
`017_txn_document`, `018_unsettled_charge`), config
resolution, CLI `pf migrate`, `pf status`,
`pf owner add|list|rename`, `pf account add|list|set-owner|set-group|rename|set-dates|owner-history|unset-owner-change`,
`pf category add|list|rename`, `pf tag add|list|rename`, `pf balance add|remove|list|backfill`, `pf categorize`, `pf backup`,
`pf restore`, `pf import`
(OFX/QFX, CSV), `pf check-extraction`, `pf paths`, `pf txn list|count|show|set-owner|set-category|set-tags|set-note|split|unsplit|record-filed|detach-filed|record-order|detach-order|lookup|list-doubled-income|drop-doubled-income|restore-reinvest-income`, `pf batch list|lookup|record-filed|reconcile-filed|detach|revert`,
`pf transfer candidates|confirm|unlink|dismiss|undismiss|list`,
`pf charge record|update|split|unsplit|record-filed|detach-filed|record-order|detach-order|list|candidates|match|unmatch|remove`,
`pf report spending|cashflow|owner-ledger|net-worth`; MCP
read tools
`status`, `owner_list`, `account_list`, `account_owner_history`, `category_list`, `txn_list`,
`txn_count`, `import_batch_list`, `import_batch_lookup`, `transfer_candidates`, `transfer_list`,
`report_spending`, `report_cashflow`, `report_owner_ledger`, `paths`, `tag_list`,
`report_net_worth`, `balance_lookup`, `txn_lookup`, `charge_list`, `charge_candidates`,
`check_extraction` and write tools
`import_file` (inbox-confined),
`import_extraction`, `categorize`, `txn_set_category`, `import_batch_record_filed`,
`txn_set_tags`, `balance_record_filed`, `txn_set_note`, `txn_split`, `txn_record_filed`,
`txn_record_order`, `charge_record`, `charge_update`, `charge_split`, `charge_record_filed`,
`charge_record_order` and `charge_match`; the
`pf-fetch-records` agent skill for owner-directed statement downloads and the
`pf-file-statements` skill for filing many imported statement files;
pytest suite, CI. Not built yet: budgeting and all
sibling-app integration code.

```
python -m venv .venv
.venv\Scripts\python -m pip install -e . pytest      # add [mcp] for the MCP server
.venv\Scripts\python -m pytest
# or copy config.example.toml to config.toml instead of setting PF_DB
set PF_DB=C:\personalfinance-data\personalfinance.db
pf migrate
pf account add --name "Everyday checking" --type checking --institution "Example Bank"
pf owner add --name "Alex"                     # someone else whose money you also track
pf account add --name "Alex savings" --type savings --owner "Alex"
pf account list --owner "Alex"
pf account set-owner --account "Everyday checking" --owner "Alex" --from 2026-06-01
pf account owner-history --account "Everyday checking"
pf status
# or set [paths].backup_dir in config.toml
set PF_BACKUP_DIR=D:\SyncedFolder\personalfinance-backups
# verified snapshot, then prune (keep 14 + newest per month)
pf backup
# old DB renamed *.replaced-<ts>
pf restore personalfinance-20260101T000000Z.db --force
# or set [paths].inbox_dir in config.toml; downloaded statements go here, outside the repo
set PF_INBOX_DIR=C:\personalfinance-inbox
# check first (writes nothing), then import; a bare file name that is not in the
# current directory is looked up in the inbox
pf import statement.qfx --account "Everyday checking" --dry-run
pf import statement.qfx --account "Everyday checking"
# or set [paths].documents_dir; statement PDFs and other account documents are kept here,
# outside the repo, and never imported
set PF_DOCUMENTS_DIR=C:\personalfinance-documents
# or set [paths].playbooks_dir; private per-institution retrieval notes, outside the repo
set PF_PLAYBOOKS_DIR=C:\personalfinance-private\playbooks
# where the database, inbox, documents, backups and playbooks resolve to (opens no database)
pf paths
pf txn list --account "Everyday checking" --since 2026-01-01
pf batch list
# only the batches with no FilingCabinet reference yet
pf batch list --unfiled
# check references against a FilingCabinet export manifest; the dry run prints the plan id
pf batch reconcile-filed --manifest export.json
pf batch reconcile-filed --manifest export.json --apply --plan ID
# categories (paths use ':'); a child inherits its parent's kind
pf category add --name "Food" --kind expense
pf category add --name "Coffee" --parent "Food"
# or set [paths].rules_file; your private rules (format: rules.example.toml), outside the repo
set PF_RULES_FILE=C:\personalfinance-private\rules.toml
pf categorize --dry-run
pf categorize
pf txn list --uncategorized
pf txn set-category --txn 12 --txn 15 --category "Food:Coffee"
# tags: flat labels across the category tree (owner-created; rules may add them too)
pf tag add --name "reimbursable"
pf txn set-tags --txn 12 --add "reimbursable"
pf report spending --by tag
# itemize one transaction into parts (a receipt's lines); amounts sum to the transaction's
pf txn split --txn 12 --submission parts.json --dry-run
pf txn show --txn 12
# reports and category/tag filters read an itemized transaction by its parts
pf txn list --category "Food:Coffee"
pf txn list --has-parts
# name a receipt already filed in FilingCabinet, by its sha256; the file is never read
pf txn record-filed --txn 12 --sha256 HEX
pf txn lookup --sha256 HEX
pf txn list --has-receipt
# name the retailer order a transaction paid for: your own name for the shop, its order id
pf txn record-order --txn 12 --source example-shop --order "EX-1001"
pf txn lookup --source example-shop --order "EX-1001"
pf txn list --has-order
# a purchase not imported yet: record it, then match it to its row after the import
pf charge record --date 2026-05-30 --amount -84.00 --description "Example Store" --account "Everyday checking"
pf charge list
pf charge candidates --charge 1
pf charge match --charge 1 --txn 12 --dry-run
pf charge match --charge 1 --txn 12
# balance snapshots: statement imports record one; add or remove hand entries
pf balance add --account "Everyday checking" --date 2026-01-31 --amount 1234.56
pf balance list
```

`pf migrate` snapshots an existing database before applying pending migrations (and refuses
without a backup directory unless `--no-backup`). Details in
[docs/Architecture.md](docs/Architecture.md#storage-and-backups).

`pf import` binds an account to the statement account it first imports (by a keyed hash,
never the number itself; the key, `personalfinance.key`, sits beside the database and is not in
snapshots) and refuses files for any other; `--rebind-account` accepts a changed number
(e.g. a reissued card). Conflicting rows are reported, never overwritten. After an import that
added rows it snapshots like `pf backup`, or warns if no backup directory is set. Details in
[docs/Architecture.md](docs/Architecture.md#ingest).

## Data / privacy posture

Local-first and public-repo-safe. The live `personalfinance.db` sits on a **non-synced** local
path (WAL sidecars corrupt under cloud sync), configured via `config.toml` / `PF_DB` and never
inside this tree. Only fabricated fixtures under `tests/fixtures/` may be committed. No bank
credentials are stored and no aggregator API is used: data enters only from files the owner
downloads. Not encrypted at rest by default. Backups are timestamped, verified, unencrypted
snapshot files that `pf backup` writes to a separate (typically cloud-synced) folder.

---

## Framework scaffolding (from the template)

This repo was generated from [meridun/model-repo](https://github.com/meridun/model-repo) and
carries its documentation-tier system, token-optimizer hooks, role-based model routing, and the
agentic SDLC pipeline. See [docs/Documentation.md](docs/Documentation.md) and
[docs/Development_AgenticSDLC.md](docs/Development_AgenticSDLC.md). The skill/agent prefix has
been renamed from the template default to `pf-`.

## Shared config

Adoption record for [meridun/model-repo](https://github.com/meridun/model-repo) components (see
`.github/skills/pf-upstream-sync/SKILL.md`). Last pull: model-repo **4a19351** (2026-12-20;
unreleased `dev`, no release tag yet). Declined rows are deliberate and revisitable.

| Component | Status | Pin | Notes |
|---|---|---|---|
| Doc-tier system (L1/L2/L3) | adopted | 4a19351 | prefix `pf-`; doc-issue-refs guard in CI (active: the `superseded` label exists) |
| Config sync + meta-drift guard | adopted | 4a19351 | `pf-*` reference regex in `check-meta-drift.mjs`; CI runs the Node checks on ubuntu and windows behind one aggregate `checks` job |
| Caveman mode hook | adopted | 4a19351 | L1 canonical; hook drift-checked |
| graphify nudge hook + vtk notes | adopted | 4a19351 (vtk fc4b1a5) | vtk in transparent-wrapper mode |
| Role-based model routing | adopted | pilotfish v1.7.1 via 4a19351 | pin in `docs/Development_ModelRouting.md` |
| Agentic SDLC pipeline | partial | 4a19351 | core + `gh-issue` binding + CLI adopted (`sdlc.mjs` upstream-verbatim), including spaced retry for transient stalls; gardening generator **on** (`GARDEN_FINDINGS` = `.sdlc/garden-findings.json`, `sdlc:garden` label created) but no detector yet, so it files nothing; `sdlc/tools/` lint ratchet **declined** (ESLint-only; `LINT_CMD` is `ruff check .` instead); ADO bindings + ADO profile examples **declined** (no Azure DevOps); work loop draft **adopted** (`docs/Development_WorkLoop.md`, `workloop/`; nothing in `sdlc/` reads it); instance profile at `.sdlc/PROFILE.md` (deviations listed there) |
| Upstream sync procedure | adopted | 4a19351 | `pf-upstream-sync` |

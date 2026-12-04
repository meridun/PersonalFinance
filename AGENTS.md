# AGENTS.md — operating PersonalFinance

This is the binding contract for any AI agent operating this app on the owner's behalf (through
the MCP server, the CLI, or a browser). Developing the code itself is covered by
`.github/copilot-instructions.md`; this file is about using the app and its data.

## Roles

- **The CLI (`pf`) is the engine.** Every rule (validation, dedup, account binding, atomic
  writes) lives there and is tested there.
- **The MCP server (`personalfinance-mcp`) is a thin mirror** of a safe subset of CLI verbs. It
  adds no logic of its own.
- **The agent is a client.** It never opens, copies, edits or deletes the SQLite database file
  directly and never writes SQL against it. It reads and writes only through the MCP tools (or
  the CLI verbs below when the owner asks for them).
- **The key file is off limits.** `personalfinance.key`, beside the database, keys the
  account fingerprints. Never read, copy, print, move or delete it, and never include it in
  anything you produce; if it seems missing or broken, tell the owner.

## Tool surface

| MCP tool | Kind | Purpose |
|---|---|---|
| `status` | read | schema version and row counts (`pf status`) |
| `owner_list` | read | owners (whose money an account holds), with account counts and the default (`pf owner list`) |
| `account_list` | read | all accounts with their current owner, optionally one owner's (`pf account list`) |
| `account_owner_history` | read | one account's owners over time, oldest first; `effective_from` is null for the initial period (`pf account owner-history`) |
| `txn_list` | read | transactions with account and owner (the account's owner on the posting date, or a per-transaction override, flagged `owner_overridden`), newest first, filter by account, owner and dates; filters are ANDed, so an account none of whose transactions belong to that owner yields no rows (`pf txn list`) |
| `import_batch_list` | read | imported statement files with row counts (`pf batch list`) |
| `paths` | read | where the database, inbox, backup and playbooks directories are, and whether each exists; needs no database (`pf paths`) |
| `import_file` | write | import one OFX/QFX file from the inbox directory into a named account (`pf import`) |

CLI-only verbs, run by the owner and never by an agent on its own initiative: `pf migrate`,
`pf backup`, `pf restore`, `pf account add`, `pf account set-owner`,
`pf account unset-owner-change`, `pf txn set-owner`, `pf owner add`, `pf owner rename`, and
`pf import --rebind-account`. If a task needs one of them, stop and ask
the owner to run it.

Totals are per owner: keep different owners' transactions apart unless the owner asks for a
combined view, and never count money moved between two owners' accounts as income or spending
for either. An account's owner can change on a date, so group by each transaction's `owner`,
not by its account's current owner.

## Import procedure

1. The statement file is in the inbox directory (`[paths].inbox_dir` / `PF_INBOX_DIR`).
   `import_file` refuses any path outside it.
2. Run `import_file(file, account, dry_run=true)` and show the owner the counts (new,
   duplicate, conflict), the statement dates and the ledger balance.
3. Only after the owner agrees, run `import_file(file, account)`.
4. If the result is `already_imported`, say so; if `account_matches` is false, tell the owner
   the file's rows are already in the account(s) listed in `batch_accounts`, not the one asked
   for.
5. Report any conflicts to the owner verbatim (transaction position, existing txn id, both
   dates and amounts). Never resolve a conflict yourself; the engine never overwrites a row.
6. Report every refusal verbatim too (wrong account, currency or statement kind; a different
   account number than the one the account is bound to). Do not work around one by choosing a
   different account; ask the owner. A refusal saying the key file is missing means the owner
   must restore `personalfinance.key` or decide on `--rebind-account`; you cannot fix it.

There is no undo verb yet. Recovery from a wrong import is `pf restore` of a snapshot, done by
the owner. An import that adds rows takes a snapshot automatically when a backup directory is
configured; pass any `warnings` from the result on to the owner.

## Money and signs

- Amounts are integers in minor units (cents for USD): `-1234` is -12.34. Never use floats.
- Sign is account-relative: positive = money into the account (deposit, refund, card payment
  received), negative = money out (purchase, withdrawal, fee, card charge).
- Dates are ISO `YYYY-MM-DD`.

## Retrieving statements from institution websites

Follow the `pf-fetch-records` skill (`.github/skills/pf-fetch-records/SKILL.md`) for the
procedure. Institution-specific notes ("playbooks") live only in the owner's private playbooks
directory (`[paths].playbooks_dir` / `PF_PLAYBOOKS_DIR`; see `paths`), never in this
repository. These rules apply to any browser session:

- The owner signs in and completes any MFA themselves. The agent never types passwords,
  account or card numbers, or one-time codes, and never solves CAPTCHAs.
- Ask the owner before each download.
- Retrieval is read-only: never initiate transfers, payments, trades, bill pay, or any change
  to settings, contact details or alerts.
- Save downloads to the inbox directory, never into this repository.

## Privacy

This repository is public. Never put real statements, account numbers, balances, transaction
details, institution lists, exports or database files in the repo, in issues, in pull requests
or in commit messages. Test fixtures are fabricated (invented names, institutions, numbers and
amounts). Which institutions the owner uses lives only in private config and data outside the
repo. Account numbers appear in output only as the last four characters.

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
  directly and never writes SQL against it. It reads and writes only through the MCP tools. It
  may also run a read verb with the CLI, and any other CLI verb only when the owner asks for it,
  always within the [gate tiers](#gate-tiers) below.
- **The key file is off limits.** `personalfinance.key`, beside the database, keys the
  account fingerprints. Never read, copy, print, move or delete it, and never include it in
  anything you produce; if it seems missing or broken, tell the owner.

## Tool surface

| MCP tool | Kind | Purpose |
|---|---|---|
| `status` | read | schema version and row counts (`pf status`) |
| `owner_list` | read | owners (whose money an account holds), with account counts and the default (`pf owner list`) |
| `account_list` | read | all accounts with their current owner, optionally one owner's; each has its stored `account_group` (null: the default), `valuation_only` and its effective `group` (`pf account list`) |
| `account_owner_history` | read | one account's owners over time, oldest first; `effective_from` is null for the initial period (`pf account owner-history`) |
| `category_list` | read | categories in tree order: `path` (levels joined by `:`), kind, parent and directly assigned transaction count (`pf category list`) |
| `tag_list` | read | tags by name with the number of transactions carrying each; tags are flat labels across the category tree (`pf tag list`) |
| `txn_list` | read | transactions with account and owner (the account's owner on the posting date, or a per-transaction override, flagged `owner_overridden`), category (`category` path, `category_source` `manual`/`rule`/null, `category_rule` label), `tags` (`name`, `source`, `rule`), the owner-written `note` (or null) and, only when the transaction is itemized, `parts` (`position`, `amount_minor`, `category`, `label`, `tags`) and, only when it has some, `documents` (the `sha256` and `note` of each FilingCabinet document recorded against it, such as a receipt) and `orders` (the `source` and `order` id of each retailer order recorded against it), newest first, filter by account, owner, dates, `uncategorized`, `category` (plus `include_children`), `tag`, `has_note`, `has_parts`, `has_receipt` (only transactions with `documents`) or `has_order` (only transactions with `orders`); `category` and `tag` also match an itemized transaction's parts (its row then carries `matched_parts`, the matching part positions, `[]` when only the transaction itself matched) and `uncategorized` treats an itemized transaction as categorized; filters are ANDed, so an account none of whose transactions belong to that owner yields no rows; returns at most `limit` rows (default 100, max 1000; page with `offset`), so use `txn_count` for the exact total (`pf txn list`) |
| `txn_count` | read | `{"total": N}`: the exact number of transactions matching the same filters as `txn_list` (account, owner, dates, `uncategorized`, `category` plus `include_children`, `tag`, `has_note`, `has_parts`, `has_receipt`, `has_order`), ignoring paging (`pf txn count`) |
| `import_batch_list` | read | imported statement files with row counts, each with its `source_sha256` and `filingcabinet_sha256` (null until recorded); `unfiled` returns only batches with no recorded reference (`pf batch list`) |
| `import_batch_lookup` | read | one import batch and its FilingCabinet reference, by `batch_id` or by a FilingCabinet document's `sha256` (exactly one); `filingcabinet_sha256` is null until recorded, and a `sha256` matches only a recorded reference; when one document is linked to several batches (one per account), pass `account` to choose one, or the lookup refuses and names each (`pf batch lookup`) |
| `transfer_candidates` | read | suggested transfers between your own accounts (opposite amounts, same currency, different accounts, dates within `window_days`, default 3): `unambiguous` pairs and `ambiguous` groups with every option; never links anything, the owner confirms with `pf transfer confirm`; pairs the owner dismissed as not a transfer (`pf transfer dismiss`) are left out, and so are internal investment rows (a buy, a sale, a reinvestment), which `pf transfer confirm` also refuses (`pf transfer candidates`) |
| `transfer_list` | read | confirmed transfer links, newest first, with both legs, `days_apart` and `cross_owner` (`pf transfer list`; its `--non-cash` filter, for links with a buy, sale, reinvestment, income or fee leg, is CLI-only) |
| `report_spending` | read | spending per category path per currency for a period (`month`, or `from_date`/`to_date`), optionally one owner's or one `tag`'s, with an explicit `(uncategorized)` row; linked transfers, income-kind and transfer-kind categories are excluded; `by` is `category` or `tag` (non-additive: a transaction with several tags is in each row, `total_minor` counts it once) (`pf report spending`) |
| `report_cashflow` | read | income, expenses and net per month and currency for a period, optionally one owner's or one `tag`'s, excluding linked transfers; transfer-kind categories are outside the net, in `transfers_in_minor`, `transfers_out_minor` and `transfer_line_count`; `by` is `month` or `tag` (non-additive; `totals` count each transaction once) (`pf report cashflow`) |
| `report_owner_ledger` | read | linked transfers between different derived owners (`kind: transfer`) and the balance carried at each owner change (`kind: carried`), with a running balance per owner pair and currency (`pf report owner-ledger`) |
| `report_net_worth` | read | per account the latest recorded balance on or before `as_of` (default today), with that balance's own date, source and `age_days`; subtotals per account group and a total per currency (never summed across currencies; debts negative and summed signed; same date: statement, then manual, then backfill; closed accounts left out); a `series` at each month or quarter end (`every`, from `from_date`) or at each date with a balance; `owner` filters by the owner on each date, and `household` (owner names) makes up the total while other owners are shown separately; each account is flagged `stale` when its balance is more than `stale_days` (default 45) days old, and `reconciliation` lists pairs of consecutive balances that the transactions in between (linked transfers included) do not explain, skipping investment, retirement and valuation-only accounts; a pair whose difference equals rows dated within 3 days of one or both of its dates (one unique combination) carries `explained_by` naming them, a possible timing effect (`pf report net-worth`) |
| `balance_lookup` | read | the stored balances a FilingCabinet document backs, by its `sha256`: account, date, source (`manual` or `backfill`), amount and each balance's `documents` (sha256 and note); an error when none does, naming an import batch that holds the reference instead (`pf balance lookup`) |
| `txn_lookup` | read | the transactions a reference is recorded against, newest first, as `txn_list` rows with their `documents` and `orders`: pass either `sha256` (a FilingCabinet document, such as a receipt) or `source` and `order` together (a retailer order), never both or half a pair; an empty list when there are none (`pf txn lookup`) |
| `paths` | read | where the database, inbox, documents, backup and playbooks directories and the rules file are, and whether each exists; needs no database (`pf paths`) |
| `import_file` | write | import one OFX/QFX or CSV file from the inbox directory into a named account (a `.csv` needs `profile`, the name of one of the owner's CSV mapping profiles; never a path); categorizes the new rows when a rules file is configured (`pf import`) |
| `import_extraction` | write | import the rows you read from one statement document in the inbox directory, for an account with no OFX/QFX or CSV download, or an investment account's older statements (rows carry an `investment` action, `market_value` records the statement value); the document is only hashed, the rows and the statement's totals are arguments and must reconcile; never binds an account (`pf import-extraction`) |
| `check_extraction` | read | which rows you read from a statement an account lacks: the rows and totals are those of `import_extraction`, with no document; a row matches one transaction of the same date and amount, whatever imported it; `missing` lists the others, each with a `near_date` (an unmatched transaction of the same amount at most 5 days away, only a hint) or null; a warning says when nothing matches; never imports anything (`pf check-extraction`) |
| `categorize` | write | apply the owner's rules file to uncategorized and rule-assigned transactions, optionally by account and dates; manual categories are never changed; a dry run also lists each row whose category or rule tags would change (`rows`, at most 200, `rows_truncated`) (`pf categorize`) |
| `txn_set_category` | write | set (manual) or clear (`category` null) the category of up to 500 transactions, all or nothing; a returned row carries `documents` and `orders` when the transaction has some (`pf txn set-category`) |
| `import_batch_record_filed` | write | record that a batch's statement file is filed in FilingCabinet; the `sha256` must equal the batch's `source_sha256`; idempotent; never reads, moves or deletes a file (`pf batch record-filed`) |
| `txn_set_tags` | write | add (manual) and/or remove existing tags on up to 500 transactions, all or nothing; never changes the category and never creates a tag; a removed tag a rule still matches comes back on the next `categorize`; a returned row carries `documents` and `orders` when the transaction has some (`pf txn set-tags`) |
| `txn_set_note` | write | set, replace or clear (`note` null) one transaction's owner-written note; at most 200 characters; refused with control or format characters or a run of 9 or more digits; never changes the category, tags, owner or amount; the returned row carries `documents` and `orders` when the transaction has some (`pf txn set-note`) |
| `txn_split` | write | itemize one transaction: set or replace all of its `parts` at once (each an `amount` as decimal text, a `category` path, an optional `label` and optional existing `tags`), all or nothing; the amounts sum exactly to the transaction's amount; `dry_run` writes nothing and returns the parts and their sum; the transaction's own amount, category, tags and note never change; refused for a confirmed transfer leg and an investment-statement row; removal is CLI-only, with `pf txn unsplit` (`pf txn split`) |
| `balance_record_filed` | write | attach a FilingCabinet document (by `sha256`, with an optional `note` of at most 200 characters) to a stored `manual` (default) or `backfill` balance of an account on `as_of`; the amount never changes; idempotent, and a different note than the stored one is refused; never reads, moves or deletes a file (`pf balance record-filed`) |
| `txn_record_filed` | write | record a FilingCabinet document (by `sha256`, with an optional `note` of at most 200 characters, no run of 9 or more digits), such as a receipt, against one transaction, only for a transaction, document and note the owner approved; the transaction never changes; idempotent, and a different note than the stored one is refused; never reads, moves or deletes a file; removal is CLI-only, with `pf txn detach-filed` (`pf txn record-filed`) |
| `txn_record_order` | write | record a retailer order against one transaction, only for a transaction and order the owner approved: `source` is the owner's own short name for the retailer (at most 32 letters, digits, `.`, `_` or `-`, stored in lower case, no run of 9 or more digits) and `order` the retailer's order id as text (at most 64 characters, case kept, no run of 13 or more digits); no order contents are stored; the transaction never changes; idempotent; removal is CLI-only, with `pf txn detach-order` (`pf txn record-order`) |
| `charge_list` | read | unsettled charges: purchases the owner recorded before their transaction was imported, newest first, each with its `state` (`recorded`, or `posted` once matched), `age_days` and details; `state` filters by `unsettled` (default), `recorded`, `posted` or `all`; `unsettled_totals` gives a count and total per currency with the share that has no account; they are not transactions, so no report, balance or `txn_list` includes them; an `account` or `owner` filter leaves out charges with no account and counts them in `no_account_left_out` (`pf charge list`) |
| `charge_candidates` | read | for one recorded charge or all of them, the imported transactions that may be it (same currency, sign and known account, posted 3 days before to 14 days after, within 25% of the amount), each with `amount_difference_minor`, `days_after` and `also_candidate_for`; a charge with none has `opposite_sign_count` when rows would fit with its sign reversed; never matches anything (`pf charge candidates`) |
| `charge_record` | write | record one purchase or refund not imported yet: date, `amount` as decimal text, description and, all optional, `account`, category, tags and note; `currency` is required without an account; adds no transaction; `possible_duplicates` names unsettled charges with the same date, amount and currency (`pf charge record`) |
| `charge_update` | write | correct a recorded charge or name its account; `clear` empties `account`, `category` or `note`; a posted charge is frozen (`pf charge update`) |
| `charge_split` | write | set or replace all parts of a recorded charge, as `txn_split` does for a transaction; `amount` also changes the charge's amount in the same write, which settles a different posted amount; `dry_run` writes nothing; removal is CLI-only, with `pf charge unsplit` (`pf charge split`) |
| `charge_record_filed` | write | record a FilingCabinet document against a recorded charge, under the rules of `txn_record_filed`; removal is CLI-only, with `pf charge detach-filed` (`pf charge record-filed`) |
| `charge_record_order` | write | record a retailer order against a recorded charge, under the rules of `txn_record_order`; removal is CLI-only, with `pf charge detach-order` (`pf charge record-order`) |
| `charge_match` | write | match a recorded charge to the one transaction the owner confirmed and carry its details over; the transaction's date, amount, description and owner never change; a category a rule set is replaced and named; `category_unused` is true when the category goes to a transaction already split, where it changes no figure; each conflict with the transaction's own category, note, parts or document note is refused until the owner chooses (`keep_*`: `transaction` or `charge`); `dry_run` shows all of it and writes nothing; undoing is CLI-only, with `pf charge unmatch` (`pf charge match`) |

An agent sets a note only for text the owner approved (`txn_set_note`), never one it composed
or copied from statement text on its own initiative.

What an agent may run without asking, what needs the owner's approval, and which verbs have no
tool are in [Gate tiers](#gate-tiers).

Totals are per owner: keep different owners' transactions apart unless the owner asks for a
combined view, and never count money moved between two owners' accounts as income or spending
for either. An account's owner can change on a date, so group by each transaction's `owner`,
not by its account's current owner.

## Gate tiers

Every CLI verb and every MCP tool is in exactly one tier:

- **read**: changes nothing. It needs no approval, through the MCP tool or the CLI.
- **gated write**: show the owner the exact change (the dry run, where the verb has one) and run
  it only after the owner approves. One approval covers exactly what was shown. There is one
  exception, limited to `import_batch_record_filed` and `balance_record_filed`: the owner's
  request to import or file that statement, or to document that balance, is the approval, so do
  not ask again. It extends to no other write.
- **owner-only**: has no MCP tool and is the owner's to run. If a task needs one, stop and ask the
  owner to run it. An agent runs one only when the owner, in the current conversation, tells it to
  run that verb. A standing instruction, a tracker item or an unattended loop is never that.

A tool has the tier of the CLI verb it mirrors.

| CLI verb | MCP tool | Tier |
|---|---|---|
| `pf migrate` | none | owner-only |
| `pf status` | `status` | read |
| `pf owner add` | none | owner-only |
| `pf owner list` | `owner_list` | read |
| `pf owner rename` | none | owner-only |
| `pf account add` | none | owner-only |
| `pf account list` | `account_list` | read |
| `pf account set-owner` | none | owner-only |
| `pf account owner-history` | `account_owner_history` | read |
| `pf account set-group` | none | owner-only |
| `pf account rename` | none | owner-only |
| `pf account set-dates` | none | owner-only |
| `pf account binding-history` | none | read |
| `pf account unset-owner-change` | none | owner-only |
| `pf category add` | none | owner-only |
| `pf category list` | `category_list` | read |
| `pf category rename` | none | owner-only |
| `pf tag add` | none | owner-only |
| `pf tag list` | `tag_list` | read |
| `pf tag rename` | none | owner-only |
| `pf categorize` | `categorize` | gated write |
| `pf backup` | none | owner-only |
| `pf restore` | none | owner-only |
| `pf import` | `import_file` | gated write |
| `pf import-extraction` | `import_extraction` | gated write |
| `pf check-extraction` | `check_extraction` | read |
| `pf paths` | `paths` | read |
| `pf txn list` | `txn_list` | read |
| `pf txn count` | `txn_count` | read |
| `pf txn set-owner` | none | owner-only |
| `pf txn set-category` | `txn_set_category` | gated write |
| `pf txn set-tags` | `txn_set_tags` | gated write |
| `pf txn set-note` | `txn_set_note` | gated write |
| `pf txn show` | none | read |
| `pf txn split` | `txn_split` | gated write |
| `pf txn unsplit` | none | owner-only |
| `pf txn record-filed` | `txn_record_filed` | gated write |
| `pf txn detach-filed` | none | owner-only |
| `pf txn record-order` | `txn_record_order` | gated write |
| `pf txn detach-order` | none | owner-only |
| `pf txn lookup` | `txn_lookup` | read |
| `pf txn list-doubled-income` | none | read |
| `pf txn drop-doubled-income` | none | owner-only |
| `pf txn restore-reinvest-income` | none | owner-only |
| `pf transfer candidates` | `transfer_candidates` | read |
| `pf transfer confirm` | none | owner-only |
| `pf transfer unlink` | none | owner-only |
| `pf transfer dismiss` | none | owner-only |
| `pf transfer undismiss` | none | owner-only |
| `pf transfer list` | `transfer_list` | read |
| `pf batch list` | `import_batch_list` | read |
| `pf batch record-filed` | `import_batch_record_filed` | gated write |
| `pf batch reconcile-filed` | none | gated write |
| `pf batch detach` | none | owner-only |
| `pf batch lookup` | `import_batch_lookup` | read |
| `pf batch revert` | none | owner-only |
| `pf balance add` | none | owner-only |
| `pf balance remove` | none | owner-only |
| `pf balance list` | none | read |
| `pf balance backfill` | none | owner-only |
| `pf balance record-filed` | `balance_record_filed` | gated write |
| `pf balance detach` | none | owner-only |
| `pf balance lookup` | `balance_lookup` | read |
| `pf charge list` | `charge_list` | read |
| `pf charge candidates` | `charge_candidates` | read |
| `pf charge record` | `charge_record` | gated write |
| `pf charge update` | `charge_update` | gated write |
| `pf charge split` | `charge_split` | gated write |
| `pf charge unsplit` | none | owner-only |
| `pf charge record-filed` | `charge_record_filed` | gated write |
| `pf charge detach-filed` | none | owner-only |
| `pf charge record-order` | `charge_record_order` | gated write |
| `pf charge detach-order` | none | owner-only |
| `pf charge match` | `charge_match` | gated write |
| `pf charge unmatch` | none | owner-only |
| `pf charge remove` | none | owner-only |
| `pf report spending` | `report_spending` | read |
| `pf report cashflow` | `report_cashflow` | read |
| `pf report owner-ledger` | `report_owner_ledger` | read |
| `pf report net-worth` | `report_net_worth` | read |

Owner-only flags on a gated write (no tool exposes them):

- `pf import --rebind-account` (with its optional `--rebind-label` / `--rebind-from` note): under
  the owner-only rule above.
- `pf import --avail-cash add|omit`: under the owner-only rule above.
- `pf import-extraction --add-missing`: never run by an agent, even when asked.

## Import procedure

1. The statement file is in the inbox directory (`[paths].inbox_dir` / `PF_INBOX_DIR`).
   `import_file` refuses any path outside it.
2. Run `import_file(file, account, dry_run=true)` and show the owner the counts (new,
   duplicate, conflict), the statement dates and the ledger balance. For a `.csv` file also
   pass `profile`, the name of the owner's mapping profile for that institution's export; if
   you do not know which one, ask the owner. A CSV result has no statement dates or ledger
   balance. For an investment statement also show `balance_parts`: the positions, the cash
   (`AVAILCASH`), the total and the cash rule applied (`added`, `omitted` or `none`), so the
   owner can compare the total with the broker's site. Show `income_pairs` too: each is a
   reinvestment and the `INCOME` entry that pays for it, by position, date and amount, whose
   income is counted once. If the owner says a pair is wrong, they put the income row back after
   the import with `pf txn restore-reinvest-income --txn ID` (owner-only).
3. Only after the owner agrees, run `import_file(file, account)` (with the same `profile`).
4. If the result is `already_imported`, say so; if `account_matches` is false, tell the owner
   the file's rows are already in the account(s) listed in `batch_accounts`, not the one asked
   for.
5. Report any conflicts to the owner verbatim (transaction position, existing txn id, both
   dates and amounts). Never resolve a conflict yourself; the engine never overwrites a row.
6. Report every refusal verbatim too (wrong account, currency or statement kind; a different
   account number than the one the account is bound to). Do not work around one by choosing a
   different account; ask the owner. A refusal saying the key file is missing means the owner
   must restore `personalfinance.key` or decide on `--rebind-account`; you cannot fix it.
7. If a CSV import's `warnings` say the account binding is none, tell the owner: the profile
   names no account identifier, so only their choice of account guarded the import.
8. If the result lists `possible_duplicates` (an account that was rebound, e.g. after an
   institution change), tell the owner the count and the date span from the warning: those new
   rows match existing rows by date and amount but not by transaction id, so the old and new
   platform's exports may overlap. They were imported (a dry run would import them); the owner
   reviews them with the `pf txn list` command the warning gives. Never delete or merge them
   yourself.
9. If a warning says the investment statement's cash may be counted twice (`AVAILCASH` equals
   a position that is not a money-market fund at unit price 1), or the owner says the total
   disagrees with the broker's site, stop and ask the owner. The real import of such a file is
   refused; only the owner resolves it, by running `pf import <file> --account <name>
   --avail-cash add` (the cash is separate) or `--avail-cash omit` (the cash is that
   position). A statement snapshot can never be changed afterwards.
10. If a warning says reinvestments count their income twice, pass it on. `pf txn
    list-doubled-income` (read) shows them; removing the extra row is the owner's, with
    `pf txn drop-doubled-income --txn ID`, `--dry-run` first.
11. After an import that added rows, when `charge_list` shows recorded charges, call
    `charge_candidates()` and ask the owner about each pair it suggests
    ([Recording an unsettled charge](#recording-an-unsettled-charge), steps 4 to 7). No import
    ever matches one, and its result does not mention them.

**Institution change.** When an institution moves an account to another platform (a merger,
an acquisition, a conversion), the new platform's files carry a different account identifier,
so the import is refused as bound to a different statement account. Tell the owner; only they
decide, by running `pf import <file> --account <name> --rebind-account --rebind-label "<why>"
--rebind-from <conversion date>`. The rebind adds the new binding and keeps the old one, so
files from either platform keep importing; `pf account binding-history --account <name>` shows
the bindings and their notes, never the account numbers. History before the conversion date
usually exists only on the old platform; record the change, its date and what history is
where in the institution's playbook, without any identifiers.

## Filing imported statement files

PersonalFinance never stores, moves or deletes statement files, and this step reads none;
FilingCabinet keeps the originals. Filing is a separate agent step, in this order, and each
step runs only after the one before it succeeded:

1. The import succeeded: `imported` or `already_imported` gives the `import_batch_id`, and
   `import_batch_list` gives its `source_sha256`.
2. First find which file types the store accepts, from its own configuration or documentation; ask
   the owner if you cannot determine them. A file of any other type is not handed off: do not send
   it to the store, report it with its type, and leave it in PersonalFinance's inbox with every
   batch of that document unfiled. Hand the inbox file over through the document store's own
   inbound hand-off: copy it, do not move it, to where the store receives documents, and have the
   store take it in. In FilingCabinet: copy it into FilingCabinet's inbox, then run
   `ingest --inbox`, as section 7 of the
   [interop contract](https://github.com/meridun/FilingCabinet/blob/dev/docs/Architecture_Interop.md)
   describes.
3. Confirm that the document store holds a document with exactly that sha256, and that at least
   one of its paths is not marked missing. That path must be the store's own copy, never the file
   in PersonalFinance's inbox (`[paths].inbox_dir`) that step 6 removes. In FilingCabinet:
   `locate <sha256>` (CLI or MCP tool) must return `found: true` and an occurrence whose
   `missing_since` is `null` and whose `rel_path` is under FilingCabinet's inbox (`[paths].inbox`
   in FilingCabinet's own `config.toml`). Read the result, not the exit status, which is 0 for an
   unknown hash too. The full rule is in section 7 of the same contract.
4. Call `import_batch_record_filed(batch_id, sha256)`.
5. Call `import_batch_lookup(batch_id)` and check that `filingcabinet_sha256` is set.
6. Only then remove the file from the inbox.

In FilingCabinet the accepted types are `[ingest].extensions` in FilingCabinet's own
`config.toml`, or its default, `.pdf` and image types, when the key is not set. The default does
not include `.ofx`, `.qfx` or `.csv`. Compare extensions in lowercase. Only the owner changes the
setting; never edit the store's configuration yourself. A list that is set replaces the default,
so the owner restates the default types beside the added ones, taking them from the commented
`extensions` line in FilingCabinet's `config.example.toml`. A default type left out is no longer
scanned, and the next ingest that covers documents of that type marks them missing. Each entry
needs its leading dot (`".ofx"`): without it the entry matches nothing, and there is no error. Once
the type is accepted, filing resumes at step 2.

If any step fails, stop and leave the file in the inbox. To find the batch for a filed
document later, call `import_batch_lookup(sha256=...)`. A document imported for several
accounts (see the Extraction procedure) has one batch per account, all with its sha256: call
`import_batch_record_filed` once per batch, and `import_batch_lookup(sha256=..., account=...)`
to find one of them. If the document later leaves the store, the owner removes the batch's
reference with `pf batch detach --batch N --sha256 HEX` (CLI-only); it can be recorded again once
the document is filed again.

`import_batch_list(unfiled=true)` lists the batches still to file. To file many, follow the
`pf-file-statements` skill (`.github/skills/pf-file-statements/SKILL.md`).

For a backlog whose documents are already in the store, or to check later that recorded documents
are still there, use `pf batch reconcile-filed --manifest FILE` (CLI-only). It compares every
recorded reference, an unsettled charge's receipts included, with a FilingCabinet export manifest,
and records the batches whose document has a live path. Use a fresh full export: run a full `ingest`
of the store first (not `ingest --inbox`, which looks for missing files in the inbox only, so a path
elsewhere can be stale), then `export` without `--since`. Show the owner the dry run with its live
paths, and only after they approve run it again with `--apply --plan ID`, the id that dry run
printed. A refused id means the batches changed: show the new dry run. A live path is what the
store's index held when the manifest was made, not a check of the file. This command does not
replace step 3 and never licenses removing an inbox file: a batch whose file is still in
PersonalFinance's inbox is filed by the steps above. So is a batch whose only live path is
PersonalFinance's own inbox copy; it is not filed, so if the dry run lists one, do not apply that
plan. A reference reported absent is the owner's to detach. On a posted charge that takes
`pf charge unmatch` first, also the owner's.

## Documenting a hand-entered balance

A `manual` or `backfill` balance (a house valuation, a vehicle, a loan with no download) is
read from a document the owner keeps in FilingCabinet: a tax notice, an appraisal, a lender
statement. Record which one, in this order, each step only after the one before succeeded:

1. File the document with FilingCabinet's own CLI or MCP tools.
2. Confirm that the document store holds a document with exactly that sha256, with at least one
   path not marked missing (in FilingCabinet: `locate <sha256>` returns `found: true` and an
   occurrence whose `missing_since` is `null`). PersonalFinance does not check the hash
   when it records it.
3. The owner records the balance with the reference (`pf balance add --account <name> --date
   <YYYY-MM-DD> --amount <amount> --filed <sha256> [--note <text>]`), or, for a balance
   already stored, call `balance_record_filed(account, as_of, sha256, note=...)` (`source`
   `backfill` for a backfilled one).
4. Check with `balance_lookup(sha256)` that the balance is listed.

A balance may name several documents, and one document may back several balances. A wrong
reference or note is corrected by the owner with `pf balance detach` (CLI-only), then attached
again. A statement balance's document is its import batch's (see the filing steps above).

## Documenting a transaction

A transaction can name the document its detail came from, such as a receipt the owner keeps in
FilingCabinet. It is always optional. Record it in this order, each step only after the one before
succeeded:

1. Find the transaction with `txn_list` and confirm with the owner its `txn_id`, date and amount,
   which document belongs to it, and the exact note text if there is one. Never pair a receipt
   with a transaction on your own initiative, however well the amounts match: nothing in the
   engine can detect a wrong pairing. One approval covers only the pairs shown; a changed
   transaction, document or note needs a new one.
2. File the document with FilingCabinet's own CLI or MCP tools.
3. Confirm that the document store holds a document with exactly that sha256, with at least one
   path not marked missing (in FilingCabinet: `locate <sha256>` returns `found: true` and an
   occurrence whose `missing_since` is `null`). PersonalFinance does not check the hash
   when it records it.
4. Call `txn_record_filed(txn_id, sha256, note=...)` with exactly what the owner approved.
5. Check with `txn_lookup(sha256)` that the transaction is listed.

A transaction may name several documents, and one document may back several transactions (one
receipt paid with two cards). Receipts and parts are independent: a transaction may have either,
both or neither. A wrong reference or note is corrected by the owner with `pf txn detach-filed`
(CLI-only), then recorded again.

A transaction can also name the retailer order it paid for: a source name and the retailer's own
order id, never the order's contents. This is optional too, and FilingCabinet has no part in it:

1. Find the transaction with `txn_list` and confirm with the owner its `txn_id`, date and amount,
   the source name and the exact order id. Never pair an order with a transaction on your own
   initiative, however well the amounts match: nothing in the engine can detect a wrong pairing.
   One approval covers only the pairs shown. The source is the owner's own short name for the
   retailer: reuse the name already on the owner's other orders (`txn_list` with `has_order`),
   because another name is another source.
2. Call `txn_record_order(txn_id, source, order)` with exactly what the owner approved; the order
   id is text, even when it is all digits, and its case counts.
3. Check with `txn_lookup(source=..., order=...)` that the transaction is listed.

One order may be recorded against several transactions (one charge per shipment, a later refund),
and a transaction may hold several orders. A wrong order reference is corrected by the owner with
`pf txn detach-order` (CLI-only), then recorded again.

## Recording an unsettled charge

A purchase whose transaction is not imported yet (it has not posted, or it is not clear which
account paid) can be recorded as an unsettled charge. It is not a transaction and no report counts
it. It is **recorded** until the owner matches it to the imported row, and **posted** afterwards.
Never record or match one on your own initiative.

1. Confirm every value with the owner: date, signed amount, currency, description, and the account
   if it is known. Leave the account out when it is not; never guess one. Then call
   `charge_record(charged_on, amount, description, ...)`. If `possible_duplicates` is not empty,
   tell the owner: the same purchase may be recorded twice.
2. Attach only details the owner approved: category, tags and note (`charge_update`), parts
   (`charge_split(..., dry_run=true)` first), an order (`charge_record_order`), a receipt
   (`charge_record_filed`, after steps 2 and 3 of
   [Documenting a transaction](#documenting-a-transaction)).
3. Name or correct the account with `charge_update(charge_id, account=...)` once the owner knows
   it. A charge with no account can also be matched directly.
4. After an import, call `charge_candidates(charge_id)` and show the owner every candidate with its
   amount and date difference, and the other charges it also fits. Ask which one it is, even when
   there is only one: nothing in the engine can detect a wrong pair. The owner may name a row that
   is not suggested. When a charge has no candidates but an `opposite_sign_count`, rows would fit if
   its sign were reversed: ask the owner whether it was entered the wrong way round (money out is
   negative), and correct it only with their answer (`charge_update(amount=...)`, or
   `charge_split(..., amount=...)` when it has parts).
5. Run `charge_match(charge_id, txn_id, dry_run=true)` and show the owner the difference, what is
   carried over, a rule's category that would be replaced (`replaced_category`), every conflict
   with both values, and the `refusal`. When `category_unused` is true, say that the transaction is
   already split, so reports use its parts and the category changes no figure. The owner chooses
   `transaction` or `charge` for each conflict; pass the choices as `keep_category`, `keep_note`,
   `keep_parts` and `keep_document_notes`, and show the dry run again.
6. Parts must sum to the posted amount. When the amount differs (a tip, for example), ask the owner
   how the difference is divided and resubmit the full parts with
   `charge_split(charge_id, parts, amount=<posted amount>)`. Never invent or adjust a part.
7. Call `charge_match(charge_id, txn_id, ...)` with exactly what the owner approved, then check with
   `charge_list(state="posted")`.

Record one charge for each row expected to post: a charge matches one transaction, and a
transaction one charge. A charge never posts or expires by itself; tell the owner about old ones.
The rest is the owner's, with the CLI: `pf charge remove` deletes a recorded charge, and
`pf charge unmatch` undoes a wrong match (`--dry-run` first), which leaves what was carried over on
the transaction and lists it. A posted charge cannot be changed until then.

## Extraction procedure

Only for an account whose institution offers no OFX/QFX or CSV export (commonly a loan or a
credit line), or for an investment or retirement account's history older than the broker's
download reaches: the statement exists only as a document (a PDF) or an on-screen list. You
read the document; the engine validates what you submit and records the document only by its
hash.

1. Put a copy of the statement document in the inbox directory, with the owner's agreement;
   `import_extraction` refuses any path outside it. The kept copy stays in the documents
   directory.
2. Transcribe every transaction on the statement as a row: `posted_on` (`YYYY-MM-DD`),
   `amount` as decimal **text** with its account-relative sign (positive into the account,
   e.g. a loan payment; negative out, e.g. interest, a fee or a draw), `description`, and
   `payee` when the statement shows one. Never send an amount as a number.
3. Always give the statement's totals when the document shows them: `opening_balance` and
   `closing_balance` together, in the ledger sign (a debt owed is **negative**: a loan balance
   of 1,000.00 is `"-1000.00"`), and/or `period_total` (the net change), plus `period_start`
   and `period_end`. Rows that do not sum to the totals are refused; never adjust a row or a
   total to make them agree: re-read the document, and if it still does not reconcile, tell
   the owner.
4. Mask any account or card number in a description or payee to its last 4 digits (a run of
   9 or more digits is refused); there is no field for one, and never send it.
5. **Always run `import_extraction(..., dry_run=true)` first and have the owner review it**:
   the counts (new, duplicate, conflict), every row listed in `duplicates` (the existing
   transaction each one matched), the statement dates, the closing balance and the
   `reconciliation` (or the not-reconciled warning). `reconciliation.not_stored` and
   `stored_sum_minor` say how many rows would not be stored and what the stored rows sum to;
   when a reconciled statement has rows not stored, a not-stored warning says so. Only after the
   owner agrees, run it again without `dry_run`, with exactly the same rows and totals.
6. Report every refusal and every warning verbatim, in particular the warning that the
   extraction was not reconciled (no statement totals given) and that the account binding is
   none (only the owner's choice of account guarded the import). `already_imported` means this
   document was imported before for this account.
7. **A document holding statements for several accounts** (e.g. a checking and a savings
   statement mailed together): do not split the file. Import the same, unsplit document once
   per account: one dry run and one import for each account, each with only that account's
   statement rows and totals. Each import is its own batch; the batches share the document's
   sha256, so each traces back to the original the owner keeps. `already_imported` is per
   account: resubmitting the document for an account already imported is refused, while
   another account in it still imports.
8. **Investment statements** (an `investment` or `retirement` account): transcribe every
   transaction, including the internal ones (buys, sells, reinvestments), and give each row an
   `investment` object, on every row or on none: `action` is one of `buy`, `sell`, `reinvest`,
   `income`, `expense` or `cash` (money moved in or out of the account), with optional `units`
   and `unit_price` as text. A `buy` must be negative (money out) and a `sell` positive (money
   in); the other actions are not sign-checked. Never send `internal`: the engine derives it
   (buy, sell and reinvest are left out of spending and cash flow). A dividend that was
   reinvested is two rows: the dividend (`income`, positive) and the reinvestment (`reinvest`,
   negative). The statement's opening and closing **values** are market values, not row sums:
   never give them as `opening_balance`/`closing_balance`. Give `period_total` as the net cash
   movement (from the statement's own figures where it prints them), and the closing value as
   `market_value` with `period_end`, recorded as the statement balance (never reconciled). In
   the dry run also review `internal_rows` and the balance snapshot. The same period imported
   later from an OFX download is the owner's concern: extracted and OFX rows never match as
   duplicates, so tell the owner which dates an extraction covered. A dropped internal row is
   listed in `duplicates` and warned about like any other, including a pair that nets to zero
   (a dividend and its reinvestment).
9. **A run of consecutive statements** (a backlog for one account): a dry run only sees rows
   already imported, so dry runs of statements not yet imported all show `duplicate: 0` and
   cannot reveal a row that a later statement repeats from an earlier one. Import in date
   order, and dry-run each statement only after the previous one is imported. A row repeated
   across statements is a `duplicate` and is not stored: report every not-stored warning (and
   every duplicates warning on a submission without totals) to the owner, with the listed
   rows. The owner decides: an overlapping period repeats earlier rows legitimately (nothing
   to do), while a real repeated row, such as a disputed charge billed again with its original
   date and text, is added by the owner with `pf import-extraction <document> --account <name>
   --submission <file.json> --add-missing`. That flag is CLI-only and never run by you.
10. As after any import, when `charge_list` shows recorded charges, call `charge_candidates()`
    and ask the owner about each pair it suggests.

The CLI equivalent, for the owner: `pf import-extraction <document> --account <name>
--submission <file.json> [--dry-run]`, the JSON file holding the same `rows` and totals. With
`--add-missing` (owner only), the same document's existing batch gets exactly the rows of the
submission it lacks; it is refused unless the submission reconciles against stated totals and
holds every row the batch stored, records no statement balance, and a second run adds nothing.

Recovery from a wrong import is `pf batch revert <id>`, run by the owner, with `--dry-run` first. It
removes that batch and the rows it created, takes a snapshot first, and refuses when those rows
carry owner edits or transfer links, or are matched to an unsettled charge, unless `--force` is
given. A matched charge then returns to recorded with its details, ready to be matched again.
`pf restore` of a snapshot remains the fallback. Rows a reconciled statement did not store are
recovered with `--add-missing` instead. A reinvestment's income stored twice needs no revert: the
owner removes the extra row with `pf txn drop-doubled-income` (dry run, snapshot and `--force` as
above), and `pf txn restore-reinvest-income` puts it back. An import that adds rows takes a snapshot
automatically when a backup directory is configured; pass any `warnings` from the result on to the
owner.

## Checking a download against its statement

An institution's download can leave out rows that its statement for the same period prints. To find
them, for an account fed by a download:

1. Transcribe the statement by steps 2 to 4 of the [Extraction procedure](#extraction-procedure),
   and step 8 for an investment or retirement account. The document need not be in the inbox. When
   a statement prints two dates, use the posting date; for a buy or a sale, the trade date.
2. Call `check_extraction(account, rows, ...)` with the statement's totals, and report every refusal
   and warning verbatim.
3. Show the owner the `missing` rows with no `near_date` first. Show those with one apart from them,
   as possibly the same transaction under another date: dates are compared exactly, and a near
   date is only a hint.
4. Add no row on the strength of the result, and never import the checked submission into an
   account fed by a download: the rows the account already holds would be stored twice. What to do
   about a missing row is the owner's decision.

The CLI equivalent: `pf check-extraction --account <name> --submission <file.json> [--json]`. It
exits 0 even when rows are missing.

## Categorizing

Categories are addressed by path (`Food:Groceries`). Rules live in the owner's private rules
file (`[paths].rules_file` / `PF_RULES_FILE`; see `paths`), never in this repository; the first
matching rule wins. Rule-assigned categories are re-derived on every run; manual ones are never
changed by rules.

1. Run `categorize(dry_run=true)` (optionally by account and dates) and show the owner the
   counts (assigned, changed, cleared, unchanged, manual skipped, uncategorized remaining),
   the per-rule matches, and the `rows` list: in particular every cleared and changed row and
   every tag change, with the old and new rule. When `rows_truncated` is above 0, say how many
   more rows there are. Run `categorize()` only after the owner agrees.
2. Count what is left with `txn_count(uncategorized=true)` and list it with
   `txn_list(uncategorized=true)`.
3. Propose categories to the owner and call `txn_set_category` only for the assignments the
   owner approved.
4. Propose new rules as text for the owner to add to their rules file. Edit that file only when
   the owner tells you to; the MCP tools never edit it.
5. Never invent categories: use paths from `category_list`, and if one is missing ask the
   owner to run `pf category add`. Tags work the same way: they must already exist
   (`tag_list`), and only the owner creates them (`pf tag add`). A rule may set `tags` as well
   as, or instead of, a category; every matching rule adds its tags, and `txn_set_tags` (only
   for changes the owner approved) makes a tag manual, which rules never remove.
6. Never put the owner's real rules or categories in this repository, an issue, a pull request
   or a commit message.

## Itemizing a transaction

A transaction can be itemized into parts (the lines of a receipt, or a net salary's gross pay,
taxes and deductions), each with its own category, label and tags. Itemizing is always optional
and always the owner's: never itemize on your own initiative.

1. Find the transaction with `txn_list` (or `txn_count`) and confirm its `txn_id` and amount
   with the owner.
2. Build the parts only from what the owner gives you (a receipt, an order, a pay slip). Each
   part: `amount` as decimal text in the transaction's currency with the transaction's sign
   convention (a refund line or a tax inside a deposit has the opposite sign), a `category`
   path from `category_list`, an optional `label` and optional `tags`. The amounts must sum
   exactly to the transaction's amount: the engine never invents a remainder, so allocate tax,
   shipping and discounts the way the owner says (their own parts, or spread over the items).
3. Run `txn_split(txn_id, parts, dry_run=true)` and show the owner every part and the sum.
4. Call `txn_split(txn_id, parts)` only for the parts the owner approved. A second call
   replaces all parts at once; to correct a part, resubmit the full corrected list.
5. Labels follow the note rules: at most 200 characters, no control characters, and no run of
   9 or more digits (never an account, card or order number of that length). Tags must
   already exist (`tag_list`); only the owner creates them (`pf tag add`).
6. Removing parts is the owner's, with `pf txn unsplit --txn N`. A confirmed transfer leg cannot
   be itemized, and an itemized transaction cannot be confirmed as a transfer until the owner
   unsplits it.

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
- Statement PDFs and other account documents (tax forms, notices, agreements): ask the owner
  before each document download or clearly stated batch, and save them to the documents
  directory (`[paths].documents_dir` / `PF_DOCUMENTS_DIR`; see `paths`) as
  `<institution-slug>-<account-slug>-<kind>-<period-end>.pdf` (the skill's naming scheme),
  never into this repository or the inbox (except the copy the Extraction procedure puts in the
  inbox, with the owner's agreement).
- Never pass a PDF to `import_file`; documents are kept. A statement for an account with no
  download is transcribed through the Extraction procedure above, never parsed by the engine.

## Privacy

This repository is public. Never put real statements, account numbers, balances, transaction
details, institution lists, exports or database files in the repo, in issues, in pull requests
or in commit messages. Test fixtures are fabricated (invented names, institutions, numbers and
amounts). Which institutions the owner uses lives only in private config and data outside the
repo. Account numbers appear in output only as the last four characters.

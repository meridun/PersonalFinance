---
name: pf-fetch-records
description: Retrieve statement files from an institution's website with the owner, then dry-run and import them. Use when the owner asks to "pull my statements", "download transactions from my bank", "fetch records from <institution>", "get this month's card activity", "download my statement PDFs", "get my tax forms", or otherwise wants statements or account documents downloaded from a bank, card or broker site and imported or kept.
---

# pf-fetch-records

Owner-directed retrieval: the owner signs in, you drive the browser to the export page, download
a statement file with the owner's approval, and import it through the engine. `AGENTS.md` is the
binding contract; this skill is the procedure that follows it.

## When to Use

- The owner wants statements or transactions downloaded from an institution's website and
  imported ("pull my statements", "download transactions from my bank", "fetch records from
  Example Bank").
- Catching up an account whose newest import is behind.

## When NOT to Use

- The file is already in the inbox: skip to step 6 (dry run).
- Anything that moves money or changes the account: transfers, payments, bill pay, trades,
  settings, contact details, alerts. Retrieval is read-only; refuse and tell the owner.
- Entering transactions by hand: never transcribe them into the database.

## Ground rules

- **Read-only.** Never initiate a transfer, payment, trade, or any settings change.
- **Browser-agnostic.** Use whatever browser tooling you have; nothing here depends on one.
- **Credentials are the owner's.** Never type passwords, account or card numbers, or one-time
  codes; never solve CAPTCHAs.
- **Private knowledge stays private.** Institution-specific notes go only in the owner's
  playbooks directory, never in this repository, its issues, PRs or commits.
- **Show at most the last four characters** of any account or card number.

## Procedure

### 1. Before the browser

1. Call the MCP tool `paths` (or `pf paths --json`). If `inbox_dir.path` is null, stop and tell
   the owner to set `[paths].inbox_dir` or `PF_INBOX_DIR`. If `documents_dir.path` is null,
   the documents step (step 8) is skipped: tell the owner to set `[paths].documents_dir` or
   `PF_DOCUMENTS_DIR` to keep statement PDFs; this is not a reason to stop.
2. If `playbooks_dir.path` is set, load `<playbooks_dir>/<slug>.md` for the institution
   (slug: lowercase, hyphens, e.g. `example-bank`). No playbook (or no playbooks directory):
   proceed by exploration and write one at the end (step 10).
3. Confirm with the owner: institution, which accounts, and the date range.
4. Check each target account exists (`account_list`). If one is missing, `pf account add` is the
   owner's verb: ask them to run it, or to tell you to run it.

### 2. Sign-in

1. Open the institution's site in a new tab and hand it to the owner.
2. The owner signs in and completes MFA. Wait until they say they are done.
3. If the site blocks the browser tooling (bot check, CAPTCHA, unsupported browser), stop and
   ask the owner to download the file themselves into the inbox, then continue at step 6.

### 3. Find the export

- Prefer OFX/QFX (often labelled "Quicken" or "Microsoft Money") over CSV; the engine imports
  OFX/QFX only. Note any format limits the site imposes (maximum range, history depth).
- Posted transactions only: leave "include pending" off.
- After switching accounts, re-check the selected format and range; some sites reset them.

### 4. Ask before each download

State the source host, the account (last four characters at most), the format and the date
range, and wait for approval. One approval covers exactly what was stated; anything different
(another account, range or format) needs a new one.

### 5. After download

Move the file from the browser's download folder into the inbox under a collision-free name
(site default names often collide):

```
<institution-slug>-<account-slug>-<from>_<to>.<ext>
example-bank-everyday-checking-2026-01-01_2026-01-31.qfx
```

Never put a downloaded file in the repository.

### 6. Dry run first

Run `import_file(file, account, dry_run=true)` (CLI: `pf import <file> --account <name>
--dry-run`). Report the counts (new, duplicate, conflict), the statement range and the ledger
balance, and compare the ledger balance with what the site shows. For an investment statement
also report `balance_parts` (positions, cash, total and the cash rule) and compare the parts and
the total with the site. If a warning says the cash may be counted twice, the real import is
refused: the owner chooses `pf import <file> --account <name> --avail-cash add|omit` (CLI only).
A file may end before the requested end date because only posted transactions are included;
say so rather than treating it as a fault.

### 7. Import only after the owner agrees

- Run `import_file(file, account)` only after the owner says yes to the dry-run result.
- Report conflicts, refusals and `warnings` verbatim. Never work around a refusal by choosing
  another account. `--rebind-account` is the owner's decision, CLI only.
- **Institution change.** If the institution moved the account to another platform (the site
  says so, or the "bound to a different statement account" refusal appears after a merger or
  conversion), tell the owner and suggest `pf import <file> --account <name> --rebind-account
  --rebind-label "<why>" --rebind-from <conversion date>`; they run it. The old binding is kept,
  so old-platform files still import. Report any `possible_duplicates` warning (count and date
  span) verbatim: the two platforms' exports may overlap with different transaction ids.
- Record the platform change in the playbook's "Platform changes" section: the date, which
  history the old and new platform each hold, and where the old documents are. No identifiers.

### 7a. File the imported statement file

After a successful import, file the original with FilingCabinet and record the reference, in the
order the [AGENTS.md](../../../AGENTS.md#filing-imported-statement-files) procedure gives:
confirm filed by hash, `import_batch_record_filed`, check with `import_batch_lookup`, and only
then remove the file from the inbox. If any step fails, leave the file where it is. To file many
batches at once, use the [pf-file-statements](../pf-file-statements/SKILL.md) skill.

### 8. Documents

Statement PDFs and other account documents (tax forms, notices, agreements) are worth keeping
even when they duplicate imported data: they are the institution's own record and stay
available if the site or account later does not. Skip this step if `documents_dir` is not
configured (step 1.1).

- **Ask before each download or clearly stated batch.** State the source host, the account (last
  four characters at most), the document kinds and the periods, and wait for approval. One
  approval covers exactly what was stated.
- **Name each file predictably:**

  ```
  <institution-slug>-<account-slug>-<kind>-<period-end>.pdf
  example-bank-everyday-checking-statement-2026-01-31.pdf
  ```

  `<kind>` is `statement`, `tax-form`, `notice` or `agreement` (lowercase, hyphens);
  `<period-end>` is the ISO `YYYY-MM-DD` date the document covers up to, or its issue date when
  it covers no period. A document covering several accounts uses the account slug
  `all-accounts`. If the name is taken by a different file, append `-2`, `-3`, ...; if an
  identical file is already there, skip it as already kept.
- **Place files in `documents_dir`**, never in the inbox and never in the repository.
- **Never import a PDF as transactions**: do not pass it to `import_file`. Turning statement
  content into rows is a separate extraction path (#9).
- The document archive stays the system of record; this application stores no document bytes.
  Imported statement files are linked by sha256 once filed in FilingCabinet (step 7a);
  `documents_dir` PDFs are not linked.
- Record where documents live on the site, how far back they go and their default file names
  in the playbook's "Documents" section.

### 9. Accounts with no download

If an account offers no file export, say so and record it in the playbook under
"Not available / follow-ups". Do not transcribe its transactions into the database by hand.
Its statement PDFs (step 8) may be the only record: offer to keep them.

### 10. Finish

- Leave the owner signed in unless they ask otherwise; never sign out or change settings for
  them.
- Close tabs you opened only when the owner says so, or the task is done and they agreed.
- Update the playbook with anything new you observed (export path, formats, quirks), with
  today's date as `last verified`. For a new institution, copy
  [examples/playbook-template.md](examples/playbook-template.md) to
  `<playbooks_dir>/<slug>.md` and fill it in. With no playbooks directory configured, offer the
  notes to the owner in chat instead and suggest setting `[paths].playbooks_dir`.
- Never write institution-specific notes into this repository, its issues, PRs or commits.

## Playbooks

A playbook is the owner's private, per-institution memory of how retrieval works there: account
mapping, export clicks, formats, quirks. It never contains credentials, security answers, full
account numbers or balances. The template is
[examples/playbook-template.md](examples/playbook-template.md); its example content is invented.

## References

- [AGENTS.md](../../../AGENTS.md): tool surface, import procedure, privacy rules
- [docs/Architecture.md](../../../docs/Architecture.md#ingest): what `import_file` checks
- [config.example.toml](../../../config.example.toml): `inbox_dir`, `documents_dir` and
  `playbooks_dir`

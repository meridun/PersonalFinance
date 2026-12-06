> Playbooks never contain credentials, security answers, full account numbers, or balances.
> Copy this file to `<playbooks_dir>/<slug>.md` and replace every example value.

# Example Bank

- slug: `example-bank`
- last verified: 2026-01-31

## Accounts

| Site label | App account name | Type | Download available |
|---|---|---|---|
| Everyday Checking ...0000 | Everyday checking | checking | yes (QFX) |
| Rainy Day Savings ...1111 | Rainy day savings | savings | yes (QFX) |
| Example Rewards Card ...2222 | Rewards card | credit_card | CSV only |

## Export path

1. Accounts overview, select the account.
2. "Activity" tab, then "Download".
3. Choose the format, set the date range, click "Download".

## Formats and limits

- QFX labelled "Quicken (Web Connect)"; CSV also offered.
- At most 24 months of history; at most 365 days per file.

## Quirks

- The date range clears after switching accounts; set it again each time.
- "Include pending" is on by default; turn it off.

## File naming

Default name is `download.qfx` for every account; rename to
`example-bank-<account-slug>-<from>_<to>.qfx` in the inbox.

## Documents

- Where: "Statements & Documents" in the top menu; tabs "Statements", "Tax Forms", "Notices".
- How far back: statements 7 years; tax forms 7 years; notices 18 months.
- Default names: statements are `Statement.pdf`, tax forms `TaxDocument.pdf`; rename to
  `example-bank-<account-slug>-<kind>-<period-end>.pdf` in the documents directory, e.g.
  `example-bank-everyday-checking-statement-2026-01-31.pdf`.
- The year-end tax form covers all accounts:
  `example-bank-all-accounts-tax-form-2025-12-31.pdf`.

## Platform changes

- 2026-01-08: Everyday checking moved to the institution's new online platform. Downloads on
  the new site start on 2026-01-08; older history is only in the statement PDFs kept from the
  old site. Rebound with `--rebind-label "moved to the new platform" --rebind-from 2026-01-08`.

## Completeness check

The ledger balance in the file should match "Current balance" on the account page as of the
file's end date (pending items excluded).

## Not available / follow-ups

- Rewards card: CSV only; waiting on CSV import support.

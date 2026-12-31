# Architecture — Integrations

How PersonalFinance relates to sibling local-first apps. Only the FilingCabinet references on import
batches, on hand-entered or backfilled balances, on transactions and on unsettled charges, and the
retailer order references on transactions and unsettled charges, are built; this page records the
seam and the facts it was designed against (verified against the sibling repos on 2026-12-03).

## The seam: `external_ref`

One table, `external_ref (entity_type, entity_id, system, ref_kind, ref_value)`, unique across
all five columns. `entity_type` / `entity_id` name a local row (`txn`, `account`,
`import_batch`, …); `system` names the other app; `ref_kind` / `ref_value` say how that app
identifies its record. A new app integrates by choosing its `system` name and `ref_kind`s — no
migration. Lookups from the other side use the `(system, ref_kind, ref_value)` index.

PersonalFinance stores **references only**, never another app's bytes or records.

The OFX importer also uses the seam internally: an account's statement-account fingerprint is
an `external_ref` with `system='ofx'`, `ref_kind='acct_fingerprint'` (see
[Architecture.md](Architecture.md#ingest)).

A retailer order on a transaction uses it too, with `system='order'`. That is not a sibling app:
`ref_kind` is the owner's own short name for the retailer (lower case) and `ref_value` the
retailer's order id. Nothing is fetched and no order contents are stored. Record with `pf txn
record-order` (MCP `txn_record_order`), look up with `pf txn lookup --source NAME --order ID` (MCP
`txn_lookup`), correct with the CLI-only `pf txn detach-order`; the rules are in
[Architecture.md](Architecture.md#categories-and-rules), "Transaction orders".

## Cross-tool contract

The canonical statement of how the sibling tools interoperate is FilingCabinet's
[cross-tool interop contract][interop] (meridun/FilingCabinet#38). PersonalFinance's side of it:

[interop]: https://github.com/meridun/FilingCabinet/blob/dev/docs/Architecture_Interop.md

- **Document key.** A document is identified by sha256 over its raw file bytes (`importer.py`
  hashes a statement file with `hashlib.sha256(data)`), the key the contract fixes for every
  tool.
- **References, exchanged as files.** PersonalFinance holds only references (`external_ref`).
  Data crosses between tools through versioned files and the agent, never by reading another
  tool's database.
- **Every integration is optional.** The engine works with no sibling installed; without one,
  no references are recorded.
- **No calls.** The engine never calls a sibling app.
- **No shared runtime.** Instance tooling never runs on another tool's interpreter or virtual
  environment. The engine is stdlib-only, with no runtime dependencies and no PDF library, so an
  instance-side script that needs one (a PDF reader, say) brings its own environment.

## FilingCabinet (document storage)

Verified facts:

- FilingCabinet identifies a document by **`sha256`** (`TEXT UNIQUE NOT NULL`), with an integer
  `document_id` primary key.
- It exposes CLI `fc find` / `fc status` / `fc locate` / `fc export` and MCP tools `find` /
  `status` / `dupes` / `locate` (`locate` and `export` verified on 2026-12-28).

Design: PersonalFinance stores the document's sha256 in `external_ref`
(`system='filingcabinet'`, `ref_kind='sha256'`) — on an `import_batch` for a PDF statement, on
a `manual` or `backfill` `balance_snapshot` for the document a balance was read from, or on a
`txn` for a receipt — and never copies document bytes. sha256 is preferred over `document_id`
because it is content identity and survives a FilingCabinet re-index; `ref_kind='document_id'`
remains available as a secondary pointer.

Status: **built for import batches, balance snapshots and transactions**.

- **Filing is agent-driven.** The engine never calls FilingCabinet: the agent files the
  statement file with FilingCabinet's own tools, then records the reference here. This keeps the
  engine stdlib-only, with no coupling to a sibling app.
- **Record:** `pf batch record-filed --batch N --sha256 HEX` (MCP `import_batch_record_filed`).
  The sha256 must equal the batch's `source_sha256`, so both sides hold the same bytes; a
  repeat is a no-op.
- **Lookup:** `pf batch lookup --batch N | --sha256 HEX` (MCP `import_batch_lookup`) traces a
  batch to its document and a document to its batch. A sha256 matches only a recorded
  reference, never the bare file hash.
- **Unfiled:** `pf batch list` (MCP `import_batch_list`) gives each batch's
  `filingcabinet_sha256`, null until recorded; `--unfiled` (`unfiled`) keeps only the batches
  with none. It judges each batch, not its document. The `pf-file-statements` skill
  ([SKILL.md](../.github/skills/pf-file-statements/SKILL.md)) files many of them.
- **Reconcile:** `pf batch reconcile-filed --manifest FILE [--apply --plan ID] [--json]`
  (CLI-only, `filing.py`) compares the recorded references with a FilingCabinet export manifest,
  a dry run by default. The file is the only input: no path in it is opened. It must be a full
  export (`since` null) with `manifest_version` 1; a higher, missing or non-integer version, a
  filtered export and a malformed or over 32 MB file are refused with nothing written, and unknown
  fields are ignored. A document has a *live* path when an occurrence's `missing_since` is null,
  which is what FilingCabinet's index held when the manifest was made, not a check of the file.
  Batches with a live path and no reference are shown with their live paths, and `--apply` records
  them as `record-filed` would. It needs the plan id the dry run printed and is refused when the
  batches to record have changed. Recorded batch, balance, transaction and charge references that
  are absent or have no live path are only reported (`missing_recorded` in `--json` counts them;
  the exit status stays 0). Charge references appear, under `charges`, only when a charge has a
  receipt; a matched charge's copy and its transaction's are two references. No reference is
  removed. It is not a receipt check: it does not replace the confirmation below and never licenses
  removing an inbox file.
- **Detach:** `pf batch detach --batch N --sha256 HEX` (CLI-only), for a document that has left
  the store. It removes only that batch's reference; the batch, its rows and other batches'
  references stay, and a reference the batch does not hold is refused. No file is touched and no
  snapshot is taken. The reference can be recorded again.
- **Resolve a sha256 to a path.** FilingCabinet's export manifest
  ([meridun/FilingCabinet#39](https://github.com/meridun/FilingCabinet/issues/39)) and its
  `locate <sha256>` lookup
  ([meridun/FilingCabinet#40](https://github.com/meridun/FilingCabinet/issues/40)) are the
  supported ways to turn a stored sha256 into a document's current path. `found: true` from
  `locate` does not promise a file: every path can be marked missing. The agent runs them; the
  engine calls neither, but it can read a manifest file it is given (Reconcile, above).
- **Order:** confirm filed by hash in FilingCabinet, record the reference, and only then clear
  the file from the inbox ([AGENTS.md](../AGENTS.md#filing-imported-statement-files)). The app
  never reads, moves or deletes inbox files for this.
- **Balances (011).** A `manual` or `backfill` balance (a tax notice, an appraisal, a lender
  statement) holds one `external_ref` per document (`entity_type='balance_snapshot'`), with an
  optional note in `balance_document_note`. Record with `pf balance add ... --filed HEX [--note
  TEXT]`, `pf balance record-filed` (MCP `balance_record_filed`) or the `sha256` / `note` columns
  of `pf balance backfill`; look up with `pf balance lookup --sha256 HEX` (MCP
  `balance_lookup`); correct with the CLI-only `pf balance detach`. The hash is not checked
  against FilingCabinet or any file when it is recorded. Order: file the document, confirm the
  hash with FilingCabinet, then record the balance with the reference
  ([AGENTS.md](../AGENTS.md#documenting-a-hand-entered-balance)). A `statement` balance takes
  none: its document is its import batch's.
- **Transactions (017).** A transaction holds one `external_ref` per document, such as a receipt
  (`entity_type='txn'`), with an optional note in `txn_document_note`. Record with `pf txn
  record-filed --txn N --sha256 HEX [--note TEXT]` (MCP `txn_record_filed`); look up with `pf txn
  lookup --sha256 HEX` (MCP `txn_lookup`); correct with the CLI-only `pf txn detach-filed`. The
  hash is not checked against FilingCabinet or any file when recorded, and nothing checks that
  the document belongs to the transaction. Order: the owner confirms the transaction and the
  document, file the document, confirm the hash with FilingCabinet, record the reference, then
  check with the lookup ([AGENTS.md](../AGENTS.md#documenting-a-transaction)).
- **Unsettled charges (018).** A charge recorded before its transaction is imported holds receipts
  and retailer orders the same way (`entity_type='charge'`, the same `system`, `ref_kind` and
  `ref_value`, a document's note in `charge_document_note`). Record with `pf charge record-filed`
  and `pf charge record-order` (MCP `charge_record_filed`, `charge_record_order`); correct with the
  CLI-only `pf charge detach-filed` and `pf charge detach-order`. A match copies them to the
  transaction and the charge keeps its own. `pf txn lookup` finds transactions only
  ([Architecture.md](Architecture.md#unsettled-charges)).

## pemr (medical records)

Verified facts:

- pemr currently has **no cost, charge, claim, EOB, or payment surface**. The closest things are
  a `billing` document category and a `procedure` table (`procedure_id`, `performed_on`,
  `provider`, …, no amount).
- pemr also identifies documents by sha256.

Design: medical-cost linkage is an **open design question**. The likely shape is that
PersonalFinance owns the amounts (a medical payment is a `txn`, categorised like any other) and
references pemr records through `external_ref` — `system='pemr'`, `ref_kind='procedure_id'` or
`'sha256'` for a billing document. Whether claims/EOBs (billed vs. allowed vs. paid) need their
own tables here, and which side owns them, is undecided. Status: **not built**.

## Other specialized apps

Later apps whose costs or income PersonalFinance tracks integrate through the same
`external_ref` seam: pick a `system` name, document its `ref_kind`s on this page, and reference
its records by a stable id or content hash.

---
name: pf-file-statements
description: File many imported statement files with the document store (FilingCabinet) in one run, record the references, and clear the inbox. Use when the owner asks to "file my imported statements", "file the backlog", "file everything I imported", or asks "which batches are unfiled".
---

# pf-file-statements

The bulk form of the `AGENTS.md` section
[Filing imported statement files](../../../AGENTS.md#filing-imported-statement-files). That section is the
binding procedure, and "step N of the procedure" below means its step N. This skill states only
what many documents add.

- A **document** is one `source_sha256` with all its batches: one file imported for several
  accounts has one batch per account.
- A **hit** is a receipt exactly as step 3 of the procedure defines it: a live path under the
  store's own inbox. A copy anywhere else is not a hit.

## When to Use

- The owner asks to file a backlog, or all the batches of a monthly refresh.
- The owner asks which batches are unfiled. That is a question, not a request to file: answer it
  from `import_batch_list(unfiled=true)` and stop.

## When NOT to Use

- One fresh import: follow step 7a of the [pf-fetch-records](../pf-fetch-records/SKILL.md) skill.
- A document behind a balance or a transaction: `AGENTS.md` has a section for each.
- Removing a reference: that is the owner's to run, with `pf batch detach` (owner-only).

## Approval

The owner's request to file is the approval ([Gate tiers](../../../AGENTS.md#gate-tiers)); do not
ask again. Its scope is whole documents:

- Naming a batch names its document, which means every batch with that `source_sha256`.
- When the request names batches, touch no other document. A leftover (step 2) outside the named
  documents is reported and kept, not removed.
- When it names none, every document is in scope.

An install's `PROFILE.md` wins where it is stricter. If it gates hand-offs or inbox removals, the
list from step 2 is what the owner approves before step 3.

## Procedure

### 1. Check the setup

1. Call `paths`. Stop if `inbox_dir.path` is null.
2. Find the store's inbox in the store's own configuration (FilingCabinet: `[paths].inbox` in its
   `config.toml`). Stop if it and `inbox_dir` are the same directory, or if one is inside the
   other: the file to remove could then pass for the store's copy.
3. Find which file types the store accepts, from the store's own configuration or documentation
   (FilingCabinet: `[ingest].extensions`, or its documented default when the key is absent; that
   could be, for example, only `.pdf` and image types). Compare extensions in lowercase. If you
   cannot determine them, ask the owner before any hand-off. Never edit the store's configuration.

### 2. List and match

1. Call `import_batch_list` once, unfiltered, and group the batches by `source_sha256`.
2. Hash every file under `inbox_dir`, subdirectories included, with an operating system tool (for
   example PowerShell `Get-FileHash` or `sha256sum`). Compare in lowercase.
3. Match by hash only, never by `original_filename`. Each document and each file gets one outcome:

| Case | Outcome |
|---|---|
| Document with an unfiled batch and an inbox file of an accepted type | **To file**: steps 4 and 5 |
| Document with an unfiled batch, whose inbox files are all of types the store does not accept | **Not accepted**: never handed off; reported with its type, left unfiled and in the inbox |
| Document with an unfiled batch and no inbox file | **Missing**: reported, left unfiled |
| Inbox file whose document has only filed batches | **Leftover** of an earlier run: step 3 |
| Inbox file that matches no batch | **Unmatched**: reported, left alone |

A document with only filed batches and no inbox file is done; leave it out. Identical inbox files
are one document: hand off one of them, of an accepted type, and remove them all together.

Show the owner the result (file names, batch ids, outcomes) as information, and go on without
waiting for an answer.

### 3. Refresh the store, then finish leftovers

If there is no document to file and no leftover in scope, skip to the report: nothing is written to
the store.

1. Run the store's ingest of its inbox once (FilingCabinet: `ingest --inbox`), before any receipt
   check. It indexes copies an interrupted run left there and marks vanished ones missing, so a
   later hit is never stale.
2. Check receipt for each leftover in scope.
   - **Hit:** check each of its batches with `import_batch_lookup(batch_id)`, then apply the
     removal rule (step 5).
   - **No hit:** keep the file, report it and go on. The store's owner may have filed the document
     out of the store's inbox. Report whether the store shows another live path; if it shows none,
     say that the reference may need the owner's `pf batch detach`. Do not hand the file off again.

### 4. Hand off, in groups

The first group is one document, taken through to the end of step 5. Later groups hold at most 25.
For each group:

1. Check receipt for each document. On a hit, skip the copy: an interrupted run already made it.
2. Copy each of the others into the store's inbox under a free name that keeps the file's
   extension. Never overwrite a file there, and never move the original.
3. If anything was copied, run the store's ingest of its inbox once, then check receipt for each
   copy.

### 5. Record, check, remove

For the same group. Start each phase only when the one before succeeded for the whole group:

1. Every document has a hit.
2. Call `import_batch_record_filed(batch_id, sha256)` for every unfiled batch of every document.
3. Check each of those batches with `import_batch_lookup(batch_id)`: `filingcabinet_sha256` is set.
4. Remove the inbox files under the removal rule.

**Removal rule.** Call `import_batch_list(unfiled=true)` once for the group (once for all leftovers
in step 3). Then, for each document:

- Its sha256 is still in that list: a batch was imported during the run. Keep the file and report
  it; the next run files it.
- The owner has said they still mean to import the document for another account: keep the file and
  report it.
- Otherwise every batch of the document is filed. Hash the inbox file again and remove it only if
  the hash is unchanged.

### 6. Stop rule

Any of these stops the whole run:

- a copy, ingest, listing, record or lookup that fails, or a lookup that shows no reference;
- a receipt check that cannot be run;
- no hit for a document **to file** after its ingest;
- an inbox file whose hash changed.

Then copy, record and remove nothing more, leave the remaining files in the inbox, and report which
document failed and at which step.

The reported outcomes do not stop the run: not accepted, missing, unmatched, a leftover with no
hit, a file kept under the removal rule.

### 7. Resume

Run the skill again from step 1. It needs no saved state:

| Stopped after | The next run sees | And does |
|---|---|---|
| copy, before ingest | to file | the refresh indexes the copy: hit, no second copy |
| ingest, before record | to file | hit, no second copy; records |
| ingest, before record, and the store's owner has since filed the document elsewhere | to file | no hit; copies once more, because only a path under the store's inbox is a receipt |
| recording some of a document's batches | to file | records only the unfiled ones |
| record, before remove | leftover | hit: removes; no hit: keeps and reports |

### 8. Report

Give the counts, with batch ids, of documents filed, not accepted, missing and remaining, and of
files left over (removed and kept) and unmatched. Show no account numbers and no amounts.

## References

- [AGENTS.md](../../../AGENTS.md#filing-imported-statement-files): the procedure for one batch
- [Architecture_Integrations.md](../../../docs/Architecture_Integrations.md#filingcabinet-document-storage):
  what a reference is
- [Interop contract](https://github.com/meridun/FilingCabinet/blob/dev/docs/Architecture_Interop.md),
  section 7: FilingCabinet's inbound hand-off

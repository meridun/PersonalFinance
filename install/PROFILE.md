# Work-loop profile: <INSTALL>

The template for a private PersonalFinance install. Copy this file into the install and fill the
blanks there; never fill it here, because this repository is public. The steps are in
`docs/Development_InstallAdoption.md` in the framework checkout.

**Which repository.** `AGENTS.md` and the `pf-fetch-records` and `pf-file-statements` skills are the
ones in the framework checkout. Where they say "this repository" or "the repository" they mean the
framework checkout, never the install repository, and their relative paths resolve in the framework
checkout too. The rules file, CSV profiles and playbooks therefore belong in the install.
Statements, the database and the key file belong in neither.

**Precedence.** Inside a work-loop pass this profile wins wherever it is stricter than `AGENTS.md`
or the skill, and it never loosens either. Two places differ from what they say:

- Owner-only verbs: `AGENTS.md` lets the agent run one that the owner names in the conversation.
  Here the agent never runs one.
- Playbook edits: step 10 of the skill updates the playbook without asking. Here the owner sees the
  text first.

## Slots

- **Tracker:** *(fill in)* Where items live (it must be private), the priority order, and how the
  next item is chosen. The guide has defaults.
- **Instructions:** *(fill in)* The install's own rules, plus the per-institution playbooks in the
  directory `[paths].playbooks_dir` names, each started from
  `.github/skills/pf-fetch-records/examples/playbook-template.md` in the framework checkout.
- **Tools:** The `pf` CLI or its MCP mirror is the only way to change the data. Use the MCP tools
  first, as `AGENTS.md`, `## Roles`, says. Statement and document retrieval follows the
  `pf-fetch-records` skill: read `.github/skills/pf-fetch-records/SKILL.md` in the framework
  checkout before the first step, because the skill does not trigger by itself in an install.
- **Boundary:** Never open, copy, edit or delete the database file. Never read, copy, print, move or
  delete `personalfinance.key`. Never sign in, type credentials or move money. Nothing private goes
  in the framework repository, its issues or its pull requests. The tracker and the record hold no
  credentials and no account number beyond its last four characters; prefer counts, batch ids and
  transaction ids to amounts.
- **Gate rule:** The tier of every verb, tool and flag is the one in `AGENTS.md`, `## Gate tiers`.
  Approval takes the form that section gives, including its single filing exception. One approval
  covers exactly what was shown.
  - Owner-only (the agent never acts): everything that section marks owner-only. In a work-loop pass
    the agent never runs one, even when asked; it gives the owner the exact command.
  - Ungated: none. Reads change nothing, so they are not effects and need no gate. Writing evidence
    and state on the item is the loop's own Record and Close, not an effect.
  - Gated, although no `pf` verb covers them:
    - Editing the rules file, the CSV profiles or a playbook: show the exact text change. The rules
      file is edited only when the owner says to, as `AGENTS.md` requires.
    - Each download of an importable statement file: its own approval, never batched. Only document
      downloads (statement PDFs, tax forms, notices, agreements) may be approved as one clearly
      stated batch, as `AGENTS.md` allows.
    - Copying a statement document into the inbox for an extraction.
    - Handing a file to FilingCabinet (an imported statement, or the document behind a balance, a
      transaction or an unsettled charge), and removing an imported file from the inbox. The plan
      names each with the import, balance, transaction or charge it belongs to. The order, and the
      checks between the steps, are those of the matching `AGENTS.md` section:
      `## Filing imported statement files`, `## Documenting a hand-entered balance` or
      `## Documenting a transaction`.
    - Committing the install repository, with one exception: a commit whose staged files are all
      item files (`items/*.md`) is part of Record and Close and needs no approval. The agent checks
      the staged list first. For any other commit the agent lists the files and waits for approval.
    - Pushing the install repository: the agent lists the files of every unpushed commit first.
- **Check:** Per kind of effect:
  - A write with a dry run: the real run's counts equal the approved dry run's. A difference is a
    failure to report, not to correct.
  - An extraction: it reconciles against the statement's totals, per `AGENTS.md`,
    `## Extraction procedure`. Without totals it is not verified, and the item says so.
  - A write with no dry run: read the record back and compare it with what was approved.
  - A rules file change: a categorize dry run before the real one; its listed rows are the evidence.
  - A CSV profile change: an import dry run of a file that uses it.
  - A playbook change: the owner's review of the text.
  - A FilingCabinet hand-off: the confirmation step of the matching `AGENTS.md` section (the three
    that the Gate rule slot lists), met in full. A document reported only as found is not verified.
  - A push: the pushed file list is the one approved, with no statement, database or key file in it.
- **Sinks:** *(fill in)* Where evidence, settled decisions, playbook updates and the install-state
  record are written.

## Undo

What the agent cannot undo, per kind of effect. Every `pf` verb in the last column that
`AGENTS.md` marks owner-only is the owner's to run.

| Effect | What the agent cannot undo | Owner's recovery |
|---|---|---|
| Import (file or extraction) | The batch, its rows and its statement balance. Also the account's binding to the statement's account number, set by its first OFX/QFX import, which a revert leaves in place | `pf batch revert <id> --dry-run`, then without it; `--force` if the rows carry owner edits or links. `pf restore` undoes the import only from a snapshot taken before it: the automatic one is taken after the rows are added |
| Categorize run | The previous rule-assigned categories and tags; no snapshot is taken | Correct the rules file and categorize again. `pf restore` helps only if a snapshot from before the run exists, for example from `pf backup`, and it also drops every later write |
| Category, tag, note or parts set on a transaction | The previous value, which is not kept: record it on the item before writing | Approve a write of the recorded value; `pf txn unsplit` to remove parts |
| Filing reference on a batch | The reference, once recorded | A wrong hash cannot be recorded (it must equal the batch's own). If the document has left the store, `pf batch detach`, then record again once it is filed |
| Filing reference on a balance | The reference and its note | `pf balance detach`, then attach again |
| Filing reference on a transaction | The reference and its note | `pf txn detach-filed`, then record again |
| Order reference on a transaction | The reference | `pf txn detach-order`, then record again |
| Unsettled charge recorded, or its details changed | The charge, its parts and its references; the previous value of a changed field is not kept: record it on the item before writing | Approve a write of the recorded value; `pf charge unsplit`, `pf charge detach-filed` or `pf charge detach-order` for one detail; `pf charge remove` for the whole charge |
| Unsettled charge matched to a transaction | The match, what it carried to the transaction, and any value there the owner chose to replace | `pf charge unmatch --dry-run`, then without it; it lists what stays on the transaction, to correct with `pf txn set-category`, `pf txn set-note`, `pf txn set-tags`, `pf txn unsplit`, `pf txn detach-filed` or `pf txn detach-order` |
| Hand-off to FilingCabinet | The stored document; PersonalFinance has no command that removes it | Remove it with FilingCabinet's own tools |
| Commit of the install repository | Nothing, while it is not pushed | Revert or amend the commit |
| Push of the install repository | Anything private once pushed: a later commit or a history rewrite does not recall copies already made | Treat it as disclosed: remove it from the remote's history and replace any exposed secret. The file list before the push is the only real protection |
| Rules, CSV profiles, playbooks | Nothing, if the install repository was committed first; rows already categorized or imported stay as they are | Revert the commit, then categorize again, or revert the affected batch |
| Download, or removal of an inbox file | The removed file | The FilingCabinet copy, or a new download; remove a file only after filing is confirmed |
| Owner-only verbs | Everything; the agent never runs them | The snapshot taken by `pf backup` beforehand, with `pf restore` |

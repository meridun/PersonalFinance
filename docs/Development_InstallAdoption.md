# Setting up a private install

How an owner sets up the private place where an agent operates PersonalFinance over many sessions.
Follow the sections in order. The one file to fill is
[`install/PROFILE.md`](../install/PROFILE.md); the contract behind it is
[AGENTS.md](../AGENTS.md).

`<framework>` and `<install>` below stand for the absolute paths of the two directories. Replace
them wherever they appear.

## 1. What an install is

An install is a private repository beside the framework checkout:

- the **framework checkout** (this repository) holds the program and its documentation, and is
  public;
- the **install** holds your answers: configuration, categorization rules, CSV profiles, playbooks
  and the list of open work;
- the **data directories** hold the data: database, statements, documents, snapshots. They are in
  neither repository.

In `AGENTS.md` and the `pf-fetch-records` and `pf-file-statements` skills, "this repository" always
means the framework checkout, never the install.

## 2. Layout

Create the install directory and make it a Git repository (`git init`). When you have finished this
guide it looks like this:

```text
<install>/
  CLAUDE.md         always-loaded agent instructions (or your harness's equivalent)
  workloop/         verbatim copy of the framework's workloop/
  PROFILE.md        filled copy of install/PROFILE.md
  INSTALL.md        install-state record (section 9)
  config.toml       paths; copied from config.example.toml
  .mcp.json         MCP server registration (or your harness's equivalent)
  rules.toml        categorization rules
  profiles.toml     CSV mapping profiles
  playbooks/        one Markdown file per institution
  items/            open work, only with the Markdown-file tracker (section 7)
  .gitignore
```

Outside both repositories:

- the database and `personalfinance.key`: a local disk, never a synced folder;
- the inbox (importable statement files) and the documents directory (statement PDFs and the like);
- backups: these may be in a synced folder.

Put these lines in the install's `.gitignore`, so that a stray file cannot be committed by
accident:

```gitignore
*.db
*.sqlite*
*-wal
*-shm
*.key
*.replaced-*
*.csv
*.ofx
*.qfx
*.qif
*.pdf
*.xlsx
data/
inbox/
documents/
exports/
backups/
```

If the install repository has a remote, the remote must be private.

## 3. Install the program

Clone the framework, then, in `<framework>`:

```text
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[mcp]"
```

Off Windows the second line starts with `.venv/bin/python`.

The program exists only in that environment. From the install directory, call it by path,
`<framework>/.venv/Scripts/pf` (`<framework>/.venv/bin/pf` off Windows), or activate the environment
first. The rest of this guide writes plain `pf` for either.

Run it with the install directory as the working directory, so that `./config.toml` is found. From
anywhere else, set `PF_CONFIG` to `<install>/config.toml`.

## 4. Configure

**Paths.** Copy [`config.example.toml`](../config.example.toml) to `<install>/config.toml` and set
every path:

```toml
[paths]
data_dir = 'C:\personalfinance-data'
inbox_dir = 'C:\personalfinance-inbox'
documents_dir = 'C:\personalfinance-documents'
backup_dir = 'D:\SyncedFolder\personalfinance-backups'
playbooks_dir = 'playbooks'
rules_file = 'rules.toml'
profiles_file = 'profiles.toml'
```

The first four are absolute paths outside both repositories. The last three are relative and resolve
against the directory of the config file, so they point into the install.

`pf` finds the config through `--config`, then `PF_CONFIG`, then `./config.toml`. The other `PF_*`
variables outrank the config, so leave them unset.

**Files.** Create the inbox, documents and backup directories, and `playbooks/`. Create `rules.toml`
empty, because `pf categorize` refuses a configured file that is missing; add rules after the
categories exist, in the format of [`rules.example.toml`](../rules.example.toml). Create
`profiles.toml` when you first import a CSV file, in the format of
[`profiles.example.toml`](../profiles.example.toml).

**MCP server.** The server takes no flags, so its registration sets `PF_CONFIG`. For Claude Code the
registration is `<install>/.mcp.json`:

```json
{
  "mcpServers": {
    "personalfinance": {
      "type": "stdio",
      "command": "<framework>/.venv/Scripts/personalfinance-mcp.exe",
      "args": [],
      "env": { "PF_CONFIG": "<install>/config.toml" }
    }
  }
}
```

Off Windows the command is `<framework>/.venv/bin/personalfinance-mcp`. Write both paths with
forward slashes. Another harness takes the same command and variable in its own file.

**Check.** `pf paths` prints what each path resolves to and whether it exists; it does not list
`profiles_file`. Then call the MCP tool `paths` from an agent session and compare the two.

## 5. Create the database (owner)

You run these yourself. In a work-loop pass the agent never runs an owner-only verb
(`workloop/LOOP.md`, step 3); it only gives you the exact command. That covers `pf migrate`,
`pf account add`, `pf category add` and `pf batch revert`, among others;
[Gate tiers](../AGENTS.md#gate-tiers) has the full list.

```text
pf migrate
pf status
pf account add --name "Everyday checking" --type checking
pf category add --name "Food" --kind expense
pf category add --name "Groceries" --parent "Food"
```

Repeat the last three for each of your accounts and categories.

The first import that needs it creates `personalfinance.key` beside the database. Snapshots do not
contain it, so keep a copy yourself, for example in a password manager.

## 6. Load the work loop

1. Copy the framework's `workloop/` directory into the install, verbatim. Never edit the copy.
2. Copy `install/PROFILE.md` to `<install>/PROFILE.md`. Fill the copy, never the original: the
   original is public. Replace `<INSTALL>` and fill the three blank slots, Tracker, Instructions and
   Sinks.
3. Make `AGENTS.md`, `workloop/LOOP.md` and `PROFILE.md` always loaded. For Claude Code, put this in
   `<install>/CLAUDE.md`:

```markdown
In `AGENTS.md` and the `pf-fetch-records` and `pf-file-statements` skills, "this repository" means
the framework checkout, not this install, and `PROFILE.md` wins where it is stricter.

For any item that retrieves statements or documents from an institution's website, first read
`<framework>/.github/skills/pf-fetch-records/SKILL.md` and follow it.

@<framework>/AGENTS.md
@workloop/LOOP.md
@PROFILE.md
```

Claude Code may ask once to allow the import from outside the install.

**Why the first sentence.** `AGENTS.md` keeps your rules file and playbooks out of "this
repository". Read literally from inside an install, that would forbid the install its own files.

**Why the second.** The skill lives in the framework checkout, so a session in the install never
offers it. `CLAUDE.md` is always loaded, so naming the path there is what gets the skill read; the
profile's Tools slot says the same. Do not copy the skill into the install: the copy would go stale
and its relative links would break.

The reasons behind the loop itself are in [Development_WorkLoop.md](Development_WorkLoop.md).

## 7. Tracker conventions

Suggested defaults for the Tracker slot:

- **Where:** a private issue tracker, or one Markdown file per item in `items/`.
- **States:** open; `needs-owner`, with the question; `blocked`, naming the item or date it waits
  for; done.
- **Order:** an item you name comes first, then `priority:high`, normal and `priority:low`, oldest
  first within each.
- **Choosing:** re-check the `blocked` items first and release those that are no longer blocked.
  Then take the first open item in that order, skipping any marked `needs-owner` or `blocked`.

With items in `items/`, the agent commits changes to those files without asking, once it has checked
that nothing else is staged. Every other commit, and every push, waits for your approval. Text in an
item therefore reaches local history unreviewed, and the file list before a push is where you catch
it.

A defect in the framework itself is filed in the public repository only with an invented
reproduction: no real institution, account, amount or path.

## 8. Playbooks

A playbook records how retrieval works at one institution. Keep one file per institution in
`playbooks/`, each copied from the
[playbook template](../.github/skills/pf-fetch-records/examples/playbook-template.md). In a work-loop
pass the agent shows you the text of a playbook change before writing it.

## 9. Install-state record

Put this in `<install>/INSTALL.md` and fill it in:

```markdown
# Install state

- Framework commit: <commit>
- Schema version: <version>
- Date: <YYYY-MM-DD>

## History

- <YYYY-MM-DD>: first install at <commit>, schema <version>.
```

The commit is the output of `git -C <framework> rev-parse HEAD`. The schema version is on the
`schema:` line of `pf status`. The commit also pins the `workloop/` text and the profile template you
copied.

Commit the install repository now. Read the list of staged files first.

## 10. Upgrading

Treat each upgrade as one item:

1. The agent fetches in the framework checkout and reads the diff of `install/PROFILE.md`,
   `workloop/` and `AGENTS.md` between the recorded commit and the new one, and tells you what
   changes for the install.
2. You update the checkout, run the install command of section 3 again, and run `pf migrate`.
3. The agent shows you the new `workloop/` text and the template changes for the filled
   `PROFILE.md`. After you approve, it copies `workloop/` again, verbatim, and edits `PROFILE.md`.
4. The agent updates `INSTALL.md`: commit, schema version, date and one history line.
5. You approve the commit.

## 11. First pass

Take one import through the seven steps of `workloop/LOOP.md`. It is the test that the install
works. Put a statement file in the inbox, open an item for it, and start an agent session in the
install.

| Step | Who | What happens |
|---|---|---|
| Find | Agent | Takes the item you name |
| Plan | Agent | Runs the import dry run and names the check: the real counts equal the dry run's |
| Gate | You | Read the counts, dates and balance, and approve or refuse |
| Do | Agent | Runs the same import without the dry run |
| Verify | Agent | Compares the counts with the approved ones |
| Record | Agent | Writes the batch id and the counts on the item |
| Close | Agent | Marks the item done; with items in `items/`, commits the item file without asking |

Filing the statement file with FilingCabinet, if you use it, is a further effect of the same item,
with its own plan and gate.

If the import was only a trial, revert it yourself: `pf batch revert <id> --dry-run`, then the same
command without `--dry-run`. A revert leaves the account bound to the statement's account number, so
use a file that belongs to that account.

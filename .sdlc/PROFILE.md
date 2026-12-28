# SDLC profile: PersonalFinance

**This repository's filled profile** — its instance layer, kept outside the copied `sdlc/` tree.
Per the resolution rule in `sdlc/README.md`, the profile is `.sdlc/PROFILE.md` when that file
exists, otherwise `sdlc/PROFILE.md`; here it exists, so `sdlc/PROFILE.md` is only the blank
template. Every `<KEY>` a prompt in `sdlc/` names resolves to a row of § Keys; the binding
chosen here says how every abstract operation is performed; the variation points and deviations
make drift audits against `docs/Development_SdlcComposability.md` mechanical.
Worked examples: `docs/Development_SdlcProfileExample.md` in the framework repo.

Spec version: `<SPEC_VERSION>` — the framework pin this profile was written against.

## Keys

Required:

| Key | Value | Meaning |
|---|---|---|
| `BINDING` | `gh-issue` | which `bindings/<name>/BINDING.md` is bound (`gh-issue` here; `ado-feature` · `ado-pbi` live upstream in model-repo and are not carried) |
| `SDLC_CLI` | `node <REPO_PATH>/sdlc/bindings/gh-issue/sdlc.mjs` | the binding's deterministic core invocation, or `none` (`sdlc …` in any prompt means this). Pinned to the main checkout (`<REPO_PATH>`) so a worker inside an issue worktree never runs its branch's unmerged copy of the CLI. `<REPO_PATH>` is derived, so the dispatcher resolves it to an absolute path once and inlines it in each worker prompt; no tracked file holds a machine-specific path |
| `SPEC_VERSION` | `model-repo 4a19351 (unreleased, 2026-12-20)` | model-repo sha this profile tracks: unreleased `dev`, taken deliberately to dogfood it before a release tag exists; see the pin in `docs/Development_AgenticSDLC.md` |
| `PROJECT` | `PersonalFinance` | project name (every worker's opening line) |
| `REPO_PATH` | the main checkout: the first entry of `git worktree list` (derived, never a literal path) | local working directory the scheduled agent runs in |
| `WORKER_AGENT` | `sdlc-worker` | the isolated worker agent's `subagent_type` name — `.github/agents/sdlc-worker.agent.md` here |
| `DEFAULT_BRANCH` | `dev` | integration branch — PRs target it, branches cut from it |
| `PROD_BRANCH` | `main` | release branch — **off-limits** to all workers |
| `WORKTREE_ROOT` | `../PersonalFinance-wt` | where issue-scoped worktrees live: issue N's worktree is `<WORKTREE_ROOT>/<N>`. With `gh-issue` it must equal `../<repo>-wt`: `sdlc.mjs` derives the root that way and takes no override |
| `BUILD_CMD` | n/a — interpreted Python; the only setup is a virtual environment **inside the working tree**: `python -m venv .venv`, then `.venv/Scripts/python -m pip install -e ".[mcp,dev]"` (`.venv/bin/python` off Windows) for pytest, ruff and the `mcp` extra, the same install CI makes: without `mcp` every test that imports it is skipped, not run. Run `pytest`, `ruff` and `pf` from that `.venv` in every command below. Never install into the main checkout's `.venv` or a global environment from a worktree: an editable install points at one tree, so a shared environment makes a worker test another issue's code | build/compile/launch the software for a real run |
| `TEST_CMD` | `pytest <targeted paths>` for the engine; `node --test test/<file>.test.mjs` for the Node tooling | targeted test run (build stage) |
| `FULL_SUITE_CMD` | `ruff check . && pytest && npm run sync:claude-config:check && npm run check:meta-drift && npm test` — CI's steps minus the network-bound `check:doc-issue-refs` | full test suite (verify stage) |
| `LINT_CMD` | `ruff check .` — rules and line length in `pyproject.toml` (`[tool.ruff]`); clean on `dev`, so no ratchet. Lint only: `ruff format` is not a gate | lint/format/type gate; on a repo with a lint backlog bind the ratchet (`<LINT_RATCHET_CMD>`) |
| `SMOKE_CMD` | isolated from the owner's configured paths: make a scratch directory `<tmp>` outside the repo, create an empty `<tmp>/config.toml`, set `PF_CONFIG` to `<tmp>/config.toml` (it must exist before the first call: a named config that is missing fails every call), and run from `<tmp>` or the issue worktree, never the main checkout. Then `pf --db <tmp>/pf.db --backup-dir <tmp>/backups migrate`, `pf --db <tmp>/pf.db --backup-dir <tmp>/backups account add --name Smoke --type cash`, `pf --db <tmp>/pf.db --backup-dir <tmp>/backups account list`, `pf --db <tmp>/pf.db --backup-dir <tmp>/backups status`. Every `pf` call in a real run carries both `--db <tmp>/pf.db` and `--backup-dir <tmp>/backups` (the flags outrank `PF_DB` / `PF_BACKUP_DIR` and the config), so a migrate snapshot and its retention pruning stay under `<tmp>/backups` | repeatable real-run / e2e / smoke spec (verify stage) |
| `LANG_CONVENTIONS` | Python ≥ 3.11, stdlib-only engine (argparse CLI; `mcp` an optional extra imported lazily), pytest in `tests/`; Node 22 ESM zero-dependency tooling with `node:test`; follow existing patterns; conventional commits; Markdown wrapped at ~100 columns | the lint/format/test bar in one line |
| `INVARIANTS` | (1) **No personal or financial data in the repo** — public, framework-only; databases, statements, exports, backups and `config.toml` live outside the tree; only fabricated fixtures under `tests/fixtures/`. (2) **Money is INTEGER minor units** — never REAL; positive = into the account, negative = out; dates ISO-8601 TEXT (`docs/Architecture.md`). (3) **Migrations are forward-only** — never edit an applied `migrations/NNN_*.sql`; add the next number. (4) **`.claude/skills/` and `.claude/agents/` are generated mirrors** — edit the `.github/` source and run `npm run sync:claude-config`. (5) **Doc tiers hold** — L1 `.github/copilot-instructions.md` ≤100 lines, L2 `SKILL.md` ≤400 lines, the Caveman-mode hook text matches L1 verbatim | project rules that are ACs on **every** change — list them; the key that most repays effort |
| `DECISION_RECORD` | in-issue `decision:` one-liner comment | where decisions are logged (a doc section, a registry file) |
| `DOCS_SINKS` | `README.md`; `docs/` (L3: `Overview.md`, `Architecture.md`, `Architecture_*.md`); `.github/skills/*/SKILL.md` (L2) via the `pf-agent-skill` rules; `.github/copilot-instructions.md` (L1) | documentation targets ship fans out to |

Optional — an unbound key means the lane step it gates is **skipped, not improvised** (for the
three cap keys, that cap is not applied; `dispatch.md` per-lane step 5 holds what each does):

| Key | Value | Meaning |
|---|---|---|
| `DESIGN_ARTIFACTS` | | design UX track: the project's conventions for storyboards/mockups — what they are, where they live, how they're authored; unbound → spec track only |
| `KNOWN_ENV_LIMITS` | Windows 11 / PowerShell host. A change confined to prompt or doc text cannot be real-run: walk every acceptance criterion against the changed text and execute every command it gives in a throwaway directory outside the checkout; report `real run: not applicable (prompt-only change) — scenario walk + command execution substituted`. Engine changes are **not** covered: run `SMOKE_CMD`. The throwaway-directory walk and every engine real run carry the `SMOKE_CMD` isolation: `PF_CONFIG` set to an empty scratch `<tmp>/config.toml`, `--db <tmp>/pf.db --backup-dir <tmp>/backups` on every `pf` call, and the run made from the scratch directory or the issue worktree, never the main checkout | verify: a gate that can't run here, its accepted substitute, and the report wording |
| `LINT_RATCHET_CMD` | | build, verify: the lint ratchet's invocation, read only where `LINT_CMD` is bound to the ratchet; leave unbound otherwise. Pass `--baseline` pointing at the instance layer (e.g. `--baseline .sdlc/lint-baseline.json`), so a re-sync of `sdlc/` cannot overwrite the baseline |
| `DEP_AUDIT_CMD` | | dependency-vulnerability scanner (intake's per-pass sweep; audit's lockfile-diff check) |
| `MIGRATIONS_DIR` | `migrations` (numbered forward-only `.sql`, tracked in `schema_migrations`) | schema-migrations directory (verify migration checks; audit diff-shape check) |
| `MIGRATE_DOWN_CMD` / `MIGRATE_UP_CMD` | down unbound (forward-only by design; the roll-back check is skipped); up `pf --db <tmp>/pf.db --backup-dir <tmp>/backups migrate`, under the `SMOKE_CMD` isolation (scratch `PF_CONFIG`, run from `<tmp>` or the issue worktree, never the main checkout) | with `MIGRATIONS_DIR`: roll the newest migration back / forward on a disposable DB |
| `SCHEMA_DUMP` | | with `MIGRATIONS_DIR`: the committed schema dump the migration tool regenerates |
| `DOCS_ROOT` | `docs/` | docs-tiers skill: root of the L3 documentation tree |
| `DOC_DOMAINS` | `Architecture_*`, `Development_*` (plus the hubs `Overview.md`, `Architecture.md`, `Documentation.md`) | docs-tiers skill: thematic domain prefixes |
| `SDLC_DOCS` | `docs` | directory or URL prefix holding the framework's reference docs (`Development_Sdlc*.md`, `Development_AgenticSDLC.md`), joined as `<SDLC_DOCS>/<file>`. Bind without a trailing slash; the pointers add the `/`. A fork binds its local copy or upstream's URL. Unbound → the doc pointers in the core and bindings are skipped |
| `DOCS_SKILL` | `pf-doc-tiers` | name of the installed docs-tiers skill whose naming/sizing/placement rules ship applies inline in its docs fan-out (per that skill's `SKILL.md`). Unbound → that clause is skipped |
| `LESSONS_DIR` | `docs/lessons` | the lessons store: one file per issue, `<LESSONS_DIR>/<issue#>.md`, with the fields **Issue, Paths, Failure class, Lesson** (full format in `lanes/ship.md`). Bind without a trailing slash; the pointers add the `/`. Ship writes an entry when the item bounced or parked on its way through; design reads the entries whose Paths overlap its touched paths. Unbound → both steps are skipped |
| `PASS_TOKEN_CAP` | `300000` | dispatch: one worker pass's token ceiling, judged as it ends. Raised from 250000 on 2026-12-07: measured build passes used 195k, 244k and 263k tokens of legitimate work, so 250000 parked large builds |
| `PASS_DURATION_CAP_MIN` | `45` | dispatch: minutes one worker pass may run before it is stopped |
| `CYCLE_TOKEN_CAP` | `750000` | dispatch: token total after which a cycle spawns no worker |
| `TOKEN_TOOL` | `vtk`, transparent-wrapper mode — never prefix it (see `docs/Development_TokenTools.md`); commands run unwrapped where it is absent | shell-output compactor and its mode (explicit-prefix / transparent-wrapper — see `.github/agents/sdlc-worker.agent.md`) |
| `VERIFY_STANCE` | the `verifier` role's adversarial stance, checklist in `.github/agents/verifier.agent.md` (this repo ships the role agents, `docs/Development_ModelRouting.md`) | verify: an extra review stance or checklist the lane applies **inline** — never spawned, never delegated. Unbound → that clause is skipped |
| `AUDIT_STANCE` | the `security-executor` role's checklist in `.github/agents/security-executor.agent.md` | audit: an extra review stance or checklist the lane applies **inline**, adversarially — never spawned, never delegated. Unbound → that clause is skipped |
| `TELEMETRY_ENV` | | dispatch: where the dispatcher's launch environment enables Claude Code telemetry, and the static resource tag it sets (variable list in `docs/Development_SdlcAdoption.md`); never the secret itself. Unbound → no telemetry, and the digest says `telemetry: off`. Prompt, response and tool content stay redacted; never bind a content-logging variable |
| `GARDEN_FINDINGS` | `.sdlc/garden-findings.json` | dispatch Step 0c: path, relative to `<REPO_PATH>`, of a drift detector's findings file (a JSON array of `{"title", "body", "duplicate_of"?}`, the `discover` schema). Bound → the binding's `garden` op files each new finding as a `stage:intake` issue on `sdlc:hold`, at most 3 open at once; a human removes the hold to release each one. Unbound → Step 0c is skipped and the digest says `garden: off`. A detector must never write a security-sensitive finding there. Bound here: the `sdlc:garden` label is created; no detector writes the file yet, so Step 0c runs and files nothing |

## Variation points (`docs/Development_SdlcComposability.md`)

- **Spine:** `intake → design → queued → build → verify → audit → ship` with the collapsed tail.
- **VP1 tracker:** exactly as `bindings/gh-issue/BINDING.md`; labels per its `labels.md`
  (created on the GitHub repo).
- **VP2 topology:** single repo.
- **VP3 modules:** design UX track **off** (`DESIGN_ARTIFACTS` unbound — spec track only); PSI
  lane **off**; lessons loop **on** (`LESSONS_DIR` bound; the directory is created by the first
  entry); gardening generator **on** (`GARDEN_FINDINGS` bound, `sdlc:garden` label created); no detector
  writes the findings file yet, so Step 0c runs and files nothing until one does.
- **VP4 dispatcher:** trigger is an **hourly scheduled task**, a thin pointer to `dispatch.md`
  registered on the machine that runs it (not stored in this repo), one cycle per run; focused
  runs (`focus.md`, one issue at a time) under `attended.md` stay available on request. Worker
  discoveries arrive on `sdlc:hold` and an untrusted author's issue stays parked until a human
  runs `sdlc vouch`; the human gates are unchanged (plan approval at `stage:queued`, the merge,
  every PARK). Machine lock `.git/sdlc-maint.lock`; issue-scoped worktrees at
  `<WORKTREE_ROOT>/<issue#>`; lane tiers per `dispatch.md`'s table; shared dependency install not
  applicable (the Node side is zero-dependency, so the `node-modules` step is a no-op; each
  worktree needs its own `.venv` with `pip install -e ".[mcp,dev]"`, per `BUILD_CMD`; `.venv/` is
  git-ignored, so the worktree sweep still sees a clean tree). Expected main-checkout state:
  clean, on `<DEFAULT_BRANCH>`; any uncommitted change there is unexpected and belongs in the
  digest.
- **VP5 quality bars:** the commands above; lint gate is `ruff check .`, run in CI;
  `KNOWN_ENV_LIMITS` declares the prompt-only substitute for the real run.
- **Deterministic core:** `<SDLC_CLI>` owns every operation `BINDING.md` marks **CLI**.

## Known deviations from spec

List each with why. Undeclared divergence is drift; declared divergence is legitimate.

- `bindings/ado-feature`, `bindings/ado-pbi` and `docs/Development_SdlcProfileExample_Ado*.md`
  are not carried. As in pemr, the links to them in `docs/Development_SdlcAdoption.md`,
  `docs/Development_SdlcComposability.md` and `sdlc/bindings/README.md` point at
  `meridun/model-repo` at `4a19351` and are marked model-repo only. Why: no Azure DevOps.
- `sdlc/tools/` lint ratchet (and `test/check-lint-baseline.test.mjs`) is not carried;
  `LINT_RATCHET_CMD` unbound. The core file `sdlc/README.md` keeps its link to
  `tools/check-lint-baseline.mjs`, which is dead here (core left verbatim, as pemr does). Why:
  ESLint-only tooling on a Python repo.
- model-repo's `CHANGELOG.md`, `docs/Decisions.md` and `docs/lessons/` entries are not carried
  (they record model-repo's own history); upstream-verbatim docs that cite `CHANGELOG.md` mean
  model-repo's copy. Why: this repo's decisions live in-issue (`DECISION_RECORD`).

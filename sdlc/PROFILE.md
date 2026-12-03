# SDLC profile: model-repo

**The one file adoption fills.** Every `<KEY>` a prompt in this tree names resolves to a row of
§ Keys; the binding chosen here says how every abstract operation is performed; the variation
points and deviations make drift audits against `docs/Development_SdlcComposability.md` mechanical.
Worked examples: `docs/Development_SdlcProfileExample.md` in the framework repo.

Spec version: `<SPEC_VERSION>` — the framework tag this profile was written against.

## Keys

Required:

| Key | Value | Meaning |
|---|---|---|
| `BINDING` | `gh-issue` | which `bindings/<name>/BINDING.md` is bound (`gh-issue` here; `ado-feature` · `ado-pbi` also carried) |
| `SDLC_CLI` | `node C:/Claude/model-repo/sdlc/bindings/gh-issue/sdlc.mjs` | the binding's deterministic core invocation, or `none` (`sdlc …` in any prompt means this). Pinned to the main checkout by absolute path so a worker inside an issue worktree never runs its branch's unmerged copy of the CLI; machine-specific — rebind per machine and on adoption |
| `SPEC_VERSION` | `model-repo v0.1.0` | this repo is the canonical spec; its own release tag. Downstream profiles record the model-repo release they track as `model-repo vX.Y.Z` (see `docs/Development_SdlcAdoption.md` §10) |
| `PROJECT` | `model-repo` | project name (every worker's opening line) |
| `REPO_PATH` | `C:/Claude/model-repo` (machine-specific, like `SDLC_CLI`) | local working directory the scheduled agent runs in |
| `WORKER_AGENT` | `sdlc-worker` | the isolated worker agent's `subagent_type` name — `.github/agents/sdlc-worker.agent.md` here; rename project-scoped (e.g. `acme-sdlc-worker`) on adoption |
| `DEFAULT_BRANCH` | `dev` | integration branch — PRs target it, branches cut from it |
| `PROD_BRANCH` | `main` | release branch — **off-limits** to all workers |
| `WORKTREE_ROOT` | `../model-repo-wt` (i.e. `C:/Claude/model-repo-wt`) | where issue-scoped worktrees live: issue N's worktree is `<WORKTREE_ROOT>/<N>` (e.g. `../acme-wt`). With `gh-issue` it must equal `../<repo>-wt`, `<repo>` being the main checkout's directory name: `sdlc.mjs` derives the root that way and takes no override |
| `BUILD_CMD` | `none` — plain Node ESM, zero dependencies, nothing to compile or launch (see `KNOWN_ENV_LIMITS`) | build/compile/launch the software for a real run |
| `TEST_CMD` | `node --test test/<file>.test.mjs` (the suite file covering what changed; whole suite is under a second) | targeted test run (build stage) |
| `FULL_SUITE_CMD` | `npm run sync:claude-config:check && npm run check:meta-drift && npm run check:doc-issue-refs && npm test` — the four steps CI runs | full test suite (verify stage) |
| `LINT_CMD` | `npm run sync:claude-config:check && npm run check:meta-drift` — the repo has no linter; these two static gates are the lint bar (the ratchet tool is shipped for adopters, not bound here) | lint/format/type gate; on a repo with a lint backlog bind the ratchet (`<LINT_RATCHET_CMD>`) |
| `SMOKE_CMD` | `node sdlc/bindings/gh-issue/sdlc.mjs --help && node sdlc/bindings/gh-issue/sdlc.mjs lanes`, run **from the issue worktree** with the relative path — deliberately the branch's copy of the CLI (the thing under test), unlike the pinned `SDLC_CLI`; both are read-only | repeatable real-run / e2e / smoke spec (verify stage) |
| `LANG_CONVENTIONS` | Node 22 ESM (`.mjs`), no dependencies, `node:test` + `node:assert` in `test/*.test.mjs`, conventional commits, Markdown wrapped at ~100 columns | the lint/format/test bar in one line |
| `INVARIANTS` | (1) **Zero runtime dependencies** — no `dependencies`, no install step; CI runs without `npm install`. (2) **`.claude/skills/` and `.claude/agents/` are generated mirrors** — edit the `.github/` source and run `npm run sync:claude-config`; never hand-edit the mirror. (3) **Core stays substrate- and project-neutral** — `sdlc/README.md`, `sdlc/lanes/*.md`, `sdlc/dispatch.md`, `sdlc/focus.md` name abstract operations and `<KEY>`s; a tracker command appears only as a binding-labelled example (`gh-issue: …`), and no project-specific value appears at all, because adopters copy these files verbatim. (4) **CLI discipline** — each command's core is a pure exported function with the `gh`/`git` executors injected and unit-tested; it throws `SdlcError` rather than guessing; every stage transition is validated against `STAGE_GRAPH`; free text never reaches a shell string (fixed argv only). (5) **Doc tiers hold** — L1 `.github/copilot-instructions.md` ≤100 lines, L2 `SKILL.md` ≤400 lines, the Caveman-mode hook text matches L1 verbatim. (6) **Downstream impact is stated** — this repo is the upstream spec, so a change a fork must act on (prompt behavior, binding contract, CLI commands, profile keys) says so in the PR body | project rules that are ACs on **every** change — list them; the key that most repays effort |
| `DECISION_RECORD` | `docs/Decisions.md` — one line per decision linking the issue that holds the debate; the file does not exist yet, intake creates it with the first decision | where decisions are logged (a doc section, a registry file) |
| `DOCS_SINKS` | `README.md`; `docs/Development_AgenticSDLC.md` and `sdlc/README.md` for pipeline behavior; `docs/Development_SdlcAdoption.md` for anything an adopter must do; the other `docs/Development_*.md` by topic; `.github/skills/*/SKILL.md` via the `proj-agent-skill` rules | documentation targets ship fans out to |

Optional — an unbound key means the lane step it gates is **skipped, not improvised** (for the
three cap keys, that cap is not applied; `dispatch.md` per-lane step 5 holds what each does):

| Key | Value | Meaning |
|---|---|---|
| `DESIGN_ARTIFACTS` | | design UX track: the project's conventions for storyboards/mockups — what they are, where they live, how they're authored; unbound → spec track only |
| `KNOWN_ENV_LIMITS` | There is no launchable product. A change confined to prompt or doc text (`sdlc/**/*.md`, `docs/`, `.github/` instructions, skills, agents) cannot be real-run. Accepted substitute: walk every acceptance criterion against the changed text as a literal-minded worker would, end to end across each lane the change touches, and execute every shell or git command the text gives in a throwaway repo outside the checkout. Report wording: `real run: not applicable (prompt-only change) — scenario walk + command execution substituted`. A change to `sdlc.mjs` or `sdlc/tools/` is **not** covered by this limit: run `SMOKE_CMD` | verify: a gate that can't run here, its accepted substitute, and the report wording |
| `LINT_RATCHET_CMD` | `node sdlc/tools/check-lint-baseline.mjs` — shipped for adopters and **not enforced here**: `LINT_CMD` is not bound to the ratchet in this repo | build, verify: the lint ratchet's invocation, read only where `LINT_CMD` is bound to the ratchet; leave unbound otherwise |
| `DEP_AUDIT_CMD` | | dependency-vulnerability scanner (intake's per-pass sweep; audit's lockfile-diff check) |
| `MIGRATIONS_DIR` | | schema-migrations directory (verify migration checks; audit diff-shape check) |
| `MIGRATE_DOWN_CMD` / `MIGRATE_UP_CMD` | | with `MIGRATIONS_DIR`: roll the newest migration back / forward on a disposable DB |
| `SCHEMA_DUMP` | | with `MIGRATIONS_DIR`: the committed schema dump the migration tool regenerates |
| `DOCS_ROOT` | `docs/` | docs-tiers skill: root of the L3 documentation tree |
| `DOC_DOMAINS` | `Development_*` (plus the hubs `Overview.md`, `Architecture.md`, `Documentation.md`) | docs-tiers skill: thematic domain prefixes |
| `SDLC_DOCS` | `docs` | directory or URL prefix holding the framework's reference docs (`Development_Sdlc*.md`, `Development_AgenticSDLC.md`), joined as `<SDLC_DOCS>/<file>`. Bind without a trailing slash; the pointers add the `/`. A fork binds its local copy or upstream's URL. Unbound → the doc pointers in the core and bindings are skipped |
| `DOCS_SKILL` | `proj-doc-tiers` | name of the installed docs-tiers skill whose naming/sizing/placement rules ship applies inline in its docs fan-out (per that skill's `SKILL.md`). Unbound → that clause is skipped |
| `LESSONS_DIR` | `docs/lessons` | the lessons store: one file per issue, `<LESSONS_DIR>/<issue#>.md`, with the fields **Issue, Paths, Failure class, Lesson** (full format in `lanes/ship.md`). Bind without a trailing slash; the pointers add the `/`. Ship writes an entry when the item bounced or parked on its way through; design reads the entries whose Paths overlap its touched paths. Unbound → both steps are skipped |
| `PASS_TOKEN_CAP` | `150000` | dispatch: one worker pass's token ceiling, judged as it ends |
| `PASS_DURATION_CAP_MIN` | `45` | dispatch: minutes one worker pass may run before it is stopped |
| `CYCLE_TOKEN_CAP` | `500000` | dispatch: token total after which a cycle spawns no worker |
| `TOKEN_TOOL` | `vtk`, transparent-wrapper mode — never prefix it (see `docs/Development_TokenTools.md`); commands run unwrapped where it is absent | shell-output compactor and its mode (explicit-prefix / transparent-wrapper — see `.github/agents/sdlc-worker.agent.md`) |

## Variation points (`docs/Development_SdlcComposability.md`)

- **Spine:** `intake → design → queued → build → verify → audit → ship` with the collapsed tail.
- **VP1 tracker:** exactly as `bindings/gh-issue/BINDING.md`; labels per its `labels.md`.
- **VP2 topology:** single repo.
- **VP3 modules:** design UX track **off** (`DESIGN_ARTIFACTS` unbound — spec track only); PSI
  lane **off**; lessons loop **on** (`LESSONS_DIR` bound).
- **VP4 dispatcher:** trigger is **manual, focused runs only** (`focus.md`, one issue at a time) —
  no scheduled task is registered for this repo. The trusted-author gate it waited on now exists
  (the binding's author-trust rule and `sdlc:vouched`); registering one stays the owner's call, made
  with the binding's residual trust risks in view (the repo is public). Machine lock
  `.git/sdlc-maint.lock`; issue-scoped worktrees at `<WORKTREE_ROOT>/<issue#>`; lane tiers per
  `dispatch.md`'s table; shared dependency install not applicable (zero dependencies — the
  `node-modules` step is a no-op).
- **VP5 quality bars:** the commands above; no linter, so the lint gate is the two static
  checks; `KNOWN_ENV_LIMITS` declares the prompt-only substitute for the real run.
- **Deterministic core:** `<SDLC_CLI>` owns every operation `BINDING.md` marks **CLI**.
- **Self-hosting:** this repo is the canonical spec, so the pipeline edits its own prompts and
  CLI. `SDLC_CLI` is pinned to the main checkout by absolute path so a worker never executes its
  branch's unmerged CLI. Issues that change the dispatcher, claim, emit or eligibility machinery
  are built by hand and carry `sdlc:hold`.

## Known deviations from spec

List each with why. Undeclared divergence is drift; declared divergence is legitimate.

- `lanes/verify.md` and `lanes/audit.md` each carry one added paragraph telling the worker to apply
  the `verifier` / `security-executor` role stance inline (never spawn it). Why: this repo ships
  those role agents (`docs/Development_ModelRouting.md`); the stance is the lane's quality bar.

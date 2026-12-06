#!/usr/bin/env node
/**
 * `sdlc` — reference implementation of the deterministic one-shots for the
 * agentic SDLC pipeline's issue state-machine ritual. Adopters COPY this file
 * into their repo and adapt the constants below; it is not a library you
 * depend on. The dbmate analog for the pipeline: the stage graph *is* a
 * schema, so transitions are validated against it and the hand-typed
 * `stage:verfy` label-typo class is killed by construction.
 *
 * Only deterministic label/branch math lives here. Report and comment *bodies*
 * stay judgment (the agent writes them); `sdlc comment` is a thin plumbing
 * wrapper that posts a body the agent already authored to a file.
 *
 * Commands (worker-side):
 *   sdlc claim   <issue> [<run-id> <lane>]  add sdlc:wip (+ claim comment), print branch + status
 *   sdlc claim   --next <lane> <run-id>     CLI picks the next eligible issue for the lane + claims it
 *   sdlc emit    <issue> <run-id> <outcome>  post the machine-parseable outcome comment
 *                                     (`sdlc:emit <run-id> <OUTCOME>`) + do the label math in one
 *                                     shot — the completion signal `claim --verify` keys off
 *   sdlc advance <issue> <to-stage>   validate transition, swap stage label, drop sdlc:wip
 *   sdlc context <issue>              branch + status + issue labels/state + open PRs for branch
 *   sdlc thread  <issue>              issue text + comments, each with its author's trust;
 *                                     text by untrusted authors withheld (#17)
 *   sdlc worktree <issue> [<branch>]  add the issue's git worktree at ../<repo>-wt/<issue>
 *                                     (junctions its node_modules to the main checkout's install)
 *   sdlc comment <issue> <file>       post a body-file comment (plumbing only)
 *   sdlc dup-check "<keywords>"       rank open-issue dup candidates (exit 2 if any); judgment stays with the caller
 *
 * Commands (dispatcher-side; each a pure function of gh/git/fs state):
 *   sdlc gate     [--reap]            per-issue wip-lock ages from timeline events → LIVE/REAP/CLEAR;
 *                                     --reap re-verifies each stale lock against live data before writing
 *                                     (LIVE/REAP lines end `owner <run-id>` or `owner unknown`)
 *   sdlc release  <issue> <run-id>    drop sdlc:wip only if <run-id> owns the live trusted
 *                                     claim, at any age; refuses on any doubt (#62)
 *   sdlc mint                         coin + print this cycle's run-id (`run-id: <id>` line)
 *   sdlc maint-lock    <run-id>       acquire the per-machine maintenance lock (.git/sdlc-maint.lock);
 *                                     exit 1 = held: skip Step 0a, never abort the cycle
 *   sdlc maint-release <run-id>       release the maintenance lock (idempotent)
 *   sdlc lanes [--issue <N>]          per-lane depth + eligibility + the ≠1 stage-label check;
 *                                     an issue with an OPEN native blocker is never eligible;
 *                                     --issue filters eligible/blocked to one issue + prints a `focus #N:` verdict
 *   sdlc stage-repair <issue>         Step 0b: add stage:intake to a zero-stage issue,
 *                                     verify-before-write; refuses an untrusted unvouched
 *                                     issue or one on sdlc:hold or sdlc:shipped
 *   sdlc heal     [<lane>] [<issue>]  post-worker self-heal: did the worker clear its lock? (lane-only = auto-discover)
 *                                     (each STALLED line ends `owner <run-id>` or `owner unknown`)
 *   sdlc git-maint [--apply]          fetch --prune (always), ff default branch, prune ancestry/squash-merged
 *                                     branches, PR state (dry run unless --apply)
 *   sdlc node-modules [--apply]       sync the main checkout's shared node_modules to package-lock.json
 *                                     (drift-gated by a lockfile hash stamp; never inside a worktree, never npm ci)
 *   sdlc worktree-sweep [--apply]     remove clean issue-scoped worktrees whose branch is gone/PR-merged or issue closed (never a live sdlc:wip claim)
 *   sdlc conflict-scan [--apply]      comment + bounce-to-build issues whose open PR conflicts with the default branch
 *   sdlc deps     [--apply]           readiness labels (blocked/ready) DERIVED from native dependency edges, + lint;
 *                                     `--migrate` proposes edges from prose `Depends on #n` lines (dry run unless --apply)
 *   sdlc sweep    [--state <file>]    read-only close-sweep work-list for intake step 0:
 *                                     closed issues → open issues they were blocking (native edges); `sweep: clear`
 *                                     if none; writes nothing — `sweep --ack` (run after processing) marks closes swept
 *   sdlc cycle-prep [--apply] [--issue <N>]  the whole pre-dispatch sequence (mint→maint-lock→lanes→gate --reap→deps-migrate→deps→
 *                                     sweep→git-maint→node-modules→worktree-sweep→conflict-scan→maint-release) in one
 *                                     delimited, machine-readable report; --issue focuses the cycle: only the
 *                                     lanes section's eligibility is filtered to <N>, every other section stays global
 *   sdlc digest   [--state <file>]    queue depths, parked/hold lists, arrivals-diff vs last cycle
 *
 * The stage graph (forward pipeline edges + the documented bounces):
 *   intake → design → queued → build → verify → audit → ship
 * with `sdlc:wip` as the machine lock and `sdlc:needs-human` / `sdlc:hold` as
 * parks (see sdlc/README.md).
 *
 * Blocking is a fourth ineligibility axis and its source of truth is GitHub's
 * NATIVE issue dependencies (blocked-by / blocking edges), read via GraphQL —
 * never the `blocked`/`ready` labels (derived, written by `sdlc deps --apply`)
 * and never prose in a body (#27).
 *
 * Author trust is a fifth (#17): an issue is eligible, claimable and
 * enrollable only when its author's `authorAssociation` is OWNER, MEMBER or
 * COLLABORATOR, or it carries `sdlc:vouched`. Comments by untrusted authors are
 * ignored by every marker parser and withheld by `sdlc thread`. Unknown trust
 * is untrusted.
 *
 * Usage:
 *   node sdlc/bindings/gh-issue/sdlc.mjs <command> [args...]
 */

import { execFileSync } from 'child_process';
import { createHash, randomBytes } from 'crypto';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

// --- Adapt to your repo -------------------------------------------------------
// These are the only project-specific knobs. `<DEFAULT_BRANCH>` is the
// integration branch PRs target; `<PROD_BRANCH>` is the release branch no
// worker ever touches. Issue worktrees live at `<WORKTREE_ROOT>/<issue#>`, the
// rule your prompts use. This CLI takes no config for the root: it derives it
// from the MAIN checkout as the sibling directory `<repo>-wt`, so the profile's
// `WORKTREE_ROOT` must equal `../<repo>-wt`. `worktree` creates `<root>/<issue#>`
// and `worktree-sweep` only touches worktrees exactly there (`matchIssueWorktree`).
export const DEFAULT_BRANCH = 'dev'; // adapt to your repo (e.g. 'main')
export const PROD_BRANCH = 'main'; // adapt to your repo (e.g. 'release')
/**
 * `WORKTREE_ROOT` for a main checkout: its sibling `<repo>-wt`, where `<repo>`
 * is the main checkout's directory name. `p` is the path flavour (injectable
 * so the matcher can be tested for both platforms).
 */
export const worktreeRootFor = (mainRoot, p = path) => {
  const main = p.resolve(mainRoot);
  return p.resolve(main, '..', `${p.basename(main)}-wt`);
};
/** An issue's worktree: `<WORKTREE_ROOT>/<issue#>`. */
export const issueWorktreePath = (mainRoot, issue) =>
  path.join(worktreeRootFor(mainRoot), String(issue));

export const WIP_LABEL = 'sdlc:wip';

/**
 * Shipped, awaiting merge (#61): ship's terminal ADVANCE adds it as it drops
 * `stage:ship`, so Step 0b enrolment leaves the stage-less issue alone. A stage
 * label always wins over it; every CLI transition that adds a stage drops it.
 */
export const SHIPPED_LABEL = 'sdlc:shipped';

/**
 * Ordered pipeline stages. Design is a standard phase of the spec; folding it
 * into intake is a *declared adopter deviation* — if you declare it, drop
 * 'design' here and remove its edges from STAGE_GRAPH below.
 */
export const STAGES = ['intake', 'design', 'queued', 'build', 'verify', 'audit', 'ship'];

/**
 * Legal stage transitions: the forward pipeline edge(s) plus the documented
 * bounces from sdlc/lanes/. `ship` is terminal on ADVANCE (the ship worker
 * opens a PR; the merge closes the issue) but may still bounce a late code
 * problem or merge conflict back to build. Any edge not listed here is
 * rejected — that is what fixes the label-typo class of bug.
 */
export const STAGE_GRAPH = {
  // 'design' is the standard forward edge; 'queued' is the shortcut for
  // adopters who declare the fold-design-into-intake deviation; 'verify' is
  // the already-built floor route (an item arrives with its implementation
  // already landed and only needs verification).
  intake: ['design', 'queued', 'verify'],
  design: ['queued', 'intake'],
  // 'build' is the forward edge; 'design' is the human spec-rejection bounce
  // at the throttle gate.
  queued: ['build', 'design'],
  build: ['verify', 'queued', 'design', 'intake'],
  verify: ['audit', 'build'],
  audit: ['ship', 'build'],
  // ship has no *forward* edge (the ship worker opens a PR; the merge closes
  // the issue) — its only edge is the bounce back to build: an open PR that
  // conflicts with the default branch (dispatch step 0a.3), or the ship
  // lane's own bounces (code conflict, code committed after the audited SHA,
  // a red post-merge check — see lanes/ship.md).
  ship: ['build'],
};

/**
 * A user-facing error whose message is printed without a stack trace.
 * `next` is an optional one-line remediation for an agent reader, carried
 * beside the message (never inside it: report commands embed `err.message`
 * in their stdout, so the message text is a contract).
 *
 * `verbatimTail` is optional **trusted, fixed text only** (e.g. the USAGE
 * block), never caller input. It is appended to the message after a newline
 * and printed untagged by `formatRefusal`; everything before it is tagged on
 * every line, so a newline smuggled in through an argument cannot produce an
 * untagged line.
 */
export class SdlcError extends Error {
  constructor(message, { next, verbatimTail } = {}) {
    const tail = typeof verbatimTail === 'string' && verbatimTail ? verbatimTail : null;
    super(tail === null ? message : `${message}\n${tail}`);
    this.next = typeof next === 'string' && next ? next : null;
    this.verbatimTail = tail;
  }
}

/** Fixed greppable token on every refusal line: `grep SDLC-REFUSAL` finds them all. */
export const REFUSAL_TAG = 'SDLC-REFUSAL';

/** Remediation for refusals that carry no specific `next` (usage errors, mostly). */
export const DEFAULT_NEXT =
  'fix the invocation per the message above (`sdlc --help` lists usage) and re-run; never hand-edit labels or comments to work around a refusal.';

/**
 * Render an SdlcError as the top-level handler's stderr lines. Pure. Every
 * line of the message head (the part callers can influence, split on any
 * newline form) is tagged; a trusted `verbatimTail` (e.g. USAGE) follows
 * untagged and verbatim; the last line is the tagged `next:` remediation,
 * with embedded newlines collapsed so it stays one line.
 * @param {SdlcError} err
 * @returns {string[]}
 */
export function formatRefusal(err) {
  const message = String(err?.message ?? '');
  const tail = typeof err?.verbatimTail === 'string' && err.verbatimTail ? err.verbatimTail : null;
  const hasTail = tail !== null && message.endsWith(`\n${tail}`);
  const head = hasTail ? message.slice(0, message.length - tail.length - 1) : message;
  const next = String(err?.next ?? DEFAULT_NEXT).replace(/[\r\n]+/g, ' ');
  return [
    ...head.split(/\r\n|\n|\r/).map((line) => `sdlc: ${REFUSAL_TAG} ${line}`),
    ...(hasTail ? tail.split('\n') : []),
    `sdlc: ${REFUSAL_TAG} next: ${next}`,
  ];
}

/** Fixed greppable token on every unexpected-failure line, distinct from a refusal. */
export const ERROR_TAG = 'SDLC-ERROR';

/** Exit code for an unexpected failure: 1 is a refusal (and some reports), 2 is dup-check candidates. */
export const ERROR_EXIT_CODE = 70;

/** Remediation for an unexpected (non-SdlcError) failure. */
export const DEFAULT_ERROR_NEXT =
  'an unexpected CLI failure, not a refusal: retry once; if it persists, re-run with SDLC_DEBUG=1 for the stack and report it; never hand-edit labels or comments to work around it.';

/**
 * Render an unexpected (non-SdlcError) failure as the top-level handler's
 * stderr lines. Pure and never throws (it runs in the last-chance handler).
 * Every line of the message is tagged; the last tagged line is the fixed
 * `next:` remediation. With `debug`, the error's stack follows untagged
 * (opt-in operator output).
 * @param {unknown} err
 * @param {{debug?: boolean}} [opts]
 * @returns {string[]}
 */
export function formatFailure(err, { debug = false } = {}) {
  let message = '';
  let stack = null;
  try {
    if (err instanceof Error) {
      message = typeof err.message === 'string' && err.message ? err.message : String(err.name ?? '');
      stack = typeof err.stack === 'string' && err.stack ? err.stack : null;
    } else if (err !== undefined && err !== null) {
      message = String(err);
    }
  } catch {
    message = 'non-Error value thrown';
  }
  if (!message) message = 'unknown error';
  return [
    ...message.split(/\r\n|\n|\r/).map((line) => `sdlc: ${ERROR_TAG} ${line}`),
    `sdlc: ${ERROR_TAG} next: ${DEFAULT_ERROR_NEXT}`,
    ...(debug && stack !== null ? stack.split(/\r\n|\n|\r/) : []),
  ];
}

/**
 * Whether the stack is opted in: SDLC_DEBUG set non-empty and not `0`. Pure.
 * @param {Record<string, string|undefined>|undefined} env
 * @returns {boolean}
 */
export function isDebugEnabled(env) {
  const value = env?.SDLC_DEBUG;
  return typeof value === 'string' && value !== '' && value !== '0';
}

const NEXT_PICK_LISTED = 're-run with one of the listed values.';
const NEXT_CORRUPT_STAGE =
  "corrupt pipeline state: stop and report it; the dispatcher's stage repair owns stage labels, so do not hand-edit them.";

export function isValidStage(stage) {
  return Object.prototype.hasOwnProperty.call(STAGE_GRAPH, stage);
}

export function isValidTransition(from, to) {
  return isValidStage(from) && (STAGE_GRAPH[from] ?? []).includes(to);
}

/**
 * Extract the single current stage from an issue's label names. Defensive:
 * throws on zero or multiple `stage:*` labels, or an unrecognized stage — all
 * of which are corrupt pipeline state a human should look at, not silently pick.
 */
export function currentStage(labelNames) {
  const stageLabels = (labelNames ?? []).filter((n) => n.startsWith('stage:'));
  if (stageLabels.length === 0) {
    throw new SdlcError('issue has no stage:* label — not in the pipeline', { next: NEXT_CORRUPT_STAGE });
  }
  if (stageLabels.length > 1) {
    throw new SdlcError(`issue has multiple stage labels: ${stageLabels.join(', ')}`, { next: NEXT_CORRUPT_STAGE });
  }
  const stage = stageLabels[0].slice('stage:'.length);
  if (!isValidStage(stage)) {
    throw new SdlcError(`unknown stage label "${stageLabels[0]}"`, { next: NEXT_CORRUPT_STAGE });
  }
  return stage;
}

/**
 * Compute the label edit for an advance/bounce. Returns the labels to remove
 * (current stage + sdlc:wip and sdlc:shipped if present) and add (target stage), or throws an
 * SdlcError describing the illegal transition. Pure — no I/O.
 */
export function planAdvance(labelNames, toStage) {
  const from = currentStage(labelNames);
  if (!isValidStage(toStage)) {
    throw new SdlcError(`unknown target stage "${toStage}" (valid: ${STAGES.join(', ')})`, { next: NEXT_PICK_LISTED });
  }
  if (from === toStage) {
    throw new SdlcError(`already at stage:${toStage} — nothing to do`, {
      next: 'nothing to do; do not re-emit. Check the issue with `sdlc context <issue>`.',
    });
  }
  if (!isValidTransition(from, toStage)) {
    const legal = (STAGE_GRAPH[from] ?? []).map((s) => `stage:${s}`).join(', ') || 'none';
    throw new SdlcError(
      `illegal transition stage:${from} → stage:${toStage} (legal from ${from}: ${legal})`,
      {
        next: 'choose a legal target from the list above, or PARK if none fits; never hand-edit stage labels.',
      },
    );
  }
  const removeLabels = [`stage:${from}`];
  if ((labelNames ?? []).includes(WIP_LABEL)) {
    removeLabels.push(WIP_LABEL);
  }
  // A human rewound a shipped issue by adding a stage label: drop the leftover.
  if ((labelNames ?? []).includes(SHIPPED_LABEL)) {
    removeLabels.push(SHIPPED_LABEL);
  }
  return { from, to: toStage, removeLabels, addLabels: [`stage:${toStage}`] };
}

// --- Pure dispatcher-side helpers ----------------------------------------------

/** Lanes that have a worker (queued is the workerless human throttle). */
export const WORKER_LANES = ['intake', 'design', 'build', 'verify', 'audit', 'ship'];

/** Labels that make an item ineligible for a worker to claim. */
export const PARK_LABELS = ['sdlc:needs-human', 'sdlc:hold'];

// --- Author trust (#17) ----------------------------------------------------------

/**
 * GitHub `authorAssociation` values whose author is trusted. Everything else —
 * CONTRIBUTOR, FIRST_TIME_CONTRIBUTOR, FIRST_TIMER, MANNEQUIN, NONE, a deleted
 * ("ghost") author, a missing, null or unrecognised value — is untrusted: the
 * repo is public, so issue and comment text can come from strangers.
 */
export const TRUSTED_ASSOCIATIONS = Object.freeze(['OWNER', 'MEMBER', 'COLLABORATOR']);

/**
 * A human's explicit "work this anyway" on an issue from an untrusted author.
 * Only users with triage rights can add labels on GitHub, so the label is itself
 * a trusted signal. It vouches for the issue only, never for its comments.
 */
export const VOUCHED_LABEL = 'sdlc:vouched';

/** True only for an exact trusted association string. Fails closed. Pure. */
export function isTrustedAssociation(association) {
  return typeof association === 'string' && TRUSTED_ASSOCIATIONS.includes(association);
}

/** True when a comment (`{ authorAssociation }`) is by a trusted author. Pure. */
export function isTrustedComment(comment) {
  return isTrustedAssociation(comment?.authorAssociation);
}

/**
 * True when an issue may enter the pipeline: its author is trusted, or it
 * carries `sdlc:vouched`. `issue` is `{ authorAssociation, labels:[name]|[{name}] }`.
 * Pure; fails closed on missing data.
 */
export function isIssueTrusted(issue) {
  if (isTrustedAssociation(issue?.authorAssociation)) return true;
  const labels = (issue?.labels ?? []).map((l) => (typeof l === 'string' ? l : l?.name));
  return labels.includes(VOUCHED_LABEL);
}

/** A login or association made safe for a one-line report (logins are [\w-]; bots add []). */
function safeToken(value, fallback) {
  const s = String(value ?? '').replace(/[^\w.[\]-]/g, '?').slice(0, 64);
  return s || fallback;
}

/**
 * A git ref name made safe for a comment body or a log line: anything outside
 * `[\w./-]` (backticks, `@` mentions, spaces, controls) becomes `?`, capped at
 * 100 characters. Idempotent; pure.
 */
export function safeRef(value) {
  return String(value ?? '').replace(/[^\w./-]/g, '?').slice(0, 100) || '(unknown)';
}

/**
 * One-line trust annotation for an author, e.g. `alice (OWNER, trusted)` or
 * `ghost (NONE, untrusted)`. Pure.
 */
export function formatAuthorTrust(login, association) {
  const who = safeToken(login, '(unknown)');
  const assoc = safeToken(association, 'UNKNOWN');
  return `${who} (${assoc}, ${isTrustedAssociation(association) ? 'trusted' : 'untrusted'})`;
}

/** The wip-lock reap threshold: two full hourly cycles. */
export const WIP_STALE_MS = 2 * 60 * 60 * 1000;

/** Priority ordering for CLAIM: lower rank sorts first. Unlabeled sorts last. */
export const PRIORITY_RANK = {
  'priority:critical': 0,
  'priority:medium': 1,
  'priority:future': 2,
};
const NO_PRIORITY_RANK = 3;

/** Every `stage:*` suffix on a label set (defensive: may be 0 or >1). */
export function stagesOf(labelNames) {
  return (labelNames ?? [])
    .filter((n) => n.startsWith('stage:'))
    .map((n) => n.slice('stage:'.length));
}

/** The priority rank of a label set (unlabeled → last). */
export function priorityRank(labelNames) {
  for (const [label, rank] of Object.entries(PRIORITY_RANK)) {
    if ((labelNames ?? []).includes(label)) return rank;
  }
  return NO_PRIORITY_RANK;
}

/**
 * The per-issue wip-lock gate decision. `wipItems` is `[{ number, ageMs }]` —
 * age measured from the `sdlc:wip` labeled event, NOT the issue's updatedAt
 * (which any later comment/edit falsely refreshes). Pure.
 *
 * Locking is per-issue: a fresh lock means a LIVE worker — that one issue is
 * simply ineligible this cycle; it never aborts the run. A stale lock
 * (at/over the threshold) is a dead worker → REAP that item only.
 */
export function planGate(wipItems, thresholdMs = WIP_STALE_MS) {
  const items = wipItems ?? [];
  const live = items.filter((i) => i.ageMs < thresholdMs);
  const reap = items.filter((i) => i.ageMs >= thresholdMs);
  const decision = items.length === 0 ? 'clear' : reap.length > 0 ? 'reap' : 'live';
  return { decision, live, reap };
}

/**
 * The machine maintenance-lock reap threshold (dispatch.md Step -1): 30 min,
 * not the 2h worker threshold — maintenance takes minutes, so a longer freeze
 * only delays recovery.
 */
export const MAINT_STALE_MS = 30 * 60 * 1000;

/**
 * Machine maintenance-lock decision (dispatch.md Step -1). There is no
 * dispatcher singleton: this lock only serializes Step 0a (git/worktree/
 * artifact maintenance) on ONE machine, never aborts a cycle, and runs on
 * different machines never contend. `state` is `{ exists, ageMs }` — age
 * measured from the lock's owner.txt timestamp. Pure.
 */
export function planMaintLock(state, thresholdMs = MAINT_STALE_MS) {
  if (!state?.exists) return { action: 'acquire' };
  if (state.ageMs < thresholdMs) return { action: 'skip' }; // live run — skip Step 0a, never abort
  return { action: 'reap' }; // holder presumed dead — reap by atomic rename
}

/**
 * Claim-verify race decision from an issue's comments
 * (`[{ body, createdAt, authorAssociation }]`,
 * chronological) plus the claim boundary: the newest `sdlc:wip` *unlabeled*
 * timeline event (see `lastUnlabeledAt`), or null if the label was never
 * removed. Every outcome EMIT removes `sdlc:wip`, so claims at/before that
 * event are settled history — and a reaper strip also (correctly) invalidates
 * earlier claims. The `sdlc:emit`/legacy outcome-comment markers are kept as a
 * second settle signal so an unavailable timeline (boundary null) degrades to
 * the pre-boundary behavior instead of resurrecting settled claims (which
 * would make `emit` falsely refuse ownership). Winner = earliest live claim;
 * ties break to the lexicographically lower run-id. Pure.
 *
 * Only comments by trusted authors (`isTrustedComment`) are read: a stranger's
 * forged `sdlc:claim` / `sdlc:emit` / outcome line is ignored, so it can
 * neither win a race nor settle a live claim (#17). A comment without an
 * `authorAssociation` is untrusted.
 *
 * A claim its loser edited to `(superseded)` (`markClaimSuperseded`) is not a
 * live claim: that worker walked away, so it can never win, emit or be
 * reported as the owner (#62).
 */
export function planClaimVerify(comments, myRunId, boundaryIso = null) {
  const claims = liveClaims(comments, boundaryIso);
  if (!claims.some((c) => c.runId === myRunId)) {
    return { won: false, winner: null, reason: 'own claim not found' };
  }
  const winner = earliestClaim(claims);
  return { won: winner.runId === myRunId, winner: winner.runId, reason: null };
}

/**
 * The live lock's owner (#62): the run-id whose `emit` `planClaimVerify` would
 * accept right now, or null when no trusted live claim exists. Same inputs and
 * the same winner rule as `planClaimVerify`, without a caller's run-id. Pure.
 */
export function liveClaimOwner(comments, boundaryIso = null) {
  return earliestClaim(liveClaims(comments, boundaryIso))?.runId ?? null;
}

/**
 * Settle markers: a trusted comment starting with one ends every earlier claim.
 * `sdlc:emit …` is the protocol marker posted by `sdlc emit`; the bare
 * ADVANCE/BOUNCE/PARK/CONTINUE prefixes are legacy hand-posted outcomes kept for
 * issues whose history predates the emit command; `sdlc-dispatch: reaped` and
 * `sdlc-dispatch: released` are the dispatcher's reap and owner-scoped release.
 */
const CLAIM_SETTLE =
  /^(sdlc:emit\s|ADVANCE|BOUNCE|PARK|CONTINUE|sdlc-dispatch: reaped|sdlc-dispatch: released)/;

/**
 * A claim's whole body after `markClaimSuperseded` edited it — exactly
 * `sdlc:claim <run-id> <lane> (superseded)`, one line, nothing looser.
 */
const SUPERSEDED_CLAIM = /^sdlc:claim \S+ \S+ \(superseded\)$/;

/**
 * The live claims, chronological: trusted, after the last settle marker, after
 * the boundary, not superseded. Shared by `planClaimVerify` and
 * `liveClaimOwner` so "owner" and "may emit" can never disagree. Pure.
 */
function liveClaims(comments, boundaryIso) {
  let claims = [];
  for (const c of (comments ?? []).filter(isTrustedComment)) {
    if (CLAIM_SETTLE.test(c.body ?? '')) {
      claims = []; // claims before an outcome are settled history
      continue;
    }
    const m = c.body?.match(/^sdlc:claim\s+(\S+)/);
    if (!m) continue;
    if (SUPERSEDED_CLAIM.test(c.body)) continue; // a loser's, marked by markClaimSuperseded
    if (boundaryIso && c.createdAt <= boundaryIso) continue; // settled by unlabel event
    claims.push({ runId: m[1], createdAt: c.createdAt });
  }
  return claims;
}

/** The race winner: earliest claim, ties to the lexicographically lower run-id. */
function earliestClaim(claims) {
  const sorted = claims.slice().sort((a, b) => {
    if (a.createdAt !== b.createdAt) return a.createdAt < b.createdAt ? -1 : 1;
    return a.runId < b.runId ? -1 : 1;
  });
  return sorted[0] ?? null;
}

/**
 * A run-id `release` accepts and a report prints as an owner (#62): a letter or
 * digit, then letters, digits, `.`, `_` or `-`, at most 128 characters in all,
 * and never `unknown`, the word printed when no owner can be named. The minted
 * `dispatch-<yyyymmdd>-<hhmm>-<hex4>-<lane>` form fits. Pure.
 */
export function isValidRunId(runId) {
  return typeof runId === 'string' && runId !== 'unknown'
    && /^[A-Za-z0-9][\w.-]{0,127}$/.test(runId);
}

/** An owner as `gate`, `heal` and the reap comment print it: the run-id, or `unknown`. Pure. */
export function formatOwner(owner) {
  return isValidRunId(owner) ? owner : 'unknown';
}

/** Worker outcomes `sdlc emit` accepts (sdlc/README.md EMIT step). */
export const EMIT_OUTCOMES = ['ADVANCE', 'BOUNCE', 'PARK', 'CONTINUE', 'CLOSE'];

/**
 * Compute the label edit (and whether to close) for a worker's EMIT. Pure.
 *
 *   ADVANCE/BOUNCE --to <stage>  planAdvance label math (stage swap + wip drop)
 *   ADVANCE from ship (no --to)  terminal: remove stage:ship + wip, add sdlc:shipped
 *   PARK                          drop wip, add sdlc:needs-human
 *   CONTINUE                      drop wip only (build's not-a-lane-change outcome)
 *   CLOSE                         drop wip, close the issue (intake dup/incoherent)
 *
 * Throws SdlcError on an unknown outcome, a missing/illegal target stage, or a
 * BOUNCE without a target.
 */
export function planEmit(labelNames, outcome, toStage) {
  if (!EMIT_OUTCOMES.includes(outcome)) {
    throw new SdlcError(`unknown outcome "${outcome}" (valid: ${EMIT_OUTCOMES.join(', ')})`, { next: NEXT_PICK_LISTED });
  }
  const labels = labelNames ?? [];
  const wipRemove = labels.includes(WIP_LABEL) ? [WIP_LABEL] : [];
  if (outcome === 'ADVANCE' || outcome === 'BOUNCE') {
    if (!toStage) {
      if (outcome === 'ADVANCE' && currentStage(labels) === 'ship') {
        // Terminal ADVANCE: PR is open; the merge closes the issue. The shipped
        // marker keeps Step 0b from enrolling it at intake meanwhile (#61).
        return {
          removeLabels: ['stage:ship', ...wipRemove],
          addLabels: [SHIPPED_LABEL],
          close: false,
        };
      }
      throw new SdlcError(`${outcome} requires a target stage: sdlc emit <issue> <run-id> ${outcome} --to <stage>`, {
        next: 're-run with --to <stage>.',
      });
    }
    const plan = planAdvance(labels, toStage);
    return { removeLabels: plan.removeLabels, addLabels: plan.addLabels, close: false };
  }
  if (outcome === 'PARK') {
    return { removeLabels: wipRemove, addLabels: ['sdlc:needs-human'], close: false };
  }
  if (outcome === 'CONTINUE') {
    return { removeLabels: wipRemove, addLabels: [], close: false };
  }
  // CLOSE
  return { removeLabels: wipRemove, addLabels: [], close: true };
}

/**
 * Count an issue's prior BOUNCE emits per lane pair — the deterministic half of
 * the core's bounce cap (`sdlc/README.md` EMIT step). The *class* of a failure
 * is not machine-decidable, so this only supplies the counts; the worker decides
 * whether two priors were the same class and PARKs instead.
 *
 * Input is the shape `fetchLockComments()` returns
 * (`[{body, createdAt, author, authorAssociation}]`).
 * Only a comment's **first line** is matched: emit bodies quote prior outcomes
 * in prose, and a loose match would double-count. `from` is the run-id's
 * trailing `-<lane>` segment (that is how the dispatcher mints them), `'?'`
 * when it names no stage; `to` is the marker's target stage, `'?'` when absent.
 * Returns `[{from, to, count}]` sorted count-desc then from/to. Pure.
 * Comments by untrusted authors are ignored (#17), so a forged marker can't
 * push an issue over the bounce cap.
 */
export function summarizeBounces(comments) {
  const MARKER = /^sdlc:emit\s+(\S+)\s+BOUNCE(?:\s+(?:→|->)\s*stage:(\S+))?/;
  const pairs = new Map();
  for (const c of (comments ?? []).filter(isTrustedComment)) {
    const firstLine = String(c?.body ?? '').split('\n')[0];
    const m = firstLine.match(MARKER);
    if (!m) continue;
    const lane = m[1].split('-').pop();
    const from = STAGES.includes(lane) ? lane : '?';
    const to = m[2] ?? '?';
    const key = `${from} -> ${to}`;
    const seen = pairs.get(key);
    if (seen) seen.count += 1;
    else pairs.set(key, { from, to, count: 1 });
  }
  return [...pairs.values()].sort((a, b) => (
    b.count - a.count
    || (a.from < b.from ? -1 : a.from > b.from ? 1 : 0)
    || (a.to < b.to ? -1 : a.to > b.to ? 1 : 0)
  ));
}

/**
 * The most recent time `label` was added, from GitHub issue timeline events.
 * Returns an ISO string or null. Pure over the parsed `/timeline` payload.
 */
export function lastLabeledAt(timelineEvents, label) {
  let latest = null;
  for (const ev of timelineEvents ?? []) {
    if (ev.event === 'labeled' && ev.label?.name === label && ev.created_at) {
      if (latest === null || ev.created_at > latest) latest = ev.created_at;
    }
  }
  return latest;
}

/**
 * The most recent time `label` was removed, from GitHub issue timeline events.
 * Returns an ISO string or null. Pure over the parsed `/timeline` payload.
 * For `sdlc:wip` this is the claim-verify boundary (see `planClaimVerify`).
 */
export function lastUnlabeledAt(timelineEvents, label) {
  let latest = null;
  for (const ev of timelineEvents ?? []) {
    if (ev.event === 'unlabeled' && ev.label?.name === label && ev.created_at) {
      if (latest === null || ev.created_at > latest) latest = ev.created_at;
    }
  }
  return latest;
}

// --- Native issue dependencies (GitHub blocked-by / blocking edges) -------------

/**
 * The readiness axis's derived labels. Since #27 they are written FROM the
 * native dependency edges (`sdlc deps --apply`), never read by the machine:
 * eligibility keys off the edges themselves (`openBlockers`), so a hand-edited
 * label can no longer make a blocked item claimable or hide a ready one.
 */
export const BLOCKED_LABEL = 'blocked';
export const READY_LABEL = 'ready';

/**
 * Normalize a GraphQL `blockedBy`/`blocking` edge list to `[{ number, state }]`.
 * Accepts the raw connection (`{ nodes: [...] }`), a bare node array, or
 * nothing. Pure.
 */
export function normalizeEdges(edges) {
  const nodes = Array.isArray(edges) ? edges : edges?.nodes ?? [];
  return nodes
    .filter((n) => n && n.number != null)
    .map((n) => ({ number: Number(n.number), state: String(n.state ?? 'OPEN').toUpperCase() }));
}

/**
 * The issue numbers of an issue's still-OPEN native blockers — the one fact
 * eligibility keys off. An edge whose blocker is CLOSED is history (edges
 * persist after close), so it never blocks. Pure.
 */
export function openBlockers(blockedBy) {
  return normalizeEdges(blockedBy)
    .filter((e) => e.state === 'OPEN')
    .map((e) => e.number)
    .sort((a, b) => a - b);
}

/**
 * Per-lane eligibility + depth from ONE open-issue snapshot, plus the
 * stage-label integrity check. `issues` is
 * `[{ number, labels:[{name}]|[name], createdAt, authorAssociation?,
 * blockedBy?:[{number,state}] }]`. Pure.
 *
 * Eligible = has that stage, not wip, not parked/hold, trusted (author
 * association OWNER/MEMBER/COLLABORATOR, or `sdlc:vouched` — `isIssueTrusted`,
 * missing association = untrusted), AND no OPEN native blocker
 * (`openBlockers`); ordered exactly as a worker's CLAIM would pick —
 * priority (critical › medium › future › none), then FIFO by createdAt.
 * `integrity` lists every issue whose stage-label state is corrupt (see the
 * zero-vs-flagged rule below). Each lane also carries an `ineligible`
 * breakdown ({hold, needs-human, wip, untrusted, blocked} counts) so the lanes
 * report can explain a deep-but-idle lane at a glance, plus `blocked`: the
 * per-issue open-blocker lists behind that bucket (`[{ number, blockers }]`).
 *
 * `enrol` is dispatch Step 0b's work-list: open issues with zero stage labels
 * that `stage-repair` may route to `stage:intake` — trusted, not on
 * `sdlc:hold` and not `sdlc:shipped`. `enrolSkipped` counts the zero-stage
 * issues left alone (`{ hold, untrusted, shipped }`, in that precedence); an
 * untrusted zero-stage issue is not an integrity fault. `sdlc:shipped` beside a
 * stage label changes nothing: the stage label wins.
 *
 * The blocked gate is re-evaluated from live edge state on every snapshot —
 * no sweep, window, or ack is involved — so a blocker closed by its PR merging
 * unblocks its dependents on the very next cycle automatically. A snapshot
 * without `blockedBy` (an adopter that has not wired the GraphQL edge fetch)
 * simply has no blocked items.
 */
export function computeLanes(issues) {
  const norm = (issues ?? []).map((i) => ({
    number: i.number,
    createdAt: i.createdAt ?? '',
    labels: (i.labels ?? []).map((l) => (typeof l === 'string' ? l : l.name)),
    blockers: openBlockers(i.blockedBy),
    trusted: isIssueTrusted(i),
  }));

  const lanes = {};
  for (const lane of WORKER_LANES.concat('queued')) {
    lanes[lane] = {
      depth: 0,
      eligible: [],
      ineligible: { hold: 0, 'needs-human': 0, wip: 0, untrusted: 0, blocked: 0 },
      blocked: [],
    };
  }

  const integrity = [];
  const enrol = [];
  const enrolSkipped = { hold: 0, untrusted: 0, shipped: 0 };
  for (const issue of norm) {
    const stages = stagesOf(issue.labels);
    if (stages.length === 0) {
      // Step 0b work-list. Hold first: enrolling a held issue gains nothing.
      // Then untrusted, then shipped (awaiting PR merge, #61); each counted once.
      if (issue.labels.includes('sdlc:hold')) enrolSkipped.hold += 1;
      else if (!issue.trusted) enrolSkipped.untrusted += 1;
      else if (issue.labels.includes(SHIPPED_LABEL)) enrolSkipped.shipped += 1;
      else enrol.push(issue.number);
    }
    // Multiple stage labels are always corrupt. Zero is only corrupt when the
    // issue still carries a machine flag (wip/needs-human) — a stage-less open
    // issue is otherwise a legitimate state: post-ship awaiting PR merge
    // (`sdlc:shipped`), or simply not (yet) in the pipeline.
    const zeroButFlagged =
      stages.length === 0 &&
      (issue.labels.includes(WIP_LABEL) || issue.labels.includes('sdlc:needs-human'));
    if (stages.length > 1 || zeroButFlagged) {
      integrity.push({ number: issue.number, stages });
    }
    for (const stage of stages) {
      if (!lanes[stage]) continue; // unknown stage label — skip (currentStage guards elsewhere)
      lanes[stage].depth += 1;
      const parked = PARK_LABELS.some((p) => issue.labels.includes(p));
      const locked = issue.labels.includes(WIP_LABEL);
      const blocked = issue.blockers.length > 0;
      if (!parked && !locked && issue.trusted && !blocked) {
        lanes[stage].eligible.push(issue);
      } else if (issue.labels.includes('sdlc:hold')) {
        // One bucket per ineligible issue so the breakdown sums to depth −
        // eligible count. Precedence: hold › needs-human › wip › untrusted › blocked.
        lanes[stage].ineligible.hold += 1;
      } else if (issue.labels.includes('sdlc:needs-human')) {
        lanes[stage].ineligible['needs-human'] += 1;
      } else if (locked) {
        lanes[stage].ineligible.wip += 1;
      } else if (!issue.trusted) {
        lanes[stage].ineligible.untrusted += 1;
      } else {
        lanes[stage].ineligible.blocked += 1;
        lanes[stage].blocked.push({ number: issue.number, blockers: issue.blockers });
      }
    }
  }

  for (const lane of Object.keys(lanes)) {
    lanes[lane].eligible = lanes[lane].eligible
      .sort((a, b) => {
        const pr = priorityRank(a.labels) - priorityRank(b.labels);
        if (pr !== 0) return pr;
        return a.createdAt < b.createdAt ? -1 : a.createdAt > b.createdAt ? 1 : 0;
      })
      .map((i) => i.number);
  }

  enrol.sort((a, b) => a - b);
  return { lanes, integrity, enrol, enrolSkipped };
}

/**
 * A focused cycle's lane view: `computeLanes` over the FULL snapshot (depths,
 * ineligible breakdowns and `integrity` stay global), with each lane's
 * `eligible` and `blocked` lists filtered to the one focus issue, plus a
 * `focus` verdict explaining where that issue stands. Pure.
 *
 * `focus` is `{ number, verdict, lane?, reasons?, blockers?, stages? }` with
 * `verdict` one of:
 *   - `eligible`     — runnable in `lane`;
 *   - `ineligible`   — in `lane` but `reasons` (every one that applies, in the
 *                      computeLanes precedence order hold › needs-human › wip ›
 *                      untrusted › blocked; `blockers` lists the open native blockers);
 *   - `queued`       — sole stage is `queued`: a human gate, never runnable;
 *   - `no-stage`     — open but carries no stage label;
 *   - `multi-stage`  — `stages` lists the ≥2 stage labels (integrity violation);
 *   - `unknown-stage`— a single stage label that is not a pipeline stage;
 *   - `not-open`     — absent from the open-issue snapshot (closed or nonexistent).
 */
export function focusLanes(issues, issueNumber) {
  const number = Number(issueNumber);
  const { lanes, integrity, enrol, enrolSkipped } = computeLanes(issues);
  for (const lane of Object.keys(lanes)) {
    lanes[lane].eligible = lanes[lane].eligible.filter((n) => n === number);
    lanes[lane].blocked = lanes[lane].blocked.filter((b) => b.number === number);
  }

  const raw = (issues ?? []).find((i) => Number(i.number) === number);
  let focus;
  if (!raw) {
    focus = { number, verdict: 'not-open' };
  } else {
    const labels = (raw.labels ?? []).map((l) => (typeof l === 'string' ? l : l.name));
    const stages = stagesOf(labels);
    if (stages.length === 0) {
      focus = { number, verdict: 'no-stage' };
    } else if (stages.length > 1) {
      focus = { number, verdict: 'multi-stage', stages };
    } else if (stages[0] === 'queued') {
      focus = { number, verdict: 'queued', lane: 'queued' };
    } else if (!lanes[stages[0]]) {
      focus = { number, verdict: 'unknown-stage', stages };
    } else {
      const lane = stages[0];
      const blockers = openBlockers(raw.blockedBy);
      const reasons = [];
      if (labels.includes('sdlc:hold')) reasons.push('hold');
      if (labels.includes('sdlc:needs-human')) reasons.push('needs-human');
      if (labels.includes(WIP_LABEL)) reasons.push('wip');
      if (!isIssueTrusted(raw)) reasons.push('untrusted');
      if (blockers.length) reasons.push('blocked');
      focus = reasons.length
        ? { number, verdict: 'ineligible', lane, reasons, blockers }
        : { number, verdict: 'eligible', lane };
    }
  }
  return { lanes, integrity, enrol, enrolSkipped, focus };
}

/**
 * The one stable, grep-able `focus #N: …` line for a `focusLanes` verdict. Pure.
 * e.g. `focus #12: eligible in build`, `focus #12: ineligible in verify (needs-human)`,
 * `focus #12: ineligible in build (wip, blocked by #3, #4)`.
 */
export function formatFocusLine(focus) {
  const head = `focus #${focus.number}:`;
  switch (focus.verdict) {
    case 'eligible':
      return `${head} eligible in ${focus.lane}`;
    case 'ineligible': {
      const why = focus.reasons.map((r) =>
        r === 'blocked' ? `blocked by ${focus.blockers.map((n) => `#${n}`).join(', ')}` : r,
      );
      return `${head} ineligible in ${focus.lane} (${why.join(', ')})`;
    }
    case 'queued':
      return `${head} queued (human gate)`;
    case 'no-stage':
      return `${head} no stage label`;
    case 'multi-stage':
      return `${head} multiple stage labels (${focus.stages.join(', ')})`;
    case 'unknown-stage':
      return `${head} unknown stage label (${focus.stages.join(', ')})`;
    default:
      return `${head} not open (closed or nonexistent)`;
  }
}

/**
 * Render a lane's ineligibility breakdown, e.g. `(hold 12, needs-human 4)`, from
 * the `ineligible` bucket counts a `computeLanes` lane carries. Pure.
 * Zero-count buckets are omitted; returns `''` when nothing is ineligible (a
 * fully-eligible lane, where depth == eligible count, prints unchanged). Bucket
 * order is fixed: hold, needs-human, wip, untrusted, blocked.
 */
export function laneIneligibilityBreakdown(lane) {
  const buckets = lane?.ineligible ?? {};
  const parts = ['hold', 'needs-human', 'wip', 'untrusted', 'blocked']
    .filter((k) => (buckets[k] ?? 0) > 0)
    .map((k) => `${k} ${buckets[k]}`);
  return parts.length ? `(${parts.join(', ')})` : '';
}

/**
 * Dispatch Step 0b's work-list line, from `computeLanes`'s `enrol` and
 * `enrolSkipped`: the zero-stage issues `stage-repair` may route to
 * `stage:intake`, plus how many were left alone and why. Pure. e.g.
 * `enrol (no stage label): #33, #40 (left alone: hold 2, untrusted 1, shipped 3)`;
 * `enrol (no stage label): —` when there is nothing to do. Zero counts are omitted.
 */
export function formatEnrolLine({ enrol = [], enrolSkipped = {} } = {}) {
  const list = enrol.length ? enrol.map((n) => `#${n}`).join(', ') : '—';
  const parts = ['hold', 'untrusted', 'shipped']
    .filter((k) => (enrolSkipped[k] ?? 0) > 0)
    .map((k) => `${k} ${enrolSkipped[k]}`);
  const skipped = parts.length ? ` (left alone: ${parts.join(', ')})` : '';
  return `enrol (no stage label): ${list}${skipped}`;
}

/** Post-worker self-heal check: did the worker clear its lock? Pure. */
export function planHeal(labelNames) {
  return { stillLocked: (labelNames ?? []).includes(WIP_LABEL) };
}

/**
 * Lane self-heal discovery: every open issue still carrying BOTH
 * `stage:<lane>` and `sdlc:wip` — a worker that claimed but never emitted an
 * outcome (a settled outcome drops wip and swaps the stage). Returns the stalled
 * issue numbers in ascending order. `issues` is `[{ number, labels }]`. Pure —
 * lets `sdlc heal <lane>` find its own targets with no issue argument.
 */
export function planHealLane(issues, lane) {
  return (issues ?? [])
    .map((i) => ({
      number: i.number,
      labels: (i.labels ?? []).map((l) => (typeof l === 'string' ? l : l.name)),
    }))
    .filter((i) => i.labels.includes(WIP_LABEL) && i.labels.includes(`stage:${lane}`))
    .map((i) => i.number)
    .sort((a, b) => a - b);
}

/**
 * Mint a dispatcher cycle run-id: `dispatch-<yyyymmdd>-<hhmm>-<hex4>`,
 * matching the format the dispatcher used to build by hand. `now` and `hex` are
 * injectable for deterministic tests; `hex` defaults to 2 random bytes. Pure.
 */
export function mintRunId(now = new Date(), hex = null) {
  const pad = (n) => String(n).padStart(2, '0');
  const yyyymmdd = `${now.getUTCFullYear()}${pad(now.getUTCMonth() + 1)}${pad(now.getUTCDate())}`;
  const hhmm = `${pad(now.getUTCHours())}${pad(now.getUTCMinutes())}`;
  const suffix = hex ?? randomBytes(2).toString('hex');
  return `dispatch-${yyyymmdd}-${hhmm}-${suffix}`;
}

/**
 * Which local branches are safe to delete as ancestry-merged into the default
 * branch. `mergedBranches` is the raw `git branch --merged <DEFAULT_BRANCH>`
 * line list. Never returns the default branch, the prod branch, or the current
 * branch. Pure — the caller still re-confirms each with
 * `git merge-base --is-ancestor` before deleting.
 */
export function planBranchPrune(mergedBranches, currentBranch) {
  const keep = new Set([DEFAULT_BRANCH, PROD_BRANCH, currentBranch]);
  return (mergedBranches ?? [])
    .map((line) => {
      // `git branch` marks the current branch with `* ` and a branch checked
      // out in a linked worktree with `+ `. Capture the marker + name.
      const m = line.match(/^([*+]?)\s*(\S+)/);
      return m ? { marker: m[1], name: m[2] } : null;
    })
    .filter((b) => b && b.name)
    // A `+ ` worktree-held branch is off-limits: `git branch -D` refuses it,
    // exactly like the current branch — never a prune candidate.
    .filter((b) => b.marker !== '+')
    .map((b) => b.name)
    .filter((b) => !keep.has(b));
}

/** Branch names whose upstream shows `[gone]` in `git branch -vv` output. Pure. */
export function parseGoneBranches(branchVvOutput, currentBranch) {
  const keep = new Set([DEFAULT_BRANCH, PROD_BRANCH, currentBranch]);
  const gone = [];
  for (const line of (branchVvOutput ?? '').split(/\r?\n/)) {
    if (!line.trim()) continue;
    // `  branch  <sha> [origin/branch: gone] msg` — leading `* ` marks the
    // current branch, `+ ` a branch checked out in a linked worktree.
    const m = line.match(/^([*+]?)\s*(\S+)\s+[0-9a-f]+\s+\[[^\]]*: gone\]/);
    // Skip `+ ` worktree-held branches: `git branch -D` refuses them.
    if (m && m[1] !== '+' && !keep.has(m[2])) gone.push(m[2]);
  }
  return gone;
}

/**
 * A squash-merged branch (invisible to `--merged`) may be deleted ONLY when all
 * three hold: upstream is gone, its PR is MERGED, and the local tip equals the
 * merged head SHA — so no local-only commits are lost. Pure.
 */
export function canDeleteSquashMerged({ upstreamGone, prState, localTip, headRefOid }) {
  return (
    upstreamGone === true &&
    prState === 'MERGED' &&
    Boolean(localTip) &&
    localTip === headRefOid
  );
}

/**
 * The issue number when `wtPath` is exactly `<WORKTREE_ROOT>/<issue#>` for this
 * main checkout, else null. The parent directory must BE the root (a bare
 * digits basename elsewhere never matches) and the last segment must be a
 * canonical issue number: a positive decimal without leading zeros (`21`, never
 * `021` or `0`) — exactly what `sdlc worktree` creates. The main checkout is
 * refused outright, independent of the pattern.
 *
 * Both sides are compared after `resolve` in the platform's path flavour, which
 * normalizes `/` vs `\` (git prints forward slashes on Windows) and drops
 * trailing separators. Case: on win32 the comparison is case-insensitive (NTFS
 * is, and git may print a drive letter or directory in a different case than
 * `path.resolve`); everywhere else it is exact. Pure.
 *
 * @param {string} wtPath    a worktree path as `git worktree list` prints it
 * @param {string} mainRoot  absolute path of the MAIN checkout
 * @param {string} platform  `process.platform`-style; injectable for tests
 * @returns {number|null}
 */
export function matchIssueWorktree(wtPath, mainRoot, platform = process.platform) {
  const win = platform === 'win32';
  const p = win ? path.win32 : path.posix;
  const key = (s) => (win ? p.resolve(s).toLowerCase() : p.resolve(s));
  const resolved = p.resolve(wtPath);
  const leaf = p.basename(resolved);
  if (!/^[1-9]\d*$/.test(leaf)) return null;
  if (key(p.dirname(resolved)) !== key(worktreeRootFor(mainRoot, p))) return null;
  if (key(resolved) === key(mainRoot)) return null; // never the main checkout
  return Number(leaf);
}

/**
 * Parse `git worktree list --porcelain` into the issue-scoped trees this sweep
 * owns: those `matchIssueWorktree` accepts, i.e. exactly `<WORKTREE_ROOT>/<issue#>`.
 * The main checkout and any human-named worktree never match, so they are never
 * candidates — the pattern is the safety boundary. Pure.
 *
 * @param {string} porcelain  raw `git worktree list --porcelain` output
 * @param {string} mainRoot   absolute path of the MAIN checkout
 * @param {string} platform   `process.platform`-style; injectable for tests
 * @returns {Array<{ path: string, branch: string|null, issue: number }>}
 */
export function parseWorktrees(porcelain, mainRoot, platform = process.platform) {
  const trees = [];
  for (const block of (porcelain ?? '').split(/\r?\n\r?\n/)) {
    const lines = block.split(/\r?\n/).filter(Boolean);
    if (!lines.length) continue;
    let wtPath = null;
    let branch = null;
    for (const line of lines) {
      if (line.startsWith('worktree ')) wtPath = line.slice('worktree '.length).trim();
      else if (line.startsWith('branch ')) {
        branch = line.slice('branch '.length).trim().replace(/^refs\/heads\//, '');
      }
    }
    if (!wtPath) continue;
    const issue = matchIssueWorktree(wtPath, mainRoot, platform);
    if (issue !== null) trees.push({ path: wtPath, branch, issue });
  }
  return trees;
}

/**
 * Classify a worktree's `git status --porcelain` output for sweep tolerance.
 * Returns `{ clean, strays }`. A tree is "clean modulo strays" — `clean:true`
 * with the stray paths listed — only when EVERY porcelain entry is an untracked
 * (`??`) path AND every such path is 0 bytes; those strays are provably not work
 * (mangled `> OUTCOME` redirects per #688) and may be cleared. Any tracked
 * modification, any untracked file with size > 0, or an unreadable/quoted path →
 * `clean:false` with no strays (real work — never touch). Pure: `sizeOf(relPath)`
 * is injected so the caller supplies filesystem access; it may throw, which is
 * treated conservatively as dirty.
 *
 * @param {string} porcelain raw `git status --porcelain` output
 * @param {(relPath:string)=>number} sizeOf byte size of a path within the tree
 * @returns {{ clean: boolean, strays: string[] }}
 */
export function classifyStatusForSweep(porcelain, sizeOf) {
  const lines = String(porcelain ?? '')
    .split('\n')
    .map((l) => l.replace(/\r$/, ''))
    .filter((l) => l.length > 0);
  if (lines.length === 0) return { clean: true, strays: [] };
  const strays = [];
  for (const line of lines) {
    // porcelain v1 untracked entries are exactly '?? <path>'. Anything else
    // (tracked staged/modified, quoted special-char path) is real → dirty.
    if (!line.startsWith('?? ')) return { clean: false, strays: [] };
    const rel = line.slice(3);
    if (rel.startsWith('"')) return { clean: false, strays: [] }; // quoted path — treat as real
    let size;
    try {
      size = sizeOf(rel);
    } catch {
      return { clean: false, strays: [] };
    }
    if (size !== 0) return { clean: false, strays: [] };
    strays.push(rel);
  }
  return { clean: true, strays };
}

/**
 * Unlink symlink/junction entries at the root of a worktree that is about to be
 * removed. On Windows, `git worktree remove` recurses THROUGH an NTFS junction
 * and deletes the junction TARGET's contents (#723: a sweep emptied a shared
 * main-checkout `node_modules/.bin` via a stale worktree's `node_modules`
 * junction before aborting on a locked file). Removing the link itself — never
 * its target — is safe on every platform: `lstat` reports junctions as
 * symlinks, and a non-recursive `rmSync` unlinks the reparse point without
 * touching what it points at. Only root entries are scanned; the lane
 * convention (`linkWorktreeNodeModules`, below) creates at most one root-level
 * `node_modules` junction.
 *
 * @param {string} treePath worktree root about to be handed to `git worktree remove`
 * @param {(msg:string)=>void} log progress logger
 * @returns {string[]} names of the entries that were unlinked
 */
export function unlinkWorktreeRootLinks(treePath, log = () => {}) {
  const removed = [];
  let entries;
  try {
    entries = fs.readdirSync(treePath, { withFileTypes: true });
  } catch {
    return removed; // tree already gone — nothing to protect
  }
  for (const ent of entries) {
    const full = path.join(treePath, ent.name);
    try {
      if (!fs.lstatSync(full).isSymbolicLink()) continue;
      fs.rmSync(full, { recursive: false, force: true });
      removed.push(ent.name);
      log(`  unlinked ${ent.name} (junction/symlink — git worktree remove would delete through it)`);
    } catch (err) {
      log(`  could not unlink ${full}: ${String(err.message).split('\n')[0]}`);
    }
  }
  return removed;
}

/**
 * Provision a freshly-created worktree's `node_modules` by linking it at the
 * root to the main checkout's install — the creation half of the convention
 * that `unlinkWorktreeRootLinks` (above) tears down. Without it every lane
 * worker improvises: a full duplicate install per tree, or none at all and no
 * way to run `<TEST_CMD>` / `<LINT_CMD>`.
 *
 * The link is a Windows **junction** (no admin rights needed, unlike a symlink;
 * the absolute-target requirement is met since callers pass resolved paths);
 * on other platforms Node ignores the type and makes a plain directory symlink.
 * Either way `lstat().isSymbolicLink()` is true, so teardown handles both.
 *
 * The existence probe is `lstat`-based on purpose: `fs.existsSync` follows the
 * link, so a *dangling* junction (shared install since deleted) would report
 * `false` and `symlinkSync` would then throw `EEXIST`.
 *
 * Because the install is shared, `npm install` / `npm ci` run inside a
 * junctioned worktree mutates the main checkout's `node_modules` (and every
 * other junctioned worktree). An issue that changes dependencies must unlink
 * first and install for real — see the share-don't-install rule in
 * `sdlc/README.md`. Creation-only: there is deliberately no repair
 * sweep over existing trees; they converge as they are swept and recreated.
 *
 * @param {string} root absolute path of the main checkout (the install to share)
 * @param {string} target absolute path of the worktree just created
 * @param {(msg:string)=>void} log progress logger
 * @returns {'linked'|'exists'|'no-source'|'error'} what happened — and why nothing did, when nothing did
 */
export function linkWorktreeNodeModules(root, target, log = () => {}) {
  const link = path.join(target, 'node_modules');
  const source = path.join(root, 'node_modules');
  try {
    fs.lstatSync(link); // lstat, not existsSync: a dangling junction still counts as present
    log('node_modules: already present (left alone)');
    return 'exists';
  } catch {
    // absent — fall through and link
  }
  if (!fs.existsSync(source)) {
    log('node_modules: none in main checkout — install in the worktree if the project needs one');
    return 'no-source';
  }
  try {
    fs.symlinkSync(source, link, 'junction');
    log(`node_modules: junction -> ${source}`);
    return 'linked';
  } catch (err) {
    // Never fail worktree creation over this: the worktree itself is good and
    // the worker can still install by hand.
    log(`node_modules: could not link (${String(err.message).split('\n')[0]}) — install by hand`);
    return 'error';
  }
}

/**
 * Decide which issue-scoped worktrees to remove. A tree is removable ONLY when
 * it is clean AND done — done meaning its branch is gone or PR-merged OR its
 * issue is closed. Dirty-but-done trees and still-active trees are left with a reason, so
 * uncommitted work is never destroyed. Pure — the caller gathers each tree's
 * status and executes the plan.
 *
 * Two guards run before the done test, because a worktree can look done while a
 * worker is inside it:
 *   `issueWip`      the issue is open and carries `sdlc:wip` — a live claim, so
 *                   the tree is in use whatever its branch looks like.
 *   `issueUnknown`  the issue state could not be read — fail closed.
 * `unlanded` only sharpens the LEAVE reason: the branch has nothing beyond the
 * default branch (freshly cut, zero commits) and no merged PR. The caller must
 * NOT report that as `branchGone`: a zero-commit branch is an ancestor of the
 * default branch without ever having been merged.
 *
 * @param {Array<{path,branch,issue,clean,branchGone,issueClosed,issueWip?,issueUnknown?,unlanded?}>} trees
 * @returns {{ remove: Array, leave: Array }} each entry carries a `reason`
 */
export function planWorktreeSweep(trees) {
  const remove = [];
  const leave = [];
  for (const t of trees ?? []) {
    if (t.issueWip) {
      leave.push({ ...t, reason: `in use (issue open with ${WIP_LABEL} — live claim)` });
      continue;
    }
    if (t.issueUnknown) {
      leave.push({ ...t, reason: 'issue state unreadable — not provably done' });
      continue;
    }
    const done = [];
    if (t.branchGone) done.push('branch gone/merged');
    if (t.issueClosed) done.push('issue closed');
    if (done.length === 0) {
      leave.push({
        ...t,
        reason: t.unlanded
          ? `active (branch has no commits beyond ${DEFAULT_BRANCH} and no merged PR, issue open)`
          : 'active (branch present, issue open)',
      });
    } else if (!t.clean) {
      leave.push({ ...t, reason: `dirty — ${done.join(', ')} but uncommitted changes present` });
    } else {
      remove.push({ ...t, reason: done.join(', ') });
    }
  }
  return { remove, leave };
}

/**
 * Digest numbers from a snapshot: per-lane depth, parked/hold lists, and — when
 * a previous snapshot is supplied — the arrivals/departures diff vs last cycle
 * plus per-list parked/hold deltas (so the near-identical parked/hold lists can
 * be reported as "no change" instead of re-listing every cycle). `issues` is
 * `[{ number, labels }]`. `prev` is either the legacy array of last cycle's open
 * issue numbers, or `{ current, parked, hold }` from the persisted state. Pure.
 */
export function computeDigest(issues, prev = null) {
  const prevObj = Array.isArray(prev) ? { current: prev } : prev;
  const prevNumbers = prevObj ? (prevObj.current ?? null) : null;
  const norm = (issues ?? []).map((i) => ({
    number: i.number,
    labels: (i.labels ?? []).map((l) => (typeof l === 'string' ? l : l.name)),
  }));

  const depths = {};
  for (const lane of WORKER_LANES.concat('queued')) depths[lane] = 0;
  const parked = [];
  const hold = [];
  for (const issue of norm) {
    for (const stage of stagesOf(issue.labels)) {
      if (depths[stage] !== undefined) depths[stage] += 1;
    }
    if (issue.labels.includes('sdlc:needs-human')) parked.push(issue.number);
    if (issue.labels.includes('sdlc:hold')) hold.push(issue.number);
  }

  const current = norm.map((i) => i.number);
  let arrivals = null;
  let departures = null;
  if (prevNumbers) {
    const prevSet = new Set(prevNumbers);
    const now = new Set(current);
    arrivals = current.filter((n) => !prevSet.has(n));
    departures = prevNumbers.filter((n) => !now.has(n));
  }

  const diffSet = (prevArr, nowArr) => {
    const p = new Set(prevArr);
    const n = new Set(nowArr);
    const added = nowArr.filter((x) => !p.has(x));
    const removed = prevArr.filter((x) => !n.has(x));
    return { added, removed, changed: added.length > 0 || removed.length > 0 };
  };
  const parkedDelta = prevObj && Array.isArray(prevObj.parked) ? diffSet(prevObj.parked, parked) : null;
  const holdDelta = prevObj && Array.isArray(prevObj.hold) ? diffSet(prevObj.hold, hold) : null;

  return { depths, parked, hold, current, arrivals, departures, parkedDelta, holdDelta };
}

/**
 * The intake close-sweep work-list (intake.md step 0). Pure.
 *
 * Maps recently-CLOSED issues → the open issues they were *blocking* (native
 * `blocking` edges — never a regex over prose) → for each dependent, whether
 * every remaining blocker is now closed (`flip: true`: the readiness cascade
 * candidate) or which blockers still hold it. However an issue closed — a PR's
 * `Closes #n`, a hand close, a dup close — it cascades, because the edge is
 * the record, not the PR. An issue already in `sweptIssues`, one blocking
 * nothing open, or (when `sinceMs` is given) one closed at/before that cutoff
 * is skipped, so the sweep is idempotent and bounded.
 *
 * Since #27 this list is **bookkeeping, not gating**: `computeLanes` already
 * refuses to make a dependent eligible while any blocker is OPEN, so a missed
 * or late sweep can no longer let a blocked item be claimed. What the sweep
 * hands intake is the human-facing residue — the "blocker landed" comment,
 * roadmap readiness lines, body strikethrough — and the label flip when
 * `sdlc deps --apply` is not on the cycle. No I/O and no writes.
 *
 * @param {Array}  closedIssues `[{ number, closedAt, title, blocking:[{number,state}] }]`
 * @param {Array}  openIssues   `[{ number, title, labels: [name]|[{name}], blockedBy:[{number,state}] }]`
 * @param {object} [opts]       `{ sinceMs: number|null, sweptIssues: Array<number> }`
 * @returns {{ items: Array, closedIssues: number[], empty: boolean }}
 */
export function computeSweep(closedIssues, openIssues, { sinceMs = null, sweptIssues = [] } = {}) {
  const swept = new Set((sweptIssues ?? []).map(Number));
  const open = new Map(
    (openIssues ?? []).map((i) => [
      Number(i.number),
      {
        number: Number(i.number),
        title: i.title ?? '',
        labels: (i.labels ?? []).map((l) => (typeof l === 'string' ? l : l.name)),
        blockers: openBlockers(i.blockedBy),
      },
    ]),
  );

  const items = [];
  for (const closed of closedIssues ?? []) {
    if (swept.has(Number(closed.number))) continue;
    if (sinceMs !== null && closed.closedAt && new Date(closed.closedAt).getTime() <= sinceMs) continue;
    // Dependents = the closed issue's OPEN `blocking` targets that are in the
    // open snapshot (a target missing from it closed since — nothing to flip).
    const dependents = normalizeEdges(closed.blocking)
      .filter((e) => e.state === 'OPEN' && open.has(e.number))
      .map((e) => {
        const dep = open.get(e.number);
        return {
          number: dep.number,
          title: dep.title,
          blocked: dep.labels.includes(BLOCKED_LABEL),
          remainingBlockers: dep.blockers,
          flip: dep.blockers.length === 0,
        };
      })
      .sort((a, b) => a.number - b.number);
    if (!dependents.length) continue; // blocked nothing open — nothing to cascade
    items.push({ number: Number(closed.number), closedAt: closed.closedAt ?? null, title: closed.title ?? '', dependents });
  }

  return { items, closedIssues: items.map((it) => it.number), empty: items.length === 0 };
}

/**
 * The next `sweptIssues` marker after an ack (intake.md step 0). Pure.
 *
 * Retains only prior swept issues still present in the fetched closed list
 * (bounds the marker to ≤ the fetch limit) plus every issue closed inside the
 * window. `newlyAcked` is the in-window set not already marked — what this ack
 * adds.
 *
 * @param {Array}  closedIssues `[{ number, closedAt }]`
 * @param {object} [opts]       `{ sinceMs: number|null, sweptIssues: Array<number> }`
 * @returns {{ nextSwept: number[], newlyAcked: number[] }}
 */
export function computeSweepAck(closedIssues, { sinceMs = null, sweptIssues = [] } = {}) {
  const prior = (sweptIssues ?? []).map(Number);
  const fetchedNums = new Set((closedIssues ?? []).map((i) => Number(i.number)));
  const inWindow = (closedIssues ?? [])
    .filter((i) => sinceMs === null || (i.closedAt && new Date(i.closedAt).getTime() > sinceMs))
    .map((i) => Number(i.number));
  const priorSet = new Set(prior);
  const nextSwept = [...new Set([...prior.filter((n) => fetchedNums.has(n)), ...inWindow])];
  const newlyAcked = inWindow.filter((n) => !priorSet.has(n));
  return { nextSwept, newlyAcked };
}

/**
 * Dependency cycles among OPEN issues, from their `blockedBy` edges. Returns
 * each cycle once as its member numbers in traversal order, starting from the
 * lowest member (`[[3, 5, 9]]` = 3 ← 5 ← 9 ← 3). Closed blockers are ignored:
 * a cycle through a closed issue is already broken. Pure.
 */
export function findDependencyCycles(openIssues) {
  const graph = new Map(
    (openIssues ?? []).map((i) => [Number(i.number), openBlockers(i.blockedBy)]),
  );
  const cycles = [];
  const seen = new Set(); // canonical cycle keys
  const visit = (start, node, stack, onStack) => {
    for (const next of graph.get(node) ?? []) {
      if (!graph.has(next)) continue; // blocker not in the open snapshot
      if (next === start) {
        const min = Math.min(...stack);
        const rotated = stack.slice(stack.indexOf(min)).concat(stack.slice(0, stack.indexOf(min)));
        const key = rotated.join('>');
        if (!seen.has(key)) {
          seen.add(key);
          cycles.push(rotated);
        }
        continue;
      }
      if (onStack.has(next) || next < start) continue; // cycles are found from their lowest member
      onStack.add(next);
      stack.push(next);
      visit(start, next, stack, onStack);
      stack.pop();
      onStack.delete(next);
    }
  };
  for (const start of [...graph.keys()].sort((a, b) => a - b)) {
    visit(start, start, [start], new Set([start]));
  }
  return cycles;
}

/**
 * The readiness-label plan + lint findings for one open-issue snapshot
 * (`sdlc deps`, dispatch cycle-prep). Pure.
 *
 * Derived labels, from edge state alone:
 *   any OPEN blocker            → `blocked` (drop `ready`)
 *   edges, all CLOSED           → `ready`   (drop `blocked`)
 *   no edges at all             → neither derived; an existing `blocked` label is
 *                                 AMBIGUOUS (a cross-repo or prose-only block
 *                                 the machine can't see) → lint, never repaired
 *
 * `edits` are the unambiguous auto-repairs (`[{ number, add, remove, reason }]`);
 * `findings` are for the digest (`[{ kind, number, detail }]`): `label-only-blocked`
 * (label, no edge), `cycle` (dependency cycle among open issues). Issues on
 * `sdlc:hold` are still relabeled — readiness is orthogonal to a human keep-off —
 * but that is a label edit only; hold itself is never touched.
 *
 * @param {Array} openIssues `[{ number, labels:[name]|[{name}], blockedBy:[{number,state}] }]`
 * @returns {{ edits: Array, findings: Array, blocked: number[], ready: number[] }}
 */
export function computeDeps(openIssues) {
  const norm = (openIssues ?? []).map((i) => ({
    number: Number(i.number),
    labels: (i.labels ?? []).map((l) => (typeof l === 'string' ? l : l.name)),
    edges: normalizeEdges(i.blockedBy),
    blockers: openBlockers(i.blockedBy),
  }));
  const edits = [];
  const findings = [];
  const blocked = [];
  const ready = [];
  for (const issue of norm.sort((a, b) => a.number - b.number)) {
    const hasBlocked = issue.labels.includes(BLOCKED_LABEL);
    const hasReady = issue.labels.includes(READY_LABEL);
    if (issue.blockers.length > 0) {
      blocked.push(issue.number);
      const add = hasBlocked ? [] : [BLOCKED_LABEL];
      const remove = hasReady ? [READY_LABEL] : [];
      if (add.length || remove.length) {
        edits.push({ number: issue.number, add, remove, reason: `open blocker${issue.blockers.length === 1 ? '' : 's'} #${issue.blockers.join(', #')}` });
      }
    } else if (issue.edges.length > 0) {
      ready.push(issue.number);
      const add = hasReady ? [] : [READY_LABEL];
      const remove = hasBlocked ? [BLOCKED_LABEL] : [];
      if (add.length || remove.length) {
        edits.push({ number: issue.number, add, remove, reason: 'every blocker closed' });
      }
    } else if (hasBlocked) {
      findings.push({
        kind: 'label-only-blocked',
        number: issue.number,
        detail: 'carries `blocked` but has no native dependency edge — add the edge (`sdlc deps --migrate`), or drop the label; a cross-repo block is `sdlc:hold` + prose',
      });
    }
  }
  for (const cycle of findDependencyCycles(norm.map((i) => ({ number: i.number, blockedBy: i.edges })))) {
    findings.push({
      kind: 'cycle',
      number: cycle[0],
      detail: `dependency cycle ${cycle.map((n) => `#${n}`).join(' ← ')} ← #${cycle[0]} — nothing in it can ever become eligible; a human must cut an edge`,
    });
  }
  return { edits, findings, blocked, ready };
}

/**
 * Prose dependency declarations in an issue body, for the one-time migration
 * to native edges (`sdlc deps --migrate`). Pure.
 *
 * Matches only a declaration that STARTS a line (after optional list markers,
 * emphasis, a `**Dependencies:**` label, and a `blocked`/`depends` heading
 * colon) — `Depends on #12`, `- Blocked by: #12, #13`, `**Requires** #12`,
 * `After #12`, `**Dependencies:** Depends on K.3b #161` (a roadmap identifier
 * may sit between the keyword and the `#n`) — so narrative mentions like "None
 * depends on #1337" or "does not depend on #1161" (both real false positives of
 * the old regex-over-bodies sweep) never propose an edge. Self-references are
 * dropped; results are unique, ascending.
 */
export function parseProseDependencies(body, selfNumber = null) {
  const found = new Set();
  const LEAD = /^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:\[[ x]\]\s+)?[*_~`\s]*(?:dependenc(?:y|ies)[*_~`\s]*:?[*_~`\s]*)?(?:depends\s+on|blocked\s+by|blocked\s+on|requires|after)\b[*_~`]*\s*:?\s*(.*)$/i;
  for (const raw of String(body ?? '').split(/\r?\n/)) {
    const m = raw.match(LEAD);
    if (!m) continue;
    // Only the leading run of `#n` references (with separators, each optionally
    // preceded by one identifier token such as `K.3b` or `owner/repo`) counts —
    // "Depends on #12 and the API rework" contributes just #12.
    const refs = m[1].match(/^(?:\s*(?:,|and|&|\/)?\s*(?:[^\s#,]+\s+)?#\d+)+/i);
    if (!refs) continue;
    for (const n of refs[0].match(/#(\d+)/g) ?? []) {
      const num = Number(n.slice(1));
      if (selfNumber != null && num === Number(selfNumber)) continue;
      found.add(num);
    }
  }
  return [...found].sort((a, b) => a - b);
}

/**
 * The migration plan from prose to native edges (`sdlc deps --migrate`). Pure.
 *
 * For every open issue, each prose-declared blocker that is a known issue
 * (open or closed — edges to closed blockers are harmless and make `ready`
 * derivable) and not already a native edge becomes a proposed edge
 * `{ number, blocker, blockerState, blockerId }`; a reference to an unknown
 * number (deleted, transferred, or another repo) is `skipped` with a reason.
 *
 * @param {Array}  openIssues `[{ number, body, blockedBy }]`
 * @param {object} known      `{ [number]: { id, state } }` — every issue the edge could point at
 */
export function planDependencyMigration(openIssues, known = {}) {
  const proposals = [];
  const skipped = [];
  for (const issue of openIssues ?? []) {
    const existing = new Set(normalizeEdges(issue.blockedBy).map((e) => e.number));
    for (const blocker of parseProseDependencies(issue.body, issue.number)) {
      if (existing.has(blocker)) continue; // already native — nothing to migrate
      const target = known?.[blocker];
      if (!target) {
        skipped.push({ number: Number(issue.number), blocker, reason: 'not an issue in this repo (deleted, transferred, or cross-repo — native edges are per-repo)' });
        continue;
      }
      proposals.push({ number: Number(issue.number), blocker, blockerState: target.state ?? null, blockerId: target.id ?? null });
    }
  }
  return { proposals, skipped };
}

/**
 * Stages a conflicting-PR issue is bounced back to `build` from. A PR only
 * exists once ship opens it, so a still-labelled issue with an open conflicting
 * PR was bounced back into the pipeline; verify/audit/ship all return to build,
 * where conflict resolution lives (dispatch step 0a.3). A post-ship *stageless*
 * issue (terminal ADVANCE dropped stage:ship) gets the nudge comment only.
 */
export const CONFLICT_BOUNCE_STAGES = ['verify', 'audit', 'ship'];

/** The fixed conflict-nudge comment body (deterministic template — no judgment). */
export function conflictCommentBody(branch) {
  const ref = safeRef(branch);
  return `sdlc-dispatch: branch ${ref} conflicts with ${DEFAULT_BRANCH} — needs a merge`;
}

/**
 * Why a conflicting PR may not drive conflict-scan writes (#17), or null when it
 * may: it must come from this repository (`isCrossRepository === false`) and its
 * author must be trusted by the same rule as issues. Fails closed on missing
 * data. `pr` is `{ isCrossRepository, author, authorAssociation, trustError }`. Pure.
 */
export function conflictPrRefusal(pr) {
  if (pr?.isCrossRepository !== false) return 'PR is from a fork (cross-repository); ignored';
  if (pr?.trustError) return "could not read the PR author's trust; ignored";
  if (!isTrustedAssociation(pr?.authorAssociation)) {
    return `PR author ${formatAuthorTrust(pr?.author, pr?.authorAssociation)}; ignored`;
  }
  return null;
}

/**
 * Deterministic conflict-scan plan (dispatch step 0a.3). Pure.
 *
 *   `prs`           `[{ number, headRefName, baseRefName, mergeable, linkedIssues:[num],
 *                   isCrossRepository, author, authorAssociation, trustError }]`
 *   `issueInfo`     `{ [number]: { state, labels:[name],
 *                   comments:[{ body, createdAt, authorAssociation }] } }`
 *   `baseUpdatedAt` the base branch's tip commit ISO time — a conflict comment at
 *                   or after it counts as already-posted-since-the-last-base-change
 *                   (idempotency); null disables the watermark (any prior comment
 *                   suppresses).
 *   `baseBranch`    only PRs targeting this branch are considered (default DEFAULT_BRANCH).
 *
 * For each open CONFLICTING PR into `baseBranch`, and each linked issue that is
 * open and not wip/needs-human/hold, plan the fixed conflict comment (unless one
 * already exists since the last base-branch update) and, when the issue sits in
 * verify/audit/ship, a bounce back to build. Never plans any PR mutation. A fork
 * PR or one by an untrusted author plans nothing (`conflictPrRefusal`, #17): its
 * `Closes #N` must not let a stranger bounce an issue.
 */
export function planConflictScan(prs, issueInfo = {}, baseUpdatedAt = null, baseBranch = DEFAULT_BRANCH) {
  const watermark = baseUpdatedAt ? new Date(baseUpdatedAt).getTime() : null;
  const actions = [];
  const skipped = [];
  for (const pr of prs ?? []) {
    if (pr.baseRefName && pr.baseRefName !== baseBranch) continue;
    if (pr.mergeable !== 'CONFLICTING') continue;
    const refusal = conflictPrRefusal(pr);
    if (refusal) {
      skipped.push({ pr: pr.number, reason: refusal });
      continue;
    }
    const branch = safeRef(pr.headRefName);
    const linked = pr.linkedIssues ?? [];
    if (linked.length === 0) {
      skipped.push({ pr: pr.number, reason: 'no linked issue' });
      continue;
    }
    for (const num of linked) {
      const info = issueInfo?.[num];
      if (!info || info.state === 'CLOSED') {
        skipped.push({ pr: pr.number, issue: num, reason: 'linked issue closed or not found' });
        continue;
      }
      const labels = info.labels ?? [];
      if (labels.includes(WIP_LABEL) || PARK_LABELS.some((p) => labels.includes(p))) {
        skipped.push({ pr: pr.number, issue: num, reason: 'issue is wip/needs-human/hold' });
        continue;
      }
      const body = conflictCommentBody(branch);
      // Only a trusted author's copy counts (#17): a stranger pasting the nudge
      // text must not suppress the real one.
      const alreadyPosted = (info.comments ?? []).some(
        (c) =>
          isTrustedComment(c) &&
          (c.body ?? '').startsWith(body) &&
          (watermark === null || new Date(c.createdAt).getTime() >= watermark),
      );
      if (alreadyPosted) {
        skipped.push({
          pr: pr.number,
          issue: num,
          reason: `conflict comment already posted since last ${baseBranch} update`,
        });
        continue;
      }
      let stage = null;
      try {
        stage = currentStage(labels);
      } catch {
        stage = null; // post-ship stageless (or corrupt) — comment only, never guess a stage
      }
      const advanceTo = CONFLICT_BOUNCE_STAGES.includes(stage) ? 'build' : null;
      actions.push({ pr: pr.number, issue: num, branch, comment: body, stage, advanceTo });
    }
  }
  return { actions, skipped };
}

// --- Duplicate-candidate scoring ------------------------------------------------

/**
 * Common words carrying no discriminating signal — dropped from a dup-check
 * query so a phrase like "add a bar to the menu" scores on {add, bar, menu},
 * not on {a, to, the}.
 */
export const DUP_STOPWORDS = new Set([
  'a', 'an', 'and', 'or', 'of', 'to', 'in', 'on', 'for', 'is', 'it', 'with',
  'by', 'as', 'at', 'be', 'this', 'that', 'from', 'into', 'over', 'per', 'the',
  'when', 'via', 'not', 'no', 'so', 'if', 'but', 'are', 'was', 'has', 'can',
]);

/** Lowercase alphanumeric tokens of a string (defensive over null/undefined). */
export function dupTokens(text) {
  return String(text ?? '').toLowerCase().match(/[a-z0-9]+/g) ?? [];
}

/** The de-duplicated, meaningful (non-stopword, length ≥ 2) terms of a query. */
export function dupQueryTerms(query) {
  return [...new Set(dupTokens(query).filter((t) => t.length >= 2 && !DUP_STOPWORDS.has(t)))];
}

/**
 * Rank open issues by keyword overlap with a query — the deterministic dup-check
 * baseline (a semantic backend is a deferred phase 2). Judgment (is it REALLY a
 * dup) stays with the caller; this only supplies the candidate set. Pure — the
 * caller injects the open-issue snapshot.
 *
 *   `query`   free-text title/keywords.
 *   `issues`  `[{ number, title, body, labels }]` (labels: name-strings or {name}).
 *   `opts`    { titleWeight=3, bodyWeight=1, labelWeight=1, limit=10, exclude=null }.
 *
 * Per query term: a title hit scores `titleWeight`, else a body hit scores
 * `bodyWeight`; a label hit adds `labelWeight` on top (a hint, not a substitute).
 * Ranked by descending score, then ascending issue number (stable + deterministic).
 * Zero-score issues drop out. `exclude` omits one issue (e.g. the query's own).
 */
export function scoreDupCandidates(query, issues, opts = {}) {
  const { titleWeight = 3, bodyWeight = 1, labelWeight = 1, limit = 10, exclude = null } = opts;
  const terms = dupQueryTerms(query);
  if (terms.length === 0) return [];
  const excludeNum = exclude == null || exclude === '' ? null : Number(String(exclude).replace(/^#/, ''));
  const scored = [];
  for (const issue of issues ?? []) {
    if (excludeNum != null && Number(issue.number) === excludeNum) continue;
    const titleSet = new Set(dupTokens(issue.title));
    const bodySet = new Set(dupTokens(issue.body));
    const labelSet = new Set(
      (issue.labels ?? []).flatMap((l) => dupTokens(typeof l === 'string' ? l : l?.name)),
    );
    let score = 0;
    const hits = [];
    for (const term of terms) {
      let termScore = 0;
      if (titleSet.has(term)) termScore += titleWeight;
      else if (bodySet.has(term)) termScore += bodyWeight;
      if (labelSet.has(term)) termScore += labelWeight;
      if (termScore > 0) {
        score += termScore;
        hits.push(term);
      }
    }
    if (score > 0) scored.push({ number: Number(issue.number), title: issue.title ?? '', score, hits });
  }
  scored.sort((a, b) => b.score - a.score || a.number - b.number);
  return limit && limit > 0 ? scored.slice(0, limit) : scored;
}

// --- I/O boundary: gh / git executors (injectable for tests) -------------------

// 64 MB buffer: a GraphQL page of 100 issues with bodies can exceed Node's 1 MB
// default, which kills the child with SIGTERM and no useful error.
const defaultGh = (args) => execFileSync('gh', args, { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
const defaultGit = (args) => execFileSync('git', args, { encoding: 'utf8' });
/**
 * npm's own CLI entrypoint next to the running node, when it is there. Running
 * `node <npm-cli.js>` needs no shell at all — which matters on Windows, where
 * Node refuses to `execFileSync` a `.cmd` shim without `shell: true`
 * (EINVAL, the CVE-2024-27980 hardening). Null when npm is installed elsewhere.
 */
function npmCliEntry() {
  const candidate = path.join(path.dirname(process.execPath), 'node_modules', 'npm', 'bin', 'npm-cli.js');
  return fs.existsSync(candidate) ? candidate : null;
}

// Prefer the shell-free `node npm-cli.js` form; fall back to the platform shim.
// The fallback's argv is a fixed literal array with no interpolation, so
// `shell: true` adds no quoting surface — only a way to run the `.cmd`.
const defaultNpm = (args, opts = {}) => {
  const cli = npmCliEntry();
  if (cli) return execFileSync(process.execPath, [cli, ...args], { encoding: 'utf8', ...opts });
  const win = process.platform === 'win32';
  return execFileSync(win ? 'npm.cmd' : 'npm', args, { encoding: 'utf8', shell: win, ...opts });
};

/** Fetch an issue's label names via gh. */
function fetchLabelNames(gh, issue) {
  const out = gh(['issue', 'view', String(issue), '--json', 'labels', '--jq', '.labels[].name']);
  return out
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function requireIssue(issue) {
  if (!issue || !/^#?\d+$/.test(String(issue))) {
    throw new SdlcError(`expected an issue number, got "${issue ?? ''}"`);
  }
  return String(issue).replace(/^#/, '');
}

/** The validated `--issue <N>` focus filter from args, or null when absent. */
function parseFocusIssue(args) {
  const idx = args.indexOf('--issue');
  return idx >= 0 ? requireIssue(args[idx + 1]) : null;
}

/** One open-issue snapshot that serves a whole cycle (Step 0). */
function snapshotOpenIssues(gh, fields = 'number,labels,createdAt,title') {
  return JSON.parse(gh(['issue', 'list', '--state', 'open', '--json', fields, '--limit', '200']));
}

/**
 * The GraphQL issue query behind every dependency-aware command: one call per
 * page of 100 returns, for every issue in `states`, its native `blockedBy` /
 * `blocking` edges WITH each edge's state — the only way to read dependencies
 * in bulk (`gh issue list --search blocked-by:` returned nothing in the #27
 * demo; the REST `/dependencies` endpoints are per-issue). `databaseId` is the
 * numeric id the REST edge-write endpoint wants (`-F issue_id=`), which is NOT
 * the issue number. `authorAssociation` carries the author-trust gate (#17) at
 * no extra call: `gh issue list --json` cannot return it.
 */
const issueGraphQuery = (withBody) => `query($owner:String!,$name:String!,$states:[IssueState!],$after:String){
  repository(owner:$owner,name:$name){
    issues(states:$states, first:100, after:$after, orderBy:{field:UPDATED_AT,direction:DESC}){
      pageInfo{hasNextPage endCursor}
      nodes{ number databaseId title state closedAt createdAt updatedAt${withBody ? ' body' : ''}
        authorAssociation author{login}
        labels(first:50){nodes{name}}
        blockedBy(first:50){nodes{number state}}
        blocking(first:50){nodes{number state}} }
    }
  }
}`;

/**
 * Fetch issues + native dependency edges via GraphQL, paginated. Returns
 * `[{ number, id, title, state, closedAt, createdAt, updatedAt, body,
 * authorAssociation, author, labels:[name],
 * blockedBy:[{number,state}], blocking:[{number,state}] }]`. `stopWhen(issue)`
 * ends pagination early (issues arrive newest-updated first, so a time cutoff
 * on `updatedAt` — which is ≥ `closedAt` — bounds the closed-issue fetch).
 * Bodies are requested only with `withBody` (the migration parser needs them;
 * a page of 100 long bodies runs to megabytes, so nothing else asks).
 */
function fetchIssueGraph(gh, states, { stopWhen = null, maxPages = 20, withBody = false } = {}) {
  const issues = [];
  let after = null;
  for (let page = 0; page < maxPages; page += 1) {
    const args = ['api', 'graphql', '-f', `query=${issueGraphQuery(withBody)}`, '-F', 'owner={owner}', '-F', 'name={repo}', '-f', `states=${states}`];
    if (after) args.push('-f', `after=${after}`);
    const data = JSON.parse(gh(args));
    const conn = data?.data?.repository?.issues;
    if (!conn) {
      throw new SdlcError(`dependency query returned no repository.issues (${JSON.stringify(data?.errors ?? data).slice(0, 200)})`, {
        next: "retry; if it persists, check `gh` >= 2.86 and the token's repo scope.",
      });
    }
    let stop = false;
    for (const n of conn.nodes ?? []) {
      const issue = {
        number: n.number,
        id: n.databaseId ?? null,
        title: n.title ?? '',
        state: n.state,
        closedAt: n.closedAt ?? null,
        createdAt: n.createdAt ?? null,
        updatedAt: n.updatedAt ?? null,
        body: n.body ?? '',
        authorAssociation: n.authorAssociation ?? null,
        author: n.author?.login ?? null,
        labels: (n.labels?.nodes ?? []).map((l) => l.name),
        blockedBy: normalizeEdges(n.blockedBy),
        blocking: normalizeEdges(n.blocking),
      };
      if (stopWhen && stopWhen(issue)) {
        stop = true;
        break;
      }
      issues.push(issue);
    }
    if (stop || !conn.pageInfo?.hasNextPage) break;
    after = conn.pageInfo.endCursor;
  }
  return issues;
}

/**
 * The open-issue snapshot for lane eligibility (`lanes`, `claim --next`,
 * `cycle-prep`): the `gh issue list` snapshot with each issue's native
 * `blockedBy` edges merged in from one GraphQL pass. If the edge query fails
 * (an old `gh`, a token without the scope, a GraphQL outage) the snapshot is
 * returned WITHOUT edges and the failure is logged loudly — eligibility then
 * degrades to the pre-#27 label-only gate for this cycle rather than aborting
 * dispatch, and the report says so.
 *
 * The same pass carries each issue's `authorAssociation` (#17). Trust fails
 * closed: when the query fails, or an issue is missing from its result, the
 * issue has no association and is untrusted — only `sdlc:vouched` issues stay
 * eligible.
 */
function snapshotOpenIssuesWithDeps(gh, log = () => {}, fields = 'number,labels,createdAt,title') {
  const snapshot = snapshotOpenIssues(gh, fields);
  let graph;
  try {
    graph = new Map(fetchIssueGraph(gh, 'OPEN').map((i) => [Number(i.number), i]));
  } catch (err) {
    log(`deps: edge query FAILED (${String(err.message).split('\n')[0]}) — blocked gate NOT applied this cycle; eligibility is label-only`);
    log(`trust: author associations unavailable — only ${VOUCHED_LABEL} issues are eligible`);
    return snapshot.map((i) => ({ ...i, authorAssociation: null }));
  }
  return snapshot.map((i) => {
    const g = graph.get(Number(i.number));
    return { ...i, blockedBy: g?.blockedBy ?? [], authorAssociation: g?.authorAssociation ?? null };
  });
}

/** Human-readable lock age. */
function fmtAge(ms) {
  const h = Math.floor(ms / 3600000);
  const m = Math.floor((ms % 3600000) / 60000);
  return h > 0 ? `${h}h${m}m` : `${m}m`;
}

/** The jq projection behind `fetchLockComments` (one shape for every comment reader). */
const COMMENTS_JQ =
  '[.comments[] | {body: .body, createdAt: .createdAt, author: .author.login, '
  + 'authorAssociation: .authorAssociation}]';

/**
 * An issue's comments as `[{ body, createdAt, author, authorAssociation }]`
 * (chronological). Every marker parser filters on `authorAssociation` (#17).
 */
function fetchLockComments(gh, issue) {
  const args = ['issue', 'view', String(issue), '--json', 'comments', '--jq', COMMENTS_JQ];
  return JSON.parse(gh(args));
}

/**
 * One issue's author trust, labels and body, via REST (`gh issue view --json`
 * cannot return `authorAssociation`). Returns `{ number, state, title, body,
 * author, authorAssociation, labels:[name], pullRequest }`; `state` is
 * upper-cased to match GraphQL. Throws on any fetch/parse failure — callers
 * that gate on it treat that as untrusted.
 */
function fetchIssueTrust(gh, issue) {
  const raw = JSON.parse(gh([
    'api', `repos/{owner}/{repo}/issues/${issue}`, '--jq',
    '{number: .number, state: .state, title: .title, body: .body, author: .user.login, '
      + 'authorAssociation: .author_association, labels: [.labels[].name], '
      + 'pullRequest: (.pull_request != null)}',
  ]));
  if (!raw || typeof raw !== 'object') throw new Error('empty issue payload');
  return {
    number: raw.number,
    state: String(raw.state ?? '').toUpperCase(),
    title: raw.title ?? '',
    body: raw.body ?? '',
    author: raw.author ?? null,
    authorAssociation: raw.authorAssociation ?? null,
    labels: Array.isArray(raw.labels) ? raw.labels : [],
    pullRequest: raw.pullRequest === true,
  };
}

const NEXT_UNTRUSTED =
  'leave this issue alone: do not claim it, label it or act on its text. Only a human with '
  + `triage rights may add ${VOUCHED_LABEL} after reading it; never add it yourself.`;

/**
 * Fetch an issue's trust and refuse (SdlcError) unless its author is trusted or
 * it carries `sdlc:vouched`. A failed fetch refuses too: unknown trust is
 * untrusted. Returns the fetched info for the caller's own checks.
 */
function requireTrustedIssue(gh, issue, op) {
  let info;
  try {
    info = fetchIssueTrust(gh, issue);
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    throw new SdlcError(`${op} refused: could not read author trust for #${issue} (${why})`, {
      next: `retry; if it persists, check \`gh\` auth. ${NEXT_UNTRUSTED}`,
    });
  }
  if (!isIssueTrusted(info)) {
    const who = formatAuthorTrust(info.author, info.authorAssociation);
    throw new SdlcError(`${op} refused: #${issue} is by ${who} and is not ${VOUCHED_LABEL}`, {
      next: NEXT_UNTRUSTED,
    });
  }
  return info;
}

/**
 * The claim-verify boundary for an issue: the newest `sdlc:wip` unlabeled
 * timeline event. Unavailable → null, which degrades safe (planClaimVerify
 * falls back to the outcome-marker settle signal alone).
 */
function fetchClaimBoundary(gh, issue) {
  try {
    const timeline = JSON.parse(
      gh(['api', `repos/{owner}/{repo}/issues/${issue}/timeline`, '--paginate']),
    );
    return lastUnlabeledAt(timeline, WIP_LABEL);
  } catch {
    return null;
  }
}

/** An issue's `/timeline` events; throws unless they parse to a list. */
function fetchTimeline(gh, issue) {
  const events = JSON.parse(
    gh(['api', `repos/{owner}/{repo}/issues/${issue}/timeline`, '--paginate']),
  );
  if (!Array.isArray(events)) throw new Error('timeline is not a list');
  return events;
}

/**
 * The live lock owner of an issue (`liveClaimOwner`, null = none) from its
 * comments, read now, and its timeline `events`. Unlike `fetchClaimBoundary`
 * nothing degrades: any read failure throws, so a caller fails closed (#62).
 */
function fetchLiveOwner(gh, issue, events) {
  if (!Array.isArray(events)) throw new Error('timeline unavailable');
  const comments = fetchLockComments(gh, issue);
  if (!Array.isArray(comments)) throw new Error('comments are not a list');
  return liveClaimOwner(comments, lastUnlabeledAt(events, WIP_LABEL));
}

/**
 * A report line's owner note, `owner <run-id>` or `owner unknown` (no trusted
 * live claim, or a read failed). `events` is the timeline the caller already
 * read, null if that read failed, or omitted to read it here.
 */
function ownerNote(gh, issue, events) {
  try {
    const tl = events === undefined ? fetchTimeline(gh, issue) : events;
    return `owner ${formatOwner(fetchLiveOwner(gh, issue, tl))}`;
  } catch {
    return 'owner unknown';
  }
}

/**
 * README CLAIM step 3: on a lost race, only the loser's own claim comment may
 * be edited to note `superseded` — the winner's claim and the label stay
 * untouched. Cosmetic: losing cleanly matters more than the note.
 */
function markClaimSuperseded(gh, commentUrl, runId, lane) {
  const own = String(commentUrl ?? '').match(/issuecomment-(\d+)/);
  if (!own) return;
  try {
    gh(['api', '-X', 'PATCH', `repos/{owner}/{repo}/issues/comments/${own[1]}`, '-f', `body=sdlc:claim ${runId} ${lane} (superseded)`]);
  } catch {
    // cosmetic — losing cleanly matters more than the note
  }
}

// --- Commands ------------------------------------------------------------------

/** Shared success report for a won claim (single or --next). */
function reportClaim(git, log, issue, runId, lane) {
  const branch = git(['rev-parse', '--abbrev-ref', 'HEAD']).trim();
  const status = git(['status', '--short']).trimEnd();
  log(runId ? `claimed #${issue} (+${WIP_LABEL}, claim ${runId} ${lane})` : `claimed #${issue} (+${WIP_LABEL})`);
  log(`branch: ${branch}`);
  log(status ? `status:\n${status}` : 'status: clean');
}

/**
 * `sdlc claim --next <lane> <run-id>`: let the CLI pick the next eligible issue
 * for the lane (same ordering as `computeLanes()` / the worker CLAIM rule) and
 * claim it atomically with the same `--verify` race check as a single claim.
 * On a lost race it retries the next eligible item; an empty lane exits non-zero
 * with `idle` so a worker can pass straight through.
 */
function cmdClaimNext(args, nextIdx, { gh, git, log }) {
  const lane = args[nextIdx + 1];
  // Everything that is neither the --next flag, its lane value, nor another
  // flag is positional; the sole positional is the run-id.
  const positional = args.filter((a, i) => i !== nextIdx && i !== nextIdx + 1 && !a.startsWith('--'));
  const runId = positional[0];
  if (!lane || lane.startsWith('--')) {
    throw new SdlcError('claim --next requires a lane and run-id: sdlc claim --next <lane> <run-id>');
  }
  if (!runId) {
    throw new SdlcError('claim --next requires a run-id: sdlc claim --next <lane> <run-id>');
  }
  if (!WORKER_LANES.includes(lane)) {
    throw new SdlcError(`unknown lane "${lane}" (valid: ${WORKER_LANES.join(', ')})`, { next: NEXT_PICK_LISTED });
  }

  const { lanes } = computeLanes(snapshotOpenIssuesWithDeps(gh, log));
  const eligible = lanes[lane]?.eligible ?? [];
  if (eligible.length === 0) {
    log(`claim --next ${lane}: idle — no eligible issues.`);
    process.exitCode = 1;
    return;
  }

  for (const number of eligible) {
    const issue = String(number);
    gh(['issue', 'edit', issue, '--add-label', WIP_LABEL]);
    const myCommentUrl = String(gh(['issue', 'comment', issue, '--body', `sdlc:claim ${runId} ${lane}`]) ?? '').trim();
    const result = planClaimVerify(fetchLockComments(gh, issue), runId, fetchClaimBoundary(gh, issue));
    if (result.won) {
      log(`claim: verified — ${runId} owns #${issue}.`);
      reportClaim(git, log, issue, runId, lane);
      return;
    }
    // Lost this one: leave the winner's label untouched, mark our own losing
    // claim superseded, and try the next eligible item (README CLAIM step 2).
    markClaimSuperseded(gh, myCommentUrl, runId, lane);
    log(`claim: LOST race on #${issue} to ${result.winner ?? '(unknown)'} — trying next eligible.`);
  }
  log(`claim --next ${lane}: idle — every eligible issue lost to a concurrent claim.`);
  process.exitCode = 1;
}

function cmdClaim(args, { gh, git, log }) {
  const nextIdx = args.indexOf('--next');
  if (nextIdx >= 0) {
    cmdClaimNext(args, nextIdx, { gh, git, log });
    return;
  }
  const verify = args.includes('--verify');
  const positional = args.filter((a) => a !== '--verify');
  const issue = requireIssue(positional[0]);
  const runId = positional[1];
  const lane = positional[2];
  if (runId && !lane) {
    throw new SdlcError('claim with a run-id also requires a lane: sdlc claim <issue> <run-id> <lane>');
  }
  if (verify && !runId) {
    throw new SdlcError('--verify requires a run-id + lane: sdlc claim <issue> <run-id> <lane> --verify');
  }
  // Author-trust gate (#17), before any write: an explicit issue number must
  // not bypass the eligibility rule `claim --next` applies.
  requireTrustedIssue(gh, issue, 'claim');
  gh(['issue', 'edit', issue, '--add-label', WIP_LABEL]);
  let myCommentUrl = null;
  if (runId) {
    // The label is the visibility signal; this comment is the ownership record
    // and race tiebreaker (see sdlc/README.md CLAIM).
    myCommentUrl = String(gh(['issue', 'comment', issue, '--body', `sdlc:claim ${runId} ${lane}`]) ?? '').trim();
  }
  if (verify) {
    const result = planClaimVerify(fetchLockComments(gh, issue), runId, fetchClaimBoundary(gh, issue));
    if (!result.won) {
      markClaimSuperseded(gh, myCommentUrl, runId, lane);
      log(`claim: LOST race on #${issue} to ${result.winner ?? '(unknown)'} — leave the label, pick the next item.`);
      process.exitCode = 1;
      return;
    }
    log(`claim: verified — ${runId} owns #${issue}.`);
  }
  reportClaim(git, log, issue, runId, lane);
}

function cmdEmit(args, { gh, log }) {
  const toIdx = args.indexOf('--to');
  const bodyIdx = args.indexOf('--body');
  const bodyFileIdx = args.indexOf('--body-file');
  const toStage = toIdx >= 0 ? args[toIdx + 1] : null;
  const bodyText = bodyIdx >= 0 ? args[bodyIdx + 1] : null;
  const bodyFile = bodyFileIdx >= 0 ? args[bodyFileIdx + 1] : null;
  const flagValueIdx = new Set(
    [toIdx, bodyIdx, bodyFileIdx].filter((i) => i >= 0).map((i) => i + 1),
  );
  const positional = args.filter((a, i) => !a.startsWith('--') && !flagValueIdx.has(i));
  const issue = requireIssue(positional[0]);
  const runId = positional[1];
  const outcome = positional[2];
  if (!runId || !outcome) {
    throw new SdlcError('emit requires a run-id and outcome: sdlc emit <issue> <run-id> <outcome> [--to <stage>] [--body <text>|--body-file <file>]');
  }
  if (bodyText !== null && bodyFile !== null) {
    throw new SdlcError('emit takes --body or --body-file, not both');
  }

  // Ownership: only the live claim's winner may settle it. A worker that lost
  // its race (or whose claim was already settled/reaped) must not emit.
  const verdict = planClaimVerify(fetchLockComments(gh, issue), runId, fetchClaimBoundary(gh, issue));
  if (!verdict.won) {
    throw new SdlcError(
      verdict.reason === 'own claim not found'
        ? `emit refused: no live sdlc:claim for ${runId} on #${issue} (already settled or never claimed)`
        : `emit refused: #${issue} is owned by ${verdict.winner}, not ${runId}`,
      {
        next:
          verdict.reason === 'own claim not found'
            ? 'you hold no live claim: do not emit and do not touch labels; end the pass with no emit owed.'
            : "another run owns this issue: do not emit and do not touch its labels or the winner's claim; move to the next item.",
      },
    );
  }

  const labels = fetchLabelNames(gh, issue);
  const plan = planEmit(labels, outcome, toStage);

  // The marker comment precedes the label edit that releases the lock: it is
  // the completion record claim --verify keys off. If that edit then fails,
  // heal reports STALLED but no later claimer can falsely lose to this (now
  // settled) claim.
  const body = bodyFile ? fs.readFileSync(bodyFile, 'utf8') : (bodyText ?? '');
  const marker = `sdlc:emit ${runId} ${outcome}${toStage ? ` → stage:${toStage}` : ''}`;

  // Ship's terminal ADVANCE (#61): add sdlc:shipped on its own, before anything
  // else, so a missing label refuses the emit with nothing written (the claim
  // stays live and the emit can be rerun). Never a stage-less, unmarked issue.
  const preAdd = plan.addLabels.filter((l) => l === SHIPPED_LABEL);
  if (preAdd.length) {
    try {
      gh(['issue', 'edit', issue, '--add-label', SHIPPED_LABEL]);
    } catch (err) {
      const why = String(err.message).split('\n')[0];
      throw new SdlcError(`emit refused: could not add ${SHIPPED_LABEL} to #${issue} (${why})`, {
        next: `the ${SHIPPED_LABEL} label is probably missing: create it with its \`gh label `
          + 'create` line in sdlc/bindings/gh-issue/labels.md, then rerun this emit unchanged '
          + '(nothing was written); a worker that cannot do that PARKs for a human.',
      });
    }
  }
  gh(['issue', 'comment', issue, '--body', body ? `${marker}\n\n${body}` : marker]);

  const addLater = plan.addLabels.filter((l) => !preAdd.includes(l));
  if (plan.removeLabels.length || addLater.length) {
    const editArgs = ['issue', 'edit', issue];
    for (const label of plan.removeLabels) editArgs.push('--remove-label', label);
    for (const label of addLater) editArgs.push('--add-label', label);
    gh(editArgs);
  }
  if (plan.close) {
    gh(['issue', 'close', issue]);
  }
  const labelNote = [
    plan.removeLabels.length ? `removed ${plan.removeLabels.join(', ')}` : null,
    plan.addLabels.length ? `added ${plan.addLabels.join(', ')}` : null,
    plan.close ? 'closed' : null,
  ].filter(Boolean).join('; ');
  log(`emit: #${issue} ${outcome}${toStage ? ` → stage:${toStage}` : ''} (${labelNote || 'no label change'})`);
}

function cmdAdvance(args, { gh, log }) {
  const issue = requireIssue(args[0]);
  const toStage = args[1];
  if (!toStage) {
    throw new SdlcError('advance requires a target stage: sdlc advance <issue> <to-stage>');
  }
  const labels = fetchLabelNames(gh, issue);
  const plan = planAdvance(labels, toStage);
  const editArgs = ['issue', 'edit', issue];
  for (const label of plan.removeLabels) {
    editArgs.push('--remove-label', label);
  }
  for (const label of plan.addLabels) {
    editArgs.push('--add-label', label);
  }
  gh(editArgs);
  log(`#${issue}: stage:${plan.from} → stage:${plan.to} (removed ${plan.removeLabels.join(', ')})`);
}

/**
 * `sdlc stage-repair <issue>`: dispatch Step 0b's zero-stage repair — add
 * `stage:intake`, verify-before-write against live labels and author trust.
 * Refuses (SdlcError) an issue whose author is untrusted and that is not
 * `sdlc:vouched` (#17), one on `sdlc:hold`, one carrying `sdlc:shipped` (#61),
 * a closed issue or a pull request,
 * and an issue with two or more stage labels (that is a park, not a repair).
 * An issue that already carries exactly one stage label was repaired by
 * another run since the snapshot: a logged no-op, exit 0.
 */
function cmdStageRepair(args, { gh, log }) {
  const issue = requireIssue(args[0]);
  const info = requireTrustedIssue(gh, issue, 'stage-repair');
  if (info.pullRequest) {
    throw new SdlcError(`stage-repair refused: #${issue} is a pull request, not an issue`);
  }
  if (info.state !== 'OPEN') {
    throw new SdlcError(`stage-repair refused: #${issue} is not open`, {
      next: 'nothing to repair: record it for the digest and move on.',
    });
  }
  const stages = stagesOf(info.labels);
  if (stages.length === 1) {
    log(`stage-repair: #${issue} skipped — already stage:${stages[0]} (repaired since snapshot)`);
    return;
  }
  if (stages.length > 1) {
    const list = stages.map((s) => `stage:${s}`).join(', ');
    throw new SdlcError(`stage-repair refused: #${issue} has multiple stage labels (${list})`, {
      next: 'park it for a human (dispatch Step 0b); never pick a stage.',
    });
  }
  if (info.labels.includes('sdlc:hold')) {
    throw new SdlcError(`stage-repair refused: #${issue} is on sdlc:hold`, {
      next: 'leave it alone: a held issue is not enrolled.',
    });
  }
  if (info.labels.includes(SHIPPED_LABEL)) {
    const why = `carries ${SHIPPED_LABEL} (awaiting merge)`;
    throw new SdlcError(`stage-repair refused: #${issue} ${why}`, {
      next: `leave it alone: a shipped issue is not enrolled; a human removes ${SHIPPED_LABEL} `
        + 'if the PR needs rework or was closed unmerged.',
    });
  }
  gh(['issue', 'edit', issue, '--add-label', 'stage:intake']);
  log(`stage-repair: #${issue} added stage:intake`);
}

function cmdContext(args, { gh, git, log }) {
  const issue = requireIssue(args[0]);
  const branch = git(['rev-parse', '--abbrev-ref', 'HEAD']).trim();
  const status = git(['status', '--short']).trimEnd();
  const view = JSON.parse(
    gh(['issue', 'view', issue, '--json', 'number,title,state,labels']),
  );
  const labels = (view.labels ?? []).map((l) => l.name);
  const prs = JSON.parse(gh(['pr', 'list', '--head', branch, '--json', 'number,title,state']));

  log(`#${view.number} [${view.state}] ${oneLine(view.title)}`);
  log(`stage: ${labels.find((n) => n.startsWith('stage:')) ?? '(none)'}`);
  const flags = labels.filter((n) => n.startsWith('sdlc:') || n.startsWith('priority:'));
  log(`labels: ${flags.length ? flags.join(', ') : '(none relevant)'}`);
  log(`branch: ${branch}`);
  log(status ? `status:\n${status}` : 'status: clean');
  if (prs.length) {
    log(`prs (head ${branch}): ${prs.map((p) => `#${p.number} [${p.state}]`).join(', ')}`);
  } else {
    log(`prs (head ${branch}): none`);
  }
  // Advisory only (core bounce cap): never fail a worker's context step over it.
  try {
    const bounces = summarizeBounces(fetchLockComments(gh, issue));
    log(bounces.length
      ? `bounces: ${bounces.map((b) => `${b.from}→${b.to} ×${b.count}`).join(', ')}`
      : 'bounces: none');
  } catch {
    log('bounces: unavailable');
  }
}

/** Every line-break form a reader might render as a new line. */
const LINE_BREAK = /\r\n|[\n\r\u0085\u2028\u2029]/;
/**
 * C0/C1 controls, bidi overrides and isolates, the implicit direction marks (LRM, RLM,
 * ALM) and the invisible zero-width space and BOM: masked so issue text can't restyle,
 * reorder or hide part of the report.
 */
const CONTROL_CHARS = new RegExp(
  '[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069'
  + '\u200b\u200e\u200f\u061c\ufeff]',
  'g',
);

/** Untrusted-by-default text flattened to one safe line. Pure. */
function oneLine(text) {
  return String(text ?? '').split(LINE_BREAK).join(' ').replace(CONTROL_CHARS, '?');
}

/**
 * Quote issue or comment text for `sdlc thread`: every line is prefixed
 * `| ` (an empty line is a bare `|`) and control characters are masked, so
 * quoted text can never produce an unprefixed line — it cannot forge a
 * comment header or a trust annotation. Pure.
 */
export function quoteBlock(text) {
  return String(text ?? '')
    .split(LINE_BREAK)
    .map((l) => `| ${l.replace(CONTROL_CHARS, '?')}`.trimEnd());
}

/**
 * The `sdlc thread` report (#17): an issue's title, body and comments, each
 * with its author's trust status. Text from an untrusted author is withheld —
 * replaced by a one-line `[withheld: …]` placeholder naming the author — except
 * the title and body of an issue carrying `sdlc:vouched` (a human vouched for
 * the issue, never for its comments). Every shown text line is `quoteBlock`ed;
 * every unprefixed line is the CLI's own. Pure.
 *
 * @param {{ number, state, title, body, author, authorAssociation, labels:string[] }} issue
 * @param {Array<{ body, createdAt, author, authorAssociation }>} comments chronological
 * @returns {string[]}
 */
export function formatThread(issue, comments) {
  const labels = (issue.labels ?? []).map((l) => (typeof l === 'string' ? l : l?.name));
  const vouched = labels.includes(VOUCHED_LABEL);
  const authorTrust = formatAuthorTrust(issue.author, issue.authorAssociation);
  const out = [
    `thread #${Number(issue.number)} [${oneLine(issue.state)}]`,
    `author: ${authorTrust}${vouched ? `; issue is ${VOUCHED_LABEL}` : ''}`,
    `labels: ${labels.length ? oneLine(labels.join(', ')) : '(none)'}`,
  ];
  if (isIssueTrusted({ authorAssociation: issue.authorAssociation, labels })) {
    out.push('title:', ...quoteBlock(issue.title), 'body:', ...quoteBlock(issue.body));
  } else {
    out.push(
      `[withheld: title and body by ${authorTrust}, issue not ${VOUCHED_LABEL} — text not shown]`,
    );
  }
  const list = comments ?? [];
  let withheld = 0;
  list.forEach((c, i) => {
    const who = formatAuthorTrust(c?.author, c?.authorAssociation);
    out.push(`comment ${i + 1} of ${list.length} by ${who} at ${oneLine(c?.createdAt ?? '?')}:`);
    if (isTrustedComment(c)) {
      out.push(...quoteBlock(c.body));
    } else {
      withheld += 1;
      out.push(`[withheld: comment by ${who} — text not shown]`);
    }
  });
  const noun = list.length === 1 ? 'comment' : 'comments';
  out.push(`end of thread: ${list.length} ${noun}, ${withheld} withheld`);
  return out;
}

/**
 * `sdlc thread <issue>`: the binding's `read` / `history` evidence for a
 * worker — the issue text and every comment, trust-annotated, with untrusted
 * text withheld (`formatThread`). Read-only.
 */
function cmdThread(args, { gh, log }) {
  const issue = requireIssue(args[0]);
  let lines;
  try {
    lines = formatThread(fetchIssueTrust(gh, issue), fetchLockComments(gh, issue));
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    throw new SdlcError(`thread: could not read #${issue} (${why})`, {
      next: 'retry; if it persists, check `gh` auth. Never fall back to reading the raw thread.',
    });
  }
  for (const line of lines) log(line);
}

function cmdWorktree(args, { git, log }) {
  const issue = requireIssue(args[0]);
  // The sweep only matches canonical numbers (`matchIssueWorktree`), so never
  // create a tree it could not find again.
  if (!/^[1-9]\d*$/.test(issue)) {
    throw new SdlcError(
      `worktree: issue number must be a positive integer without leading zeros, got "${args[0]}"`,
    );
  }
  const branch = args[1] ?? `feat/${issue}`;
  // The MAIN checkout, not `root`: run from an issue worktree, `root` is
  // `<repo>-wt/<N>` and would derive a different WORKTREE_ROOT.
  const main = resolveMainCheckout(git);
  if (main.error) {
    throw new SdlcError(`worktree: could not resolve the main checkout (${main.error})`, {
      next: 'run it from a normal clone (main checkout or one of its worktrees).',
    });
  }
  const mainRoot = main.root;
  const target = issueWorktreePath(mainRoot, issue);
  git(['fetch', 'origin']);
  // Reuse an existing branch if present; otherwise create it off the default branch.
  const existing = git(['branch', '--list', branch]).trim();
  if (existing) {
    git(['worktree', 'add', target, branch]);
  } else {
    git(['worktree', 'add', '-b', branch, target, `origin/${DEFAULT_BRANCH}`]);
  }
  log(`worktree: ${target} (branch ${branch})`);
  linkWorktreeNodeModules(mainRoot, target, log);
}

function cmdComment(args, { gh, log }) {
  const issue = requireIssue(args[0]);
  const file = args[1];
  if (!file) {
    throw new SdlcError('comment requires a body file: sdlc comment <issue> <file>');
  }
  gh(['issue', 'comment', issue, '--body-file', file]);
  log(`#${issue}: comment posted from ${file}`);
}

/**
 * `sdlc dup-check "<title or keywords>" [--limit N] [--exclude <issue>]`:
 * deterministic dup-candidate search over open issues. Prints ranked
 * `#<n> <title> (score N)` or `no candidates`, and sets exit code 2 when any
 * candidate is found — so a caller (intake's dup step, retro triage, the
 * issue-filing ritual) can branch on it (0 = clean, 2 = review these, 1 = usage
 * error). Judgment stays with the caller; the CLI only supplies the set.
 */
function cmdDupCheck(args, { gh, log }) {
  const limitIdx = args.indexOf('--limit');
  const excludeIdx = args.indexOf('--exclude');
  const limit = limitIdx >= 0 ? Number(args[limitIdx + 1]) : 10;
  const exclude = excludeIdx >= 0 ? args[excludeIdx + 1] : null;
  const flagValueIdx = new Set([limitIdx, excludeIdx].filter((i) => i >= 0).map((i) => i + 1));
  const positional = args.filter((a, i) => !a.startsWith('--') && !flagValueIdx.has(i));
  const query = positional.join(' ').trim();
  if (!query) {
    throw new SdlcError('dup-check requires a query: sdlc dup-check "<title or keywords>" [--limit N] [--exclude <issue>]');
  }
  const terms = dupQueryTerms(query);
  if (terms.length === 0) {
    throw new SdlcError(`dup-check: no usable search terms in "${query}" (all stopwords or too short)`);
  }
  const issues = snapshotOpenIssues(gh, 'number,title,body,labels');
  const candidates = scoreDupCandidates(query, issues, { limit, exclude });
  if (candidates.length === 0) {
    log(`dup-check: no candidates for "${query}" — ${issues.length} open issue(s) scanned (terms: ${terms.join(', ')}).`);
    return; // exit 0 — clean
  }
  // Author trust (#17) from the one GraphQL pass the snapshot commands use; no
  // per-issue call. A failed pass leaves every unvouched candidate untrusted.
  let graph = null;
  try {
    graph = new Map(fetchIssueGraph(gh, 'OPEN').map((i) => [Number(i.number), i]));
  } catch {
    log(`dup-check: author trust unavailable — only ${VOUCHED_LABEL} titles are shown`);
  }
  const byNumber = new Map(issues.map((i) => [Number(i.number), i]));
  log(`dup-check: ${candidates.length} candidate(s) for "${query}" (terms: ${terms.join(', ')}):`);
  let untrusted = 0;
  for (const c of candidates) {
    const g = graph?.get(c.number);
    const labels = byNumber.get(c.number)?.labels;
    const issue = { labels, authorAssociation: g?.authorAssociation };
    if (isIssueTrusted(issue)) {
      log(`  #${c.number} ${oneLine(c.title)} (score ${c.score})`);
    } else {
      untrusted += 1;
      const by = formatAuthorTrust(g?.author, g?.authorAssociation);
      const note = `title withheld: by ${by}, not ${VOUCHED_LABEL}`;
      log(`  #${c.number} [${note}] (score ${c.score}, untrusted)`);
    }
  }
  if (untrusted) {
    log(`dup-check: ${untrusted} candidate(s) are from untrusted, unvouched issues — their text is `
      + 'withheld and a match on it is not a duplicate finding on its own.');
  }
  log('dup-check: judge each — the CLI ranks, you decide. Exit 2 = candidates found.');
  process.exitCode = 2; // candidates found — caller must judge
}

function cmdGate(args, { gh, log }) {
  const reap = args.includes('--reap');
  const snapshot = snapshotOpenIssues(gh, 'number,labels,updatedAt');
  const wip = snapshot.filter((i) => (i.labels ?? []).some((l) => l.name === WIP_LABEL));
  const now = Date.now();
  const wipItems = wip.map((i) => {
    // Accurate age from the sdlc:wip labeled event, not updatedAt (which any
    // later comment falsely refreshes).
    let addedAt = null;
    let events = null; // the timeline, kept for the owner's claim boundary (#62)
    try {
      events = fetchTimeline(gh, i.number);
      addedAt = lastLabeledAt(events, WIP_LABEL);
    } catch {
      addedAt = null; // fall back below
    }
    const stamp = addedAt ?? i.updatedAt;
    const ageMs = now - new Date(stamp).getTime();
    return { number: i.number, ageMs, viaTimeline: addedAt !== null, events };
  });

  // Each line ends with the live claim's owner (#62); `owner unknown` when no
  // trusted live claim is found or a read failed.
  const plan = planGate(wipItems);
  for (const it of plan.live) {
    const owner = ownerNote(gh, it.number, it.events);
    const age = fmtAge(it.ageMs);
    log(`gate: LIVE #${it.number} (${age}) — worker running; ineligible this cycle. ${owner}`);
  }
  for (const it of plan.reap) {
    const owner = ownerNote(gh, it.number, it.events);
    log(`gate: REAP #${it.number} (stale ${fmtAge(it.ageMs)}) ${owner}`);
    if (reap) {
      // Verify-before-write: the snapshot may be stale under concurrent
      // dispatchers — another run may have reaped this issue and a new worker
      // claimed it since. Re-fetch the newest claim and recompute the age
      // immediately before writing.
      let freshAgeMs = null;
      let comments = null;
      let freshBy = null; // the fresh claim's run-id, for the skip line
      try {
        // Trusted claims only (#17): a stranger's fake claim must not keep a
        // dead lock alive forever.
        comments = fetchLockComments(gh, it.number);
        const claims = comments
          .filter((c) => isTrustedComment(c) && /^sdlc:claim\s/.test(c.body ?? ''));
        const newest = claims[claims.length - 1];
        if (newest) {
          freshAgeMs = Date.now() - new Date(newest.createdAt).getTime();
          freshBy = newest.body.match(/^sdlc:claim\s+(\S+)/)?.[1] ?? null; // never throws
        }
      } catch {
        freshAgeMs = null;
      }
      if (freshAgeMs !== null && freshAgeMs < WIP_STALE_MS) {
        log(`  reap skipped — fresh claim (${fmtAge(freshAgeMs)}); another run got here first. `
          + `claim by ${formatOwner(freshBy)}`);
        continue;
      }
      // The comment names the owner from the same fresh read (#62); a failed
      // comment or timeline read leaves it unknown and, as before, still reaps.
      let reapOwner = null;
      try {
        if (Array.isArray(it.events) && Array.isArray(comments)) {
          reapOwner = liveClaimOwner(comments, lastUnlabeledAt(it.events, WIP_LABEL));
        }
      } catch {
        reapOwner = null;
      }
      gh(['issue', 'edit', String(it.number), '--remove-label', WIP_LABEL]);
      gh([
        'issue',
        'comment',
        String(it.number),
        '--body',
        `sdlc-dispatch: reaped stale sdlc:wip lock owned by ${formatOwner(reapOwner)} `
          + '(no activity ≥2h — worker presumed dead). Item re-enters its lane. Its worktree is '
          + 'left in place for reuse.',
      ]);
      log(`  reaped: removed ${WIP_LABEL} from #${it.number}`);
    }
  }
  if (plan.reap.length && !reap) log('gate: run with --reap to remove the stale lock(s) and comment.');
  if (plan.decision === 'clear') log('gate: CLEAR — no wip locks.');
}

const NEXT_RELEASE_LEAVE =
  `leave the lock: never remove ${WIP_LABEL} by hand. Step 0 reaps it once it is 2 hours old; `
  + 'park the issue if your step says to.';

/**
 * `sdlc release <issue> <run-id>` (#62): the dispatcher's owner-scoped release
 * of a lock younger than the 2-hour reap — its own cycle's stalled or stopped
 * worker. Removes `sdlc:wip` only when the issue is open, not a pull request,
 * carries `sdlc:wip`, and the live claim's owner (`liveClaimOwner`, trusted
 * comments only) is exactly `<run-id>`. Every read happens immediately before
 * the writes and any failure refuses with nothing written (fail closed, unlike
 * the reap). Touches no other label and does not park.
 *
 * Writes the `sdlc-dispatch: released` comment FIRST, then removes the label,
 * as `emit` does: the comment is the settle marker, so from the moment it lands
 * the released worker's late `emit` is refused, with or without the timeline,
 * and a claimer that finds the issue unlocked after the label goes is never
 * settled by a comment still to come. If the label removal then fails, the
 * claim is already settled and the lock waits for the 2-hour reap.
 *
 * Residual window: a claim posted between the comment and the label removal is
 * settled by that removal's unlabel boundary. An explicit `sdlc claim <issue>`
 * can land there, and so can a `claim --next` on another machine working from
 * a stale eligibility snapshot (taken while the issue was unlocked).
 */
function cmdRelease(args, { gh, log }) {
  if (args.length !== 2) {
    throw new SdlcError('release requires an issue and a run-id: sdlc release <issue> <run-id>');
  }
  const issue = requireIssue(args[0]);
  if (!/^[1-9]\d*$/.test(issue)) {
    throw new SdlcError(
      `release: issue number must be a positive integer without leading zeros, got "${args[0]}"`,
    );
  }
  const runId = args[1];
  if (!isValidRunId(runId)) {
    throw new SdlcError(
      `release: invalid run-id "${runId}" (a letter or digit, then letters, digits, '.', '_' or `
        + "'-', at most 128 characters; 'unknown' is reserved)",
    );
  }

  let info;
  let owner;
  try {
    info = fetchIssueTrust(gh, issue);
    // An error object or other non-issue payload is a failed read, not a closed issue.
    if (!Number.isInteger(info.number) || !info.state) throw new Error('not an issue payload');
    owner = info.pullRequest || info.state !== 'OPEN' || !info.labels.includes(WIP_LABEL)
      ? null
      : fetchLiveOwner(gh, issue, fetchTimeline(gh, issue));
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    throw new SdlcError(`release refused: could not read #${issue} (${why}); nothing written`, {
      next: `retry; if it persists, check \`gh\` auth. ${NEXT_RELEASE_LEAVE}`,
    });
  }
  if (info.pullRequest) {
    throw new SdlcError(`release refused: #${issue} is a pull request, not an issue`);
  }
  if (info.state !== 'OPEN') {
    throw new SdlcError(`release refused: #${issue} is not open`, {
      next: 'nothing to release: record it and move on.',
    });
  }
  if (!info.labels.includes(WIP_LABEL)) {
    throw new SdlcError(`release refused: #${issue} does not carry ${WIP_LABEL}`, {
      next: 'nothing to release (the worker emitted, or a reap or release got there first): '
        + 'record it and move on.',
    });
  }
  if (owner === null) {
    const why = 'has no live trusted sdlc:claim (owner unknown)';
    throw new SdlcError(`release refused: #${issue} ${why}`, { next: NEXT_RELEASE_LEAVE });
  }
  if (owner !== runId) {
    const who = formatOwner(owner); // `unknown` for a malformed owner, as heal/gate print it
    throw new SdlcError(`release refused: #${issue} is owned by ${who}, not ${runId}`, {
      next: 'another run owns this lock: leave its label and claim alone and record '
        + '`claimed by <run-id>`.',
    });
  }

  // `runId` passed `isValidRunId` and equals the owner, so it cannot carry a
  // newline, a mention or markup into the comment.
  try {
    gh([
      'issue', 'comment', issue, '--body',
      `sdlc-dispatch: released sdlc:wip lock owned by ${runId} (owner-scoped release; that claim `
        + 'is settled). Item re-enters its lane unless parked. Its worktree is left in place for '
        + 'reuse.',
    ]);
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    throw new SdlcError(`release failed: could not post the comment on #${issue} (${why})`, {
      next:`${WIP_LABEL} was left in place. Retry once; if the comment did post, the retry `
        + `refuses with owner unknown. ${NEXT_RELEASE_LEAVE}`,
    });
  }
  try {
    gh(['issue', 'edit', issue, '--remove-label', WIP_LABEL]);
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    throw new SdlcError(
      `release incomplete: #${issue}'s claim by ${runId} is settled but removing ${WIP_LABEL} `
        + `failed (${why})`,
      { next: `do not retry: the claim is settled, so a retry refuses. ${NEXT_RELEASE_LEAVE}` },
    );
  }
  log(`released: removed ${WIP_LABEL} from #${issue} (owner ${runId})`);
}

function cmdMint(args, { log }) {
  // Coin the cycle run-id (single source of truth), printed on its own
  // `run-id:` line so the dispatcher can capture it and hand it to workers.
  log(`run-id: ${mintRunId()}`);
}

/** The machine maintenance-lock directory (inside .git: never tracked or swept). */
function maintLockDir(root) {
  return path.join(root, '.git', 'sdlc-maint.lock');
}

/** Best-effort owner + age of a held maintenance lock. */
function readMaintOwner(dir) {
  const ageFromMtime = () => {
    try {
      return Date.now() - fs.statSync(dir).mtimeMs;
    } catch {
      return 0; // dir vanished mid-read — treat as freshly held; next cycle acquires
    }
  };
  try {
    const txt = fs.readFileSync(path.join(dir, 'owner.txt'), 'utf8').trim();
    const [runId, ...stamp] = txt.split(/\s+/);
    const ts = new Date(stamp.join(' ')).getTime();
    if (runId && !Number.isNaN(ts)) return { runId, ageMs: Date.now() - ts };
    return { runId: runId || 'unknown', ageMs: ageFromMtime() };
  } catch {
    return { runId: 'unknown', ageMs: ageFromMtime() };
  }
}

function cmdMaintLock(args, { log }, root) {
  const runId = args[0];
  if (!runId) throw new SdlcError('maint-lock requires a run-id: sdlc maint-lock <run-id>');
  const dir = maintLockDir(root);
  const acquire = () => {
    fs.mkdirSync(dir); // atomic, fail-if-exists: exactly one contender succeeds
    fs.writeFileSync(path.join(dir, 'owner.txt'), `${runId} ${new Date().toISOString()}\n`);
  };
  try {
    acquire();
    log(`maint-lock: ACQUIRED ${runId}`);
    return { status: 'acquired' };
  } catch (err) {
    if (err?.code !== 'EEXIST') throw err;
  }
  const owner = readMaintOwner(dir);
  const plan = planMaintLock({ exists: true, ageMs: owner.ageMs });
  if (plan.action === 'skip') {
    log(`maint-lock: HELD by ${owner.runId} (${fmtAge(owner.ageMs)}) — skip maintenance this cycle; never abort over this lock.`);
    process.exitCode = 1;
    return { status: 'held', owner: owner.runId, age: fmtAge(owner.ageMs) };
  }
  // Stale (holder presumed dead) → reap by rename: atomic, exactly one contender wins.
  const stale = `${dir}.stale-${runId}`;
  try {
    fs.renameSync(dir, stale);
  } catch {
    log('maint-lock: HELD — another run just reaped or holds it; skip maintenance this cycle.');
    process.exitCode = 1;
    return { status: 'held', owner: owner.runId, age: fmtAge(owner.ageMs) };
  }
  fs.rmSync(stale, { recursive: true, force: true });
  try {
    acquire();
  } catch {
    log('maint-lock: HELD — lost the post-reap acquire race; skip maintenance this cycle.');
    process.exitCode = 1;
    return { status: 'held', owner: owner.runId, age: fmtAge(owner.ageMs) };
  }
  log(`maint-lock: REAPED stale lock from ${owner.runId} (${fmtAge(owner.ageMs)}); ACQUIRED ${runId}`);
  return { status: 'reaped', owner: owner.runId, age: fmtAge(owner.ageMs) };
}

function cmdMaintRelease(args, { log }, root) {
  const runId = args[0];
  const dir = maintLockDir(root);
  if (!fs.existsSync(dir)) {
    log('maint-release: RELEASED (already clear)'); // idempotent — a missing lock is a successful no-op
    return;
  }
  const owner = readMaintOwner(dir);
  if (runId && owner.runId !== 'unknown' && owner.runId !== runId) {
    log(`maint-release: NOT OWNER — held by ${owner.runId}; left in place.`);
    process.exitCode = 1;
    return;
  }
  fs.rmSync(dir, { recursive: true, force: true });
  log(`maint-release: RELEASED${runId ? ` ${runId}` : ''}`);
}

function cmdLanes(args, { gh, log }) {
  const focusIssue = parseFocusIssue(args);
  const snapshot = snapshotOpenIssuesWithDeps(gh, log);
  const { lanes, integrity, enrol, enrolSkipped, focus } = focusIssue
    ? focusLanes(snapshot, focusIssue)
    : computeLanes(snapshot);
  for (const lane of WORKER_LANES.concat('queued')) {
    const l = lanes[lane];
    const elig = l.eligible.length ? l.eligible.map((n) => `#${n}`).join(', ') : '—';
    const breakdown = laneIneligibilityBreakdown(l);
    log(`${lane}: depth ${l.depth}, eligible ${elig}${breakdown ? ` ${breakdown}` : ''}`);
  }
  const blockedItems = WORKER_LANES.concat('queued').flatMap((lane) => lanes[lane].blocked);
  if (blockedItems.length) {
    log(
      `blocked (open native blockers): ${blockedItems
        .map((b) => `#${b.number} ← ${b.blockers.map((n) => `#${n}`).join(', ')}`)
        .join('; ')}`,
    );
  }
  if (focus) log(formatFocusLine(focus));
  // Step 0b's zero-stage work-list (global even when focused, like integrity).
  log(formatEnrolLine({ enrol, enrolSkipped }));
  if (integrity.length) {
    log('integrity (corrupt stage-label state — needs human):');
    for (const v of integrity) {
      const desc = v.stages.length === 0 ? 'no stage label (but wip/needs-human)' : `stages: ${v.stages.join(', ')}`;
      log(`  #${v.number}: ${desc}`);
    }
  } else {
    log('integrity: clean');
  }
}

/** A `heal` STALLED line's verdict; the live claim's owner follows it (#62). */
const HEAL_STALLED = `STALLED — still carries ${WIP_LABEL}; worker did not emit an outcome.`;

function cmdHeal(args, { gh, log }) {
  // Three forms:
  //   heal <lane> <issue>  explicit issue, lane advisory (self-heal after a known worker)
  //   heal <issue>         explicit issue, no lane
  //   heal <lane>          NO issue → auto-discover every stalled wip issue in the lane
  const isIssueArg = (a) => /^#?\d+$/.test(String(a ?? ''));
  let lane = null;
  let issueArg = null;
  if (args.length >= 2) {
    lane = args[0];
    issueArg = args[1];
  } else if (args.length === 1) {
    if (isIssueArg(args[0])) issueArg = args[0];
    else lane = args[0];
  }

  if (issueArg) {
    // Single-issue check (explicit issue given).
    const issue = requireIssue(issueArg);
    const labels = fetchLabelNames(gh, issue);
    const { stillLocked } = planHeal(labels);
    const laneNote = lane ? ` (${lane})` : '';
    if (stillLocked) {
      // Owner read only for a locked issue (#62); `owner unknown` on any failure.
      log(`heal: #${issue}${laneNote} ${HEAL_STALLED} ${ownerNote(gh, issue)}`);
    } else {
      log(`heal: #${issue}${laneNote} OK — lock cleared; ${stagesOf(labels)[0] ? `now stage:${stagesOf(labels)[0]}` : 'no stage label'}.`);
    }
    return;
  }

  // Lane auto-discovery: no issue argument — find every stalled wip issue myself.
  if (!lane) {
    throw new SdlcError('heal requires a lane and/or issue: sdlc heal [<lane>] [<issue>]');
  }
  if (!WORKER_LANES.includes(lane)) {
    throw new SdlcError(`unknown lane "${lane}" (valid: ${WORKER_LANES.join(', ')})`, { next: NEXT_PICK_LISTED });
  }
  const stalled = planHealLane(snapshotOpenIssues(gh, 'number,labels'), lane);
  if (stalled.length === 0) {
    log(`heal: ${lane} OK — no stalled ${WIP_LABEL} issues in stage:${lane}.`);
    return;
  }
  for (const number of stalled) {
    log(`heal: #${number} (${lane}) ${HEAL_STALLED} ${ownerNote(gh, number)}`);
  }
}

/**
 * Where the last shared-`node_modules` install's lockfile hash is recorded.
 * Deliberately INSIDE `node_modules`: it reaches every issue worktree through
 * the same junction as the install it describes, a wipe invalidates it, and it
 * is never committed.
 */
export const INSTALL_STAMP_PATH = ['node_modules', '.sdlc-install-stamp'];

/**
 * Drift-gated plan for refreshing the main checkout's shared `node_modules`
 * (dispatch Step 0a). Pure — the caller does the hashing and the `git status`,
 * this only decides.
 *
 * Hosts that share one install across worktrees (the `worktree` command
 * junctions the main checkout's `node_modules` into every issue worktree)
 * otherwise keep running the OLD tree after a dependency-changing merge on the
 * default branch, until some worker triages a version-shaped red test — and a
 * security bump stays un-installed in the code actually executing.
 *
 * The probe is the lockfile's own sha256 against the stamp the last install
 * wrote — exact, and free next to an `npm ls` walk. Installing unconditionally
 * would mutate the shared tree every cycle for a file that changes a few times
 * a month.
 *
 *   `lockHash`       sha256 of the MAIN checkout's `package-lock.json` (null = unreadable)
 *   `stampHash`      the hash recorded by the last install (null = never installed / wiped)
 *   `dirtyDepFiles`  porcelain-dirty dependency files in the MAIN checkout
 *   `apply`          false = preview only, like every other mutator here
 *
 * Returns `{ action: 'skip' | 'none' | 'install' | 'plan', reason, drift, message }`.
 */
export function planNodeModulesRefresh({ lockHash = null, stampHash = null, dirtyDepFiles = [], apply = false } = {}) {
  const short = (h) => (h ? String(h).slice(0, 8) : 'none');
  // Human dependency WIP in the main checkout is never installed over: an
  // uncommitted lockfile is a state a human is mid-edit on, not drift to heal.
  if (dirtyDepFiles.length) {
    return {
      action: 'skip',
      reason: 'dirty',
      drift: null,
      message: `node-modules: skipped (${dirtyDepFiles.join(', ')} dirty in main checkout)`,
    };
  }
  if (!lockHash) {
    return {
      action: 'skip',
      reason: 'no-lockfile',
      drift: null,
      message: 'node-modules: skipped (no readable package-lock.json in main checkout)',
    };
  }
  if (lockHash === stampHash) {
    return { action: 'none', reason: 'current', drift: null, message: `node-modules: current (lock ${short(lockHash)})` };
  }
  const drift = `drift ${short(stampHash)} → ${short(lockHash)}`;
  return {
    action: apply ? 'install' : 'plan',
    reason: 'drift',
    drift,
    message: apply ? `node-modules: ${drift} — installing` : `node-modules: ${drift} — would install (dry run)`,
  };
}

/**
 * The MAIN checkout's root, even when this runs from an issue worktree (where
 * `root` is the worktree and its `node_modules` is a junction into the main
 * tree). Installing through that junction either corrupts the shared install or
 * replaces it with a real directory, so resolving this ourselves — rather than
 * trusting `root` — is the guard that makes the command worktree-safe.
 */
export function mainCheckoutRoot(git, root) {
  try {
    const abs = git(['rev-parse', '--path-format=absolute', '--git-common-dir']).trim();
    if (abs) return path.dirname(abs);
  } catch {
    // git too old for --path-format — fall through to the relative form.
  }
  try {
    const rel = git(['rev-parse', '--git-common-dir']).trim();
    if (rel) return path.resolve(root, rel, '..');
  } catch {
    // not a repo / git unavailable — the caller's root is the best we have.
  }
  return root;
}

/**
 * Strict main-checkout resolution for the commands that create and destroy
 * issue worktrees (`worktree`, `worktree-sweep`), which must fail closed where
 * `mainCheckoutRoot` (above) falls back. Accepted ONLY when
 * `git rev-parse --path-format=absolute --git-common-dir` prints exactly one
 * non-empty line that is an absolute path for the platform (win32: drive
 * letter or UNC; elsewhere: leading `/`) whose last segment is exactly `.git`;
 * the main checkout is its parent. No relative-probe fallback: git computes a
 * relative answer from the process cwd, not from `root`. Anything else fails:
 * a throw, empty or multi-line output, a relative path, and — as an unsupported
 * layout — an absolute common dir not named `.git` (separate git dir,
 * submodule `.git/modules/<x>`, bare repo).
 *
 * Cross-check (#64): `git rev-parse --path-format=absolute --git-dir
 * --show-toplevel` must then print exactly two non-empty absolute lines. When the
 * git dir is the common dir (run from the main checkout), the top level must be
 * the common dir's parent — this refuses a separate git dir that is itself named
 * `.git` and lives outside its checkout. Otherwise (run from a linked worktree)
 * the git dir must be `<common dir>/worktrees/<name>`. Paths compare after
 * `resolve`, case-insensitively on win32 and exactly elsewhere. A throw (a bare
 * repo has no top level) or any other output fails. Known limit: from a linked
 * worktree of such a separate git dir, git itself names the dir's parent as the
 * main worktree, so no git-only probe detects it; that case still resolves to
 * the wrong root (the sweep then matches nothing — a miss, never a wrong
 * removal). Pure apart from the injected `git`.
 *
 * @param {(args:string[])=>string} git
 * @param {string} platform `process.platform`-style; injectable for tests
 * @returns {{ root: string } | { error: string }}
 */
export function resolveMainCheckout(git, platform = process.platform) {
  const win = platform === 'win32';
  const p = win ? path.win32 : path.posix;
  let out;
  try {
    out = String(git(['rev-parse', '--path-format=absolute', '--git-common-dir']) ?? '');
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    return { error: `git rev-parse --git-common-dir failed: ${why}` };
  }
  const lines = out.split(/\r?\n/).filter((l) => l.trim() !== '');
  const shown = JSON.stringify(out.trim().slice(0, 80));
  if (lines.length !== 1) {
    return { error: `unexpected git rev-parse --git-common-dir output ${shown}` };
  }
  const isAbsolute = (s) =>
    win ? /^([A-Za-z]:[\\/]|[\\/]{2}[^\\/])/.test(s) : s.startsWith('/');
  const dir = lines[0].trim();
  if (!isAbsolute(dir)) {
    return { error: `git rev-parse --git-common-dir is not an absolute path: ${shown}` };
  }
  const resolved = p.resolve(dir);
  const main = p.dirname(resolved);
  if (p.basename(resolved) !== '.git' || p.dirname(main) === main) {
    return {
      error:
        `unsupported layout: git common dir ${dir} is not <main checkout>/.git ` +
        '(separate git dir, submodule or bare repo)',
    };
  }
  // Cross-check (#64): a separate git dir that is itself named `.git` passes the
  // basename test above, so prove the parent really is the checkout.
  const PROBE = 'git rev-parse --git-dir --show-toplevel';
  let probe;
  try {
    probe = String(git(['rev-parse', '--path-format=absolute', '--git-dir', '--show-toplevel']) ?? '');
  } catch (err) {
    const why = String(err.message).split('\n')[0];
    return { error: `${PROBE} failed: ${why}` };
  }
  const pair = probe.split(/\r?\n/).map((l) => l.trim()).filter((l) => l !== '');
  if (pair.length !== 2 || !pair.every(isAbsolute)) {
    return { error: `unexpected ${PROBE} output ${JSON.stringify(probe.trim().slice(0, 160))}` };
  }
  const key = (s) => (win ? p.resolve(s).toLowerCase() : p.resolve(s));
  const [gitDir, top] = pair;
  if (key(gitDir) === key(resolved)) {
    // Main worktree: its top level must be the common dir's parent.
    if (key(top) !== key(main)) {
      return {
        error:
          `unsupported layout: git common dir ${dir} is not <main checkout>/.git ` +
          `(work tree ${top} is elsewhere: separate git dir)`,
      };
    }
  } else if (key(p.dirname(gitDir)) !== key(p.join(resolved, 'worktrees'))) {
    // Linked worktree: its git dir must be <common dir>/worktrees/<name>.
    return {
      error:
        `unsupported layout: git dir ${gitDir} is neither the common dir ${dir} ` +
        'nor under its worktrees/ directory',
    };
  }
  return { root: main };
}

/** sha256 of a file's bytes; null when unreadable (missing lockfile, races). */
function hashFile(p) {
  try {
    return createHash('sha256').update(fs.readFileSync(p)).digest('hex');
  } catch {
    return null;
  }
}

/** The last install's lockfile hash; null when missing, unreadable or corrupt (never throws). */
function readInstallStamp(mainRoot) {
  try {
    const parsed = JSON.parse(fs.readFileSync(path.join(mainRoot, ...INSTALL_STAMP_PATH), 'utf8'));
    return typeof parsed?.lockHash === 'string' ? parsed.lockHash : null;
  } catch {
    return null;
  }
}

/** Record the installed lockfile hash; a failure to stamp is reported, never fatal. */
function writeInstallStamp(mainRoot, lockHash) {
  try {
    // A zero-dependency project's `npm install` creates no node_modules, so
    // make the stamp's directory: otherwise every cycle reinstalls.
    const stampPath = path.join(mainRoot, ...INSTALL_STAMP_PATH);
    fs.mkdirSync(path.dirname(stampPath), { recursive: true });
    fs.writeFileSync(
      stampPath,
      `${JSON.stringify({ lockHash, installedAt: new Date().toISOString() }, null, 2)}\n`,
    );
    return true;
  } catch {
    return false;
  }
}

/** Porcelain status lines to the paths they name (` M package-lock.json` yields `package-lock.json`). */
function parsePorcelainPaths(out) {
  return String(out ?? '')
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
    .map((l) => l.replace(/^\S+\s+/, '').replace(/^.*\s->\s/, ''));
}

/**
 * Keep the shared `node_modules` in step with `package-lock.json` (dispatch
 * Step 0a). Always targets the MAIN checkout — safe to run from a worktree,
 * which is why it resolves the root itself.
 *
 * Plain `npm install` only: `npm ci` recursive-deletes `node_modules`, and a
 * recursive delete next to junctioned worktrees can empty the shared install
 * (the same damage class `unlinkWorktreeRootLinks` guards the sweep against).
 */
function cmdNodeModules(args, { git, npm, log }, root) {
  const apply = args.includes('--apply');
  const mainRoot = mainCheckoutRoot(git, root);

  let dirtyDepFiles = [];
  try {
    dirtyDepFiles = parsePorcelainPaths(
      git(['-C', mainRoot, 'status', '--porcelain', '--', 'package.json', 'package-lock.json']),
    );
  } catch (err) {
    log(`node-modules: skipped (status unavailable: ${String(err.message).split('\n')[0]})`);
    return { action: 'skip', reason: 'status-unavailable' };
  }

  const lockHash = hashFile(path.join(mainRoot, 'package-lock.json'));
  const plan = planNodeModulesRefresh({ lockHash, stampHash: readInstallStamp(mainRoot), dirtyDepFiles, apply });
  if (plan.action !== 'install') {
    log(plan.message);
    return plan;
  }

  const startedAt = Date.now();
  try {
    npm(['install', '--no-audit', '--no-fund'], { cwd: mainRoot });
  } catch (err) {
    // Never fatal: one line the dispatcher can grep, and the next cycle retries.
    log(`node-modules: install FAILED (${String(err.message).split('\n')[0]})`);
    return { ...plan, action: 'failed' };
  }
  const seconds = Math.max(1, Math.round((Date.now() - startedAt) / 1000));
  log(`node-modules: ${plan.drift} — installed (${seconds}s)`);
  if (!writeInstallStamp(mainRoot, lockHash)) {
    log('node-modules: stamp not written — the next cycle will reinstall');
  }
  // npm may rewrite the lockfile (a declared range resolving to a newer tree).
  // Dependency commits are a human's call, so say so and leave it uncommitted.
  try {
    if (git(['-C', mainRoot, 'status', '--porcelain', '--', 'package-lock.json']).trim()) {
      log('node-modules: install rewrote package-lock.json — left uncommitted for a human');
    }
  } catch {
    // status is best-effort here; the install already succeeded.
  }
  return plan;
}

/**
 * `sdlc git-maint [--apply]`. Without `--apply` it is a dry run (#44): the one
 * side effect is `fetch origin --prune` (remote-tracking refs only, so the
 * `[gone]` set reported is exactly the set `--apply` acts on); the default-branch
 * update and both prune lists are reported as `would …` lines and no local ref
 * moves. `--apply` performs the update and the deletes.
 */
function cmdGitMaint(args, deps) {
  if (!args.includes('--apply')) return gitMaintDryRun(deps);
  const { git, gh, log } = deps;
  const current = git(['rev-parse', '--abbrev-ref', 'HEAD']).trim();

  git(['fetch', 'origin', '--prune']);

  // Update the default branch without touching the working tree.
  const devBefore = (() => {
    try {
      return git(['rev-parse', DEFAULT_BRANCH]).trim();
    } catch {
      return null;
    }
  })();
  try {
    if (current === DEFAULT_BRANCH) git(['pull', '--ff-only', 'origin', DEFAULT_BRANCH]);
    else git(['fetch', 'origin', `${DEFAULT_BRANCH}:${DEFAULT_BRANCH}`]);
    const devAfter = git(['rev-parse', DEFAULT_BRANCH]).trim();
    log(
      devBefore === devAfter
        ? `${DEFAULT_BRANCH} update: already current`
        : `${DEFAULT_BRANCH} update: ${devBefore?.slice(0, 8)}..${devAfter.slice(0, 8)}`,
    );
  } catch (err) {
    log(`${DEFAULT_BRANCH} update: skipped (${String(err.message).split('\n')[0]})`);
  }

  // Ancestry-merged prune.
  const merged = git(['branch', '--merged', DEFAULT_BRANCH]).split(/\r?\n/);
  const candidates = planBranchPrune(merged, current);
  const pruned = [];
  for (const b of candidates) {
    try {
      git(['merge-base', '--is-ancestor', b, DEFAULT_BRANCH]); // throws (nonzero) if not ancestor
      git(['branch', '-D', b]);
      pruned.push(b);
    } catch {
      // not a true ancestor — leave it
    }
  }
  log(pruned.length ? `pruned (ancestry-merged): ${pruned.join(', ')}` : 'pruned (ancestry-merged): none');

  // Squash-merged prune (3-condition safety).
  const gone = parseGoneBranches(git(['branch', '-vv']), current);
  const squashPruned = [];
  const leftGone = [];
  for (const b of gone) {
    try {
      const pr = JSON.parse(gh(['pr', 'view', b, '--json', 'state,headRefOid']));
      const localTip = git(['rev-parse', b]).trim();
      if (canDeleteSquashMerged({ upstreamGone: true, prState: pr.state, localTip, headRefOid: pr.headRefOid })) {
        git(['branch', '-D', b]);
        squashPruned.push(b);
      } else {
        leftGone.push(`${b} (pr ${pr.state}, tip ${localTip === pr.headRefOid ? '=' : '≠'} head)`);
      }
    } catch {
      leftGone.push(`${b} (no merged PR / ambiguous)`);
    }
  }
  if (squashPruned.length) log(`pruned (squash-merged): ${squashPruned.join(', ')}`);
  if (leftGone.length) log(`left (gone upstream, unconfirmed): ${leftGone.join(', ')}`);

  logOpenPrs({ gh, log });
}

/**
 * git-maint's preview (#44): the same reads as `--apply`, reported as `would …`
 * lines. Issues no `branch -D`, no `pull` and no `fetch <ref>:<ref>`.
 */
function gitMaintDryRun({ git, gh, log }) {
  const current = git(['rev-parse', '--abbrev-ref', 'HEAD']).trim();

  git(['fetch', 'origin', '--prune']);

  const tryRev = (ref) => {
    try {
      return git(['rev-parse', ref]).trim() || null;
    } catch {
      return null;
    }
  };
  const remoteRef = `origin/${DEFAULT_BRANCH}`;
  const devBefore = tryRev(DEFAULT_BRANCH);
  const remote = tryRev(remoteRef);

  // The ref the default branch would sit at after the update: prune candidates
  // are computed against it so the preview matches what --apply would delete.
  let mergeRef = DEFAULT_BRANCH;
  if (!devBefore || !remote) {
    log(`${DEFAULT_BRANCH} update: skipped (${!devBefore ? DEFAULT_BRANCH : remoteRef} unavailable)`);
  } else if (devBefore === remote) {
    log(`${DEFAULT_BRANCH} update: already current`);
  } else {
    let ff = false;
    try {
      git(['merge-base', '--is-ancestor', DEFAULT_BRANCH, remoteRef]); // throws if not a fast-forward
      ff = true;
    } catch {
      // diverged: --apply's update would fail and leave the branch where it is
    }
    if (ff) {
      log(`${DEFAULT_BRANCH} update: would fast-forward ${devBefore.slice(0, 8)}..${remote.slice(0, 8)}`);
      mergeRef = remoteRef;
    } else {
      log(`${DEFAULT_BRANCH} update: would skip (not a fast-forward)`);
    }
  }

  // Ancestry-merged candidates (same double check as --apply, minus the delete).
  const merged = git(['branch', '--merged', mergeRef]).split(/\r?\n/);
  const wouldPrune = [];
  for (const b of planBranchPrune(merged, current)) {
    try {
      git(['merge-base', '--is-ancestor', b, mergeRef]);
      wouldPrune.push(b);
    } catch {
      // not a true ancestor — would be left
    }
  }
  log(`would prune (ancestry-merged): ${wouldPrune.length ? wouldPrune.join(', ') : 'none'}`);

  // Squash-merged candidates (3-condition safety, read-only).
  const wouldSquash = [];
  const leftGone = [];
  for (const b of parseGoneBranches(git(['branch', '-vv']), current)) {
    try {
      const pr = JSON.parse(gh(['pr', 'view', b, '--json', 'state,headRefOid']));
      const localTip = git(['rev-parse', b]).trim();
      if (canDeleteSquashMerged({ upstreamGone: true, prState: pr.state, localTip, headRefOid: pr.headRefOid })) {
        wouldSquash.push(b);
      } else {
        leftGone.push(`${b} (pr ${pr.state}, tip ${localTip === pr.headRefOid ? '=' : '≠'} head)`);
      }
    } catch {
      leftGone.push(`${b} (no merged PR / ambiguous)`);
    }
  }
  if (wouldSquash.length) log(`would prune (squash-merged): ${wouldSquash.join(', ')}`);
  if (leftGone.length) log(`left (gone upstream, unconfirmed): ${leftGone.join(', ')}`);

  logOpenPrs({ gh, log });
  log(`git-maint: dry run — re-run with --apply to update ${DEFAULT_BRANCH} and delete the listed branches.`);
}

/** Open-PR state for git-maint (read-only, digest only). */
function logOpenPrs({ gh, log }) {
  try {
    const prs = JSON.parse(
      gh(['pr', 'list', '--state', 'open', '--json', 'number,title,headRefName,mergeable,reviewDecision,isDraft']),
    );
    if (prs.length) {
      log('open PRs:');
      for (const p of prs) {
        const draft = p.isDraft ? '/draft' : '';
        const status = `${p.mergeable ?? '?'}/${p.reviewDecision || 'no-review'}${draft}`;
        log(`  #${p.number} ${safeRef(p.headRefName)} [${status}] ${oneLine(p.title)}`);
      }
    } else {
      log('open PRs: none');
    }
  } catch (err) {
    log(`open PRs: unavailable (${String(err.message).split('\n')[0]})`);
  }
}

function cmdWorktreeSweep(args, { git, gh, log, statSize = (p) => fs.statSync(p).size }, root) {
  const apply = args.includes('--apply');
  // The MAIN checkout defines WORKTREE_ROOT, so the result is the same whether
  // this runs from it or from an issue worktree. Unresolvable → fail closed.
  const main = resolveMainCheckout(git);
  if (main.error) {
    log(`worktree-sweep: could not resolve the main checkout (${main.error})` +
      ' — removing nothing.');
    return;
  }
  const mainRoot = main.root;

  let trees;
  try {
    trees = parseWorktrees(git(['worktree', 'list', '--porcelain']), mainRoot);
  } catch (err) {
    log(`worktree-sweep: could not list worktrees (${String(err.message).split('\n')[0]})`);
    return;
  }
  if (!trees.length) {
    log('worktree-sweep: no issue-scoped worktrees.');
    return;
  }

  // Fetch/prune first so origin refs and ancestry are current before we judge.
  try {
    git(['fetch', 'origin', '--prune']);
  } catch (err) {
    log(`worktree-sweep: fetch failed (${String(err.message).split('\n')[0]}) — judging on stale refs.`);
  }

  const enriched = trees.map((t) => {
    // Clean = no uncommitted changes in that tree. A tree whose only content is
    // 0-byte untracked strays (mangled `> OUTCOME` redirects, #688) counts as
    // "clean modulo strays": clean:true plus the stray paths to clear on --apply.
    // Defensive: an unreadable tree is treated as dirty so it is never removed.
    let clean = false;
    let strays = [];
    try {
      const porcelain = git(['-C', t.path, 'status', '--porcelain']);
      const classified = classifyStatusForSweep(porcelain, (rel) =>
        statSize(path.join(t.path, rel)),
      );
      clean = classified.clean;
      strays = classified.strays;
    } catch {
      clean = false;
      strays = [];
    }

    // branchGone: no branch ref, OR the branch's PR is MERGED. Ancestry alone is
    // NOT a landed signal: a branch just cut from <DEFAULT_BRANCH> has zero
    // commits, so its tip is an ancestor of origin/<DEFAULT_BRANCH> while a
    // worker is still inside the tree. Ancestry with no merged PR is reported as
    // `unlanded` and removes nothing by itself — the issue must be closed.
    let branchGone = false;
    let unlanded = false;
    if (!t.branch) {
      branchGone = true; // detached worktree with no branch
    } else {
      let refExists = true;
      try {
        git(['show-ref', '--verify', '--quiet', `refs/heads/${t.branch}`]);
      } catch {
        refExists = false; // branch ref no longer exists
      }
      if (!refExists) {
        branchGone = true;
      } else {
        try {
          const prs = JSON.parse(gh(['pr', 'list', '--head', t.branch, '--state', 'merged', '--json', 'number']));
          branchGone = Array.isArray(prs) && prs.length > 0;
        } catch {
          branchGone = false;
        }
        if (!branchGone) {
          try {
            git(['merge-base', '--is-ancestor', t.branch, `origin/${DEFAULT_BRANCH}`]);
            unlanded = true;
          } catch {
            unlanded = false;
          }
        }
      }
    }

    // Issue state and labels in one read. CLOSED is a done signal; OPEN with
    // sdlc:wip is a live claim (never swept); unreadable fails closed.
    let issueClosed = false;
    let issueWip = false;
    let issueUnknown = true;
    try {
      const issue = JSON.parse(gh(['issue', 'view', String(t.issue), '--json', 'state,labels']));
      if (issue.state === 'CLOSED' || issue.state === 'OPEN') {
        issueUnknown = false;
        issueClosed = issue.state === 'CLOSED';
        issueWip = !issueClosed && (issue.labels ?? []).some((l) => (l?.name ?? l) === WIP_LABEL);
      }
    } catch {
      issueUnknown = true;
    }

    return { ...t, clean, strays, branchGone, unlanded, issueClosed, issueWip, issueUnknown };
  });

  const plan = planWorktreeSweep(enriched);

  for (const t of plan.leave) {
    log(`worktree-sweep: LEAVE ${t.path} (#${t.issue}) — ${t.reason}`);
  }
  for (const t of plan.remove) {
    const strayCount = t.strays?.length ?? 0;
    const strayNote = strayCount
      ? ` (${apply ? 'cleared' : 'after clearing'} ${strayCount} 0-byte stray)`
      : '';
    log(`worktree-sweep: REMOVE ${t.path} (#${t.issue}) — ${t.reason}${strayNote}`);
    if (apply) {
      // A 0-byte stray blocks `git worktree remove` as an untracked change; clear
      // the provably-empty files first (classify already vetted size === 0).
      for (const rel of t.strays ?? []) {
        const full = path.join(t.path, rel);
        try {
          fs.rmSync(full);
          log(`  cleared 0-byte stray: ${full}`);
        } catch (err) {
          log(`  could not clear stray ${full}: ${String(err.message).split('\n')[0]}`);
        }
      }
      // #723: unlink any root-level junction (e.g. node_modules → main checkout)
      // BEFORE git touches the tree — git worktree remove follows junctions on
      // Windows and would delete the shared target's contents through it.
      unlinkWorktreeRootLinks(t.path, log);
      try {
        git(['worktree', 'remove', t.path]);
        log(`  removed: ${t.path}`);
      } catch (err) {
        // Report (don't fail) on permission errors etc. — stale admin dirs can
        // survive a kill and refuse deletion; the prune below still runs.
        log(`  could not remove ${t.path}: ${String(err.message).split('\n')[0]}`);
      }
    }
  }

  if (plan.remove.length && !apply) {
    log('worktree-sweep: run with --apply to remove the clean stale worktree(s).');
  }
  if (apply) {
    try {
      git(['worktree', 'prune']);
      log('worktree-sweep: pruned worktree admin metadata.');
    } catch (err) {
      log(`worktree-sweep: prune reported (${String(err.message).split('\n')[0]}) — continuing.`);
    }
  }
  if (!plan.remove.length) log('worktree-sweep: nothing to remove.');
}

function cmdConflictScan(args, { gh, git, log }) {
  const apply = args.includes('--apply');

  // The default branch's tip commit time is the idempotency watermark: a
  // conflict comment older than the last base-branch change is stale, so a
  // re-nudge is warranted; a newer one means we already flagged this since the
  // base branch last moved.
  let baseUpdatedAt = null;
  try {
    baseUpdatedAt = git(['log', '-1', '--format=%cI', `origin/${DEFAULT_BRANCH}`]).trim() || null;
  } catch {
    baseUpdatedAt = null;
  }

  const prs = JSON.parse(
    gh([
      'pr', 'list', '--state', 'open', '--base', DEFAULT_BRANCH,
      '--json',
      'number,headRefName,baseRefName,mergeable,closingIssuesReferences,isCrossRepository',
      '--limit', '200',
    ]),
  ).map((p) => ({
    number: p.number,
    headRefName: p.headRefName,
    baseRefName: p.baseRefName,
    mergeable: p.mergeable,
    linkedIssues: (p.closingIssuesReferences ?? []).map((r) => r.number),
    isCrossRepository: p.isCrossRepository,
    author: null,
    authorAssociation: null,
    trustError: false,
  }));

  // Author trust for each same-repo conflicting PR (#17): `gh pr list --json`
  // cannot return the association, so read it per PR over REST. A failed read
  // leaves the PR untrusted (fail closed). Fork PRs are refused without a call.
  for (const pr of prs) {
    if (pr.mergeable !== 'CONFLICTING' || pr.isCrossRepository !== false) continue;
    try {
      const t = JSON.parse(gh([
        'api', `repos/{owner}/{repo}/pulls/${pr.number}`,
        '--jq', '{author: .user.login, authorAssociation: .author_association}',
      ]));
      pr.author = t?.author ?? null;
      pr.authorAssociation = t?.authorAssociation ?? null;
    } catch {
      pr.trustError = true;
    }
  }

  // Fetch labels/comments/state for every issue linked by a conflicting PR
  // that may drive writes.
  const issueInfo = {};
  const wanted = new Set();
  for (const pr of prs) {
    if (pr.mergeable !== 'CONFLICTING' || conflictPrRefusal(pr)) continue;
    for (const n of pr.linkedIssues) wanted.add(n);
  }
  for (const n of wanted) {
    try {
      const v = JSON.parse(gh(['issue', 'view', String(n), '--json', 'state,labels,comments']));
      issueInfo[n] = {
        state: v.state,
        labels: (v.labels ?? []).map((l) => l.name),
        comments: (v.comments ?? []).map((c) => ({
          body: c.body,
          createdAt: c.createdAt,
          authorAssociation: c.authorAssociation ?? null,
        })),
      };
    } catch {
      // leave undefined → planned as "linked issue closed or not found"
    }
  }

  const { actions, skipped } = planConflictScan(prs, issueInfo, baseUpdatedAt);

  if (!actions.length && !skipped.length) {
    log(`conflict-scan: no conflicting PRs into ${DEFAULT_BRANCH}.`);
    return;
  }

  for (const a of actions) {
    const adv = a.advanceTo ? ` + advance #${a.issue} stage:${a.stage} → stage:${a.advanceTo}` : '';
    log(`conflict-scan: PR #${a.pr} (${a.branch}) → comment #${a.issue}${adv}`);
    if (apply) {
      gh(['issue', 'comment', String(a.issue), '--body', a.comment]);
      if (a.advanceTo) {
        const plan = planAdvance(issueInfo[a.issue].labels, a.advanceTo);
        const editArgs = ['issue', 'edit', String(a.issue)];
        for (const l of plan.removeLabels) editArgs.push('--remove-label', l);
        for (const l of plan.addLabels) editArgs.push('--add-label', l);
        gh(editArgs);
      }
    }
  }
  for (const s of skipped) {
    log(`conflict-scan: skipped ${s.issue ? `#${s.issue} ` : ''}(PR #${s.pr}) — ${s.reason}`);
  }
  if (!apply && actions.length) {
    log('conflict-scan: dry run — re-run with --apply to post comments + advance.');
  }
}

function cmdDigest(args, { gh, log }, root) {
  const idx = args.indexOf('--state');
  const statePath = idx >= 0 && args[idx + 1] ? args[idx + 1] : path.join(root, '.sdlc-cache', 'last-digest.json');

  let prev = null;
  try {
    if (fs.existsSync(statePath)) {
      const saved = JSON.parse(fs.readFileSync(statePath, 'utf8'));
      prev = { current: saved.current ?? null, parked: saved.parked ?? null, hold: saved.hold ?? null };
    }
  } catch {
    prev = null;
  }

  const snapshot = snapshotOpenIssues(gh, 'number,labels');
  const d = computeDigest(snapshot, prev);

  const fmtList = (nums) => (nums.length ? nums.map((n) => `#${n}`).join(', ') : 'none');
  // Diff-style: the parked/hold lists barely change cycle-to-cycle, so report
  // "no change" when they're identical and only annotate the +/− delta otherwise,
  // instead of re-listing every number every cycle.
  const fmtParkLine = (label, list, delta) => {
    if (delta && !delta.changed) return `${label}: no change (${list.length})`;
    let line = `${label}: ${fmtList(list)}`;
    if (delta && delta.changed) {
      const parts = [];
      if (delta.added.length) parts.push(`+${delta.added.map((n) => `#${n}`).join(', ')}`);
      if (delta.removed.length) parts.push(`-${delta.removed.map((n) => `#${n}`).join(', ')}`);
      if (parts.length) line += ` (${parts.join(' ')})`;
    }
    return line;
  };

  log(
    `depths: ${WORKER_LANES.concat('queued')
      .map((l) => `${l} ${d.depths[l]}`)
      .join(' / ')}`,
  );
  log(fmtParkLine('parked (needs-human)', d.parked, d.parkedDelta));
  log(fmtParkLine('hold', d.hold, d.holdDelta));
  if (d.arrivals !== null) {
    log(`arrivals vs last cycle: ${d.arrivals.length ? d.arrivals.map((n) => `#${n}`).join(', ') : 'none'}`);
    log(`departures vs last cycle: ${d.departures.length ? d.departures.map((n) => `#${n}`).join(', ') : 'none'}`);
  } else {
    log('arrivals vs last cycle: (no prior snapshot)');
  }

  try {
    fs.mkdirSync(path.dirname(statePath), { recursive: true });
    fs.writeFileSync(
      statePath,
      JSON.stringify({ at: new Date().toISOString(), current: d.current, parked: d.parked, hold: d.hold }, null, 2),
    );
  } catch (err) {
    log(`digest: could not persist snapshot (${String(err.message).split('\n')[0]})`);
  }
}

function cmdSweep(args, { gh, log }, root) {
  const stateIdx = args.indexOf('--state');
  const windowIdx = args.indexOf('--window');
  const ack = args.includes('--ack');
  const statePath =
    stateIdx >= 0 && args[stateIdx + 1]
      ? args[stateIdx + 1]
      : path.join(root, '.sdlc-cache', 'last-sweep.json');
  const windowHours = windowIdx >= 0 && args[windowIdx + 1] ? Number(args[windowIdx + 1]) : 24;

  let sweptIssues = [];
  try {
    if (fs.existsSync(statePath)) {
      // `sweptPrs` was the pre-#27 (merged-PR keyed) marker; a marker file in
      // that shape is simply stale and ignored.
      sweptIssues = JSON.parse(fs.readFileSync(statePath, 'utf8')).sweptIssues ?? [];
    }
  } catch {
    sweptIssues = [];
  }

  const sinceMs = Number.isFinite(windowHours) ? Date.now() - windowHours * 3600000 : null;

  // Issues closed in the window — however they closed — with the OPEN issues
  // each was blocking (native `blocking` edges). Newest-updated first, so the
  // fetch stops at the first issue not touched since the cutoff (updatedAt ≥
  // closedAt); a fresh comment on an old closed issue merely makes it appear
  // and be filtered out by closedAt.
  const closedIssues = fetchIssueGraph(gh, 'CLOSED', {
    stopWhen: (i) => sinceMs !== null && i.updatedAt && new Date(i.updatedAt).getTime() <= sinceMs,
  });

  // --ack: the only mode that writes the marker. Run it AFTER processing the
  // work-list so a worker that dies mid-processing re-lists the same closes on
  // the next pass (at-least-once; the cascade bookkeeping is idempotent).
  if (ack) {
    const { nextSwept, newlyAcked } = computeSweepAck(closedIssues, { sinceMs, sweptIssues });
    try {
      fs.mkdirSync(path.dirname(statePath), { recursive: true });
      fs.writeFileSync(
        statePath,
        JSON.stringify({ at: new Date().toISOString(), sweptIssues: nextSwept }, null, 2),
      );
      log(
        newlyAcked.length
          ? `sweep: acked ${newlyAcked.length} close${newlyAcked.length === 1 ? '' : 's'} (${newlyAcked.map((n) => `#${n}`).join(', ')})`
          : 'sweep: ack — nothing new',
      );
    } catch (err) {
      log(`sweep: could not persist marker (${String(err.message).split('\n')[0]})`);
    }
    return;
  }

  const openIssues = fetchIssueGraph(gh, 'OPEN');
  const { items, empty } = computeSweep(closedIssues, openIssues, { sinceMs, sweptIssues });

  if (empty) {
    log('sweep: clear');
    return;
  }
  for (const it of items) {
    log(`closed #${it.number} (${oneLine(it.closedAt ?? '?')}) ${oneLine(it.title)}`);
    for (const d of it.dependents) {
      const verdict = d.flip
        ? `[unblocked${d.blocked ? ' — blocked → ready' : ''}]`
        : `[still blocked by ${d.remainingBlockers.map((n) => `#${n}`).join(', ')}]`;
      log(`  dependent #${d.number} ${verdict} ${oneLine(d.title)}`);
    }
  }
  log('sweep: run `sdlc sweep --ack` after processing to mark these swept');
}

/**
 * `sdlc deps [--apply]` — the readiness axis derived from native edges, plus
 * lint; `sdlc deps --migrate [--apply]` — prose `Depends on #n` lines → native
 * edges (dry-run by default). Edge writes go through the REST endpoint
 * (`POST issues/<n>/dependencies/blocked_by -F issue_id=<blocker databaseId>`);
 * label writes are ordinary `gh issue edit`s. Both are idempotent.
 */
function cmdDeps(args, { gh, log }) {
  const apply = args.includes('--apply');
  const migrate = args.includes('--migrate');
  const openIssues = fetchIssueGraph(gh, 'OPEN', { withBody: migrate });

  if (migrate) {
    // Prose in an untrusted, unvouched issue's body never drives a write (#17).
    const sources = openIssues.filter((i) => isIssueTrusted(i));
    const untrusted = openIssues
      .filter((i) => !isIssueTrusted(i) && parseProseDependencies(i.body, i.number).length)
      .map((i) => i.number);
    // Every issue an edge could target: open (already fetched) plus, for each
    // prose-referenced number not open, one REST lookup — cheaper than paging a
    // long closed backlog, and a 404 (deleted/transferred) is simply unknown.
    const known = {};
    for (const i of openIssues) known[i.number] = { id: i.id, state: 'OPEN' };
    const referenced = new Set(sources.flatMap((i) => parseProseDependencies(i.body, i.number)));
    for (const n of referenced) {
      if (known[n]) continue;
      try {
        const v = JSON.parse(gh(['api', `repos/{owner}/{repo}/issues/${n}`, '--jq', '{id: .id, state: .state, pull_request: (.pull_request != null)}']));
        if (v.pull_request) continue; // a PR number, not an issue — no edge possible
        known[n] = { id: v.id, state: String(v.state).toUpperCase() };
      } catch {
        // unknown — planDependencyMigration reports it as skipped
      }
    }
    const { proposals, skipped } = planDependencyMigration(sources, known);
    for (const n of untrusted) {
      log(`deps --migrate: skipped #${n} — untrusted author, not ${VOUCHED_LABEL}; prose ignored`);
    }
    if (!proposals.length && !skipped.length) {
      if (!untrusted.length) log('deps --migrate: no prose dependency declarations to migrate.');
      return;
    }
    for (const p of proposals) {
      log(`deps --migrate: #${p.number} blocked_by #${p.blocker} (${p.blockerState})`);
      if (apply) {
        if (p.blockerId == null) {
          log(`  skipped — no databaseId for #${p.blocker}`);
          continue;
        }
        gh(['api', '-X', 'POST', `repos/{owner}/{repo}/issues/${p.number}/dependencies/blocked_by`, '-F', `issue_id=${p.blockerId}`]);
        log(`  created edge #${p.number} ← #${p.blocker}`);
      }
    }
    for (const s of skipped) {
      log(`deps --migrate: skipped #${s.number} → #${s.blocker} — ${s.reason}`);
    }
    if (!apply && proposals.length) {
      log('deps --migrate: dry run — re-run with --apply to create the edges (prose stays as a human mirror).');
    }
    return;
  }

  const { edits, findings, blocked, ready } = computeDeps(openIssues);
  log(`deps: ${blocked.length} blocked (${blocked.map((n) => `#${n}`).join(', ') || '—'}), ${ready.length} ready (${ready.map((n) => `#${n}`).join(', ') || '—'})`);
  for (const e of edits) {
    const change = [
      e.add.length ? `+${e.add.join(', +')}` : null,
      e.remove.length ? `-${e.remove.join(', -')}` : null,
    ].filter(Boolean).join(' ');
    log(`deps: ${apply ? 'relabel' : 'would relabel'} #${e.number} ${change} — ${e.reason}`);
    if (apply) {
      const editArgs = ['issue', 'edit', String(e.number)];
      for (const l of e.remove) editArgs.push('--remove-label', l);
      for (const l of e.add) editArgs.push('--add-label', l);
      gh(editArgs);
    }
  }
  for (const f of findings) {
    log(`deps: LINT ${f.kind} #${f.number} — ${f.detail}`);
  }
  if (!edits.length && !findings.length) log('deps: labels match edges; lint clean');
  else if (!apply && edits.length) log('deps: run with --apply to write the derived labels');
}

/**
 * `sdlc cycle-prep [--apply]`: the whole fixed, zero-judgment pre-dispatch
 * sequence in one shot — mint → maint-lock → lanes → gate --reap → deps-migrate → deps → sweep →
 * (git-maint → worktree-sweep → conflict-scan) → maint-release — emitting one
 * delimited, machine-readable report so the dispatcher runs `cycle-prep`,
 * reads it, spawns workers, then `digest`.
 *
 * Semantics are identical to the individual subcommands (they are literally
 * invoked here): the run-id is minted internally and printed verbatim on its own
 * `run-id:` line; the machine maintenance lock guards Step 0a exactly as before —
 * the git/worktree/conflict maintenance trio runs ONLY while this run holds the
 * lock, and the lock is released at the end of that section regardless. A lock
 * held by another live run is a normal outcome (maintenance skipped, cycle
 * continues), NOT a cycle-prep failure, so its exit-1 signal is not propagated.
 * gate always reaps (verify-before-write, as dispatch Step 0 does). `--apply`
 * propagates to git-maint/node-modules/worktree-sweep/conflict-scan/deps
 * (default: preview — git-maint's `fetch origin --prune` is its one side effect).
 */
function cmdCyclePrep(args, deps, root) {
  const { log } = deps;
  const apply = args.includes('--apply');
  // `--issue <N>` focuses the cycle: it filters ONLY the lanes section's
  // eligibility to that issue — every other section stays global. Validated
  // before the run-id is minted so a bad value has no side effects.
  const focusIssue = parseFocusIssue(args);
  const runId = mintRunId();
  const startedAt = new Date().toISOString();

  // run-id first, on its own line, byte-identical to `sdlc mint` — the dispatcher
  // captures this as the cycle's single source of truth. `started:` stamps the
  // cycle start so digest can compute wall-clock duration.
  log(`run-id: ${runId}`);
  log(`started: ${startedAt}`);
  if (focusIssue) log(`focus: #${focusIssue}`);

  const section = (name) => log(`\n=== ${name} ===`);

  // Machine maintenance lock (dispatch Step -1). A held-by-other lock sets
  // exitCode 1 for the standalone command; here it is expected, so restore the
  // prior exit code — a skipped maintenance section is not a cycle-prep failure.
  section('maint-lock');
  const savedExit = process.exitCode;
  const lock = cmdMaintLock([runId], deps, root);
  const weHoldLock = lock.status === 'acquired' || lock.status === 'reaped';
  if (!weHoldLock) process.exitCode = savedExit;

  try {
    // Snapshot + per-issue wip gate + deps + close-sweep peek (dispatch Step 0) — run
    // every cycle whether or not we hold the maintenance lock.
    section('lanes');
    cmdLanes(focusIssue ? ['--issue', focusIssue] : [], deps, root);

    section('gate');
    cmdGate(['--reap'], deps, root);

    // Prose `Depends on #n` declarations → native edges, every cycle (not only
    // at adoption): an issue filed between cycles carries its dependencies as
    // prose the gate cannot see until an edge exists. Runs BEFORE the derived
    // label pass so a freshly converted edge yields `blocked` this same cycle.
    // Edge POSTs are idempotent and follow --apply; dry run otherwise. This is
    // the one pass that fetches issue bodies (its own GraphQL page set).
    section('deps-migrate');
    try {
      cmdDeps(apply ? ['--migrate', '--apply'] : ['--migrate'], deps, root);
    } catch (err) {
      log(`deps --migrate: skipped (${String(err.message).split('\n')[0]})`);
    }

    // Derived readiness labels + dependency lint (#27). Label writes are
    // idempotent bookkeeping, so they follow --apply like the other mutators;
    // the gate itself (computeLanes above) never depends on them.
    section('deps');
    try {
      cmdDeps(apply ? ['--apply'] : [], deps, root);
    } catch (err) {
      log(`deps: skipped (${String(err.message).split('\n')[0]})`);
    }

    section('sweep');
    try {
      cmdSweep([], deps, root);
    } catch (err) {
      log(`sweep: unavailable (${String(err.message).split('\n')[0]})`);
    }

    if (weHoldLock) {
      // Git + worktree maintenance (dispatch Step 0a) — only while holding the lock.
      section('git-maint');
      cmdGitMaint(apply ? ['--apply'] : [], deps, root);

      // Shared-node_modules freshness (dispatch Step 0a) — AFTER git-maint,
      // which is what brings a merged lockfile into the main tree, and BEFORE
      // this cycle's workers spawn. Never fails the cycle.
      section('node-modules');
      try {
        cmdNodeModules(apply ? ['--apply'] : [], deps, root);
      } catch (err) {
        log(`node-modules: skipped (${String(err.message).split('\n')[0]})`);
      }

      section('worktree-sweep');
      cmdWorktreeSweep(apply ? ['--apply'] : [], deps, root);

      section('conflict-scan');
      cmdConflictScan(apply ? ['--apply'] : [], deps, root);
    } else {
      section('maintenance');
      log(`maintenance: skipped (lock held by ${lock.owner ?? 'another run'}${lock.age ? `, ${lock.age}` : ''}) — Step 0a not run this cycle.`);
    }
  } finally {
    // Release at the end of the maintenance section (success or not), never at
    // cycle end — but only if this run actually acquired/reaped the lock.
    if (weHoldLock) {
      section('maint-release');
      cmdMaintRelease([runId], deps, root);
    }
  }

  section('summary');
  const maintNote = weHoldLock ? (apply ? 'applied' : 'previewed') : 'skipped';
  const focusNote = focusIssue ? `, focus #${focusIssue}` : '';
  log(`cycle-prep: run-id ${runId}, started ${startedAt}, maintenance ${maintNote}${focusNote}.`);
}

const USAGE = `sdlc — deterministic SDLC pipeline one-shots (reference implementation)

  Worker-side:
  sdlc claim    <issue> [<run-id> <lane>] [--verify]  add ${WIP_LABEL} + claim comment; --verify exits 1 on a lost race
  sdlc claim    --next <lane> <run-id>                CLI picks the next eligible issue for the lane + claims it; exits 1 with idle if none
  sdlc emit     <issue> <run-id> <ADVANCE|BOUNCE|PARK|CONTINUE|CLOSE> [--to <stage>] [--body <text>|--body-file <file>]
                                    post the sdlc:emit marker comment + do the outcome's label math
  sdlc advance  <issue> <to-stage>  validate + swap stage label, drop ${WIP_LABEL} (dispatcher-side swaps; workers use emit)
  sdlc context  <issue>             branch + status + issue labels/state + PRs
  sdlc thread   <issue>             issue text + comments with author trust; untrusted text withheld
  sdlc worktree <issue> [<branch>]  add a git worktree for the branch at ../<repo>-wt/<issue>
  sdlc comment  <issue> <file>      post a body-file comment (plumbing)
  sdlc dup-check "<keywords>" [--limit N] [--exclude <issue>]  rank open-issue dup candidates; exit 2 if any found, 0 if clean

  Dispatcher-side:
  sdlc gate     [--reap]            per-issue wip-lock ages (timeline-based) → LIVE/REAP/CLEAR; --reap re-verifies before writing
                                    each LIVE/REAP line ends "owner <run-id>" or "owner unknown"
  sdlc release  <issue> <run-id>    drop ${WIP_LABEL} only if <run-id> owns the live claim (any age)
  sdlc mint                         coin + print this cycle's run-id
  sdlc maint-lock    <run-id>       acquire the per-machine maintenance lock (exit 1 = held: skip Step 0a, never abort)
  sdlc maint-release <run-id>       release the maintenance lock (idempotent)
  sdlc lanes    [--issue <N>]       per-lane depth + eligibility + stage-label integrity; --issue filters eligibility to <N> + prints a focus verdict
  sdlc stage-repair <issue>         Step 0b: add stage:intake; refuses untrusted, held, shipped
  sdlc heal     [<lane>] [<issue>]  post-worker self-heal check (still locked?); lane-only auto-discovers stalled wip issues
                                    each STALLED line ends "owner <run-id>" or "owner unknown"
  sdlc git-maint [--apply]          fetch --prune (always), ff ${DEFAULT_BRANCH}, prune ancestry/squash-merged branches, PR state (dry run unless --apply)
  sdlc node-modules [--apply]       sync the main checkout's shared node_modules to package-lock.json (drift-gated)
  sdlc worktree-sweep [--apply]     remove clean issue-scoped worktrees whose branch is gone/PR-merged or issue closed (never a live sdlc:wip claim)
  sdlc conflict-scan [--apply]      nudge + bounce-to-build issues whose open PR conflicts with ${DEFAULT_BRANCH}
  sdlc deps     [--apply]           readiness labels (blocked/ready) derived from native issue dependencies + lint (label-only blocked, cycles)
  sdlc deps --migrate [--apply]     prose "Depends on #n" lines → native blocked_by edges (dry run unless --apply)
  sdlc sweep    [--state <file>] [--window <hours>]  closed issues → the open issues they were blocking (native edges; read-only)
  sdlc sweep --ack [--state <file>] [--window <hours>]  mark the window's closes swept (run AFTER processing the work-list)
  sdlc cycle-prep [--apply] [--issue <N>]  the whole pre-dispatch sequence in one shot (mint→maint-lock→lanes→gate --reap→deps-migrate→deps→sweep→git-maint→node-modules→worktree-sweep→conflict-scan→maint-release), one delimited report; --issue focuses only the lanes section on <N>
  sdlc digest   [--state <file>]    depths, parked/hold, arrivals-diff vs last cycle

Stages: ${STAGES.join(' → ')}`;

const COMMANDS = {
  claim: cmdClaim,
  emit: cmdEmit,
  advance: cmdAdvance,
  'stage-repair': cmdStageRepair,
  context: cmdContext,
  thread: cmdThread,
  worktree: cmdWorktree,
  comment: cmdComment,
  'dup-check': cmdDupCheck,
  gate: cmdGate,
  release: cmdRelease,
  mint: cmdMint,
  'maint-lock': cmdMaintLock,
  'maint-release': cmdMaintRelease,
  lanes: cmdLanes,
  heal: cmdHeal,
  'git-maint': cmdGitMaint,
  'node-modules': cmdNodeModules,
  'worktree-sweep': cmdWorktreeSweep,
  'conflict-scan': cmdConflictScan,
  deps: cmdDeps,
  sweep: cmdSweep,
  'cycle-prep': cmdCyclePrep,
  digest: cmdDigest,
};

/**
 * Run one sdlc command. `deps` is injectable so tests can supply fake gh/git
 * executors and capture the exact CLI invocations. Returns nothing; throws
 * SdlcError on user error.
 */
export function runSdlc(argv, deps = {}) {
  const {
    gh = defaultGh,
    git = defaultGit,
    npm = defaultNpm,
    log = (msg) => console.log(msg),
    root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..', '..'),
    statSize,
  } = deps;
  const [command, ...rest] = argv;
  if (!command || command === '--help' || command === '-h') {
    log(USAGE);
    return;
  }
  const handler = COMMANDS[command];
  if (!handler) {
    throw new SdlcError(`unknown command "${command}"`, { verbatimTail: `\n${USAGE}` });
  }
  handler(rest, { gh, git, npm, log, statSize }, root);
}

// Only run when invoked directly, so tests can import the pure helpers.
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    runSdlc(process.argv.slice(2));
  } catch (err) {
    if (err instanceof SdlcError) {
      for (const line of formatRefusal(err)) console.error(line);
      process.exit(1);
    }
    // Anything else is the CLI breaking, not refusing: tagged lines, exit 70.
    for (const line of formatFailure(err, { debug: isDebugEnabled(process.env) })) {
      console.error(line);
    }
    process.exitCode = ERROR_EXIT_CODE;
  }
}

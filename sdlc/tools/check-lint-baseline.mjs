#!/usr/bin/env node
/**
 * ESLint error-count ratchet (per-rule baseline gate) — reference implementation.
 *
 * A lane gate of "run `<LINT_CMD>` clean" is unenforceable on any adopter with
 * a lint backlog: a worker cannot tell its own breakage from inherited errors,
 * so the gate is either ignored or blocks everything. This guard grandfathers
 * the existing errors **per rule id** and fails only on growth — counts may
 * hold or shrink, never grow — so the backlog burns down opportunistically
 * (per file, when touched) while new code cannot add to it.
 *
 * Comparison walks the **union** of baseline and current rule ids, so a rule id
 * that is not in the baseline at all (a newly introduced error class) also
 * fails, not just growth of an already-red rule.
 *
 * Determinism across hosts is the whole value of the gate:
 *   - counting runs through the ESLint Node API (no shell-quoting / output-size
 *     differences between a Windows dev host and Linux CI);
 *   - `cache: false` always — a stale `.eslintcache` written by an interactive
 *     `eslint --cache` run would yield phantom counts;
 *   - rules that resolve imports (e.g. `n/no-missing-import`) need an installed
 *     tree, so only run `--update` from a clean, fully installed checkout.
 *
 * Zero dependencies of its own: ESLint is resolved from the adopting repo
 * (`eslint` must be a devDependency there). This template repo has no ESLint
 * config, so the script is exercised here through its pure helpers only; the
 * full-tree assertion is deliberately a CI step in the adopter, not a unit test
 * (a repo-wide lint can take tens of seconds).
 *
 *   node sdlc/tools/check-lint-baseline.mjs              # check (CI + lane gate)
 *   node sdlc/tools/check-lint-baseline.mjs --update     # re-baseline after a burn-down
 *   node sdlc/tools/check-lint-baseline.mjs --baseline <path>   # non-default baseline file
 *
 * Exit codes: 0 within baseline · 1 growth detected · 2 the check could not run:
 * ESLint failed to load or run, or the baseline is unreadable or malformed (not
 * a baseline verdict).
 */

import crypto from 'crypto';
import fs from 'fs';
import os from 'os';
import path from 'path';
import { createRequire } from 'module';
import { fileURLToPath } from 'url';

/** Repo root, resolved from this script's location (sdlc/tools/ → ../..). */
export const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');

/** Default committed baseline: sibling of this script so it travels with `sdlc/tools/`. */
export const BASELINE_PATH = path.join(REPO_ROOT, 'sdlc', 'tools', 'lint-baseline.json');

/**
 * Bucket key for severity-2 messages with no rule id — parse errors and config
 * failures. Baselined at 0 (absent), so a syntax error fails the gate.
 */
export const FATAL_KEY = '(parse-error)';

/**
 * Load the adopting repo's ESLint class. Resolved relative to `cwd` (not this
 * file) so a copied `sdlc/tools/` finds the project's own devDependency.
 * @param {string} [cwd=REPO_ROOT]
 * @returns {Promise<typeof import('eslint').ESLint>}
 */
export async function loadESLint(cwd = REPO_ROOT) {
  const require = createRequire(path.join(cwd, 'package.json'));
  const resolved = require.resolve('eslint');
  const mod = await import(pathToFileUrl(resolved));
  return mod.ESLint ?? mod.default?.ESLint;
}

function pathToFileUrl(p) {
  // Windows absolute paths need the file:// scheme for dynamic import().
  return new URL(`file://${p.startsWith('/') ? '' : '/'}${p.replace(/\\/g, '/')}`).href;
}

/**
 * Lint the whole repo through the ESLint Node API.
 * @param {string} [cwd=REPO_ROOT] - directory to lint
 * @param {object} [options={}] - extra ESLint constructor options (tests use
 *   `overrideConfigFile`/`overrideConfig` to lint a temp dir)
 * @param {object} [ESLintClass] - injected class (tests); default: loaded from `cwd`
 * @returns {Promise<Array<object>>} ESLint LintResult entries
 */
export async function lintRepo(cwd = REPO_ROOT, options = {}, ESLintClass = null) {
  const ESLint = ESLintClass ?? (await loadESLint(cwd));
  const eslint = new ESLint({ cwd, cache: false, ...options });
  return eslint.lintFiles(['.']);
}

/**
 * Tally error-severity messages per rule id.
 *
 * Warnings (severity 1) and `suppressedMessages` are excluded — warnings are
 * policy, not a gate, and suppressed messages are already opted out by a
 * disable comment.
 * @param {Array<object>} results - ESLint LintResult entries
 * @returns {Record<string, number>} rule id → error count
 */
export function aggregateCounts(results) {
  const counts = {};
  for (const result of results ?? []) {
    for (const message of result?.messages ?? []) {
      if (message?.severity !== 2) continue;
      const key = message.ruleId ?? FATAL_KEY;
      counts[key] = (counts[key] ?? 0) + 1;
    }
  }
  return counts;
}

/**
 * Compare current per-rule counts against a baseline. A rule above baseline is a
 * violation; a rule below is a (passing) ratchet opportunity. Iterates the union
 * of both key sets, so a rule id absent from the baseline but present now is a
 * violation with `base: 0`.
 * @param {Record<string, number>} counts
 * @param {Record<string, number>} baseline
 * @returns {{ok:boolean, violations:Array<{rule:string,base:number,cur:number}>, decreases:Array<{rule:string,base:number,cur:number}>}}
 */
export function compareToBaseline(counts, baseline) {
  const violations = [];
  const decreases = [];
  const rules = new Set([...Object.keys(baseline ?? {}), ...Object.keys(counts ?? {})]);
  for (const rule of [...rules].sort()) {
    const cur = counts?.[rule] ?? 0;
    const base = baseline?.[rule] ?? 0;
    if (cur > base) violations.push({ rule, base, cur });
    else if (cur < base) decreases.push({ rule, base, cur });
  }
  return { ok: violations.length === 0, violations, decreases };
}

/** First line of an error message (never a stack continuation). */
function firstLine(message) {
  return String(message).split(/\r?\n|\r/)[0];
}

/** `text` with every control character (and U+2028/U+2029) replaced by `?`, so it stays one line. */
function maskControls(text) {
  return String(text ?? '').replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g, '?');
}

/**
 * Read a committed baseline, or `{}` when absent (every rule then baselines at
 * 0, i.e. any error fails). An unreadable file, invalid JSON, or a value that
 * is not a flat object of rule id → non-negative integer count throws an
 * `Error` with a one-line message naming the file.
 * @param {string} [file=BASELINE_PATH]
 * @returns {Record<string, number>}
 */
export function readBaseline(file = BASELINE_PATH) {
  if (!fs.existsSync(file)) return {};
  let text;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (err) {
    throw new Error(`cannot read baseline ${file}: ${firstLine(err?.message)}`);
  }
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    throw new Error(`baseline ${file} is not valid JSON: ${firstLine(err?.message)}`);
  }
  const valid =
    parsed !== null &&
    typeof parsed === 'object' &&
    !Array.isArray(parsed) &&
    Object.values(parsed).every((v) => Number.isInteger(v) && v >= 0);
  if (!valid) {
    throw new Error(`baseline ${file} must be a JSON object of rule id to non-negative integer count`);
  }
  return parsed;
}

/**
 * Write a baseline with sorted keys (stable diffs) and a trailing newline.
 * @param {Record<string, number>} counts
 * @param {string} [file=BASELINE_PATH]
 * @returns {void}
 */
export function writeBaseline(counts, file = BASELINE_PATH) {
  const sorted = {};
  for (const rule of Object.keys(counts).sort()) sorted[rule] = counts[rule];
  fs.writeFileSync(file, `${JSON.stringify(sorted, null, 2)}\n`);
}

/** Total of all per-rule counts. */
export function total(counts) {
  return Object.values(counts ?? {}).reduce((sum, n) => sum + n, 0);
}

/** Default re-baseline command named in the report. */
const DEFAULT_UPDATE_HINT = 'node sdlc/tools/check-lint-baseline.mjs --update';

/** At most this many violating rules are listed on the console; the rest go to the detail file. */
export const MAX_LISTED_RULES = 20;

/**
 * A predictable per-cwd detail path under `os.tmpdir()`. Kept exported for
 * compatibility only: `main()` no longer uses it, because a predictable name
 * in a shared temp directory can be pre-created by another user. `main()`
 * uses `createDetailFile` (a fresh private directory) instead.
 * @param {string} cwd
 * @returns {string}
 */
export function defaultDetailPath(cwd) {
  const key = crypto.createHash('sha1').update(String(cwd)).digest('hex').slice(0, 8);
  return path.join(os.tmpdir(), `lint-baseline-${key}.txt`);
}

/**
 * Path for the full per-rule violation list, inside a **fresh private
 * directory** (`fs.mkdtempSync`: random suffix, mode 0700 on POSIX), so no
 * other user can pre-create or plant a symlink at it. Creates the directory
 * only; the file itself is created exclusively (`wx`) by `checkAndReport`.
 * @param {string} [prefix] - mkdtemp prefix (default `<tmpdir>/lint-baseline-`)
 * @returns {string} `<prefix>XXXXXX/detail.txt`
 */
export function createDetailFile(prefix = path.join(os.tmpdir(), 'lint-baseline-')) {
  return path.join(fs.mkdtempSync(prefix), 'detail.txt');
}

/**
 * Lines + exit code for "the baseline file is unreadable or malformed" (exit 2).
 * Pure; only the first line of `err.message` is shown, never a stack.
 * @param {Error} err
 * @param {string} file - the baseline path
 * @returns {{code:number, lines:string[]}}
 */
export function reportBaselineFailure(err, file) {
  return {
    code: 2,
    lines: [
      `lint-baseline: could not read baseline — ${firstLine(err?.message)}`,
      `lint-baseline: next: fix or regenerate ${maskControls(file)} (from a clean, installed checkout: ` +
        `${DEFAULT_UPDATE_HINT}; burn-down rules apply) and re-run; this is not a baseline verdict.`,
    ],
  };
}

/**
 * Render the check outcome as log lines + exit code. Pure, so the CLI surface is
 * testable without ESLint. On FAIL the violation list is capped at `maxRules`,
 * `detail` carries every violation line (for the detail file), and the last
 * line is a single `lint-baseline: next:` remediation for an agent reader.
 * @param {Record<string, number>} counts
 * @param {Record<string, number>} baseline
 * @param {string} [updateHint] - the command that re-baselines
 * @param {{maxRules?:number, detailFile?:string|null}} [options]
 * @returns {{code:number, lines:string[], detail:string[]}}
 */
export function reportCheck(
  counts,
  baseline,
  updateHint = DEFAULT_UPDATE_HINT,
  { maxRules = MAX_LISTED_RULES, detailFile = null } = {},
) {
  const { ok, violations, decreases } = compareToBaseline(counts, baseline);
  const lines = [];
  if (!ok) {
    const detail = violations.map((v) => `  ${v.rule}: ${v.cur} > baseline ${v.base} (+${v.cur - v.base})`);
    lines.push('lint-baseline: FAIL — new ESLint errors detected.');
    lines.push('Fix them in the files you touched; the backlog is grandfathered, growth is not.');
    lines.push(...detail.slice(0, maxRules));
    if (detail.length > maxRules) lines.push(`  … and ${detail.length - maxRules} more rules.`);
    if (detailFile) lines.push(`Full per-rule list: ${detailFile}`);
    lines.push(
      'lint-baseline: next: fix the new errors in the files you changed and re-run this check; ' +
        `do not re-baseline to pass (${updateHint} is for an intentional burn-down only).`,
    );
    return { code: 1, lines, detail };
  }
  if (decreases.length > 0) {
    lines.push('lint-baseline: OK — and some rules shrank. Lock in the ratchet with:');
    lines.push(`  ${updateHint}`);
    for (const d of decreases) lines.push(`  ${d.rule}: ${d.cur} < baseline ${d.base} (-${d.base - d.cur})`);
    return { code: 0, lines, detail: [] };
  }
  lines.push(
    `lint-baseline: OK — ${total(counts)} errors across ${Object.keys(counts).length} rules, within baseline.`,
  );
  return { code: 0, lines, detail: [] };
}

/**
 * Lines + exit code for "ESLint could not be loaded or run" (exit 2). Pure.
 * @param {Error} err
 * @returns {{code:number, lines:string[]}}
 */
export function reportLoadFailure(err) {
  return {
    code: 2,
    lines: [
      `lint-baseline: could not run ESLint — ${String(err?.message).split('\n')[0]}`,
      '(eslint must be installed in this repo; run from the repo root.)',
      'lint-baseline: next: make eslint resolvable as a devDependency through the shared install ' +
        '(never `npm install` inside a worktree) and re-run from the repo root; ' +
        'this is not a baseline verdict, so do not re-baseline.',
    ],
  };
}

/**
 * Run `reportCheck` and, on FAIL, write the full violation list to
 * `detailFile`. The open uses flag `wx` (`O_CREAT | O_EXCL`), so it fails if
 * anything already exists at the path; POSIX documents that `O_EXCL` also
 * refuses a symlink at the path rather than following it. `detailFile` may
 * be a path or a factory returning one; a factory is called only on FAIL. A
 * failed factory or write degrades to the uncapped console list plus a
 * warning; the `next:` remediation stays the last line either way.
 * @param {Record<string, number>} counts
 * @param {Record<string, number>} baseline
 * @param {{detailFile?:string|(() => string)|null, updateHint?:string, maxRules?:number}} [options]
 * @returns {{code:number, lines:string[]}}
 */
export function checkAndReport(
  counts,
  baseline,
  { detailFile = null, updateHint = DEFAULT_UPDATE_HINT, maxRules = MAX_LISTED_RULES } = {},
) {
  if (!detailFile || compareToBaseline(counts, baseline).ok) {
    const report = reportCheck(counts, baseline, updateHint, { maxRules, detailFile: null });
    return { code: report.code, lines: report.lines };
  }
  try {
    const file = typeof detailFile === 'function' ? detailFile() : detailFile;
    const report = reportCheck(counts, baseline, updateHint, { maxRules, detailFile: file });
    fs.writeFileSync(file, `${report.detail.join('\n')}\n`, { flag: 'wx' });
    return { code: report.code, lines: report.lines };
  } catch (err) {
    const full = reportCheck(counts, baseline, updateHint, { maxRules: Infinity, detailFile: null });
    const lines = [...full.lines];
    lines.splice(
      lines.length - 1,
      0,
      `lint-baseline: could not write full list (${String(err?.message).split('\n')[0]})`,
    );
    return { code: full.code, lines };
  }
}

/** Parse argv: `--update`, `--baseline <path>`. */
export function parseArgs(argv) {
  const out = { update: false, baseline: BASELINE_PATH };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--update') out.update = true;
    else if (argv[i] === '--baseline' && argv[i + 1]) out.baseline = path.resolve(argv[++i]);
  }
  return out;
}

/** CLI entry: check (default) or re-baseline (--update). */
async function main() {
  const { update, baseline: baselineFile } = parseArgs(process.argv.slice(2));
  // Check mode reads the baseline first, so a bad baseline fails fast with a
  // structured exit 2 (no stack, no ESLint needed). --update never reads it.
  let baseline = null;
  if (!update) {
    try {
      baseline = readBaseline(baselineFile);
    } catch (err) {
      const { code, lines } = reportBaselineFailure(err, baselineFile);
      for (const line of lines) console.error(line);
      process.exit(code);
    }
  }
  let counts;
  try {
    counts = aggregateCounts(await lintRepo(process.cwd()));
  } catch (err) {
    const { code, lines } = reportLoadFailure(err);
    for (const line of lines) console.error(line);
    process.exit(code);
  }

  if (update) {
    writeBaseline(counts, baselineFile);
    console.log(
      `lint-baseline: updated → ${total(counts)} errors across ${Object.keys(counts).length} rules (${baselineFile}).`,
    );
    return;
  }

  const { code, lines } = checkAndReport(counts, baseline, {
    detailFile: () => createDetailFile(),
  });
  for (const line of lines) (code ? console.error : console.log)(line);
  // A CI gate has to fail the process; a throw would print a stack instead of
  // the per-rule diff above.
  if (code) process.exit(code);
}

// Run only when invoked as a script (not when imported by tests).
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await main();
}

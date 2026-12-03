#!/usr/bin/env node
/**
 * Meta-drift guard for AI agent/skill/lane-prompt config.
 *
 * Catches the mechanical-detectable drift class that `sync:claude-config:check`
 * does not (see issue #490 / the #454 meta-audit follow-up):
 *
 *   1. Agent shims growing back into content-copies. `.github/agents/*.agent.md`
 *      are shims — the real content lives in skills. If a body balloons past the
 *      cap it is almost certainly a restated skill table (finding #1).
 *   2. Dangling `proj-*` references. Any `proj-<name>` mentioned in the lane
 *      prompts, agent shims, or copilot-instructions must resolve to a real
 *      `.github/skills/<name>/SKILL.md` OR a `.github/agents/<name>.agent.md`
 *      (finding #2/#3 — a prompt hard-depending on a skill that isn't there).
 *   3. SKILL.md files exceeding the L2 length cap from `proj-agent-skill`.
 *   4. The Caveman-mode hook drifting from its canonical L1 text. The
 *      `## Caveman mode` section of copilot-instructions.md is the source of
 *      truth; the `UserPromptSubmit` hook in `.claude/settings.json` must carry
 *      the same paragraph verbatim (whitespace-normalised).
 *   5. CRLF or mixed line endings committed to the index (`git ls-files --eol`
 *      reports `i/crlf` or `i/mixed`). Checkouts are LF via .gitattributes; a
 *      committed CRLF file would make every checkout's bytes machine-dependent.
 *      Skipped (with a note) outside a git checkout.
 *   6. copilot-instructions.md (L1) exceeding the L1 length cap stated in L1
 *      itself and in `proj-doc-tiers`. Same line count as rule 3.
 *   7. The clarification-marker anchor (`[NEEDS CLARIFICATION:`) missing from
 *      sdlc/README.md (which defines it) or the intake/design lane prompts
 *      (which enforce it), or the mention-rule anchor (`mention, not a marker`)
 *      missing from any of the same three files. A missing file counts as
 *      missing both anchors.
 *   8. A doc's optional-key list falling out of step with the optional keys in
 *      sdlc/PROFILE.md (`PROFILE_OPTIONAL_KEY_DOCS`: the adoption guide's
 *      table, the gh-issue worked example, the Composability profile skeleton).
 *      A missing doc or region counts as missing every key.
 *
 * Intentionally dumb: line counts + a reference regex, no markdown parsing.
 *
 * Usage:
 *   node scripts/check-meta-drift.mjs   # exit 1 if any drift is detected
 */

import { execFileSync } from 'child_process';
import { promises as fs } from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SKILLS_DIR = path.join(ROOT, '.github', 'skills');
const AGENTS_DIR = path.join(ROOT, '.github', 'agents');
const SDLC_DIR = path.join(ROOT, 'sdlc');
const SDLC_LANES_DIR = path.join(SDLC_DIR, 'lanes');
const COPILOT_INSTRUCTIONS = path.join(ROOT, '.github', 'copilot-instructions.md');
const CLAUDE_SETTINGS = path.join(ROOT, '.claude', 'settings.json');

// Agent files are shims; the largest legitimate shim body today is ~54 lines
// (proj-researcher). A content-copy drift blows well past this. Headroom
// keeps the check green on current files while still catching the drift class.
export const AGENT_BODY_LINE_CAP = 70;

// L2 length cap declared by the proj-agent-skill skill.
export const SKILL_LINE_CAP = 400;

// L1 length cap declared in copilot-instructions.md and proj-doc-tiers.
export const L1_LINE_CAP = 100;

// Literal anchor of the clarification marker defined in sdlc/README.md (issue #29).
export const CLARIFICATION_MARKER = '[NEEDS CLARIFICATION:';

// Literal phrase stating the mention rule: the marker syntax inside a code span or
// code block is a mention, not an open marker (issue #29).
export const CLARIFICATION_MENTION_ANCHOR = 'mention, not a marker';

// Core files that must define or enforce the marker (repo-relative POSIX paths).
export const CLARIFICATION_MARKER_FILES = [
  'sdlc/README.md',
  'sdlc/lanes/intake.md',
  'sdlc/lanes/design.md',
];

// Docs whose optional-key lists must name every optional key in sdlc/PROFILE.md
// (rule 8, issue #63). Each region runs from the first line matching `start` to
// the first later line matching `end` that follows a table row in the region.
export const PROFILE_OPTIONAL_KEY_DOCS = [
  // The optional-keys table, from its lead-in line to the blank line after the table.
  { path: 'docs/Development_SdlcAdoption.md', start: /^Optional keys/, end: /^\s*$/ },
  // The worked example's whole `## Keys` section.
  { path: 'docs/Development_SdlcProfileExample.md', start: /^## Keys\s*$/, end: /^## / },
  // The `| optional…` rows of the profile skeleton.
  { path: 'docs/Development_SdlcComposability.md', start: /^\| optional/, end: /^(?!\| optional)/ },
];

// Shorthand the profile skeleton uses for keys it lists together (explicit, not fuzzy).
const OPTIONAL_KEY_ALIASES = {
  MIGRATE_DOWN_CMD: 'MIGRATIONS_DIR (+ down/up/dump)',
  MIGRATE_UP_CMD: 'MIGRATIONS_DIR (+ down/up/dump)',
  SCHEMA_DUMP: 'MIGRATIONS_DIR (+ down/up/dump)',
};

const isTableRow = (line) => line.trimStart().startsWith('|');

/** Optional key names from the table under the `Optional` line of sdlc/PROFILE.md. */
export function extractProfileOptionalKeys(profileText) {
  const lines = String(profileText ?? '').split(/\r?\n/);
  const at = lines.findIndex((l) => l.startsWith('Optional'));
  if (at === -1) {
    return [];
  }
  const keys = [];
  let seenTable = false;
  for (const line of lines.slice(at + 1)) {
    if (!isTableRow(line)) {
      if (seenTable) {
        break; // end of the table
      }
      continue; // lead-in prose or blank lines before the table
    }
    seenTable = true;
    const firstCell = line.split('|')[1] ?? '';
    for (const m of firstCell.matchAll(/`([A-Z][A-Z0-9_]*)`/g)) {
      keys.push(m[1]);
    }
  }
  return keys;
}

/** The text of one `PROFILE_OPTIONAL_KEY_DOCS` region in `text`, or null when absent. */
export function extractKeyRegion(text, region) {
  const lines = String(text ?? '').split(/\r?\n/);
  const at = lines.findIndex((l) => region.start.test(l));
  if (at === -1) {
    return null;
  }
  let seenTable = false;
  let stop = lines.length;
  for (let i = at; i < lines.length; i++) {
    if (seenTable && i > at && region.end.test(lines[i])) {
      stop = i;
      break;
    }
    if (isTableRow(lines[i])) {
      seenTable = true;
    }
  }
  return lines.slice(at, stop).join('\n');
}

/** Keys of `keys` not listed in `regionText` (null = region not found: every key). */
export function missingOptionalKeys(keys, regionText) {
  if (typeof regionText !== 'string') {
    return [...keys];
  }
  return keys.filter((key) => {
    const word = new RegExp(`(?<![A-Za-z0-9_])${key}(?![A-Za-z0-9_])`);
    const alias = OPTIONAL_KEY_ALIASES[key];
    return !word.test(regionText) && !(alias && regionText.includes(alias));
  });
}

/** Paths of `{path, text}` entries whose text lacks the literal `marker`, in input order. */
export function filesMissingMarker(entries, marker) {
  return (entries ?? [])
    .filter((e) => typeof e?.text !== 'string' || !e.text.includes(marker))
    .map((e) => e.path);
}

// Matches an proj-* reference token. Trailing punctuation (backticks, commas,
// slashes for possessive `proj-x/y`) is excluded by the char class.
const REF_RE = /proj-[a-z0-9]+(?:-[a-z0-9]+)*/g;

/** Count body lines of an agent file (everything after the closing frontmatter `---`). */
export function agentBodyLineCount(raw) {
  const match = raw.match(/^---\r?\n[\s\S]*?\r?\n---\r?\n([\s\S]*)$/);
  const body = match ? match[1] : raw;
  // Drop a single trailing newline so a file ending in "\n" isn't counted as an extra blank line.
  const normalized = body.replace(/\r?\n$/, '');
  if (normalized === '') {
    return 0;
  }
  return normalized.split(/\r?\n/).length;
}

/** Count lines of a whole file (a single trailing newline does not add a line). */
export function fileLineCount(raw) {
  return raw.replace(/\r?\n$/, '').split(/\r?\n/).length;
}

/** True when the file has more than `cap` lines by `fileLineCount`. */
export function exceedsLineCap(raw, cap) {
  return fileLineCount(raw) > cap;
}

/** Extract the unique set of proj-* reference tokens from text. */
export function extractRefs(text) {
  return new Set(text.match(REF_RE) ?? []);
}

const CAVEMAN_PREFIX = 'Caveman mode: ';

function normalizeWs(text) {
  return text.replace(/\s+/g, ' ').trim();
}

/** Body of the `## Caveman mode` section in L1 (up to the next `## ` heading), or null. */
export function extractCavemanSection(l1Text) {
  const m = l1Text.match(/^## Caveman mode\r?\n([\s\S]*?)(?=^## |(?![\s\S]))/m);
  return m ? m[1] : null;
}

/** The rule text the UserPromptSubmit hook injects (after the `Caveman mode: ` prefix), or null. */
export function extractCavemanHookRule(settingsJson) {
  const hooks = settingsJson?.hooks?.UserPromptSubmit ?? [];
  for (const group of hooks) {
    for (const hook of group.hooks ?? []) {
      const cmd = hook.command ?? '';
      const idx = cmd.indexOf(CAVEMAN_PREFIX);
      if (idx === -1) {
        continue;
      }
      // Payload is a JSON string literal inside an echo; take up to the closing quote.
      const rest = cmd.slice(idx + CAVEMAN_PREFIX.length);
      const end = rest.indexOf('"');
      return end === -1 ? rest : rest.slice(0, end);
    }
  }
  return null;
}

/** True when the hook rule text appears verbatim (whitespace-normalised) in the L1 section. */
export function cavemanHookMatchesL1(l1Text, settingsJson) {
  const section = extractCavemanSection(l1Text);
  const rule = extractCavemanHookRule(settingsJson);
  if (section === null || rule === null) {
    return false;
  }
  return normalizeWs(section).includes(normalizeWs(rule));
}

// Index EOL states that mean a CRLF (or mixed) file was committed.
const BAD_INDEX_EOL = new Set(['i/crlf', 'i/mixed']);

/**
 * Paths whose committed (index) content has CRLF or mixed line endings, parsed from
 * `git ls-files --eol -z` output: NUL-separated records of `<i/..> <w/..> <attr/..>`,
 * a TAB, then the path.
 */
export function findIndexEolViolations(lsFilesEolZ) {
  const violations = [];
  for (const record of (lsFilesEolZ ?? '').split('\0')) {
    const tab = record.indexOf('\t');
    if (tab === -1) {
      continue; // empty trailing record or unparsable line
    }
    const indexEol = record.slice(0, tab).trim().split(/\s+/)[0];
    if (BAD_INDEX_EOL.has(indexEol)) {
      violations.push(record.slice(tab + 1));
    }
  }
  return violations;
}

async function readDirEntries(dir) {
  try {
    return await fs.readdir(dir, { withFileTypes: true });
  } catch {
    return [];
  }
}

/** Set of valid proj-* names: skill directory names + agent file basenames. */
async function collectKnownNames() {
  const known = new Set();

  for (const entry of await readDirEntries(SKILLS_DIR)) {
    if (entry.isDirectory() && entry.name.startsWith('proj-')) {
      known.add(entry.name);
    }
  }
  for (const entry of await readDirEntries(AGENTS_DIR)) {
    if (entry.isFile() && entry.name.endsWith('.agent.md')) {
      known.add(entry.name.replace(/\.agent\.md$/, ''));
    }
  }
  return known;
}

async function listFiles(dir, filter) {
  return (await readDirEntries(dir))
    .filter((e) => e.isFile() && filter(e.name))
    .map((e) => path.join(dir, e.name));
}

/** Files whose proj-* references must all resolve. */
async function referenceSources() {
  const files = [
    ...(await listFiles(SDLC_DIR, (n) => n.endsWith('.md'))),
    ...(await listFiles(SDLC_LANES_DIR, (n) => n.endsWith('.md'))),
    ...(await listFiles(AGENTS_DIR, (n) => n.endsWith('.agent.md'))),
  ];
  try {
    await fs.access(COPILOT_INSTRUCTIONS);
    files.push(COPILOT_INSTRUCTIONS);
  } catch {
    // copilot-instructions.md absent — skip.
  }
  return files;
}

async function main() {
  const errors = [];

  // Rule 1: agent shim body size.
  for (const file of await listFiles(AGENTS_DIR, (n) => n.endsWith('.agent.md'))) {
    const raw = await fs.readFile(file, 'utf8');
    const lines = agentBodyLineCount(raw);
    if (lines > AGENT_BODY_LINE_CAP) {
      errors.push(
        `${path.relative(ROOT, file)}: agent body is ${lines} lines (cap ${AGENT_BODY_LINE_CAP}). ` +
          `Agents are shims — move content into the matching skill.`,
      );
    }
  }

  // Rule 2: dangling proj-* references.
  const known = await collectKnownNames();
  for (const file of await referenceSources()) {
    const text = await fs.readFile(file, 'utf8');
    for (const ref of extractRefs(text)) {
      if (!known.has(ref)) {
        errors.push(
          `${path.relative(ROOT, file)}: references "${ref}" but no ` +
            `.github/skills/${ref}/SKILL.md or .github/agents/${ref}.agent.md exists.`,
        );
      }
    }
  }

  // Rule 3: SKILL.md length cap.
  for (const entry of await readDirEntries(SKILLS_DIR)) {
    if (!entry.isDirectory()) {
      continue;
    }
    const skillPath = path.join(SKILLS_DIR, entry.name, 'SKILL.md');
    let raw;
    try {
      raw = await fs.readFile(skillPath, 'utf8');
    } catch {
      continue; // no SKILL.md in this dir
    }
    const lines = fileLineCount(raw);
    if (lines > SKILL_LINE_CAP) {
      errors.push(
        `${path.relative(ROOT, skillPath)}: ${lines} lines exceeds the L2 cap of ${SKILL_LINE_CAP}.`,
      );
    }
  }

  // Rule 4: caveman hook text == L1 canonical text.
  try {
    const l1 = await fs.readFile(COPILOT_INSTRUCTIONS, 'utf8');
    const settings = JSON.parse(await fs.readFile(CLAUDE_SETTINGS, 'utf8'));
    if (extractCavemanHookRule(settings) !== null && !cavemanHookMatchesL1(l1, settings)) {
      errors.push(
        '.claude/settings.json: the Caveman-mode UserPromptSubmit hook text is not present verbatim in ' +
          'the `## Caveman mode` section of .github/copilot-instructions.md. L1 is canonical; update the hook.',
      );
    }
  } catch {
    // Either file absent or unparsable — nothing to compare.
  }

  // Rule 5: no CRLF or mixed line endings committed to the index.
  let lsFilesEol = null;
  try {
    lsFilesEol = execFileSync('git', ['ls-files', '--eol', '-z'], {
      cwd: ROOT,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      maxBuffer: 64 * 1024 * 1024,
    });
  } catch {
    console.error('Rule 5 (index line endings) skipped: `git ls-files --eol` unavailable here.');
  }
  for (const file of lsFilesEol === null ? [] : findIndexEolViolations(lsFilesEol)) {
    errors.push(
      `${file}: committed with CRLF or mixed line endings. Convert it to LF and run ` +
        '`git add --renormalize .` (the repo .gitattributes pins eol=lf).',
    );
  }

  // Rule 6: L1 length cap.
  let l1Raw = null;
  try {
    l1Raw = await fs.readFile(COPILOT_INSTRUCTIONS, 'utf8');
  } catch {
    // copilot-instructions.md absent — skip.
  }
  if (l1Raw !== null && exceedsLineCap(l1Raw, L1_LINE_CAP)) {
    errors.push(
      `${path.relative(ROOT, COPILOT_INSTRUCTIONS)}: ${fileLineCount(l1Raw)} lines exceeds the L1 cap of ` +
        `${L1_LINE_CAP}. Move detail to an L2 skill or L3 doc and leave a pointer (see proj-doc-tiers).`,
    );
  }

  // Rule 7: clarification-marker anchor present in the core files that define/enforce it.
  const markerEntries = [];
  for (const rel of CLARIFICATION_MARKER_FILES) {
    let text = null;
    try {
      text = await fs.readFile(path.join(ROOT, ...rel.split('/')), 'utf8');
    } catch {
      // Missing file — counts as missing the marker.
    }
    markerEntries.push({ path: rel, text });
  }
  for (const rel of filesMissingMarker(markerEntries, CLARIFICATION_MARKER)) {
    errors.push(
      `${rel}: does not contain the clarification marker "${CLARIFICATION_MARKER}" ` +
        '(rule 7). The README defines it; the intake and design lanes enforce it.',
    );
  }
  for (const rel of filesMissingMarker(markerEntries, CLARIFICATION_MENTION_ANCHOR)) {
    errors.push(
      `${rel}: does not state the clarification mention rule "${CLARIFICATION_MENTION_ANCHOR}" ` +
        '(rule 7). The marker syntax inside code is a mention and never blocks ADVANCE.',
    );
  }

  // Rule 8: the docs' optional-key lists name every optional key in sdlc/PROFILE.md.
  let optionalKeys = [];
  try {
    optionalKeys = extractProfileOptionalKeys(await fs.readFile(path.join(SDLC_DIR, 'PROFILE.md'), 'utf8'));
  } catch {
    errors.push('sdlc/PROFILE.md: unreadable, so the optional-key lists cannot be checked (rule 8).');
  }
  for (const doc of PROFILE_OPTIONAL_KEY_DOCS) {
    let text = null;
    try {
      text = await fs.readFile(path.join(ROOT, ...doc.path.split('/')), 'utf8');
    } catch {
      // Missing file — its region is absent, so every key counts as missing.
    }
    const missing = missingOptionalKeys(optionalKeys, text === null ? null : extractKeyRegion(text, doc));
    if (missing.length > 0) {
      errors.push(
        `${doc.path}: its optional-key list misses ${missing.join(', ')} (rule 8). ` +
          'Keep it in step with the optional keys in sdlc/PROFILE.md.',
      );
    }
  }

  if (errors.length > 0) {
    console.error('Meta-drift check failed:\n');
    for (const err of errors) {
      console.error(`  - ${err}`);
    }
    console.error('\nSee scripts/check-meta-drift.mjs for the rules.');
    process.exit(1);
  }

  console.log('Meta-drift check passed.');
}

// Only run when invoked directly, so tests can import the pure helpers.
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await main();
}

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
 *   2. Dangling `pf-*` references. Any `pf-<name>` mentioned in the lane
 *      prompts, agent shims, copilot-instructions, or the instance profile
 *      .sdlc/PROFILE.md (when present) must resolve to a real
 *      `.github/skills/<name>/SKILL.md` OR a `.github/agents/<name>.agent.md`
 *      (finding #2/#3 — a prompt hard-depending on a skill that isn't there).
 *   3. SKILL.md files exceeding the L2 length cap from `pf-agent-skill`.
 *   4. The Caveman-mode hook drifting from its canonical L1 text. The
 *      `## Caveman mode` section of copilot-instructions.md is the source of
 *      truth; the `UserPromptSubmit` hook in `.claude/settings.json` must carry
 *      the same paragraph verbatim (whitespace-normalised).
 *   5. CRLF or mixed line endings committed to the index (`git ls-files --eol`
 *      reports `i/crlf` or `i/mixed`). Checkouts are LF via .gitattributes; a
 *      committed CRLF file would make every checkout's bytes machine-dependent.
 *      Skipped (with a note) outside a git checkout.
 *   6. copilot-instructions.md (L1) exceeding the L1 length cap stated in L1
 *      itself and in `pf-doc-tiers`. Same line count as rule 3.
 *   7. The clarification-marker anchor (`[NEEDS CLARIFICATION:`) missing from
 *      sdlc/README.md (which defines it) or the intake/design lane prompts
 *      (which enforce it), or the mention-rule anchor (`mention, not a marker`)
 *      missing from any of the same three files. A missing file counts as
 *      missing both anchors.
 *   8. A doc's optional-key list falling out of step with the optional keys in
 *      the template sdlc/PROFILE.md (`PROFILE_OPTIONAL_KEY_DOCS`: the adoption
 *      guide's table, the gh-issue worked example, the Composability profile
 *      skeleton). A missing doc or region counts as missing every key. When the
 *      instance profile .sdlc/PROFILE.md exists, every key in its Required and
 *      Optional tables must also be defined in the template's tables, and every
 *      key in the template's Required table must have a non-empty Value in the
 *      instance profile (`unboundRequiredKeys`).
 *   9. The copied tree losing its instance neutrality (`instanceNeutralityErrors`):
 *      any text file under sdlc/ (`.md`, `.mjs`, `.json`) naming a machine path
 *      (`INSTANCE_PATH_RE`: a Windows or WSL drive path, a Git Bash `/c/Users/`
 *      or `/c/Program Files` path, `/home/<x>`, `/Users/<x>`, `~/`) or a literal
 *      `.github/` path. sdlc/PROFILE.md depends
 *      on the profile mode: when .sdlc/PROFILE.md exists, sdlc/PROFILE.md is the
 *      template, so it is scanned too and every Value cell of its Required and
 *      Optional tables must be blank: empty, or text wholly inside one `<…>`
 *      (`nonBlankTemplateValues`). When .sdlc/PROFILE.md does not exist,
 *      sdlc/PROFILE.md is the fork's filled profile (filled in place) and is
 *      exempt from both checks. Every other file under sdlc/ is always scanned.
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
const INSTANCE_PROFILE = path.join(ROOT, '.sdlc', 'PROFILE.md');
const COPILOT_INSTRUCTIONS = path.join(ROOT, '.github', 'copilot-instructions.md');
const CLAUDE_SETTINGS = path.join(ROOT, '.claude', 'settings.json');

// Agent files are shims; the largest legitimate shim body today is ~54 lines
// (pf-researcher). A content-copy drift blows well past this. Headroom
// keeps the check green on current files while still catching the drift class.
export const AGENT_BODY_LINE_CAP = 70;

// L2 length cap declared by the pf-agent-skill skill.
export const SKILL_LINE_CAP = 400;

// L1 length cap declared in copilot-instructions.md and pf-doc-tiers.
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

/**
 * Cells of a Markdown table row, split on unescaped `|` outside code spans; a leading and a
 * trailing pipe yield the empty first/last entries `line.split('|')` would (so cell 1 is the
 * first column). Cell text is returned as written, escapes included.
 */
export function splitTableRow(line, literalTicks = new Set()) {
  const cells = [];
  let cell = '';
  let fence = 0; // backtick-run length of the open code span, 0 outside one
  let openedAt = -1;
  const s = String(line ?? '');
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === '`' && !literalTicks.has(i)) {
      let run = 1;
      while (s[i + run] === '`') {
        run++;
      }
      if (fence === 0) {
        fence = run;
        openedAt = i;
      } else if (run === fence) {
        fence = 0;
      }
      cell += s.slice(i, i + run);
      i += run - 1;
    } else if (ch === '\\' && s[i + 1] === '|' && fence === 0) {
      cell += '\\|';
      i++;
    } else if (ch === '|' && fence === 0) {
      cells.push(cell);
      cell = '';
    } else {
      cell += ch;
    }
  }
  if (fence !== 0) {
    // An unclosed backtick run is literal text (CommonMark); re-split treating it so.
    const run = Array.from({ length: fence }, (_, k) => openedAt + k);
    return splitTableRow(s, new Set([...literalTicks, ...run]));
  }
  cells.push(cell);
  return cells;
}

/**
 * Key rows of the profile table under the first line starting with `label`
 * (`Required` or `Optional`): `{ keys, value }` per row naming at least one
 * backticked key in its first cell (the header and separator rows name none).
 */
export function extractProfileKeyRows(profileText, label) {
  const lines = String(profileText ?? '').split(/\r?\n/);
  const at = lines.findIndex((l) => l.startsWith(label));
  if (at === -1) {
    return [];
  }
  const rows = [];
  let seenTable = false;
  for (const line of lines.slice(at + 1)) {
    if (!isTableRow(line)) {
      if (seenTable) {
        break; // end of the table
      }
      continue; // lead-in prose or blank lines before the table
    }
    seenTable = true;
    const cells = splitTableRow(line);
    const keys = [...(cells[1] ?? '').matchAll(/`([A-Z][A-Z0-9_]*)`/g)].map((m) => m[1]);
    if (keys.length > 0) {
      rows.push({ keys, value: (cells[2] ?? '').trim() });
    }
  }
  return rows;
}

/** Optional key names from the table under the `Optional` line of a profile. */
export function extractProfileOptionalKeys(profileText) {
  return extractProfileKeyRows(profileText, 'Optional').flatMap((r) => r.keys);
}

/** Required key names from the table under the `Required` line of a profile. */
export function extractProfileRequiredKeys(profileText) {
  return extractProfileKeyRows(profileText, 'Required').flatMap((r) => r.keys);
}

/** Keys named in the instance profile's Required/Optional tables that the template's lack. */
export function extraInstanceKeys(templateText, instanceText) {
  const defined = new Set([
    ...extractProfileRequiredKeys(templateText),
    ...extractProfileOptionalKeys(templateText),
  ]);
  const named = [...extractProfileRequiredKeys(instanceText), ...extractProfileOptionalKeys(instanceText)];
  return [...new Set(named)].filter((key) => !defined.has(key));
}

/** Keys of the template's Required table with no row, or an empty Value, in the instance profile. */
export function unboundRequiredKeys(templateText, instanceText) {
  const bound = new Set(
    ['Required', 'Optional']
      .flatMap((label) => extractProfileKeyRows(instanceText, label))
      .filter((row) => row.value !== '')
      .flatMap((row) => row.keys),
  );
  return extractProfileRequiredKeys(templateText).filter((key) => !bound.has(key));
}

// A blank template Value cell: empty, or one placeholder wholly inside `<…>` (rule 9).
const BLANK_VALUE_RE = /^(?:|<[^<>]*>)$/;

/** Keys whose Value cell in the template's Required/Optional tables is not blank (rule 9). */
export function nonBlankTemplateValues(templateText) {
  return ['Required', 'Optional']
    .flatMap((label) => extractProfileKeyRows(templateText, label))
    .filter((row) => !BLANK_VALUE_RE.test(row.value))
    .flatMap((row) => row.keys);
}

// Instance-specific paths banned under sdlc/ (rule 9), one alternative each:
//   - a Windows drive path: a lone drive letter (not the tail of a word such as `https:`), a slash
//     or backslash, then a path character, end of line, whitespace, a quote, a paren or `<`/`>`;
//   - a Git Bash drive path into a well-known root, `/c/Users/` or `/c/Program Files`, at the
//     start of a token (a bare one-letter segment such as a `/a/` regex is not flagged);
//   - a WSL drive path `/mnt/<letter>/`;
//   - a `/home/<x>` or `/Users/<x>` home directory;
//   - a `~/` home-relative path;
//   - a literal `.github/` or `.github\` path.
export const INSTANCE_PATH_RE =
  /(?<![A-Za-z0-9])[A-Za-z]:[\\/](?=[A-Za-z0-9_.~%$-]|$|[\s'"`()<>])|(?<=^|[\s'"`(<[=])\/[A-Za-z]\/(?:Users\/|Program Files)|(?<![\w.~/-])\/mnt\/[A-Za-z]\/|(?<![\w.~/-])\/(?:home|Users)\/(?=[A-Za-z0-9_.-])|(?<![\w~])~\/|\.github[\\/]/g;

/**
 * Rule 9 errors for the files under sdlc/: `sdlcFiles` is `{ path, text }` with repo-relative
 * POSIX paths; `hasInstanceProfile` says whether .sdlc/PROFILE.md exists. With an instance
 * profile, sdlc/PROFILE.md is the template: scanned, and its Value cells must be blank. Without
 * one, sdlc/PROFILE.md is the filled profile and is exempt from both checks.
 */
export function instanceNeutralityErrors(sdlcFiles, hasInstanceProfile) {
  const errors = [];
  for (const { path: rel, text } of sdlcFiles ?? []) {
    const isProfile = rel === 'sdlc/PROFILE.md';
    if (isProfile && !hasInstanceProfile) {
      continue; // filled in place: the fork's own values belong here
    }
    for (const hit of findInstancePaths(text)) {
      errors.push(
        `${rel}:${hit.line}: names "${hit.match}" (rule 9). sdlc/ is copied verbatim by adopters: ` +
          'no machine path and no .github/ path; use a <KEY> or generic wording.',
      );
    }
    if (isProfile) {
      const filled = nonBlankTemplateValues(text);
      if (filled.length > 0) {
        errors.push(
          `sdlc/PROFILE.md: the Value cell of ${filled.join(', ')} is filled (rule 9). ` +
            'With .sdlc/PROFILE.md present this file is the template: its Value cells stay ' +
            'empty or a single <placeholder>.',
        );
      }
    }
  }
  return errors;
}

/** `{ line, match }` (1-based line) for every rule-9 instance path in `text`. */
export function findInstancePaths(text) {
  const hits = [];
  String(text ?? '')
    .split(/\r?\n/)
    .forEach((line, i) => {
      for (const m of line.matchAll(INSTANCE_PATH_RE)) {
        hits.push({ line: i + 1, match: m[0] });
      }
    });
  return hits;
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

// Matches a pf-* reference token. Trailing punctuation (backticks, commas,
// slashes for possessive `pf-x/y`) is excluded by the char class.
const REF_RE = /pf-[a-z0-9]+(?:-[a-z0-9]+)*/g;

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

/** Extract the unique set of pf-* reference tokens from text. */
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

/** Set of valid pf-* names: skill directory names + agent file basenames. */
async function collectKnownNames() {
  const known = new Set();

  for (const entry of await readDirEntries(SKILLS_DIR)) {
    if (entry.isDirectory() && entry.name.startsWith('pf-')) {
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

/** Every file under `dir` (recursive) whose name passes `filter`. */
async function listFilesDeep(dir, filter) {
  const files = [];
  for (const entry of await readDirEntries(dir)) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...(await listFilesDeep(full, filter)));
    } else if (entry.isFile() && filter(entry.name)) {
      files.push(full);
    }
  }
  return files;
}

async function listFiles(dir, filter) {
  return (await readDirEntries(dir))
    .filter((e) => e.isFile() && filter(e.name))
    .map((e) => path.join(dir, e.name));
}

/** Files whose pf-* references must all resolve. */
export async function referenceSources() {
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
  try {
    await fs.access(INSTANCE_PROFILE);
    files.push(INSTANCE_PROFILE); // binds skill names (DOCS_SKILL, DOCS_SINKS)
  } catch {
    // No instance profile — sdlc/PROFILE.md (listed above) is the profile.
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

  // Rule 2: dangling pf-* references.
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
        `${L1_LINE_CAP}. Move detail to an L2 skill or L3 doc and leave a pointer (see pf-doc-tiers).`,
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

  // Rule 8: the docs' optional-key lists name every optional key in the template sdlc/PROFILE.md,
  // and the instance profile .sdlc/PROFILE.md (when present) names no key the template lacks and
  // binds every Required key.
  let templateText = null;
  let optionalKeys = [];
  try {
    templateText = await fs.readFile(path.join(SDLC_DIR, 'PROFILE.md'), 'utf8');
    optionalKeys = extractProfileOptionalKeys(templateText);
  } catch {
    errors.push('sdlc/PROFILE.md: unreadable, so the optional-key lists cannot be checked (rule 8).');
  }
  let instanceText = null;
  try {
    instanceText = await fs.readFile(INSTANCE_PROFILE, 'utf8');
  } catch {
    // No instance profile — the template is the profile; nothing to compare.
  }
  if (templateText !== null && instanceText !== null) {
    const extra = extraInstanceKeys(templateText, instanceText);
    if (extra.length > 0) {
      errors.push(
        `.sdlc/PROFILE.md: names ${extra.join(', ')}, which the template sdlc/PROFILE.md does not ` +
          'define (rule 8). Add the key to the template (and the optional-key docs) first.',
      );
    }
    const unbound = unboundRequiredKeys(templateText, instanceText);
    if (unbound.length > 0) {
      errors.push(
        `.sdlc/PROFILE.md: required key(s) ${unbound.join(', ')} have no row or an empty Value ` +
          "(rule 8). Bind every key of the template's Required table.",
      );
    }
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

  // Rule 9: the copied sdlc/ tree is instance-neutral; with an instance profile the template's
  // values are blank (without one, sdlc/PROFILE.md is the filled profile and is exempt).
  const sdlcFiles = [];
  for (const file of await listFilesDeep(SDLC_DIR, (n) => /\.(md|mjs|json)$/.test(n))) {
    const rel = path.relative(ROOT, file).split(path.sep).join('/');
    sdlcFiles.push({ path: rel, text: await fs.readFile(file, 'utf8') });
  }
  errors.push(...instanceNeutralityErrors(sdlcFiles, instanceText !== null));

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

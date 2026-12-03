import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  cavemanHookMatchesL1,
  CLARIFICATION_MARKER,
  CLARIFICATION_MARKER_FILES,
  CLARIFICATION_MENTION_ANCHOR,
  exceedsLineCap,
  extractKeyRegion,
  extractProfileOptionalKeys,
  extractCavemanHookRule,
  extractCavemanSection,
  fileLineCount,
  filesMissingMarker,
  findIndexEolViolations,
  L1_LINE_CAP,
  missingOptionalKeys,
  PROFILE_OPTIONAL_KEY_DOCS,
  SKILL_LINE_CAP,
} from '../scripts/check-meta-drift.mjs';

const RULE = 'Terse by default. No recap unless asked.';
const l1 = `# L1\n\n## Tone\n\nx\n\n## Caveman mode\n\nTerse by default. No recap\nunless asked.\nWired as a hook.\n\n## graphify\n\ny\n`;
const settings = (rule) => ({
  hooks: {
    UserPromptSubmit: [
      {
        hooks: [
          {
            type: 'command',
            command: `echo '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":"Caveman mode: ${rule}"}}'`,
          },
        ],
      },
    ],
  },
});

test('extractCavemanSection returns only the caveman section', () => {
  const section = extractCavemanSection(l1);
  assert.match(section, /Terse by default/);
  assert.doesNotMatch(section, /graphify/);
  assert.equal(extractCavemanSection('# nothing here'), null);
});

test('extractCavemanHookRule pulls the rule text after the prefix', () => {
  assert.equal(extractCavemanHookRule(settings(RULE)), RULE);
  assert.equal(extractCavemanHookRule({ hooks: {} }), null);
});

test('cavemanHookMatchesL1 is whitespace-insensitive and detects drift', () => {
  assert.equal(cavemanHookMatchesL1(l1, settings(RULE)), true);
  assert.equal(cavemanHookMatchesL1(l1, settings('Terse by default. No recap ever.')), false);
});

test('findIndexEolViolations reports i/crlf and i/mixed paths only', () => {
  const records = [
    'i/lf    w/crlf  attr/text=auto eol=lf\tREADME.md',
    'i/crlf  w/crlf  attr/                \tdocs/win file.md',
    'i/mixed w/mixed attr/                \tscripts/mixed.mjs',
    'i/none  w/none  attr/                \tempty.txt',
    'i/-text w/-text attr/                \timage.png',
    '',
  ];
  assert.deepEqual(findIndexEolViolations(records.join('\0')), [
    'docs/win file.md',
    'scripts/mixed.mjs',
  ]);
  assert.deepEqual(findIndexEolViolations(''), []);
});

const lines = (n) => `${Array.from({ length: n }, (_, i) => `line ${i + 1}`).join('\n')}\n`;

test('fileLineCount ignores one trailing newline and treats CRLF like LF', () => {
  assert.equal(fileLineCount('a\nb\nc\n'), 3);
  assert.equal(fileLineCount('a\nb\nc'), 3);
  assert.equal(fileLineCount('a\r\nb\r\nc\r\n'), 3);
  assert.equal(fileLineCount(''), 1);
});

test('exceedsLineCap passes at the limit and fails one line over', () => {
  assert.equal(exceedsLineCap(lines(L1_LINE_CAP), L1_LINE_CAP), false);
  assert.equal(exceedsLineCap(lines(L1_LINE_CAP + 1), L1_LINE_CAP), true);
});

test('line caps match the limits the doc tiers state', () => {
  assert.equal(L1_LINE_CAP, 100);
  assert.equal(SKILL_LINE_CAP, 400);
});

test('the live L1 file is within the L1 cap', () => {
  const raw = readFileSync(new URL('../.github/copilot-instructions.md', import.meta.url), 'utf8');
  assert.equal(exceedsLineCap(raw, L1_LINE_CAP), false, `L1 is ${fileLineCount(raw)} lines`);
});

test('filesMissingMarker returns only entries lacking the marker', () => {
  const entries = [
    { path: 'a.md', text: 'x [NEEDS CLARIFICATION: q? Recommended: r] y' },
    { path: 'b.md', text: 'no marker here' },
    { path: 'c.md', text: 'see [NEEDS CLARIFICATION:' },
  ];
  assert.deepEqual(filesMissingMarker(entries, CLARIFICATION_MARKER), ['b.md']);
  assert.deepEqual(filesMissingMarker([], CLARIFICATION_MARKER), []);
});

test('filesMissingMarker matches the literal prefix, not a near miss', () => {
  const entries = [
    { path: 'no-colon.md', text: 'a [NEEDS CLARIFICATION] b' },
    { path: 'lower.md', text: 'a [needs clarification: q] b' },
  ];
  assert.deepEqual(filesMissingMarker(entries, CLARIFICATION_MARKER), ['no-colon.md', 'lower.md']);
});

test('CLARIFICATION_MARKER_FILES lists the README and the intake and design lanes', () => {
  assert.equal(CLARIFICATION_MARKER, '[NEEDS CLARIFICATION:');
  assert.deepEqual(CLARIFICATION_MARKER_FILES, [
    'sdlc/README.md',
    'sdlc/lanes/intake.md',
    'sdlc/lanes/design.md',
  ]);
});

test('the live core files carry the clarification marker', () => {
  const entries = CLARIFICATION_MARKER_FILES.map((p) => ({
    path: p,
    text: readFileSync(new URL(`../${p}`, import.meta.url), 'utf8'),
  }));
  assert.equal(entries.length, 3);
  assert.deepEqual(filesMissingMarker(entries, CLARIFICATION_MARKER), []);
});

test('CLARIFICATION_MENTION_ANCHOR is the mention-rule phrase', () => {
  assert.equal(CLARIFICATION_MENTION_ANCHOR, 'mention, not a marker');
});

test('the live core files state the mention rule', () => {
  const entries = CLARIFICATION_MARKER_FILES.map((p) => ({
    path: p,
    text: readFileSync(new URL(`../${p}`, import.meta.url), 'utf8'),
  }));
  assert.equal(entries.length, 3);
  assert.deepEqual(filesMissingMarker(entries, CLARIFICATION_MENTION_ANCHOR), []);
});

const PROFILE_FIXTURE = [
  '# Profile',
  '',
  'Required:',
  '',
  '| Key | Value |',
  '|---|---|',
  '| `BINDING` | `gh-issue` |',
  '',
  'Optional — an unbound key means the step is skipped:',
  '',
  '| Key | Value | Meaning |',
  '|---|---|---|',
  '| `DOCS_ROOT` | `docs/` | docs root |',
  '| `MIGRATE_DOWN_CMD` / `MIGRATE_UP_CMD` | | roll back / forward |',
  '| `SCHEMA_DUMP` | | dump |',
  '',
  '## Variation points',
  '',
  '| `NOT_A_KEY` | x |',
].join('\n');

test('extractProfileOptionalKeys reads the Optional table, both names of a two-name cell', () => {
  assert.deepEqual(extractProfileOptionalKeys(PROFILE_FIXTURE), [
    'DOCS_ROOT',
    'MIGRATE_DOWN_CMD',
    'MIGRATE_UP_CMD',
    'SCHEMA_DUMP',
  ]);
});

test('missingOptionalKeys reports a dropped key and matches whole words only', () => {
  const keys = ['DOCS_ROOT', 'LINT_RATCHET_CMD'];
  assert.deepEqual(missingOptionalKeys(keys, '| `DOCS_ROOT` | x |\n| `LINT_RATCHET_CMDX` | y |'), [
    'LINT_RATCHET_CMD',
  ]);
  assert.deepEqual(missingOptionalKeys(keys, '| `DOCS_ROOT` | `LINT_RATCHET_CMD` |'), []);
});

test('missingOptionalKeys honours the skeleton down/up/dump alias', () => {
  const keys = ['MIGRATIONS_DIR', 'MIGRATE_DOWN_CMD', 'MIGRATE_UP_CMD', 'SCHEMA_DUMP'];
  assert.deepEqual(missingOptionalKeys(keys, '| optional: MIGRATIONS_DIR (+ down/up/dump) · X |'), []);
  assert.deepEqual(missingOptionalKeys(keys, '| optional: MIGRATIONS_DIR · X |'), [
    'MIGRATE_DOWN_CMD',
    'MIGRATE_UP_CMD',
    'SCHEMA_DUMP',
  ]);
});

test('missingOptionalKeys reports every key when the region is absent', () => {
  assert.deepEqual(missingOptionalKeys(['A_KEY', 'B_KEY'], null), ['A_KEY', 'B_KEY']);
});

test('extractKeyRegion stops at the end line after the table, and is null without a start', () => {
  const region = { start: /^Optional/, end: /^\s*$/ };
  const text = 'x\nOptional keys:\n\n| `A_KEY` |\n| `B_KEY` |\n\n| `C_KEY` |\n';
  assert.equal(extractKeyRegion(text, region), 'Optional keys:\n\n| `A_KEY` |\n| `B_KEY` |');
  assert.equal(extractKeyRegion('nothing here', region), null);
});

test('the live docs list every optional key in sdlc/PROFILE.md (rule 8)', () => {
  const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), 'utf8');
  const keys = extractProfileOptionalKeys(read('sdlc/PROFILE.md'));
  assert.ok(keys.includes('LINT_RATCHET_CMD') && keys.includes('TOKEN_TOOL'), keys.join(','));
  assert.equal(PROFILE_OPTIONAL_KEY_DOCS.length, 3);
  for (const doc of PROFILE_OPTIONAL_KEY_DOCS) {
    const missing = missingOptionalKeys(keys, extractKeyRegion(read(doc.path), doc));
    assert.deepEqual(missing, [], `${doc.path} misses ${missing.join(', ')}`);
  }
});

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import {
  cavemanHookMatchesL1,
  CLARIFICATION_MARKER,
  CLARIFICATION_MARKER_FILES,
  CLARIFICATION_MENTION_ANCHOR,
  exceedsLineCap,
  extraInstanceKeys,
  extractKeyRegion,
  extractProfileKeyRows,
  extractProfileOptionalKeys,
  extractProfileRequiredKeys,
  extractCavemanHookRule,
  extractCavemanSection,
  extractRefs,
  fileLineCount,
  filesMissingMarker,
  findIndexEolViolations,
  findInstancePaths,
  instanceNeutralityErrors,
  L1_LINE_CAP,
  missingOptionalKeys,
  nonBlankTemplateValues,
  PROFILE_OPTIONAL_KEY_DOCS,
  referenceSources,
  SKILL_LINE_CAP,
  splitTableRow,
  unboundRequiredKeys,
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

const TEMPLATE_FIXTURE = [
  '# SDLC profile: <PROJECT>',
  '',
  'Required:',
  '',
  '| Key | Value | Meaning |',
  '|---|---|---|',
  '| `BINDING` | | which binding |',
  '| `PROJECT` | <project name> | name |',
  '',
  'Optional — an unbound key is skipped:',
  '',
  '| Key | Value | Meaning |',
  '|---|---|---|',
  '| `MIGRATE_DOWN_CMD` / `MIGRATE_UP_CMD` | | roll back / forward |',
  '| `DOCS_ROOT` |  | docs root |',
  '',
  '## Variation points',
].join('\n');

test('extractProfileKeyRows returns key rows with trimmed values, skipping header and separator', () => {
  assert.deepEqual(extractProfileKeyRows(TEMPLATE_FIXTURE, 'Required'), [
    { keys: ['BINDING'], value: '' },
    { keys: ['PROJECT'], value: '<project name>' },
  ]);
  assert.deepEqual(extractProfileKeyRows(TEMPLATE_FIXTURE, 'Optional'), [
    { keys: ['MIGRATE_DOWN_CMD', 'MIGRATE_UP_CMD'], value: '' },
    { keys: ['DOCS_ROOT'], value: '' },
  ]);
  assert.deepEqual(extractProfileKeyRows('no tables', 'Required'), []);
});

test('extractProfileRequiredKeys and extractProfileOptionalKeys read their own table only', () => {
  assert.deepEqual(extractProfileRequiredKeys(TEMPLATE_FIXTURE), ['BINDING', 'PROJECT']);
  assert.deepEqual(extractProfileOptionalKeys(TEMPLATE_FIXTURE), ['MIGRATE_DOWN_CMD', 'MIGRATE_UP_CMD', 'DOCS_ROOT']);
});

test('nonBlankTemplateValues accepts empty and wholly-<…> values, flags anything else', () => {
  assert.deepEqual(nonBlankTemplateValues(TEMPLATE_FIXTURE), []);
  const filled = TEMPLATE_FIXTURE.replace('| `BINDING` | |', '| `BINDING` | `gh-issue` |')
    .replace('| `DOCS_ROOT` |  |', '| `DOCS_ROOT` | <root> or docs/ |');
  assert.deepEqual(nonBlankTemplateValues(filled), ['BINDING', 'DOCS_ROOT']);
  const twoPlaceholders = TEMPLATE_FIXTURE.replace('<project name>', '<a> <b>');
  assert.deepEqual(nonBlankTemplateValues(twoPlaceholders), ['PROJECT']);
});

test('extraInstanceKeys names instance keys the template does not define', () => {
  const instance = TEMPLATE_FIXTURE.replace('| `DOCS_ROOT` |  |', '| `DOCS_ROOT` | `docs/` |\n| `EXTRA_KEY` | x |')
    .replace('| `PROJECT` |', '| `PROJECT` · `OTHER_KEY` |');
  assert.deepEqual(extraInstanceKeys(TEMPLATE_FIXTURE, instance), ['OTHER_KEY', 'EXTRA_KEY']);
  assert.deepEqual(extraInstanceKeys(TEMPLATE_FIXTURE, TEMPLATE_FIXTURE), []);
});

test('findInstancePaths flags drive, home-directory and .github/ paths with their line', () => {
  const text = [
    'Repository: `C:/Claude/acme`',
    'or C:\\work\\acme on another box',
    'clone to /home/dev/acme or /Users/dev/acme',
    'see `.github/agents/verifier.agent.md`',
  ].join('\n');
  assert.deepEqual(findInstancePaths(text), [
    { line: 1, match: 'C:/' },
    { line: 2, match: 'C:\\' },
    { line: 3, match: '/home/' },
    { line: 3, match: '/Users/' },
    { line: 4, match: '.github/' },
  ]);
});

test('findInstancePaths ignores URLs, prose colons, placeholders and relative paths', () => {
  const text = [
    'See https://github.com/acme/repo/blob/main/docs and file:///tmp/x.',
    'Ratio 3:1, a note: /path stays, Stage: `stage:verify`, key:value, a:b/c.',
    'Repository: `<REPO_PATH>`; run node <REPO_PATH>/sdlc/bindings/gh-issue/sdlc.mjs',
    'docs/home/x, a/Users/x, the github/ dir and agents/sdlc-worker.agent.md',
    'drive 1:/ is no drive, a/b/c and and/or are prose, mnt/c/x and x/mnt/c/ are relative',
  ].join('\n');
  assert.deepEqual(findInstancePaths(text), []);
});

test('findInstancePaths flags Git Bash, WSL, home-relative, bare-drive and .github\\ paths', () => {
  const cases = [
    ['/c/Users/x', '/c/Users/'],
    ['cd /c/Users/dev/acme', '/c/Users/'],
    ['`/d/Program Files/acme`', '/d/Program Files'],
    ['(/c/Users/x)', '/c/Users/'],
    ['wsl: /mnt/c/work/acme', '/mnt/c/'],
    ['clone into ~/acme', '~/'],
    ['the drive C:/', 'C:/'],
    ['the drive C:\\ then text', 'C:\\'],
    ['"C:/"', 'C:/'],
    ['(C:\\)', 'C:\\'],
    ['<C:/>', 'C:/'],
    ['see .github\\agents\\verifier.agent.md', '.github\\'],
  ];
  for (const [line, match] of cases) {
    assert.deepEqual(findInstancePaths(line), [{ line: 1, match }], line);
  }
  const nonMatches = [
    'https://x', 'file:///x', 'note: /x', 'a:b', '1:/', 'a/b/c', 'x~/y',
    'use /a/ as regex', 'GET /a/b', 'split(/a/)', "'/x/'", 'the /x/ flag', 'endpoint /v/1',
    '/c/work/acme', 'x/c/Users/y',
  ];
  for (const line of nonMatches) {
    assert.deepEqual(findInstancePaths(line), [], line);
  }
});

test('splitTableRow splits on unescaped pipes outside code spans', () => {
  assert.deepEqual(splitTableRow('| `A` | v |'), ['', ' `A` ', ' v ', '']);
  assert.deepEqual(splitTableRow('| `A` \\| `B` | v |'), ['', ' `A` \\| `B` ', ' v ', '']);
  assert.deepEqual(splitTableRow('| `A` | `x | y` | m |'), ['', ' `A` ', ' `x | y` ', ' m ', '']);
  assert.deepEqual(splitTableRow('| `A` | ``a ` | b`` | m |'), ['', ' `A` ', ' ``a ` | b`` ', ' m ', '']);
  assert.deepEqual(splitTableRow('| a`b | c |'), ['', ' a`b ', ' c ', '']);
});

test('extractProfileKeyRows keeps an escaped pipe in the Key cell from shifting the Value', () => {
  const text = 'Required:\n\n| Key | Value | Meaning |\n|---|---|---|\n| `A_KEY` \\| `B_KEY` | `filled` | m |\n';
  assert.deepEqual(extractProfileKeyRows(text, 'Required'), [{ keys: ['A_KEY', 'B_KEY'], value: '`filled`' }]);
  assert.deepEqual(nonBlankTemplateValues(text), ['A_KEY', 'B_KEY']);
});

test('unboundRequiredKeys names template Required keys missing or empty in the instance', () => {
  const instance = TEMPLATE_FIXTURE.replace('| `BINDING` | |', '| `BINDING` | `gh-issue` |');
  assert.deepEqual(unboundRequiredKeys(TEMPLATE_FIXTURE, instance), []);
  assert.deepEqual(unboundRequiredKeys(TEMPLATE_FIXTURE, TEMPLATE_FIXTURE), ['BINDING']);
  const dropped = instance.replace('| `PROJECT` | <project name> | name |\n', '');
  assert.deepEqual(unboundRequiredKeys(TEMPLATE_FIXTURE, dropped), ['PROJECT']);
  assert.deepEqual(unboundRequiredKeys(TEMPLATE_FIXTURE, ''), ['BINDING', 'PROJECT']);
});

test('instanceNeutralityErrors: with .sdlc/PROFILE.md, sdlc/PROFILE.md is a template (scanned, blank)', () => {
  const filledProfile = TEMPLATE_FIXTURE.replace('| `BINDING` | |', '| `BINDING` | `C:/work/acme` |');
  const files = [
    { path: 'sdlc/PROFILE.md', text: filledProfile },
    { path: 'sdlc/lanes/x.md', text: 'ok' },
  ];
  const errors = instanceNeutralityErrors(files, true);
  assert.equal(errors.length, 2, errors.join('\n'));
  assert.match(errors[0], /^sdlc\/PROFILE\.md:\d+: names "C:\/"/);
  assert.match(errors[1], /^sdlc\/PROFILE\.md: the Value cell of BINDING is filled/);
  assert.deepEqual(instanceNeutralityErrors([{ path: 'sdlc/PROFILE.md', text: TEMPLATE_FIXTURE }], true), []);
});

test('instanceNeutralityErrors: without .sdlc/PROFILE.md, a filled sdlc/PROFILE.md is exempt; other files are not', () => {
  const filledProfile = TEMPLATE_FIXTURE.replace('| `BINDING` | |', '| `BINDING` | `C:/work/acme` |');
  const files = [
    { path: 'sdlc/PROFILE.md', text: filledProfile },
    { path: 'sdlc/lanes/x.md', text: 'see `.github/agents/x.agent.md`' },
  ];
  const errors = instanceNeutralityErrors(files, false);
  assert.equal(errors.length, 1, errors.join('\n'));
  assert.match(errors[0], /^sdlc\/lanes\/x\.md:1: names "\.github\/"/);
});

test('rule 2 scans the instance profile, and its pf-* names resolve', async () => {
  const sources = (await referenceSources()).map((f) => f.split('\\').join('/'));
  assert.ok(sources.some((f) => f.endsWith('/.sdlc/PROFILE.md')), sources.join(','));
  const instance = readFileSync(new URL('../.sdlc/PROFILE.md', import.meta.url), 'utf8');
  const refs = [...extractRefs(instance)];
  assert.ok(refs.includes('pf-doc-tiers'), refs.join(','));
  for (const ref of refs) {
    const asSkill = existsSync(new URL(`../.github/skills/${ref}/SKILL.md`, import.meta.url));
    const asAgent = existsSync(new URL(`../.github/agents/${ref}.agent.md`, import.meta.url));
    assert.ok(asSkill || asAgent, ref);
  }
});

test('the live sdlc/ tree is instance-neutral and the template blank (rule 9)', () => {
  const root = new URL('../sdlc/', import.meta.url);
  const files = readdirSync(root, { recursive: true }).filter((f) => /\.(md|mjs|json)$/.test(f));
  assert.ok(files.length > 10, files.join(','));
  for (const f of files) {
    const hits = findInstancePaths(readFileSync(new URL(f.split('\\').join('/'), root), 'utf8'));
    assert.deepEqual(hits, [], `sdlc/${f}`);
  }
  const template = readFileSync(new URL('../sdlc/PROFILE.md', import.meta.url), 'utf8');
  assert.ok(extractProfileRequiredKeys(template).includes('REPO_PATH'));
  assert.deepEqual(nonBlankTemplateValues(template), []);
  assert.deepEqual(instanceNeutralityErrors([{ path: 'sdlc/PROFILE.md', text: template }], true), []);
});

test('the live .sdlc/PROFILE.md names no key the template lacks and binds every Required key (rule 8)', () => {
  const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), 'utf8');
  const instance = read('.sdlc/PROFILE.md');
  assert.ok(extractProfileOptionalKeys(instance).includes('VERIFY_STANCE'));
  assert.deepEqual(extraInstanceKeys(read('sdlc/PROFILE.md'), instance), []);
  assert.deepEqual(unboundRequiredKeys(read('sdlc/PROFILE.md'), instance), []);
});

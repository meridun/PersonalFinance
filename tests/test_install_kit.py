"""The install kit: `install/PROFILE.md` keeps the work loop's slots, points at AGENTS.md for the
gate tiers, and has an undo row for every reference the owner can detach; the template and the
guide name only real `pf` verbs and no path of a real install. Whether either file names a real
institution, person, account or amount is a reader's check: no test can tell."""

import re
from pathlib import Path

import pytest
from test_docs_drift import _leaf_parsers, _section

from personalfinance import cli, mcp_server

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "install" / "PROFILE.md"
GUIDE = ROOT / "docs" / "Development_InstallAdoption.md"
KIT = [pytest.param(TEMPLATE, id="template"), pytest.param(GUIDE, id="guide")]
SKILL_PATH = ".github/skills/pf-fetch-records/SKILL.md"
PLAYBOOK_PATH = ".github/skills/pf-fetch-records/examples/playbook-template.md"

SLOT = re.compile(r"^- \*\*([^*]+):\*\*")
FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
CODE_SPAN = re.compile(r"`([^`]+)`")
PF_CALL = re.compile(r"(?:^|(?<=[\s/\\]))pf((?: [a-z][a-z-]*)+)")
ABSOLUTE_PATH = re.compile(
    r"""(?:(?<![A-Za-z])[A-Za-z]:[\\/]     # a drive path; the lookbehind passes over https://
         |(?<![\w\\])\\\\(?=\w)            # a UNC path
         |(?<![\w~])~[\\/]                 # a home path
         |(?<![\w/\\.>:~*-])/(?=/?[\w.])   # a POSIX path; not a URL's or a <placeholder>'s
        )[^\s`'"|()<>]*""",
    re.VERBOSE,
)
LINK = re.compile(r"\]\(([^)\s#]+)(?:#[^)\s]*)?\)")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _slots(text: str) -> dict[str, str]:
    """Each column-0 ``- **Name:**`` bullet's text, in order, up to the next one or a heading."""
    slots: dict[str, str] = {}
    name = None
    for line in text.splitlines():
        if match := SLOT.match(line):
            name = match.group(1)
            slots[name] = line[match.end() :]
        elif line.startswith("#"):
            name = None
        elif name:
            slots[name] += "\n" + line
    return slots


def _pf_verbs(text: str) -> list[str]:
    """The lower-case words after each ``pf`` in inline code and fenced blocks."""
    lines = [line for block in FENCE.findall(text) for line in block.splitlines()]
    lines += [_flat(span) for span in CODE_SPAN.findall(FENCE.sub("", text))]
    return [match.strip() for line in lines for match in PF_CALL.findall(line)]


def _absolute_paths(text: str) -> set[str]:
    return {match.rstrip(".,;:") for match in ABSOLUTE_PATH.findall(text)}


def _unknown_verbs(named: list[str]) -> list[str]:
    known = _leaf_parsers(cli.build_parser())
    return [n for n in named if not any(n == v or n.startswith(f"{v} ") for v in known)]


def _undo_rows() -> list[list[str]]:
    lines = [ln for ln in _section(_read(TEMPLATE), "## Undo").splitlines() if ln.startswith("|")]
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def test_template_has_the_work_loop_slots():
    expected = list(_slots(_read(ROOT / "workloop" / "PROFILE.md")))
    assert expected, "workloop/PROFILE.md has no slots"
    slots = _slots(_read(TEMPLATE))
    assert list(slots) == expected
    assert all(text.strip() for text in slots.values()), "a slot has neither content nor guidance"


def test_gate_and_check_point_at_agents_md():
    slots = _slots(_read(TEMPLATE))
    gate, check = slots.get("Gate rule", ""), slots.get("Check", "")
    assert "AGENTS.md" in gate and "Gate tiers" in gate
    assert "AGENTS.md" in check
    assert "## Gate tiers" in _read(ROOT / "AGENTS.md").splitlines()
    for text in (gate, check):
        assert "`pf " not in text
        assert not [tool for tool in mcp_server.TOOL_NAMES if f"`{tool}" in text]


def test_undo_table_rows_are_complete():
    rows = _undo_rows()
    assert rows, "install/PROFILE.md has no '## Undo' table"
    assert not [row for row in rows if len(row) != 3 or not all(row)]


def test_undo_names_every_detach_verb():
    detach = [
        verb
        for verb in _leaf_parsers(cli.build_parser())
        if verb.split()[-1].startswith("detach")
    ]
    assert detach, "the CLI has no detach verb"
    undo = _section(_read(TEMPLATE), "## Undo")
    assert not [verb for verb in detach if f"`pf {verb}`" not in undo]


@pytest.mark.parametrize("path", KIT)
def test_kit_names_only_real_pf_verbs(path):
    named = _pf_verbs(_read(path))
    assert named, f"{path.name} names no pf verb"
    assert not _unknown_verbs(named)


@pytest.mark.parametrize("path", KIT)
def test_kit_has_no_absolute_path(path):
    allowed = _absolute_paths(_read(ROOT / "config.example.toml"))
    assert not _absolute_paths(_read(path)) - allowed


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(r"in `D:\Example\install`.", {r"D:\Example\install"}, id="drive"),
        pytest.param("at D:/Example/install, then", {"D:/Example/install"}, id="drive-slash"),
        pytest.param(r"on \\server\share now", {r"\\server\share"}, id="unc"),
        pytest.param("`~/install/config.toml`", {"~/install/config.toml"}, id="home"),
        pytest.param('"/home/example/install"', {"/home/example/install"}, id="posix"),
        pytest.param("[x](https://example.com/a/b)", set(), id="url"),
        pytest.param("`workloop/LOOP.md` and ./config.toml, and/or", set(), id="relative"),
        pytest.param("`<framework>/.venv/bin/pf`", set(), id="placeholder"),
    ],
)
def test_absolute_paths_detects(text, expected):
    assert _absolute_paths(text) == expected


@pytest.mark.parametrize(
    ("text", "named", "unknown"),
    [
        pytest.param("`pf batch revert <id> --dry-run`", ["batch revert"], [], id="inline"),
        pytest.param("`pf batch\nrevert 1`", ["batch revert"], [], id="wrapped"),
        pytest.param("```\npf status\n```\n", ["status"], [], id="fenced"),
        pytest.param("`<framework>/.venv/bin/pf migrate`", ["migrate"], [], id="by-path"),
        pytest.param("`pf batch undo 1`", ["batch undo"], ["batch undo"], id="unknown"),
        pytest.param("```\npf explode\n```\n", ["explode"], ["explode"], id="unknown-fenced"),
        pytest.param("run pf explode, `<framework>/.venv/bin/pf`, `pf`", [], [], id="not-a-call"),
    ],
)
def test_pf_verbs_detects(text, named, unknown):
    assert _pf_verbs(text) == named
    assert _unknown_verbs(named) == unknown


def test_template_states_precedence_and_repository_meaning():
    for path in (TEMPLATE, GUIDE):
        text = _flat(_read(path))
        assert '"this repository"' in text and "framework checkout" in text, path.name
    lead_in = _flat(_read(TEMPLATE).split("\n- **Tracker:**")[0])
    assert "Owner-only verbs" in lead_in and "Playbook edits" in lead_in


def test_kit_links_resolve():
    targets = [t for t in LINK.findall(_read(GUIDE)) if "://" not in t]
    assert targets, "the guide has no relative link"
    assert not [t for t in targets if not (GUIDE.parent / t).exists()]
    assert PLAYBOOK_PATH in _read(TEMPLATE) and (ROOT / PLAYBOOK_PATH).is_file()
    assert f"({GUIDE.name})" in _read(ROOT / "docs" / "Documentation.md")


def test_guide_names_the_retrieval_skill_path():
    assert f"<framework>/{SKILL_PATH}" in _read(GUIDE)
    assert (ROOT / SKILL_PATH).is_file()

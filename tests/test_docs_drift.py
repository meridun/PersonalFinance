"""Docs drift: the README status section names every shipped migration and MCP tool, and the
AGENTS.md tool table agrees with the registry, and AGENTS.md gives every CLI verb and MCP tool
exactly one gate tier. Reads the registries; the only literal list is the owner-only flags, which
no registry marks: whoever adds such a flag to a gated write adds it to ``OWNER_ONLY_FLAGS``.
The filing steps must also confirm a document with a lookup by sha256, and point at the store's own
hand-off and the bulk filing skill."""

import argparse
import re
from collections import Counter
from pathlib import Path

import pytest
from conftest import all_migrations

from personalfinance import cli, mcp_server

ROOT = Path(__file__).resolve().parent.parent
TOOL_ROW = re.compile(r"^\| `([a-z_]+)` \|")
KIND_ROW = re.compile(r"^\| `([a-z_]+)` \| ([^|]*) \|")
GATE_HEADER = ["| CLI verb | MCP tool | Tier |", "|---|---|---|"]
GATE_ROW = re.compile(r"\| `pf ([a-z][a-z -]*)` \| (?:`([a-z_]+)`|none) \| ([^|`]+) \|")
TIERS = ("read", "gated write", "owner-only")
OWNER_ONLY_FLAGS = (
    ("import", "--rebind-account"),
    ("import", "--avail-cash"),
    ("import-extraction", "--add-missing"),
)


def _section(text: str, heading: str) -> str:
    """The lines after the exact line `heading` up to the next `## ` heading; "" if absent."""
    lines = text.splitlines()
    try:
        start = lines.index(heading) + 1
    except ValueError:
        return ""
    body = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        body.append(line)
    return "\n".join(body)


def _readme_status() -> str:
    section = _section((ROOT / "README.md").read_text(encoding="utf-8"), "## Status")
    assert section, "README.md has no non-empty '## Status' section"
    return section


def test_readme_status_names_every_migration():
    stems = [Path(name).stem for name in all_migrations()]
    assert stems, "no migrations found"
    status = _readme_status()
    missing = [s for s in stems if f"`{s}`" not in status]
    assert not missing, f"README.md '## Status' does not name migrations: {missing}"


def test_readme_status_names_every_mcp_tool():
    status = _readme_status()
    missing = [t for t in mcp_server.TOOL_NAMES if f"`{t}`" not in status]
    assert not missing, f"README.md '## Status' does not name MCP tools: {missing}"


def test_agents_md_tool_table_matches_tool_names():
    section = _section((ROOT / "AGENTS.md").read_text(encoding="utf-8"), "## Tool surface")
    assert section, "AGENTS.md has no non-empty '## Tool surface' section"
    rows = {m.group(1) for line in section.splitlines() if (m := TOOL_ROW.match(line))}
    assert rows == set(mcp_server.TOOL_NAMES), (
        f"AGENTS.md tool table drift: missing {sorted(set(mcp_server.TOOL_NAMES) - rows)}, "
        f"stale {sorted(rows - set(mcp_server.TOOL_NAMES))}"
    )


def test_tool_surface_kind_matches_registry():
    section = _section((ROOT / "AGENTS.md").read_text(encoding="utf-8"), "## Tool surface")
    kinds = dict(m.groups() for line in section.splitlines() if (m := KIND_ROW.match(line)))
    assert kinds == {
        **dict.fromkeys(mcp_server.READ_ONLY_TOOLS, "read"),
        **dict.fromkeys(mcp_server.WRITE_TOOLS, "write"),
    }


def _gate_section() -> str:
    section = _section((ROOT / "AGENTS.md").read_text(encoding="utf-8"), "## Gate tiers")
    assert section, "AGENTS.md has no non-empty '## Gate tiers' section"
    return section


def _leaf_parsers(
    parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()
) -> dict[str, argparse.ArgumentParser]:
    """Every runnable verb under `parser`, keyed like ``txn set-category``."""
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not groups:
        return {" ".join(prefix): parser}
    leaves: dict[str, argparse.ArgumentParser] = {}
    for group in groups:
        for name, child in group.choices.items():
            leaves.update(_leaf_parsers(child, (*prefix, name)))
    return leaves


def _gate_rows(section: str) -> list[tuple[str, str | None, str]]:
    """(verb without ``pf``, tool or None, tier) per table row; an unparseable row fails."""
    table = [line.strip() for line in section.splitlines() if line.lstrip().startswith("|")]
    assert table[:2] == GATE_HEADER, f"unexpected gate tier table header: {table[:2]}"
    rows = []
    for line in table[2:]:
        match = GATE_ROW.fullmatch(line)
        assert match, f"unparseable gate tier row: {line!r}"
        verb, tool, tier = match.groups()
        rows.append((verb, tool, tier))
    return rows


def _gate_problems(rows, verbs, read_tools, write_tools) -> list[str]:
    """One message per way `rows` fails to give each verb and tool exactly one agreeing tier."""
    problems = []
    for kind, named, known in (
        ("verb", [verb for verb, _, _ in rows], verbs),
        ("tool", [tool for _, tool, _ in rows if tool], (*read_tools, *write_tools)),
    ):
        counts = Counter(named)
        problems += [f"{kind} has no tier: {n}" for n in known if n not in counts]
        problems += [f"{kind} listed more than once: {n}" for n, c in counts.items() if c > 1]
        problems += [f"{kind} does not exist: {n}" for n in counts if n not in known]
    for verb, tool, tier in rows:
        if tier not in TIERS:
            problems.append(f"unknown tier for {verb}: {tier}")
        elif tool in read_tools and tier != "read":
            problems.append(f"read tool {tool} is marked {tier}")
        elif tool in write_tools and tier != "gated write":
            problems.append(f"write tool {tool} is marked {tier}")
        elif tool and tier == "owner-only":
            problems.append(f"owner-only verb {verb} has a tool: {tool}")
    return problems


def _mirror_verb(tool: str) -> str:
    """The CLI verb the tool's docstring says it mirrors, without flags."""
    doc = " ".join((getattr(mcp_server, tool).__doc__ or "").split())
    match = re.search(r"Mirrors ``pf ([^`]+)``", doc)
    assert match, f"{tool}: docstring names no mirrored verb"
    return match.group(1).split(" --")[0]


def test_gate_tiers_cover_every_verb_and_tool():
    problems = _gate_problems(
        _gate_rows(_gate_section()),
        _leaf_parsers(cli.build_parser()),
        mcp_server.READ_ONLY_TOOLS,
        mcp_server.WRITE_TOOLS,
    )
    assert not problems, "AGENTS.md '## Gate tiers' drift:\n" + "\n".join(problems)


GOOD_ROWS = [
    ("a list", "a_list", "read"),
    ("a set", "a_set", "gated write"),
    ("a drop", None, "owner-only"),
]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(GOOD_ROWS, [], id="clean"),
        pytest.param(GOOD_ROWS[:2], ["verb has no tier: a drop"], id="verb-missing"),
        pytest.param(
            [*GOOD_ROWS, ("a drop", None, "read")],
            ["verb listed more than once: a drop"],
            id="verb-twice",
        ),
        pytest.param(
            [("a list", None, "read"), *GOOD_ROWS[1:]],
            ["tool has no tier: a_list"],
            id="tool-missing",
        ),
        pytest.param(
            [*GOOD_ROWS[:2], ("a drop", "a_list", "read")],
            ["tool listed more than once: a_list"],
            id="tool-twice",
        ),
        pytest.param(
            [*GOOD_ROWS, ("a gone", None, "read")], ["verb does not exist: a gone"], id="stale-verb"
        ),
        pytest.param(
            [*GOOD_ROWS[:2], ("a drop", "a_gone", "read")],
            ["tool does not exist: a_gone"],
            id="stale-tool",
        ),
        pytest.param(
            [*GOOD_ROWS[:2], ("a drop", None, "write")],
            ["unknown tier for a drop: write"],
            id="unknown-tier",
        ),
        pytest.param(
            [("a list", "a_list", "gated write"), *GOOD_ROWS[1:]],
            ["read tool a_list is marked gated write"],
            id="read-tool-as-write",
        ),
        pytest.param(
            [GOOD_ROWS[0], ("a set", "a_set", "read"), GOOD_ROWS[2]],
            ["write tool a_set is marked read"],
            id="write-tool-as-read",
        ),
        pytest.param(
            [GOOD_ROWS[0], ("a set", "a_set", "owner-only"), GOOD_ROWS[2]],
            ["write tool a_set is marked owner-only"],
            id="tool-on-owner-only",
        ),
    ],
)
def test_gate_problems_detects(rows, expected):
    assert _gate_problems(rows, ["a list", "a set", "a drop"], ["a_list"], ["a_set"]) == expected


@pytest.mark.parametrize(
    "row",
    [
        "| `pf a drop` | none |",
        "| pf a drop | none | owner-only |",
        "| `pf a drop` | none | `owner-only` |",
        "| `pf a drop --flag X` | none | owner-only |",
        "| `pf a drop` |  | owner-only |",
    ],
)
def test_gate_rows_rejects_a_malformed_row(row):
    good = "| `pf a list` | `a_list` | read |"
    assert _gate_rows("\n".join([*GATE_HEADER, good])) == [("a list", "a_list", "read")]
    with pytest.raises(AssertionError, match="unparseable gate tier row"):
        _gate_rows("\n".join([*GATE_HEADER, good, row]))


def test_gate_tiers_pair_each_tool_with_the_verb_it_mirrors():
    paired = {tool: verb for verb, tool, _ in _gate_rows(_gate_section()) if tool}
    assert paired == {tool: _mirror_verb(tool) for tool in mcp_server.TOOL_NAMES}


@pytest.mark.parametrize(("verb", "flag"), OWNER_ONLY_FLAGS)
def test_gate_tiers_name_the_owner_only_flags(verb, flag):
    _, _, flags = _gate_section().partition("Owner-only flags on a gated write")
    assert f"- `pf {verb} {flag}" in flags, f"AGENTS.md does not list pf {verb} {flag}"
    assert flag in _leaf_parsers(cli.build_parser())[verb]._option_string_actions


BLOCK_START = re.compile(r"\s*(?:[-*+] |\d+\. |\||#{1,6} )")
FIND_OR_STATUS = re.compile(r"(?:\S+ )?(?:find|status)(?: .*)?")


def _blocks(text: str) -> list[str]:
    """Each list item with its wrapped lines, table row, heading or paragraph, on one line."""
    blocks: list[list[str]] = []
    fresh = True
    for line in text.splitlines():
        if not line.strip():
            fresh = True
            continue
        if fresh or BLOCK_START.match(line):
            blocks.append([])
        blocks[-1].append(line)
        fresh = line.startswith("#")
    return [" ".join(" ".join(block).split()) for block in blocks]


@pytest.mark.parametrize(
    ("heading", "number", "also"),
    [
        pytest.param(
            "## Filing imported statement files",
            3,
            # Two inboxes: PersonalFinance's, whose file is removed, and FilingCabinet's.
            ("`[paths].inbox_dir`", "`[paths].inbox`"),
            id="statement",
        ),
        pytest.param("## Documenting a hand-entered balance", 2, (), id="balance"),
        pytest.param("## Documenting a transaction", 3, (), id="transaction"),
    ],
)
def test_filing_steps_confirm_by_locate(heading, number, also):
    section = _section((ROOT / "AGENTS.md").read_text(encoding="utf-8"), heading)
    step = next((b for b in _blocks(section) if b.startswith(f"{number}. ")), "")
    missing = [t for t in ("`locate <sha256>`", "`missing_since`", *also) if t not in step]
    assert not missing, f"AGENTS.md '{heading}' step {number} does not name {missing}: {step!r}"


FILING_SKILL = ".github/skills/pf-file-statements/SKILL.md"


def _filing_section() -> str:
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    return _section(text, "## Filing imported statement files")


def test_filing_step_2_names_the_stores_hand_off():
    step = next((b for b in _blocks(_filing_section()) if b.startswith("2. ")), "")
    terms = ("document store's own inbound hand-off", "copy", "`ingest --inbox`",
             "FilingCabinet/blob/dev/docs/Architecture_Interop.md")
    missing = [t for t in terms if t not in step]
    assert not missing, f"AGENTS.md filing step 2 does not name {missing}: {step!r}"


def test_filing_step_2_checks_the_file_type():
    blocks = _blocks(_filing_section())
    step = next((b for b in blocks if b.startswith("2. ")), "")
    check, copied, _ = step.partition("copy it")
    assert copied, f"AGENTS.md filing step 2 does not say to copy the file: {step!r}"
    terms = ("which file types the store accepts", "of any other type is not handed off",
             "report it with its type", "leave it in PersonalFinance's inbox",
             "every batch of that document unfiled")
    missing = [t for t in terms if t not in check]
    assert not missing, f"AGENTS.md filing step 2 does not say {missing} before the copy: {step!r}"

    setting = next((b for b in blocks if "`[ingest].extensions`" in b), "")
    terms = ("The default does not include `.ofx`, `.qfx` or `.csv`",
             "Only the owner changes the setting",
             "never edit the store's configuration",
             "A list that is set replaces the default",
             "restates the default types",
             'needs its leading dot (`".ofx"`)')
    missing = [t for t in terms if t not in setting]
    assert not missing, f"AGENTS.md filing section does not say {missing}: {setting!r}"


def test_bulk_filing_skill_is_linked_and_names_the_tools():
    section = _filing_section()
    assert f"`{FILING_SKILL}`" in section and "`import_batch_list(unfiled=true)`" in section
    path = ROOT / FILING_SKILL
    skill = path.read_text(encoding="utf-8") if path.is_file() else ""
    terms = ("`import_batch_list`", "`import_batch_list(unfiled=true)`",
             "`import_batch_record_filed(batch_id, sha256)`", "`import_batch_lookup(batch_id)`",
             "`pf batch detach`", "AGENTS.md#filing-imported-statement-files")
    missing = [t for t in terms if t not in skill]
    assert not missing, f"{FILING_SKILL} does not name {missing}"


@pytest.mark.parametrize("name", ["install/PROFILE.md", "docs/Development_InstallAdoption.md"])
def test_install_texts_cover_every_skill_an_install_uses(name):
    text = " ".join((ROOT / name).read_text(encoding="utf-8").split())
    named = re.findall(r"`AGENTS\.md` and the `pf-fetch-records` skill", text)
    assert not named, f"{name} leaves out pf-file-statements: {named}"
    assert "`AGENTS.md` and the `pf-fetch-records` and `pf-file-statements` skills" in text


def test_no_step_confirms_a_hash_with_find_or_status():
    skills = sorted((ROOT / ".github" / "skills").rglob("*.md"))
    assert skills, "no skill files found"
    hits = []
    for path in (ROOT / "AGENTS.md", ROOT / "install" / "PROFILE.md", *skills):
        for block in _blocks(path.read_text(encoding="utf-8")):
            lowered = block.lower()
            if "confirm" not in lowered or not ("sha256" in lowered or "hash" in lowered):
                continue
            if any(FIND_OR_STATUS.fullmatch(span) for span in re.findall(r"`([^`]+)`", block)):
                hits.append(f"{path.relative_to(ROOT).as_posix()}: {block}")
    assert not hits, "find and status cannot confirm a hash:\n" + "\n".join(hits)

"""Docs drift: the README status section names every shipped migration and MCP tool, and the
AGENTS.md tool table agrees with the registry. Reads the registries; holds no literal list."""

import re
from pathlib import Path

from conftest import all_migrations

from personalfinance import mcp_server

ROOT = Path(__file__).resolve().parent.parent
TOOL_ROW = re.compile(r"^\| `([a-z_]+)` \|")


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

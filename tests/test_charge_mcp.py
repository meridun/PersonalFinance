"""The MCP surface of unsettled charges (#136): round trip, exact inputs, tool errors, and no tool
for the owner-only verbs. All data is invented."""

import asyncio
from datetime import date

import pytest
from test_charge import CARD, SHA_A, SPLIT, _setup, dump, store_txn

from personalfinance import charges, db, mcp_server

READ = {"charge_list": {"state", "account", "owner", "limit", "offset"},
        "charge_candidates": {"charge_id"}}
WRITE = {
    "charge_record": {"charged_on", "amount", "description", "currency", "account", "category",
                      "tags", "note"},
    "charge_update": {"charge_id", "charged_on", "amount", "currency", "description", "account",
                      "category", "note", "add_tags", "remove_tags", "clear"},
    "charge_split": {"charge_id", "parts", "amount", "dry_run"},
    "charge_record_filed": {"charge_id", "sha256", "note"},
    "charge_record_order": {"charge_id", "source", "order"},
    "charge_match": {"charge_id", "txn_id", "keep_category", "keep_note", "keep_parts",
                     "keep_document_notes", "dry_run"},
}


@pytest.fixture()
def live(tmp_path, monkeypatch):
    monkeypatch.setattr(charges, "_today", lambda: date(2030, 6, 10))
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    monkeypatch.setenv("PF_DB", str(db_path))
    yield conn
    conn.close()


def call(name, *args, **kwargs):
    fn = getattr(mcp_server, name, None)
    assert fn is not None, f"no tool {name}"
    if name not in READ:
        return fn(*args, **kwargs)
    conn = mcp_server._connect()
    try:
        return fn(conn, *args, **kwargs)
    finally:
        conn.close()


def test_round_trip(live):
    got = call("charge_record", "2030-05-30", "-84.00", "Example Store", currency="USD")
    assert (got["charge_id"], got["state"], got["owner"]) == (1, "recorded", None)
    assert call("charge_update", 1, account=CARD, add_tags=["gift"])["account"] == CARD
    assert call("charge_split", 1, SPLIT["parts"], dry_run=True)["status"] == "dry_run"
    assert call("charge_split", 1, SPLIT["parts"])["status"] == "split"
    assert call("charge_record_filed", 1, SHA_A, note="till slip")["status"] == "recorded"
    assert call("charge_record_order", 1, "shop", "EX-1")["status"] == "recorded"
    tid = store_txn(live)
    (entry,) = call("charge_candidates")["charges"]
    assert [c["txn_id"] for c in entry["candidates"]] == [tid]
    before = dump(live)
    dry = call("charge_match", 1, tid, dry_run=True)
    assert dry["refusal"] is None and dump(live) == before
    assert call("charge_match", 1, tid)["charge"]["state"] == "posted"
    assert call("charge_list")["charges"] == []
    (row,) = call("charge_list", state="posted")["charges"]
    assert row["posted"]["txn_id"] == tid


@pytest.mark.parametrize("name, args", [
    ("charge_record", ("2030-05-30", -84.0, "Example Store")),
    ("charge_record", ("2030-05-30", "-84.00", "card 123456789", "USD")),
    ("charge_update", (99,)), ("charge_split", (1, [])), ("charge_split", (1, [], None, "yes")),
    ("charge_record_filed", (99, SHA_A)), ("charge_record_order", (99, "shop", "EX-1")),
    ("charge_match", (99, 1)), ("charge_match", (1, 1, None, None, None, None, "yes")),
    ("charge_list", ("pending",)), ("charge_candidates", (99,))], ids=str)
def test_bad_input_is_a_tool_error(live, name, args):
    before = dump(live)
    assert hasattr(mcp_server, name), f"no tool {name}"
    with pytest.raises(mcp_server.ToolError) as err:
        call(name, *args)
    assert "123456789" not in str(err.value) and dump(live) == before


def test_registered_tools(live):
    pytest.importorskip("mcp.server.fastmcp")
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    assert {n for n in tools if n.startswith("charge")} == set(READ) | set(WRITE)
    for name, inputs in {**READ, **WRITE}.items():
        assert set(tools[name].inputSchema.get("properties", {})) == inputs, name
        assert tools[name].annotations.readOnlyHint is (name in READ), name
    match = " ".join(tools["charge_match"].description.split())
    assert "the owner confirmed" in match and "only one candidate" in match

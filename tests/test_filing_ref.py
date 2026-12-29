"""FilingCabinet references on import batches (#10): record, both lookups, refusals; the
owner's detach (#121); and the batch listing's reference and unfiled filter (#119).

Every batch here comes from fabricated OFX (``conftest.build_ofx``); every hash is computed
from those bytes, never a real document's.
"""

import hashlib
import inspect
import json
from pathlib import Path

import pytest
from conftest import build_ofx, txn
from test_docs_drift import _section

from personalfinance import accounts, balances, cli, importer, ledger, mcp_server

ROOT = Path(__file__).resolve().parent.parent


def _imp(conn, path):
    key = importer.key_path_for(conn.execute("PRAGMA database_list").fetchone()["file"])
    return importer.import_ofx(conn, path, account="Checking", key_path=key)


@pytest.fixture()
def batch(conn, write_ofx):
    """One imported batch: (conn, batch id, its source sha256)."""
    accounts.add_account(conn, name="Checking", type="checking")
    path = write_ofx("stmt.ofx", build_ofx([txn("F1"), txn("F2", amt="-2.00")]))
    result = _imp(conn, path)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    return conn, result["import_batch_id"], sha


def ref_count(conn):
    return conn.execute("SELECT COUNT(*) FROM external_ref WHERE entity_type = 'import_batch'"
                        ).fetchone()[0]


# --- engine -------------------------------------------------------------------------------

def test_record_inserts_one_ref_and_lookup_by_batch_returns_it(batch):
    conn, bid, sha = batch
    result = ledger.record_filed(conn, batch_id=bid, sha256=sha)
    assert result["recorded"] is True
    assert result["import_batch_id"] == bid
    assert result["filingcabinet_sha256"] == sha
    rows = conn.execute(
        "SELECT entity_type, entity_id, system, ref_kind, ref_value FROM external_ref "
        "WHERE entity_type = 'import_batch'").fetchall()
    assert [tuple(r) for r in rows] == [("import_batch", bid, "filingcabinet", "sha256", sha)]
    found = ledger.lookup_import_batch(conn, batch_id=bid)
    assert found["filingcabinet_sha256"] == sha
    assert found["source_sha256"] == sha
    assert found["original_filename"] == "stmt.ofx"


def test_lookup_by_sha256_returns_the_batch(batch):
    conn, bid, sha = batch
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    found = ledger.lookup_import_batch(conn, sha256=sha)
    assert found["import_batch_id"] == bid
    assert found["filingcabinet_sha256"] == sha
    assert ledger.lookup_import_batch(conn, sha256=sha.upper())["import_batch_id"] == bid


def test_uppercase_hash_is_accepted_and_stored_lowercase(batch):
    conn, bid, sha = batch
    result = ledger.record_filed(conn, batch_id=bid, sha256=sha.upper())
    assert result["recorded"] is True
    assert conn.execute("SELECT ref_value FROM external_ref WHERE entity_type = "
                        "'import_batch'").fetchone()[0] == sha


def test_recording_twice_leaves_one_row(batch):
    conn, bid, sha = batch
    assert ledger.record_filed(conn, batch_id=bid, sha256=sha)["recorded"] is True
    again = ledger.record_filed(conn, batch_id=bid, sha256=sha)
    assert again["recorded"] is False
    assert again["filingcabinet_sha256"] == sha
    assert ref_count(conn) == 1


def test_lookup_by_batch_before_recording_has_null_ref(batch):
    conn, bid, sha = batch
    found = ledger.lookup_import_batch(conn, batch_id=bid)
    assert found["import_batch_id"] == bid
    assert found["filingcabinet_sha256"] is None


@pytest.mark.parametrize("kwargs, match", [
    ({"batch_id": 999}, "no import batch #999 - nothing recorded"),
    ({"sha256": "a" * 63}, "malformed sha256"),
    ({"sha256": "g" * 64}, "malformed sha256"),
    ({"sha256": " " + "a" * 64}, "malformed sha256"),
    ({"sha256": "a" * 64 + "\n"}, "malformed sha256"),
    ({"sha256": 12345}, "malformed sha256"),
    ({"sha256": "b" * 64}, "not batch #1's file"),
    ({"batch_id": True}, "batch id"),
    ({"batch_id": "1"}, "batch id"),
])
def test_record_refusals_write_nothing(batch, kwargs, match):
    conn, bid, sha = batch
    args = {"batch_id": bid, "sha256": sha, **kwargs}
    with pytest.raises(ValueError, match=match):
        ledger.record_filed(conn, **args)
    assert ref_count(conn) == 0


def test_lookup_needs_exactly_one_key(batch):
    conn, bid, sha = batch
    with pytest.raises(ValueError, match="exactly one"):
        ledger.lookup_import_batch(conn)
    with pytest.raises(ValueError, match="exactly one"):
        ledger.lookup_import_batch(conn, batch_id=bid, sha256=sha)


def test_lookup_refusals(batch):
    conn, bid, sha = batch
    with pytest.raises(ValueError, match="no import batch #999"):
        ledger.lookup_import_batch(conn, batch_id=999)
    with pytest.raises(ValueError, match="malformed sha256"):
        ledger.lookup_import_batch(conn, sha256="xyz")


def test_lookup_by_sha256_without_ref_is_not_linked_and_names_the_batch(batch):
    conn, bid, sha = batch
    with pytest.raises(ValueError, match="no import batch is linked") as exc:
        ledger.lookup_import_batch(conn, sha256="c" * 64)
    assert "has this file's hash" not in str(exc.value)
    with pytest.raises(ValueError, match="no import batch is linked") as exc:
        ledger.lookup_import_batch(conn, sha256=sha)
    assert f"batch #{bid} has this file's hash but no FilingCabinet reference yet" in str(
        exc.value)


SUB_A = {"rows": [{"posted_on": "2026-01-05", "amount": "-1.00", "description": "Fee"}]}
SUB_B = {"rows": [{"posted_on": "2026-01-06", "amount": "2.00", "description": "Interest"}]}


@pytest.fixture()
def shared(conn, tmp_path):
    """#58: one fabricated document imported by extraction for two accounts:
    (conn, batch id for Checking, batch id for Savings, the document's sha256)."""
    accounts.add_account(conn, name="Checking", type="checking")
    accounts.add_account(conn, name="Savings", type="savings")
    doc = tmp_path / "two_statements.pdf"
    doc.write_bytes(b"%PDF-1.4\n% fabricated two-account statement\n")
    ids = [importer.import_extraction(conn, doc, account=name, submission=sub)
           ["import_batch_id"] for name, sub in (("Checking", SUB_A), ("Savings", SUB_B))]
    return conn, ids[0], ids[1], hashlib.sha256(doc.read_bytes()).hexdigest()


def test_lookup_of_a_shared_document_never_picks_one(shared):
    conn, a, b, sha = shared
    for bid in (a, b):
        assert ledger.record_filed(conn, batch_id=bid, sha256=sha)["recorded"] is True
    with pytest.raises(ValueError, match="pass account") as exc:
        ledger.lookup_import_batch(conn, sha256=sha)
    assert f"#{a} ('Checking')" in str(exc.value) and f"#{b} ('Savings')" in str(exc.value)
    found = ledger.lookup_import_batch(conn, sha256=sha, account="Savings")
    assert found["import_batch_id"] == b and found["account"] == "Savings"
    assert found["filingcabinet_sha256"] == sha
    assert ledger.lookup_import_batch(conn, sha256=sha, account="Checking")[
        "import_batch_id"] == a
    assert ledger.lookup_import_batch(conn, batch_id=a)["account"] == "Checking"


def test_lookup_of_a_shared_document_with_one_reference(shared):
    conn, a, b, sha = shared
    ledger.record_filed(conn, batch_id=a, sha256=sha)
    assert ledger.lookup_import_batch(conn, sha256=sha)["import_batch_id"] == a
    with pytest.raises(ValueError, match="no import batch of account 'Savings' is linked") as exc:
        ledger.lookup_import_batch(conn, sha256=sha, account="Savings")
    assert f"batch #{b} has this file's hash but no FilingCabinet reference yet" in str(
        exc.value)


def test_lookup_of_a_shared_document_without_references_lists_every_batch(shared):
    conn, a, b, sha = shared
    with pytest.raises(ValueError, match="no import batch is linked") as exc:
        ledger.lookup_import_batch(conn, sha256=sha)
    assert f"batches #{a}, #{b} have this file's hash but no FilingCabinet reference yet" in \
        str(exc.value)


def test_lookup_account_refusals(shared):
    conn, a, b, sha = shared
    with pytest.raises(ValueError, match="account applies only to a sha256 lookup"):
        ledger.lookup_import_batch(conn, batch_id=a, account="Checking")
    with pytest.raises(ValueError, match="no account named 'Nope'"):
        ledger.lookup_import_batch(conn, sha256=sha, account="Nope")


def test_batch_list_names_the_recorded_account(shared):
    conn, a, b, sha = shared
    rows = {r["import_batch_id"]: r for r in ledger.list_import_batches(conn)}
    assert (rows[a]["account"], rows[b]["account"]) == ("Checking", "Savings")
    assert rows[a]["source_sha256"] == rows[b]["source_sha256"] == sha


def test_cli_and_mcp_lookup_take_an_account(shared, db_path, capsys):
    conn, a, b, sha = shared
    for bid in (a, b):
        ledger.record_filed(conn, batch_id=bid, sha256=sha)
    rc, _, err = run(capsys, "--db", db_path, "batch", "lookup", "--sha256", sha)
    assert rc == 1 and "pass account" in err
    rc, out, _ = run(capsys, "--db", db_path, "batch", "lookup", "--sha256", sha,
                     "--account", "Savings")
    assert rc == 0 and f"#{b}  " in out and "Savings" in out
    rc, out, _ = run(capsys, "--db", db_path, "batch", "lookup", "--sha256", sha,
                     "--account", "Savings", "--json")
    assert rc == 0
    assert json.loads(out) == ledger.lookup_import_batch(conn, sha256=sha, account="Savings")
    assert mcp_server.import_batch_lookup(conn, sha256=sha, account="Checking")[
        "import_batch_id"] == a
    with pytest.raises(mcp_server.ToolError, match="pass account"):
        mcp_server.import_batch_lookup(conn, sha256=sha)


def test_no_file_or_path_parameters():
    # AC4: nothing in this feature reads, moves or deletes inbox files.
    for fn in (ledger.record_filed, ledger.lookup_import_batch,
               mcp_server.import_batch_record_filed, mcp_server.import_batch_lookup):
        params = set(inspect.signature(fn).parameters) - {"conn"}
        lookup = fn in (ledger.lookup_import_batch, mcp_server.import_batch_lookup)
        assert params == ({"batch_id", "sha256", "account"} if lookup
                          else {"batch_id", "sha256"})


# --- detach (#121) -------------------------------------------------------------------------

def test_detach_removes_the_reference_and_it_can_be_recorded_again(batch):
    conn, bid, sha = batch
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    result = ledger.detach_filed(conn, batch_id=bid, sha256=sha.upper())
    assert result == {**ledger.lookup_import_batch(conn, batch_id=bid), "sha256": sha}
    assert result["import_batch_id"] == bid
    assert result["filingcabinet_sha256"] is None
    assert ref_count(conn) == 0
    with pytest.raises(ValueError, match="no import batch is linked"):
        ledger.lookup_import_batch(conn, sha256=sha)
    again = ledger.record_filed(conn, batch_id=bid, sha256=sha)
    assert again["recorded"] is True and again["filingcabinet_sha256"] == sha


@pytest.mark.parametrize("recorded, kwargs, match", [
    (True, {"batch_id": 999}, "no import batch #999"),
    (True, {"batch_id": 0}, "batch id must be between 1 and"),
    (True, {"batch_id": 2**63}, "batch id must be between 1 and"),
    (True, {"batch_id": True}, "batch id must be an integer"),
    (True, {"sha256": "a" * 63}, "malformed sha256"),
    (True, {"sha256": "b" * 64}, "document b{64} is not recorded against batch #1"),
    (False, {}, "is not recorded against batch #1"),
])
def test_detach_refusals_change_nothing(batch, recorded, kwargs, match):
    conn, bid, sha = batch
    if recorded:
        ledger.record_filed(conn, batch_id=bid, sha256=sha)
    before = list(conn.iterdump())
    with pytest.raises(ValueError, match=f"{match}.* - nothing detached$"):
        ledger.detach_filed(conn, **{"batch_id": bid, "sha256": sha, **kwargs})
    assert not conn.in_transaction
    assert list(conn.iterdump()) == before


def test_second_detach_is_refused(batch):
    conn, bid, sha = batch
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    ledger.detach_filed(conn, batch_id=bid, sha256=sha)
    before = list(conn.iterdump())
    with pytest.raises(ValueError, match="is not recorded against batch .* - nothing detached$"):
        ledger.detach_filed(conn, batch_id=bid, sha256=sha)
    assert list(conn.iterdump()) == before


def test_detach_removes_only_that_batchs_reference(shared):
    conn, a, b, sha = shared
    for bid in (a, b):
        ledger.record_filed(conn, batch_id=bid, sha256=sha)
    txn_id = conn.execute("SELECT MIN(txn_id) FROM txn").fetchone()[0]
    ledger.record_txn_document(conn, txn_id=txn_id, sha256=sha)
    balances.add_snapshot(conn, account="Checking", as_of="2026-01-31", amount="10.00",
                          sha256=sha)
    ref_id = conn.execute(
        "SELECT external_ref_id FROM external_ref WHERE entity_type = 'import_batch' "
        "AND entity_id = ?", (a,)).fetchone()[0]
    before = list(conn.iterdump())
    ledger.detach_filed(conn, batch_id=a, sha256=sha)
    after = list(conn.iterdump())
    gone = [line for line in before if line not in after]
    assert len(gone) == 1 and gone[0].startswith(f'INSERT INTO "external_ref" VALUES({ref_id},')
    assert after == [line for line in before if line != gone[0]]
    assert ledger.lookup_import_batch(conn, sha256=sha)["import_batch_id"] == b


# --- batch list (#119) ----------------------------------------------------------------------

def test_batch_list_carries_the_reference(batch):
    conn, bid, sha = batch
    (before,) = ledger.list_import_batches(conn)
    assert before["import_batch_id"] == bid
    assert before.get("filingcabinet_sha256", "no such key") is None
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    (after,) = ledger.list_import_batches(conn)
    assert after == {**before, "filingcabinet_sha256": sha}
    # A second reference row neither inflates txn_count nor replaces the first one.
    conn.execute("INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
                 "created_at) SELECT entity_type, entity_id, system, ref_kind, ?, created_at "
                 "FROM external_ref WHERE entity_type = 'import_batch'", ("0" * 64,))
    assert ref_count(conn) == 2
    assert ledger.list_import_batches(conn) == [after]
    assert after["txn_count"] == 2
    assert after["filingcabinet_sha256"] == ledger.lookup_import_batch(
        conn, batch_id=bid)["filingcabinet_sha256"]


def _ids(rows):
    return [row["import_batch_id"] for row in rows]


def test_batch_list_unfiled_judges_each_batch_not_its_document(shared):
    conn, a, b, sha = shared
    assert ledger.list_import_batches(conn, unfiled=True) == ledger.list_import_batches(conn)
    ledger.record_filed(conn, batch_id=a, sha256=sha)
    left = ledger.list_import_batches(conn, unfiled=True)
    assert _ids(left) == [b]
    assert left[0]["source_sha256"] == sha and left[0]["accounts"] == ["Savings"]
    assert _ids(ledger.list_import_batches(conn)) == [b, a]
    ledger.record_filed(conn, batch_id=b, sha256=sha)
    assert ledger.list_import_batches(conn, unfiled=True) == []
    assert _ids(ledger.list_import_batches(conn)) == [b, a]


def test_batch_list_takes_no_path_and_writes_nothing(batch):
    conn, bid, sha = batch
    for fn in (ledger.list_import_batches, mcp_server.import_batch_list):
        assert set(inspect.signature(fn).parameters) == {"conn", "unfiled"}
    before = list(conn.iterdump())
    for unfiled in (False, True):
        ledger.list_import_batches(conn, unfiled=unfiled)
    assert list(conn.iterdump()) == before


# --- CLI ----------------------------------------------------------------------------------

def run(capsys, *argv):
    rc = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli_record_and_lookup_text(batch, db_path, capsys):
    conn, bid, sha = batch
    rc, out, _ = run(capsys, "--db", db_path, "batch", "record-filed", "--batch", bid,
                     "--sha256", sha)
    assert rc == 0
    assert out.strip() == f"recorded FilingCabinet reference for batch #{bid} (stmt.ofx): {sha}"
    rc, out, _ = run(capsys, "--db", db_path, "batch", "record-filed", "--batch", bid,
                     "--sha256", sha)
    assert rc == 0 and out.startswith("already recorded: ")
    rc, out, _ = run(capsys, "--db", db_path, "batch", "lookup", "--sha256", sha)
    assert rc == 0
    assert f"#{bid}  " in out and "stmt.ofx" in out and f"filingcabinet: {sha}" in out
    assert ref_count(conn) == 1


def test_cli_lookup_not_recorded_text(batch, db_path, capsys):
    conn, bid, sha = batch
    rc, out, _ = run(capsys, "--db", db_path, "batch", "lookup", "--batch", bid)
    assert rc == 0 and "filingcabinet: not recorded" in out


def test_cli_json_equals_engine(batch, db_path, capsys):
    conn, bid, sha = batch
    rc, out, _ = run(capsys, "--db", db_path, "batch", "record-filed", "--batch", bid,
                     "--sha256", sha, "--json")
    assert rc == 0
    assert json.loads(out) == {**ledger.lookup_import_batch(conn, batch_id=bid),
                               "recorded": True}
    for flag, value in (("--batch", bid), ("--sha256", sha)):
        rc, out, _ = run(capsys, "--db", db_path, "batch", "lookup", flag, value, "--json")
        assert rc == 0
        assert json.loads(out) == ledger.lookup_import_batch(conn, batch_id=bid)


def test_cli_refusal_exits_1(batch, db_path, capsys):
    conn, bid, sha = batch
    rc, _, err = run(capsys, "--db", db_path, "batch", "record-filed", "--batch", bid,
                     "--sha256", "f" * 64)
    assert rc == 1 and err.startswith("error: ") and "nothing recorded" in err
    rc, _, err = run(capsys, "--db", db_path, "batch", "lookup", "--batch", 999)
    assert rc == 1 and "error: no import batch #999" in err
    assert ref_count(conn) == 0


def test_cli_lookup_is_read_only(capsys, tmp_path):
    missing = tmp_path / "nope.db"
    rc, _, err = run(capsys, "--db", missing, "batch", "lookup", "--batch", 1)
    assert rc == 1 and "no database" in err
    assert not missing.exists()


def test_cli_batch_list_shows_and_filters_the_reference(shared, db_path, capsys):
    conn, a, b, sha = shared
    ls = ("--db", db_path, "batch", "list")
    ledger.record_filed(conn, batch_id=a, sha256=sha)
    rc, out, _ = run(capsys, *ls)
    line_b, line_a = out.splitlines()
    assert rc == 0
    assert line_a.startswith(f"#{a}  ")
    assert line_a.endswith("-> Checking  filingcabinet: recorded")
    assert line_b.startswith(f"#{b}  ")
    assert line_b.endswith("-> Savings  filingcabinet: not recorded")
    assert run(capsys, *ls, "--unfiled") == (0, line_b + "\n", "")
    rc, out, _ = run(capsys, *ls, "--json")
    assert rc == 0 and json.loads(out) == ledger.list_import_batches(conn)
    rc, out, _ = run(capsys, *ls, "--unfiled", "--json")
    assert rc == 0 and _ids(json.loads(out)) == [b]
    ledger.record_filed(conn, batch_id=b, sha256=sha)
    assert run(capsys, *ls, "--unfiled") == (0, "no unfiled import batches\n", "")
    assert run(capsys, *ls, "--unfiled", "--json") == (0, "[]\n", "")
    assert len(run(capsys, *ls)[1].splitlines()) == 2


def test_cli_batch_list_with_no_batches(conn, db_path, capsys):
    assert run(capsys, "--db", db_path, "batch", "list") == (0, "no import batches\n", "")
    assert run(capsys, "--db", db_path, "batch", "list", "--unfiled") == (
        0, "no unfiled import batches\n", "")


def test_cli_detach(batch, db_path, capsys):
    conn, bid, sha = batch
    detach = ("--db", db_path, "batch", "detach", "--batch", bid, "--sha256", sha)
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    assert run(capsys, *detach) == (0, f"detached {sha} from batch #{bid}\n", "")
    assert ref_count(conn) == 0
    rc, out, err = run(capsys, *detach)
    assert rc == 1 and not out and err.startswith("error: ") and "nothing detached" in err
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    rc, out, _ = run(capsys, *detach, "--json")
    assert rc == 0
    assert json.loads(out) == {**ledger.lookup_import_batch(conn, batch_id=bid), "sha256": sha}


@pytest.mark.parametrize("args", [("--batch", "1"), ("--sha256", "a" * 64)])
def test_cli_detach_needs_batch_and_sha256(db_path, args, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(db_path), "batch", "detach", *args])
    assert exc.value.code == 2
    assert "the following arguments are required" in capsys.readouterr().err


# --- MCP ----------------------------------------------------------------------------------

def test_mcp_lookup_mirrors_engine(batch):
    conn, bid, sha = batch
    ledger.record_filed(conn, batch_id=bid, sha256=sha)
    assert mcp_server.import_batch_lookup(conn, batch_id=bid) == ledger.lookup_import_batch(
        conn, batch_id=bid)
    assert mcp_server.import_batch_lookup(conn, sha256=sha) == ledger.lookup_import_batch(
        conn, sha256=sha)
    with pytest.raises(mcp_server.ToolError, match="no import batch #999"):
        mcp_server.import_batch_lookup(conn, batch_id=999)


def test_mcp_batch_list_filters_unfiled(shared):
    conn, a, b, sha = shared
    ledger.record_filed(conn, batch_id=a, sha256=sha)
    assert mcp_server.import_batch_list(conn) == ledger.list_import_batches(conn)
    rows = mcp_server.import_batch_list(conn, unfiled=True)
    assert rows == ledger.list_import_batches(conn, unfiled=True)
    assert _ids(rows) == [b]
    for bad in ("yes", 1, None):
        with pytest.raises(mcp_server.ToolError, match="unfiled must be true or false"):
            mcp_server.import_batch_list(conn, unfiled=bad)


def test_mcp_batch_list_schema():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    tool = tools["import_batch_list"]
    assert set(tool.inputSchema["properties"]) == {"unfiled"}
    assert tool.annotations.readOnlyHint is True
    assert "filingcabinet_sha256" in tool.description and "unfiled" in tool.description


def test_mcp_record_writes_and_maps_refusals(batch, db_path, monkeypatch):
    conn, bid, sha = batch
    monkeypatch.setenv("PF_DB", str(db_path))
    result = mcp_server.import_batch_record_filed(bid, sha)
    assert result == {**ledger.lookup_import_batch(conn, batch_id=bid), "recorded": True}
    assert mcp_server.import_batch_record_filed(bid, sha)["recorded"] is False
    with pytest.raises(mcp_server.ToolError, match="malformed sha256"):
        mcp_server.import_batch_record_filed(bid, "nope")
    with pytest.raises(mcp_server.ToolError, match="no import batch #999"):
        mcp_server.import_batch_record_filed(999, sha)
    assert ref_count(conn) == 1


def test_mcp_tool_schemas_and_annotations():
    pytest.importorskip("mcp.server.fastmcp")
    import asyncio

    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    lookup, record = tools["import_batch_lookup"], tools["import_batch_record_filed"]
    assert set(lookup.inputSchema["properties"]) == {"batch_id", "sha256", "account"}
    assert set(record.inputSchema["properties"]) == {"batch_id", "sha256"}
    assert lookup.annotations.readOnlyHint is True
    assert record.annotations.readOnlyHint is False
    assert record.annotations.destructiveHint is False
    assert record.annotations.idempotentHint is True
    assert "import_batch_lookup" in mcp_server.READ_ONLY_TOOLS
    assert "import_batch_record_filed" in mcp_server.WRITE_TOOLS


def test_no_mcp_tool_detaches():
    assert not [name for name in mcp_server.TOOL_NAMES if "detach" in name]


# --- docs ---------------------------------------------------------------------------------

def test_docs_name_the_detach_verb():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "`pf batch detach" in _section(agents, "## Filing imported statement files")
    for name in ("Architecture.md", "Architecture_Integrations.md"):
        assert "`pf batch detach" in (ROOT / "docs" / name).read_text(encoding="utf-8"), name

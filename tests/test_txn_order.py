"""Retailer orders on a transaction (#111): record / detach / lookup, the row shape and the
has-an-order filter, byte-identical output on a ledger with no references, batch revert, the
CLI, the MCP surface and the docs.

Every source, order id, name and amount here is invented; digit runs are obviously fake.
"""

import asyncio
import json
import re
import threading
from pathlib import Path

import pytest
from conftest import build_ofx, txn
from test_category import NOW, _setup, _txn, run
from test_txn_document import MARKET, PLAIN_ROW, PLAIN_TEXT, SHA_A, SHA_B

from personalfinance import accounts, db, ledger, mcp_server, tags

ROOT = Path(__file__).resolve().parent.parent
SHOP = "examplestore"
OTHER = "other-shop.test"
ID_A = "ZX-0001-Ab"
ID_B = "ZX-0002"
FULL_WIDTH_13 = "\uff11" * 13
BAD_SOURCES = {
    "blank": "   ",
    "long": "q" * 33,
    "space": "zorb shop",
    "slash": "zorb/shop",
    "leading-punctuation": "-zorbshop",
    "control": "zorb\x07shop",
    "non-ascii": "z\u00f6rbshop",
    "folds-to-ascii": "\u212aiosk",  # the Kelvin sign lower-cases to an ASCII k
    "digits": "zorb123456789",
    "not-text": 987654,
}
BAD_ORDERS = {
    "blank": "   ",
    "long": "Q" * 65,
    "control": "ZX\x0777",
    "format": "ZX\u202e77",
    "digits": "ZX1234567890123",
    "full-width-digits": FULL_WIDTH_13,
    "not-text": 987654,
}
BAD_PAIRS = [pytest.param(v, ID_A, v, id=f"source-{k}") for k, v in BAD_SOURCES.items()] + [
    pytest.param(SHOP, v, v, id=f"order-{k}") for k, v in BAD_ORDERS.items()]
FORM_ERROR = "look up by sha256, or by source and order together"
HALF_FORMS = [
    {}, {"source": SHOP}, {"order": ID_A}, {"sha256": SHA_A, "source": SHOP, "order": ID_A},
    {"sha256": SHA_A, "source": SHOP}, {"sha256": SHA_A, "order": ID_A},
]


@pytest.fixture()
def books(conn):
    _setup(conn)
    tags.add_tag(conn, name="gift")
    return conn


@pytest.fixture()
def pf(capsys, tmp_path):
    db_path = tmp_path / "data" / "pf.db"

    def call(*argv):
        return run(capsys, "--db", db_path, *argv)

    assert call("migrate")[0] == 0
    conn = db.connect(db_path)
    _setup(conn)
    conn.close()
    call.db_path = db_path
    return call


@pytest.fixture()
def live(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "pf.db"
    conn = db.connect(db_path)
    db.migrate(conn)
    _setup(conn)
    tags.add_tag(conn, name="gift")
    conn.close()
    monkeypatch.setenv("PF_DB", str(db_path))
    return db_path


def _record(conn, txn_id, order=ID_A, source=SHOP):
    return ledger.record_txn_order(conn, txn_id=txn_id, source=source, order=order)


def _detach(conn, txn_id, order=ID_A, source=SHOP):
    return ledger.detach_txn_order(conn, txn_id=txn_id, source=source, order=order)


def _stored(conn):
    """Every reference, as stored."""
    return [tuple(r) for r in conn.execute("SELECT * FROM external_ref ORDER BY 1")]


def _orders(conn, txn_id):
    return ledger.get_transaction(conn, txn_id=txn_id).get("orders")


def _everything_else(conn, txn_id):
    """The transaction with its tags, parts, documents and derived owner, without its orders."""
    row = ledger.get_transaction(conn, txn_id=txn_id)
    row.pop("orders", None)
    return row, tuple(conn.execute("SELECT * FROM txn WHERE txn_id = ?", (txn_id,)).fetchone())


def _assert_no_echo(message, value):
    shown = str(value).strip()
    assert not shown or shown not in message
    assert repr(value) not in message


# --- record ---------------------------------------------------------------------------------

def test_record_stores_one_row_and_is_idempotent(books):
    first = _record(books, 2)
    assert first["status"] == "recorded" and first["txn_id"] == 2
    assert (first["source"], first["order"]) == (SHOP, ID_A)
    assert first["orders"] == [{"source": SHOP, "order": ID_A}]
    ref = books.execute("SELECT entity_type, entity_id, system, ref_kind, ref_value "
                        "FROM external_ref").fetchall()
    assert [tuple(r) for r in ref] == [("txn", 2, "order", SHOP, ID_A)]
    before = _stored(books)
    for source, order in ((SHOP, ID_A), (f"  {SHOP.upper()} ", ID_A), (SHOP, f" {ID_A}  ")):
        again = _record(books, 2, order, source)
        assert again["status"] == "unchanged"
        assert (again["source"], again["order"]) == (SHOP, ID_A)
    assert _stored(books) == before


def test_order_ids_keep_their_case(books):
    _record(books, 2, "zx-ab")
    assert _record(books, 2, "ZX-AB")["status"] == "recorded"
    assert _orders(books, 2) == [{"source": SHOP, "order": "zx-ab"},
                                 {"source": SHOP, "order": "ZX-AB"}]
    assert len(ledger.lookup_transactions(books, source=SHOP, order="ZX-AB")) == 1
    assert ledger.lookup_transactions(books, source=SHOP, order="Zx-Ab") == []


def test_many_to_many(books):
    _record(books, 2, ID_B)
    _record(books, 2, ID_A, OTHER)
    _record(books, 2, ID_A)
    _record(books, 4, ID_B)
    assert _orders(books, 2) == [{"source": SHOP, "order": ID_B},  # record order
                                 {"source": OTHER, "order": ID_A},
                                 {"source": SHOP, "order": ID_A}]
    assert _orders(books, 4) == [{"source": SHOP, "order": ID_B}]


@pytest.mark.parametrize(("source", "order"), [
    ("q" * 32, ID_A), ("9lives.shop_a-b", ID_A), ("shop12345678", ID_A), (SHOP, "Q" * 64),
    (SHOP, "123456789"), (SHOP, "001234567890"), (SHOP, "ZX-123456-123456-12"),
    (SHOP, "ZX 77 / \u00e9"),
])
def test_boundary_values_are_accepted_as_given(books, source, order):
    result = _record(books, 2, order, source)
    assert result["orders"] == [{"source": source, "order": order}]
    assert [r["txn_id"] for r in
            ledger.lookup_transactions(books, source=source, order=order)] == [2]


@pytest.mark.parametrize(("source", "order", "bad"), BAD_PAIRS)
def test_bad_source_or_order_is_refused_everywhere_without_echo(books, source, order, bad):
    _record(books, 2)
    before = _stored(books)
    calls = (
        (lambda: _record(books, 2, order, source), " - nothing recorded"),
        (lambda: _detach(books, 2, order, source), " - nothing detached"),
        (lambda: ledger.lookup_transactions(books, source=source, order=order), ""),
    )
    for call, suffix in calls:
        with pytest.raises(ValueError, match="^order (source|id) ") as err:
            call()
        assert str(err.value).endswith(suffix)
        _assert_no_echo(str(err.value), bad)
    assert _stored(books) == before


@pytest.mark.parametrize("txn_id", [99, 0, -1, True, "2", 2**63])
def test_record_refuses_an_unknown_or_bad_transaction(books, txn_id):
    with pytest.raises(ValueError, match="nothing recorded$") as err:
        _record(books, txn_id)
    _assert_no_echo(str(err.value), ID_A)
    assert _stored(books) == [] and not books.in_transaction


def test_concurrent_records_of_one_order_leave_one_row(books, db_path):
    barrier, results = threading.Barrier(2), []

    def record():
        conn = db.connect(db_path)
        try:
            barrier.wait(timeout=10)
            results.append(_record(conn, 2)["status"])
        except Exception as exc:  # reported by the assertion below
            results.append(repr(exc))
        finally:
            conn.close()

    threads = [threading.Thread(target=record) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results) == ["recorded", "unchanged"]
    assert len(_stored(books)) == 1


# --- lookup, list, count --------------------------------------------------------------------

def test_lookup_by_order_is_newest_first_and_empty_when_unknown(books):
    for txn_id in (4, 1, 3):
        _record(books, txn_id)
    _record(books, 6, ID_B)
    _record(books, 5, ID_A, OTHER)
    rows = ledger.lookup_transactions(books, source=SHOP.upper(), order=f" {ID_A} ")
    assert [r["txn_id"] for r in rows] == [4, 3, 1]
    listed = {r["txn_id"]: r for r in ledger.list_transactions(books)}
    assert rows == [listed[4], listed[3], listed[1]]
    assert ledger.lookup_transactions(books, source=OTHER, order=ID_B) == []


@pytest.mark.parametrize("form", HALF_FORMS, ids=lambda f: "+".join(f) or "none")
def test_lookup_takes_exactly_one_form(books, form):
    with pytest.raises(ValueError, match=f"^{FORM_ERROR}$"):
        ledger.lookup_transactions(books, **form)


def test_a_document_and_an_order_with_equal_text_never_match_each_other(books):
    _record(books, 2, SHA_A, "sha256")
    ledger.record_txn_document(books, txn_id=4, sha256=SHA_A)
    assert [r["txn_id"] for r in ledger.lookup_transactions(books, sha256=SHA_A)] == [4]
    assert [r["txn_id"] for r in
            ledger.lookup_transactions(books, source="sha256", order=SHA_A)] == [2]
    assert [r["txn_id"] for r in ledger.list_transactions(books, has_receipt=True)] == [4]
    assert [r["txn_id"] for r in ledger.list_transactions(books, has_order=True)] == [2]
    rows = {r["txn_id"]: r for r in ledger.list_transactions(books)}
    assert "documents" not in rows[2] and "orders" not in rows[4]


def test_other_references_are_not_orders(books):
    with books:
        books.executemany(
            "INSERT INTO external_ref (entity_type, entity_id, system, ref_kind, ref_value, "
            "created_at) VALUES (?, 3, ?, ?, ?, ?)",
            [("txn", "pemr", SHOP, ID_A, NOW), ("import_batch", "order", SHOP, ID_A, NOW)])
    assert ledger.lookup_transactions(books, source=SHOP, order=ID_A) == []
    assert ledger.list_transactions(books, has_order=True) == []
    assert _orders(books, 3) is None


def test_has_order_filters_list_and_count_with_other_filters(books):
    for txn_id, source in ((1, SHOP), (2, OTHER), (4, SHOP)):
        _record(books, txn_id, ID_A, source)
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A)
    ledger.record_txn_document(books, txn_id=3, sha256=SHA_A)
    for filters, ids in (
        ({}, [4, 2, 1]),
        ({"has_receipt": True}, [2]),
        ({"account": "Checking"}, [2, 1]),
        ({"account": "Checking", "since": "2026-01-06"}, [2]),
    ):
        rows = ledger.list_transactions(books, has_order=True, **filters)
        assert [r["txn_id"] for r in rows] == ids
        assert ledger.count_transactions(books, has_order=True, **filters) == len(ids)


def test_orders_are_attached_past_the_500_id_chunk(books):
    ids = [_txn(books, 1, "2026-02-01", f"bulk{n}", -100) for n in range(501)]
    for txn_id in (ids[0], ids[-1]):
        _record(books, txn_id)
    rows = ledger.list_transactions(books, limit=1000)
    assert {r["txn_id"] for r in rows if "orders" in r} == {ids[0], ids[-1]}


# --- detach ---------------------------------------------------------------------------------

def test_detach_removes_only_that_reference(books):
    _record(books, 2)
    _record(books, 2, ID_B)
    _record(books, 2, ID_A, OTHER)
    _record(books, 4)
    result = _detach(books, 2, f" {ID_A} ", SHOP.upper())
    assert (result["source"], result["order"], result["txn_id"]) == (SHOP, ID_A, 2)
    assert result["orders"] == [{"source": SHOP, "order": ID_B},
                                {"source": OTHER, "order": ID_A}]
    assert _orders(books, 4) == [{"source": SHOP, "order": ID_A}]
    assert _record(books, 2)["status"] == "recorded"
    assert "orders" not in _detach(books, 4)


@pytest.mark.parametrize(("txn_id", "source", "order", "match"), [
    (2, SHOP, ID_B, "^that order is not recorded against transaction #2"),
    (2, SHOP, ID_A.lower(), "^that order is not recorded against transaction #2"),
    (2, OTHER, ID_A, "^that order is not recorded against transaction #2"),
    (3, SHOP, ID_A, "^that order is not recorded against transaction #3"),
    (99, SHOP, ID_A, "^no transaction #99"),
    (0, SHOP, ID_A, "^txn id must be"),
])
def test_detach_of_an_absent_reference_is_refused(books, txn_id, source, order, match):
    _record(books, 2)
    before = _stored(books)
    with pytest.raises(ValueError, match=f"{match}.* - nothing detached$") as err:
        _detach(books, txn_id, order, source)
    _assert_no_echo(str(err.value), order)
    _assert_no_echo(str(err.value), source)
    assert _stored(books) == before and not books.in_transaction


def test_record_and_detach_never_change_the_transaction(books):
    ledger.set_txn_category(books, txn_ids=[2], category="Food")
    ledger.set_txn_tags(books, txn_ids=[2], add=["gift"])
    ledger.set_txn_owner(books, txn_id=2, owner="Alex")
    ledger.set_txn_note(books, txn_id=2, note="weekly shop")
    ledger.split_txn(books, txn_id=2, submission=MARKET)
    ledger.record_txn_document(books, txn_id=2, sha256=SHA_A, note="till slip")
    before = _everything_else(books, 2)
    assert before[0]["parts"] and before[0]["tags"] and before[0]["documents"]
    counts = []
    for step in (lambda: _record(books, 2), lambda: _record(books, 2),
                 lambda: _record(books, 2, ID_B), lambda: _detach(books, 2)):
        step()
        assert _everything_else(books, 2) == before
        counts.append(len(_orders(books, 2) or []))
    assert counts == [1, 1, 2, 1]


# --- CLI ------------------------------------------------------------------------------------

PAIR = ("--source", SHOP, "--order", ID_A)
MARKET_LINE = "#2  2026-01-06        -50.00 USD  Checking  Example Market - POS\n"
ORDER_LINE = f"    order {SHOP} {ID_A}\n"


def test_no_references_gives_the_same_list_output_as_before(pf):
    assert pf("txn", "list", "--until", "2026-01-06") == (0, PLAIN_TEXT, "")
    rc, out, _ = pf("txn", "list", "--until", "2026-01-05", "--json")
    assert rc == 0 and out == json.dumps([PLAIN_ROW], indent=2) + "\n"
    before = [pf("txn", "list", *extra)[1] for extra in ((), ("--json",))]
    assert pf("txn", "record-order", "--txn", 2, *PAIR)[0] == 0
    during = [pf("txn", "list", *extra)[1] for extra in ((), ("--json",))]
    assert during[0] != before[0] and during[1] != before[1]
    assert pf("txn", "detach-order", "--txn", 2, *PAIR)[0] == 0
    assert [pf("txn", "list", *extra)[1] for extra in ((), ("--json",))] == before


def test_cli_record_list_show_lookup_and_detach(pf):
    def record(*extra):
        return pf("txn", "record-order", "--txn", 2, "--source", SHOP.upper(), "--order", ID_A,
                  *extra)

    assert record() == (0, f"recorded txn #2 order {SHOP} {ID_A}\n", "")
    assert record() == (0, f"already recorded: txn #2 order {SHOP} {ID_A}\n", "")
    rc, out, _ = record("--json")
    data = json.loads(out)
    assert rc == 0 and (data["status"], data["source"], data["order"]) == (
        "unchanged", SHOP, ID_A)

    assert pf("txn", "list", "--until", "2026-01-06")[1] == PLAIN_TEXT.replace(
        MARKET_LINE, MARKET_LINE + ORDER_LINE)
    assert pf("txn", "list", "--has-order")[1] == MARKET_LINE + ORDER_LINE
    assert pf("txn", "count", "--has-order")[1] == "1\n"
    assert pf("txn", "show", "--txn", 2)[1] == MARKET_LINE + "  no parts\n" + ORDER_LINE
    rc, out, _ = pf("txn", "show", "--txn", 2, "--json")
    assert json.loads(out)["orders"] == [{"source": SHOP, "order": ID_A}]
    assert pf("txn", "lookup", *PAIR) == (0, MARKET_LINE + ORDER_LINE, "")
    rc, out, _ = pf("txn", "lookup", *PAIR, "--json")
    assert [r["txn_id"] for r in json.loads(out)] == [2]
    unknown = ("--source", SHOP, "--order", ID_B)
    assert pf("txn", "lookup", *unknown) == (0, "no transactions\n", "")
    assert pf("txn", "lookup", *unknown, "--json") == (0, "[]\n", "")

    assert pf("txn", "record-filed", "--txn", 2, "--sha256", SHA_A)[0] == 0
    both = MARKET_LINE + f"    filed {SHA_A}\n" + ORDER_LINE
    assert pf("txn", "lookup", "--sha256", SHA_A) == (0, both, "")

    assert pf("txn", "detach-order", "--txn", 2, *PAIR) == (
        0, f"detached order {SHOP} {ID_A} from txn #2\n", "")
    assert pf("txn", "detach-order", "--txn", 2, *PAIR) == (
        1, "", "error: that order is not recorded against transaction #2 - nothing detached\n")
    assert record()[0] == 0
    rc, out, _ = pf("txn", "detach-order", "--txn", 2, *PAIR, "--json")
    assert rc == 0 and json.loads(out)["order"] == ID_A


@pytest.mark.parametrize("argv", [
    ("record-order", "--txn", 99, *PAIR),
    ("record-order", "--txn", 2, "--source", "zorb shop", "--order", ID_A),
    ("record-order", "--txn", 2, "--source", SHOP, "--order", "ZX1234567890123"),
    ("lookup", "--source", SHOP, "--order", "ZX1234567890123"),
])
def test_cli_refusals_exit_1_with_one_error_line(pf, argv):
    rc, out, err = pf("txn", *argv)
    assert rc == 1 and not out
    assert err.startswith("error: ") and err.count("\n") == 1
    assert "zorb" not in err and "1234567890123" not in err and ID_A not in err
    conn = db.connect(pf.db_path)
    try:
        assert _stored(conn) == []
    finally:
        conn.close()


@pytest.mark.parametrize("form", HALF_FORMS, ids=lambda f: "+".join(f) or "none")
def test_cli_lookup_form_errors_exit_1_with_the_shared_message(pf, form):
    argv = [x for key, value in form.items() for x in (f"--{key}", value)]
    assert pf("txn", "lookup", *argv) == (1, "", f"error: {FORM_ERROR}\n")


# --- batch revert ---------------------------------------------------------------------------

def test_batch_revert_removes_and_counts_order_references(capsys, tmp_path, write_ofx):
    db_path = tmp_path / "data" / "pf.db"
    assert run(capsys, "--db", db_path, "migrate")[0] == 0
    conn = db.connect(db_path)
    accounts.add_account(conn, name="Checking", type="checking")
    conn.close()
    for name, fitid, day in (("jan.ofx", "R1", "20260105"), ("feb.ofx", "R2", "20260205")):
        stmt = write_ofx(name, build_ofx([txn(fitid, amt="-4.50", dt=day)], balance=None))
        assert run(capsys, "--db", db_path, "import", stmt, "--account", "Checking")[0] == 0
    conn = db.connect(db_path)
    try:
        one, two = (r[0] for r in conn.execute("SELECT txn_id FROM txn ORDER BY txn_id"))
        _record(conn, two)
        _record(conn, one)
        _record(conn, one, ID_B)
        ref_ids = [r[0] for r in conn.execute(
            "SELECT external_ref_id FROM external_ref WHERE entity_type = 'txn' "
            "AND entity_id = ? ORDER BY 1", (one,))]
        plan = ledger.plan_batch_revert(conn, batch_id=1)
        assert len(ref_ids) == 2 and plan["removed"]["external_ref"] == ref_ids
        assert ledger.revert_refusal(plan) is None
    finally:
        conn.close()
    rc, out, _ = run(capsys, "--db", db_path, "--backup-dir", tmp_path / "backups", "batch",
                     "revert", 1, "--json")
    assert rc == 0 and json.loads(out)["removed"] == plan["removed"]
    conn = db.connect(db_path)
    try:
        assert [r["txn_id"] for r in
                ledger.lookup_transactions(conn, source=SHOP, order=ID_A)] == [two]
        assert conn.execute("SELECT COUNT(*) FROM external_ref WHERE system = 'order'"
                            ).fetchone()[0] == 1
    finally:
        conn.close()


# --- MCP ------------------------------------------------------------------------------------

def _read(fn, *args, **kwargs):
    conn = mcp_server._connect()
    try:
        return fn(conn, *args, **kwargs)
    finally:
        conn.close()


def test_mcp_record_lookup_and_has_order_round_trip(live):
    done = mcp_server.txn_record_order(2, SHOP, ID_A)
    assert done["status"] == "recorded"
    assert done["orders"] == [{"source": SHOP, "order": ID_A}]
    assert mcp_server.txn_record_order(2, SHOP, ID_A)["status"] == "unchanged"
    assert [r["txn_id"] for r in
            _read(mcp_server.txn_lookup, source=SHOP, order=ID_A)] == [2]
    assert _read(mcp_server.txn_lookup, source=SHOP, order=ID_B) == []
    assert _read(mcp_server.txn_lookup, SHA_B) == []  # sha256 stays the first argument
    assert [r["txn_id"] for r in _read(mcp_server.txn_list, has_order=True)] == [2]
    assert _read(mcp_server.txn_count, has_order=True) == {"total": 1}


@pytest.mark.parametrize("args", [
    (99, SHOP, ID_A), ("2", SHOP, ID_A), (2, "zorb shop", ID_A), (2, SHOP, "ZX1234567890123"),
    (2, SHOP, 987654),
])
def test_mcp_bad_record_is_a_tool_error(live, args):
    with pytest.raises(mcp_server.ToolError, match="nothing recorded$") as err:
        mcp_server.txn_record_order(*args)
    assert not any(text in str(err.value) for text in ("zorb", "1234567890123", "987654", ID_A))
    assert _read(_stored) == []


def test_mcp_bad_lookup_and_flag_are_tool_errors(live):
    for form in HALF_FORMS:
        with pytest.raises(mcp_server.ToolError, match=f"^{FORM_ERROR}$"):
            _read(mcp_server.txn_lookup, **form)
    for tool in (mcp_server.txn_list, mcp_server.txn_count):
        with pytest.raises(mcp_server.ToolError, match="has_order must be true or false"):
            _read(tool, has_order="yes")


def test_mcp_set_verbs_return_orders_only_when_there_are_some(live):
    mcp_server.txn_record_order(2, SHOP, ID_A)
    calls = (lambda i: mcp_server.txn_set_category([i], "Food")[0],
             lambda i: mcp_server.txn_set_tags([i], add=["gift"])[0],
             lambda i: mcp_server.txn_set_note(i, "weekly shop"))
    for call in calls:
        assert call(2)["orders"] == [{"source": SHOP, "order": ID_A}]
        assert "orders" not in call(3)


def test_mcp_server_keeps_digit_only_ids_as_text_and_refuses_numbers(live):
    pytest.importorskip("mcp.server.fastmcp")
    server = mcp_server.build_server()

    def call(name, **arguments):
        return asyncio.run(server.call_tool(name, arguments))

    with pytest.raises(Exception, match="valid string"):
        call("txn_record_order", txn_id=2, source=SHOP, order=4567)
    assert _read(_stored) == []
    call("txn_record_order", txn_id=2, source=SHOP, order="004567")
    assert _read(_orders, 2) == [{"source": SHOP, "order": "004567"}]
    assert "004567" in str(call("txn_lookup", source=SHOP, order="004567"))
    assert "004567" in str(call("txn_list", has_order=True))
    assert "1" in str(call("txn_count", has_order=True))


def test_mcp_registered_tools_shape():
    pytest.importorskip("mcp.server.fastmcp")
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}
    assert tools["txn_lookup"].annotations.readOnlyHint is True
    record = tools["txn_record_order"]
    assert record.annotations.readOnlyHint is False
    assert record.annotations.destructiveHint is False
    assert record.annotations.idempotentHint is True
    description = " ".join(record.description.split())
    assert "owner approved" in description and "pf txn detach-order" in description
    assert not any("detach" in name for name in tools)
    for name in ("txn_list", "txn_lookup", "txn_set_category", "txn_set_tags", "txn_set_note"):
        assert "orders" in tools[name].description, name


# --- docs -----------------------------------------------------------------------------------

def test_docs_describe_order_references():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    match = re.search(r"^## Documenting a transaction\n(.*?)^## ", agents, re.M | re.S)
    assert match, "AGENTS.md has no '## Documenting a transaction' section"
    body = " ".join(match.group(1).split())
    for name in ("txn_record_order(", "txn_lookup(source=", "pf txn detach-order"):
        assert name in body, name
    order_steps = body[body.index("retailer order"):]
    assert order_steps.index("confirm with the owner") < order_steps.index("txn_record_order(")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "pf txn record-order" in readme and "--has-order" in readme
    arch = (ROOT / "docs" / "Architecture.md").read_text(encoding="utf-8")
    assert "**Transaction orders.**" in arch and "pf txn detach-order" in arch
    seams = (ROOT / "docs" / "Architecture_Integrations.md").read_text(encoding="utf-8")
    assert "system='order'" in seams and "txn_record_order" in seams

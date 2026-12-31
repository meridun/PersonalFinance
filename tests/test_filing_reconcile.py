"""Reconciling FilingCabinet references with its export manifest (#90): the manifest loader and
its refusals, the classification of batches, the plan id, `--apply`, the presence check of balance
and transaction references, `pf batch reconcile-filed` and the docs.

Every manifest here is built in the test; every hash, path, name and amount is invented, and no
FilingCabinet installation is used.
"""

import json
from pathlib import Path

import pytest
from test_category import NOW, _setup, run
from test_docs_drift import _section

from personalfinance import balances, charges, db, filing, ledger

ROOT = Path(__file__).resolve().parent.parent
MARKER = "zz-content-marker-zz"
CASES = ("already_recorded", "newly_confirmable", "no_live_path", "not_in_manifest")


def h(n):
    return f"{n:064x}"


def live(path="store/2026/statement.pdf"):
    return {"rel_path": path, "missing_since": None}


def gone(path="old/statement.pdf"):
    return {"rel_path": path, "missing_since": NOW}


def doc(sha, *occurrences, **extra):
    return {"sha256": sha, "superseded_by": None, "occurrences": list(occurrences), **extra}


def manifest(*documents, **extra):
    return {"manifest_version": 1, "generated_at": NOW, "since": None,
            "documents": list(documents), **extra}


@pytest.fixture()
def write(tmp_path):
    """Write a manifest (an object, text or bytes) outside any checkout; returns its path."""
    def write(data, name="export.json"):
        path = tmp_path / name
        if not isinstance(data, bytes):
            data = (data if isinstance(data, str) else json.dumps(data)).encode("utf-8")
        path.write_bytes(data)
        return path
    return write


def add_batch(conn, sha, *, account_id=1, name="statement.pdf", recorded=False):
    bid = conn.execute(
        "INSERT INTO import_batch (source_sha256, format, original_filename, imported_at, "
        "account_id) VALUES (?, 'extraction', ?, ?, ?)", (sha, name, NOW, account_id)).lastrowid
    conn.commit()
    if recorded:
        ledger.record_filed(conn, batch_id=bid, sha256=sha)
    return bid


@pytest.fixture()
def books(conn):
    _setup(conn)
    return conn


def dump(conn):
    return list(conn.iterdump())


def refs(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT entity_type, entity_id, system, ref_kind, ref_value FROM external_ref "
        "ORDER BY entity_type, entity_id, ref_value")]


def ids(result, case):
    return [b["import_batch_id"] for b in result["batches"][case]]


# --- the manifest file --------------------------------------------------------------------

def test_load_a_full_manifest(write):
    loaded = filing.load_manifest(write(manifest(
        doc(h(1), live("a/one.pdf"), gone("b/one.pdf"), live("c/one.pdf")),
        doc(h(2), gone(), superseded_by=h(1).upper()),
        doc(h(3)))))
    assert loaded.version == 1
    assert loaded.generated_at == NOW
    assert loaded.documents == {
        h(1): filing.Document(True, None, ("a/one.pdf", "c/one.pdf")),
        h(2): filing.Document(False, h(1), ()),
        h(3): filing.Document(False, None, ()),
    }


def test_load_ignores_unknown_fields_at_every_level(write):
    occurrence = {**live("a.pdf"), "extra": [1], "mtime": "x"}
    data = manifest(doc(h(1), occurrence, document_id=7, ocr_text="t"), filters={"x": 1})
    assert filing.load_manifest(write(data)).documents == {
        h(1): filing.Document(True, None, ("a.pdf",))}


def test_load_accepts_a_bom_uppercase_hashes_and_no_documents(write):
    text = json.dumps(manifest(doc("AB" * 32, live())))
    path = write(b"\xef\xbb\xbf" + text.encode())
    assert list(filing.load_manifest(path).documents) == ["ab" * 32]
    empty = filing.load_manifest(write(manifest()))
    assert (empty.version, empty.documents) == (1, {})


def test_load_superseded_by_may_be_absent(write):
    entry = doc(h(1), live("a.pdf"))
    del entry["superseded_by"]
    assert filing.load_manifest(write(manifest(entry))).documents[h(1)].superseded_by is None


@pytest.mark.parametrize("rel_path", [None, 7, ["x"]])
def test_live_occurrence_without_a_text_path_is_live_and_adds_no_path(write, rel_path):
    odd = {"rel_path": rel_path, "missing_since": None}
    bare = {"missing_since": None}
    loaded = filing.load_manifest(write(manifest(doc(h(1), odd, bare))))
    assert loaded.documents == {h(1): filing.Document(True, None, ())}


@pytest.mark.parametrize(("value", "shown"), [
    ("2026-01-01\x1b[31m", "2026-01-01 [31m"), (5, None), (None, None), ({"a": 1}, None)])
def test_generated_at_is_sanitised_or_null(write, value, shown):
    data = {**manifest(), "generated_at": value}
    loaded = filing.load_manifest(write(data))
    assert (loaded.version, loaded.generated_at) == (1, shown)


def _without(data, key):
    return {k: v for k, v in data.items() if k != key}


REFUSED = {
    "not-utf8": (b"\xff\xfe" + MARKER.encode(), "not UTF-8"),
    "not-json": (MARKER, "not valid JSON"),
    "truncated": (json.dumps(manifest(note=MARKER))[:-3], "not valid JSON"),
    "too-deep": ("[" * 200_000, "nested too deeply"),
    "huge-integer": ('{"x": ' + "9" * 5000 + "}", "could not be read as JSON"),
    "not-an-object": ([MARKER], "one JSON object"),
    "version-missing": (_without(manifest(note=MARKER), "manifest_version"),
                        "manifest_version is missing"),
    "version-true": (manifest(manifest_version=True), "manifest_version is not an integer"),
    "version-float": (manifest(manifest_version=1.0), "manifest_version is not an integer"),
    "version-text": (manifest(manifest_version=MARKER), "manifest_version is not an integer"),
    "version-text-1": (manifest(manifest_version="1"), "manifest_version is not an integer"),
    "version-null": (manifest(manifest_version=None), "manifest_version is not an integer"),
    "version-0": (manifest(manifest_version=0), "manifest_version is below 1"),
    "version-2": (manifest(manifest_version=2), "too old"),
    "version-before-the-rest": ({"manifest_version": 2, "documents": MARKER}, "too old"),
    "since-set": (manifest(since=MARKER), "without --since"),
    "since-empty": (manifest(since=""), "without --since"),
    "since-missing": (_without(manifest(), "since"), "since is missing"),
    "documents-missing": (_without(manifest(), "documents"), "documents is not a list"),
    "documents-object": (manifest(documents={MARKER: 1}), "documents is not a list"),
    "document-text": (manifest(doc(h(1)), MARKER), r"documents\[1\] is not an object"),
    "sha-missing": (manifest(_without(doc(h(1)), "sha256")), r"documents\[0\].*sha256"),
    "sha-malformed": (manifest(doc(h(1)), doc(h(2)), doc(h(3)), doc(MARKER)),
                      r"documents\[3\].*sha256"),
    "sha-twice": (manifest(doc("ab" * 32), doc("AB" * 32)), r"documents\[1\].*repeats"),
    "occurrences-missing": (manifest(_without(doc(h(1)), "occurrences")),
                            r"documents\[0\].*occurrences"),
    "occurrences-text": (manifest({**doc(h(1)), "occurrences": MARKER}),
                         r"documents\[0\].*occurrences"),
    "occurrence-text": (manifest(doc(h(1), MARKER)), r"documents\[0\].*occurrences"),
    "missing-since-missing": (manifest(doc(h(1), {"rel_path": MARKER})),
                              r"documents\[0\].*missing_since"),
    "missing-since-false": (manifest(doc(h(1), {"rel_path": MARKER, "missing_since": False})),
                            r"documents\[0\].*missing_since"),
    "superseded-malformed": (manifest(doc(h(1), live(), superseded_by=MARKER)),
                             r"documents\[0\].*superseded_by"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_refused_manifest_names_the_file_echoes_nothing_and_writes_nothing(books, write, case):
    data, match = REFUSED[case]
    path = write(data)
    with pytest.raises(ValueError, match=match) as exc:
        filing.load_manifest(path)
    message = str(exc.value)
    assert "export.json" in message and "\n" not in message
    assert MARKER not in message

    add_batch(books, h(1))
    before = dump(books)
    with pytest.raises(ValueError, match=match):
        filing.reconcile(books, path, apply=True, plan="0" * 16)
    assert dump(books) == before and not books.in_transaction


def test_missing_file_directory_and_oversize_are_refused(books, write, tmp_path, monkeypatch):
    path = write(manifest(note=MARKER))
    monkeypatch.setattr(filing, "MANIFEST_MAX_BYTES", 40)
    before = dump(books)
    for bad, match in ((tmp_path / "absent.json", "not found"),
                       (tmp_path, "not a regular file"),
                       (path, "without --include-text"),
                       ("bad\0name", "cannot read")):
        with pytest.raises(ValueError, match=match) as exc:
            filing.reconcile(books, bad, apply=True, plan="0" * 16)
        assert MARKER not in str(exc.value)
    assert dump(books) == before


# --- classification -----------------------------------------------------------------------

@pytest.fixture()
def six(books, write):
    """One batch per cell of the classification table: (conn, manifest path, ids by cell)."""
    cells = {}
    for n, state in enumerate(("live", "gone", "absent")):
        for recorded in (False, True):
            sha = h(10 + 2 * n + recorded)
            cells[state, recorded] = add_batch(books, sha, recorded=recorded,
                                               name=f"{state}-{recorded}.pdf")
    path = write(manifest(doc(h(10), live("a/ten.pdf")), doc(h(11), live()),
                          doc(h(12), gone()), doc(h(13), gone(), superseded_by=h(99))))
    return books, path, cells


def test_each_batch_gets_exactly_one_case(six):
    conn, path, cells = six
    result = filing.reconcile(conn, path)
    assert {case: ids(result, case) for case in CASES} == {
        "already_recorded": [cells["live", True]],
        "newly_confirmable": [cells["live", False]],
        "no_live_path": [cells["gone", False], cells["gone", True]],
        "not_in_manifest": [cells["absent", False], cells["absent", True]],
    }
    batches = result["batches"]
    assert batches["total"] == 6 == sum(len(batches[case]) for case in CASES)
    assert [b["recorded"] for case in CASES for b in batches[case]] == [
        True, False, False, True, False, True]
    assert result["missing_recorded"] == 2
    assert result["documents"] == 4
    assert result["manifest_version"] == 1
    assert result["generated_at"] == NOW
    assert result["applied"] is False
    assert batches["newly_confirmable"] == [{
        "import_batch_id": cells["live", False], "account": "Checking", "format": "extraction",
        "original_filename": "live-False.pdf", "imported_at": NOW, "source_sha256": h(10),
        "superseded_by": None, "live_paths": ["a/ten.pdf"], "live_path_count": 1,
        "recorded": False}]
    assert batches["no_live_path"][1]["superseded_by"] == h(99)


def test_liveness_needs_one_live_occurrence(books, write):
    mixed = add_batch(books, h(1))
    merged = add_batch(books, h(2))
    merged_live = add_batch(books, h(3))
    no_occurrence = add_batch(books, h(4))
    result = filing.reconcile(books, write(manifest(
        doc(h(1), gone(), live()), doc(h(2), gone(), gone("x"), superseded_by=h(9)),
        doc(h(3), live(), superseded_by=h(9)), doc(h(4)))))
    assert ids(result, "newly_confirmable") == [mixed, merged_live]
    assert ids(result, "no_live_path") == [merged, no_occurrence]
    assert [b["superseded_by"] for b in result["batches"]["no_live_path"]] == [h(9), None]


def test_live_paths_are_capped_sanitised_and_counted(books, write):
    add_batch(books, h(1))
    add_batch(books, h(2))
    result = filing.reconcile(books, write(manifest(
        doc(h(1), live("a\x1b[31m.pdf"), *(live(f"{n}.pdf") for n in range(4))),
        doc(h(2), {"missing_since": None}))))
    first, second = result["batches"]["newly_confirmable"]
    assert first["live_paths"] == ["a [31m.pdf", "0.pdf", "1.pdf"]
    assert first["live_path_count"] == 5
    assert (second["live_paths"], second["live_path_count"]) == ([], 0)


def test_dry_run_writes_nothing_on_a_read_only_connection(six, db_path):
    conn, path, _ = six
    before = dump(conn)
    ro = db.connect_readonly(db_path)
    try:
        result = filing.reconcile(ro, path)
        assert len(result["batches"]["newly_confirmable"]) == 1
        assert not ro.in_transaction
    finally:
        ro.close()
    assert dump(conn) == before


# --- plan id and apply --------------------------------------------------------------------

def test_plan_id_names_the_batches_to_record(six, write):
    conn, path, cells = six
    plan = filing.reconcile(conn, path)["plan"]
    assert len(plan) == 16 and set(plan) <= set("0123456789abcdef")
    assert filing.reconcile(conn, path)["plan"] == plan
    data = json.loads(path.read_text(encoding="utf-8"))
    data["documents"].append(doc(h(500), live()))
    other = write(data, "later.json")
    assert filing.reconcile(conn, other)["plan"] == plan
    assert ids(filing.reconcile(conn, other, apply=True, plan=plan), "newly_confirmable") == [
        cells["live", False]]
    assert filing.reconcile(conn, path)["plan"] not in ("", plan)


@pytest.mark.parametrize("plan", [None, "", "0" * 16, 7])
def test_apply_needs_the_matching_plan_id(six, plan):
    conn, path, _ = six
    before = dump(conn)
    with pytest.raises(ValueError, match="plan") as exc:
        filing.reconcile(conn, path, apply=True, plan=plan)
    assert "nothing recorded" in str(exc.value)
    assert dump(conn) == before and not conn.in_transaction


def test_apply_without_a_plan_is_refused_before_any_read(books, tmp_path):
    with pytest.raises(ValueError, match="plan"):
        filing.reconcile(books, tmp_path / "absent.json", apply=True)


def test_a_plan_from_before_the_batches_changed_is_refused(books, write):
    first = add_batch(books, h(1))
    path = write(manifest(doc(h(1), live()), doc(h(2), live())))
    plan = filing.reconcile(books, path)["plan"]
    second = add_batch(books, h(2))
    before = dump(books)
    with pytest.raises(ValueError, match="changed since the dry run"):
        filing.reconcile(books, path, apply=True, plan=plan)
    assert dump(books) == before

    plan = filing.reconcile(books, path)["plan"]
    ledger.record_filed(books, batch_id=first, sha256=h(1))
    before = dump(books)
    with pytest.raises(ValueError, match="changed since the dry run"):
        filing.reconcile(books, path, apply=True, plan=plan)
    assert dump(books) == before
    assert ids(filing.reconcile(books, path), "newly_confirmable") == [second]


def test_apply_records_what_record_filed_would_and_a_second_run_nothing(six):
    conn, path, cells = six
    bid = cells["live", False]
    before = refs(conn)
    ledger.record_filed(conn, batch_id=bid, sha256=h(10))
    expected = refs(conn)
    ledger.detach_filed(conn, batch_id=bid, sha256=h(10))
    assert refs(conn) == before

    plan = filing.reconcile(conn, path)["plan"]
    result = filing.reconcile(conn, path, apply=True, plan=plan)
    assert result["applied"] is True and result["plan"] == plan
    assert [(b["import_batch_id"], b["recorded"])
            for b in result["batches"]["newly_confirmable"]] == [(bid, True)]
    assert result["missing_recorded"] == 2
    assert refs(conn) == expected
    assert not conn.in_transaction

    after = dump(conn)
    again = filing.reconcile(conn, path)
    assert ids(again, "newly_confirmable") == []
    filing.reconcile(conn, path, apply=True, plan=again["plan"])
    assert dump(conn) == after


def test_batches_sharing_a_hash_are_each_counted_and_only_the_other_is_recorded(books, write):
    done = add_batch(books, h(1), account_id=1, recorded=True)
    other = add_batch(books, h(1), account_id=2)
    path = write(manifest(doc(h(1), live())))
    result = filing.reconcile(books, path)
    assert (ids(result, "already_recorded"), ids(result, "newly_confirmable")) == (
        [done], [other])
    filing.reconcile(books, path, apply=True, plan=result["plan"])
    assert [(r[1], r[4]) for r in refs(books)] == [(done, h(1)), (other, h(1))]


def test_a_failed_insert_records_none(books, write):
    add_batch(books, h(1))
    second = add_batch(books, h(2))
    path = write(manifest(doc(h(1), live()), doc(h(2), live())))
    plan = filing.reconcile(books, path)["plan"]
    books.execute(f"CREATE TEMP TRIGGER boom BEFORE INSERT ON main.external_ref "
                  f"WHEN NEW.entity_id = {second} BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(Exception, match="boom"):
        filing.reconcile(books, path, apply=True, plan=plan)
    assert refs(books) == [] and not books.in_transaction


# --- balance and transaction references ---------------------------------------------------

@pytest.fixture()
def documented(books, write):
    """Balance and transaction references that are live, without a live path, and absent."""
    for day, n in ((1, 1), (2, 2), (3, 3)):
        balances.add_snapshot(books, account="Checking", as_of=f"2026-01-0{day}",
                              amount="123.45", sha256=h(n))
        ledger.record_txn_document(books, txn_id=day, sha256=h(n), note="till slip")
    ledger.record_txn_order(books, txn_id=1, source="example-shop", order="EX-1")
    return books, write(manifest(doc(h(1), live()), doc(h(2), gone(), superseded_by=h(9))))


def test_balance_and_transaction_references_are_presence_checked_only(documented):
    conn, path = documented
    before = refs(conn)
    result = filing.reconcile(conn, path)
    snapshots = [r[0] for r in conn.execute(
        "SELECT balance_snapshot_id FROM balance_snapshot ORDER BY as_of")]
    assert result["balances"] == {
        "checked": 3,
        "no_live_path": [{"balance_snapshot_id": snapshots[1], "account": "Checking",
                          "as_of": "2026-01-02", "source": "manual", "sha256": h(2),
                          "superseded_by": h(9)}],
        "not_in_manifest": [{"balance_snapshot_id": snapshots[2], "account": "Checking",
                             "as_of": "2026-01-03", "source": "manual", "sha256": h(3),
                             "superseded_by": None}]}
    assert result["transactions"] == {
        "checked": 3,
        "no_live_path": [{"txn_id": 2, "account": "Checking", "posted_on": "2026-01-06",
                          "sha256": h(2), "superseded_by": h(9)}],
        "not_in_manifest": [{"txn_id": 3, "account": "Checking", "posted_on": "2026-01-07",
                             "sha256": h(3), "superseded_by": None}]}
    assert result["missing_recorded"] == 4
    filing.reconcile(conn, path, apply=True, plan=result["plan"])
    assert refs(conn) == before


@pytest.fixture()
def charged(books, write):
    """Three charges, each with a receipt: live, without a live path (no account), and absent
    (matched, so the transaction holds a copy)."""
    for n, account in ((1, "Checking"), (2, None), (3, "Checking")):
        charges.record_charge(books, charged_on=f"2026-01-0{n}", amount="-12.00",
                              description="Example Store", account=account,
                              currency=None if account else "USD")
        charges.record_charge_document(books, charge_id=n, sha256=h(n))
    txn_id = books.execute(
        "INSERT INTO txn (account_id, posted_on, amount_minor, currency, dedup_key, created_at) "
        "VALUES ((SELECT account_id FROM account WHERE name = 'Checking'), '2026-01-04', -1200, "
        "'USD', 'charged', ?)", (NOW,)).lastrowid
    books.commit()
    charges.match_charge(books, charge_id=3, txn_id=txn_id)
    return books, write(manifest(doc(h(1), live()), doc(h(2), gone(), superseded_by=h(9)))), txn_id


def test_charge_receipts_are_presence_checked_recorded_or_matched(charged):
    conn, path, txn_id = charged
    before = refs(conn)
    result = filing.reconcile(conn, path)
    assert result.get("charges") == {
        "checked": 3,
        "no_live_path": [{"charge_id": 2, "account": None, "charged_on": "2026-01-02",
                          "txn_id": None, "sha256": h(2), "superseded_by": h(9)}],
        "not_in_manifest": [{"charge_id": 3, "account": "Checking", "charged_on": "2026-01-03",
                             "txn_id": txn_id, "sha256": h(3), "superseded_by": None}]}
    # The matched charge's copy and the transaction's are two references.
    assert [r["txn_id"] for r in result["transactions"]["not_in_manifest"]] == [txn_id]
    assert result["missing_recorded"] == 3
    filing.reconcile(conn, path, apply=True, plan=result["plan"])
    assert refs(conn) == before


def test_cli_shows_charge_receipts_only_when_there_are_some(charged, capsys, db_path):
    conn, path, txn_id = charged
    argv = ("--db", db_path, "batch", "reconcile-filed", "--manifest", path)
    lines = run(capsys, *argv)[1].splitlines()
    assert "charge references checked 3, no live path 1, not in manifest 1" in lines
    assert f"  charge 2  2026-01-02  no account  {h(2)}  no live path  merged into {h(9)}" in lines
    assert (f"  charge 3  2026-01-03  matched to txn {txn_id}  Checking  {h(3)}  not in manifest"
            in lines)


def test_no_charge_receipt_leaves_the_output_unchanged(books, write, capsys, db_path):
    charges.record_charge(books, charged_on="2026-01-01", amount="-12.00",
                          description="Example Store", account="Checking")
    charges.record_charge_order(books, charge_id=1, source="example-shop", order="EX-1")
    path = write(manifest())
    assert "charges" not in filing.reconcile(books, path)
    out = run(capsys, "--db", db_path, "batch", "reconcile-filed", "--manifest", path)[1]
    assert "transaction references checked 0" in out and "charge references" not in out


# --- pf batch reconcile-filed -------------------------------------------------------------

@pytest.fixture()
def pf(capsys, six, db_path):
    conn, path, cells = six
    ledger.record_txn_document(conn, txn_id=2, sha256=h(77))

    def call(*argv):
        return run(capsys, "--db", db_path, "batch", "reconcile-filed", *argv)
    call.conn, call.path, call.cells = conn, path, cells
    return call


def test_cli_dry_run_then_apply(pf):
    before = dump(pf.conn)
    rc, out, err = pf("--manifest", pf.path)
    assert (rc, err) == (0, "")
    plan = filing.reconcile(pf.conn, pf.path)["plan"]
    lines = out.splitlines()
    assert lines[0] == f"dry run - nothing recorded (run again with --apply --plan {plan})"
    assert f"what FilingCabinet's index held at {NOW}" in out
    assert "not a check of the file" in out
    c = pf.cells
    assert "would record 1" in lines
    assert f"already recorded 1: #{c['live', True]}" in lines
    assert "    a/ten.pdf" in lines

    def line(batch):
        return next(ln for ln in lines if f"#{batch}  " in ln)
    assert line(c["live", False]).split("  ")[-2:] == ["live-False.pdf", "Checking"]
    assert line(c["gone", False]).endswith("no reference")
    assert line(c["gone", True]).endswith(f"reference recorded  merged into {h(99)}")
    assert line(c["absent", False]).endswith("no reference")
    assert line(c["absent", True]).endswith("reference recorded")
    assert any("txn 2" in ln and h(77) in ln for ln in lines)
    assert dump(pf.conn) == before

    rc, out, err = pf("--manifest", pf.path, "--apply", "--plan", plan)
    assert (rc, err) == (0, "")
    assert out.splitlines()[0] == "reconcile applied"
    assert "recorded 1" in out.splitlines()
    assert ("import_batch", c["live", False], "filingcabinet", "sha256", h(10)) in refs(pf.conn)


def test_cli_json_matches_the_engine(pf):
    rc, out, _ = pf("--manifest", pf.path, "--json")
    assert rc == 0
    result = json.loads(out)
    assert result == filing.reconcile(pf.conn, pf.path)
    rc, out, _ = pf("--manifest", pf.path, "--apply", "--plan", result["plan"], "--json")
    applied = json.loads(out)
    assert (rc, applied["applied"], applied["missing_recorded"]) == (0, True, 3)


def test_cli_text_is_sanitised_and_paths_past_the_cap_are_counted(pf, write):
    bid = add_batch(pf.conn, h(50), name="odd\x1b[31m.pdf")
    path = write(manifest(doc(h(50), *(live(f"p{n}\x1b.pdf") for n in range(5)))))
    rc, out, _ = pf("--manifest", path)
    assert rc == 0 and "\x1b" not in out
    assert f"#{bid}  odd [31m.pdf  Checking" in out
    assert "+2 more" in out and "p3" not in out


def test_cli_refusals_exit_1_with_one_error_line(pf, write):
    before = dump(pf.conn)
    for argv in (("--manifest", write(manifest(manifest_version=2), "new.json")),
                 ("--manifest", pf.path, "--apply", "--plan", "0" * 16)):
        rc, out, err = pf(*argv)
        assert (rc, out) == (1, "")
        assert err.startswith("error: ") and err.count("\n") == 1
    assert dump(pf.conn) == before


@pytest.mark.parametrize(("argv", "message"), [
    ((), "--manifest"),
    (("--manifest", "x.json", "--apply"), "--apply needs --plan"),
    (("--manifest", "x.json", "--plan", "0" * 16), "--plan needs --apply"),
])
def test_cli_usage_errors(pf, capsys, argv, message):
    before = dump(pf.conn)
    with pytest.raises(SystemExit) as exc:
        pf(*argv)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert dump(pf.conn) == before


# --- docs ---------------------------------------------------------------------------------

def test_docs_name_the_command_and_its_limit():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    filing_section = " ".join(_section(agents, "## Filing imported statement files").split())
    assert "`pf batch reconcile-filed" in filing_section
    assert "does not replace step 3" in filing_section
    assert "never licenses removing an inbox file" in filing_section
    integrations = " ".join((ROOT / "docs" / "Architecture_Integrations.md")
                            .read_text(encoding="utf-8").split())
    assert "`pf batch reconcile-filed" in integrations
    assert "never licenses removing an inbox file" in integrations

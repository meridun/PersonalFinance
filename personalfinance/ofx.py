"""OFX / QFX statement parser: bytes in, a small immutable model out. No database.

Statement files are untrusted input, so the parser is deliberately small and strict:

* **One tolerant tokenizer for both dialects.** OFX 1.x is SGML (a ``KEY:VALUE`` header block,
  then tags where leaf elements usually have no closing tag); OFX 2.x is XML (``<?xml ...?>``
  and ``<?OFX ...?>`` processing instructions, every element closed). Both are split into
  tags and text by one regex-driven scanner; no ``xml`` module, no DTDs, no entity expansion.
  Only ``&amp; &lt; &gt; &quot; &apos;`` and numeric character references are unescaped; any
  other ``&`` is kept literally. CDATA sections are taken as literal text. ``<!DOCTYPE>`` and
  other declarations are refused.
* **Leaf or aggregate.** An open tag followed by text is a leaf (its closing tag, if any, is
  optional). An open tag followed by another tag is an aggregate when its name is ever closed
  in the file, otherwise an empty leaf. Unbalanced or unterminated structure is an error, so a
  truncated download is refused rather than half-read.
* **Bounded.** Input over :data:`MAX_FILE_BYTES`, more than :data:`MAX_TRANSACTIONS`
  transactions (``STMTTRN`` elements plus investment entries) or :data:`MAX_ELEMENTS` elements
  in all, or nesting deeper than :data:`MAX_DEPTH` is refused while scanning.
* **Decoding.** Bytes that are valid UTF-8 and contain any non-ASCII byte are UTF-8, whatever
  the header says (a multi-byte UTF-8 sequence is not plausible cp1252 text, and institutions
  often mislabel). Otherwise the header's charset (1.x ``CHARSET``/``ENCODING``, 2.x XML
  ``encoding``) is tried when it names a known encoding, then UTF-8, then cp1252, all strict:
  bytes none of them can decode refuse the file (no replacement decoding).
* **Scope.** Bank (``BANKMSGSRSV1``/``STMTRS``), credit-card (``CREDITCARDMSGSRSV1``/
  ``CCSTMTRS``) and, at cash level, investment (``INVSTMTMSGSRSV1``/``INVSTMTRS``) statements.
  Each ``INVTRANLIST`` entry is one :class:`Transaction` with its cash ``TOTAL`` and its kind
  (:data:`INVESTMENT_TYPES`); an entry with no cash total (:data:`UNSUPPORTED_INVESTMENT_TYPES`)
  or of an unknown kind refuses the file. The ``SECLIST`` is read only to name securities and
  to tell which are money-market funds (OFX asset class ``MONEYMRKT``); each ``INVPOSLIST``
  position keeps its ``MKTVAL`` and ``UNITPRICE`` text and that flag, and ``INVBAL``
  ``AVAILCASH`` is kept as text.
* **One of each.** An element the model reads singly (``TRNAMT``, ``TOTAL``, ``CURDEF``, the
  account block, ``BANKTRANLIST``, ``INVTRANLIST``, ...) that occurs more than once in its
  parent is an error, as is a ``STMTTRN`` outside a statement's ``BANKTRANLIST`` (or an
  investment statement's ``INVBANKTRAN``) and an ``INVTRAN`` outside an ``INVTRANLIST`` entry:
  the parser never guesses which to use.
* **Safe text.** Control, format (bidi, zero-width), surrogate, private-use and unassigned
  characters in text become spaces (:func:`sanitize_text`); other scripts are kept. U+FFFD
  (the replacement character, which a lossy export can carry as bytes or as ``&#xFFFD;``) in
  a name, memo, security name, ticker or income type becomes a space too, a run of them one
  space, since the original character cannot be recovered (:func:`_text`); identifiers
  (``FITID``, ``UNIQUEID``, ...) are kept as written, so a dedup key never changes.
* **No account numbers in messages.** Errors and reprs never contain ``ACCTID``/``BANKID``
  (or ``BROKERID``);
  :func:`mask_account` shows at most the last four characters.

Amounts are kept as the file's text (``amount_text``); converting them exactly is
:mod:`personalfinance.money`'s job. Dates are the calendar date as written (the first eight
digits of an OFX datetime), validated, with no timezone conversion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date

from .text import sanitize_text

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TRANSACTIONS = 50_000
MAX_DEPTH = 32
MAX_ELEMENTS = 1_000_000  # open tags; bounds memory for hostile input of tiny elements
MAX_FITID_LENGTH = 255

# Header charset names (upper-cased) mapped to Python codecs. Anything else is ignored and
# the UTF-8 / cp1252 fallbacks apply. ISO-8859-1 maps to cp1252, its superset in practice.
_CHARSETS = {
    "UTF-8": "utf-8", "UTF8": "utf-8",
    "1252": "cp1252", "CP1252": "cp1252", "WINDOWS-1252": "cp1252",
    "ISO-8859-1": "cp1252", "ISO8859-1": "cp1252", "LATIN-1": "cp1252", "LATIN1": "cp1252",
    "8859-1": "cp1252", "USASCII": "ascii", "US-ASCII": "ascii", "ASCII": "ascii",
}

_TOKEN_RE = re.compile(
    r"<!--.*?-->"                       # comment
    r"|<!\[CDATA\[(?P<cdata>.*?)\]\]>"  # CDATA: literal text
    r"|<\?(?P<pi>.*?)\?>"               # processing instruction (<?xml ...?>, <?OFX ...?>)
    r"|<!(?P<decl>[^<>]*)>"             # <!DOCTYPE ...> and friends: refused
    r"|<(?P<close>/)?(?P<tag>[^<>]*)>"  # open / close / self-closing tag
    r"|(?P<text>[^<]+)",                # text
    re.S,
)
_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9._]*")
_ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|apos|#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6});")
_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_SGML_HEADER_RE = re.compile(r"([A-Z]+)\s*:\s*([^\s<]*)")
_XML_ENCODING_RE = re.compile(r"""encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_DATE_RE = re.compile(r"([0-9]{8})(?:[0-9]{4,6}(?:\.[0-9]{1,6})?)?\s*(?:\[[^\[\]]*\])?")
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
# UNITS / UNITPRICE: the plain decimal shape of money.parse_amount (optional sign, digits, at
# most one '.' or ',' separator), kept as text and never converted.
_DECIMAL_TEXT_RE = re.compile(r"[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)")
_MAX_DECIMAL_TEXT = 40


def is_decimal_text(value: str) -> bool:
    """True when ``value`` has the ``UNITS`` / ``UNITPRICE`` decimal-text shape: at most
    ``_MAX_DECIMAL_TEXT`` characters, optional sign, digits, at most one '.' or ','."""
    return len(value) <= _MAX_DECIMAL_TEXT and _DECIMAL_TEXT_RE.fullmatch(value) is not None
# A run of U+FFFD (the replacement character a lossy export leaves where a character was lost).
_REPLACEMENT_RE = re.compile("\ufffd+")

# Investment-statement entries (INVTRANLIST children) with a cash total: element name ->
# (action, internal, total_parent). total_parent is the sub-aggregate holding INVTRAN, SECID,
# UNITS, UNITPRICE and TOTAL (None: the entry itself). INVBANKTRAN carries a bank STMTTRN.
INVESTMENT_TYPES = {
    **{f"BUY{s}": ("buy", True, "INVBUY") for s in ("DEBT", "MF", "OPT", "OTHER", "STOCK")},
    **{f"SELL{s}": ("sell", True, "INVSELL") for s in ("DEBT", "MF", "OPT", "OTHER", "STOCK")},
    "REINVEST": ("reinvest", True, None),
    "INCOME": ("income", False, None),
    "RETOFCAP": ("income", False, None),
    "INVEXPENSE": ("expense", False, None),
    "MARGININTEREST": ("expense", False, None),
    "INVBANKTRAN": ("cash", False, None),
}
# Entries with no cash total (share movements, splits, journal entries): refused, never guessed.
UNSUPPORTED_INVESTMENT_TYPES = ("TRANSFER", "SPLIT", "JRNLSEC", "JRNLFUND", "CLOSUREOPT")
# Entries counted against MAX_TRANSACTIONS while scanning (INVBANKTRAN's STMTTRN counts itself).
_COUNTED_ENTRIES = frozenset(INVESTMENT_TYPES) - {"INVBANKTRAN"}


class OfxError(ValueError):
    """A file that is not a usable OFX statement; reported to the user as one line."""


def mask_account(acct_id: str | None) -> str:
    """``****`` plus at most the last four characters (none when the id is that short)."""
    acct_id = acct_id or ""
    return "****" + (acct_id[-4:] if len(acct_id) > 4 else "")


@dataclass(frozen=True)
class Transaction:
    """One ``STMTTRN``, or one ``INVTRANLIST`` entry. ``ordinal`` is its 1-based position in
    the statement.

    For an investment entry ``amount_text`` is its cash ``TOTAL`` (or the ``TRNAMT`` of an
    ``INVBANKTRAN``), ``action`` is its kind (:data:`INVESTMENT_TYPES`), ``internal`` says
    whether it only moves money between cash and holdings inside the account, ``ofx_type`` is
    the entry's element name and ``income_type`` its ``INCOMETYPE``. ``units_text`` and
    ``unit_price_text`` are sanitised decimal text, never converted. ``name`` is the security's
    name, ``memo`` the ``INVTRAN`` ``MEMO`` and ``security_key`` the ``SECID`` as
    ``(UNIQUEIDTYPE, UNIQUEID)`` (None without one). All None/False for bank and card
    statements.
    """

    ordinal: int
    trntype: str | None
    posted_on: str
    amount_text: str
    fitid: str
    name: str | None
    memo: str | None
    action: str | None = None
    internal: bool = False
    units_text: str | None = None
    unit_price_text: str | None = None
    ofx_type: str | None = None
    income_type: str | None = None
    security_key: tuple[str, str] | None = None


@dataclass(frozen=True)
class Position:
    """One ``INVPOSLIST`` position. ``ordinal`` is its 1-based place in the list, ``ofx_type``
    its element name (``POSMF``, ``POSSTOCK``, ...), ``market_value_text`` its ``MKTVAL`` text
    (``""`` when it states none) and ``unit_price_text`` its ``UNITPRICE`` as sanitised decimal
    text, or None when absent or not a plain decimal (read leniently: never a refusal).
    ``money_market`` says whether its ``SECID`` names a ``SECLIST`` security whose OFX asset
    class is ``MONEYMRKT`` (:func:`_money_market_securities`)."""

    ordinal: int
    ofx_type: str
    market_value_text: str
    unit_price_text: str | None
    money_market: bool


@dataclass(frozen=True)
class Statement:
    """One bank, credit-card or investment statement. Account identifiers are kept out of
    ``repr``.

    For ``kind == 'investment'``, ``bank_id`` holds ``BROKERID``, ``as_of`` is ``DTASOF``,
    ``cash_balance_text`` the ``INVBAL`` ``AVAILCASH`` and ``positions`` each ``INVPOSLIST``
    :class:`Position`; ``position_values`` is their ``MKTVAL`` text (``""`` for a position
    that states none).
    """

    kind: str  # 'bank' | 'credit_card' | 'investment'
    currency: str
    bank_id: str | None = field(repr=False)
    acct_id: str = field(repr=False)
    start: str | None
    end: str | None
    ledger_balance_text: str | None
    ledger_as_of: str | None
    transactions: tuple[Transaction, ...]
    as_of: str | None = None
    cash_balance_text: str | None = None
    positions: tuple[Position, ...] = ()

    @property
    def position_values(self) -> tuple[str, ...]:
        return tuple(p.market_value_text for p in self.positions)

    @property
    def account_tail(self) -> str:
        return mask_account(self.acct_id)


@dataclass(frozen=True)
class OfxDocument:
    version: int  # 1 (SGML) or 2 (XML)
    statements: tuple[Statement, ...]


# --- decoding ---------------------------------------------------------------------------

def _decode(data: bytes, declared: str | None) -> str:
    if not data.isascii():
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass  # not UTF-8: a single-byte charset
    candidates = []
    if declared and declared.upper() in _CHARSETS:
        candidates.append(_CHARSETS[declared.upper()])
    for fallback in ("utf-8", "cp1252"):
        if fallback not in candidates:
            candidates.append(fallback)
    for codec in candidates:
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            continue
    raise OfxError("cannot decode the file as UTF-8 or Windows-1252 text")


def _split_header(data: bytes) -> tuple[int, str]:
    """(version, body text): the dialect is sniffed from the first bytes."""
    if len(data) > MAX_FILE_BYTES:
        raise OfxError(f"file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    # Headers are ASCII; latin-1 maps bytes 1:1, so offsets match the raw data.
    head = data[:4096].decode("latin-1")
    lead = head.lstrip()
    if lead.startswith("<?xml") or lead.startswith("<?OFX") or lead.upper().startswith("<OFX>"):
        end = head.find("?>")
        match = _XML_ENCODING_RE.search(head[:end]) if lead.startswith("<?xml") and end != -1 \
            else None
        return 2, _decode(data, match.group(1) if match else None)
    first_tag = head.find("<")
    header = head[:first_tag] if first_tag != -1 else head
    fields = dict(_SGML_HEADER_RE.findall(header.upper()))
    if "OFXHEADER" not in fields or first_tag == -1:
        raise OfxError("not an OFX file (no OFX header found)")
    if _SGML_HEADER_RE.sub("", header.upper()).strip():
        raise OfxError("unexpected content in the OFX header (only KEY:VALUE lines allowed)")
    declared = None
    if fields.get("ENCODING") in ("UTF-8", "UTF8"):
        declared = "UTF-8"
    elif fields.get("CHARSET") not in (None, "NONE"):
        declared = fields["CHARSET"]
    text = _decode(data, declared)
    return 1, text[text.find("<"):]


# --- tokenizer and tree ---------------------------------------------------------------------

class _Node:
    __slots__ = ("name", "value", "children")

    def __init__(self, name: str):
        self.name = name
        self.value: str | None = None  # set for leaves
        self.children: list[_Node] = []

    def child(self, name: str, where: str) -> _Node | None:
        """The only child called ``name``, or None; more than one is an error (no guessing)."""
        found = None
        for node in self.children:
            if node.name == name:
                if found is not None:
                    raise OfxError(f"{where}: <{name}> occurs more than once in <{self.name}>")
                found = node
        return found

    def leaf(self, name: str, where: str) -> str | None:
        node = self.child(name, where)
        if node is None:
            return None
        return node.value if node.value is not None else ""

    def descendants(self, name: str) -> list[_Node]:
        found, stack = [], list(reversed(self.children))
        while stack:
            node = stack.pop()
            if node.name == name:
                found.append(node)
            stack.extend(reversed(node.children))
        return found


def _unescape(text: str) -> str:
    def repl(match: re.Match) -> str:
        ref = match.group(1)
        if ref in _ENTITIES:
            return _ENTITIES[ref]
        code = int(ref[2:], 16) if ref[1] in "xX" else int(ref[1:])
        if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
            return chr(code)
        return match.group(0)

    return _ENTITY_RE.sub(repl, text)


def _tokens(text: str):
    """Yield ('open'|'close'|'text', value) tokens; raises OfxError on anything malformed."""
    pos, size, elements = 0, len(text), 0
    while pos < size:
        match = _TOKEN_RE.match(text, pos)
        if match is None:
            raise OfxError(f"malformed markup at character {pos} (unterminated tag or comment)")
        pos = match.end()
        if match.group("text") is not None:
            yield "text", _unescape(match.group("text"))
        elif match.group("cdata") is not None:
            yield "text", match.group("cdata")
        elif match.group("decl") is not None:
            raise OfxError("DOCTYPE and other markup declarations are not allowed in OFX input")
        elif match.group("pi") is not None:
            continue
        elif match.group(0).startswith("<!--"):
            continue
        else:
            raw = match.group("tag").strip()
            self_closing = raw.endswith("/") and not match.group("close")
            name = raw[:-1].strip() if self_closing else raw
            if not _NAME_RE.fullmatch(name):
                raise OfxError(f"malformed tag at character {match.start()}")
            name = name.upper()
            if match.group("close"):
                yield "close", name
            else:
                elements += 1
                if elements > MAX_ELEMENTS:
                    raise OfxError(f"more than {MAX_ELEMENTS} elements in one file")
                yield "open", name
                if self_closing:
                    yield "close", name


def _build_tree(text: str) -> _Node:
    tokens = list(_tokens(text))
    closed_names = {value for kind, value in tokens if kind == "close"}
    if ("open", "OFX") in tokens and "OFX" not in closed_names:
        raise OfxError("file ends before </OFX> (truncated?)")
    root = _Node("#root")
    stack = [root]
    last_leaf: _Node | None = None  # a leaf whose optional closing tag may follow
    transactions = 0
    i, n = 0, len(tokens)
    while i < n:
        kind, value = tokens[i]
        i += 1
        if kind == "text":
            if value.strip():
                where = "outside <OFX>" if len(stack) == 1 else f"inside <{stack[-1].name}>"
                raise OfxError(f"unexpected text {where}")
            continue
        if kind == "open":
            if value == "STMTTRN" or value in _COUNTED_ENTRIES:
                transactions += 1
                if transactions > MAX_TRANSACTIONS:
                    raise OfxError(f"more than {MAX_TRANSACTIONS} transactions in one file")
            node = _Node(value)
            stack[-1].children.append(node)
            # Gather the text (possibly several pieces: text + CDATA) right after the tag.
            pieces = []
            while i < n and tokens[i][0] == "text":
                pieces.append(tokens[i][1])
                i += 1
            content = "".join(pieces).strip()
            if content or value not in closed_names:
                node.value = content
                last_leaf = node
            else:
                if len(stack) > MAX_DEPTH:
                    raise OfxError(f"elements nested deeper than {MAX_DEPTH} levels")
                stack.append(node)
                last_leaf = None
            continue
        # close tag
        if last_leaf is not None and last_leaf.name == value:
            last_leaf = None
            continue
        last_leaf = None
        names = [node.name for node in stack]
        if value not in names[1:]:
            raise OfxError(f"closing tag </{value}> does not match any open element")
        while True:
            node = stack.pop()
            if node.name == value:
                if not node.children:
                    node.value = ""  # e.g. XML <MEMO></MEMO>: an empty leaf
                break
            # an SGML aggregate left unclosed inside this one: close it implicitly
    if len(stack) != 1:
        raise OfxError(f"file ends inside <{stack[-1].name}> (truncated?)")
    return root


# --- model ----------------------------------------------------------------------------------

def _clean(value: str | None) -> str | None:
    """Sanitised, trimmed text; None when blank."""
    if value is None:
        return None
    cleaned = sanitize_text(value).strip()
    return cleaned or None


def _text(value: str | None) -> str | None:
    """Display text (a name, memo, security name, ticker or income type): :func:`_clean`, and
    each run of U+FFFD becomes one space, since the lost character cannot be recovered; None
    when nothing else is left. Identifiers keep :func:`_clean`, so a dedup key never changes."""
    cleaned = _clean(value)
    if cleaned is None:
        return None
    return _REPLACEMENT_RE.sub(" ", cleaned).strip() or None


def parse_date(value: str | None, what: str) -> str:
    """The calendar date (``YYYY-MM-DD``) of an OFX datetime as written; no TZ conversion."""
    raw = (value or "").strip()
    match = _DATE_RE.fullmatch(raw)
    if match is None:
        raise OfxError(f"{what} {raw[:40]!r} is not an OFX date (YYYYMMDD[HHMMSS[.XXX]][TZ])")
    digits = match.group(1)
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8])).isoformat()
    except ValueError:
        raise OfxError(f"{what} {raw[:40]!r} is not a real calendar date") from None


def _optional_date(value: str | None, what: str) -> str | None:
    return parse_date(value, what) if _clean(value) else None


def _transaction(node: _Node, ordinal: int, where: str, curdef: str) -> Transaction:
    here = f"{where}, transaction {ordinal}"

    def required(name: str) -> str:
        value = _clean(node.leaf(name, here))
        if value is None:
            raise OfxError(f"{here}: missing required {name}")
        return value

    currency = node.child("CURRENCY", here)
    if currency is not None:
        cursym = _clean(currency.leaf("CURSYM", here))
        if cursym is None or cursym.upper() != curdef:
            raise OfxError(
                f"{here}: amount is in another currency (<CURRENCY> aggregate) - not supported"
            )
    fitid = required("FITID")
    if len(fitid) > MAX_FITID_LENGTH:
        raise OfxError(f"{here}: FITID is longer than {MAX_FITID_LENGTH} characters")
    posted_on = parse_date(required("DTPOSTED"), f"{here}: DTPOSTED")
    amount_text = required("TRNAMT")
    name = _text(node.leaf("NAME", here))
    payee = node.child("PAYEE", here)
    payee_name = _text(payee.leaf("NAME", here)) if payee is not None else None
    return Transaction(
        ordinal=ordinal,
        trntype=_clean(node.leaf("TRNTYPE", here)),
        posted_on=posted_on,
        amount_text=amount_text,
        fitid=fitid,
        name=name if name is not None else payee_name,
        memo=_text(node.leaf("MEMO", here)),
    )


def _curdef(node: _Node, where: str) -> str:
    curdef = _clean(node.leaf("CURDEF", where))
    if curdef is None:
        raise OfxError(f"{where}: missing required CURDEF")
    curdef = curdef.upper()
    if not _CURRENCY_RE.fullmatch(curdef):
        raise OfxError(f"{where}: CURDEF {curdef[:10]!r} is not a three-letter currency code")
    return curdef


def _statement(node: _Node, kind: str, number: int) -> Statement:
    where = f"statement {number}"
    curdef = _curdef(node, where)
    acct = node.child("BANKACCTFROM" if kind == "bank" else "CCACCTFROM", where)
    acct_id = _clean(acct.leaf("ACCTID", where)) if acct is not None else None
    if acct_id is None:
        raise OfxError(f"{where}: missing required ACCTID")
    bank_id = _clean(acct.leaf("BANKID", where)) if kind == "bank" else None
    acct.leaf("ACCTTYPE", where)  # not used, but must not be ambiguous either

    start = end = None
    transactions: list[Transaction] = []
    tranlist = node.child("BANKTRANLIST", where)
    listed = [c for c in tranlist.children if c.name == "STMTTRN"] if tranlist else []
    if len(node.descendants("STMTTRN")) != len(listed):
        raise OfxError(f"{where}: <STMTTRN> outside the statement's <BANKTRANLIST>")
    if tranlist is not None:
        start = _optional_date(tranlist.leaf("DTSTART", where), f"{where}: DTSTART")
        end = _optional_date(tranlist.leaf("DTEND", where), f"{where}: DTEND")
        for ordinal, trn in enumerate(listed, start=1):
            transactions.append(_transaction(trn, ordinal, where, curdef))

    balance_text = as_of = None
    ledger = node.child("LEDGERBAL", where)
    if ledger is not None:
        balance_text = _clean(ledger.leaf("BALAMT", where))
        if balance_text is None:
            raise OfxError(f"{where}: LEDGERBAL has no BALAMT")
        as_of = _optional_date(ledger.leaf("DTASOF", where), f"{where}: LEDGERBAL DTASOF")

    return Statement(
        kind=kind,
        currency=curdef,
        bank_id=bank_id,
        acct_id=acct_id,
        start=start,
        end=end,
        ledger_balance_text=balance_text,
        ledger_as_of=as_of,
        transactions=tuple(transactions),
    )


def _security_key(secid: _Node, where: str) -> tuple[str, str] | None:
    """``(UNIQUEIDTYPE, UNIQUEID)`` of a ``SECID`` aggregate, or None when it names none."""
    uid = _clean(secid.leaf("UNIQUEID", where))
    if uid is None:
        return None
    return ((_clean(secid.leaf("UNIQUEIDTYPE", where)) or "").upper(), uid)


def _securities(ofx_node: _Node) -> dict[tuple[str, str], str | None]:
    """Each ``SECLIST`` security's display name (``SECNAME`` plus `` (TICKER)``), keyed by
    :func:`_security_key`; read only to name securities in transactions (no security table)."""
    found: dict[tuple[str, str], str | None] = {}
    for msgs in ofx_node.descendants("SECLISTMSGSRSV1"):
        for seclist in msgs.descendants("SECLIST"):
            for info in seclist.descendants("SECINFO"):
                where = "SECLIST"
                secid = info.child("SECID", where)
                key = _security_key(secid, where) if secid is not None else None
                if key is None:
                    continue
                name = _text(info.leaf("SECNAME", where))
                ticker = _text(info.leaf("TICKER", where))
                label = f"{name} ({ticker})" if name and ticker else (name or ticker or
                                                                      _text(key[1]))
                if key in found:
                    raise OfxError(f"SECLIST lists one security more than once ({key[0]} "
                                   f"{key[1][:40]!r})")
                found[key] = label
    return found


_SECURITY_INFOS = ("MFINFO", "STOCKINFO", "DEBTINFO", "OPTINFO", "OTHERINFO")
_MONEY_MARKET = "MONEYMRKT"


def _named(node: _Node, name: str) -> list[_Node]:
    """The direct children called ``name`` (a lenient read: never raises)."""
    return [c for c in node.children if c.name == name]


def _only_leaf_text(node: _Node, name: str) -> str | None:
    """The cleaned text of the one direct leaf child ``name``; None when absent, repeated or
    an aggregate (a lenient read: never raises)."""
    found = _named(node, name)
    if len(found) != 1 or found[0].children:
        return None
    return _clean(found[0].value)


def _lenient_key(node: _Node) -> tuple[str, str] | None:
    """:func:`_security_key` of ``node``'s one ``SECID`` child; None when absent, repeated or
    malformed (never raises)."""
    secids = _named(node, "SECID")
    if len(secids) != 1:
        return None
    try:
        return _security_key(secids[0], "SECID")
    except OfxError:
        return None


def _is_money_market(info: _Node) -> bool:
    """A ``*INFO`` aggregate's OFX asset class is money market: exactly one direct
    ``ASSETCLASS`` equal to ``MONEYMRKT``, or (``MFINFO``) exactly one ``MFASSETCLASS`` whose
    ``PORTION``s (at least one) each carry exactly one ``ASSETCLASS``, all ``MONEYMRKT``.
    Institution-defined classes (``FIASSETCLASS``) and names are ignored."""
    direct = _named(info, "ASSETCLASS")
    if len(direct) == 1 and not direct[0].children and \
            (_clean(direct[0].value) or "").upper() == _MONEY_MARKET:
        return True
    if info.name != "MFINFO":
        return False
    mfclass = _named(info, "MFASSETCLASS")
    if len(mfclass) != 1:
        return False
    portions = _named(mfclass[0], "PORTION")
    return bool(portions) and all(
        (_only_leaf_text(p, "ASSETCLASS") or "").upper() == _MONEY_MARKET for p in portions)


def _money_market_securities(ofx_node: _Node) -> frozenset[tuple[str, str]]:
    """The :func:`_security_key` of every ``SECLIST`` security that is money market
    (:func:`_is_money_market`). Read leniently: a missing, repeated or unexpected element
    makes that security "not money market" and never refuses the file."""
    found: set[tuple[str, str]] = set()
    for msgs in ofx_node.descendants("SECLISTMSGSRSV1"):
        for seclist in msgs.descendants("SECLIST"):
            for info in seclist.children:
                if info.name not in _SECURITY_INFOS:
                    continue
                secinfos = _named(info, "SECINFO")
                key = _lenient_key(secinfos[0]) if len(secinfos) == 1 else None
                if key is not None and _is_money_market(info):
                    found.add(key)
    return frozenset(found)


def _lenient_decimal_text(node: _Node, name: str) -> str | None:
    """A ``UNITPRICE``-style leaf as sanitised decimal text, or None when absent, repeated or
    not a plain decimal (never raises)."""
    value = _only_leaf_text(node, name)
    if value is None or len(value) > _MAX_DECIMAL_TEXT or not _DECIMAL_TEXT_RE.fullmatch(value):
        return None
    return value


def _decimal_text(node: _Node, name: str, here: str) -> str | None:
    """A ``UNITS`` / ``UNITPRICE`` leaf as sanitised decimal text (never converted), or None."""
    value = _clean(node.leaf(name, here))
    if value is None:
        return None
    if len(value) > _MAX_DECIMAL_TEXT or not _DECIMAL_TEXT_RE.fullmatch(value):
        raise OfxError(f"{here}: {name} {value[:20]!r} is not a plain decimal number (optional "
                       "sign, digits, at most one '.' or ',')")
    return value


def _text_sign(text: str) -> int:
    """-1, 0 or 1 for decimal text, read from the text alone (no arithmetic)."""
    if not any(c in "123456789" for c in text):
        return 0
    return -1 if text.startswith("-") else 1


def _investment_entry(node: _Node, ordinal: int, where: str, curdef: str,
                      securities: dict[tuple[str, str], str | None]) -> Transaction:
    """One ``INVTRANLIST`` entry; an entry with no cash total, or of an unknown kind, is an
    error (the whole file is refused, nothing guessed)."""
    here = f"{where}, transaction {ordinal}"
    kind = node.name
    if kind in UNSUPPORTED_INVESTMENT_TYPES:
        raise OfxError(f"{here}: <{kind}> carries no cash amount - not supported in a "
                       "cash-level import")
    if kind not in INVESTMENT_TYPES:
        raise OfxError(f"{here}: <{kind}> is not a supported investment transaction")
    action, internal, total_parent = INVESTMENT_TYPES[kind]
    if kind == "INVBANKTRAN":
        stmttrn = node.child("STMTTRN", here)
        if stmttrn is None:
            raise OfxError(f"{here}: missing required STMTTRN")
        bank = _transaction(stmttrn, ordinal, where, curdef)
        return replace(bank, action=action, internal=internal, ofx_type=kind)
    base = node
    if total_parent is not None:
        base = node.child(total_parent, here)
        if base is None:
            raise OfxError(f"{here}: missing required {total_parent}")

    def required(parent: _Node, name: str) -> str:
        value = _clean(parent.leaf(name, here))
        if value is None:
            raise OfxError(f"{here}: missing required {name}")
        return value

    for aggregate in ("CURRENCY", "ORIGCURRENCY"):
        currency = base.child(aggregate, here)
        if currency is not None:
            cursym = _clean(currency.leaf("CURSYM", here))
            if cursym is None or cursym.upper() != curdef:
                raise OfxError(f"{here}: amount is in another currency (<{aggregate}> "
                               "aggregate) - not supported")
    invtran = base.child("INVTRAN", here)
    if invtran is None:
        raise OfxError(f"{here}: missing required INVTRAN")
    fitid = required(invtran, "FITID")
    if len(fitid) > MAX_FITID_LENGTH:
        raise OfxError(f"{here}: FITID is longer than {MAX_FITID_LENGTH} characters")
    posted_on = parse_date(required(invtran, "DTTRADE"), f"{here}: DTTRADE")
    total = required(base, "TOTAL")
    if _DECIMAL_TEXT_RE.fullmatch(total):  # a malformed total is refused on conversion
        sign = _text_sign(total)
        if action == "buy" and sign > 0:
            raise OfxError(f"{here}: {kind} TOTAL {total[:40]} is positive - a purchase is "
                           "money out of the account, so the file's sign cannot be trusted")
        if action == "sell" and sign < 0:
            raise OfxError(f"{here}: {kind} TOTAL {total[:40]} is negative - a sale is money "
                           "into the account, so the file's sign cannot be trusted")
    units = _decimal_text(base, "UNITS", here)
    unit_price = _decimal_text(base, "UNITPRICE", here)
    payee = key = None
    secid = base.child("SECID", here)
    if secid is not None:
        key = _security_key(secid, here)
        if key is not None:
            payee = securities[key] if key in securities else _text(key[1])
    return Transaction(
        ordinal=ordinal,
        trntype=None,
        posted_on=posted_on,
        amount_text=total,
        fitid=fitid,
        name=payee,
        memo=_text(invtran.leaf("MEMO", here)),
        action=action,
        internal=internal,
        units_text=units,
        unit_price_text=unit_price,
        ofx_type=kind,
        income_type=_text(base.leaf("INCOMETYPE", here)),
        security_key=key,
    )


def _investment_statement(node: _Node, number: int,
                          securities: dict[tuple[str, str], str | None],
                          money_market: frozenset[tuple[str, str]] = frozenset()) -> Statement:
    where = f"statement {number}"
    curdef = _curdef(node, where)
    acct = node.child("INVACCTFROM", where)
    acct_id = _clean(acct.leaf("ACCTID", where)) if acct is not None else None
    if acct_id is None:
        raise OfxError(f"{where}: missing required ACCTID")
    broker_id = _clean(acct.leaf("BROKERID", where))
    as_of = _optional_date(node.leaf("DTASOF", where), f"{where}: DTASOF")

    start = end = None
    tranlist = node.child("INVTRANLIST", where)
    listed = ([c for c in tranlist.children if c.name not in ("DTSTART", "DTEND")]
              if tranlist is not None else [])
    in_entries = sum(len(e.descendants("INVTRAN")) for e in listed if e.name != "INVBANKTRAN")
    if len(node.descendants("INVTRAN")) != in_entries:
        raise OfxError(f"{where}: <INVTRAN> outside the statement's <INVTRANLIST>")
    in_bank = sum(len(e.descendants("STMTTRN")) for e in listed if e.name == "INVBANKTRAN")
    if len(node.descendants("STMTTRN")) != in_bank:
        raise OfxError(f"{where}: <STMTTRN> outside an <INVBANKTRAN> of the statement's "
                       "<INVTRANLIST>")
    transactions: list[Transaction] = []
    if tranlist is not None:
        start = _optional_date(tranlist.leaf("DTSTART", where), f"{where}: DTSTART")
        end = _optional_date(tranlist.leaf("DTEND", where), f"{where}: DTEND")
        for ordinal, entry in enumerate(listed, start=1):
            transactions.append(_investment_entry(entry, ordinal, where, curdef, securities))

    cash = None
    invbal = node.child("INVBAL", where)
    if invbal is not None:
        cash = _clean(invbal.leaf("AVAILCASH", where))
    positions: list[Position] = []
    poslist = node.child("INVPOSLIST", where)
    if poslist is not None:
        for ordinal, position in enumerate(poslist.children, start=1):
            invpos = position.child("INVPOS", where)
            value = _clean(invpos.leaf("MKTVAL", where)) if invpos is not None else None
            key = _lenient_key(invpos) if invpos is not None else None
            positions.append(Position(
                ordinal=ordinal,
                ofx_type=position.name,
                market_value_text=value or "",
                unit_price_text=(_lenient_decimal_text(invpos, "UNITPRICE")
                                 if invpos is not None else None),
                money_market=key is not None and key in money_market,
            ))

    return Statement(
        kind="investment",
        currency=curdef,
        bank_id=broker_id,
        acct_id=acct_id,
        start=start,
        end=end,
        ledger_balance_text=None,
        ledger_as_of=None,
        transactions=tuple(transactions),
        as_of=as_of,
        cash_balance_text=cash,
        positions=tuple(positions),
    )


def parse(data: bytes) -> OfxDocument:
    """Parse OFX 1.x or 2.x bytes into an :class:`OfxDocument`; raises :class:`OfxError`."""
    version, text = _split_header(data)
    root = _build_tree(text)
    ofx = root.child("OFX", "file")
    if ofx is None:
        raise OfxError("not an OFX file (no <OFX> element)")
    stray = [node.name for node in root.children if node is not ofx]
    if stray:
        raise OfxError(f"<{stray[0]}> outside the <OFX> element - the file must hold one <OFX> "
                       "element and nothing else")
    found: list[tuple[str, _Node]] = []
    for msgset, aggregate, kind in (
        ("BANKMSGSRSV1", "STMTRS", "bank"),
        ("CREDITCARDMSGSRSV1", "CCSTMTRS", "credit_card"),
        ("INVSTMTMSGSRSV1", "INVSTMTRS", "investment"),
    ):
        for msgs in ofx.descendants(msgset):
            found.extend((kind, node) for node in msgs.descendants(aggregate))
    if not found:
        raise OfxError("no bank or credit card statement (or investment statement) found in "
                       "the file")
    has_investment = any(k == "investment" for k, _ in found)
    securities = _securities(ofx) if has_investment else {}
    money_market = _money_market_securities(ofx) if has_investment else frozenset()
    statements = tuple(
        _investment_statement(node, number, securities, money_market) if kind == "investment"
        else _statement(node, kind, number)
        for number, (kind, node) in enumerate(found, start=1)
    )
    bank_rows = sum(1 for s in statements for t in s.transactions
                    if s.kind != "investment" or t.action == "cash")
    if len(ofx.descendants("STMTTRN")) != bank_rows:
        raise OfxError("<STMTTRN> outside a bank or credit card statement's <BANKTRANLIST>")
    entry_rows = sum(1 for s in statements for t in s.transactions
                     if s.kind == "investment" and t.action != "cash")
    if len(ofx.descendants("INVTRAN")) != entry_rows:
        raise OfxError("<INVTRAN> outside an investment statement's <INVTRANLIST>")
    return OfxDocument(version=version, statements=statements)

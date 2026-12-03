"""Terminal-safe text: one rule for statement text, names and messages."""

from __future__ import annotations

import unicodedata

# Unicode categories replaced by a space: controls (incl. ESC), format characters (bidi
# overrides/isolates/marks, zero-width characters, a stray BOM), surrogates, private use,
# unassigned; plus line/paragraph separators. None of them belongs in a payee, a name or a
# one-line message, and several can disguise or rewrite what a terminal shows.
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def sanitize_text(value: str) -> str:
    """``value`` with each run of unsafe characters as one space; other scripts are kept."""
    if value.isprintable():  # fast path: every unsafe category is non-printable
        return value
    out: list[str] = []
    for ch in value:
        if unicodedata.category(ch) in UNSAFE_CATEGORIES:
            if not out or out[-1] != " ":
                out.append(" ")
        else:
            out.append(ch)
    return "".join(out)

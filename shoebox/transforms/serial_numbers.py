"""Read a card's serial number (print run) out of an eBay listing title.

Used by the saved-search ``max_print_run`` post-filter ("numbered to 10 or
lower"). Sellers write serials a dozen ways, so this is a best-effort parse:

- ``109/250``, ``#152/250``, ``1/1``          -> copy 109 of 250, ...
- ``/250``, ``#/250``, ``#'d /150``, ``numbered to 99``, ``SN 25`` -> run only
- ``1 of 1``, ``one of one``, ``Superfractor``, ``Printing Plate`` -> 1

Deliberately *not* read as serials:

- dates: ``(Update 1/1/21)`` -- a ``/`` on either side of the pair rules it out
- decimals and percentages: ``1/2.5``, ``1/4%``
- a copy number above the print run (``904/562``), which is a seller typo
- ``#1 of 10``-style insert checklist numbers (only ``1 of 1`` is trusted)

Pure functions: no I/O.
"""

from __future__ import annotations

import re

# "109/250", "1/1". Not after '#' (tried second), a digit or '/', and not
# followed by another digit, '/', '%', or a decimal part -- which keeps dates
# (1/1/21) and decimals out while still allowing "54/175," or "#85/100.".
_FULL = re.compile(r"(?<![#\d.,/])(\d{1,4})\s*/\s*(\d{1,4})(?![\d/%]|[.,]\d)")
# "#152/250": a leading '#' is usually a serial, occasionally a card number.
_FULL_HASH = re.compile(r"(?<![\d.,/])#\s*(\d{1,4})\s*/\s*(\d{1,4})(?![\d/%]|[.,]\d)")
# "#/250", "/250", "Refractor/250", "#'d /150", "#d to 25", "numbered to 99", "SN 25".
_BARE = re.compile(
    r"(?:#'?d|\bnumbered|\bserial(?:ly)?(?:\s+(?:numbered|#'?d))?|\bsn)\s*(?:to\s*|#\s*)?/?\s*(\d{1,4})\b"
    r"|(?<![\d/])/\s*(\d{1,4})\b(?!/)",
    re.I,
)
# Always a single copy, whether or not the title also writes "1/1".
_ONE_OF_ONE = re.compile(
    r"\b(?:1\s+of\s+1|one\s+of\s+one|super\s*-?\s*fractor|printing\s+plates?)\b", re.I
)


def parse_serial(title: str | None) -> tuple[int | None, int | None]:
    """``(copy_number, print_run)`` from a title; either may be None."""
    title = title or ""
    for match in [*_FULL.finditer(title), *_FULL_HASH.finditer(title)]:
        copy, run = int(match.group(1)), int(match.group(2))
        if 1 <= copy <= run:
            return copy, run
    if _ONE_OF_ONE.search(title):
        return None, 1
    if match := _BARE.search(title):
        run = int(match.group(1) or match.group(2))
        return None, run or None
    return None, None


def print_run(title: str | None) -> int | None:
    """How many copies the card was numbered to, or None if the title doesn't say."""
    return parse_serial(title)[1]

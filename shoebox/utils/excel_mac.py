"""Append rows to an Excel table (ListObject) through Microsoft Excel on macOS.

The master metadata workbook carries VBA and a Power Query (customXml DataMashup)
that openpyxl drops on save, so writes go through Excel itself via AppleScript:

1. open the workbook (or reuse it if it is already open and has no unsaved edits),
2. write the new values directly under the table, one column at a time,
3. ``resize`` the table over them so Excel fills the calculated columns,
4. save, and close it again only if this module opened it.

Only plain values are written; formula columns are left to the table.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

Cell = str | int | float | None

_EXCEL = "Microsoft Excel"
# Text Excel would turn into a number, date, boolean or formula when typed in.
_COERCIBLE_RE = re.compile(
    r"^\s*([-+=@].*|[\d\s.,:/-]+|\d+(\.\d+)?[eE][-+]?\d+|true|false|\d+\s*[ap]m?)\s*$",
    re.IGNORECASE,
)


class ExcelError(RuntimeError):
    pass


def as_literal(value: Cell) -> str:
    """AppleScript literal for one cell value.

    Text that Excel would coerce (``1-10`` → a date, ``007`` → 7, ``=x`` → a
    formula) gets Excel's leading-apostrophe text marker, which is not stored as
    part of the value.
    """
    if value is None:
        return '""'
    if isinstance(value, bool):
        value = "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    text = re.sub(r"[\r\n\t]+", " ", str(value))
    if text and _COERCIBLE_RE.match(text):
        text = "'" + text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def run_applescript(script: str, *, timeout: float = 300) -> str:
    # Written to a UTF-8 file rather than passed with -e so accented player names
    # survive, and so large value lists don't hit argv limits.
    with tempfile.NamedTemporaryFile(
        "w", suffix=".applescript", encoding="utf-8", delete=False
    ) as fh:
        fh.write(script)
        path = fh.name
    try:
        proc = subprocess.run(["osascript", path], capture_output=True, text=True, timeout=timeout)
    finally:
        Path(path).unlink(missing_ok=True)
    if proc.returncode != 0:
        raise ExcelError(proc.stderr.strip() or f"osascript exited {proc.returncode}")
    return proc.stdout.strip()


def column_letter(index: int) -> str:
    """1 -> A, 27 -> AA."""
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _parse_range(address: str) -> tuple[int, int, int, int]:
    """``$A$1:$K$41341`` -> (first_col, first_row, last_col, last_row), 1-based."""

    def col_num(s: str) -> int:
        n = 0
        for ch in s:
            n = n * 26 + ord(ch) - 64
        return n

    m = re.fullmatch(r"\$?([A-Z]+)\$?(\d+):\$?([A-Z]+)\$?(\d+)", address.strip())
    if not m:
        raise ExcelError(f"Unexpected range address {address!r}")
    return col_num(m.group(1)), int(m.group(2)), col_num(m.group(3)), int(m.group(4))


class ExcelWorkbook:
    """A workbook opened in (or already open in) Microsoft Excel."""

    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.name = self.path.name
        self.opened_here = False

    # -- lifecycle -----------------------------------------------------------
    def _open_names(self) -> list[str]:
        out = run_applescript(f'tell application "{_EXCEL}" to get name of every workbook')
        return [n.strip() for n in out.split(",") if n.strip()]

    def _ref(self) -> str:
        return f"workbook {_quote(self.name)}"

    def open(self, *, wait: float = 240) -> None:
        if self.name in self._open_names():
            full = run_applescript(f'tell application "{_EXCEL}" to get full name of {self._ref()}')
            if Path(full).resolve() != self.path:
                raise ExcelError(
                    f"Excel already has a different {self.name} open ({full}); close it first."
                )
            saved = run_applescript(f'tell application "{_EXCEL}" to get saved of {self._ref()}')
            if saved != "true":
                raise ExcelError(
                    f"{self.name} is open in Excel with unsaved changes; save or close it first."
                )
            return
        # `open workbook` via AppleScript stalls on sandbox file-access prompts;
        # LaunchServices opens files in folders Excel already has access to.
        subprocess.run(["open", "-a", _EXCEL, str(self.path)], check=True)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            time.sleep(3)
            try:
                if self.name in self._open_names():
                    self.opened_here = True
                    return
            except ExcelError:
                pass  # Excel still launching
        raise ExcelError(f"Excel did not open {self.path} within {wait:.0f}s")

    def save(self, *, wait: float = 180) -> None:
        run_applescript(f'tell application "{_EXCEL}" to save {self._ref()}', timeout=wait)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if (
                run_applescript(f'tell application "{_EXCEL}" to get saved of {self._ref()}')
                == "true"
            ):
                return
            time.sleep(2)
        raise ExcelError(f"Excel did not finish saving {self.name}")

    def close(self) -> None:
        run_applescript(f'tell application "{_EXCEL}" to close {self._ref()} saving no')

    # -- tables --------------------------------------------------------------
    def table_info(self, sheet: str, table: str) -> tuple[list[str], tuple[int, int, int, int]]:
        """Header names and (first_col, first_row, last_col, last_row) of a table."""
        script = f"""
tell application "{_EXCEL}"
  set lo to list object {_quote(table)} of worksheet {_quote(sheet)} of {self._ref()}
  set addr to get address (range object of lo)
  set hdr to value of (header row of lo)
  set AppleScript's text item delimiters to (ASCII character 31)
  set out to addr & (ASCII character 30) & ((item 1 of hdr) as text)
  set AppleScript's text item delimiters to ""
  return out
end tell"""
        out = run_applescript(script)
        addr, _, headers = out.partition("\x1e")
        return [h.strip() for h in headers.split("\x1f")], _parse_range(addr)

    def append_rows(
        self,
        sheet: str,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Cell]],
        *,
        chunk: int = 400,
    ) -> tuple[int, int]:
        """Write ``rows`` (values for ``columns``, by header name) under the table
        and grow the table over them. Returns the (first, last) sheet rows written."""
        if not rows:
            return (0, 0)
        headers, (c0, _r0, c1, r1) = self.table_info(sheet, table)
        missing = [c for c in columns if c not in headers]
        if missing:
            raise ExcelError(f"{sheet}!{table} has no column(s) {missing}; headers are {headers}")
        first, last = r1 + 1, r1 + len(rows)
        span = f"{column_letter(c0)}{first}:{column_letter(c1)}{last}"
        ws = f"worksheet {_quote(sheet)} of {self._ref()}"

        # Refuse to write over anything sitting under the table.
        if self._count_nonblank(ws, span):
            raise ExcelError(f"{sheet}!{span} under the {table} table is not empty; aborting")

        for name in columns:
            letter = column_letter(c0 + headers.index(name))
            col_vals = [r[columns.index(name)] for r in rows]
            for start in range(0, len(col_vals), chunk):
                part = col_vals[start : start + chunk]
                a = first + start
                b = a + len(part) - 1
                values = "{" + ", ".join("{" + as_literal(v) + "}" for v in part) + "}"
                run_applescript(
                    f"""
tell application "{_EXCEL}"
  set value of range "{letter}{a}:{letter}{b}" of {ws} to {values}
end tell"""
                )

        full = f"{column_letter(c0)}{_r0}:{column_letter(c1)}{last}"
        run_applescript(
            f"""
tell application "{_EXCEL}"
  set ws to {ws}
  resize (list object {_quote(table)} of ws) range (range {_quote(full)} of ws)
end tell"""
        )
        _, (_, _, _, new_last) = self.table_info(sheet, table)
        if new_last != last:
            raise ExcelError(f"{table} table ends at row {new_last} after resize, expected {last}")
        return first, last

    def _count_nonblank(self, ws: str, span: str) -> int:
        """Characters of content in a range (0 = empty). Coercing the value list
        to text flattens it natively, far faster than an AppleScript loop."""
        out = run_applescript(
            f"""
tell application "{_EXCEL}"
  set v to value of range {_quote(span)} of {ws}
end tell
set AppleScript's text item delimiters to ""
return v as text"""
        )
        return len(out.strip())

"""Stage a Topps checklist + odds sheet for the master metadata workbook, then
append the reviewed rows to it.

Two steps, so nothing reaches the master without a look first:

``prepare``
    Parse the checklist/odds PDFs (or the workbook the topps-checklist-to-excel
    skill made from them) and write a *review workbook* holding exactly the
    non-formula values the master's ``Checklist`` and ``Parallels`` tables take:

    * Subsets tab - one row per subset header in the PDF: Include, Subset Name,
      Subset Type. Rename or drop a subset here once; every card and parallel row
      for it follows.
    * Checklist tab - Card Number, Player, Team, Note per card (combo cards
      already merged into one `` / `` row).
    * Parallels tab - Parallel/Variety, Print Run, Other Note per parallel, with
      the odds and how the print run was worked out.
    * QA tab - checklist problems worth checking against the PDF.

``apply``
    Read the (possibly edited) review workbook, drop rows the master already has,
    print the plan, and with ``--apply`` back up the master and append the rows
    through Excel (see :mod:`shoebox.utils.excel_mac`) so its VBA, Power Query and
    calculated columns stay intact.
"""

from __future__ import annotations

import bisect
import logging
import re
import shutil
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from statistics import median

from shoebox.transforms.topps_checklist_pdf import packs_per_hit

logger = logging.getLogger(__name__)

CHECKLIST_COLUMNS = [
    "Set Name",
    "Subset Name",
    "Subset Type",
    "Card Number",
    "Player",
    "Team",
    "Note",
]
PARALLEL_COLUMNS = ["Set Name", "Subset Name", "Parallel/Variety", "Print Run", "Other Note"]
BASE_HEADERS = {"base", "base cards", "base set", "base card", "base checklist"}

# ----------------------------------------------------------------------------- naming
ACRONYMS = {
    "MLB", "NFL", "NBA", "NHL", "WNBA", "NCAA", "RC", "SP", "SSP", "ASG", "USA", "MVP",
    "HR", "HOF", "NL", "AL", "UK", "TV", "II", "III", "IV", "XL", "1/1", "AKA", "ROY",
}  # fmt: skip


def _squash(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _title_part(p: str) -> str:
    if not p or p in "-/":
        return p
    if p.upper() in ACRONYMS:
        return p.upper()
    if p[0].isdigit():
        return p.lower()  # 75TH -> 75th, 1991 -> 1991
    if "'" in p:
        a, _, b = p.partition("'")
        if len(a) == 1 and b:  # O'NEIL -> O'Neil
            return a.upper() + "'" + b[:1].upper() + b[1:].lower()
    return p[:1].upper() + p[1:].lower()


def smart_title(text: str) -> str:
    """Title-case an ALL CAPS PDF header: ``X-FRACTOR`` -> ``X-Fractor``,
    ``BASE 75TH ANNIVERSARY`` -> ``Base 75th Anniversary``, ``MLB`` stays."""
    words = []
    for w in _squash(text).split(" "):
        words.append("".join(_title_part(p) for p in re.split(r"([-/])", w)))
    return " ".join(words)


class Vocabulary:
    """Spellings already used in the master, so new rows match old ones
    (``Red White and Blue Refractor``, ``X-Fractor``)."""

    def __init__(self, subset_names=(), parallel_names=()):
        self.subsets = self._most_common(subset_names)
        # Parallels are matched word by word, so a set comes out spelled one way
        # throughout ("RayWave" on every color) even where older sets mixed spellings.
        tokens: dict[str, Counter] = defaultdict(Counter)
        for name in parallel_names:
            for tok in _squash(name).split(" "):
                if tok:
                    tokens[tok.lower()][tok] += 1
        self.parallel_tokens = {low: c.most_common(1)[0][0] for low, c in tokens.items()}

    @staticmethod
    def _most_common(names) -> dict[str, str]:
        by_low: dict[str, Counter] = defaultdict(Counter)
        for n in names:
            n = _squash(n)
            if n:
                by_low[n.lower()][n] += 1
        return {low: c.most_common(1)[0][0] for low, c in by_low.items()}

    def subset(self, raw: str) -> str:
        name = smart_title(raw)
        return self.subsets.get(name.lower(), name)

    def parallel(self, raw: str) -> str:
        return " ".join(self.parallel_tokens.get(t.lower(), t) for t in smart_title(raw).split(" "))


def subset_type(header: str) -> str:
    return "Base" if _squash(header).lower() in BASE_HEADERS else "Insert"


def short_print_note(text: str) -> str:
    t = _squash(text).upper()
    if "SUPER SHORT PRINT" in t or re.search(r"\bSSP\b", t):
        return "SSP"
    if "SHORT PRINT" in t or re.search(r"\bSP\b", t):
        return "SP"
    return ""


def card_number_value(card_no: str) -> int | str:
    """Plain numbers are stored as numbers in the master (``5``), everything
    else as text (``USC1``, ``RA-AB``)."""
    s = _squash(card_no)
    return int(s) if re.fullmatch(r"[1-9]\d*", s) else s


def natural_key(card_no) -> tuple:
    return tuple(
        (0, int(t), "") if t.isdigit() else (1, 0, t.lower())
        for t in re.findall(r"\d+|\D+", str(card_no))
    )


def join_unique(values) -> str:
    return " / ".join(OrderedDict.fromkeys(v for v in (_squash(x) for x in values) if v))


# ----------------------------------------------------------------------------- print runs
LADDER = (
    1, 2, 3, 5, 10, 15, 20, 25, 30, 35, 40, 50, 60, 65, 75, 99, 125, 150, 175, 199,
    225, 250, 275, 299, 350, 399, 499,
)  # fmt: skip
SNAP_TOLERANCE = 0.04
COLOR_WORDS = re.compile(
    r"\b(aqua|blue|green|purple|gold|orange|black|red|pink|yellow|white|teal|magenta|"
    r"cyan|fuchsia|fuschia|rose|silver|bronze|platinum|copper|navy|lime|emerald|"
    r"ruby|sapphire|vintage stock|independence day)\b",
    re.I,
)
ONE_OF_ONE = re.compile(r"superfractor|printing plate|\bplate\b|1/1|one of one", re.I)


def _snap(x: float) -> int | None:
    i = bisect.bisect_left(LADDER, x)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(LADDER):
            err = abs(x - LADDER[j]) / LADDER[j]
            if err <= SNAP_TOLERANCE and (best is None or err < best[1]):
                best = (LADDER[j], err)
    return best[0] if best else None


ANCHOR_WINDOW = (0.85, 1.15)
MIN_PRECISE_ODDS = 12.5  # below this, rounding the printed "1:5" is off by more than the tolerance


def _fit_format(points: dict[int, float], anchor: float) -> dict[int, int]:
    """Print runs for one box format's parallels, e.g. hobby Green 1:263 /
    Gold 1:521 against Superfractor 1:26,206 -> /99, /50.

    Odds are packs per hit, so print_run = k / odds with k ~= the 1/1's odds.
    The 1/1 alone is a few percent off (rounding, uneven checklists), so k is
    searched within +-15% of it for the value that lands the most parallels on
    standard print runs. Anchoring on the 1/1 matters: a ratio-only fit can't
    tell /199, /150, /99 from /20, /15, /10.
    """
    lo, hi = anchor * ANCHOR_WINDOW[0], anchor * ANCHOR_WINDOW[1]
    best = None
    for o in points.values():
        for rung in LADDER:
            k = rung * o
            if not lo <= k <= hi:
                continue
            matched, err = {}, 0.0
            for j, oj in points.items():
                s = _snap(k / oj)
                if s is not None:
                    matched[j] = s
                    err += abs(k / oj - s) / s
            score = (len(matched), -err)
            if best is None or score > best[0]:
                best = (score, matched)
    return best[1] if best and len(best[1]) >= 3 else {}


def estimate_print_runs(parallels: list[dict], formats: list[str]) -> list[tuple[int | None, str]]:
    """``(print run, basis)`` per parallel of ONE subset, from its odds.

    Conservative on purpose (a wrong /NN ends up in listing titles):

    * a format is only used when the subset has a Superfractor/plate (1/1) in it
      to anchor the scale, and odds rounder than 1:12 are ignored as too coarse;
    * every usable format carrying the parallel must land on the same value;
    * colorless names (``Refractor``, ``Prism``) estimating /199+ are left blank;
      they're usually unnumbered.

    Format-exclusive ladders (Mega-box X-Fractors, Value-box RayWaves, Jumbo
    Waves) have their own scale with no 1/1 to anchor it, so they stay blank.
    """
    anchors: dict[str, float] = {}
    for f in formats:
        ones = [
            packs_per_hit(p["odds"].get(f))
            for p in parallels
            if ONE_OF_ONE.search(p["parallel"]) and packs_per_hit(p["odds"].get(f))
        ]
        if ones:
            anchors[f] = median(ones)

    per_format: dict[str, dict[int, int]] = {}
    for f, anchor in anchors.items():
        pts = {}
        for i, p in enumerate(parallels):
            v = packs_per_hit(p["odds"].get(f))
            if v and v >= MIN_PRECISE_ODDS and not ONE_OF_ONE.search(p["parallel"]):
                pts[i] = v
        per_format[f] = _fit_format(pts, anchor)

    out: list[tuple[int | None, str]] = []
    for i, p in enumerate(parallels):
        name = p["parallel"]
        if ONE_OF_ONE.search(name):
            out.append((1, "1/1 by name"))
            continue
        present = [f for f in formats if packs_per_hit(p["odds"].get(f))]
        usable = [
            f
            for f in present
            if f in per_format and packs_per_hit(p["odds"][f]) >= MIN_PRECISE_ODDS
        ]
        if not present:
            out.append((None, "no odds"))
            continue
        if not usable:
            out.append((None, "no 1/1 in the same box format to anchor it - fill in by hand"))
            continue
        hits = {f: per_format[f][i] for f in usable if i in per_format[f]}
        if not hits:
            out.append((None, "odds don't fit a numbered ladder (likely unnumbered)"))
            continue
        values = Counter(hits.values())
        value = values.most_common(1)[0][0]
        if len(values) > 1 or len(hits) < len(usable):
            desc = ", ".join(f"{f} /{hits[f]}" if f in hits else f"{f} -" for f in usable)
            out.append((None, f"formats disagree ({desc})"))
            continue
        if not COLOR_WORDS.search(name) and value >= 199:
            out.append((None, f"~/{value} by odds but no color in name (likely unnumbered)"))
            continue
        if len(usable) == 1 and len(per_format) > 1:
            # A format-exclusive parallel (Mega X-Fractor, Value RayWave) runs on its own
            # scale; landing on a print run against the shared 1/1 is coincidence.
            out.append((None, f"only in {usable[0]} - can't cross-check (~/{value})"))
            continue
        basis = (
            f"est. from odds, {len(usable)} formats agree"
            if len(usable) > 1
            else f"est. from {usable[0]} odds only"
        )
        out.append((value, basis))
    return out


# ----------------------------------------------------------------------------- master
@dataclass
class MasterSnapshot:
    path: Path
    checklist_ids: set[str] = field(default_factory=set)
    parallel_ids: set[str] = field(default_factory=set)
    set_counts: Counter = field(default_factory=Counter)
    subset_counts: Counter = field(default_factory=Counter)
    vocab: Vocabulary = field(default_factory=Vocabulary)
    # (product, subset lower, parallel lower) / (product, parallel lower) -> (set, print run)
    prior_runs: dict = field(default_factory=dict)


def _product(set_name: str) -> str:
    """``2026 Topps Chrome Update`` -> ``topps chrome update`` (year dropped)."""
    return re.sub(r"^\d{4}(-\d{2})?\s+", "", _squash(set_name)).lower()


def checklist_id(set_name, subset, card_no) -> str:
    return "|".join(_squash(x).lower() for x in (set_name, subset, card_no))


def parallel_id(set_name, subset, parallel) -> str:
    return "|".join(_squash(x).lower() for x in (set_name, subset, parallel))


def load_master(path: str | Path) -> MasterSnapshot:
    """Read the master workbook (read-only; never written by openpyxl)."""
    from openpyxl import load_workbook

    path = Path(path)
    snap = MasterSnapshot(path=path)
    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        subsets, parallels = [], []
        rows = wb["Checklist"].iter_rows(values_only=True)
        hdr = {str(h or "").strip(): i for i, h in enumerate(next(rows))}
        si, ui, ci = hdr["Set Name"], hdr["Subset Name"], hdr["Card Number"]
        for r in rows:
            if not r[si]:
                continue
            card = r[ci]
            if isinstance(card, float) and card.is_integer():
                card = int(card)
            snap.checklist_ids.add(checklist_id(r[si], r[ui], card))
            snap.set_counts[_squash(r[si])] += 1
            snap.subset_counts[(_squash(r[si]).lower(), _squash(r[ui]).lower())] += 1
            subsets.append(r[ui])

        rows = wb["Parallels"].iter_rows(values_only=True)
        hdr = {str(h or "").strip(): i for i, h in enumerate(next(rows))}
        si, ui, pi, ri = (
            hdr["Set Name"],
            hdr["Subset Name"],
            hdr["Parallel/Variety"],
            hdr["Print Run"],
        )
        for r in rows:
            if not r[si] or not r[pi]:
                continue
            snap.parallel_ids.add(parallel_id(r[si], r[ui], r[pi]))
            parallels.append(r[pi])
            run = r[ri]
            if isinstance(run, int | float) and run > 0:
                prod = _product(r[si])
                year = _squash(r[si])
                for key in (
                    (prod, _squash(r[ui]).lower(), _squash(r[pi]).lower()),
                    (prod, _squash(r[pi]).lower()),
                ):
                    # keep the most recent set's value
                    if key not in snap.prior_runs or year > snap.prior_runs[key][0]:
                        snap.prior_runs[key] = (year, int(run))
        snap.vocab = Vocabulary(subsets, parallels)
    finally:
        wb.close()
    return snap


# ----------------------------------------------------------------------------- staging
@dataclass
class Staged:
    set_name: str
    formats: list[str]
    subsets: list[dict]
    cards: list[dict]
    parallels: list[dict]
    qa: list[tuple[str, str, str]]
    sources: dict[str, str]


def stage(
    records: list[dict],
    parallels: list[dict] | None,
    formats: list[str],
    set_name: str,
    master: MasterSnapshot | None = None,
    qa: list | None = None,
    sources: dict | None = None,
) -> Staged:
    """Map parsed checklist/odds records onto the master's columns."""
    set_name = _squash(set_name)
    vocab = master.vocab if master else Vocabulary()
    product = _product(set_name)

    # Subsets, in PDF order with the base set first.
    headers = list(OrderedDict.fromkeys(r["set"] for r in records))
    headers.sort(key=lambda h: subset_type(h) != "Base")
    cat = {r["set"]: r["category"] for r in records}

    # Combo cards: one row per (subset, card #), players joined " / ".
    grouped: OrderedDict[tuple[str, str], list[dict]] = OrderedDict()
    for r in records:
        grouped.setdefault((r["set"], r["card_no"]), []).append(r)

    cards = []
    for (header, card_no), rows in grouped.items():
        notes = []
        if any(r["rookie"] for r in rows):
            notes.append("RC")
        sp = short_print_note(header)
        if sp:
            notes.append(sp)
        notes += [n for n in OrderedDict.fromkeys(r["notes"] for r in rows) if n]
        cards.append(
            {
                "include": "Y",
                "header": header,
                "card_no": card_number_value(card_no),
                "player": join_unique(r["player"] for r in rows),
                "team": join_unique(r["team"] for r in rows),
                "note": ", ".join(OrderedDict.fromkeys(notes)),
                "flags": f"merged {len(rows)} rows" if len(rows) > 1 else "",
            }
        )

    staged_parallels = []
    by_header: dict[str, list[dict]] = defaultdict(list)
    for p in parallels or []:
        if p["set"] and _squash(p["parallel"]).lower() == "base":
            continue  # the insert itself (its odds row), not a parallel
        by_header[p["set"]].append(p)
    seen_names: set[tuple[str, str]] = set()
    for header, plist in by_header.items():
        # Loosely matched labels may belong to another subset, so keep them out of
        # this subset's print-run fit.
        exact = [p for p in plist if header and not p.get("loose")]
        if re.search(r"AUTO|RELIC|PATCH|MEMORABILIA", f"{cat.get(header, '')} {header}", re.I):
            # Not every signer is in every parallel, so odds ratios aren't print runs.
            estimates = [
                (1, "1/1 by name")
                if ONE_OF_ONE.search(p["parallel"])
                else (None, "autograph/relic subset - odds don't give print runs")
                for p in exact
            ]
        else:
            estimates = estimate_print_runs(exact, formats)
        fitted = dict(zip(map(id, exact), estimates, strict=True))
        for p in plist:
            run, basis = fitted.get(id(p), (None, ""))
            name = vocab.parallel(p["parallel"])
            subset_guess = vocab.subset(header) if header else ""
            prior = None
            if master and header:
                prior = master.prior_runs.get(
                    (product, subset_guess.lower(), name.lower())
                ) or master.prior_runs.get((product, name.lower()))
            flags = []
            include = bool(header)
            if not header:
                flags.append("odds label not matched to a subset")
            elif header not in headers:
                include = False
                flags.append(
                    f"no checklist subset '{header}' - set Source Header to one that exists"
                )
            elif p.get("loose"):
                include = False
                flags.append("label only loosely matches this subset - check Source Header")
            key = (header, name.lower())
            if include and key in seen_names:
                include = False
                flags.append("same parallel name already listed for this subset")
            if include:
                seen_names.add(key)
            if prior and run and prior[1] != run:
                flags.append(f"prior set had /{prior[1]}")
            if run and run >= 399:
                flags.append("large print run - verify")
            staged_parallels.append(
                {
                    "include": "Y" if include else "N",
                    "header": header,
                    "parallel": name,
                    "print_run": run,
                    "other_note": short_print_note(p["parallel"]),
                    "basis": basis,
                    "prior": f"/{prior[1]} ({prior[0]})" if prior else "",
                    "flags": "; ".join(flags),
                    "odds": {f: p["odds"].get(f) for f in formats},
                    "label": p.get("label", ""),
                }
            )
    staged_parallels.sort(
        key=lambda p: (
            p["header"] == "",
            headers.index(p["header"]) if p["header"] in headers else 0,
        )
    )

    card_counts = Counter(c["header"] for c in cards)
    par_counts = Counter(p["header"] for p in staged_parallels if p["header"])
    subsets = []
    for h in headers:
        name = vocab.subset(h)
        existing = master.subset_counts.get((set_name.lower(), name.lower()), 0) if master else 0
        subsets.append(
            {
                "include": "Y",
                "header": h,
                "category": smart_title(cat.get(h, "")),
                "subset": "Base" if subset_type(h) == "Base" else name,
                "type": subset_type(h),
                "cards": card_counts[h],
                "parallels": par_counts[h],
                "in_master": existing,
            }
        )
    return Staged(
        set_name=set_name,
        formats=formats,
        subsets=subsets,
        cards=cards,
        parallels=staged_parallels,
        qa=list(qa or []),
        sources=dict(sources or {}),
    )


# ----------------------------------------------------------------------------- review workbook
SUBSET_HEADERS = [
    "Include",
    "Source Header",
    "Category",
    "Subset Name",
    "Subset Type",
    "Cards",
    "Parallels",
    "Rows Already in Master",
]
CARD_HEADERS = ["Include", "Source Header", "Card Number", "Player", "Team", "Note", "Flags"]
PAR_HEADERS_HEAD = [
    "Include",
    "Source Header",
    "Parallel/Variety",
    "Print Run",
    "Other Note",
    "Print Run Basis",
    "Prior Set Print Run",
    "Flags",
]


def write_review(staged: Staged, out_path: str | Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", start_color="1F3864")
    edit_fill = PatternFill("solid", start_color="FFF2CC")  # estimated / needs a look
    flag_font = Font(color="C00000")
    grey = Font(color="808080", size=9)

    wb = Workbook()

    def sheet(title, headers, widths, first=False):
        ws = wb.active if first else wb.create_sheet(title)
        ws.title = title
        ws.append(headers)
        for i, w in enumerate(widths, start=1):
            c = ws.cell(row=1, column=i)
            c.font, c.fill = hdr_font, hdr_fill
            c.alignment = Alignment(wrap_text=True, vertical="center")
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
        return ws

    def yes_no(ws, col_letter, n):
        dv = DataValidation(type="list", formula1='"Y,N"', allow_blank=False)
        ws.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}{max(n + 1, 2)}")

    info = sheet("Info", ["Field", "Value"], [22, 80], first=True)
    info.append(["Set Name", staged.set_name])
    for k, v in staged.sources.items():
        info.append([k, v])
    info.append(["Box formats", ", ".join(staged.formats)])
    info.append(
        [
            "How to use",
            "Edit Set Name above, then the yellow-headed columns on each tab. Subsets: set "
            "Include to N to skip a whole subset; Subset Name / Subset Type apply to every "
            "card and parallel row from that Source Header. Checklist / Parallels: Include, "
            "values and notes per row. Shaded Print Run cells are estimates from the odds - "
            "check them. Then: shoebox checklist-import apply <this file>",
        ]
    )
    info["B" + str(info.max_row)].alignment = Alignment(wrap_text=True)
    info.row_dimensions[info.max_row].height = 75

    ws = sheet("Subsets", SUBSET_HEADERS, [8, 44, 16, 40, 12, 8, 10, 12])
    for s in staged.subsets:
        ws.append(
            [
                s["include"],
                s["header"],
                s["category"],
                s["subset"],
                s["type"],
                s["cards"],
                s["parallels"],
                s["in_master"] or None,
            ]
        )
    yes_no(ws, "A", len(staged.subsets))
    dv = DataValidation(type="list", formula1='"Base,Insert"', allow_blank=False)
    ws.add_data_validation(dv)
    dv.add(f"E2:E{max(len(staged.subsets) + 1, 2)}")
    ws.auto_filter.ref = ws.dimensions

    ws = sheet("Checklist", CARD_HEADERS, [8, 40, 12, 34, 34, 10, 16])
    for c in staged.cards:
        ws.append(
            [
                c["include"],
                c["header"],
                c["card_no"],
                c["player"],
                c["team"],
                c["note"] or None,
                c["flags"] or None,
            ]
        )
        ws.cell(row=ws.max_row, column=3).number_format = (
            "@" if isinstance(c["card_no"], str) else "General"
        )
        if c["flags"]:
            ws.cell(row=ws.max_row, column=7).font = flag_font
    yes_no(ws, "A", len(staged.cards))
    ws.auto_filter.ref = ws.dimensions

    odds_headers = [f"{f} Odds" for f in staged.formats]
    ws = sheet(
        "Parallels",
        PAR_HEADERS_HEAD + odds_headers + ["Label on Odds Sheet"],
        [8, 40, 32, 10, 10, 44, 18, 30] + [11] * len(odds_headers) + [50],
    )
    for p in staged.parallels:
        odds = []
        for f in staged.formats:
            v = p["odds"].get(f)
            pph = packs_per_hit(v)
            odds.append(
                int(round(pph)) if pph and pph >= 1 and float(pph).is_integer() else (v or None)
            )
        ws.append(
            [
                p["include"],
                p["header"] or None,
                p["parallel"],
                p["print_run"],
                p["other_note"] or None,
                p["basis"] or None,
                p["prior"] or None,
                p["flags"] or None,
            ]
            + odds
            + [p["label"]]
        )
        row = ws.max_row
        if p["print_run"] is not None and p["basis"].startswith("est."):
            ws.cell(row=row, column=4).fill = edit_fill
        if p["flags"]:
            ws.cell(row=row, column=8).font = flag_font
        for j in range(len(odds_headers)):
            c = ws.cell(row=row, column=len(PAR_HEADERS_HEAD) + 1 + j)
            if isinstance(c.value, int):
                c.number_format = '"1:"#,##0'
        ws.cell(row=row, column=ws.max_column).font = grey
    yes_no(ws, "A", len(staged.parallels))
    ws.auto_filter.ref = ws.dimensions

    ws = sheet("QA", ["Check", "Subset", "Detail"], [36, 44, 90])
    for row in staged.qa:
        ws.append(list(row))

    # Highlight the columns meant for editing.
    for title, cols in {
        "Subsets": ("A", "D", "E"),
        "Checklist": ("A", "C", "D", "E", "F"),
        "Parallels": ("A", "B", "C", "D", "E"),
        "Info": (),
    }.items():
        for col in cols:
            wb[title][f"{col}1"].fill = PatternFill("solid", start_color="BF8F00")
    wb.save(out_path)
    return out_path


def _yes(v) -> bool:
    return str(v or "").strip().lower() in {"y", "yes", "true", "1", "x"}


def _cell(v):
    if isinstance(v, str):
        v = _squash(v)
        return v or None
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


@dataclass
class Plan:
    set_name: str
    cards: list[list]  # CHECKLIST_COLUMNS order
    parallels: list[list]  # PARALLEL_COLUMNS order
    skipped_cards: int
    skipped_parallels: int
    problems: list[str]
    by_subset: Counter


def read_review(path: str | Path, master: MasterSnapshot) -> Plan:
    """Resolve the review workbook into master rows, minus rows the master has."""
    from openpyxl import load_workbook

    wb = load_workbook(str(path), data_only=True)
    problems: list[str] = []

    def table(title):
        rows = list(wb[title].iter_rows(values_only=True))
        hdr = [str(h or "").strip() for h in rows[0]]
        return [
            dict(zip(hdr, r, strict=False)) for r in rows[1:] if any(x not in (None, "") for x in r)
        ]

    info = {str(r["Field"]).strip(): r["Value"] for r in table("Info") if r.get("Field")}
    set_name = _squash(info.get("Set Name"))
    if not set_name:
        problems.append("Info!Set Name is blank")

    subsets = {}
    for r in table("Subsets"):
        header = _squash(r.get("Source Header"))
        name = _squash(r.get("Subset Name"))
        typ = _squash(r.get("Subset Type"))
        if not _yes(r.get("Include")):
            subsets[header] = None
            continue
        if not name:
            problems.append(f"Subsets: '{header}' has no Subset Name")
        if typ not in ("Base", "Insert"):
            problems.append(f"Subsets: '{header}' Subset Type must be Base or Insert, not {typ!r}")
        subsets[header] = (name, typ)

    cards, seen, skipped_c, by_subset = [], set(), 0, Counter()
    for i, r in enumerate(table("Checklist"), start=2):
        if not _yes(r.get("Include")):
            continue
        header = _squash(r.get("Source Header"))
        if header not in subsets:
            problems.append(
                f"Checklist row {i}: Source Header '{header}' is not on the Subsets tab"
            )
            continue
        if subsets[header] is None:
            continue
        name, typ = subsets[header]
        card = _cell(r.get("Card Number"))
        if isinstance(card, str):
            card = card_number_value(card)
        player = _cell(r.get("Player"))
        if card in (None, "") or not player:
            problems.append(f"Checklist row {i}: missing Card Number or Player")
            continue
        cid = checklist_id(set_name, name, card)
        if cid in seen:
            problems.append(f"Checklist row {i}: {name} #{card} appears twice in the import")
            continue
        seen.add(cid)
        if cid in master.checklist_ids:
            skipped_c += 1
            continue
        cards.append(
            [set_name, name, typ, card, player, _cell(r.get("Team")), _cell(r.get("Note"))]
        )
        by_subset[(name, "cards")] += 1

    pars, pseen, skipped_p = [], set(), 0
    for i, r in enumerate(table("Parallels"), start=2):
        if not _yes(r.get("Include")):
            continue
        header = _squash(r.get("Source Header"))
        if header not in subsets:
            problems.append(
                f"Parallels row {i}: Source Header '{header}' is not on the Subsets tab"
            )
            continue
        if subsets[header] is None:
            continue
        name = subsets[header][0]
        par = _cell(r.get("Parallel/Variety"))
        if not par:
            problems.append(f"Parallels row {i}: blank Parallel/Variety")
            continue
        run = _cell(r.get("Print Run"))
        if isinstance(run, str):
            run = int(run.lstrip("/")) if run.lstrip("/").isdigit() else run
        if run is not None and not (isinstance(run, int) and run > 0):
            problems.append(f"Parallels row {i}: Print Run {run!r} is not a whole number")
            continue
        pid = parallel_id(set_name, name, par)
        if pid in pseen:
            problems.append(f"Parallels row {i}: {name} / {par} appears twice in the import")
            continue
        pseen.add(pid)
        if pid in master.parallel_ids:
            skipped_p += 1
            continue
        pars.append([set_name, name, par, run, _cell(r.get("Other Note"))])
        by_subset[(name, "parallels")] += 1

    # Base first, then subsets A-Z, then natural card order / parallel name.
    def subset_key(name, typ):
        return (typ != "Base", name.lower())

    types = {v[0]: v[1] for v in subsets.values() if v}
    cards.sort(key=lambda c: (subset_key(c[1], c[2]), natural_key(c[3])))
    pars.sort(key=lambda p: (subset_key(p[1], types.get(p[1], "Insert")), p[2].lower()))
    return Plan(set_name, cards, pars, skipped_c, skipped_p, problems, by_subset)


def format_plan(plan: Plan, master: MasterSnapshot) -> str:
    lines = [
        f"Set: {plan.set_name}"
        + (
            f"  (already {master.set_counts[plan.set_name]} checklist rows in the master)"
            if master.set_counts.get(plan.set_name)
            else "  (new to the master)"
        ),
        f"Checklist: {len(plan.cards)} rows to add"
        + (f", {plan.skipped_cards} already present (skipped)" if plan.skipped_cards else ""),
        f"Parallels: {len(plan.parallels)} rows to add"
        + (
            f", {plan.skipped_parallels} already present (skipped)"
            if plan.skipped_parallels
            else ""
        ),
    ]
    names = list(OrderedDict.fromkeys([c[1] for c in plan.cards] + [p[1] for p in plan.parallels]))
    if names:
        w = max(len(n) for n in names)
        lines.append("")
        lines.append(f"  {'Subset':<{w}}  cards  parallels")
        for n in names:
            lines.append(
                f"  {n:<{w}}  {plan.by_subset[(n, 'cards')]:>5}  {plan.by_subset[(n, 'parallels')]:>9}"
            )
    if plan.problems:
        lines.append("")
        lines.append(f"{len(plan.problems)} problem(s) to fix in the review workbook first:")
        lines += [f"  - {p}" for p in plan.problems[:50]]
        if len(plan.problems) > 50:
            lines.append(f"  ... and {len(plan.problems) - 50} more")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- entry points
def default_master_path() -> Path:
    from shoebox.pipelines.sync_metadata import MASTER_DB_FILENAME
    from shoebox.settings import get_settings

    return Path(get_settings().paths.tools_dir) / MASTER_DB_FILENAME


def default_review_path(set_name: str) -> Path:
    from shoebox.settings import get_settings

    safe = re.sub(r"[^\w.-]+", "_", _squash(set_name)).strip("_")
    return Path(get_settings().paths.exports_dir) / "checklist_import" / f"{safe}.xlsx"


def prepare(
    *,
    set_name: str,
    checklist_pdf: str | None = None,
    odds_pdf: str | None = None,
    skill_xlsx: str | None = None,
    overrides_path: str | None = None,
    out: str | None = None,
    master_path: str | None = None,
    force: bool = False,
) -> Path:
    import json

    from shoebox.transforms.topps_checklist_pdf import load_sources

    out_path = Path(out) if out else default_review_path(set_name)
    if out_path.exists() and not force:
        raise SystemExit(
            f"{out_path} already exists (it may hold your edits); pass --force to overwrite"
        )

    overrides = json.loads(Path(overrides_path).read_text()) if overrides_path else None
    records, parallels, formats, qa, warnings = load_sources(
        checklist_pdf=checklist_pdf, odds_pdf=odds_pdf, skill_xlsx=skill_xlsx, overrides=overrides
    )
    if not records:
        raise SystemExit("No checklist rows were parsed - check the PDF layout")
    for w in warnings:
        logger.warning(w)

    mpath = Path(master_path) if master_path else default_master_path()
    master = load_master(mpath) if mpath.exists() else None
    if master is None:
        logger.warning("Master workbook %s not found; skipping vocabulary/duplicate checks", mpath)

    sources = {
        k: str(v)
        for k, v in (
            ("Checklist PDF", checklist_pdf),
            ("Odds PDF", odds_pdf),
            ("Skill workbook", skill_xlsx),
        )
        if v
    }
    sources["Prepared"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    staged = stage(records, parallels, formats, set_name, master, qa, sources)
    write_review(staged, out_path)
    print(summarize(staged, master))
    print(f"\nReview workbook: {out_path}")
    print(f"Next: edit it, then  shoebox checklist-import apply '{out_path}'")
    return out_path


def summarize(staged: Staged, master: MasterSnapshot | None) -> str:
    lines = [
        f"{staged.set_name}: {len(staged.subsets)} subsets, {len(staged.cards)} cards, {len(staged.parallels)} parallels"
    ]
    if master and master.set_counts.get(staged.set_name):
        lines.append(
            f"  NOTE: the master already has {master.set_counts[staged.set_name]} rows for this set; apply skips duplicates"
        )
    w = max((len(s["subset"]) for s in staged.subsets), default=10)
    for s in staged.subsets:
        est = sum(
            1 for p in staged.parallels if p["header"] == s["header"] and p["print_run"] is not None
        )
        lines.append(
            f"  {s['type']:<6} {s['subset']:<{w}}  {s['cards']:>4} cards  {s['parallels']:>3} parallels ({est} with print runs)"
            + (f"  [{s['in_master']} already in master]" if s["in_master"] else "")
        )
    unmatched = [p for p in staged.parallels if not p["header"]]
    if unmatched:
        lines.append(
            f"  {len(unmatched)} odds rows not matched to a subset (Include=N; set Source Header to use them)"
        )
    merged = sum(1 for c in staged.cards if c["flags"])
    if merged:
        lines.append(f"  {merged} combo cards merged into ' / ' rows")
    flagged = [p for p in staged.parallels if p["flags"] and p["header"]]
    if flagged:
        lines.append(f"  {len(flagged)} parallels flagged for a look (Flags column)")
    if staged.qa:
        lines.append(f"QA: {len(staged.qa)} findings (QA tab)")
        for c, s, d in staged.qa[:15]:
            lines.append(f"  [{c}] {s} :: {d}")
        if len(staged.qa) > 15:
            lines.append(f"  ... {len(staged.qa) - 15} more")
    return "\n".join(lines)


def apply(
    review: str,
    *,
    do_apply: bool = False,
    master_path: str | None = None,
    keep_open: bool = False,
) -> Plan:
    from shoebox.utils.excel_mac import ExcelWorkbook

    mpath = Path(master_path) if master_path else default_master_path()
    if not mpath.exists():
        raise SystemExit(f"Master workbook not found: {mpath}")
    master = load_master(mpath)
    plan = read_review(review, master)
    print(format_plan(plan, master))
    if plan.problems:
        raise SystemExit(1)
    if not plan.cards and not plan.parallels:
        print("\nNothing to add.")
        return plan
    if not do_apply:
        print("\nDry run - re-run with --apply to back up the master and append these rows.")
        return plan

    book = ExcelWorkbook(mpath)
    book.open()
    # Back up only once Excel confirms there are no unsaved edits, so the copy
    # on disk is the current workbook.
    backup_dir = mpath.parent / "backups"
    backup_dir.mkdir(exist_ok=True)
    backup = backup_dir / f"{mpath.stem}.{datetime.now():%Y%m%d-%H%M%S}{mpath.suffix}"
    shutil.copy2(mpath, backup)
    print(f"\nBacked up master to {backup}")
    try:
        if plan.cards:
            a, b = book.append_rows("Checklist", "Checklist", CHECKLIST_COLUMNS, plan.cards)
            print(f"Checklist: wrote rows {a}-{b}")
        if plan.parallels:
            a, b = book.append_rows("Parallels", "Parallels", PARALLEL_COLUMNS, plan.parallels)
            print(f"Parallels: wrote rows {a}-{b}")
        book.save()
        print(f"Saved {mpath.name}")
    except Exception:
        print(
            f"\nWrite failed part-way. {mpath.name} is still open in Excel and NOT saved; "
            f"close it without saving (or restore {backup}) before retrying."
        )
        raise
    if book.opened_here and not keep_open:
        book.close()

    # Re-read the saved file to confirm the rows landed.
    after = load_master(mpath)
    missing_c = [c for c in plan.cards if checklist_id(c[0], c[1], c[3]) not in after.checklist_ids]
    missing_p = [
        p for p in plan.parallels if parallel_id(p[0], p[1], p[2]) not in after.parallel_ids
    ]
    if missing_c or missing_p:
        raise SystemExit(
            f"Saved, but {len(missing_c)} checklist and {len(missing_p)} parallel rows aren't in "
            f"the file on disk; check {mpath.name} (backup: {backup})"
        )
    print("Verified on disk. Next: .venv/bin/shoebox sync-metadata")
    return plan

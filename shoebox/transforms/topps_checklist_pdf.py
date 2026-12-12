"""Parse Topps/Bowman checklist + odds PDFs (or the workbook the
``topps-checklist-to-excel`` skill makes from them) into plain records.

The PDF parsing is a port of that skill's ``convert.py`` so both produce the same
shapes:

* checklist record: ``{category, set, card_no, player, team, rookie, notes}``
  - ``set`` is the subset header printed in the PDF (e.g. ``AUTUMN ASCENSIONS``),
    not the product name.
  - dual/triple autographs come through as one record per player sharing a card #;
    ``shoebox.pipelines.checklist_import`` merges them.
* parallel record: ``{set, parallel, label, odds: {format: "1:263" | None}}``

``pdfplumber`` is an optional dependency (``pip install -e '.[checklist]'``); it is
only imported when a PDF is actually parsed, so reading the skill's workbook works
without it.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

MARKS = ("®", "™")
ODDS_VALUE_RE = re.compile(r"^(\d[\d,]*\s*:\s*\d[\d,]*|-|–|—)$")


def _pdfplumber():
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - depends on the local install
        raise SystemExit(
            "Parsing PDFs needs pdfplumber: .venv/bin/pip install -e '.[checklist]' "
            "(or pass the skill's workbook with --from-xlsx instead)."
        ) from exc
    return pdfplumber


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ----------------------------------------------------------------------------- helpers
def cluster_lines(words, tol=3.0):
    """Group words into visual lines. Tolerance absorbs small baseline shifts
    (e.g. a superscript ® sits ~1pt off the team name's baseline)."""
    words = sorted(words, key=lambda w: (w["top"], w["x0"]))
    lines, cur, cur_top = [], [], None
    for w in words:
        if cur and abs(w["top"] - cur_top) > tol:
            lines.append(cur)
            cur = []
        if not cur:
            cur_top = w["top"]
        cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def merge_chunks(line_words):
    """Turn a line's words into cell-like chunks, gluing ®/™ onto the previous chunk."""
    chunks = []
    for w in sorted(line_words, key=lambda w: w["x0"]):
        t = w["text"].strip()
        if not t:
            continue
        if chunks and all(ch in MARKS for ch in t):
            chunks[-1]["text"] += t
            chunks[-1]["x1"] = max(chunks[-1]["x1"], w["x1"])
        else:
            chunks.append({"text": t, "x0": w["x0"], "x1": w["x1"]})
    return chunks


def _mode(values):
    return Counter(round(v, 0) for v in values).most_common(1)[0][0] if values else None


def _strip_marks(text: str) -> str:
    for m in MARKS:
        text = text.replace(m, "")
    return _squash(text)


# ----------------------------------------------------------------------------- checklist
def parse_checklist(path: str | Path):
    """Return ``(records, warnings)`` for a Topps checklist PDF."""
    pdfplumber = _pdfplumber()
    page_lines = []
    with pdfplumber.open(str(path)) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(keep_blank_chars=True, x_tolerance=1.5)
            for ln in cluster_lines(words):
                ch = merge_chunks(ln)
                if ch:
                    page_lines.append((pno, ch))

    # Learn column anchors (left edges) from multi-cell lines: player, team, flag.
    player_x = _mode([c[1]["x0"] for _, c in page_lines if len(c) >= 2])
    team_x = _mode([c[2]["x0"] for _, c in page_lines if len(c) >= 3])
    flag_x = _mode([c[3]["x0"] for _, c in page_lines if len(c) >= 4])

    items, warnings = [], []
    for pno, ch in page_lines:
        if len(ch) == 1:
            t = ch[0]["text"]
            # Section/set headers are ALL CAPS single cells; the Topps disclaimer and
            # page furniture are mixed case, so they fall through and are ignored.
            if re.search(r"[A-Z]", t) and t == t.upper() and not ODDS_VALUE_RE.match(t):
                items.append(("header", _squash(t)))
            continue
        cols = {"card": [], "player": [], "team": [], "flag": []}
        for c in ch:
            x = c["x0"]
            if player_x is None or x < player_x - 2:
                key = "card"
            elif team_x is None or x < team_x - 2:
                key = "player"
            elif flag_x is None or x < flag_x - 2:
                key = "team"
            else:
                key = "flag"
            cols[key].append(c["text"])
        rec = {k: _squash(" ".join(v)) for k, v in cols.items()}
        if not rec["card"] or not rec["player"]:
            warnings.append(f"p{pno}: could not parse line {[c['text'] for c in ch]}")
            continue
        rec["page"] = pno
        items.append(("card", rec))

    # A header immediately followed by another header is a top-level category
    # (BASE / INSERT / AUTOGRAPH); otherwise it names the set for the rows below it.
    records, category, set_name = [], None, None
    for i, (kind, val) in enumerate(items):
        if kind == "header":
            nxt = items[i + 1][0] if i + 1 < len(items) else None
            if nxt == "header":
                category = val
            else:
                set_name = val
            continue
        if set_name is None:
            warnings.append(f"p{val['page']}: card before any set header: {val}")
        records.append(
            _record(
                category or "", set_name or "", val["card"], val["player"], val["team"], val["flag"]
            )
        )
    return records, warnings


def _record(category, set_name, card_no, player, team, flag):
    flag = flag or ""
    rookie = bool(re.search(r"\b(rookie|rc)\b", flag, re.I))
    notes = re.sub(r"\b(rookie|rc)\b", "", flag, flags=re.I).strip(" ,;/")
    return {
        "category": _squash(category),
        "set": _squash(set_name),
        "card_no": _squash(str(card_no)),
        "player": _squash(str(player)),
        "team": _strip_marks(str(team or "")),
        "rookie": "RC" if rookie else "",
        "notes": notes,
    }


# ----------------------------------------------------------------------------- odds
def parse_odds(path: str | Path):
    """Return ``(rows, formats, warnings)`` for a Topps odds PDF."""
    pdfplumber = _pdfplumber()
    rows, formats, warnings = [], None, []
    with pdfplumber.open(str(path)) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(keep_blank_chars=True, x_tolerance=1.5)
            lines = cluster_lines(words)
            header_i = None
            for i, ln in enumerate(lines):
                ws = sorted(ln, key=lambda w: w["x0"])
                if (
                    ws[0]["text"].strip().lower() in ("card", "card name", "subset")
                    and len(ws) >= 2
                ):
                    header_i = i
                    page_formats = [(w["text"].strip(), w["x0"], w["x1"]) for w in ws[1:]]
                    break
            if header_i is None:
                warnings.append(f"odds p{pno}: no 'Card' header row found; page skipped")
                continue
            if formats is None:
                formats = [f[0] for f in page_formats]
            prev = None
            for ln in lines[header_i + 1 :]:
                ws = sorted(ln, key=lambda w: w["x0"])
                label = _squash(
                    " ".join(
                        w["text"].strip() for w in ws if not ODDS_VALUE_RE.match(w["text"].strip())
                    )
                )
                if not label:
                    continue
                if prev is not None and not any(ODDS_VALUE_RE.match(w["text"].strip()) for w in ws):
                    # A long label wraps onto a line with no odds ("... PURPLE GEOMETRIC"
                    # / "REFRACTOR"): every real row has a value or "-" per format.
                    prev["label"] = _squash(prev["label"] + " " + label)
                    continue
                rec = {"label": label, "page": pno, "odds": {f: None for f in formats}}
                for w in ws:
                    t = w["text"].strip()
                    if not ODDS_VALUE_RE.match(t):
                        continue
                    # Values are right-aligned under their header; fall back to centers.
                    name, _, x1 = min(page_formats, key=lambda f: abs(f[2] - w["x1"]))
                    if abs(x1 - w["x1"]) > 15:
                        cx = (w["x0"] + w["x1"]) / 2
                        name = min(page_formats, key=lambda f: abs((f[1] + f[2]) / 2 - cx))[0]
                    rec["odds"][name] = None if t in "-–—" else t.replace(" ", "")
                rows.append(rec)
                prev = rec
    return rows, formats or [], warnings


def packs_per_hit(value) -> float | None:
    """``"1:1,944"`` / ``1944`` -> 1944.0; ``"3:1"`` -> 0.333 (three hits per pack)."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        return float(value) if value > 0 else None
    text = str(value).replace(",", "").replace(" ", "")
    if ":" not in text:
        try:
            v = float(text)
        except ValueError:
            return None
        return v if v > 0 else None
    a, _, b = text.partition(":")
    try:
        a_f, b_f = float(a), float(b)
    except ValueError:
        return None
    return b_f / a_f if a_f > 0 and b_f > 0 else None


# ----------------------------------------------------------------------------- mapping
def _stem(t):
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


def _tokens_with_spans(s):
    return [(_stem(m.group(0).lower()), m.end()) for m in re.finditer(r"[A-Za-z0-9&']+", s)]


def map_parallels(odds_rows, set_names, overrides=None):
    """Match each odds label to the checklist set whose (singular/plural-normalized)
    name is the longest token prefix of the label; the rest of the label is the
    parallel name. Returns ``(rows, unmatched_labels, loose_matches)``."""
    overrides = {k.lower(): v for k, v in (overrides or {}).items()}
    set_toks = {s: [t for t, _ in _tokens_with_spans(s)] for s in set_names}
    out, unmatched, fuzzy = [], [], []
    for r in odds_rows:
        label = r["label"]
        toks = _tokens_with_spans(label)
        tl = [t for t, _ in toks]
        best, rest, loose = None, None, False

        for pref, target in overrides.items():
            if label.lower().startswith(pref) and (best is None or len(pref) > len(best[1])):
                best, rest = (target, pref), label[len(pref) :]
        if best:
            best = best[0]
        else:
            n_best = 0
            for s, st in set_toks.items():
                if st and tl[: len(st)] == st and len(st) > n_best:
                    best, n_best = s, len(st)
            if best:
                rest = label[toks[n_best - 1][1] :]
            else:
                # Fallback: all set tokens present somewhere in the label (any order).
                cands = [(len(st), s) for s, st in set_toks.items() if st and set(st) <= set(tl)]
                if cands:
                    _, best = max(cands)
                    st = set(set_toks[best])
                    rest = " ".join(
                        m.group(0)
                        for m in re.finditer(r"[A-Za-z0-9&',-]+", label)
                        if _stem(m.group(0).lower().strip(",-")) not in st
                    )
                    fuzzy.append((label, best))
                    loose = True
        if not best:
            unmatched.append(label)
            out.append({**r, "set": "", "parallel": label})
            continue
        rest = rest.strip(" -,")
        if not rest:
            rest = "Base"
        elif rest.lower().startswith("base ") and len(rest) > 5:
            rest = rest[5:].strip()  # "Chrome Prospects Base Mini-Diamond Refractor"
        out.append({**r, "set": best, "parallel": rest, "loose": loose})
    return out, unmatched, fuzzy


# ----------------------------------------------------------------------------- QA
def _num_parts(card_no):
    m = re.match(r"^(.*?)(\d+)$", card_no)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def _alpha_prefix(card_no):
    m = re.match(r"^([A-Za-z0-9]+)-", card_no)
    return m.group(1) if m else None


def qa_checks(records, parallels, set_names, unmatched=(), fuzzy=()):
    """Checklist sanity checks from the skill: ``[(check, set, detail), ...]``."""
    issues = []
    by_set = defaultdict(list)
    for r in records:
        by_set[r["set"]].append(r)

    for s in set_names:
        rows = by_set[s]
        counts = Counter(r["card_no"] for r in rows)
        # Duplicate numbers (skip dual/triple sets where every number is shared).
        if not all(c >= 2 for c in counts.values()):
            for cn, c in counts.items():
                if c > 1:
                    who = ", ".join(r["player"] for r in rows if r["card_no"] == cn)
                    issues.append(("Duplicate card #", s, f"#{cn} appears {c}x ({who})"))
        groups = defaultdict(set)
        for r in rows:
            p, n = _num_parts(r["card_no"])
            if p is not None:
                groups[p].add(n)
        for p, nums in groups.items():
            if len(nums) < 5:
                continue
            missing = sorted(set(range(1, max(nums) + 1)) - nums)
            if missing and len(missing) <= max(3, 0.05 * max(nums)):
                issues.append(("Missing card #", s, ", ".join(f"{p}{m}" for m in missing)))
        prefs = Counter(_alpha_prefix(r["card_no"]) for r in rows if _alpha_prefix(r["card_no"]))
        if prefs:
            dom, dom_n = prefs.most_common(1)[0]
            if dom_n / sum(prefs.values()) >= 0.9:
                for r in rows:
                    p = _alpha_prefix(r["card_no"])
                    if (
                        p
                        and p != dom
                        and len(p) == len(dom)
                        and SequenceMatcher(None, p, dom).ratio() >= 0.6
                    ):
                        issues.append(
                            (
                                "Card # prefix looks like a typo",
                                s,
                                f"{r['card_no']} {r['player']} (set otherwise uses {dom}-)",
                            )
                        )

    # Paired sets (e.g. paper base vs chrome base) that disagree at a few numbers.
    num_maps = {}
    for s in set_names:
        m = defaultdict(set)
        for r in by_set[s]:
            _, n = _num_parts(r["card_no"])
            if n is not None:
                m[n].add(r["player"].lower())
        if len(m) >= 10:
            num_maps[s] = m
    names = list(num_maps)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            ma, mb = num_maps[a], num_maps[b]
            common = set(ma) & set(mb)
            if len(common) < 0.8 * max(len(ma), len(mb)):
                continue
            diff = [n for n in sorted(common) if not (ma[n] & mb[n])]
            if diff and len(diff) <= 0.15 * len(common):
                for n in diff:
                    pa = next(r["player"] for r in by_set[a] if _num_parts(r["card_no"])[1] == n)
                    pb = next(r["player"] for r in by_set[b] if _num_parts(r["card_no"])[1] == n)
                    issues.append(("Sets disagree on player", f"{a} vs {b}", f"#{n}: {pa} vs {pb}"))

    # Near-identical player spellings (hurts eBay search/matching).
    players = defaultdict(set)
    for r in records:
        players[r["player"]].add(r["set"])
    plist = sorted(players)
    for i, a in enumerate(plist):
        for b in plist[i + 1 :]:
            if a[:2].lower() != b[:2].lower() or abs(len(a) - len(b)) > 2:
                continue
            if a.split()[-1][:2].lower() != b.split()[-1][:2].lower():
                continue
            if SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.92:
                sb = sorted(players[b])
                issues.append(
                    (
                        "Possible name misspelling",
                        "",
                        f"'{a}' ({len(players[a])} sets) vs '{b}' ({len(sb)} sets: "
                        f"{', '.join(sb[:3])}{'...' if len(sb) > 3 else ''})",
                    )
                )

    if parallels is not None:
        mapped = {p["set"] for p in parallels if p["set"]}
        for s in set_names:
            if s not in mapped:
                issues.append(("Set has no parallels on odds sheet", s, ""))
        for lbl in unmatched:
            issues.append(("Odds label not matched to a set", "", lbl))
        for lbl, s in fuzzy:
            issues.append(("Odds label matched loosely (verify)", s, lbl))
    return issues


# ----------------------------------------------------------------------------- skill workbook
def read_skill_workbook(path: str | Path):
    """Read the ``Checklist`` / ``Parallels`` tabs the skill writes.

    Returns ``(records, parallels, formats)``; ``parallels`` is ``None`` when the
    workbook has no Parallels tab (the skill was run without an odds PDF).
    """
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb["Checklist"]
        rows = ws.iter_rows(values_only=True)
        header = [str(h or "").strip() for h in next(rows)]
        col = {h: i for i, h in enumerate(header)}

        def get(r, name):
            i = col.get(name)
            return r[i] if i is not None and i < len(r) else None

        records = []
        for r in rows:
            if get(r, "Card #") in (None, "") or get(r, "Player") in (None, ""):
                continue
            records.append(
                _record(
                    get(r, "Category") or "",
                    get(r, "Set Name") or "",
                    get(r, "Card #"),
                    get(r, "Player"),
                    get(r, "Team / School") or get(r, "Team") or "",
                    " ".join(str(x) for x in (get(r, "Rookie"), get(r, "Notes")) if x),
                )
            )

        parallels, formats = None, []
        if "Parallels" in wb.sheetnames:
            ps = wb["Parallels"]
            prow = ps.iter_rows(values_only=True)
            pheader = [str(h or "").strip() for h in next(prow)]
            pcol = {h: i for i, h in enumerate(pheader)}
            formats = [h[: -len(" Odds")] for h in pheader if h.endswith(" Odds")]
            parallels = []
            for r in prow:
                label = r[pcol["Label on Odds Sheet"]] if "Label on Odds Sheet" in pcol else None
                name = r[pcol["Parallel Name"]] if "Parallel Name" in pcol else None
                if not label and not name:
                    continue  # blank spacer / footnote rows
                if not name:
                    continue
                set_name = _squash(str(r[pcol["Set Name"]] or ""))
                label = _squash(str(label or name))
                set_toks = [t for t, _ in _tokens_with_spans(set_name)]
                label_toks = [t for t, _ in _tokens_with_spans(label)]
                parallels.append(
                    {
                        "set": set_name,
                        "parallel": _squash(str(name)),
                        "label": label,
                        "odds": {f: r[pcol[f"{f} Odds"]] for f in formats},
                        # the skill's "matched loosely": set name isn't the label's prefix
                        "loose": bool(set_toks) and label_toks[: len(set_toks)] != set_toks,
                    }
                )
        return records, parallels, formats
    finally:
        wb.close()


def load_sources(
    *,
    checklist_pdf: str | Path | None = None,
    odds_pdf: str | Path | None = None,
    skill_xlsx: str | Path | None = None,
    overrides: dict | None = None,
):
    """Parse whichever inputs were given into ``(records, parallels, formats, qa, warnings)``."""
    warnings: list[str] = []
    unmatched, fuzzy = [], []
    if skill_xlsx:
        records, parallels, formats = read_skill_workbook(skill_xlsx)
        set_names = list(dict.fromkeys(r["set"] for r in records))
        if parallels is not None:
            unmatched = [p["label"] for p in parallels if not p["set"]]
            fuzzy = [(p["label"], p["set"]) for p in parallels if p["set"] and p.get("loose")]
    else:
        if not checklist_pdf:
            raise ValueError("Pass a checklist PDF or the skill's workbook")
        records, cw = parse_checklist(checklist_pdf)
        warnings += cw
        set_names = list(dict.fromkeys(r["set"] for r in records))
        parallels, formats = None, []
        if odds_pdf:
            odds_rows, formats, ow = parse_odds(odds_pdf)
            warnings += ow
            parallels, unmatched, fuzzy = map_parallels(odds_rows, set_names, overrides)
    qa = qa_checks(records, parallels, set_names, unmatched, fuzzy)
    return records, parallels, formats, qa, warnings

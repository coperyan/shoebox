from __future__ import annotations

from contextlib import contextmanager

import pytest

from shoebox.pipelines import checklist_import as ci
from shoebox.transforms import topps_checklist_pdf as tpdf
from shoebox.utils.excel_mac import as_literal, column_letter

FORMATS = ["HOBBY", "JUMBO", "BREAKER DELIGHT", "MEGA BOX", "VALUE BOX", "FIRST DAY ISSUE"]


def odds(*values):
    return dict(zip(FORMATS, values, strict=True))


def par(name, *values, subset="BASE", **extra):
    return {
        "set": subset,
        "parallel": name,
        "label": f"{subset} {name}",
        "odds": odds(*values),
        **extra,
    }


# Real rows from the 2026 Topps Chrome Update odds sheet (base set).
BASE_ODDS = [
    par("REFRACTOR", "1:3", "1:1", "3:1", "1:2", "1:2", "1:1"),
    par("NEGATIVE REFRACTOR", "1:28", None, None, None, None, None),
    par("PINK REFRACTOR", "1:104", "1:101", "1:5", "1:236", "1:1,018", "1:76"),
    par("AQUA REFRACTOR", "1:131", "1:127", "1:6", "1:296", "1:1,279", "1:95"),
    par("GREEN REFRACTOR", "1:263", "1:255", "1:12", "1:595", "1:2,571", "1:191"),
    par("GOLD REFRACTOR", "1:521", "1:505", "1:23", "1:1,178", "1:5,091", "1:378"),
    par("ORANGE REFRACTOR", "1:1,043", "1:1,010", "1:47", "1:2,357", "1:10,184", "1:756"),
    par("BLACK REFRACTOR", "1:2,607", "1:2,524", "1:117", "1:5,892", "1:25,454", "1:1,890"),
    par("RED REFRACTOR", "1:5,219", "1:5,054", "1:234", "1:11,797", "1:50,961", "1:3,784"),
    par("SUPERFRACTOR", "1:26,206", "1:25,375", "1:1,173", "1:59,230", "1:255,865", "1:19,000"),
    # Value-box-only ladder: consistent ratios but its own scale (really /199, /99, /10).
    par("AQUA RAYWAVE REFRACTOR", None, None, None, None, "1:102", None),
    par("GREEN RAYWAVE REFRACTOR", None, None, None, None, "1:206", None),
    par("BLACK RAYWAVE REFRACTOR", None, None, None, None, "1:2,036", None),
    # Mega-only X-Fractors (really /150 /50 /10 by their own scale).
    par("BLUE X-FRACTOR", None, None, None, "1:75", None, None),
    par("GOLD X-FRACTOR", None, None, None, "1:224", None, None),
    par("BLACK X-FRACTOR", None, None, None, "1:1,120", None, None),
]


# ----------------------------------------------------------------------------- naming
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("BASE", "Base"),
        ("ALL STAR GAME SUPER SHORT PRINTS", "All Star Game Super Short Prints"),
        ("BASE 75TH ANNIVERSARY REFRACTOR", "Base 75th Anniversary Refractor"),
        ("X-FRACTOR", "X-Fractor"),
        ("MLB DEBUT PATCH AUTOGRAPHS", "MLB Debut Patch Autographs"),
        ("1991  TOPPS CHROME AUTOGRAPHS", "1991 Topps Chrome Autographs"),
        ("AQUA/PINK LAVA LAMP", "Aqua/Pink Lava Lamp"),
        ("O'NEIL CRUZ", "O'Neil Cruz"),
    ],
)
def test_smart_title(raw, expected):
    assert ci.smart_title(raw) == expected


def test_vocabulary_reuses_master_spellings():
    vocab = ci.Vocabulary(
        subset_names=[
            "Past To Present",
            "Past To Present",
            "1991 Topps Baseball Chrome Autographs",
        ],
        parallel_names=[
            "Red White and Blue Refractor",
            "Aqua RayWave Refractor",
            "Yellow RayWave Refractor",
            "Raywave Refractor",
            "Gold Refractor",
        ],
    )
    assert vocab.subset("PAST TO PRESENT") == "Past To Present"
    assert vocab.subset("WILD STYLE") == "Wild Style"
    assert vocab.parallel("RED WHITE AND BLUE REFRACTOR") == "Red White and Blue Refractor"
    # Token-level: the master mostly writes RayWave, so a new color follows suit.
    assert vocab.parallel("PURPLE RAYWAVE REFRACTOR") == "Purple RayWave Refractor"
    assert vocab.parallel("ORANGE REFRACTOR") == "Orange Refractor"


def test_card_numbers_and_sorting():
    assert ci.card_number_value("5") == 5
    assert ci.card_number_value("USC1") == "USC1"
    assert ci.card_number_value("007") == "007"
    assert sorted(["USC10", "USC2", "USC1"], key=ci.natural_key) == ["USC1", "USC2", "USC10"]


def test_short_print_note():
    assert ci.short_print_note("ALL STAR GAME SUPER SHORT PRINTS") == "SSP"
    assert ci.short_print_note("ROOKIE SHORT PRINT VARIATIONS") == "SP"
    assert ci.short_print_note("IMAGE VARIATION") == ""


# ----------------------------------------------------------------------------- odds math
def test_packs_per_hit():
    assert tpdf.packs_per_hit("1:1,944") == 1944
    assert tpdf.packs_per_hit("3:1") == pytest.approx(1 / 3)
    assert tpdf.packs_per_hit(263) == 263
    assert tpdf.packs_per_hit(None) is None
    assert tpdf.packs_per_hit("-") is None


def test_estimate_print_runs_base_ladder():
    est = dict(
        zip(
            (p["parallel"] for p in BASE_ODDS),
            ci.estimate_print_runs(BASE_ODDS, FORMATS),
            strict=True,
        )
    )
    runs = {name: run for name, (run, _) in est.items()}
    assert runs["PINK REFRACTOR"] == 250
    assert runs["AQUA REFRACTOR"] == 199
    assert runs["GREEN REFRACTOR"] == 99
    assert runs["GOLD REFRACTOR"] == 50
    assert runs["ORANGE REFRACTOR"] == 25
    assert runs["BLACK REFRACTOR"] == 10
    assert runs["RED REFRACTOR"] == 5
    assert runs["SUPERFRACTOR"] == 1
    # Unnumbered and format-exclusive parallels stay blank for a human.
    for name in (
        "REFRACTOR",
        "NEGATIVE REFRACTOR",
        "AQUA RAYWAVE REFRACTOR",
        "GREEN RAYWAVE REFRACTOR",
        "BLACK RAYWAVE REFRACTOR",
        "BLUE X-FRACTOR",
        "GOLD X-FRACTOR",
        "BLACK X-FRACTOR",
    ):
        assert runs[name] is None, (name, est[name])
    assert "agree" in est["GREEN REFRACTOR"][1]


def test_estimate_needs_a_one_of_one_anchor():
    no_anchor = [p for p in BASE_ODDS if p["parallel"] != "SUPERFRACTOR"]
    assert all(run is None for run, _ in ci.estimate_print_runs(no_anchor, FORMATS))


def test_estimate_single_format_subset():
    # An insert that only ships in one box type can still be estimated.
    rows = [
        par("GREEN REFRACTOR", None, None, None, "1:2,057", None, None, subset="X"),
        par("GOLD REFRACTOR", None, None, None, "1:4,071", None, None, subset="X"),
        par("ORANGE REFRACTOR", None, None, None, "1:8,185", None, None, subset="X"),
        par("SUPERFRACTOR", None, None, None, "1:203,000", None, None, subset="X"),
    ]
    runs = [r for r, _ in ci.estimate_print_runs(rows, FORMATS)]
    assert runs == [99, 50, 25, 1]


# ----------------------------------------------------------------------------- mapping
def test_map_parallels_prefix_and_loose():
    rows = [
        {"label": "BASE GOLD REFRACTOR", "odds": {}},
        {"label": "AUTUMN ASCENSIONS", "odds": {}},
        {"label": "RETAIL ROOKIE AUTOGRAPHS REFRACTOR", "odds": {}},
        {"label": "MLB DEBUT PATCH REDEMPTION CARDS", "odds": {}},
    ]
    out, unmatched, fuzzy = tpdf.map_parallels(
        rows, ["BASE", "AUTUMN ASCENSIONS", "ROOKIE AUTOGRAPHS"]
    )
    assert [(o["set"], o["parallel"]) for o in out] == [
        ("BASE", "GOLD REFRACTOR"),
        ("AUTUMN ASCENSIONS", "Base"),
        ("ROOKIE AUTOGRAPHS", "RETAIL REFRACTOR"),
        ("", "MLB DEBUT PATCH REDEMPTION CARDS"),
    ]
    assert out[2]["loose"] and not out[0]["loose"]
    assert unmatched == ["MLB DEBUT PATCH REDEMPTION CARDS"]
    assert fuzzy == [("RETAIL ROOKIE AUTOGRAPHS REFRACTOR", "ROOKIE AUTOGRAPHS")]


def _word(text, x0, top):
    return {"text": text, "x0": x0, "x1": x0 + 6 * len(text), "top": top}


@contextmanager
def _fake_pdf(pages):
    class Page:
        def __init__(self, words):
            self.words = words

        def extract_words(self, **_):
            return self.words

    class PDF:
        def __init__(self):
            self.pages = [Page(w) for w in pages]

    yield PDF()


def test_parse_odds_joins_wrapped_labels(monkeypatch):
    words = [
        _word("Card", 10, 10), _word("HOBBY", 300, 10), _word("JUMBO", 400, 10),
        _word("BASE PURPLE GEOMETRIC", 10, 30), _word("-", 330 - 6, 30), _word("1:13", 430 - 24, 30),
        _word("REFRACTOR", 10, 42),
        _word("BASE GOLD REFRACTOR", 10, 60), _word("1:521", 330 - 30, 60), _word("1:505", 430 - 30, 60),
    ]  # fmt: skip

    class Fake:
        @staticmethod
        def open(_):
            return _fake_pdf([words])

    monkeypatch.setattr(tpdf, "_pdfplumber", lambda: Fake)
    rows, formats, warnings = tpdf.parse_odds("x.pdf")
    assert formats == ["HOBBY", "JUMBO"]
    assert [r["label"] for r in rows] == ["BASE PURPLE GEOMETRIC REFRACTOR", "BASE GOLD REFRACTOR"]
    assert rows[0]["odds"] == {"HOBBY": None, "JUMBO": "1:13"}
    assert rows[1]["odds"] == {"HOBBY": "1:521", "JUMBO": "1:505"}
    assert warnings == []


# ----------------------------------------------------------------------------- staging + review
def rec(header, card, player, team, rookie="", category="INSERT"):
    return {
        "category": category,
        "set": header,
        "card_no": card,
        "player": player,
        "team": team,
        "rookie": rookie,
        "notes": "",
    }


RECORDS = [
    rec("BASE", "USC1", "Munetaka Murakami", "Chicago White Sox", "RC", "BASE"),
    rec("BASE", "USC2", "Sonny Gray", "Boston Red Sox", category="BASE"),
    rec("DUAL AUTOGRAPHS", "DA-AO", "Ronald Acuña Jr.", "Atlanta Braves", category="AUTOGRAPH"),
    rec("DUAL AUTOGRAPHS", "DA-AO", "Matt Olson", "Atlanta Braves", category="AUTOGRAPH"),
    rec("DUAL AUTOGRAPHS", "DA-KS", "Kevin McGonigle", "Detroit Tigers", "RC", "AUTOGRAPH"),
    rec("DUAL AUTOGRAPHS", "DA-KS", "Juan Soto", "New York Mets", category="AUTOGRAPH"),
    rec("ALL STAR GAME SUPER SHORT PRINTS", "1", "Cal Raleigh", "Seattle Mariners"),
]


def master_snapshot(**kw):
    snap = ci.MasterSnapshot(path=None)  # type: ignore[arg-type]
    snap.vocab = ci.Vocabulary(["Base"], ["Gold Refractor"])
    for k, v in kw.items():
        setattr(snap, k, v)
    return snap


def test_stage_maps_master_columns():
    parallels = [
        par("Base", None, None, None, None, None, None, subset="ALL STAR GAME SUPER SHORT PRINTS"),
        par("GOLD REFRACTOR", *[None] * 6),
        par("REFRACTOR", *[None] * 6, subset="DUAL AUTOGRAPHS", loose=True),
        par("GOLD REFRACTOR", *[None] * 6),  # duplicate name in the same subset
        {"set": "", "parallel": "MLB DEBUT PATCH REDEMPTION CARDS", "label": "x", "odds": {}},
    ]
    staged = ci.stage(RECORDS, parallels, FORMATS, "2026 Topps Chrome Update", master_snapshot())

    assert [(s["header"], s["subset"], s["type"]) for s in staged.subsets] == [
        ("BASE", "Base", "Base"),
        ("DUAL AUTOGRAPHS", "Dual Autographs", "Insert"),
        ("ALL STAR GAME SUPER SHORT PRINTS", "All Star Game Super Short Prints", "Insert"),
    ]
    cards = {(c["header"], c["card_no"]): c for c in staged.cards}
    assert cards[("BASE", "USC1")]["note"] == "RC"
    assert cards[("DUAL AUTOGRAPHS", "DA-AO")]["player"] == "Ronald Acuña Jr. / Matt Olson"
    assert cards[("DUAL AUTOGRAPHS", "DA-AO")]["team"] == "Atlanta Braves"  # same team once
    assert cards[("DUAL AUTOGRAPHS", "DA-KS")]["team"] == "Detroit Tigers / New York Mets"
    assert cards[("DUAL AUTOGRAPHS", "DA-KS")]["note"] == "RC"
    assert cards[("DUAL AUTOGRAPHS", "DA-KS")]["flags"] == "merged 2 rows"
    assert cards[("ALL STAR GAME SUPER SHORT PRINTS", 1)]["note"] == "SSP"
    assert len(staged.cards) == 5

    # "Base" odds row of an insert isn't a parallel.
    assert [(p["header"], p["parallel"], p["include"]) for p in staged.parallels] == [
        ("BASE", "Gold Refractor", "Y"),
        ("BASE", "Gold Refractor", "N"),
        ("DUAL AUTOGRAPHS", "Refractor", "N"),
        ("", "MLB Debut Patch Redemption Cards", "N"),
    ]


def test_review_roundtrip_with_edits(tmp_path):
    staged = ci.stage(
        RECORDS,
        [par("GOLD REFRACTOR", *[None] * 6), par("RED REFRACTOR", *[None] * 6)],
        FORMATS,
        "2026 Topps Chrome Update",
        master_snapshot(),
    )
    path = ci.write_review(staged, tmp_path / "review.xlsx")

    from openpyxl import load_workbook

    wb = load_workbook(path)
    subsets = wb["Subsets"]
    for row in subsets.iter_rows(min_row=2):
        if row[1].value == "ALL STAR GAME SUPER SHORT PRINTS":
            row[0].value = "N"  # drop a whole subset
        if row[1].value == "DUAL AUTOGRAPHS":
            row[3].value = "Dual Autos"  # rename once, applies to all its rows
    for row in wb["Parallels"].iter_rows(min_row=2):
        if row[2].value == "Gold Refractor":
            row[3].value = 50
        if row[2].value == "Red Refractor":
            row[3].value = "/5"
    wb.save(path)

    existing = ci.checklist_id("2026 Topps Chrome Update", "Base", "USC2")
    master = master_snapshot(checklist_ids={existing})
    plan = ci.read_review(path, master)

    assert plan.problems == []
    assert plan.skipped_cards == 1
    assert plan.cards == [
        ["2026 Topps Chrome Update", "Base", "Base", "USC1", "Munetaka Murakami", "Chicago White Sox", "RC"],
        ["2026 Topps Chrome Update", "Dual Autos", "Insert", "DA-AO", "Ronald Acuña Jr. / Matt Olson", "Atlanta Braves", None],
        ["2026 Topps Chrome Update", "Dual Autos", "Insert", "DA-KS", "Kevin McGonigle / Juan Soto", "Detroit Tigers / New York Mets", "RC"],
    ]  # fmt: skip
    assert plan.parallels == [
        ["2026 Topps Chrome Update", "Base", "Gold Refractor", 50, None],
        ["2026 Topps Chrome Update", "Base", "Red Refractor", 5, None],
    ]
    assert "Dual Autos" in ci.format_plan(plan, master)


def test_review_reports_problems(tmp_path):
    staged = ci.stage(
        RECORDS, [par("GOLD REFRACTOR", *[None] * 6)], FORMATS, "S", master_snapshot()
    )
    path = ci.write_review(staged, tmp_path / "review.xlsx")

    from openpyxl import load_workbook

    wb = load_workbook(path)
    wb["Parallels"]["D2"] = "fifty"
    wb["Subsets"]["E2"] = "Parallel"
    wb.save(path)
    plan = ci.read_review(path, master_snapshot())
    assert any("Print Run 'fifty'" in p for p in plan.problems)
    assert any("must be Base or Insert" in p for p in plan.problems)


# ----------------------------------------------------------------------------- excel
def test_applescript_literals():
    assert as_literal(5) == "5"
    assert as_literal(None) == '""'
    assert as_literal("USC1") == '"USC1"'
    assert as_literal("1-10") == '"\'1-10"'  # would become a date
    assert as_literal("007") == '"\'007"'
    assert as_literal('Say "hey"') == '"Say \\"hey\\""'
    assert as_literal("Ronald Acuña Jr.") == '"Ronald Acuña Jr."'
    assert column_letter(1) == "A" and column_letter(11) == "K" and column_letter(27) == "AA"


def test_stage_excludes_parallels_for_unknown_subsets():
    # The skill can file odds rows under a set the checklist never prints
    # ("RETAIL ROOKIE AUTOGRAPHS"); they must not reach apply as-is.
    staged = ci.stage(
        RECORDS,
        [par("GOLD REFRACTOR", *[None] * 6, subset="RETAIL ROOKIE AUTOGRAPHS")],
        FORMATS,
        "S",
        master_snapshot(),
    )
    (p,) = staged.parallels
    assert p["include"] == "N"
    assert "no checklist subset" in p["flags"]

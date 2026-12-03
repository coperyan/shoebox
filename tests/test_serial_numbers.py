import pytest

from shoebox.transforms.serial_numbers import parse_serial, print_run


@pytest.mark.parametrize(
    "title, expected",
    [
        ("2013 Bowman Chrome Lincecum Blue Refractor 62/99", (62, 99)),
        ("Posey Gold Refractor #152/250 Giants", (152, 250)),
        ("2026 Topps Chrome Sapphire Padparadscha 1/1", (1, 1)),
        ("Lincecum Auto On Card 54/175, Giants", (54, 175)),
        ("Crawford Rainbow Foil #85/100. Giants.", (85, 100)),
        ("Chrome Gold Refractor 3 / 50", (3, 50)),
    ],
)
def test_copy_and_run(title, expected):
    assert parse_serial(title) == expected


@pytest.mark.parametrize(
    "title, run",
    [
        ("Posey Refractor /250", 250),
        ("Bumgarner Green #/99", 99),
        ("Cain Blue Refractor #'d /150", 150),
        ("Will Clark numbered to 25", 25),
        ("Mays SN 10 Gold", 10),
        ("Superfractor Bryce Eldridge", 1),
        ("Ishikawa Black Printing Plate Giants", 1),
        ("Willie Mays One Of One Patch", 1),
        ("2024 Allen And Ginter 1 Of 1 Marco Luciano", 1),
    ],
)
def test_run_only(title, run):
    assert print_run(title) == run


@pytest.mark.parametrize(
    "title",
    [
        "2010 Topps Tim Lincecum Base",
        "2021 Topps Update ~ Rainbow, Gold (Update 1/1/21)",  # a date, not 1/1
        "Topps Chrome You Pick Updated10/31/24",
        "Fleer Ultra Performers #1 of 10",  # insert checklist number
        "Graded 9.5 1/2.5 ratio",
        None,
        "",
    ],
)
def test_no_serial(title):
    assert print_run(title) is None


def test_copy_above_run_is_a_typo_not_a_serial():
    assert parse_serial("Refractor 904/562") == (None, None)

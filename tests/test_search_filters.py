from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from shoebox.models.ebay.item_summary import ItemSummary
from shoebox.models.saved_search import SearchesFile
from shoebox.transforms.search_filters import (
    aspect_rejection_reason,
    build_aspect_filter,
    build_browse_filter,
    cheapest_shipping,
    filter_items,
    passes_post_filters,
    query_terms,
    rejection_reason,
)


def resolve(**overrides):
    search = {"name": "s1", "query": "jordan"}
    search.update(overrides)
    return SearchesFile(version=1, searches=[search]).resolved()[0]


def item(**overrides) -> ItemSummary:
    data = {
        "item_id": "v1|123|0",
        "title": "1986 Fleer Michael Jordan Rookie",
        "price": {"value": "100.00", "currency": "USD"},
        "buying_options": ["FIXED_PRICE"],
        "item_web_url": "https://ebay.com/itm/123",
    }
    data.update(overrides)
    return ItemSummary(**data)


class TestItemSummaryNullLists:
    """eBay sends explicit nulls for array fields on some listings.

    A default_factory only covers the *omitted* case, so an explicit null used
    to raise and take down the entire search mid-page.
    """

    @pytest.mark.parametrize(
        "field",
        [
            "shipping_options",
            "buying_options",
            "leaf_category_ids",
            "categories",
            "thumbnail_images",
        ],
    )
    def test_explicit_null_becomes_empty_list(self, field):
        parsed = ItemSummary.from_api({"item_id": "v1|1|0", "title": "x", field: None})
        assert getattr(parsed, field) == []

    def test_null_shipping_does_not_break_helpers(self):
        parsed = ItemSummary.from_api({"item_id": "v1|1|0", "shipping_options": None})
        assert parsed.free_shipping is False
        assert cheapest_shipping(parsed) is None

    def test_null_buying_options_does_not_break_helpers(self):
        parsed = ItemSummary.from_api({"item_id": "v1|1|0", "buying_options": None})
        assert parsed.is_auction is False
        assert parsed.is_buy_it_now is False

    def test_omitted_fields_still_default(self):
        parsed = ItemSummary.from_api({"item_id": "v1|1|0"})
        assert parsed.shipping_options == []
        assert parsed.buying_options == []


class TestBuildBrowseFilter:
    def test_buying_options_always_emitted(self):
        # Omitting it makes eBay return FIXED_PRICE only -- silently.
        assert build_browse_filter(resolve()) is not None
        assert "buyingOptions:{AUCTION|FIXED_PRICE}" in build_browse_filter(resolve())

    def test_price_range_with_currency_autoinjected(self):
        f = build_browse_filter(resolve(price={"min": 25, "max": 200}))
        assert "price:[25..200]" in f
        assert "priceCurrency:USD" in f

    def test_price_min_only(self):
        assert "price:[25..]" in build_browse_filter(resolve(price={"min": 25}))

    def test_price_max_only(self):
        assert "price:[..200]" in build_browse_filter(resolve(price={"max": 200}))

    def test_price_decimals_preserved(self):
        assert "price:[..19.99]" in build_browse_filter(resolve(price={"max": "19.99"}))

    def test_set_values_sorted_for_determinism(self):
        f = build_browse_filter(resolve(conditions=["USED", "NEW"]))
        assert "conditions:{NEW|USED}" in f

    def test_single_location_country_goes_server_side(self):
        assert "itemLocationCountry:US" in build_browse_filter(
            resolve(item_location_countries=["US"])
        )

    def test_multi_location_country_omitted_from_filter(self):
        # eBay's itemLocationCountry takes one value; this falls to a post-filter.
        f = build_browse_filter(resolve(item_location_countries=["US", "CA"]))
        assert "itemLocationCountry" not in f

    def test_free_shipping_uses_max_delivery_cost(self):
        assert "maxDeliveryCost:0" in build_browse_filter(resolve(free_shipping_only=True))

    def test_exclude_sellers(self):
        f = build_browse_filter(resolve(exclude_sellers=["bad2", "bad1"]))
        assert "excludeSellers:{bad1|bad2}" in f

    def test_golden_full_string(self):
        f = build_browse_filter(
            resolve(
                price={"min": 25, "max": 200},
                buying_options=["FIXED_PRICE"],
                conditions=["USED"],
                exclude_sellers=["spammer"],
            )
        )
        assert f == (
            "price:[25..200],priceCurrency:USD,buyingOptions:{FIXED_PRICE},"
            "conditions:{USED},itemLocationCountry:US,deliveryCountry:US,"
            "excludeSellers:{spammer}"
        )

    def test_no_spaces_anywhere(self):
        # eBay rejects whitespace inside the filter string.
        assert " " not in build_browse_filter(resolve(price={"min": 1, "max": 2}))


class TestBuildAspectFilter:
    def test_none_when_no_aspects(self):
        assert build_aspect_filter(resolve()) is None

    def test_category_id_prefix_required(self):
        f = build_aspect_filter(resolve(category_ids=["261328"], aspects={"Grade": ["10"]}))
        assert f == "categoryId:261328,Grade:{10}"

    def test_multiple_values_and_keys_sorted(self):
        f = build_aspect_filter(
            resolve(
                category_ids=["261328"],
                aspects={"Grader": ["PSA", "BGS"], "Grade": ["10"]},
            )
        )
        assert f == "categoryId:261328,Grade:{10},Grader:{PSA|BGS}"

    def test_pipe_in_value_escaped(self):
        f = build_aspect_filter(resolve(category_ids=["261328"], aspects={"Brand": ["Bed|Stu"]}))
        assert r"Bed\|Stu" in f


class TestPostFilters:
    def test_title_exclude_is_case_insensitive(self):
        s = resolve(title_exclude=["REPRINT"])
        assert not passes_post_filters(item(title="Jordan Reprint Card"), s)
        assert passes_post_filters(item(title="Jordan Rookie"), s)

    def test_title_must_include_all(self):
        s = resolve(title_must_include_all=["jordan", "rookie"])
        assert passes_post_filters(item(title="Michael Jordan Rookie Card"), s)
        assert not passes_post_filters(item(title="Michael Jordan Card"), s)

    def test_title_must_include_any(self):
        s = resolve(title_must_include_any=["psa", "bgs"])
        assert passes_post_filters(item(title="Jordan PSA 10"), s)
        assert not passes_post_filters(item(title="Jordan Raw"), s)

    def test_missing_title_treated_as_empty(self):
        assert not passes_post_filters(item(title=None), resolve(title_must_include_all=["x"]))

    def test_seller_feedback_threshold(self):
        s = resolve(seller_min_feedback_score=50)
        assert passes_post_filters(item(seller={"username": "a", "feedback_score": 50}), s)
        assert not passes_post_filters(item(seller={"username": "a", "feedback_score": 49}), s)

    def test_unknown_feedback_fails_an_explicit_threshold(self):
        s = resolve(seller_min_feedback_score=50)
        assert not passes_post_filters(item(seller={"username": "a"}), s)
        assert not passes_post_filters(item(), s)

    def test_multi_country_location_post_filtered(self):
        s = resolve(item_location_countries=["US", "CA"])
        assert passes_post_filters(item(item_location={"country": "CA"}), s)
        assert not passes_post_filters(item(item_location={"country": "GB"}), s)

    def test_max_total_price_includes_shipping(self):
        s = resolve(max_total_price=110)
        cheap = item(shipping_options=[{"shipping_cost": {"value": "5.00", "currency": "USD"}}])
        pricey = item(shipping_options=[{"shipping_cost": {"value": "15.00", "currency": "USD"}}])
        assert passes_post_filters(cheap, s)
        assert not passes_post_filters(pricey, s)

    def test_max_total_price_with_no_shipping_quote(self):
        assert passes_post_filters(item(), resolve(max_total_price=110))

    def test_cheapest_shipping_picks_minimum(self):
        i = item(
            shipping_options=[
                {"shipping_cost": {"value": "9.99", "currency": "USD"}},
                {"shipping_cost": {"value": "4.50", "currency": "USD"}},
            ]
        )
        assert cheapest_shipping(i) == Decimal("4.50")

    def test_no_filters_passes_everything(self):
        assert passes_post_filters(item(), resolve(title_exclude=[]))


class TestRequireQueryInTitle:
    """eBay pads thin result sets with looser matches ("results matching fewer
    words") — a 'tim lincecum auto' search intermittently returns every
    Lincecum listing. This re-check is what stops the flood."""

    def test_backfill_result_is_rejected(self):
        search = resolve(query="tim lincecum auto")
        padded = item(title="2010 Topps Tim Lincecum Base Card")
        assert passes_post_filters(padded, search) is False
        assert "require_query_in_title" in rejection_reason(padded, search)
        assert "'auto'" in rejection_reason(padded, search)

    def test_full_match_passes(self):
        search = resolve(query="tim lincecum auto")
        assert passes_post_filters(item(title="2010 Tim Lincecum AUTO /25"), search)

    def test_substring_accepts_autograph_for_auto(self):
        search = resolve(query="tim lincecum auto")
        assert passes_post_filters(item(title="Tim Lincecum Autograph SP"), search)

    def test_or_group_matches_any_alternative(self):
        search = resolve(query="lincecum (auto, autograph)")
        assert passes_post_filters(item(title="Lincecum Autograph"), search)
        assert passes_post_filters(item(title="Lincecum Auto"), search)
        assert not passes_post_filters(item(title="Lincecum Base"), search)

    def test_quoted_phrase_must_appear_whole(self):
        search = resolve(query='"tim lincecum" auto')
        assert passes_post_filters(item(title="Tim Lincecum Auto"), search)
        assert not passes_post_filters(item(title="Tim Wakefield Lincecum-style Auto"), search)

    def test_matching_is_case_insensitive(self):
        search = resolve(query="LINCECUM AUTO")
        assert passes_post_filters(item(title="tim lincecum auto /99"), search)

    def test_flag_off_lets_backfill_through(self):
        search = resolve(query="tim lincecum auto", require_query_in_title=False)
        assert passes_post_filters(item(title="2010 Topps Tim Lincecum Base"), search)

    def test_category_only_search_is_unaffected(self):
        search = resolve(query=None, category_ids=["261328"])
        assert passes_post_filters(item(title="anything at all"), search)

    def test_untitled_listing_is_rejected(self):
        search = resolve(query="jordan")
        assert not passes_post_filters(item(title=None), search)


class TestQueryTerms:
    def test_plain_terms_are_anded(self):
        assert query_terms("tim lincecum auto") == [["tim"], ["lincecum"], ["auto"]]

    def test_or_group(self):
        assert query_terms("lincecum (auto, autograph)") == [
            ["auto", "autograph"],
            ["lincecum"],
        ]

    def test_quoted_phrase_kept_whole(self):
        assert query_terms('"tim lincecum" auto') == [["tim lincecum"], ["auto"]]

    def test_empty_group_and_extra_spaces(self):
        assert query_terms("  jordan   ()  ") == [["jordan"]]


class TestFilterItems:
    def test_drops_and_keeps(self, caplog):
        s = resolve(title_exclude=["lot"])
        items = [item(title="Jordan Rookie"), item(title="Jordan Card Lot")]
        assert len(filter_items(items, s)) == 1

    def test_empty_input(self):
        assert filter_items([], resolve()) == []


@pytest.mark.parametrize("value,expected", [(Decimal("25"), "25"), (Decimal("19.99"), "19.99")])
def test_price_formatting_has_no_trailing_zeros(value, expected):
    f = build_browse_filter(resolve(price={"max": value}))
    assert f"price:[..{expected}]" in f


class TestAspectRejectionReason:
    """eBay's relevance backfill returns listings that ignore aspect_filter.

    Those listings still carry the query words in their titles, so
    require_query_in_title passes them: a "numbered or autographed Lincecum"
    watch alerts on plain base cards. This is the check that catches them.
    """

    def test_accepts_a_listing_carrying_the_required_aspect(self):
        search = resolve(
            query="Tim Lincecum",
            category_ids=["261328"],
            aspects={"Autographed": ["Yes"]},
        )
        assert aspect_rejection_reason({"Autographed": ["Yes"]}, search) is None

    def test_rejects_a_listing_that_does_not_declare_the_aspect_at_all(self):
        search = resolve(
            query="Tim Lincecum",
            category_ids=["261328"],
            aspects={"Autographed": ["Yes"]},
        )
        # A plain base card: real Lincecum, no autograph aspect. The exact shape
        # of the 9/17 flood.
        reason = aspect_rejection_reason({"Sport": ["Baseball"]}, search)
        assert reason is not None
        assert "Autographed" in reason

    def test_rejects_a_listing_whose_aspect_value_is_wrong(self):
        search = resolve(
            query="Tim Lincecum",
            category_ids=["261328"],
            aspects={"Autographed": ["Yes"]},
        )
        reason = aspect_rejection_reason({"Autographed": ["No"]}, search)
        assert reason is not None
        assert "Autographed" in reason

    def test_any_one_configured_value_is_enough(self):
        """Values OR within an aspect, mirroring aspect_filter's {A|B} syntax."""
        search = resolve(
            query="Tim Lincecum",
            category_ids=["261328"],
            aspects={"Features": ["Serial Numbered", "Memorabilia", "Short Print"]},
        )
        assert aspect_rejection_reason({"Features": ["Memorabilia"]}, search) is None

    def test_every_configured_aspect_must_match(self):
        """Names AND across each other, also mirroring aspect_filter."""
        search = resolve(
            query="Tim Lincecum",
            category_ids=["261328"],
            aspects={"Autographed": ["Yes"], "Player/Athlete": ["Tim Lincecum"]},
        )
        reason = aspect_rejection_reason({"Autographed": ["Yes"]}, search)
        assert reason is not None
        assert "Player/Athlete" in reason

    def test_comparison_ignores_case_on_names_and_values(self):
        """eBay's casing for either is not stable between responses."""
        search = resolve(
            query="Tim Lincecum",
            category_ids=["261328"],
            aspects={"Autographed": ["Yes"]},
        )
        assert aspect_rejection_reason({"autographed": ["YES"]}, search) is None

    def test_no_configured_aspects_rejects_nothing(self):
        assert aspect_rejection_reason({}, resolve()) is None


class TestAspectCommaJoinedValues:
    """getItem returns a multi-valued aspect as one comma-joined string.

    ``Features: "Insert, Serial Numbered, Parallel/Variety"`` is three values,
    not one, and eBay's aspect_filter indexes them separately -- which is why
    such a listing is returned by the search at all. Comparing the joined string
    whole rejected every numbered card that also carried another feature.
    """

    def numbered(self, **overrides):
        search = {
            "query": "Madison Bumgarner",
            "category_ids": ["261328"],
            "aspects": {"Features": ["Serial Numbered", "Memorabilia", "Short Print"]},
        }
        search.update(overrides)
        return resolve(**search)

    def test_accepts_a_value_joined_with_others(self):
        # 2014 Bowman Chrome Mini Gold Die-Cut Wave Refractor 2/50: serial
        # numbered, and silently dropped for a month because it says so in a
        # list.
        aspects = {"Features": ["Insert, Serial Numbered, Parallel/Variety"]}
        assert aspect_rejection_reason(aspects, self.numbered()) is None

    def test_accepts_a_match_in_any_position(self):
        for value in (
            "Serial Numbered, Insert",
            "Insert, Serial Numbered",
            "Insert, Serial Numbered, Parallel/Variety",
        ):
            assert aspect_rejection_reason({"Features": [value]}, self.numbered()) is None

    def test_still_rejects_when_no_part_matches(self):
        """Splitting must not turn the check into a substring match."""
        reason = aspect_rejection_reason(
            {"Features": ["Insert, Rookie, Parallel"]}, self.numbered()
        )
        assert reason is not None
        assert "Features" in reason

    def test_substring_of_a_part_does_not_match(self):
        # 'SP' is a part of this list, but 'Short Print' is not -- the parts are
        # compared whole, so an abbreviation is still a miss.
        reason = aspect_rejection_reason({"Features": ["SSP, SP, Gold, Insert"]}, self.numbered())
        assert reason is not None

    def test_a_configured_value_can_never_contain_a_comma(self):
        """Which is what makes splitting lossless -- see _aspect_match_forms."""
        with pytest.raises(ValidationError, match="contains a comma"):
            resolve(category_ids=["261328"], aspects={"Team": ["Yankees, Giants"]})

    def test_a_dual_team_card_matches_either_team(self):
        search = resolve(
            query="x", category_ids=["261328"], aspects={"Team": ["San Francisco Giants"]}
        )
        aspects = {"Team": ["New York Yankees, San Francisco Giants"]}
        assert aspect_rejection_reason(aspects, search) is None

    def test_rejection_message_shows_the_value_ebay_sent(self):
        """Not the split forms: the question is what the listing claims."""
        reason = aspect_rejection_reason({"Features": ["Insert, Rookie"]}, self.numbered())
        assert "'insert, rookie'" in reason

    def test_surrounding_whitespace_is_ignored(self):
        aspects = {"Features": ["  Insert ,  Serial Numbered  "]}
        assert aspect_rejection_reason(aspects, self.numbered()) is None


class TestWordStartMatching:
    """Title terms that start with a letter or digit must start a word.

    Plain substring matching made "lot" drop "Charlotte", "BALLOT" and every
    "Framed Cloth" relic, and "sp #" drop "SSP #403".
    """

    @pytest.mark.parametrize(
        "title",
        [
            "2010 Bowman Chrome Posey Gold Refractor /50 HOF BALLOT",
            "Allen & Ginter Framed Cloth Mini Willie Mays",
            "Charlotte Knights Prospect Card",
            "Slot Machine Insert",
        ],
    )
    def test_term_inside_a_word_no_longer_excludes(self, title):
        assert passes_post_filters(
            item(title=title), resolve(query=None, category_ids=["1"], title_exclude=["lot"])
        )

    @pytest.mark.parametrize("title", ["Giants LOT of 5", "Lots of Posey cards", "lot: 3 cards"])
    def test_term_at_the_start_of_a_word_still_excludes(self, title):
        s = resolve(query=None, category_ids=["1"], title_exclude=["lot"])
        assert not passes_post_filters(item(title=title), s)

    def test_phrase_after_a_letter_is_not_matched(self):
        s = resolve(query=None, category_ids=["1"], title_exclude=["sp #"])
        assert passes_post_filters(item(title="Golden Mirror Short Print SSP #403"), s)
        assert not passes_post_filters(item(title="1993 SP #10 Barry Bonds"), s)

    def test_terms_starting_with_punctuation_stay_substrings(self):
        # The unnumbered chrome searches exclude "/1".."/9" to route /150 away.
        s = resolve(query=None, category_ids=["1"], title_exclude=["/1", "#'d"])
        assert not passes_post_filters(item(title="Posey Gold Refractor /150"), s)
        assert not passes_post_filters(item(title="Posey Refractor 12#'d"), s)

    def test_query_terms_use_word_starts_too(self):
        s = resolve(query="(Patch, Relic, GU)")
        assert passes_post_filters(item(title="Posey GU Jersey"), s)
        assert not passes_post_filters(item(title="2011 Topps Finest Lincecum #36 9gu"), s)
        assert not passes_post_filters(item(title="National League Champions"), s)

    def test_one_of_one_query_does_not_match_inside_a_serial(self):
        s = resolve(query="(1/1, superfractor)")
        assert passes_post_filters(item(title="Chrome Sapphire Padparadscha #1/1"), s)
        assert not passes_post_filters(item(title="Gold Refractor 21/150"), s)

    def test_must_include_lists_use_word_starts(self):
        s = resolve(query=None, category_ids=["1"], title_must_include_any=["numbered"])
        assert passes_post_filters(item(title="Refractor Numbered /99"), s)
        assert not passes_post_filters(item(title="Unnumbered Refractor"), s)


class TestTitleExcludeRegex:
    POST_2010_UD = r"\b20(1[1-9]|[2-9]\d)\b.*\bupper deck\b|\bupper deck\b.*\b20(1[1-9]|[2-9]\d)\b"

    def test_excludes_a_match_and_names_the_pattern(self):
        s = resolve(query=None, category_ids=["1"], title_exclude_regex=[self.POST_2010_UD])
        reason = rejection_reason(item(title="2013 Upper Deck Goodwin Will Clark Auto"), s)
        assert reason and reason.startswith("title_exclude_regex:")

    @pytest.mark.parametrize(
        "title",
        ["2003 Upper Deck Game Jersey Barry Bonds", "2010 Upper Deck Lincecum", "2013 Topps Posey"],
    )
    def test_leaves_non_matches_alone(self, title):
        s = resolve(query=None, category_ids=["1"], title_exclude_regex=[self.POST_2010_UD])
        assert passes_post_filters(item(title=title), s)

    def test_is_case_insensitive(self):
        s = resolve(query=None, category_ids=["1"], title_exclude_regex=["upper deck"])
        assert not passes_post_filters(item(title="UPPER DECK"), s)

    def test_invalid_regex_fails_the_load(self):
        with pytest.raises(ValidationError, match="not a valid regex"):
            resolve(title_exclude_regex=["(unclosed"])

    def test_invalid_regex_in_defaults_fails_the_load(self):
        with pytest.raises(ValidationError, match="not a valid regex"):
            SearchesFile(
                defaults={"title_exclude_regex": ["[bad"]}, searches=[{"name": "s", "query": "q"}]
            )

    def test_inherits_from_defaults(self):
        f = SearchesFile(
            defaults={"title_exclude_regex": ["upper deck"]}, searches=[{"name": "s", "query": "q"}]
        )
        assert f.resolved()[0].title_exclude_regex == ["upper deck"]


class TestMaxPrintRun:
    def search(self):
        return resolve(query=None, category_ids=["1"], max_print_run=10)

    @pytest.mark.parametrize(
        "title",
        ["Posey Gold 1/1", "Bonds Red Refractor 5/5", "Cain Orange #/10", "Mays Superfractor"],
    )
    def test_low_serials_pass(self, title):
        assert passes_post_filters(item(title=title), self.search())

    def test_higher_print_run_is_rejected(self):
        reason = rejection_reason(item(title="Posey Blue Refractor 12/25"), self.search())
        assert reason == "max_print_run: /25 is above /10"

    def test_title_without_a_serial_is_rejected(self):
        reason = rejection_reason(item(title="Posey Refractor (Update 1/1/21)"), self.search())
        assert reason == "max_print_run: no serial number in title"

    def test_unset_by_default(self):
        assert resolve().max_print_run is None
        assert passes_post_filters(
            item(title="Posey Base"), resolve(query=None, category_ids=["1"])
        )

    def test_must_be_positive(self):
        with pytest.raises(ValidationError):
            resolve(max_print_run=0)


class TestAspectValueRequires:
    """A team value that only counts for one player: Pirates only for Bonds."""

    RULES = {"Team": {"Pittsburgh Pirates": {"Player/Athlete": ["Barry Bonds"]}}}

    def search(self, **overrides):
        kw = dict(
            query="x",
            category_ids=["261328"],
            aspects={
                "Team": ["San Francisco Giants", "Pittsburgh Pirates"],
                "Player/Athlete": ["Barry Bonds", "Freddy Sanchez"],
            },
            aspect_value_requires=self.RULES,
        )
        kw.update(overrides)
        return resolve(**kw)

    def test_conditional_value_passes_when_condition_holds(self):
        aspects = {"Team": ["Pittsburgh Pirates"], "Player/Athlete": ["Barry Bonds"]}
        assert aspect_rejection_reason(aspects, self.search()) is None

    def test_conditional_value_fails_otherwise(self):
        aspects = {"Team": ["Pittsburgh Pirates"], "Player/Athlete": ["Freddy Sanchez"]}
        reason = aspect_rejection_reason(aspects, self.search())
        assert reason is not None
        assert "'pittsburgh pirates' needs Player/Athlete=['Barry Bonds']" in reason

    def test_unconditional_value_still_passes(self):
        aspects = {"Team": ["San Francisco Giants"], "Player/Athlete": ["Freddy Sanchez"]}
        assert aspect_rejection_reason(aspects, self.search()) is None

    def test_any_qualifying_value_is_enough(self):
        # Traded mid-season and listed under both teams: the Giants value counts.
        aspects = {
            "Team": ["Pittsburgh Pirates, San Francisco Giants"],
            "Player/Athlete": ["Freddy Sanchez"],
        }
        assert aspect_rejection_reason(aspects, self.search()) is None

    def test_condition_reads_multi_valued_aspects(self):
        aspects = {"Team": ["Pittsburgh Pirates"], "Player/Athlete": ["Bobby Bonilla, Barry Bonds"]}
        search = self.search(
            aspects={"Team": ["Pittsburgh Pirates"], "Player/Athlete": ["Barry Bonds"]}
        )
        assert aspect_rejection_reason(aspects, search) is None

    def test_matching_is_case_insensitive(self):
        aspects = {"team": ["PITTSBURGH PIRATES"], "player/athlete": ["barry bonds"]}
        assert aspect_rejection_reason(aspects, self.search()) is None

    def test_rule_for_an_unknown_aspect_fails_the_load(self):
        with pytest.raises(ValidationError, match="not one of this search's aspects"):
            self.search(aspect_value_requires={"League": {"MLB": {"Team": ["x"]}}})

    def test_rule_for_an_unconfigured_value_fails_the_load(self):
        with pytest.raises(ValidationError, match="not one of the values configured"):
            self.search(
                aspect_value_requires={
                    "Team": {"New York Giants": {"Player/Athlete": ["Willie Mays"]}}
                }
            )

    def test_empty_condition_fails_the_load(self):
        with pytest.raises(ValidationError, match="at least one"):
            self.search(
                aspect_value_requires={"Team": {"Pittsburgh Pirates": {"Player/Athlete": []}}}
            )

    def test_needs_verify_aspects(self):
        with pytest.raises(ValidationError, match="needs verify_aspects: true"):
            self.search(verify_aspects=False)


class TestEndingSoonAuctions:
    NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    def search(self, **overrides):
        kw = dict(buying_options=["AUCTION"], ending_within="4h", max_bid_count=2)
        kw.update(overrides)
        return resolve(**kw)

    def auction(self, bids, **overrides):
        return item(
            buying_options=["AUCTION"],
            price=None,
            current_bid_price={"value": "12.50", "currency": "USD"},
            bid_count=bids,
            **overrides,
        )

    def test_end_date_clause_is_relative_to_now(self):
        f = build_browse_filter(self.search(), now=self.NOW)
        assert "itemEndDate:[..2026-12-03T14:00:00Z]" in f.split(",")

    def test_end_date_clause_converts_to_utc(self):
        pacific = datetime(2026, 12, 3, 2, 0, tzinfo=timezone(timedelta(hours=-8)))
        assert "itemEndDate:[..2026-12-03T14:00:00Z]" in build_browse_filter(
            self.search(), now=pacific
        )

    def test_no_end_date_clause_by_default(self):
        assert "itemEndDate" not in build_browse_filter(resolve(), now=self.NOW)

    def test_ending_within_needs_auctions(self):
        with pytest.raises(ValidationError, match="must include AUCTION"):
            resolve(buying_options=["FIXED_PRICE"], ending_within="4h")

    @pytest.mark.parametrize("bids, passes", [(0, True), (2, True), (3, False), (None, True)])
    def test_bid_cap(self, bids, passes):
        assert passes_post_filters(self.auction(bids), self.search()) is passes

    def test_bid_cap_reason(self):
        assert rejection_reason(self.auction(5), self.search()) == "max_bid_count: 5 bids > 2"

    def test_bid_cap_ignores_buy_it_now(self):
        search = self.search(buying_options=["AUCTION", "FIXED_PRICE"])
        assert passes_post_filters(item(bid_count=9), search)

    def test_max_bid_count_cannot_be_negative(self):
        with pytest.raises(ValidationError):
            resolve(max_bid_count=-1)

    def test_max_total_price_reads_an_auctions_current_bid(self):
        # Auction summaries carry no 'price', only current_bid_price; this
        # used to reject every auction as "price unknown".
        assert passes_post_filters(self.auction(0), resolve(max_total_price=20))
        assert not passes_post_filters(self.auction(0), resolve(max_total_price=10))

"""Putting the current store footer on listings already on eBay."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from shoebox.clients.ebay.trading import TradingClient
from shoebox.pipelines import update_listing_descriptions as pipeline
from shoebox.transforms.listing_builder import (
    item_group_body_with_description,
    offer_body_with_description,
    replace_store_footer,
    store_footer_html,
)

STORE = "My Cards Shop"
SPECIFICS = "<div>Set: 2026 Topps</div><div>Card #: 7</div><div>Features: Insert"

# The footer as older listings carry it: wrapped in a div, em dashes, and the
# free-shipping / returns lines that are no longer offered.
OLD_FOOTER = (
    '<div style="font-family: Arial; max-width: 760px;">'
    f"<p>Thanks for visiting <strong>{STORE}</strong> &mdash; 12,000+ cards shipped.</p>"
    "<ul><li><strong>Free shipping on orders over $20.</strong></li></ul>"
    "<h3>Condition &amp; returns</h3><ul><li><strong>30-day returns, free.</strong></li></ul>"
    "<p>Questions? Message me anytime. I usually reply within a few hours.</p>"
    "</div>"
)


class TestReplaceStoreFooter:
    def test_swaps_only_the_footer(self):
        new = replace_store_footer(SPECIFICS + OLD_FOOTER, STORE)
        assert new == SPECIFICS + store_footer_html(STORE)

    def test_footer_already_current_is_left_alone(self):
        assert replace_store_footer(SPECIFICS + store_footer_html(STORE), STORE) is None

    def test_same_wording_in_other_html_counts_as_current(self):
        # Listings edited in Seller Hub carry the same words with &nbsp; and
        # per-element styles; buyers see no difference, so no revision.
        pasted = (
            store_footer_html(STORE)
            .replace("<strong>", "&nbsp;<strong>")
            .replace("<p ", '<p class="x" ')
        )
        assert replace_store_footer(pasted, STORE) is None

    def test_footer_with_no_card_lines(self):
        assert replace_store_footer(OLD_FOOTER, STORE) == store_footer_html(STORE)

    def test_no_footer_is_refused(self):
        with pytest.raises(ValueError, match="no store footer"):
            replace_store_footer(SPECIFICS, STORE)

    def test_text_after_the_footer_is_refused(self):
        with pytest.raises(ValueError, match="last thing"):
            replace_store_footer(OLD_FOOTER + "<p>PSA 10 slab, see photos</p>", STORE)


def _offer_raw(**extra) -> dict:
    return {
        "sku": "A",
        "marketplace_id": "EBAY_US",
        "format": "FIXED_PRICE",
        "available_quantity": 1,
        "category_id": "261328",
        "listing_description": "old",
        "listing_duration": "GTC",
        "merchant_location_key": "LOC",
        "listing_policies": {
            "fulfillment_policy_id": "F",
            "payment_policy_id": "P",
            "return_policy_id": "R",
        },
        "store_category_names": ["Baseball Singles/Chicago Cubs", "None"],
        "pricing_summary": {"price": {"value": "0.99", "currency": "USD"}},
        **extra,
    }


class TestOfferBodyWithDescription:
    def test_changes_the_description_and_keeps_the_rest(self):
        body = offer_body_with_description(_offer_raw(), "new", live_price=4.99)
        assert body["listingDescription"] == "new"
        assert body["pricingSummary"]["price"]["value"] == 4.99
        assert body["storeCategoryNames"] == ["/Baseball Singles/Chicago Cubs"]
        assert body["listingPolicies"]["fulfillmentPolicyId"] == "F"
        assert "listingStartDate" not in body

    def test_scheduled_listing_keeps_its_live_start_time(self):
        # The offer's own start date is stale; the live one is what's sent.
        raw = _offer_raw(listing_start_date="2026-12-30T13:55:28.000Z")
        body = offer_body_with_description(
            raw, "new", live_price=1.0, listing_start_date="2026-12-13T16:45:00.000Z"
        )
        assert body["listingStartDate"] == "2026-12-13T16:45:00.000Z"

    def test_live_listing_sends_no_start_date(self):
        raw = _offer_raw(listing_start_date="2026-12-30T13:55:28.000Z")
        assert "listingStartDate" not in offer_body_with_description(raw, "new", live_price=1.0)


class TestReviseDescription:
    def _client(self, monkeypatch) -> TradingClient:
        monkeypatch.setattr(TradingClient, "_authenticate", lambda self: None)
        client = TradingClient()
        client.token = "t"
        return client

    def test_sends_the_description_as_cdata(self, monkeypatch):
        client = self._client(monkeypatch)
        sent = {}
        monkeypatch.setattr(
            client, "_trading_call", lambda **kw: sent.update(kw) or {"Ack": "Success"}
        )
        client.revise_description("123", "<p>a & b</p>")
        assert sent["call_name"] == "ReviseFixedPriceItem"
        assert "<![CDATA[<p>a & b</p>]]>" in sent["body"]
        assert "<ItemID>123</ItemID>" in sent["body"]

    def test_refuses_text_that_would_break_the_cdata(self, monkeypatch):
        with pytest.raises(ValueError, match="CDATA"):
            self._client(monkeypatch).revise_description("1", "x]]>y")


class _FakeEbay:
    def __init__(self, *, offers: dict, descriptions: dict, groups: dict | None = None):
        self.updated: list = []
        self.revised: list = []
        self.groups_put: list = []
        offers_, groups_ = offers, groups or {}
        updated, revised, groups_put = self.updated, self.revised, self.groups_put
        self.inventory = SimpleNamespace(
            find_offer=lambda sku: offers_.get(sku),
            update_offer=lambda offer_id, body: updated.append((offer_id, body)),
            get_inventory_item_group=lambda key: groups_[key],
            upsert_inventory_item_group=lambda key, body: groups_put.append((key, body)),
        )
        self.trading = SimpleNamespace(
            get_item_description=lambda item_id: descriptions[item_id],
            revise_description=lambda item_id, d: revised.append((item_id, d)),
        )


def _offer(description: str) -> SimpleNamespace:
    return SimpleNamespace(
        offer_id="O1",
        listing_description=description,
        raw=_offer_raw(listing_description=description),
    )


def _listing(
    item_id: str, sku: str | None, *, scheduled=False, price="2.49", start_time=None
) -> dict:
    return {
        "item_id": item_id,
        "sku": sku,
        "title": "t",
        "price": price,
        "scheduled": scheduled,
        "start_time": start_time,
    }


class TestProcess:
    @pytest.fixture(autouse=True)
    def _store_name(self, monkeypatch):
        real = pipeline.replace_store_footer
        monkeypatch.setattr(pipeline, "replace_store_footer", lambda d: real(d, STORE))

    def test_preview_changes_nothing(self):
        ebay = _FakeEbay(offers={"A": _offer(SPECIFICS + OLD_FOOTER)}, descriptions={})
        row = pipeline._process(_listing("1", "A"), ebay_api=ebay, apply=False)
        assert row["status"] == "would_update"
        assert ebay.updated == [] and ebay.revised == []

    def test_sku_listing_goes_through_the_offer_with_the_live_price(self):
        ebay = _FakeEbay(offers={"A": _offer(SPECIFICS + OLD_FOOTER)}, descriptions={})
        row = pipeline._process(_listing("1", "A"), ebay_api=ebay, apply=True)
        assert row == {**row, "status": "updated", "route": "inventory"}
        ((offer_id, body),) = ebay.updated
        assert offer_id == "O1"
        assert body["listingDescription"] == SPECIFICS + store_footer_html(STORE)
        assert body["pricingSummary"]["price"]["value"] == 2.49

    def test_skuless_listing_goes_through_trading(self):
        ebay = _FakeEbay(offers={}, descriptions={"2": OLD_FOOTER})
        row = pipeline._process(_listing("2", None), ebay_api=ebay, apply=True)
        assert row["route"] == "trading" and row["status"] == "updated"
        assert ebay.revised == [("2", store_footer_html(STORE))]

    def test_sku_with_no_offer_falls_back_to_trading(self):
        ebay = _FakeEbay(offers={}, descriptions={"3": OLD_FOOTER})
        row = pipeline._process(_listing("3", "B"), ebay_api=ebay, apply=True)
        assert row["route"] == "trading"

    def test_current_listing_is_not_revised(self):
        ebay = _FakeEbay(
            offers={"A": _offer(SPECIFICS + store_footer_html(STORE))}, descriptions={}
        )
        row = pipeline._process(_listing("1", "A"), ebay_api=ebay, apply=True)
        assert row["status"] == "already_current"
        assert ebay.updated == []

    def test_unrecognized_description_is_skipped(self):
        ebay = _FakeEbay(offers={}, descriptions={"4": "<p>hand written</p>"})
        row = pipeline._process(_listing("4", None), ebay_api=ebay, apply=True)
        assert row["status"] == "skipped_unrecognized"
        assert ebay.revised == []

    def test_missing_live_price_fails_rather_than_reverting(self):
        ebay = _FakeEbay(offers={"A": _offer(SPECIFICS + OLD_FOOTER)}, descriptions={})
        with pytest.raises(ValueError, match="live price"):
            pipeline._process(_listing("1", "A", price=None), ebay_api=ebay, apply=True)
        assert ebay.updated == []

    def test_scheduled_listing_sends_its_live_start_time(self):
        start = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        ebay = _FakeEbay(offers={"A": _offer(SPECIFICS + OLD_FOOTER)}, descriptions={})
        pipeline._process(
            _listing("1", "A", scheduled=True, start_time=start), ebay_api=ebay, apply=True
        )
        ((_, body),) = ebay.updated
        assert body["listingStartDate"] == start

    def test_scheduled_listing_about_to_start_is_left_for_later(self):
        start = (datetime.now(UTC) + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        ebay = _FakeEbay(offers={"A": _offer(SPECIFICS + OLD_FOOTER)}, descriptions={})
        row = pipeline._process(
            _listing("1", "A", scheduled=True, start_time=start), ebay_api=ebay, apply=True
        )
        assert row["status"] == "skipped_starting_soon"
        assert ebay.updated == []

    def test_complete_your_set_listing_goes_through_its_item_group(self):
        group = {
            "inventory_item_group_key": "GRP-ABC",
            "title": "2026 Topps #1-350 You Pick",
            "description": "<div>Set: 2026 Topps</div>" + OLD_FOOTER,
            "variant_skus": ["S1", "S2"],
            "image_urls": ["https://i.ebayimg.com/a.jpg"],
            "varies_by": {"specifications": [{"name": "Card", "values": ["#1", "#2"]}]},
        }
        ebay = _FakeEbay(offers={}, descriptions={}, groups={"GRP-ABC": group})
        row = pipeline._process(_listing("9", "GRP-ABC"), ebay_api=ebay, apply=True)
        assert row["route"] == "item_group" and row["status"] == "updated"
        ((key, body),) = ebay.groups_put
        assert key == "GRP-ABC"
        assert body["description"] == "<div>Set: 2026 Topps</div>" + store_footer_html(STORE)
        assert body["variantSKUs"] == ["S1", "S2"]
        assert body["variesBy"]["specifications"][0]["values"] == ["#1", "#2"]
        assert "inventoryItemGroupKey" not in body
        assert ebay.revised == []


class TestItemGroupBody:
    def test_description_over_the_cap_is_refused(self):
        with pytest.raises(ValueError, match="4000"):
            item_group_body_with_description(_group(), "x" * 4001)

    def test_aspects_given_as_a_repr_string_are_parsed(self):
        # ebay_rest returns them that way on a live group.
        raw = {**_group(), "aspects": "{'Card Condition': ['Near mint or better']}"}
        body = item_group_body_with_description(raw, "d")
        assert body["aspects"] == {"Card Condition": ["Near mint or better"]}

    def test_group_without_variants_is_refused(self):
        with pytest.raises(ValueError, match="variants"):
            item_group_body_with_description({**_group(), "variant_skus": []}, "d")

    def test_round_trip_keeps_the_group(self):
        body = item_group_body_with_description(_group(), "d")
        assert body == {
            "title": "t",
            "description": "d",
            "aspects": {"Card Condition": ["Near mint or better"]},
            "imageUrls": ["https://i.ebayimg.com/a.jpg"],
            "variantSKUs": ["S1"],
            "variesBy": {
                "aspectsImageVariesBy": ["Card"],
                "specifications": [{"name": "Card", "values": ["#1"]}],
            },
        }


def _group() -> dict:
    return {
        "inventory_item_group_key": "GRP-ABC",
        "title": "t",
        "description": "old",
        "aspects": {"Card Condition": ["Near mint or better"]},
        "image_urls": ["https://i.ebayimg.com/a.jpg"],
        "variant_skus": ["S1"],
        "varies_by": {
            "aspects_image_varies_by": ["Card"],
            "specifications": [{"name": "Card", "values": ["#1"]}],
        },
    }

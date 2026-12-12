"""refresh-listings: exact round-trip bodies, the delete-then-recreate order, recovery."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import islice
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from shoebox.clients.ebay.errors import EbayClientError
from shoebox.models.ebay.inventory_item import InventoryItem
from shoebox.models.ebay.offer import Offer
from shoebox.pipelines import refresh_listings
from shoebox.pipelines.refresh_listings import schedule_slots
from shoebox.services.listings import ListingService
from shoebox.transforms.listing_builder import refresh_inventory_item_body, round_trip_offer_body

OFFER_RAW = {
    "offer_id": "111",
    "sku": "SKU1",
    "status": "PUBLISHED",
    "listing": {"listing_id": "999", "listing_status": "ACTIVE"},
    "listing_start_date": "2026-01-01T00:00:00Z",
    "marketplace_id": "EBAY_US",
    "format": "FIXED_PRICE",
    "available_quantity": 1,
    "category_id": "261328",
    "secondary_category_id": None,
    "listing_description": "<p>desc</p>",
    "listing_duration": "GTC",
    "merchant_location_key": "home",
    "listing_policies": {
        "fulfillment_policy_id": "F",
        "payment_policy_id": "P",
        "return_policy_id": "R",
        "best_offer_terms": {
            "best_offer_enabled": True,
            "auto_decline_price": {"value": "3.00", "currency": "USD"},
        },
        "e_bay_plus_if_eligible": False,
    },
    "pricing_summary": {"price": {"value": "4.99", "currency": "USD"}},
    "store_category_names": ["/Baseball/Base", "/None"],
    "tax": {"apply_tax": False},
    "include_catalog_product_details": True,
}

ITEM_RAW = {
    "sku": "SKU1",
    "availability": {"ship_to_location_availability": {"quantity": 1}},
    "condition": "USED_VERY_GOOD",
    "condition_description": "Light corner wear",
    "condition_descriptors": [{"name": "40001", "values": ["400010"]}],
    "package_weight_and_size": {
        "dimensions": {"height": 1, "length": 7, "width": 5, "unit": "INCH"},
        "package_type": "LETTER",
        "weight": {"unit": "OUNCE", "value": 1},
    },
    "product": {
        "title": "2026 Topps Card",
        "description": "<p>item desc</p>",
        "aspects": {"Player/Athlete": ["A Player"], "Features": ["Rookie", "SP"]},
        "image_urls": ["https://i.ebayimg.com/front.jpg"],
        "brand": "Topps",
    },
}


class TestRoundTripOfferBody:
    def test_reproduces_the_offer_without_state_fields(self):
        body = round_trip_offer_body(OFFER_RAW)
        for key in ("offerId", "status", "listing", "listingStartDate", "secondaryCategoryId"):
            assert key not in body
        assert body["sku"] == "SKU1"
        assert body["merchantLocationKey"] == "home"
        assert body["pricingSummary"] == {"price": {"value": "4.99", "currency": "USD"}}
        assert body["listingPolicies"]["bestOfferTerms"] == {
            "bestOfferEnabled": True,
            "autoDeclinePrice": {"value": "3.00", "currency": "USD"},
        }
        assert body["listingPolicies"]["eBayPlusIfEligible"] is False
        assert body["tax"] == {"applyTax": False}
        assert body["includeCatalogProductDetails"] is True
        assert body["storeCategoryNames"] == ["/Baseball/Base"]

    def test_price_override_keeps_currency(self):
        body = round_trip_offer_body(OFFER_RAW, price=3.99)
        assert body["pricingSummary"]["price"] == {"value": 3.99, "currency": "USD"}
        # The source offer is not mutated.
        assert OFFER_RAW["pricing_summary"]["price"]["value"] == "4.99"


class TestRefreshInventoryItemBody:
    def test_carries_the_item_across_with_live_pictures(self):
        item = InventoryItem.from_api(ITEM_RAW)
        body = refresh_inventory_item_body(item, ["gs://front", "gs://back"])
        assert body["product"]["title"] == "2026 Topps Card"
        assert body["product"]["description"] == "<p>item desc</p>"
        assert body["product"]["aspects"] == {
            "Player/Athlete": ["A Player"],
            "Features": ["Rookie", "SP"],
        }
        assert body["product"]["imageUrls"] == ["gs://front", "gs://back"]
        assert body["product"]["brand"] == "Topps"
        assert body["condition"] == "USED_VERY_GOOD"
        assert body["conditionDescription"] == "Light corner wear"
        assert body["availability"]["shipToLocationAvailability"]["quantity"] == 1


class FakeInventory:
    def __init__(self, offers=None):
        self.calls: list[tuple] = []
        self.offers = list(offers or [])

    def delete_inventory_item(self, sku):
        self.calls.append(("delete_inventory_item", sku))
        self.offers = []

    def upsert_inventory_item(self, sku, body):
        self.calls.append(("upsert_inventory_item", sku))

    def find_offer(self, sku):
        self.calls.append(("find_offer", sku))
        return self.offers[0] if self.offers else None

    def create_offer(self, body):
        self.calls.append(("create_offer", body["sku"]))
        return {"offerId": "222"}

    def update_offer(self, offer_id, body):
        self.calls.append(("update_offer", offer_id))

    def publish_offer(self, offer_id):
        self.calls.append(("publish_offer", offer_id))
        return {"listingId": "1000"}


class FakeMarketing:
    def __init__(self):
        self.calls: list[tuple] = []

    def delete_ad(self, *, campaign_id, ad_id):
        self.calls.append(("delete_ad", campaign_id, ad_id))

    def create_ads_by_inventory_reference(self, *, sku, rate, campaign_id):
        self.calls.append(("promote", sku, rate, campaign_id))


def fake_ebay(offers=None):
    return SimpleNamespace(inventory=FakeInventory(offers), marketing=FakeMarketing())


class TestRefreshListing:
    def test_deletes_item_then_recreates_and_promotes(self):
        ebay = fake_ebay([Offer.from_api(OFFER_RAW)])
        out = ListingService(ebay).refresh_listing(
            sku="SKU1",
            inventory_item_body={},
            offer_body={"sku": "SKU1"},
            existing_ad_id="AD",
            campaign_id="C",
            promote_rate=9,
            settle_seconds=0,
        )
        assert [c[0] for c in ebay.inventory.calls] == [
            "delete_inventory_item",
            "upsert_inventory_item",
            "find_offer",
            "create_offer",
            "publish_offer",
        ]
        assert ebay.inventory.calls[-1] == ("publish_offer", "222")
        assert ebay.marketing.calls == [("delete_ad", "C", "AD"), ("promote", "SKU1", 9, "C")]
        assert out["publish"] == {"listingId": "1000"}

    def test_not_promoted_without_a_campaign(self):
        ebay = fake_ebay()
        ListingService(ebay).refresh_listing(
            sku="SKU1", inventory_item_body={}, offer_body={"sku": "SKU1"}, settle_seconds=0
        )
        assert ebay.marketing.calls == []


class TestRecreateListing:
    def test_reuses_an_unpublished_offer_from_a_failed_attempt(self):
        unpublished = Offer.from_api({"offer_id": "333", "sku": "SKU1", "status": "UNPUBLISHED"})
        ebay = fake_ebay([unpublished])
        ListingService(ebay).recreate_listing(
            sku="SKU1", inventory_item_body={}, offer_body={"sku": "SKU1"}
        )
        names = [c[0] for c in ebay.inventory.calls]
        assert "create_offer" not in names
        assert ("update_offer", "333") in ebay.inventory.calls
        assert ebay.inventory.calls[-1] == ("publish_offer", "333")

    def test_leaves_an_already_published_offer_alone(self):
        ebay = fake_ebay([Offer.from_api(OFFER_RAW)])
        out = ListingService(ebay).recreate_listing(
            sku="SKU1", inventory_item_body={}, offer_body={"sku": "SKU1"}
        )
        assert [c[0] for c in ebay.inventory.calls] == ["upsert_inventory_item", "find_offer"]
        assert out["publish"] == {"listing_id": "999"}


class TestBuildSnapshot:
    def _ebay(self, item_raw=ITEM_RAW, offer_raw=OFFER_RAW):
        inventory = SimpleNamespace(
            get_inventory_item=lambda sku: InventoryItem.from_api(item_raw),
            find_offer=lambda sku: Offer.from_api(offer_raw) if offer_raw else None,
        )
        trading = SimpleNamespace(
            get_item_details=lambda item_id: {"picture_urls": ["https://i/front", "https://i/back"]}
        )
        return SimpleNamespace(inventory=inventory, trading=trading)

    def _row(self, item_id="999"):
        return pd.Series(
            {
                "sku": "SKU1",
                "item_id": item_id,
                "title": "t",
                "price": 4.99,
                "ad_id": float("nan"),
                "campaign_id": float("nan"),
                "bid_percentage": float("nan"),
            }
        )

    def test_preview_snapshot_uses_live_pictures(self):
        snap = refresh_listings.build_snapshot(
            self._row(), self._ebay(), None, settings=None, rehost=False
        )
        assert snap["inventory_item_body"]["product"]["imageUrls"] == [
            "https://i/front",
            "https://i/back",
        ]
        assert snap["offer_body"]["sku"] == "SKU1"
        assert snap["ad_id"] is None and snap["campaign_id"] is None
        assert snap["original"]["offer"] == OFFER_RAW

    def test_keeps_a_fractional_ad_rate(self):
        row = self._row()
        row["bid_percentage"] = "12.5"
        snap = refresh_listings.build_snapshot(row, self._ebay(), None, settings=None, rehost=False)
        assert snap["promote_rate"] == 12.5

    def test_refuses_an_offer_not_live_on_this_listing(self):
        with pytest.raises(EbayClientError, match="not live"):
            refresh_listings.build_snapshot(
                self._row(item_id="555"), self._ebay(), None, settings=None, rehost=False
            )

    def test_refuses_variation_members(self):
        item = {**ITEM_RAW, "inventory_item_group_keys": ["G1"]}
        with pytest.raises(EbayClientError, match="variation"):
            refresh_listings.build_snapshot(
                self._row(), self._ebay(item_raw=item), None, settings=None, rehost=False
            )


def test_select_listings_needs_targets():
    with pytest.raises(ValueError):
        refresh_listings.select_listings(object())


# ---------------------------------------------------------------------------
# --from-plan: markdown rounds driven by a price plan
# ---------------------------------------------------------------------------


def _write_plan_csv(tmp_path, rows):
    path = tmp_path / "plan.csv"
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


class TestLoadPricePlan:
    def test_csv_with_workbook_headers_and_group_filter(self, tmp_path):
        path = _write_plan_csv(
            tmp_path,
            [
                {"Item ID": "111", "Current price": 2.49, "New price": 1.99, "Test group": "treat"},
                {
                    "Item ID": "222",
                    "Current price": 3.99,
                    "New price": 2.99,
                    "Test group": "control",
                },
            ],
        )
        plan = refresh_listings.load_price_plan(path, group="TREAT")
        assert plan.to_dict("records") == [
            {"item_id": "111", "new_price": 1.99, "current_price": 2.49, "test_group": "treat"}
        ]

    def test_reads_the_cut_price_sheet_of_the_workbook(self, tmp_path):
        path = tmp_path / "plan.xlsx"
        with pd.ExcelWriter(path) as xw:
            pd.DataFrame({"x": [1]}).to_excel(xw, sheet_name="Summary", index=False)
            pd.DataFrame(
                {"Item ID": ["860042940452"], "New price": [2.79], "Test group": ["treat"]}
            ).to_excel(xw, sheet_name="Cut Price", index=False)
        plan = refresh_listings.load_price_plan(path)
        assert plan.loc[0, "item_id"] == "860042940452"
        assert plan.loc[0, "new_price"] == 2.79

    def test_duplicate_items_are_refused(self, tmp_path):
        path = _write_plan_csv(tmp_path, [{"item_id": "1", "new_price": 1}] * 2)
        with pytest.raises(ValueError, match="twice"):
            refresh_listings.load_price_plan(path)

    def test_group_needs_a_group_column(self, tmp_path):
        path = _write_plan_csv(tmp_path, [{"item_id": "1", "new_price": 1.29}])
        with pytest.raises(ValueError, match="test_group"):
            refresh_listings.load_price_plan(path, group="treat")


class TestPlanSkipReason:
    def _row(self, **kw):
        base = {"title": "2025 Topps Card", "price": 2.49, "new_price": 1.99, "watchers": 0}
        return pd.Series({**base, **kw})

    def test_a_valid_cut_passes(self):
        assert refresh_listings.plan_skip_reason(self._row(current_price=2.49)) is None

    @pytest.mark.parametrize(
        ("overrides", "fragment"),
        [
            ({"title": "1987 Fleer Barry Bonds PSA 9"}, "PSA"),
            ({"title": "1987 Fleer Barry Bonds psa 9"}, "PSA"),
            ({"watchers": 2}, "watched"),
            ({"current_price": 2.79}, "differs from the plan"),
            ({"new_price": 0.89}, "minimum"),
            ({"new_price": 2.49}, "not below"),
            ({"new_price": float("nan")}, "no new price"),
        ],
    )
    def test_reasons(self, overrides, fragment):
        assert fragment in refresh_listings.plan_skip_reason(self._row(**overrides))

    def test_graded_cards_are_skipped_even_when_watched_listings_are_allowed(self):
        reason = refresh_listings.plan_skip_reason(
            self._row(title="Willie Mays PSA 3", watchers=3), include_watched=True
        )
        assert "PSA" in reason


def _plan_ebay(active, offers_by_sku=None):
    """Fake EbayClient for plan runs: live listings, inventory offers, ads, Trading revise."""
    offers_by_sku = offers_by_sku or {}
    revised = []

    def find_offer(sku):
        raw = offers_by_sku.get(sku)
        return Offer.from_api(raw) if raw else None

    trading = SimpleNamespace(
        get_active_listings=lambda: active,
        get_item_details=lambda item_id: {"picture_urls": ["https://i/front"]},
        revise_price=lambda item_id, price: revised.append((item_id, price)),
    )
    inventory = SimpleNamespace(
        get_inventory_item=lambda sku: InventoryItem.from_api({**ITEM_RAW, "sku": sku}),
        find_offer=find_offer,
    )
    marketing = SimpleNamespace(get_campaign_ads=lambda: [])
    return SimpleNamespace(trading=trading, inventory=inventory, marketing=marketing), revised


def _live(item_id, sku, price, title="2025 Topps Card", watchers=None):
    return {
        "item_id": item_id,
        "sku": sku,
        "title": title,
        "price": str(price),
        "watchers": watchers,
    }


class TestSelectFromPlan:
    def test_joins_live_state_and_reports_missing_listings(self):
        ebay, _ = _plan_ebay([_live("999", "SKU1", 4.99)])
        plan = pd.DataFrame({"item_id": ["999", "404"], "new_price": [3.99, 1.99]})
        df = refresh_listings.select_from_plan(ebay, plan)
        by_id = df.set_index("item_id")
        assert by_id.loc["999", "skip_reason"] is None
        assert by_id.loc["999", "price"] == 4.99
        assert "not an active listing" in by_id.loc["404", "skip_reason"]


class TestPlanSnapshot:
    def test_new_price_lands_on_the_offer_and_unreachable_thresholds_go(self):
        offer = {
            **OFFER_RAW,
            "listing_policies": {
                **OFFER_RAW["listing_policies"],
                "best_offer_terms": {
                    "best_offer_enabled": True,
                    "auto_accept_price": {"value": "4.50", "currency": "USD"},
                    "auto_decline_price": {"value": "3.00", "currency": "USD"},
                },
            },
        }
        ebay, _ = _plan_ebay([], {"SKU1": offer})
        row = pd.Series({"sku": "SKU1", "item_id": "999", "title": "t", "price": 4.99})
        snap = refresh_listings.build_snapshot(
            row, ebay, None, settings=None, rehost=False, new_price=3.99
        )
        assert snap["offer_body"]["pricingSummary"]["price"]["value"] == 3.99
        terms = snap["offer_body"]["listingPolicies"]["bestOfferTerms"]
        assert "autoAcceptPrice" not in terms
        assert terms["autoDeclinePrice"]["value"] == "3.00"
        assert snap["dropped_best_offer_prices"] == ["autoAcceptPrice $4.50"]
        assert snap["price"] == 4.99 and snap["new_price"] == 3.99


class TestPlanRun:
    def _run(self, monkeypatch, tmp_path, ebay, plan_rows, **kw):
        monkeypatch.setattr(refresh_listings, "EbayClient", lambda: ebay)
        monkeypatch.setattr(
            refresh_listings,
            "get_settings",
            lambda: SimpleNamespace(paths=SimpleNamespace(exports_dir=str(tmp_path))),
        )
        refreshed = []
        monkeypatch.setattr(
            refresh_listings,
            "refresh_one",
            lambda snap, service: refreshed.append(snap) or "NEW-" + snap["item_id"],
        )
        monkeypatch.setattr(refresh_listings, "GCSClient", lambda: None)
        monkeypatch.setattr(
            refresh_listings, "rehost_live_pictures", lambda *a, **k: ["gs://front"]
        )
        plan = _write_plan_csv(tmp_path, plan_rows)
        report = refresh_listings.main(plan_path=plan, **kw)
        return report.set_index("old_item_id"), refreshed

    def _setup(self):
        active = [
            _live("999", "SKU1", 4.99),
            _live("888", None, 2.49),  # listed outside the Inventory API: no SKU
            _live("777", "SKU7", 9.99, title="Barry Bonds PSA 9"),
            _live("666", "SKU6", 1.99),  # SKU, but no Inventory API offer
            _live("555", "SKU5", 1.79),  # its only offer is left on an older listing
        ]
        offers = {
            "SKU1": {**OFFER_RAW, "sku": "SKU1"},
            "SKU5": {**OFFER_RAW, "sku": "SKU5", "status": "UNPUBLISHED"},
        }
        plan_rows = [
            {"item_id": "999", "current_price": 4.99, "new_price": 3.99},
            {"item_id": "888", "current_price": 2.49, "new_price": 1.99},
            {"item_id": "777", "current_price": 9.99, "new_price": 7.99},
            {"item_id": "666", "current_price": 1.99, "new_price": 1.49},
            {"item_id": "555", "current_price": 1.79, "new_price": 1.49},
        ]
        return active, offers, plan_rows

    def test_preview_routes_without_touching_ebay(self, monkeypatch, tmp_path):
        active, offers, plan_rows = self._setup()
        ebay, revised = _plan_ebay(active, offers)
        report, refreshed = self._run(monkeypatch, tmp_path, ebay, plan_rows)
        assert report.loc["999", "route"] == "refresh"
        assert report.loc["888", "route"] == "revise_in_place"
        assert report.loc["666", "route"] == "revise_in_place"
        assert report.loc["555", "route"] == "revise_in_place"
        assert report.loc["777", "status"] == "skipped"
        assert set(report.loc[["999", "888", "666", "555"], "status"]) == {"preview"}
        assert revised == [] and refreshed == []

    def test_apply_refreshes_at_the_new_price_and_revises_the_rest(self, monkeypatch, tmp_path):
        active, offers, plan_rows = self._setup()
        ebay, revised = _plan_ebay(active, offers)
        report, refreshed = self._run(monkeypatch, tmp_path, ebay, plan_rows, apply=True)
        assert [s["offer_body"]["pricingSummary"]["price"]["value"] for s in refreshed] == [3.99]
        assert report.loc["999", "new_item_id"] == "NEW-999"
        assert sorted(revised) == [("555", 1.49), ("666", 1.49), ("888", 1.99)]
        assert "777" not in {i for i, _ in revised}

    def test_limit_defers_the_rest(self, monkeypatch, tmp_path):
        active, offers, plan_rows = self._setup()
        ebay, revised = _plan_ebay(active, offers)
        report, refreshed = self._run(monkeypatch, tmp_path, ebay, plan_rows, apply=True, limit=1)
        # Highest price first; the skipped PSA card doesn't count toward the limit.
        assert report.loc["999", "status"] == "refreshed"
        assert set(report.loc[["888", "666", "555"], "status"]) == {"deferred"}
        assert revised == []


ET = ZoneInfo("America/New_York")


def _et(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=ET)


class TestScheduleSlots:
    # Explicit starts are refused once they're in the past, so pin the clock.
    NOW = _et("2026-12-01 12:00")

    def _take(self, n, **kw):
        return [t.astimezone(ET).strftime("%m-%d %H:%M") for t in islice(schedule_slots(**kw), n)]

    def test_hourly_slots_skip_the_quiet_hours(self):
        slots = self._take(5, every_minutes=60, start=datetime(2026, 12, 4, 23, 0), now=self.NOW)
        assert slots == ["12-04 23:00", "12-05 00:00", "12-05 06:00", "12-05 07:00", "12-05 08:00"]

    def test_slots_are_utc(self):
        first = next(
            schedule_slots(every_minutes=60, start=datetime(2026, 12, 5, 9, 0), now=self.NOW)
        )
        assert first.tzinfo == UTC and first.hour == 14  # 9am EST

    def test_default_start_is_the_next_hour_with_some_lead(self):
        now = _et("2026-12-04 14:40")
        assert self._take(1, every_minutes=60, now=now) == ["12-04 16:00"]
        assert self._take(1, every_minutes=60, now=_et("2026-12-04 14:10")) == ["12-04 15:00"]

    def test_default_start_skips_quiet_hours_too(self):
        assert self._take(1, every_minutes=60, now=_et("2026-12-05 00:50")) == ["12-05 06:00"]

    def test_no_quiet_hours(self):
        slots = self._take(
            3, every_minutes=60, quiet=None, start=datetime(2026, 12, 5, 0, 0), now=self.NOW
        )
        assert slots == ["12-05 00:00", "12-05 01:00", "12-05 02:00"]

    def test_quiet_hours_may_wrap_midnight(self):
        slots = self._take(
            3, every_minutes=60, quiet=(23, 7), start=datetime(2026, 12, 4, 22, 0), now=self.NOW
        )
        assert slots == ["12-04 22:00", "12-05 07:00", "12-05 08:00"]

    def test_daylight_saving_change_keeps_even_spacing(self):
        # 2027-03-14 2:00 EST -> 3:00 EDT; quiet hours off to watch the jump.
        slots = list(
            islice(
                schedule_slots(
                    every_minutes=60,
                    quiet=None,
                    start=datetime(2027, 3, 14, 0, 0),
                    now=self.NOW,
                ),
                4,
            )
        )
        gaps = {(b - a).total_seconds() for a, b in zip(slots, slots[1:], strict=False)}
        assert gaps == {3600}

    def test_a_past_start_is_refused_up_front(self):
        with pytest.raises(ValueError, match="not in the future"):
            schedule_slots(every_minutes=60, start=datetime(2020, 1, 1, 9, 0))

    def test_interval_must_be_positive(self):
        with pytest.raises(ValueError):
            schedule_slots(every_minutes=0)


class TestParseQuietHours:
    def test_parses(self):
        assert refresh_listings.parse_quiet_hours("1-6") == (1, 6)
        assert refresh_listings.parse_quiet_hours("23-7") == (23, 7)

    @pytest.mark.parametrize("text", ["1", "a-b", "6-6", "1-25"])
    def test_refuses_nonsense(self, text):
        with pytest.raises(ValueError):
            refresh_listings.parse_quiet_hours(text)


class TestScheduledPlanRun:
    _run = TestPlanRun._run
    _setup = TestPlanRun._setup

    def _scheduled_setup(self):
        active, offers, plan_rows = self._setup()
        active.append(_live("444", "SKU4", 3.49))
        offers["SKU4"] = {
            **OFFER_RAW,
            "sku": "SKU4",
            "listing": {"listing_id": "444", "listing_status": "ACTIVE"},
        }
        plan_rows.append({"item_id": "444", "current_price": 3.49, "new_price": 2.99})
        return active, offers, plan_rows

    def test_refreshes_take_slots_and_revisions_go_now(self, monkeypatch, tmp_path):
        active, offers, plan_rows = self._scheduled_setup()
        ebay, revised = _plan_ebay(active, offers)
        ebay.marketing = SimpleNamespace(
            get_campaign_ads=lambda: [
                {"campaign_id": "C1", "ad_id": "A1", "listing_id": "999", "bid_percentage": "12.5"}
            ]
        )
        report, refreshed = self._run(
            monkeypatch,
            tmp_path,
            ebay,
            plan_rows,
            apply=True,
            schedule_every=60,
            schedule_start=datetime(2099, 1, 1, 0, 0),
        )
        # Price-descending: 999 ($4.99) gets the first slot, 444 ($3.49) the next
        # one after the 1-6am quiet hours.
        assert [s["offer_body"]["listingStartDate"] for s in refreshed] == [
            "2099-01-01T05:00:00.000Z",
            "2099-01-01T11:00:00.000Z",
        ]
        assert report.loc["444", "scheduled_start_local"] == "2099-01-01 06:00 EST"
        # Automated campaigns own promotion: no ad deleted or created.
        assert all(s["ad_id"] is None and s["campaign_id"] is None for s in refreshed)
        # In-place revisions can't be scheduled; they apply at once with no slot.
        assert sorted(revised) == [("555", 1.49), ("666", 1.49), ("888", 1.99)]
        assert report.loc[["888", "666", "555"], "scheduled_start_utc"].isna().all()

    def test_preview_reports_the_schedule(self, monkeypatch, tmp_path):
        active, offers, plan_rows = self._scheduled_setup()
        ebay, revised = _plan_ebay(active, offers)
        report, refreshed = self._run(
            monkeypatch,
            tmp_path,
            ebay,
            plan_rows,
            schedule_every=90,
            schedule_start=datetime(2099, 1, 1, 9, 0),
        )
        assert refreshed == [] and revised == []
        assert list(report.loc[["999", "444"], "scheduled_start_local"]) == [
            "2099-01-01 09:00 EST",
            "2099-01-01 10:30 EST",
        ]

    def test_scheduling_needs_a_plan(self):
        with pytest.raises(ValueError, match="from-plan"):
            refresh_listings.main(skus=["SKU1"], schedule_every=60)


class TestRestoreScheduled:
    def _snap(self, tmp_path, start):
        snap = {
            "sku": "SKU1",
            "inventory_item_body": {},
            "offer_body": {"sku": "SKU1", "listingStartDate": start},
            "campaign_id": None,
        }
        path = tmp_path / "SKU1.json"
        path.write_text(json.dumps(snap))
        return path

    def _restore(self, monkeypatch, path):
        seen = []

        class FakeService:
            def __init__(self, ebay):
                pass

            def recreate_listing(self, **kw):
                seen.append(kw["offer_body"])
                return {"publish": {"listingId": "1000"}}

        monkeypatch.setattr(refresh_listings, "EbayClient", lambda: None)
        monkeypatch.setattr(refresh_listings, "ListingService", FakeService)
        refresh_listings.restore(path)
        return seen[0]

    def test_a_passed_slot_relists_now(self, monkeypatch, tmp_path):
        body = self._restore(monkeypatch, self._snap(tmp_path, "2020-01-01T05:00:00.000Z"))
        assert "listingStartDate" not in body

    def test_a_future_slot_is_kept(self, monkeypatch, tmp_path):
        body = self._restore(monkeypatch, self._snap(tmp_path, "2099-01-01T05:00:00.000Z"))
        assert body["listingStartDate"] == "2099-01-01T05:00:00.000Z"

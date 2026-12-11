"""Trading client: connection reuse, concurrency, quota handling, GetMyeBaySelling paging,
buyer-side GetOrders (purchases)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest

from shoebox.clients.ebay.trading import TradingClient


def _client(monkeypatch) -> TradingClient:
    """A client with no credentials read and no network wired up."""
    monkeypatch.setattr(TradingClient, "_authenticate", lambda self: None)
    client = TradingClient()
    client.token = "test-token"
    return client


class TestSession:
    def test_calls_reuse_one_pooled_session(self, monkeypatch):
        client = _client(monkeypatch)
        assert client._session is not None

        adapter = client._session.get_adapter("https://api.ebay.com/ws/api.dll")
        assert adapter._pool_maxsize >= TradingClient.pool_size

    def test_trading_calls_go_through_the_session(self, monkeypatch):
        client = _client(monkeypatch)
        seen = []

        class FakeResponse:
            text = "<GetItemResponse><Ack>Success</Ack></GetItemResponse>"

            def raise_for_status(self):
                pass

        monkeypatch.setattr(
            client._session,
            "post",
            lambda *a, **kw: seen.append(a) or FakeResponse(),
        )
        client._trading_call(call_name="GetItem", body="<x/>", site_id="0", compatibility_level="1")
        assert len(seen) == 1

    def test_no_silent_retries_on_mutating_calls(self, monkeypatch):
        # A replayed ReviseFixedPriceItem/EndItem is worse than a visible error.
        client = _client(monkeypatch)
        adapter = client._session.get_adapter("https://api.ebay.com/ws/api.dll")
        assert adapter.max_retries.total == 0


class TestGetItemDetailsBulk:
    def test_results_keep_the_requested_order(self, monkeypatch):
        client = _client(monkeypatch)
        monkeypatch.setattr(
            TradingClient,
            "get_item_details",
            lambda self, item_id, **kw: {"item_id": item_id},
        )

        ids = [str(i) for i in range(50)]
        details, failures = client.get_item_details_bulk(ids, max_workers=8)

        assert [d["item_id"] for d in details] == ids
        assert failures == {}

    def test_a_failed_item_is_collected_not_raised(self, monkeypatch):
        client = _client(monkeypatch)

        def flaky(self, item_id, **kw):
            if item_id == "2":
                raise RuntimeError("GetItem exploded")
            return {"item_id": item_id}

        monkeypatch.setattr(TradingClient, "get_item_details", flaky)
        details, failures = client.get_item_details_bulk(["1", "2", "3"], max_workers=4)

        assert [d["item_id"] for d in details] == ["1", "3"]
        assert "GetItem exploded" in failures["2"]

    def test_calls_actually_overlap(self, monkeypatch):
        client = _client(monkeypatch)
        barrier = threading.Barrier(4, timeout=5)

        def blocking(self, item_id, **kw):
            # Deadlocks unless four calls are genuinely in flight together.
            barrier.wait()
            return {"item_id": item_id}

        monkeypatch.setattr(TradingClient, "get_item_details", blocking)
        details, failures = client.get_item_details_bulk(["1", "2", "3", "4"], max_workers=4)
        assert len(details) == 4

    def test_workers_never_exceed_the_connection_pool(self, monkeypatch):
        client = _client(monkeypatch)
        peak = 0
        live = 0
        lock = threading.Lock()

        def counting(self, item_id, **kw):
            nonlocal peak, live
            with lock:
                live += 1
                peak = max(peak, live)
            try:
                return {"item_id": item_id}
            finally:
                with lock:
                    live -= 1

        monkeypatch.setattr(TradingClient, "get_item_details", counting)
        client.get_item_details_bulk([str(i) for i in range(80)], max_workers=1000)
        assert peak <= TradingClient.pool_size

    def test_progress_is_reported(self, monkeypatch):
        client = _client(monkeypatch)
        monkeypatch.setattr(
            TradingClient, "get_item_details", lambda self, item_id, **kw: {"item_id": item_id}
        )
        seen = []
        client.get_item_details_bulk(
            ["1", "2", "3"], max_workers=2, on_progress=lambda d, t: seen.append((d, t))
        )
        assert [d for d, _ in seen] == [1, 2, 3]
        assert {t for _, t in seen} == {3}

    def test_empty_input_makes_no_calls(self, monkeypatch):
        client = _client(monkeypatch)

        def explode(self, item_id, **kw):
            raise AssertionError("should not be called")

        monkeypatch.setattr(TradingClient, "get_item_details", explode)
        assert client.get_item_details_bulk([]) == ([], {})


class TestPartialSnapshotGuard:
    def test_too_many_failures_aborts_before_writing(self, monkeypatch):
        from shoebox.pipelines import sync_active_listing_details as mod

        listings = [{"item_id": str(i), "title": f"card {i}"} for i in range(20)]
        # 5 of 20 fail = 25%, over the 10% ceiling.
        failures = {str(i): "boom" for i in range(5)}
        details = [{"item_id": str(i), "start_time": "2026-01-01T00:00:00Z"} for i in range(5, 20)]

        class FakeLegacy:
            def get_active_listings(self):
                return listings

            def get_item_details_bulk(self, item_ids, **kw):
                return details, failures

        class FakeEbay:
            trading = FakeLegacy()

        wrote = []
        monkeypatch.setattr(mod, "EbayClient", lambda: FakeEbay())
        monkeypatch.setattr(mod, "GCSClient", lambda: None)
        monkeypatch.setattr(mod, "BigQueryClient", lambda: None)
        monkeypatch.setattr(mod, "notify_best_effort", lambda *a, **kw: None)
        monkeypatch.setattr(mod, "write_jsonl", lambda *a, **kw: wrote.append(a))

        with pytest.raises(RuntimeError, match="refusing to write a partial snapshot"):
            mod.sync_active_listing_details()
        assert wrote == []

    def test_variation_listings_are_not_fetched(self, monkeypatch):
        from shoebox.pipelines import sync_active_listing_details as mod

        listings = [
            {"item_id": "1", "title": "2025 Topps - Jones #12"},
            {"item_id": "2", "title": "Complete Your Set - 2025 Topps Series 1"},
        ]
        asked = {}

        class FakeLegacy:
            def get_active_listings(self):
                return listings

            def get_item_details_bulk(self, item_ids, **kw):
                asked["ids"] = item_ids
                raise SystemExit  # stop before the GCS/BigQuery leg

        class FakeEbay:
            trading = FakeLegacy()

        monkeypatch.setattr(mod, "EbayClient", lambda: FakeEbay())
        monkeypatch.setattr(mod, "GCSClient", lambda: None)
        monkeypatch.setattr(mod, "BigQueryClient", lambda: None)
        monkeypatch.setattr(mod, "notify_best_effort", lambda *a, **kw: None)

        with pytest.raises(SystemExit):
            mod.sync_active_listing_details()
        assert asked["ids"] == ["1"]


class TestQuotaExhaustion:
    """Error 518 is a daily allowance, so the only sane response is to stop."""

    def test_quota_error_is_raised_as_its_own_type(self, monkeypatch):
        from shoebox.clients.ebay.trading import TradingQuotaExceeded

        client = _client(monkeypatch)

        class FakeResponse:
            text = """<GetItemResponse><Ack>Failure</Ack><Errors>
                <ErrorCode>518</ErrorCode><SeverityCode>Error</SeverityCode>
                <ShortMessage>Your application has exceeded usage limit on this call</ShortMessage>
                </Errors></GetItemResponse>"""

            def raise_for_status(self):
                pass

        monkeypatch.setattr(client._session, "post", lambda *a, **kw: FakeResponse())
        with pytest.raises(TradingQuotaExceeded, match="daily call allowance"):
            client._trading_call(
                call_name="GetItem", body="<x/>", site_id="0", compatibility_level="1"
            )

    def test_other_failures_stay_ordinary_errors(self, monkeypatch):
        from shoebox.clients.ebay.trading import TradingQuotaExceeded

        client = _client(monkeypatch)

        class FakeResponse:
            text = """<GetItemResponse><Ack>Failure</Ack><Errors>
                <ErrorCode>17</ErrorCode><ShortMessage>Item not found</ShortMessage>
                </Errors></GetItemResponse>"""

            def raise_for_status(self):
                pass

        monkeypatch.setattr(client._session, "post", lambda *a, **kw: FakeResponse())
        with pytest.raises(RuntimeError) as excinfo:
            client._trading_call(
                call_name="GetItem", body="<x/>", site_id="0", compatibility_level="1"
            )
        assert not isinstance(excinfo.value, TradingQuotaExceeded)

    def test_the_sweep_stops_instead_of_hammering_the_wall(self, monkeypatch):
        from shoebox.clients.ebay.trading import TradingQuotaExceeded

        client = _client(monkeypatch)
        attempted = []

        def quota_after_10(self, item_id, **kw):
            attempted.append(item_id)
            if len(attempted) > 10:
                raise TradingQuotaExceeded("allowance gone")
            return {"item_id": item_id}

        monkeypatch.setattr(TradingClient, "get_item_details", quota_after_10)

        with pytest.raises(TradingQuotaExceeded, match="Fetched"):
            client.get_item_details_bulk([str(i) for i in range(500)], max_workers=4)

        # Nowhere near all 500 -- the remaining work was cancelled.
        assert len(attempted) < 100


class TestGetMyeBaySelling:
    """One pager behind active / scheduled / out-of-stock, so they cannot drift apart."""

    @staticmethod
    def _item(item_id, quantity="1", sold="0", price="12.34"):
        return {
            "ItemID": item_id,
            "Title": f"card {item_id}",
            "SKU": f"S{item_id}",
            "Quantity": quantity,
            "WatchCount": "3",
            "SellingStatus": {
                "ListingStatus": "Active",
                "QuantitySold": sold,
                "CurrentPrice": {"@currencyID": "USD", "#text": price},
            },
            "ListingDetails": {
                "StartTime": "2026-01-01T00:00:00.000Z",
                "EndTime": "2026-02-01T00:00:00.000Z",
                "ViewItemURL": f"https://www.ebay.com/itm/{item_id}",
            },
        }

    def _client_with_pages(self, monkeypatch, list_name, pages):
        client = _client(monkeypatch)
        bodies: list[str] = []

        def fake_call(self, *, call_name, body, site_id, compatibility_level, timeout=60):
            assert call_name == "GetMyeBaySelling"
            bodies.append(body)
            page = pages[len(bodies) - 1]
            return {
                list_name: {
                    "ItemArray": {"Item": page},
                    "PaginationResult": {"TotalNumberOfPages": str(len(pages))},
                }
            }

        monkeypatch.setattr(TradingClient, "_trading_call", fake_call)
        return client, bodies

    def test_pages_until_ebays_reported_last_page_and_keeps_order(self, monkeypatch):
        # Page 2 is a single item: xmltodict gives a dict, not a one-element list.
        pages = [[self._item("1"), self._item("2")], self._item("3")]
        client, bodies = self._client_with_pages(monkeypatch, "ActiveList", pages)

        listings = client.get_active_listings()

        assert [x["item_id"] for x in listings] == ["1", "2", "3"]
        assert len(bodies) == 2
        assert "<ActiveList>" in bodies[0] and "<Sort>TimeLeft</Sort>" in bodies[0]
        assert "<PageNumber>2</PageNumber>" in bodies[1]

    def test_flattened_shape(self, monkeypatch):
        client, _ = self._client_with_pages(monkeypatch, "ActiveList", [[self._item("1")]])
        (row,) = client.get_active_listings()
        assert row == {
            "item_id": "1",
            "title": "card 1",
            "sku": "S1",
            "listing_status": "Active",
            "quantity": "1",
            "quantity_sold": "0",
            "price": "12.34",
            "currency": "USD",
            "start_time": "2026-01-01T00:00:00.000Z",
            "end_time": "2026-02-01T00:00:00.000Z",
            "watchers": "3",
            "view_item_url": "https://www.ebay.com/itm/1",
        }

    def test_scheduled_uses_its_own_container_and_sort(self, monkeypatch):
        client, bodies = self._client_with_pages(monkeypatch, "ScheduledList", [[self._item("9")]])
        assert [x["item_id"] for x in client.get_scheduled_listings()] == ["9"]
        assert "<ScheduledList>" in bodies[0] and "<Sort>StartTime</Sort>" in bodies[0]

    def test_out_of_stock_keeps_only_fully_sold_listings_as_ints(self, monkeypatch):
        pages = [
            [
                self._item("sold-out", quantity="2", sold="2"),
                self._item("in-stock", quantity="2", sold="1"),
                self._item("garbage", quantity="n/a", sold="0"),
            ]
        ]
        client, _ = self._client_with_pages(monkeypatch, "ActiveList", pages)
        (row,) = client.get_out_of_stock_listings()
        assert row["item_id"] == "sold-out"
        assert (row["quantity"], row["quantity_sold"], row["quantity_remaining"]) == (2, 2, 0)

    def test_max_pages_caps_the_sweep(self, monkeypatch):
        pages = [[self._item("1")], [self._item("2")], [self._item("3")]]
        client, bodies = self._client_with_pages(monkeypatch, "ActiveList", pages)
        assert len(client.get_active_listings(max_pages=2)) == 2
        assert len(bodies) == 2

    def test_raw_nodes_are_available_for_callers_needing_more_fields(self, monkeypatch):
        item = {**self._item("1"), "ListingType": "FixedPriceItem"}
        client, _ = self._client_with_pages(monkeypatch, "ActiveList", [[item]])
        (node,) = client.get_my_ebay_selling_items("ActiveList", sort="TimeLeft")
        assert node["ListingType"] == "FixedPriceItem"

    def test_unknown_list_names_are_rejected_before_any_call(self, monkeypatch):
        client = _client(monkeypatch)
        with pytest.raises(ValueError, match="Unknown GetMyeBaySelling list"):
            client.get_my_ebay_selling_items("<Evil>", sort="TimeLeft")


class TestGetWatchList:
    """GetMyeBayBuying WatchList: the account's buyer-side watch list."""

    @staticmethod
    def _item(item_id, price="12.34"):
        return {
            "ItemID": item_id,
            "Title": f"card {item_id}",
            "ListingType": "Chinese",
            "Quantity": "1",
            "TimeLeft": "P1DT2H3M4S",
            "BuyItNowPrice": {"@currencyID": "USD", "#text": "50.00"},
            "Seller": {"UserID": f"seller-{item_id}", "FeedbackScore": "100"},
            "SellingStatus": {
                "ListingStatus": "Active",
                "BidCount": "2",
                "CurrentPrice": {"@currencyID": "USD", "#text": price},
            },
            "ListingDetails": {
                "StartTime": "2026-01-01T00:00:00.000Z",
                "EndTime": "2026-02-01T00:00:00.000Z",
                "ViewItemURL": f"https://www.ebay.com/itm/{item_id}",
            },
            "PictureDetails": {"GalleryURL": f"https://i.ebayimg.com/{item_id}.jpg"},
        }

    def _client_with_pages(self, monkeypatch, pages):
        client = _client(monkeypatch)
        bodies: list[str] = []

        def fake_call(self, *, call_name, body, site_id, compatibility_level, timeout=60):
            assert call_name == "GetMyeBayBuying"
            bodies.append(body)
            page = pages[len(bodies) - 1]
            return {
                "WatchList": {
                    "ItemArray": {"Item": page},
                    "PaginationResult": {"TotalNumberOfPages": str(len(pages))},
                }
            }

        monkeypatch.setattr(TradingClient, "_trading_call", fake_call)
        return client, bodies

    def test_pages_until_last_page_and_keeps_order(self, monkeypatch):
        # Page 2 is a single item: xmltodict gives a dict, not a one-element list.
        pages = [[self._item("1"), self._item("2")], self._item("3")]
        client, bodies = self._client_with_pages(monkeypatch, pages)

        watched = client.get_watch_list()

        assert [x["item_id"] for x in watched] == ["1", "2", "3"]
        assert len(bodies) == 2
        assert "<WatchList>" in bodies[0] and "<Sort>EndTime</Sort>" in bodies[0]
        assert "<PageNumber>2</PageNumber>" in bodies[1]

    def test_flattened_shape(self, monkeypatch):
        client, _ = self._client_with_pages(monkeypatch, [[self._item("1")]])
        (row,) = client.get_watch_list()
        assert row == {
            "item_id": "1",
            "title": "card 1",
            "seller": "seller-1",
            "listing_type": "Chinese",
            "listing_status": "Active",
            "price": "12.34",
            "currency": "USD",
            "buy_it_now_price": "50.00",
            "bid_count": "2",
            "quantity": "1",
            "time_left": "P1DT2H3M4S",
            "start_time": "2026-01-01T00:00:00.000Z",
            "end_time": "2026-02-01T00:00:00.000Z",
            "view_item_url": "https://www.ebay.com/itm/1",
            "gallery_url": "https://i.ebayimg.com/1.jpg",
        }

    def test_empty_watch_list_returns_no_rows(self, monkeypatch):
        client = _client(monkeypatch)
        monkeypatch.setattr(
            TradingClient,
            "_trading_call",
            lambda self, **kw: {"WatchList": {"PaginationResult": {"TotalNumberOfPages": "0"}}},
        )
        assert client.get_watch_list() == []

    def test_sort_is_escaped_and_max_pages_caps_the_sweep(self, monkeypatch):
        pages = [[self._item("1")], [self._item("2")], [self._item("3")]]
        client, bodies = self._client_with_pages(monkeypatch, pages)
        assert len(client.get_watch_list(sort="Current<Price", max_pages=2)) == 2
        assert len(bodies) == 2
        assert "<Sort>Current&lt;Price</Sort>" in bodies[0]

    def test_raw_nodes_are_available(self, monkeypatch):
        client, _ = self._client_with_pages(monkeypatch, [[self._item("1")]])
        (node,) = client.get_watch_list_items()
        assert node["Seller"]["FeedbackScore"] == "100"


class TestGetPurchases:
    """GetOrders as buyer: paging, the 90-day window, and the per-line flatten."""

    NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    @staticmethod
    def _money(amount):
        return {"@currencyID": "USD", "#text": amount}

    def _txn(self, item_id, txn_id, price, shipping, tax, **extra):
        return {
            "OrderLineItemID": f"{item_id}-{txn_id}",
            "TransactionID": txn_id,
            "Item": {"ItemID": item_id, "Title": f"card {item_id}"},
            "QuantityPurchased": "1",
            "TransactionPrice": self._money(price),
            "ActualShippingCost": self._money(shipping),
            "Taxes": {"TotalTaxAmount": self._money(tax)},
            "CreatedDate": "2026-11-16T02:32:09.000Z",
            "Status": {"InquiryStatus": "NotApplicable", "ReturnStatus": "NotApplicable"},
            **extra,
        }

    def _order(self, order_id, txns, total="40.32", **extra):
        return {
            "OrderID": order_id,
            "OrderStatus": "Completed",
            "CancelStatus": "NotApplicable",
            "CheckoutStatus": {"Status": "Complete", "PaymentMethod": "PayPal"},
            "SellerUserID": "garretts_closet",
            "CreatedTime": "2026-11-16T03:15:42.000Z",
            "PaidTime": "2026-11-16T03:15:42.186Z",
            "ShippedTime": "2026-11-20T21:56:35.000Z",
            "Subtotal": self._money("34.5"),
            "Total": self._money(total),
            "AmountPaid": self._money(total),
            "ShippingServiceSelected": {
                "ShippingService": "US_eBayStandardEnvelope",
                "ShippingServiceCost": self._money("2.5"),
                "ShippingPackageInfo": {"ActualDeliveryTime": "2026-11-27T17:18:00.000Z"},
            },
            # Deliberately present: none of it may reach a row.
            "ShippingAddress": {"Name": "Buyer Name", "Phone": "5555555555"},
            "TransactionArray": {"Transaction": txns},
            **extra,
        }

    def _client_with_pages(self, monkeypatch, pages):
        client = _client(monkeypatch)
        bodies: list[str] = []

        def fake_call(self, *, call_name, body, site_id, compatibility_level, timeout=60):
            assert call_name == "GetOrders"
            bodies.append(body)
            index = len(bodies) - 1
            return {
                "OrderArray": {"Order": pages[index]},
                "HasMoreOrders": "true" if index < len(pages) - 1 else "false",
            }

        monkeypatch.setattr(TradingClient, "_trading_call", fake_call)
        return client, bodies

    def test_pages_on_has_more_orders_and_asks_as_buyer(self, monkeypatch):
        # Page 2 is a single order: xmltodict gives a dict, not a list.
        pages = [
            [self._order("A", self._txn("1", "11", "25.0", "1.25", "2.53"))],
            self._order("B", self._txn("2", "22", "9.5", "1.25", "1.04")),
        ]
        client, bodies = self._client_with_pages(monkeypatch, pages)

        orders = client.get_purchase_orders(now=self.NOW)

        assert [o["OrderID"] for o in orders] == ["A", "B"]
        assert "<OrderRole>Buyer</OrderRole>" in bodies[0]
        assert "<OrderStatus>All</OrderStatus>" in bodies[0]
        assert "<PageNumber>2</PageNumber>" in bodies[1]

    def test_window_stays_inside_ebays_90_days(self, monkeypatch):
        client, bodies = self._client_with_pages(monkeypatch, [[]])
        client.get_purchase_orders(now=self.NOW)
        # 90 days back from 2026-12-02 12:00Z is 2026-09-03 12:00Z; the margin
        # keeps the request just inside it.
        assert "<CreateTimeFrom>2026-09-03T12:15:00.000Z</CreateTimeFrom>" in bodies[0]
        assert "<CreateTimeTo>2026-12-02T12:00:00.000Z</CreateTimeTo>" in bodies[0]

    @pytest.mark.parametrize("days", [0, 91])
    def test_days_outside_ebays_limit_are_refused(self, monkeypatch, days):
        client, bodies = self._client_with_pages(monkeypatch, [[]])
        with pytest.raises(ValueError):
            client.get_purchase_orders(days=days)
        assert bodies == []

    def test_empty_page_stops_even_if_has_more_says_true(self, monkeypatch):
        client = _client(monkeypatch)
        calls = []
        monkeypatch.setattr(
            TradingClient,
            "_trading_call",
            lambda self, **kw: calls.append(kw) or {"HasMoreOrders": "true"},
        )
        assert client.get_purchases(now=self.NOW) == []
        assert len(calls) == 1

    def test_one_row_per_line_with_its_share_of_shipping_and_tax(self, monkeypatch):
        tracked = {
            "ShippingDetails": {
                "ShipmentTrackingDetails": {
                    "ShippingCarrierUsed": "USPS",
                    "ShipmentTrackingNumber": "9400100000000000000000",
                }
            },
            "ShippingServiceSelected": {
                "ShippingPackageInfo": {
                    "ActualDeliveryTime": "2026-11-25T10:00:00.000Z",
                    "EstimatedDeliveryTimeMin": "2026-11-22T08:00:00.000Z",
                    "EstimatedDeliveryTimeMax": "2026-11-26T08:00:00.000Z",
                }
            },
        }
        order = self._order(
            "04-15447-30296",
            [
                self._txn("237172065818", "10086339429303", "25.0", "1.25", "2.53", **tracked),
                self._txn("237172065819", "10086339429304", "9.5", "1.25", "1.04"),
            ],
        )
        client, _ = self._client_with_pages(monkeypatch, [[order]])

        first, second = client.get_purchases(now=self.NOW)

        assert first == {
            "order_id": "04-15447-30296",
            "order_line_item_id": "237172065818-10086339429303",
            "item_id": "237172065818",
            "transaction_id": "10086339429303",
            "title": "card 237172065818",
            "variation_title": None,
            "seller": "garretts_closet",
            "order_status": "Completed",
            "cancel_status": "NotApplicable",
            "checkout_status": "Complete",
            "payment_method": "PayPal",
            "quantity": "1",
            "item_price": "25.0",
            "shipping_cost": "1.25",
            "tax": "2.53",
            "currency": "USD",
            "order_subtotal": "34.5",
            "order_shipping_cost": "2.5",
            "order_total": "40.32",
            "amount_paid": "40.32",
            "order_refund_amount": "0",
            "shipping_service": "US_eBayStandardEnvelope",
            "tracking_number": "9400100000000000000000",
            "shipping_carrier": "USPS",
            "inquiry_status": "NotApplicable",
            "return_status": "NotApplicable",
            "purchased_time": "2026-11-16T02:32:09.000Z",
            "paid_time": "2026-11-16T03:15:42.186Z",
            "shipped_time": "2026-11-20T21:56:35.000Z",
            "estimated_delivery_min": "2026-11-22T08:00:00.000Z",
            "estimated_delivery_max": "2026-11-26T08:00:00.000Z",
            # The line's own delivery time wins over the order's.
            "delivered_time": "2026-11-25T10:00:00.000Z",
            "view_item_url": "https://www.ebay.com/itm/237172065818",
        }
        # No tracking on the second line; delivery falls back to the order's.
        assert second["tracking_number"] is None and second["shipping_carrier"] is None
        assert second["delivered_time"] == "2026-11-27T17:18:00.000Z"
        assert second["order_id"] == first["order_id"]

    def test_refunds_are_summed_and_failed_ones_ignored(self, monkeypatch):
        refunds = {
            "Refunds": {
                "Refund": [
                    {"RefundStatus": "Succeeded", "RefundAmount": self._money("-3.91")},
                    {"RefundStatus": "Succeeded", "RefundAmount": self._money("-0.25")},
                    {"RefundStatus": "Failed", "RefundAmount": self._money("-99.00")},
                ]
            }
        }
        order = self._order(
            "01-15229-70150",
            self._txn("1", "11", "2.55", "1.36", "0.25", Status={"InquiryStatus": "x"}),
            total="0.0",
            MonetaryDetails=refunds,
        )
        client, _ = self._client_with_pages(monkeypatch, [[order]])
        (row,) = client.get_purchases(now=self.NOW)
        assert row["order_refund_amount"] == "4.16"
        assert row["order_total"] == "0.0"
        assert row["item_price"] == "2.55"

    def test_multiple_tracking_numbers_are_joined(self, monkeypatch):
        shipping = {
            "ShippingDetails": {
                "ShipmentTrackingDetails": [
                    {"ShippingCarrierUsed": "USPS", "ShipmentTrackingNumber": "AAA"},
                    {"ShippingCarrierUsed": "UPS", "ShipmentTrackingNumber": "BBB"},
                    {"ShippingCarrierUsed": "USPS"},
                ]
            }
        }
        order = self._order("A", self._txn("1", "11", "5.0", "1.0", "0.5", **shipping))
        client, _ = self._client_with_pages(monkeypatch, [[order]])
        (row,) = client.get_purchases(now=self.NOW)
        assert row["tracking_number"] == "AAA, BBB"
        assert row["shipping_carrier"] == "USPS, UPS"


class TestRevisePrice:
    def test_sends_start_price_and_returns_it(self, monkeypatch):
        client = _client(monkeypatch)
        sent = []

        def fake_call(self, *, call_name, body, site_id, compatibility_level, timeout=60):
            sent.append((call_name, body))
            return {"Ack": "Success", "ItemID": "123"}

        monkeypatch.setattr(TradingClient, "_trading_call", fake_call)
        out = client.revise_price("123", 1.5)
        assert out == {"ack": "Success", "item_id": "123", "price": 1.5}
        call_name, body = sent[0]
        assert call_name == "ReviseFixedPriceItem"
        assert "<ItemID>123</ItemID>" in body
        assert '<StartPrice currencyID="USD">1.50</StartPrice>' in body

    def test_refuses_prices_under_ebays_minimum(self, monkeypatch):
        client = _client(monkeypatch)
        with pytest.raises(ValueError, match="minimum"):
            client.revise_price("123", 0.5)

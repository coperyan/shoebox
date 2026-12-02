import json
from pathlib import Path

import pytest

from shoebox.clients.ebay.trading import TradingQuotaExceeded
from shoebox.pipelines import sync_purchases as mod

PURCHASES = [
    {
        "order_id": "04-15447-30296",
        "order_line_item_id": "237172065818-10086339429303",
        "item_id": "237172065818",
        "transaction_id": "10086339429303",
        "title": "2014 Bowman Chrome Matt Cain Gold Refractor /50",
        "variation_title": None,
        "seller": "garretts_closet",
        "order_status": "Completed",
        "cancel_status": "NotApplicable",
        "checkout_status": "Complete",
        "payment_method": "PayPal",
        "quantity": "2",
        "item_price": "12.5",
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
        "estimated_delivery_min": None,
        "estimated_delivery_max": None,
        "delivered_time": "2026-11-27T17:18:00.000Z",
        "view_item_url": "https://www.ebay.com/itm/237172065818",
    },
    {
        "order_id": "19-15316-84460",
        "order_line_item_id": "1-2",
        "item_id": "1",
        "title": "Cancelled order",
        "order_status": "Cancelled",
        "quantity": "1",
        "item_price": None,
        "order_total": "0.0",
        "order_refund_amount": "9.02",
        "purchased_time": "not a time",
    },
]


def _schema_names() -> list[str]:
    raw = json.loads(mod.SCHEMA_PATH.read_text("utf-8"))
    return [f["name"] for f in raw]


class TestBuildRows:
    def test_rows_match_schema_exactly(self):
        # load_jsonl_from_gcs does not ignore unknown fields, so a key the
        # schema lacks would fail the whole load.
        for row in mod.build_purchase_rows(PURCHASES, file_date="2026-12-02T00:00:00Z"):
            assert list(row) == _schema_names()

    def test_types_and_line_total(self):
        (row, _) = mod.build_purchase_rows(PURCHASES, file_date="2026-12-02T00:00:00Z")
        assert row["quantity"] == 2
        assert row["item_price"] == 12.5
        # 12.50 x 2 + 1.25 shipping + 2.53 tax, without float drift.
        assert row["line_total"] == 28.78
        assert row["order_refund_amount"] == 0
        assert row["purchased_time"] == "2026-11-16T02:32:09Z"
        assert row["paid_time"] == "2026-11-16T03:15:42Z"
        assert row["file_date"] == "2026-12-02T00:00:00Z"

    def test_missing_and_bad_values_become_null(self):
        (_, row) = mod.build_purchase_rows(PURCHASES, file_date="2026-12-02T00:00:00Z")
        assert row["item_price"] is None
        assert row["line_total"] is None
        assert row["purchased_time"] is None
        assert row["order_refund_amount"] == 9.02
        assert row["tracking_number"] is None


class TestCurrentTableSql:
    def test_dedups_on_the_line_and_keeps_the_newest_snapshot(self):
        sql = Path("configs/bigquery/queries", mod.CURRENT_TABLE_SQL).read_text("utf-8")
        assert "`ebay.purchases_current`" in sql
        assert "PARTITION BY order_line_item_id ORDER BY file_date DESC" in sql
        assert "order_line_item_id" in _schema_names()


class TestPipeline:
    def _patch(self, monkeypatch, tmp_path, trading):
        class FakeEbay:
            pass

        FakeEbay.trading = trading
        calls: dict[str, list] = {"uploads": [], "loads": [], "queries": [], "notes": []}

        class FakeGCS:
            def upload_text(self, **kw):
                calls["uploads"].append(kw)

        class FakeBQ:
            def load_jsonl_from_gcs(self, **kw):
                calls["loads"].append(kw)

            def run_query(self, **kw):
                calls["queries"].append(kw)

        class Settings:
            class paths:
                exports_dir = str(tmp_path)

            class gcs:
                ebay_bucket = "bucket"

            class bigquery:
                ebay_dataset = "ebay"

            class slack:
                notify_channel = "c"

        monkeypatch.setattr(mod, "EbayClient", lambda: FakeEbay())
        monkeypatch.setattr(mod, "GCSClient", lambda: FakeGCS())
        monkeypatch.setattr(mod, "BigQueryClient", lambda: FakeBQ())
        monkeypatch.setattr(mod, "get_settings", lambda: Settings)
        monkeypatch.setattr(mod, "notify_best_effort", lambda ch, msg: calls["notes"].append(msg))
        return calls

    def test_writes_uploads_loads_and_rebuilds_current(self, monkeypatch, tmp_path):
        seen_days = []

        class FakeTrading:
            def get_purchases(self, *, days):
                seen_days.append(days)
                return PURCHASES

        calls = self._patch(monkeypatch, tmp_path, FakeTrading())
        mod.sync_purchases()

        assert seen_days == [90]
        written = (tmp_path / "jsonl/purchases.jsonl").read_text("utf-8").splitlines()
        assert len(written) == 2
        (upload,) = calls["uploads"]
        (load,) = calls["loads"]
        assert upload["object_name"].startswith("logs/purchases/purchases_")
        assert load["object_name"] == upload["object_name"]
        assert load["table"] == "purchases"
        assert load["write_disposition"] == "WRITE_APPEND"
        assert calls["queries"] == [{"sql": "tbl_purchases_current.sql", "return_df": False}]
        assert "2 order(s), 2 line item(s)" in calls["notes"][-1]

    def test_no_purchases_loads_nothing(self, monkeypatch, tmp_path):
        class FakeTrading:
            def get_purchases(self, *, days):
                return []

        calls = self._patch(monkeypatch, tmp_path, FakeTrading())
        mod.sync_purchases(days=7)
        assert calls["uploads"] == [] and calls["loads"] == [] and calls["queries"] == []
        assert "no purchases in the last 7 days" in calls["notes"][-1]

    def test_quota_exhaustion_stops_before_writing(self, monkeypatch, tmp_path):
        class FakeTrading:
            def get_purchases(self, *, days):
                raise TradingQuotaExceeded("allowance exhausted")

        calls = self._patch(monkeypatch, tmp_path, FakeTrading())
        with pytest.raises(TradingQuotaExceeded):
            mod.sync_purchases()
        assert calls["uploads"] == [] and calls["loads"] == []
        assert not (tmp_path / "jsonl/purchases.jsonl").exists()

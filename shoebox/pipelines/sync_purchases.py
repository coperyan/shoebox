"""Snapshot the account's eBay purchases (buyer-side orders) into BigQuery.

Trading ``GetOrders`` as buyer only reaches back 90 days, so each run appends
everything bought in that window to ``ebay.purchases`` and rebuilds
``ebay.purchases_current`` -- the latest snapshot of every line item ever
seen. Run daily, the current table keeps history long after eBay stops
returning it.
"""

import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from shoebox.clients.bigquery import BigQueryClient
from shoebox.clients.ebay.client import EbayClient
from shoebox.clients.ebay.trading import BUYER_ORDER_MAX_DAYS, TradingQuotaExceeded
from shoebox.clients.gcs import GCSClient
from shoebox.settings import get_settings
from shoebox.utils.jsonl import write_jsonl
from shoebox.utils.slack import notify_best_effort

logger = logging.getLogger(__name__)

_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

SCHEMA_PATH = Path("configs/bigquery/schemas/purchases.json")
CURRENT_TABLE_SQL = "tbl_purchases_current.sql"


def _timestamp(value: Any) -> str | None:
    """eBay ISO time ("2026-09-01T12:00:00.000Z") -> BigQuery TIMESTAMP string."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).astimezone(UTC).strftime(_TS_FORMAT)
    except ValueError:
        return None


def _money(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


def _num(value: Decimal | None) -> float | None:
    """A money Decimal as the JSON number BigQuery loads into NUMERIC."""
    return float(value) if value is not None else None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def build_purchase_rows(purchases: list[dict[str, Any]], *, file_date: str) -> list[dict[str, Any]]:
    """
    One row per purchased line item, shaped to ``configs/bigquery/schemas/purchases.json``.

    ``purchases`` is ``TradingClient.get_purchases()`` output (eBay's strings).
    ``line_total`` is item_price x quantity + shipping_cost + tax: what that
    card cost, before any refund (see ``order_refund_amount``).
    """
    rows: list[dict[str, Any]] = []
    for p in purchases:
        price = _money(p.get("item_price"))
        quantity = _int(p.get("quantity"))
        shipping = _money(p.get("shipping_cost"))
        tax = _money(p.get("tax"))
        line_total = None
        if price is not None and quantity is not None:
            line_total = price * quantity + (shipping or 0) + (tax or 0)

        rows.append(
            {
                "order_id": p.get("order_id"),
                "order_line_item_id": p.get("order_line_item_id"),
                "item_id": p.get("item_id"),
                "transaction_id": p.get("transaction_id"),
                "title": p.get("title"),
                "variation_title": p.get("variation_title"),
                "seller": p.get("seller"),
                "order_status": p.get("order_status"),
                "cancel_status": p.get("cancel_status"),
                "checkout_status": p.get("checkout_status"),
                "payment_method": p.get("payment_method"),
                "quantity": quantity,
                "item_price": _num(price),
                "shipping_cost": _num(shipping),
                "tax": _num(tax),
                "line_total": _num(line_total),
                "currency": p.get("currency"),
                "order_subtotal": _num(_money(p.get("order_subtotal"))),
                "order_shipping_cost": _num(_money(p.get("order_shipping_cost"))),
                "order_total": _num(_money(p.get("order_total"))),
                "amount_paid": _num(_money(p.get("amount_paid"))),
                "order_refund_amount": _num(_money(p.get("order_refund_amount"))),
                "shipping_service": p.get("shipping_service"),
                "tracking_number": p.get("tracking_number"),
                "shipping_carrier": p.get("shipping_carrier"),
                "inquiry_status": p.get("inquiry_status"),
                "return_status": p.get("return_status"),
                "purchased_time": _timestamp(p.get("purchased_time")),
                "paid_time": _timestamp(p.get("paid_time")),
                "shipped_time": _timestamp(p.get("shipped_time")),
                "estimated_delivery_min": _timestamp(p.get("estimated_delivery_min")),
                "estimated_delivery_max": _timestamp(p.get("estimated_delivery_max")),
                "delivered_time": _timestamp(p.get("delivered_time")),
                "view_item_url": p.get("view_item_url"),
                "file_date": file_date,
            }
        )
    return rows


def sync_purchases(*, days: int = BUYER_ORDER_MAX_DAYS) -> None:
    """Pull the last ``days`` days of purchases, append them, rebuild purchases_current."""
    ebay_api = EbayClient()
    gcs_client = GCSClient()
    bq_client = BigQueryClient()
    settings = get_settings()

    notify_best_effort(settings.slack.notify_channel, "Starting sync_purchases..")

    try:
        purchases = ebay_api.trading.get_purchases(days=days)
    except TradingQuotaExceeded as e:
        notify_best_effort(settings.slack.notify_channel, f"sync_purchases stopped: {e}")
        raise

    now = datetime.now(UTC)
    rows = build_purchase_rows(purchases, file_date=now.strftime(_TS_FORMAT))
    order_count = len({r["order_id"] for r in rows})
    logger.info("Pulled %d purchased line item(s) in %d order(s)", len(rows), order_count)

    if not rows:
        # An empty load would add nothing; purchases_current already holds
        # everything earlier runs saw.
        notify_best_effort(
            settings.slack.notify_channel,
            f"Completed sync_purchases.. no purchases in the last {days} days",
        )
        return

    local_path = Path(settings.paths.exports_dir) / "jsonl/purchases.jsonl"
    object_name = f"logs/purchases/purchases_{now.strftime('%Y_%m_%d_%H_%M_S')}.jsonl"
    write_jsonl(local_path, rows)

    gcs_client.upload_text(
        bucket=settings.gcs.ebay_bucket,
        object_name=object_name,
        text=local_path.read_text("utf-8"),
        content_type="application/json",
    )
    bq_client.load_jsonl_from_gcs(
        bucket=settings.gcs.ebay_bucket,
        object_name=object_name,
        dataset=settings.bigquery.ebay_dataset,
        table="purchases",
        schema_path=SCHEMA_PATH,
        write_disposition="WRITE_APPEND",
    )
    bq_client.run_query(sql=CURRENT_TABLE_SQL, return_df=False)
    logger.info("Loaded %d row(s) into ebay.purchases and rebuilt purchases_current", len(rows))

    notify_best_effort(
        settings.slack.notify_channel,
        f"Completed sync_purchases.. {order_count} order(s), {len(rows)} line item(s) "
        f"in the last {days} days",
    )


def main(*, days: int = BUYER_ORDER_MAX_DAYS) -> None:
    sync_purchases(days=days)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("Failed to sync purchases")
        raise

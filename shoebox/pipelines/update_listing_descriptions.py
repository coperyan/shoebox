"""Put the current store footer on every live and scheduled listing.

New listings get the footer from ``listing_builder.store_footer_html``; this
brings the ones already on eBay up to date after the footer copy changes.

    shoebox update-listing-descriptions                  # preview, writes a report
    shoebox update-listing-descriptions --apply --limit 5
    shoebox update-listing-descriptions --apply

Nothing is sent to eBay without ``--apply``.

Only the footer is replaced. Everything ahead of it -- the card's Set / Card # /
Player lines -- is kept as it is on eBay, and a listing whose footer already
*reads* the same as the current one is left alone however its HTML was
authored (see :func:`replace_store_footer`). A description with no
recognizable footer, or with text after it, is reported and skipped rather
than guessed at.

Two routes, as for retitling and recategorizing:

- **SKU with a live offer** (Sell Inventory API): the description lives on the
  offer, so this is a getOffers / updateOffer round-trip that carries the live
  price and, for a scheduled listing, the live start time (both from
  GetMyeBaySelling; the offer's own copies go stale). A scheduled listing
  starting within 10 minutes is left for the next run.
- **Complete Your Set** (SKU is an item group key): the description lives on
  the inventory item group, so getInventoryItemGroup / createOrReplace.
- **No SKU, or no offer**: Trading ``GetItem`` / ``ReviseFixedPriceItem``.

**Known gap.** On the inventory route the check reads the *offer*, not the
live listing. When updateOffer fails to reach the listing -- e.g. 25016 on a
listing that went live from a schedule set outside the Inventory API -- eBay
can still keep the new description on the offer, so a re-run reports that
listing ``already_current`` while buyers see the old footer. Treat a
``failed`` row as not done until the live page (Trading ``GetItem`` or Browse)
says otherwise.
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from shoebox.clients.ebay.client import EbayClient
from shoebox.clients.ebay.errors import TradingQuotaExceeded
from shoebox.settings import get_settings
from shoebox.transforms.listing_builder import (
    item_group_body_with_description,
    offer_body_with_description,
    replace_store_footer,
)
from shoebox.utils.logging_setup import setup_logging

logger = logging.getLogger(__name__)

REPORT_NAME = "update_listing_descriptions_{stamp}.csv"

# A scheduled listing this close to starting is left for the next run: by the
# time the PUT lands its start time may have passed, which eBay rejects.
_START_MARGIN = timedelta(minutes=10)

# Inventory item group keys (Complete Your Set listings) -- see
# variation_listing_builder.build_group_key. GetMyeBaySelling reports the
# group key as the listing's SKU, and Trading refuses to revise these.
_GROUP_PREFIX = "GRP-"


def _live_listings(ebay_api: EbayClient) -> list[dict[str, Any]]:
    active = [{**r, "scheduled": False} for r in ebay_api.trading.get_active_listings()]
    scheduled = [{**r, "scheduled": True} for r in ebay_api.trading.get_scheduled_listings()]
    return active + scheduled


def _price(listing: dict[str, Any]) -> float | None:
    try:
        return float(listing["price"])
    except (KeyError, TypeError, ValueError):
        return None


def _process(listing: dict[str, Any], *, ebay_api: EbayClient, apply: bool) -> dict[str, Any]:
    """Check one listing and, with ``apply``, revise it. Returns its report row."""
    item_id = str(listing.get("item_id") or "")
    sku = str(listing.get("sku") or "")
    row: dict[str, Any] = {
        "item_id": item_id,
        "sku": sku,
        "title": listing.get("title"),
        "scheduled": listing["scheduled"],
        "route": "",
        "status": "",
        "error": "",
    }

    offer = None
    group = None
    if sku.startswith(_GROUP_PREFIX):
        # A Complete Your Set listing: the description is on the item group.
        group = ebay_api.inventory.get_inventory_item_group(sku)
        row["route"] = "item_group"
        current = group.get("description") or ""
    elif sku and (offer := ebay_api.inventory.find_offer(sku)) is not None:
        row["route"] = "inventory"
        current = offer.listing_description or ""
    else:
        row["route"] = "trading"
        current = ebay_api.trading.get_item_description(item_id)

    start_date = None
    if listing["scheduled"]:
        start_date = listing.get("start_time")
        if not start_date:
            return {**row, "status": "failed", "error": "scheduled listing has no start time"}
        starts = datetime.fromisoformat(str(start_date).replace("Z", "+00:00"))
        if starts - datetime.now(UTC) < _START_MARGIN:
            return {**row, "status": "skipped_starting_soon"}

    try:
        new = replace_store_footer(current)
    except ValueError as e:
        return {**row, "status": "skipped_unrecognized", "error": str(e)}
    if new is None:
        return {**row, "status": "already_current"}
    if not apply:
        return {**row, "status": "would_update"}

    if group is not None:
        ebay_api.inventory.upsert_inventory_item_group(
            sku, item_group_body_with_description(group, new)
        )
    elif offer is not None:
        live_price = _price(listing)
        if live_price is None:
            raise ValueError("no live price from GetMyeBaySelling for this listing")
        body = offer_body_with_description(
            offer.raw, new, live_price=live_price, listing_start_date=start_date
        )
        ebay_api.inventory.update_offer(offer.offer_id, body)
    else:
        ebay_api.trading.revise_description(item_id, new)
    return {**row, "status": "updated"}


def update_listing_descriptions(
    *,
    apply: bool = False,
    limit: int | None = None,
    item_ids: list[str] | None = None,
    ebay_api: EbayClient | None = None,
) -> pd.DataFrame:
    ebay_api = ebay_api or EbayClient()
    listings = _live_listings(ebay_api)
    logger.info(
        "%d live listing(s): %d active, %d scheduled",
        len(listings),
        sum(not r["scheduled"] for r in listings),
        sum(r["scheduled"] for r in listings),
    )
    if item_ids:
        wanted = {str(i) for i in item_ids}
        listings = [r for r in listings if str(r.get("item_id")) in wanted]

    rows: list[dict[str, Any]] = []
    revised = 0
    for idx, listing in enumerate(listings, 1):
        if limit is not None and revised >= limit:
            break
        try:
            row = _process(listing, ebay_api=ebay_api, apply=apply)
        except TradingQuotaExceeded:
            logger.error("Trading call allowance exhausted; stopping after %d listing(s)", idx - 1)
            break
        except Exception as e:
            logger.warning(
                "Failed item_id=%s sku=%s: %s", listing.get("item_id"), listing.get("sku"), e
            )
            row = {
                "item_id": listing.get("item_id"),
                "sku": listing.get("sku"),
                "title": listing.get("title"),
                "scheduled": listing["scheduled"],
                "status": "failed",
                "error": str(e),
            }
        rows.append(row)
        if row["status"] in ("updated", "would_update"):
            revised += 1
        if idx % 100 == 0:
            logger.info("Checked %d of %d listing(s)", idx, len(listings))

    report = pd.DataFrame(rows)
    settings = get_settings()
    out = Path(settings.paths.exports_dir) / REPORT_NAME.format(
        stamp=datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    report.to_csv(out, index=False)

    counts = report["status"].value_counts().to_dict() if not report.empty else {}
    logger.info("Done: %s. Report: %s", counts, out)
    if not apply:
        logger.info("Preview only -- re-run with --apply to revise these listings.")
    return report


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--apply", action="store_true", help="Revise listings on eBay")
    parser.add_argument(
        "--limit", type=int, default=None, help="Stop after this many listings are revised"
    )
    parser.add_argument(
        "--item-id",
        dest="item_ids",
        action="append",
        default=None,
        help="Only this listing (repeatable)",
    )
    return parser


def main() -> None:
    setup_logging()
    args = build_parser(argparse.ArgumentParser(description=__doc__)).parse_args()
    update_listing_descriptions(apply=args.apply, limit=args.limit, item_ids=args.item_ids)


if __name__ == "__main__":
    main()

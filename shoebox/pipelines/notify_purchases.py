"""Post new eBay purchases to Slack as TCDB to-dos (services/purchase_alerts.py).

Runs every 15 minutes as a Cloud Run job. Reads purchases straight from eBay
(not BigQuery, which ``sync-purchases`` refreshes only nightly), posts every
line the log has never seen, and records what it did. The first run against an
empty log skips anything already delivered, so the backlog that reaches the
channel is just the cards still in the mail.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from shoebox.clients.ebay.trading import BUYER_ORDER_MAX_DAYS
from shoebox.services.purchase_alerts import (
    EVENT_POSTED,
    EVENT_SKIPPED,
    AlertPlan,
    PurchaseLog,
    commands_bot_client,
    log_row,
    plan_alerts,
    purchase_blocks,
    purchase_text,
    utc_now,
)
from shoebox.settings import get_settings

logger = logging.getLogger(__name__)


def _picture(trading: Any, item_id: str | None) -> str | None:
    """The listing's first photo, or None. One GetItem call; never fatal."""
    if not item_id:
        return None
    try:
        pictures = trading.get_item_details(item_id).get("picture_urls") or []
    except Exception as exc:
        logger.info("No picture for item %s: %s", item_id, exc)
        return None
    return pictures[0] if pictures else None


def _post(slack: Any, channel: str, purchase: dict[str, Any], picture: str | None) -> str:
    """Post one purchase and return the message ts. A photo Slack can't fetch
    fails the whole message, so it is retried without one."""
    text = purchase_text(purchase)
    try:
        resp = slack.chat_postMessage(
            channel=channel,
            text=text,
            blocks=purchase_blocks(purchase, picture_url=picture),
            unfurl_links=False,
            unfurl_media=False,
        )
    except Exception:
        if not picture:
            raise
        logger.warning("Posting %s with its photo failed; retrying without", purchase.get("title"))
        resp = slack.chat_postMessage(
            channel=channel,
            text=text,
            blocks=purchase_blocks(purchase),
            unfurl_links=False,
            unfurl_media=False,
        )
    return str(resp["ts"])


def notify_purchases(
    *,
    days: int = BUYER_ORDER_MAX_DAYS,
    dry_run: bool = False,
    trading: Any = None,
    log: Any = None,
    slack: Any = None,
    settings: Any = None,
    clock: Callable[[], datetime] = utc_now,
) -> AlertPlan:
    """Post every purchased line from the last ``days`` days the log hasn't seen.

    ``dry_run`` reads eBay and the log and reports what would be posted or
    skipped, but posts and writes nothing.
    """
    settings = settings or get_settings()
    channel = settings.slack.purchases_channel or settings.slack.notify_channel
    if trading is None:
        from shoebox.clients.ebay.client import EbayClient

        trading = EbayClient().trading
    log = log or PurchaseLog.from_settings(settings)

    purchases = trading.get_purchases(days=days)
    if not dry_run:
        log.ensure_table()
    try:
        seen = log.seen_line_ids()
    except Exception:
        if not dry_run:
            raise
        # A dry run before the first real one: the table may not exist yet.
        logger.info("Couldn't read %s; treating the log as empty", log.table_id)
        seen = set()

    first_run = not seen
    plan = plan_alerts(purchases, seen, first_run=first_run)
    logger.info(
        "%d purchased line(s) in the last %d days; %d already logged, %d to post, %d to skip%s",
        len(purchases),
        days,
        len(seen),
        len(plan.post),
        len(plan.skip),
        " (first run: delivered ones are skipped)" if first_run else "",
    )

    if dry_run:
        for p in plan.post:
            logger.info("would post: %s", p.get("title"))
        for p, reason in plan.skip:
            logger.info("would skip (%s): %s", reason, p.get("title"))
        return plan

    if plan.skip:
        log.append(
            [log_row(EVENT_SKIPPED, p, at=clock(), detail=reason) for p, reason in plan.skip]
        )

    if plan.post:
        slack = slack or commands_bot_client()
    for p in plan.post:
        ts = _post(slack, channel, p, _picture(trading, p.get("item_id")))
        # Logged one at a time, so a failure part-way never re-posts what went out.
        log.append([log_row(EVENT_POSTED, p, at=clock(), channel=channel, ts=ts)])
        logger.info("Posted %s", p.get("title"))

    return plan


def main(*, days: int = BUYER_ORDER_MAX_DAYS, dry_run: bool = False) -> None:
    notify_purchases(days=days, dry_run=dry_run)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("Failed to notify purchases")
        raise

"""Slack to-dos for eBay purchases, ticked off once each is handled in TCDB.

``notify-purchases`` (a Cloud Run job every 15 minutes) reads the account's
buyer-side orders straight from eBay (Trading ``GetOrders``), posts one message
per purchased line it has never seen to ``slack.purchases_channel``, and logs
it in ``ebay.purchases_tcdb_log``. Each message has a "Done in TCDB" button.
The click lands on shoebox-api's ``/slack/interactions`` (api/slack_home.py),
which appends a ``handled`` row to the same log and rewrites the message to
say who handled it and when, with an Undo button for a mis-click.

The log is append-only, one row per event:

- ``posted``   -- the message went out (channel + ts recorded)
- ``skipped``  -- never posted: cancelled, refunded, or already delivered on
  the very first run (the backlog cut-off)
- ``handled``  -- the Done button was clicked (by ``slack_user``)
- ``reopened`` -- Undo was clicked

A line with *any* row is never posted again; its current state is its latest
row (``configs/bigquery/views/v_purchases_tcdb.sql``).

The messages are posted with the Shoebox Commands app's bot token, not the
Socket Mode bot's, because only the Commands app sends clicks to the API.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from shoebox.models.tcdb import TCDB_BASE_URL, AdvancedSearchQuery

logger = logging.getLogger(__name__)

# Same variable shoebox-api reads (api/app.py SLACK_BOT_TOKEN_ENV).
COMMANDS_BOT_TOKEN_ENV = "SHOEBOX_SLACK_COMMANDS_BOT_TOKEN"

LOG_TABLE = "purchases_tcdb_log"
LOG_SCHEMA_PATH = Path("configs/bigquery/schemas/purchases_tcdb_log.json")

EVENT_POSTED = "posted"
EVENT_SKIPPED = "skipped"
EVENT_HANDLED = "handled"
EVENT_REOPENED = "reopened"

DONE_ACTION_ID = "purchase_done"
UNDO_ACTION_ID = "purchase_undo"
TCDB_LINK_ACTION_ID = "purchase_tcdb_search"
PURCHASE_ACTION_IDS = frozenset({DONE_ACTION_ID, UNDO_ACTION_ID})

ACTIONS_BLOCK_ID = "purchase_actions"
STATUS_BLOCK_ID = "purchase_status"

SKIP_CANCELLED = "cancelled"
SKIP_REFUNDED = "refunded"
SKIP_DELIVERED = "already delivered when alerts started"

_YEAR_RE = re.compile(r"^\s*(\d{4})\b")
# A year anywhere else ("Barry Bonds 1987 Topps"); "/2005" and "#2005" are serials
# and card numbers, not years.
_ANY_YEAR_RE = re.compile(r"(?<![\d/#'])((?:19|20)\d{2})(?!\d)")
# The first "#<number>" in the title; "#'d/25" style serial marks are not numbers.
_CARD_NUMBER_RE = re.compile(r"#\s*([A-Za-z0-9][A-Za-z0-9.-]*)")
_SPORT_WORDS: tuple[tuple[str, str], ...] = (
    ("basketball", "Basketball"),
    ("football", "Football"),
    ("hockey", "Hockey"),
    ("soccer", "Soccer"),
)
# The blank advanced-search form, for titles with neither a year nor a number.
TCDB_ADVANCED_SEARCH_URL = f"{TCDB_BASE_URL}/AdvancedSearch.cfm"


# --------------------------------------------------------------------------- log


def utc_now() -> datetime:
    return datetime.now(UTC)


def _ts(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def log_row(
    event: str,
    ref: dict[str, Any],
    *,
    at: datetime,
    channel: str | None = None,
    ts: str | None = None,
    user: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """One ``purchases_tcdb_log`` row. ``ref`` is a purchase or a button's ref
    (both carry order_line_item_id, order_id, item_id and title)."""
    return {
        "event_time": _ts(at),
        "event": event,
        "order_line_item_id": ref.get("order_line_item_id"),
        "order_id": ref.get("order_id"),
        "item_id": ref.get("item_id"),
        "title": ref.get("title"),
        "slack_channel": channel,
        "slack_ts": ts,
        "slack_user": user,
        "detail": detail,
    }


class PurchaseLog:
    """``ebay.purchases_tcdb_log`` in BigQuery: what has been posted and handled."""

    # Streaming into a table BigQuery has only just created can 404 for a
    # little while; the job creates it on its first run, so retry briefly.
    insert_attempts = 3
    insert_retry_s = 5.0

    def __init__(self, bq: Any, dataset: str, table: str = LOG_TABLE, *, sleep=time.sleep):
        self.bq = bq
        self.dataset = dataset
        self.table = table
        self._sleep = sleep

    @classmethod
    def from_settings(cls, settings: Any) -> PurchaseLog:
        from shoebox.clients.bigquery import BigQueryClient

        return cls(BigQueryClient(settings), settings.bigquery.ebay_dataset)

    @property
    def table_id(self) -> str:
        return f"{self.bq.project_id}.{self.dataset}.{self.table}"

    def ensure_table(self) -> None:
        self.bq.ensure_table(dataset=self.dataset, table=self.table, schema_path=LOG_SCHEMA_PATH)

    def seen_line_ids(self) -> set[str]:
        rows = self.bq.query_rows(
            f"SELECT DISTINCT order_line_item_id FROM `{self.table_id}` "
            "WHERE order_line_item_id IS NOT NULL"
        )
        return {str(r["order_line_item_id"]) for r in rows}

    def append(self, rows: list[dict[str, Any]]) -> None:
        from google.api_core.exceptions import NotFound

        for attempt in range(1, self.insert_attempts + 1):
            try:
                self.bq.insert_rows(dataset=self.dataset, table=self.table, rows=rows)
                return
            except NotFound:
                if attempt == self.insert_attempts:
                    raise
                logger.info("%s not visible yet; retrying the insert", self.table_id)
                self._sleep(self.insert_retry_s)


# --------------------------------------------------------------------------- what to post


@dataclass
class AlertPlan:
    post: list[dict[str, Any]] = field(default_factory=list)
    skip: list[tuple[dict[str, Any], str]] = field(default_factory=list)


def _money(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


def plan_alerts(
    purchases: Iterable[dict[str, Any]], seen: set[str], *, first_run: bool = False
) -> AlertPlan:
    """Split purchases the log has never seen into ones to post and ones to skip.

    Purchases come from ``TradingClient.get_purchases`` (one dict per line
    item). Cancelled and refunded lines are skipped: there is nothing to put in
    TCDB. On the first run (an empty log) anything eBay already shows as
    delivered is skipped too, so only cards still in the mail make it into the
    channel. Posts go out oldest first, so the channel reads in buying order.
    """
    plan = AlertPlan()
    known = set(seen)
    ordered = sorted(purchases, key=lambda p: str(p.get("purchased_time") or ""))
    for p in ordered:
        line_id = str(p.get("order_line_item_id") or "")
        if not line_id or line_id in known:
            continue
        known.add(line_id)
        if p.get("order_status") == "Cancelled":
            plan.skip.append((p, SKIP_CANCELLED))
        elif (_money(p.get("order_refund_amount")) or 0) > 0:
            plan.skip.append((p, SKIP_REFUNDED))
        elif first_run and p.get("delivered_time"):
            plan.skip.append((p, SKIP_DELIVERED))
        else:
            plan.post.append(p)
    return plan


# --------------------------------------------------------------------------- messages


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_date(value: Any) -> str:
    """eBay ISO time -> a date Slack shows in the viewer's timezone."""
    try:
        when = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return "on an unknown date"
    fallback = when.astimezone(UTC).strftime("%Y-%m-%d")
    return f"<!date^{int(when.timestamp())}^{{date_short_pretty}}|{fallback}>"


def _dollars(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def price_line(p: dict[str, Any]) -> str:
    """``$28.78 paid · $25.00 card + $1.25 shipping + $2.53 tax`` (what the card cost)."""
    price = _money(p.get("item_price"))
    if price is None:
        return "Price unknown"
    quantity = int(p.get("quantity") or 1)
    shipping = _money(p.get("shipping_cost")) or Decimal("0")
    tax = _money(p.get("tax")) or Decimal("0")
    total = price * quantity + shipping + tax
    card = f"{quantity} × {_dollars(price)}" if quantity > 1 else f"{_dollars(price)} card"
    parts = [card]
    if shipping:
        parts.append(f"{_dollars(shipping)} shipping")
    if tax:
        parts.append(f"{_dollars(tax)} tax")
    return f"*{_dollars(total)}* paid · " + " + ".join(parts)


def tcdb_search_url(title: str) -> str:
    """A TCDB advanced search for the title, so every purchase has one.

    Searches on the year (leading, else the first one anywhere) and the
    ``#number``, whichever the title has; with neither, the blank advanced
    search form. The player name is left out: seller titles put it on either
    side of the number, and a wrong name finds nothing."""
    title = title or ""
    year = _YEAR_RE.match(title) or _ANY_YEAR_RE.search(title)
    number = _CARD_NUMBER_RE.search(title)
    if not year and not number:
        return TCDB_ADVANCED_SEARCH_URL
    lowered = title.casefold()
    category = next((cat for word, cat in _SPORT_WORDS if word in lowered), "Baseball")
    query = AdvancedSearchQuery(
        category=category,
        year=year.group(1) if year else "",
        card_number=number.group(1).rstrip(".-") if number else "",
    )
    return query.to_url()


def button_ref(p: dict[str, Any]) -> str:
    """The Done/Undo button value: enough to write a log row without a lookup."""
    ref = {
        "order_line_item_id": p.get("order_line_item_id"),
        "order_id": p.get("order_id"),
        "item_id": p.get("item_id"),
        "title": (p.get("title") or "")[:200],
    }
    return json.dumps(ref, separators=(",", ":"))


def parse_button_ref(value: str) -> dict[str, Any]:
    try:
        ref = json.loads(value or "{}")
    except ValueError:
        return {}
    return ref if isinstance(ref, dict) and ref.get("order_line_item_id") else {}


def _done_button(value: str) -> dict[str, Any]:
    return {
        "type": "button",
        "action_id": DONE_ACTION_ID,
        "text": {"type": "plain_text", "text": "✅ Done in TCDB", "emoji": True},
        "style": "primary",
        "value": value,
    }


def _undo_button(value: str) -> dict[str, Any]:
    return {
        "type": "button",
        "action_id": UNDO_ACTION_ID,
        "text": {"type": "plain_text", "text": "Undo"},
        "value": value,
    }


def purchase_text(p: dict[str, Any]) -> str:
    """Notification fallback text (also what a screen reader gets)."""
    return f"New eBay purchase: {p.get('title') or p.get('item_id')}"


def purchase_blocks(p: dict[str, Any], *, picture_url: str | None = None) -> list[dict[str, Any]]:
    """The message for one purchased line: title link, cost, seller, date, buttons."""
    title = _escape(p.get("title") or f"Item {p.get('item_id')}")
    url = p.get("view_item_url")
    heading = f"*<{url}|{title}>*" if url else f"*{title}*"
    details = (
        f"From *{_escape(p.get('seller') or 'unknown seller')}* · bought "
        f"{slack_date(p.get('purchased_time'))} · order `{p.get('order_id')}`"
    )
    section: dict[str, Any] = {
        "type": "section",
        "text": {"type": "mrkdwn", "text": f"{heading}\n{price_line(p)}\n{details}"},
    }
    if picture_url:
        section["accessory"] = {"type": "image", "image_url": picture_url, "alt_text": "card"}

    elements: list[dict[str, Any]] = [
        _done_button(button_ref(p)),
        {
            "type": "button",
            "action_id": TCDB_LINK_ACTION_ID,
            "text": {"type": "plain_text", "text": "Find on TCDB"},
            "url": tcdb_search_url(p.get("title") or ""),
        },
    ]
    return [section, {"type": "actions", "block_id": ACTIONS_BLOCK_ID, "elements": elements}]


def _swap_buttons(
    blocks: list[dict[str, Any]], replace: Callable[[dict[str, Any]], dict[str, Any] | None]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("block_id") == STATUS_BLOCK_ID:
            continue
        if block.get("block_id") == ACTIONS_BLOCK_ID:
            elements = []
            for el in block.get("elements") or []:
                swapped = replace(el)
                elements.append(swapped if swapped is not None else el)
            block = {**block, "elements": elements}
        out.append(block)
    return out


def handled_blocks(
    blocks: list[dict[str, Any]], *, value: str, user_id: str, at: datetime
) -> list[dict[str, Any]]:
    """The message after Done: the button becomes Undo, with who and when."""

    def swap(el: dict[str, Any]) -> dict[str, Any] | None:
        return _undo_button(value) if el.get("action_id") == DONE_ACTION_ID else None

    out = _swap_buttons(blocks, swap)
    status = {
        "type": "context",
        "block_id": STATUS_BLOCK_ID,
        "elements": [
            {
                "type": "mrkdwn",
                "text": f"✅ Handled in TCDB by <@{user_id}> · {slack_date(at.isoformat())}",
            }
        ],
    }
    # The status goes just above the buttons.
    index = next((i for i, b in enumerate(out) if b.get("block_id") == ACTIONS_BLOCK_ID), len(out))
    return out[:index] + [status] + out[index:]


def reopened_blocks(blocks: list[dict[str, Any]], *, value: str) -> list[dict[str, Any]]:
    """The message after Undo: back to a Done button, status line gone."""

    def swap(el: dict[str, Any]) -> dict[str, Any] | None:
        return _done_button(value) if el.get("action_id") == UNDO_ACTION_ID else None

    return _swap_buttons(blocks, swap)


# --------------------------------------------------------------------------- clicks


def handle_click(
    *,
    action: dict[str, Any],
    payload: dict[str, Any],
    user_id: str,
    log: Any,
    slack: Any,
    clock: Callable[[], datetime] = utc_now,
) -> None:
    """Record a Done/Undo click, then rewrite the message to match.

    The log row is written first: if BigQuery refuses it, the message is left
    as it was and only the clicker is told (an ephemeral message), so the
    channel never shows a purchase as handled that the log doesn't have.
    """
    action_id = str(action.get("action_id", ""))
    value = str(action.get("value") or "")
    ref = parse_button_ref(value)
    container = payload.get("container") or {}
    channel = container.get("channel_id") or (payload.get("channel") or {}).get("id")
    message = payload.get("message") or {}
    ts = container.get("message_ts") or message.get("ts")
    if not ref or not channel or not ts:
        logger.warning("Ignoring a purchase click without a usable ref/channel/ts: %s", action)
        return

    event = EVENT_HANDLED if action_id == DONE_ACTION_ID else EVENT_REOPENED
    now = clock()
    try:
        log.append([log_row(event, ref, at=now, channel=channel, ts=ts, user=user_id)])
    except Exception:
        logger.exception("Could not log %s for %s", event, ref.get("order_line_item_id"))
        try:
            slack.chat_postEphemeral(
                channel=channel,
                user=user_id,
                text="⚠️ Couldn't save that to the TCDB log, so nothing changed. Try again.",
            )
        except Exception:
            logger.exception("Could not tell %s the click failed", user_id)
        return

    blocks = message.get("blocks") or []
    if event == EVENT_HANDLED:
        new_blocks = handled_blocks(blocks, value=value, user_id=user_id, at=now)
        text = f"Handled in TCDB: {ref.get('title') or ref.get('item_id')}"
    else:
        new_blocks = reopened_blocks(blocks, value=value)
        text = f"New eBay purchase: {ref.get('title') or ref.get('item_id')}"
    try:
        slack.chat_update(channel=channel, ts=ts, blocks=new_blocks, text=text)
    except Exception:
        # The log has it; the message just doesn't show it yet.
        logger.exception("chat.update failed for %s", ref.get("order_line_item_id"))
    logger.info("Slack user %s marked %s %s", user_id, ref.get("order_line_item_id"), event)


# --------------------------------------------------------------------------- Slack client


def commands_bot_client() -> Any:
    """A WebClient for the Shoebox Commands app (its clicks reach shoebox-api)."""
    token = os.environ.get(COMMANDS_BOT_TOKEN_ENV, "").strip()
    if not token:
        raise RuntimeError(
            f"{COMMANDS_BOT_TOKEN_ENV} is not set. Purchase alerts are posted by the "
            "Shoebox Commands app so its buttons reach shoebox-api; export its bot token "
            "(Secret Manager: shoebox-slack-commands-bot-token) to run this locally."
        )
    from slack_sdk import WebClient
    from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

    client = WebClient(token=token)
    client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=3))
    return client

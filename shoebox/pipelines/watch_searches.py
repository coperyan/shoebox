"""Run due saved searches and alert Slack about net-new eBay listings.

Driven by a single cron entry; each search's own ``interval`` decides whether it
actually fires, so adding a search means editing YAML and nothing else.

Two ordering decisions are load-bearing:

**Slack before state.** If state were committed first, a Slack failure would
mark an item seen and it would never be alerted — silently, undetectably. The
other way round, a crash re-alerts an item: visible and self-limiting. For an
alerting system a duplicate is a shrug and a miss is the whole feature failing.

**Commit per item, not per batch.** Combined with the above, this bounds a crash
mid-run to exactly one duplicate rather than the entire run's worth.

**Browse quota.** Every search shares one daily eBay allowance. Each run reads
what is left (``getRateLimits``) and slows down or pauses before it runs out;
a 429 stops the run at once and pauses until the reset rather than failing
every search on every tick. See ``services.browse_quota``.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from slack_sdk.errors import SlackApiError

from ..clients.ebay.rate_limits import RateLimit
from ..clients.search_state import (
    UNCHANGED,
    QuotaState,
    SearchRunState,
    SearchStateStore,
    open_search_state_store,
)
from ..models.ebay.item_summary import ItemSummary
from ..models.saved_search import ResolvedSearch, load_searches_file
from ..models.search_hit import HIT_TYPE_PRICE_DROP, SearchHit, SeenEntry
from ..services import browse_quota
from ..settings import get_settings
from ..transforms.search_filters import (
    aspect_rejection_reason,
    build_aspect_filter,
    build_browse_filter,
    filter_items,
)
from ..utils import search_formatting as fmt
from ..utils.slack import notify

logger = logging.getLogger(__name__)

# Slack permits roughly one chat.postMessage per second per channel. The SDK's
# retry handler only reacts *after* a 429 and gives up after three tries, which
# would abort a run mid-thread -- so pace proactively instead.
SLACK_PACING_SECONDS = 1.0

# How many matched listings --dry-run prints. Enough to judge a filter without
# dumping a whole seed window into the terminal.
DRY_RUN_SAMPLE = 15

# (channel, text, thread_ts, unfurl_links, blocks) -> message ts
PostFn = Callable[[str, str, str | None, bool, list[dict] | None], str]
FetchFn = Callable[[ResolvedSearch, int], list[ItemSummary]]
# item_id -> {aspect name: [values]}
VerifyFn = Callable[[str], dict[str, list[str]]]
# () -> the tightest Browse allowance eBay reports, or None if unknown
QuotaCheckFn = Callable[[], RateLimit | None]

# Wait before the single retry of a transient eBay failure (token call, 5xx).
TRANSIENT_RETRY_SECONDS = 5.0


class SearchRunResult:
    def __init__(
        self,
        name: str,
        *,
        seeded: bool = False,
        new_count: int = 0,
        fetched: int = 0,
        deferred: int = 0,
        price_drops: int = 0,
        swept: bool = False,
    ):
        self.name = name
        self.seeded = seeded
        self.new_count = new_count
        self.fetched = fetched
        # Image-less new listings held for the next run (defer_missing_image).
        self.deferred = deferred
        # Already-posted listings re-posted to price_drop_channel this run.
        self.price_drops = price_drops
        # This run fetched price_drop_sweep_max_results to re-price older listings.
        self.swept = swept


def _default_fetch(search: ResolvedSearch, max_results: int) -> list[ItemSummary]:
    from ..clients.ebay.client import get_client

    browse_filter = build_browse_filter(search)
    aspect_filter = build_aspect_filter(search)
    # Logged so a dry run shows exactly what eBay was asked, not just what came
    # back -- most "why didn't this match?" questions are answered here.
    logger.info(
        "%s: q=%r category=%s sort=%s filter=%s%s",
        search.name,
        search.query,
        ",".join(search.category_ids) or "-",
        search.sort,
        browse_filter,
        f" aspect_filter={aspect_filter}" if aspect_filter else "",
    )

    browse = get_client().browse
    return browse.search(
        q=search.query,
        category_ids=",".join(search.category_ids) or None,
        filter=browse_filter,
        aspect_filter=aspect_filter,
        sort=search.sort,
        max_results=max_results,
    )


def _default_verify(item_id: str) -> dict[str, list[str]]:
    from ..clients.ebay.client import get_client

    return get_client().browse.item_aspects(item_id)


def _default_quota_check() -> RateLimit | None:
    from ..clients.ebay.client import get_client

    return get_client().rate_limits.browse()


def _default_post(
    channel: str,
    text: str,
    thread_ts: str | None,
    unfurl_links: bool,
    blocks: list[dict] | None = None,
) -> str:
    return notify(channel, text, thread_ts=thread_ts, unfurl_links=unfurl_links, blocks=blocks)


def _image_download_failed(exc: Exception) -> bool:
    """True when Slack rejected the message because *it* couldn't fetch the
    image-block URL (``invalid_blocks`` / "downloading image failed").

    Slack downloads image URLs server-side while validating blocks, so a CDN
    hiccup or a fetch eBay refuses fails the whole post -- a property of that
    one photo, not of the message. Anything else stays fatal: another
    ``invalid_blocks`` reason means a bug in our block building, and silently
    swallowing it would hide that.
    """
    response = getattr(exc, "response", None)
    if not response or response.get("error") != "invalid_blocks":
        return False
    return any("downloading image failed" in str(e) for e in response.get("errors") or [])


def _post_item(
    post: PostFn,
    channel: str,
    item: ItemSummary,
    search: ResolvedSearch,
    now: datetime,
) -> None:
    """Post one listing straight into the channel, dropping to the unfurl
    fallback when Slack can't download the photo -- losing the alert over a
    flaky image would invert the priorities."""
    message = fmt.build_item_message(item, search, now=now)
    try:
        post(channel, message.text, None, message.unfurl_links, message.blocks)
    except SlackApiError as exc:
        if message.blocks is None or not _image_download_failed(exc):
            raise
        logger.warning(
            "%s: Slack couldn't download the image for %s; reposting without it",
            search.name,
            item.item_id,
        )
        fallback = fmt.build_unfurl_fallback(item, search, now=now)
        post(channel, fallback.text, None, fallback.unfurl_links, fallback.blocks)


def seen_scope(channel: str) -> str:
    """Seen-cache scope for a channel.

    Dedup is per *channel*, not per search: several searches deliberately
    overlap (a numbered autograph matches both a "numbered" and an "autos"
    search), and keying the cache by search name alerts that one card once per
    search. Sharing the cache across everything posting to the same channel
    means the reader sees it once, while searches on different channels stay
    independent.

    Slack IDs are already path-safe; the sanitize is for a hand-set channel
    value, since this becomes a filename.
    """
    return re.sub(r"[^A-Za-z0-9_-]", "_", channel) or "default"


def _resolve_channel(search: ResolvedSearch) -> str:
    slack = get_settings().slack
    channel = search.channel or slack.search_channel or slack.notify_channel
    if not channel:
        raise ValueError(
            f"search {search.name!r}: no Slack channel. Set slack.search_channel "
            "in app.yaml or a per-search 'channel'."
        )
    return channel


def _verify_aspects(
    fresh: list[ItemSummary],
    search: ResolvedSearch,
    verify: VerifyFn,
) -> tuple[list[ItemSummary], list[ItemSummary], list[ItemSummary]]:
    """Split new listings into (confirmed, rejected, unchecked) by their aspects.

    Only new listings are checked: one Browse getItem each, so the cost tracks
    new listings rather than result-set size, and a quiet run costs nothing.

    Past ``verify_aspects_budget`` the rest come back *unchecked* rather than
    confirmed or rejected. They are neither alerted nor recorded, so the next
    run sees them as new again and works through them -- a flood is spread
    across runs instead of being either trusted blindly or spent in one burst
    against eBay's daily call quota.

    A getItem failure counts against the budget and leaves that listing
    unchecked: eBay being unreachable is not evidence a listing is wrong, and
    the next run retries it.
    """
    confirmed: list[ItemSummary] = []
    rejected: list[ItemSummary] = []
    unchecked: list[ItemSummary] = []

    for index, item in enumerate(fresh):
        if index >= search.verify_aspects_budget or not item.item_id:
            unchecked.append(item)
            continue
        try:
            aspects = verify(item.item_id)
        except Exception as exc:  # noqa: BLE001 - any API failure defers, never drops
            if browse_quota.is_quota_error(exc):
                # Every remaining check would 429 too; stop the run instead.
                raise
            logger.warning(
                "%s: could not verify aspects for %s (%s); leaving it for the next run",
                search.name,
                item.item_id,
                exc,
            )
            unchecked.append(item)
            continue
        reason = aspect_rejection_reason(aspects, search)
        if reason is None:
            confirmed.append(item)
        else:
            logger.info("%s: dropping %s -- %s", search.name, item.item_id, reason)
            rejected.append(item)

    if rejected or unchecked:
        logger.info(
            "%s: aspect check kept %d/%d new listing(s) (%d rejected, %d over budget)",
            search.name,
            len(confirmed),
            len(fresh),
            len(rejected),
            len(unchecked),
        )
    return confirmed, rejected, unchecked


def run_one_search(
    search: ResolvedSearch,
    *,
    store: SearchStateStore,
    run_id: str,
    now: datetime,
    fetch: FetchFn,
    post: PostFn,
    channel: str,
    seed: bool,
    verify: VerifyFn = _default_verify,
    notify_seed: bool = False,
    dry_run: bool = False,
    pacing_seconds: float = SLACK_PACING_SECONDS,
    sweep: bool = False,
) -> SearchRunResult:
    """Fetch, filter, diff against the seen cache, alert, and commit.

    ``sweep`` fetches ``price_drop_sweep_max_results`` instead of
    ``max_results`` so older listings get re-priced for price-drop alerts. New
    listings are still only taken from the newest ``max_results``: anything
    further back that was never seen (listed before a config change widened the
    search, say) stays unposted, exactly as without the sweep.
    """
    sweep = sweep and not seed and search.price_drop_pct is not None
    if seed:
        limit = search.seed_max_results
    elif sweep:
        limit = max(search.max_results, search.price_drop_sweep_max_results)
    else:
        limit = search.max_results
    raw = fetch(search, limit)
    window = {i.item_id for i in raw[: search.max_results]} if sweep else None
    items = filter_items(raw, search)

    # Shared with every other search posting to this channel, so a listing that
    # matches several of them is new only to the first one that sees it.
    scope = seen_scope(channel)
    seen = store.load_seen(scope)
    fresh = [
        i
        for i in items
        if i.item_id and i.item_id not in seen and (window is None or i.item_id in window)
    ]

    def _entry(item: ItemSummary, *, notified: bool, deferred: bool = False) -> SeenEntry:
        # A prior entry exists when this item was deferred last run: its
        # first_seen_at is the truth, not this run's timestamp.
        prior = seen.get(item.item_id or "")
        return SeenEntry(
            search_name=search.name,
            item_id=item.item_id or "",
            first_seen_at=prior.first_seen_at if prior else now,
            last_seen_at=now,
            last_price=item.price_decimal,
            last_price_currency=item.price.currency if item.price else None,
            title=item.title,
            notified=notified,
            deferred=deferred,
            alerted_price=item.price_decimal if notified else None,
        )

    def _hit(item: ItemSummary, **kw) -> SearchHit:
        prior = seen.get(item.item_id or "")
        if prior is not None:
            kw.setdefault("first_seen_at", prior.first_seen_at)
        return SearchHit.from_item(item, search_name=search.name, run_id=run_id, hit_at=now, **kw)

    def _refresh_entry(
        item: ItemSummary, prior: SeenEntry, *, alerted_price: Decimal | None = None
    ) -> SeenEntry:
        """Update last_seen_at/last_price while carrying the prior entry's
        first_seen_at, notified, and deferred through — the refresh exists to
        keep those histories current, not to erase them (a future price-drop
        alert reads first_seen_at, and `notified` records that an alert
        already went out).

        ``search_name`` comes from the prior entry too: in a shared scope the
        refresher is often not the search that found the item, and rewriting the
        owner here would hand a sibling's entries to whoever refreshed them
        last — which a per-search reseed then wouldn't clear."""
        return SeenEntry(
            search_name=prior.search_name,
            item_id=item.item_id or "",
            first_seen_at=prior.first_seen_at,
            last_seen_at=now,
            last_price=item.price_decimal,
            last_price_currency=item.price.currency if item.price else None,
            title=item.title,
            notified=prior.notified,
            deferred=prior.deferred,
            alerted_price=alerted_price if alerted_price is not None else _baseline(prior),
        )

    def _refresh_with_price_drops(handled: set[str | None]) -> int:
        """Refresh already-seen items, posting any price drops first.

        Runs on every normal run, alerts or not. Items handled earlier this run
        are excluded: a refresh carries the *loaded* entry forward, and for a
        just-alerted deferral that stale entry would resurrect deferred=True
        and re-alert it next run.
        """
        known = [i for i in seen_refresh(items, seen) if i.item_id not in handled]
        drops = _find_price_drops(known, seen, search)
        posted: dict[str, Decimal] = {}
        if drops and not dry_run:
            posted = _post_price_drops(
                drops,
                search=search,
                post=post,
                store=store,
                hit=_hit,
                now=now,
                pacing_seconds=pacing_seconds,
            )
        elif drops:
            for item, was in drops[: search.max_notify]:
                logger.info(
                    "[dry-run] price drop %s",
                    fmt.format_price_drop(was, item.price_decimal, search.currency),
                )
        if not dry_run:
            store.append_seen(
                scope,
                [
                    _refresh_entry(i, seen[i.item_id], alerted_price=posted.get(i.item_id))
                    for i in known
                ],
            )
        return len(posted) if not dry_run else min(len(drops), search.max_notify)

    # ---- Seed: record everything; alert nothing unless notify_on_seed ----
    if seed:
        # Only ever the first max_notify: a seed fetches seed_max_results (2000
        # by default) to build a complete cache, and posting that would be a
        # channel flood, not an alert.
        seed_shown = items[: search.max_notify] if notify_seed else []

        # Only the listings actually being posted are aspect-checked. The rest
        # of a seed is recorded, never alerted, so an unverified one costs
        # nothing worse than being suppressed -- which is what seeding is for --
        # and verifying a whole 2000-item seed window would be 2000 API calls.
        if seed_shown and search.verify_aspects and search.aspects:
            seed_shown, seed_rejected, _ = _verify_aspects(seed_shown, search, verify)
            # Dropped here, but still recorded below as part of `rest`, so they
            # are not re-offered as new on the first normal run.
            del seed_rejected

        if dry_run:
            logger.info("[dry-run] would seed %s with %d items", search.name, len(items))
            if notify_seed:
                logger.info(
                    "[dry-run] %s", fmt.format_seed(search, len(items), shown=len(seed_shown))
                )
                for item in seed_shown:
                    logger.info(
                        "[dry-run] %s",
                        fmt.format_item(item, search, include_bare_url=False, now=now),
                    )
            else:
                # A silent seed posts nothing per-item, so without a sample here
                # --dry-run would print a bare count -- useless for the thing it
                # exists for, which is eyeballing whether the filters are right.
                _log_sample(items, search)
            return SearchRunResult(search.name, seeded=True, fetched=len(items))

        # One line even when nothing is shown, so a working config is
        # distinguishable from a broken one. Listings follow it in the channel
        # itself -- not a thread -- so they're readable without a click; its ts
        # is still recorded on each hit to tie the batch back to this run.
        header_ts = post(
            channel, fmt.format_seed(search, len(items), shown=len(seed_shown)), None, False, None
        )

        # Same Slack-before-state, commit-per-item rule as a normal run.
        for index, item in enumerate(seed_shown):
            if index:
                time.sleep(pacing_seconds)
            _post_item(post, channel, item, search, now)
            store.append_seen(scope, [_entry(item, notified=True)])
            store.append_hits(
                [
                    _hit(
                        item,
                        is_seed=True,
                        notified=True,
                        notified_at=datetime.now(UTC),
                        slack_channel=channel,
                        slack_parent_ts=header_ts,
                    )
                ]
            )

        shown_ids = {i.item_id for i in seed_shown}
        rest = [i for i in items if i.item_id not in shown_ids]
        store.append_seen(scope, [_entry(i, notified=False) for i in rest])
        store.append_hits([_hit(i, is_seed=True) for i in rest])
        return SearchRunResult(search.name, seeded=True, fetched=len(items))

    # ---- Normal run -----------------------------------------------------
    # Alert whatever was deferred last run first: one held interval is the
    # deal, photo or no photo — an indefinite wait would trade a missing image
    # for a missing alert. (Checked regardless of defer_missing_image, so
    # flipping the flag off can't strand an already-deferred listing.)
    deferred_due = [
        i
        for i in items
        if i.item_id and (prior := seen.get(i.item_id)) and prior.deferred and not prior.notified
    ]

    # eBay's aspect_filter is advisory in practice: the relevance backfill
    # returns listings that ignore it, and they pass require_query_in_title
    # because they do carry the query words. Confirm the aspects against the
    # listing itself before alerting. Ordered before the image deferral so a
    # rejected listing never occupies a defer slot.
    aspect_rejected: list[ItemSummary] = []
    if search.verify_aspects and search.aspects and fresh:
        fresh, aspect_rejected, _unchecked = _verify_aspects(fresh, search, verify)

    # eBay's image CDN often lags a brand-new listing, so alerting the moment
    # it appears posts a photo-less card. Hold image-less finds one interval.
    defer_now: list[ItemSummary] = []
    if search.defer_missing_image:
        defer_now = [i for i in fresh if not i.thumbnail()]
        fresh = [i for i in fresh if i.thumbnail()]

    to_alert = deferred_due + fresh

    if dry_run:
        if defer_now:
            logger.info(
                "[dry-run] would defer %d image-less new listing(s) to the next run",
                len(defer_now),
            )
        drop_count = _refresh_with_price_drops(set())
        if not to_alert:
            return SearchRunResult(
                search.name,
                fetched=len(items),
                deferred=len(defer_now),
                price_drops=drop_count,
                swept=sweep,
            )
        logger.info("[dry-run] %s", fmt.format_header(search, len(to_alert)))
        for item in to_alert[: search.max_notify]:
            logger.info(
                "[dry-run] %s", fmt.format_item(item, search, include_bare_url=False, now=now)
            )
            if not item.thumbnail():
                # A deferred listing whose photo never appeared: it posts anyway.
                logger.info("[dry-run]   (no image — will fall back to link unfurl)")
        if len(to_alert) > search.max_notify:
            logger.info(
                "[dry-run] %s", fmt.format_overflow(len(to_alert), search.max_notify, search)
            )
        return SearchRunResult(
            search.name,
            new_count=len(to_alert),
            fetched=len(items),
            deferred=len(defer_now),
            price_drops=drop_count,
            swept=sweep,
        )

    if aspect_rejected and not dry_run:
        # Recorded as seen-but-not-notified: without this the same listing is
        # re-fetched and re-verified every interval, paying the getItem call
        # again each time for an answer that will not change.
        store.append_seen(scope, [_entry(i, notified=False) for i in aspect_rejected])

    if defer_now:
        # Recorded before anything else can fail: the point of a deferral is
        # remembering the sighting, so the next run alerts instead of
        # re-deferring. No hit row yet — that is written when the alert goes
        # out, keeping BigQuery at one row per new listing.
        logger.info(
            "%s: deferring %d image-less new listing(s) to the next run",
            search.name,
            len(defer_now),
        )
        store.append_seen(scope, [_entry(i, notified=False, deferred=True) for i in defer_now])

    if not to_alert:
        # No header message: a "0 new" post every interval would drown the channel.
        drop_count = _refresh_with_price_drops(set())
        return SearchRunResult(
            search.name,
            fetched=len(items),
            deferred=len(defer_now),
            price_drops=drop_count,
            swept=sweep,
        )

    # Header plus listings straight in the channel -- no thread, so hits are
    # readable at a glance. The header's ts is still stamped on each hit to tie
    # the batch back to this run.
    header_ts = post(channel, fmt.format_header(search, len(to_alert)), None, False, None)

    shown = to_alert[: search.max_notify]
    for index, item in enumerate(shown):
        if index:
            time.sleep(pacing_seconds)
        _post_item(post, channel, item, search, now)
        # Committed immediately, so a crash costs at most this one duplicate.
        store.append_seen(scope, [_entry(item, notified=True)])
        store.append_hits(
            [
                _hit(
                    item,
                    notified=True,
                    notified_at=datetime.now(UTC),
                    slack_channel=channel,
                    slack_parent_ts=header_ts,
                )
            ]
        )

    overflow = to_alert[search.max_notify :]
    if overflow:
        time.sleep(pacing_seconds)
        post(channel, fmt.format_overflow(len(to_alert), len(shown), search), None, False, None)
        # Recorded as un-notified (deferred cleared): without this they would
        # re-alert forever.
        store.append_seen(scope, [_entry(i, notified=False) for i in overflow])
        store.append_hits(
            [
                _hit(i, notified=False, slack_channel=channel, slack_parent_ts=header_ts)
                for i in overflow
            ]
        )

    # Refresh already-seen items so last_price/last_seen_at stay current, and
    # post any price drops among them.
    drop_count = _refresh_with_price_drops({i.item_id for i in to_alert})

    return SearchRunResult(
        search.name,
        new_count=len(to_alert),
        fetched=len(items),
        deferred=len(defer_now),
        price_drops=drop_count,
        swept=sweep,
    )


def _log_sample(items: list[ItemSummary], search: ResolvedSearch) -> None:
    """Print a readable sample of matched listings for --dry-run inspection."""
    if not items:
        logger.info("[dry-run] nothing matched -- loosen the filters or check the query")
        return

    sample = items[:DRY_RUN_SAMPLE]
    logger.info("[dry-run] showing %d of %d matches (newest first):", len(sample), len(items))
    for item in sample:
        price = item.price_decimal
        logger.info(
            "[dry-run]   %-9s %-70s %s",
            f"${price:,.2f}" if price is not None else "?",
            (item.title or "")[:70],
            item.item_web_url or "",
        )
    if len(items) > len(sample):
        logger.info("[dry-run]   ... and %d more", len(items) - len(sample))


def _baseline(prior: SeenEntry) -> Decimal | None:
    """The price a price drop is measured from: what the listing was posted at.

    Entries written before price drops existed have no alerted_price; for a
    posted one the previous refresh's price stands in, so the first refresh
    after the upgrade sets a baseline instead of never alerting. Never-posted
    entries (seeded, over max_notify, aspect-rejected) have no baseline.
    """
    if not prior.notified:
        return None
    return prior.alerted_price if prior.alerted_price is not None else prior.last_price


def _find_price_drops(
    items: list[ItemSummary], seen: dict[str, SeenEntry], search: ResolvedSearch
) -> list[tuple[ItemSummary, Decimal]]:
    """(item, was) for each already-posted Buy It Now listing whose price fell
    at least price_drop_pct below the price it was last posted at. Auctions are
    left out: their price only moves up."""
    if search.price_drop_pct is None or not search.price_drop_channel:
        return []
    keep = Decimal(100 - search.price_drop_pct) / Decimal(100)
    drops: list[tuple[ItemSummary, Decimal]] = []
    for item in items:
        prior = seen.get(item.item_id or "")
        price = item.price_decimal
        was = _baseline(prior) if prior else None
        if item.is_auction or price is None or not was:
            continue
        if price <= was * keep:
            drops.append((item, was))
    return drops


def _post_price_drops(
    drops: list[tuple[ItemSummary, Decimal]],
    *,
    search: ResolvedSearch,
    post: PostFn,
    store: SearchStateStore,
    hit: Callable[..., SearchHit],
    now: datetime,
    pacing_seconds: float,
) -> dict[str, Decimal]:
    """Post up to max_notify drops to price_drop_channel; item id -> new price.

    Only posted drops get a new baseline. The rest keep the old one, so they
    are found again (and posted) next run rather than silently absorbed.
    """
    channel = search.price_drop_channel or ""
    shown = drops[: search.max_notify]
    header_ts = post(channel, fmt.format_price_drop_header(search, len(shown)), None, False, None)
    posted: dict[str, Decimal] = {}
    for item, was in shown:
        time.sleep(pacing_seconds)
        message = fmt.build_price_drop_message(item, search, was=was, now=now)
        try:
            post(channel, message.text, None, message.unfurl_links, message.blocks)
        except SlackApiError as exc:
            if message.blocks is None or not _image_download_failed(exc):
                raise
            post(channel, message.text, None, True, None)
        posted[item.item_id or ""] = item.price_decimal or Decimal(0)
        store.append_hits(
            [
                hit(
                    item,
                    hit_type=HIT_TYPE_PRICE_DROP,
                    notified=True,
                    notified_at=datetime.now(UTC),
                    slack_channel=channel,
                    slack_parent_ts=header_ts,
                )
            ]
        )
    if len(drops) > len(shown):
        logger.info(
            "%s: %d more price drop(s) wait for the next run (max_notify=%d)",
            search.name,
            len(drops) - len(shown),
            search.max_notify,
        )
    return posted


def seen_refresh(items: list[ItemSummary], seen: dict[str, SeenEntry]) -> list[ItemSummary]:
    """Items we already knew about, for a last_seen_at/last_price refresh."""
    return [i for i in items if i.item_id and i.item_id in seen]


def pull_searches_repo(path: str | Path, *, timeout: float = 60) -> bool:
    """``git pull --ff-only`` in the directory containing the searches file.

    Fail-open by design: a pull failure means running with a slightly stale
    (but previously valid) config, which beats not running at all -- and this
    fires on every cron tick, so posting each failure to Slack would spam a
    persistent outage (box offline, expired token) every interval. A stale
    file that is also *broken* still fails loudly through the load_searches_file
    path below.

    Returns True if the pull succeeded, False otherwise (logged, never raised).
    """
    repo_dir = Path(path).parent
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:
        logger.warning("Could not pull searches repo %s: %s", repo_dir, exc)
        return False
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        logger.warning("git pull failed in %s: %s", repo_dir, detail)
        return False
    logger.info("Pulled searches repo %s: %s", repo_dir, (result.stdout or "").strip())
    return True


def watch_searches(
    *,
    force: bool = False,
    dry_run: bool = False,
    only: list[str] | None = None,
    reseed: list[str] | None = None,
    config_path: str | Path | None = None,
    flush: bool = True,
    list_only: bool = False,
    store: SearchStateStore | None = None,
    fetch: FetchFn | None = None,
    post: PostFn | None = None,
    verify: VerifyFn | None = None,
    quota_check: QuotaCheckFn | None = None,
    pacing_seconds: float = SLACK_PACING_SECONDS,
    retry_delay_seconds: float = TRANSIENT_RETRY_SECONDS,
) -> list[SearchRunResult]:
    """Run every due search once.

    ``quota_check`` reads the remaining Browse allowance. It defaults to eBay's
    ``getRateLimits`` only when ``fetch`` is also the default: an injected
    fetch is not spending eBay's allowance, so it gets no quota check unless
    one is injected alongside it.
    """
    settings = get_settings()
    path = config_path or settings.paths.searches_file

    # Pull runs for --list and --dry-run too, on purpose: "edit on my phone,
    # then ask the Slack bot for watch-searches --list" is the validation loop,
    # and it only works if listing sees the freshly pushed file.
    if settings.paths.searches_git_pull:
        if str(path).startswith("gs://"):
            # A gs:// file is deployed by a push to the searches repo, not
            # pulled; there is no clone here to run git in.
            logger.info("searches_git_pull ignored: %s is not a git clone", path)
        else:
            pull_searches_repo(path)

    # A config error is global, not per-search: fail the whole run rather than
    # half-running a broken file. Under cron nobody reads the log, so the error
    # goes to Slack too before it propagates.
    try:
        searches_file = load_searches_file(path)
        all_searches = searches_file.resolved()
    except Exception as exc:
        logger.error("Could not load searches config %s: %s", path, exc)
        if not (dry_run or list_only):
            try:
                (post or _default_post)(
                    _failure_channel(),
                    f"*⚠️ watch-searches: bad config*\n`{path}`\n```{exc}```",
                    None,
                    False,
                    None,
                )
            except Exception:
                logger.warning("Could not post the config error to Slack", exc_info=True)
        raise

    if list_only:
        for search in all_searches:
            state = "enabled" if search.enabled else "disabled"
            logger.info(
                "%-28s %-8s every %s -> %s",
                search.name,
                state,
                fmt.format_interval(search.interval),
                search.channel or "(default channel)",
            )
        return []

    if store is None and not dry_run:
        _require_durable_state_in_cloud(settings.paths.searches_state_uri)
    # Local disk, or GCS when paths.searches_state_uri is set (Cloud Run).
    store = store or open_search_state_store(settings)
    if quota_check is None and fetch is None:
        quota_check = _default_quota_check
    fetch = fetch or _default_fetch
    post = post or _default_post
    verify = verify or _default_verify

    store.limit_to_scopes(_scopes_in_use(all_searches))

    with store.lock() as acquired:
        if not acquired:
            logger.warning("Another watch-searches run holds the lock; skipping this tick.")
            return []
        return _run_locked(
            searches=all_searches,
            store=store,
            fetch=fetch,
            post=post,
            verify=verify,
            quota_check=quota_check,
            force=force,
            dry_run=dry_run,
            only=only,
            reseed=reseed or [],
            flush=flush,
            pacing_seconds=pacing_seconds,
            retry_delay_seconds=retry_delay_seconds,
        )


def _scopes_in_use(searches: list[ResolvedSearch]) -> set[str]:
    """Every seen-cache scope a search in the file could read or write.

    All searches, not just the due ones: the set only decides what gets
    downloaded, and over-including costs a few MB while under-including a
    scope that then gets written would be refused at upload. A search with no
    resolvable channel fails on its own later and touches no cache.
    """
    scopes: set[str] = set()
    for search in searches:
        try:
            scopes.add(seen_scope(_resolve_channel(search)))
        except ValueError:
            continue
    return scopes


def _require_durable_state_in_cloud(state_uri: str | None) -> None:
    """Refuse to run in Cloud Run with local state.

    A Cloud Run execution's filesystem is empty at start and discarded at the
    end, so local state would make every run a first run: a silent reseed at
    best, and a repost of every ``notify_on_seed`` search's matches every five
    minutes at worst. Cloud Run sets ``CLOUD_RUN_JOB`` in every job container.
    """
    if state_uri or not os.environ.get("CLOUD_RUN_JOB"):
        return
    raise RuntimeError(
        "watch-searches is running in Cloud Run with local state, which is "
        "discarded after every run. Set paths.searches_state_uri to a gs:// URI "
        "in the uploaded app.yaml (docs/content/guides/deployment.mdx, 'Saved searches')."
    )


def _run_locked(
    *,
    searches: list[ResolvedSearch],
    store: SearchStateStore,
    fetch: FetchFn,
    post: PostFn,
    verify: VerifyFn,
    force: bool,
    dry_run: bool,
    only: list[str] | None,
    reseed: list[str],
    flush: bool,
    quota_check: QuotaCheckFn | None = None,
    pacing_seconds: float = SLACK_PACING_SECONDS,
    retry_delay_seconds: float = TRANSIENT_RETRY_SECONDS,
) -> list[SearchRunResult]:
    now = datetime.now(UTC)
    run_id = uuid.uuid4().hex
    state = store.load_state()

    # A quota pause covers every search, so it is checked before anything
    # else. --force overrides it (a human asked); the scheduler never forces.
    quota = store.load_quota()
    resumed_from: datetime | None = None
    if quota.paused_until is not None:
        if now < quota.paused_until and not force:
            logger.info(
                "Browse quota paused until %s; skipping this tick.",
                quota.paused_until.isoformat(),
            )
            return []
        resumed_from = quota.paused_at or quota.paused_until
        if not dry_run:
            store.save_quota(_cleared(quota))

    candidates = [s for s in searches if s.enabled]
    if only:
        candidates = [s for s in candidates if s.name in set(only)]

    # Validate reseed names against the searches that will actually run,
    # *before* destroying anything: clearing the cache of a search that then
    # doesn't run would hand it to a later silent recovery seed (or, if its
    # recorded seed matched zero items, to a false alert storm) — and a typo'd
    # name would silently do nothing.
    if reseed:
        runnable = {s.name for s in candidates}
        unknown = sorted(set(reseed) - runnable)
        if unknown:
            raise ValueError(
                f"--reseed target(s) not in this run: {', '.join(unknown)}. "
                "A reseed target must be an enabled search, and must match "
                "--only when that filter is given."
            )

    # Discarding a seen-cache is the most destructive thing this command does,
    # and --dry-run promises no state writes -- so a dry run only *rehearses* a
    # reseed. The names are still forced due below and still take the seed path,
    # which is the whole point of rehearsing one.
    if reseed and not dry_run:
        by_name = {s.name: s for s in candidates}
        for name in reseed:
            # Only this search's entries: the scope is shared with every other
            # search on the same channel, and blanking the file would re-alert
            # everything those siblings have already reported.
            store.clear_seen_for(seen_scope(_resolve_channel(by_name[name])), name)
            if name in state:
                store.mark(name, last_run_at=now, status="reseed", seeded_at=None, seed_count=None)
        state = store.load_state()
    due = [
        s
        for s in candidates
        if s.name in set(reseed) or store.is_due(s, now, state=state, force=force)
    ]

    if not due:
        logger.info("No searches due (%d enabled).", len(candidates))
        if resumed_from is not None and not dry_run:
            _post_resumed(post, resumed_from)
        return []

    # Read the allowance only when something will spend it.
    reading = _read_quota(quota_check)
    decision = browse_quota.decide(reading)
    if reading is not None:
        logger.info(
            "Browse quota: %d of %d calls left (%s), mode=%s",
            reading.remaining,
            reading.limit,
            reading.resource,
            decision.mode,
        )
        if not dry_run:
            store.save_quota(_with_reading(store.load_quota(), reading, now))
    if decision.mode == "pause" and not force:
        logger.warning("Browse quota nearly used up; pausing before it runs out.")
        if not dry_run:
            _pause(
                store,
                post,
                now,
                reason=f"{reading.remaining} of {reading.limit} calls left" if reading else None,
                ran=0,
                waiting=len(due),
            )
            store.checkpoint()
        return []
    if decision.conserve and not force:
        stretched = [
            s
            for s in due
            if s.name in set(reseed)
            or store.is_due(_conserve_interval(s), now, state=state, force=force)
        ]
        logger.info(
            "Browse quota low: conserving (%d of %d due searches run this tick, "
            "no sweeps, aspect checks capped at %d).",
            len(stretched),
            len(due),
            browse_quota.CONSERVE_VERIFY_BUDGET,
        )
        due = stretched
    conserve = decision.conserve and not force

    fetch = _with_retry(fetch, retry_delay_seconds)
    verify = _with_retry(verify, retry_delay_seconds)

    results: list[SearchRunResult] = []
    failures: list[tuple[str, str]] = []
    quota_hit: str | None = None
    # scope -> longest retention among the searches sharing it. Compaction is
    # per file, so the most generous prune window has to win: pruning a shared
    # scope with a 30-day search's window would silently discard the history a
    # 90-day sibling still dedups against, and those listings would re-alert.
    prune_days: dict[str, int] = {}

    for position, search in enumerate(due):
        run_state = state.get(search.name)
        seeded = run_state is not None and run_state.seeded_at is not None

        try:
            # Resolved first because the seen-cache is keyed by channel, so the
            # cache-lost check can't run until we know which scope to look in.
            channel = _resolve_channel(search)
            scope = seen_scope(channel)
            prune_days[scope] = max(prune_days.get(scope, 0), search.prune_seen_after_days)
            # Seed when: explicitly asked; never seeded; the seen-cache was lost
            # behind our back; or the last run is so stale that these listings
            # are hours old and no longer actionable. Each case would otherwise
            # dump a whole result page into Slack as "new".
            seed_reason = _seed_reason(
                search, store=store, now=now, reseed=reseed, seeded=seeded, scope=scope
            )
            # notify_on_seed covers the seeds a human caused and is expecting
            # output from. The recovery seeds stay silent whatever the config
            # says -- they exist to *suppress* an alert storm over listings that
            # are already old.
            notify_seed = search.notify_on_seed and seed_reason in ("first", "manual")
            sweep = _sweep_due(search, run_state, now) and not conserve
            if seed_reason:
                logger.info("%s: seeding (%s), notify=%s", search.name, seed_reason, notify_seed)
            result = run_one_search(
                _conserve_verify(search) if conserve else search,
                store=store,
                run_id=run_id,
                now=now,
                fetch=fetch,
                post=post,
                verify=verify,
                channel=channel,
                seed=bool(seed_reason),
                notify_seed=notify_seed,
                dry_run=dry_run,
                pacing_seconds=pacing_seconds,
                sweep=sweep,
            )
            results.append(result)
            if not dry_run:
                store.mark(
                    search.name,
                    last_run_at=now,
                    status="ok",
                    new_count=result.new_count,
                    seeded_at=now if seed_reason else UNCHANGED,
                    seed_count=result.fetched if seed_reason else UNCHANGED,
                    swept_at=now if result.swept else UNCHANGED,
                )
                # Durable per search, so a killed run re-alerts at most the
                # search it was in (a no-op for the local store).
                store.checkpoint()
            logger.info(
                "%s: fetched=%d new=%d deferred=%d price_drops=%d%s%s",
                search.name,
                result.fetched,
                result.new_count,
                result.deferred,
                result.price_drops,
                " (seeded)" if result.seeded else "",
                " (swept)" if result.swept else "",
            )
        except Exception as exc:  # noqa: BLE001 - one search must not kill the run
            error = browse_quota.describe_error(exc)
            if browse_quota.is_quota_error(exc):
                # The allowance is gone for every search, not just this one:
                # stop here instead of collecting a 429 from each of the rest.
                logger.warning(
                    "Search %s hit the Browse quota (%s); stopping the run with %d "
                    "search(es) still waiting.",
                    search.name,
                    error,
                    len(due) - position,
                )
                quota_hit = error
                if not dry_run:
                    store.mark(search.name, last_run_at=now, status="quota", error=error)
                    store.checkpoint()
                break
            logger.exception("Search %s failed", search.name)
            failures.append((search.name, error))
            if not dry_run:
                # Advance last_run_at anyway: a permanently broken search that
                # retried every tick would burn the Browse quota for nothing.
                store.mark(search.name, last_run_at=now, status="error", error=error)
                store.checkpoint()

    # Once per scope, after every search has finished appending to it — a
    # per-search compaction would rewrite the same shared file repeatedly.
    if not dry_run:
        for scope, days in prune_days.items():
            store.compact_seen(scope, prune_before=now - timedelta(days=days))

    if flush and not dry_run:
        # Attempted every run, not just runs with new hits: flush_append_log
        # no-ops on an empty buffer, and gating on any_new would strand a
        # buffer left behind by a failed flush until the next hit came along.
        try:
            obj = store.flush_append_log()
            if obj:
                logger.info("Flushed search hits to gs://.../%s", obj)
                # Record the emptied buffer at once: a GCS-backed run dying
                # before its final upload would otherwise re-load these rows
                # into BigQuery next run.
                store.checkpoint()
        except Exception:
            # The buffer survives and retries next run. Dedup never depended on
            # BigQuery, so this cannot cause a duplicate or a missed alert.
            logger.warning("Failed to flush search hits; will retry next run", exc_info=True)

    if failures and not dry_run:
        try:
            post(_failure_channel(), fmt.format_run_summary(failures), None, False, None)
        except Exception:
            logger.warning("Could not post failure summary to Slack", exc_info=True)

    if not dry_run:
        if quota_hit is not None:
            _pause(
                store,
                post,
                now,
                reason=quota_hit,
                ran=len(results),
                waiting=len(due) - len(results) - len(failures),
            )
            store.checkpoint()
        elif resumed_from is not None:
            _post_resumed(post, resumed_from)

    return results


# ----------------------------------------------------------------------
# Browse quota
# ----------------------------------------------------------------------
def _read_quota(quota_check: QuotaCheckFn | None) -> RateLimit | None:
    """The allowance reading, or None. Never fatal: without a reading the run
    goes ahead and the 429 handling is the backstop."""
    if quota_check is None:
        return None
    try:
        return quota_check()
    except Exception:  # noqa: BLE001 - a monitoring call must not stop alerts
        logger.warning("Could not read the Browse quota; running without it", exc_info=True)
        return None


def _with_retry(fn: Callable, delay: float) -> Callable:
    """``fn`` with one retry after ``delay`` seconds on a transient eBay error
    (the OAuth token call failing, an eBay 5xx). Anything else is raised as is."""

    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if not browse_quota.is_transient_error(exc):
                raise
            logger.warning(
                "Transient eBay error (%s); retrying once in %.0fs",
                browse_quota.describe_error(exc),
                delay,
            )
            if delay > 0:
                time.sleep(delay)
            return fn(*args, **kwargs)

    return call


def _conserve_interval(search: ResolvedSearch) -> ResolvedSearch:
    return search.model_copy(
        update={"interval": search.interval * browse_quota.CONSERVE_INTERVAL_FACTOR}
    )


def _conserve_verify(search: ResolvedSearch) -> ResolvedSearch:
    budget = min(search.verify_aspects_budget, browse_quota.CONSERVE_VERIFY_BUDGET)
    return search.model_copy(update={"verify_aspects_budget": budget})


def _cleared(quota: QuotaState) -> QuotaState:
    return QuotaState(
        checked_at=quota.checked_at,
        limit=quota.limit,
        remaining=quota.remaining,
        reset=quota.reset,
    )


def _with_reading(quota: QuotaState, reading: RateLimit, now: datetime) -> QuotaState:
    return QuotaState(
        paused_until=quota.paused_until,
        paused_at=quota.paused_at,
        pause_reason=quota.pause_reason,
        checked_at=now,
        limit=reading.limit,
        remaining=reading.remaining,
        reset=reading.reset,
    )


def _pause(
    store: SearchStateStore,
    post: PostFn,
    now: datetime,
    *,
    reason: str | None,
    ran: int,
    waiting: int,
) -> None:
    """Record a pause until the allowance resets and say so once in Slack."""
    quota = store.load_quota()
    reading = (
        RateLimit(
            resource="stored",
            limit=quota.limit or 0,
            remaining=quota.remaining or 0,
            reset=quota.reset,
        )
        if quota.reset is not None
        else None
    )
    until = browse_quota.next_reset(now, reading)
    store.save_quota(
        QuotaState(
            paused_until=until,
            paused_at=now,
            pause_reason=reason,
            checked_at=quota.checked_at,
            limit=quota.limit,
            remaining=quota.remaining,
            reset=quota.reset,
        )
    )
    logger.warning("Browse quota pause until %s (%s)", until.isoformat(), reason)
    try:
        post(
            _failure_channel(),
            fmt.format_quota_paused(
                until=browse_quota.format_pacific(until), reason=reason, ran=ran, waiting=waiting
            ),
            None,
            False,
            None,
        )
    except Exception:
        logger.warning("Could not post the quota pause to Slack", exc_info=True)


def _post_resumed(post: PostFn, paused_from: datetime) -> None:
    try:
        post(
            _failure_channel(),
            fmt.format_quota_resumed(since=browse_quota.format_pacific(paused_from)),
            None,
            False,
            None,
        )
    except Exception:
        logger.warning("Could not post the quota resume to Slack", exc_info=True)


def _sweep_due(search: ResolvedSearch, run_state: SearchRunState | None, now: datetime) -> bool:
    """Whether this run should do a deep price-drop sweep (price_drop_sweep_every)."""
    if search.price_drop_pct is None or search.price_drop_sweep_every is None:
        return False
    last = run_state.last_sweep_at if run_state else None
    return last is None or now - last >= search.price_drop_sweep_every


def _seed_reason(
    search: ResolvedSearch,
    *,
    store: SearchStateStore,
    now: datetime,
    reseed: list[str],
    seeded: bool,
    scope: str,
) -> str | None:
    """Why this search is seeding, or None if it isn't.

    The reason is what ``notify_on_seed`` keys off: a first-ever or explicitly
    requested seed is something a human is waiting on, while ``recovered`` and
    ``stale`` are the watcher quietly repairing itself. Ordered so the two
    state-reading checks are only reached when the cheap ones don't decide it.
    """
    if search.name in set(reseed):
        return "manual"
    if not seeded:
        return "first"
    if store.cache_was_lost(search.name, scope):
        return "recovered"
    if store.is_stale(search, now):
        return "stale"
    return None


def _failure_channel() -> str:
    slack = get_settings().slack
    return slack.search_channel or slack.notify_channel

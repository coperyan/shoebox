"""Refresh live listings as brand-new ones: delete the inventory item, recreate it.

``relist-listings`` keeps each SKU's inventory item and swaps only its offer.
This pipeline goes one step further, the API equivalent of "end listing, then
sell a similar item": ``deleteInventoryItem`` ends the live listing and deletes
its offers, and the item and a fresh offer are rebuilt from what eBay held, so
the new listing has a new item ID and no ties to the old one beyond the SKU.

Nothing is re-derived: title, description, aspects, condition, packaging,
price, policies (best-offer thresholds included) and store categories are
carried across exactly. Pictures come from the live listing and are re-hosted
in GCS first, because the old listing's eBay picture URLs are not something to
depend on once it has ended.

Because a delete can't be undone, every listing is snapshotted to
``<exports_dir>/refresh_snapshots/<run>/<sku>.json`` *before* it is touched.
If a recreate fails after the delete, ``refresh-listings --restore <file|dir>``
rebuilds the listing from that snapshot.

What a refresh loses, by design: watchers, view and sales history, open best
offers, and the listing's search standing. Watched listings are skipped unless
``include_watched`` is set.

``--from-plan`` drives a markdown round from a price plan (a CSV, or the
``Cut Price`` sheet of the markdown workbook): each planned listing is
refreshed *at its planned price*, so the cut lands on a brand-new listing.
Listings not run by a live Inventory API offer (no SKU, no offer, or an offer
left on an older listing) can't be deleted and recreated through the API;
they are repriced in place instead (Trading ``ReviseFixedPriceItem``).
Planned rows are skipped -- with the reason in the report -- when the title
names a PSA grade (graded cards are never repriced), the listing is watched,
no longer active, or already priced differently from what the plan saw, or
when the planned price isn't a cut or is under eBay's $0.99 minimum.
``limit`` caps how many listings one run changes; re-running the same plan
continues where the last run stopped, because refreshed listings have new
item IDs and no longer match it.

A plan run leaves promoted-listing ads alone (automated campaigns pick the new
listings up). With ``schedule_every`` the recreated listings are scheduled to
start that many minutes apart instead of going live at once, skipping the
quiet hours (local to ``schedule_tz``). The old listing still ends when the
run reaches it, so a card is off eBay until its slot. Repricing in place
can't be scheduled and takes effect immediately.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from shoebox.clients.ebay.client import EbayClient
from shoebox.clients.ebay.errors import EbayClientError
from shoebox.clients.gcs import GCSClient
from shoebox.pipelines.relist_listings import get_active_listings, get_listing_df
from shoebox.services.listing_pictures import live_picture_urls, rehost_live_pictures
from shoebox.services.listings import ListingService
from shoebox.settings import get_settings
from shoebox.transforms.listing_builder import refresh_inventory_item_body, round_trip_offer_body

logger = logging.getLogger(__name__)

# Ad rate (percent) for a promoted listing whose old ad didn't report one.
_DEFAULT_PROMOTE_RATE = 7

# eBay's minimum fixed price.
_MIN_PRICE = 0.99

# Plan column names accepted, normalised to the names on the right.
_PLAN_COLUMNS = {
    "item_id": "item_id",
    "item id": "item_id",
    "new_price": "new_price",
    "new price": "new_price",
    "current_price": "current_price",
    "current price": "current_price",
    "test_group": "test_group",
    "test group": "test_group",
}
_PLAN_SHEET = "Cut Price"

ROUTE_REFRESH = "refresh"
ROUTE_REVISE = "revise_in_place"


def _campaign_ads(ebay_api: EbayClient) -> pd.DataFrame:
    ads = pd.json_normalize(ebay_api.marketing.get_campaign_ads())
    cols = ["campaign_id", "ad_id", "listing_id", "bid_percentage"]
    for c in cols:
        if c not in ads.columns:
            ads[c] = None
    return ads[cols]


def select_listings(
    ebay_api: EbayClient,
    *,
    skus: list[str] | None = None,
    item_ids: list[str] | None = None,
    aged: bool = False,
    min_age: int = 90,
    min_price: float = 2,
    min_impressions: int = 100,
    include_watched: bool = False,
    limit: int | None = None,
) -> pd.DataFrame:
    """Live single-SKU listings to refresh, with their ad (if any) joined on."""
    if not (skus or item_ids or aged):
        raise ValueError("Name listings with --sku / --item-id, or pass --aged")

    if aged:
        df = get_listing_df(ebay_api)
        df = df[
            (df["listing_age"] >= min_age)
            & (df["price"] > min_price)
            & (df["LISTING_IMPRESSION_TOTAL"] >= min_impressions)
        ]
    else:
        df = get_active_listings(ebay_api)
        wanted_skus, wanted_ids = set(skus or []), {str(i) for i in item_ids or []}
        df = df[df["sku"].isin(wanted_skus) | df["item_id"].astype(str).isin(wanted_ids)]
        found = set(df["sku"]) | set(df["item_id"].astype(str))
        for missing in sorted((wanted_skus | wanted_ids) - found):
            logger.warning("%s is not an active single-SKU listing; skipping", missing)

    watchers = df["watchers"] if "watchers" in df.columns else pd.Series(0, index=df.index)
    watched = pd.to_numeric(watchers, errors="coerce").fillna(0) > 0
    if not include_watched and watched.any():
        for title in df.loc[watched, "title"]:
            logger.info("Skipping watched listing (would lose its watchers): %s", title)
        df = df[~watched]

    df = df.merge(_campaign_ads(ebay_api), how="left", left_on="item_id", right_on="listing_id")
    df = df.drop_duplicates(subset="sku")
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df = df.sort_values(by="price", ascending=False).reset_index(drop=True)
    if limit is not None:
        df = df.head(limit)
    return df


def load_price_plan(path: Path, *, group: str | None = None) -> pd.DataFrame:
    """Read a price plan: one row per listing with ``item_id`` and ``new_price``.

    A ``.csv``, or an ``.xlsx`` whose ``Cut Price`` sheet (the markdown
    workbook's) holds the rows. ``current_price`` (the price the plan was
    built against) and ``test_group`` are optional; ``group`` keeps only the
    rows whose test group matches it.
    """
    path = Path(path)
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        raw = pd.read_excel(path, sheet_name=_PLAN_SHEET, dtype={"Item ID": str, "item_id": str})
    else:
        raw = pd.read_csv(path, dtype={"Item ID": str, "item_id": str})
    plan = raw.rename(columns=lambda c: _PLAN_COLUMNS.get(str(c).strip().lower(), c))
    missing = {"item_id", "new_price"} - set(plan.columns)
    if missing:
        raise ValueError(f"{path}: plan needs columns {sorted(missing)}")
    keep = [c for c in ("item_id", "new_price", "current_price", "test_group") if c in plan.columns]
    plan = plan[keep].dropna(subset=["item_id"]).copy()
    plan["item_id"] = plan["item_id"].astype(str).str.strip().str.removesuffix(".0")
    plan["new_price"] = pd.to_numeric(plan["new_price"], errors="coerce")
    if "current_price" in plan.columns:
        plan["current_price"] = pd.to_numeric(plan["current_price"], errors="coerce")
    if group is not None:
        if "test_group" not in plan.columns:
            raise ValueError(f"{path}: --group given but the plan has no test_group column")
        plan = plan[plan["test_group"].astype(str).str.strip().str.lower() == group.lower()]
    dupes = plan["item_id"][plan["item_id"].duplicated()]
    if not dupes.empty:
        raise ValueError(f"{path}: item IDs listed twice: {', '.join(sorted(set(dupes)))}")
    return plan.reset_index(drop=True)


def plan_skip_reason(row: pd.Series, *, include_watched: bool = False) -> str | None:
    """Why a planned listing must not be repriced now, or None if it may be."""
    title = str(row.get("title") or "")
    if "psa" in title.lower():
        return "graded (PSA) card: never repriced"
    live = pd.to_numeric(row.get("price"), errors="coerce")
    new = row.get("new_price")
    if new is None or pd.isna(new):
        return "plan has no new price"
    watchers = pd.to_numeric(row.get("watchers"), errors="coerce")
    if not include_watched and not pd.isna(watchers) and watchers > 0:
        return f"watched by {int(watchers)}: a refresh would drop them (send an offer instead)"
    planned_from = row.get("current_price")
    if planned_from is not None and not pd.isna(planned_from) and abs(live - planned_from) > 0.005:
        return f"live price ${live:.2f} differs from the plan's ${planned_from:.2f}; re-score it"
    if new < _MIN_PRICE:
        return f"planned ${new:.2f} is under eBay's ${_MIN_PRICE:.2f} minimum"
    if new >= live - 0.005:
        return f"planned ${new:.2f} is not below the live ${live:.2f}"
    return None


def select_from_plan(
    ebay_api: EbayClient, plan: pd.DataFrame, *, include_watched: bool = False
) -> pd.DataFrame:
    """Planned listings joined to their live state, each with a ``skip_reason`` (or None).

    Reads every active listing, SKU-less ones included (those are repriced in
    place), so planned rows that are no longer live are reported, not lost.
    """
    live = pd.DataFrame(ebay_api.trading.get_active_listings())
    if live.empty:
        live = pd.DataFrame(columns=["item_id", "sku", "title", "price", "watchers"])
    live["item_id"] = live["item_id"].astype(str)
    df = plan.merge(live, on="item_id", how="left", indicator=True)
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df = df.merge(_campaign_ads(ebay_api), how="left", left_on="item_id", right_on="listing_id")
    df = df.drop_duplicates(subset="item_id")
    # Set last, as plain objects: a merge would turn the None of a clean row into NaN.
    df["skip_reason"] = pd.Series(
        [
            "not an active listing (sold or ended since the plan)"
            if merged == "left_only"
            else plan_skip_reason(row, include_watched=include_watched)
            for merged, (_, row) in zip(df["_merge"], df.iterrows(), strict=True)
        ],
        index=df.index,
        dtype=object,
    )
    df = df.drop(columns="_merge")
    return df.sort_values(by="price", ascending=False, na_position="last").reset_index(drop=True)


def drop_unreachable_best_offer_prices(offer_body: dict[str, Any], price: float) -> list[str]:
    """Remove best-offer auto-accept/decline prices at or above ``price``.

    eBay refuses an offer whose thresholds sit at or above its own price, so a
    cut below an old threshold would otherwise fail on publish. Returns what
    was dropped, for the report.
    """
    terms = (offer_body.get("listingPolicies") or {}).get("bestOfferTerms") or {}
    dropped = []
    for key in ("autoAcceptPrice", "autoDeclinePrice"):
        value = pd.to_numeric((terms.get(key) or {}).get("value"), errors="coerce")
        if not pd.isna(value) and value >= price - 0.005:
            terms.pop(key)
            dropped.append(f"{key} ${value:.2f}")
    return dropped


def parse_quiet_hours(text: str) -> tuple[int, int]:
    """``"1-6"`` -> (1, 6): local hours [1:00, 6:00) get no start slot."""
    try:
        start, end = (int(x) for x in text.split("-"))
    except ValueError as e:
        raise ValueError(f"quiet hours must look like 1-6; got {text!r}") from e
    if not (0 <= start <= 23 and 0 <= end <= 24 and start != end):
        raise ValueError(f"quiet hours must be two distinct hours 0-24; got {text!r}")
    return start, end


def _in_quiet_hours(local: datetime, quiet: tuple[int, int] | None) -> bool:
    if not quiet:
        return False
    start, end = quiet
    hour = local.hour
    return start <= hour < end if start < end else hour >= start or hour < end


def schedule_slots(
    *,
    every_minutes: int,
    tz: str = "America/New_York",
    quiet: tuple[int, int] | None = (1, 6),
    start: datetime | None = None,
    now: datetime | None = None,
    lead_minutes: int = 30,
) -> Iterator[datetime]:
    """Endless listing start times (UTC), ``every_minutes`` apart, none in quiet hours.

    ``start`` is a local time in ``tz`` (naive or aware); by default the first
    top of the hour at least ``lead_minutes`` from ``now``, so the run has time
    to publish before its first slot comes due.
    """
    if every_minutes <= 0:
        raise ValueError("every_minutes must be positive")
    zone = ZoneInfo(tz)
    now = (now or datetime.now(UTC)).astimezone(zone)
    if start is None:
        t = (now + timedelta(minutes=lead_minutes)).replace(minute=0, second=0, microsecond=0)
        if t < now + timedelta(minutes=lead_minutes):
            t += timedelta(hours=1)
    else:
        t = start.replace(tzinfo=zone) if start.tzinfo is None else start.astimezone(zone)
        if t <= now:
            raise ValueError(f"schedule start {t.isoformat()} is not in the future")
    return _slots_from(t, timedelta(minutes=every_minutes), zone, quiet)


def _slots_from(
    t: datetime, step: timedelta, zone: ZoneInfo, quiet: tuple[int, int] | None
) -> Iterator[datetime]:
    while True:
        if not _in_quiet_hours(t, quiet):
            yield t.astimezone(UTC)
        # Step in absolute time and re-localize, so DST shifts can't double a slot.
        t = (t.astimezone(UTC) + step).astimezone(zone)


def _ebay_time(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _none_if_nan(value: Any) -> Any:
    return None if value is None or (isinstance(value, float) and pd.isna(value)) else value


def build_snapshot(
    row: pd.Series,
    ebay_api: EbayClient,
    gcs_client: GCSClient | None,
    settings,
    *,
    rehost: bool,
    new_price: float | None = None,
) -> dict[str, Any]:
    """Everything needed to recreate a listing, gathered while it still exists.

    ``rehost`` copies the live pictures to GCS (needed to apply); a preview
    leaves GCS alone and records the live picture URLs instead. ``new_price``
    recreates the listing at that price instead of its live one.
    """
    sku, item_id = row["sku"], str(row["item_id"])

    item = ebay_api.inventory.get_inventory_item(sku)
    if item.inventory_item_group_keys:
        raise EbayClientError(
            f"sku={sku} is part of a variation listing; deleting it would pull it from the group"
        )
    offer = ebay_api.inventory.find_offer(sku)
    if offer is None:
        raise EbayClientError(f"sku={sku} has no offer; not an Inventory API listing")
    if offer.status != "PUBLISHED" or str(offer.listing_id) != item_id:
        raise EbayClientError(
            f"sku={sku}: offer {offer.offer_id} is {offer.status} on listing "
            f"{offer.listing_id}, not live on {item_id}"
        )

    if rehost:
        image_urls = rehost_live_pictures(
            ebay_api, item_id=item_id, sku=sku, gcs=gcs_client, settings=settings
        )
    else:
        image_urls = live_picture_urls(ebay_api, item_id)

    rate = _none_if_nan(row.get("bid_percentage"))
    # Live price from GetMyeBaySelling, not the offer's own: a listing
    # repriced in Seller Hub keeps the old value on its offer.
    price = new_price if new_price is not None else _none_if_nan(row.get("price"))
    offer_body = round_trip_offer_body(offer.raw, price=price)
    dropped = drop_unreachable_best_offer_prices(offer_body, price) if new_price is not None else []
    return {
        "sku": sku,
        "item_id": item_id,
        "title": row.get("title"),
        "price": _none_if_nan(row.get("price")),
        "ad_id": _none_if_nan(row.get("ad_id")),
        "campaign_id": _none_if_nan(row.get("campaign_id")),
        # eBay rates carry one decimal (12.5%); rounding to a whole number
        # would quietly move the new ad off the old rate.
        "promote_rate": round(float(rate), 1) if rate else _DEFAULT_PROMOTE_RATE,
        "inventory_item_body": refresh_inventory_item_body(item, image_urls),
        "new_price": new_price,
        "dropped_best_offer_prices": dropped,
        "offer_body": offer_body,
        "original": {"inventory_item": item.raw, "offer": offer.raw},
        "taken_at": datetime.now(UTC).isoformat(),
    }


def write_snapshot(snapshot: dict[str, Any], run_dir: Path) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / f"{snapshot['sku']}.json"
    path.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
    return path


def refresh_one(snapshot: dict[str, Any], service: ListingService) -> str | None:
    """Delete and recreate one listing from its snapshot; returns the new listing ID."""
    out = service.refresh_listing(
        sku=snapshot["sku"],
        inventory_item_body=snapshot["inventory_item_body"],
        offer_body=snapshot["offer_body"],
        existing_ad_id=snapshot.get("ad_id"),
        campaign_id=snapshot.get("campaign_id"),
        promote_rate=snapshot.get("promote_rate") or _DEFAULT_PROMOTE_RATE,
    )
    publish = out.get("publish") or {}
    return publish.get("listing_id") or publish.get("listingId")


def restore(path: Path) -> list[dict[str, Any]]:
    """Recreate listings from snapshot files (one file, or every *.json in a directory)."""
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    service = ListingService(EbayClient())
    results = []
    for f in files:
        snap = json.loads(f.read_text(encoding="utf-8"))
        start = (snap.get("offer_body") or {}).get("listingStartDate")
        if start and datetime.fromisoformat(start.replace("Z", "+00:00")) <= datetime.now(UTC):
            # A scheduled slot that has passed: eBay refuses past start dates.
            snap["offer_body"].pop("listingStartDate")
            logger.info("sku=%s: scheduled start %s has passed; listing now", snap["sku"], start)
        try:
            out = service.recreate_listing(
                sku=snap["sku"],
                inventory_item_body=snap["inventory_item_body"],
                offer_body=snap["offer_body"],
                campaign_id=snap.get("campaign_id"),
                promote_rate=snap.get("promote_rate") or _DEFAULT_PROMOTE_RATE,
            )
            publish = out.get("publish") or {}
            new_id = publish.get("listing_id") or publish.get("listingId")
            logger.info("Restored sku=%s -> listing %s", snap["sku"], new_id)
            results.append({"sku": snap["sku"], "new_item_id": new_id, "error": None})
        except Exception as e:
            logger.error("Restore failed for sku=%s (%s): %s", snap["sku"], f, e)
            results.append({"sku": snap["sku"], "new_item_id": None, "error": str(e)})
    return results


def _no_inventory_offer(e: Exception) -> bool:
    """The live listing isn't run by an Inventory API offer: no offer on the SKU,
    or the SKU's only offer belongs to some other (ended) listing, as happens
    when a listing is relisted from Seller Hub. Either way only an in-place
    revision reaches it."""
    return isinstance(e, EbayClientError) and ("has no offer" in str(e) or "not live on" in str(e))


def _apply_planned_row(
    row: pd.Series,
    entry: dict[str, Any],
    *,
    ebay_api: EbayClient,
    gcs_client: GCSClient | None,
    settings,
    service: ListingService,
    run_dir: Path,
    apply: bool,
    slots: Iterator[datetime] | None = None,
) -> None:
    """Refresh one planned listing at its new price, or reprice it in place.

    With ``slots``, a refreshed listing takes the next start time from it.
    """
    new_price = float(row["new_price"])
    route = ROUTE_REVISE if not _none_if_nan(row.get("sku")) else ROUTE_REFRESH
    snapshot = None
    if route == ROUTE_REFRESH:
        try:
            snapshot = build_snapshot(
                row, ebay_api, gcs_client, settings, rehost=apply, new_price=new_price
            )
        except EbayClientError as e:
            if not _no_inventory_offer(e):
                raise
            route = ROUTE_REVISE
    entry["route"] = route

    if route == ROUTE_REVISE:
        if not apply:
            logger.info(
                "[preview] Would reprice item %s in place: $%.2f -> $%.2f",
                entry["old_item_id"],
                row["price"],
                new_price,
            )
            entry["status"] = "preview"
            return
        ebay_api.trading.revise_price(entry["old_item_id"], new_price)
        entry["new_item_id"] = entry["old_item_id"]
        entry["status"] = "repriced"
        logger.info("Repriced item %s in place to $%.2f", entry["old_item_id"], new_price)
        return

    entry["dropped_best_offer_prices"] = "; ".join(snapshot["dropped_best_offer_prices"])
    # Promotions are left to the automated campaigns: no ad deleted or created.
    snapshot["ad_id"] = snapshot["campaign_id"] = None
    if slots is not None:
        slot = next(slots)
        snapshot["offer_body"]["listingStartDate"] = _ebay_time(slot)
        entry["scheduled_start_utc"] = _ebay_time(slot)
    snap_path = write_snapshot(snapshot, run_dir)
    entry["snapshot"] = str(snap_path)
    if not apply:
        logger.info(
            "[preview] Would delete + recreate sku=%s at $%.2f%s (%s)",
            row["sku"],
            new_price,
            f", starting {entry['scheduled_start_utc']}" if slots is not None else "",
            snap_path,
        )
        entry["status"] = "preview"
        return
    entry["new_item_id"] = refresh_one(snapshot, service)
    entry["status"] = "refreshed"
    logger.info(
        "Refreshed sku=%s at $%.2f: %s -> %s",
        row["sku"],
        new_price,
        entry["old_item_id"],
        entry["new_item_id"],
    )


def main(
    *,
    skus: list[str] | None = None,
    item_ids: list[str] | None = None,
    aged: bool = False,
    min_age: int = 90,
    min_price: float = 2,
    min_impressions: int = 100,
    include_watched: bool = False,
    limit: int | None = None,
    apply: bool = False,
    plan_path: Path | None = None,
    group: str | None = None,
    schedule_every: int | None = None,
    schedule_start: datetime | None = None,
    schedule_tz: str = "America/New_York",
    quiet_hours: tuple[int, int] | None = (1, 6),
) -> pd.DataFrame:
    # Validate the schedule before touching eBay, so a bad one changes nothing.
    if schedule_every is not None and plan_path is None:
        raise ValueError("scheduling applies only to --from-plan runs")
    slots = (
        schedule_slots(
            every_minutes=schedule_every, tz=schedule_tz, quiet=quiet_hours, start=schedule_start
        )
        if schedule_every
        else None
    )

    ebay_api = EbayClient()
    settings = get_settings()
    gcs_client = GCSClient() if apply else None
    service = ListingService(ebay_api, gcs_client)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(settings.paths.exports_dir) / "refresh_snapshots" / stamp

    if plan_path is not None:
        plan = load_price_plan(plan_path, group=group)
        df = select_from_plan(ebay_api, plan, include_watched=include_watched)
        actionable = int(df["skip_reason"].isna().sum())
        logger.info(
            "Plan: %d row(s); %d to reprice, %d skipped", len(df), actionable, len(df) - actionable
        )
    else:
        df = select_listings(
            ebay_api,
            skus=skus,
            item_ids=item_ids,
            aged=aged,
            min_age=min_age,
            min_price=min_price,
            min_impressions=min_impressions,
            include_watched=include_watched,
            limit=limit,
        )
        logger.info("Found %d listing(s) to refresh", len(df))

    report = []
    done = 0
    for index, row in df.iterrows():
        entry = {
            "sku": row.get("sku"),
            "old_item_id": str(row["item_id"]),
            "title": row.get("title"),
        }
        if plan_path is not None:
            entry["old_price"] = _none_if_nan(row.get("price"))
            entry["new_price"] = _none_if_nan(row.get("new_price"))
            if _none_if_nan(row.get("skip_reason")):
                entry["status"] = "skipped"
                entry["reason"] = row["skip_reason"]
                logger.info(
                    "Skipping %s: %s",
                    _none_if_nan(row.get("title")) or row["item_id"],
                    row["skip_reason"],
                )
                report.append(entry)
                continue
            if limit is not None and done >= limit:
                entry["status"] = "deferred"
                entry["reason"] = f"over --limit {limit}; re-run the plan to continue"
                report.append(entry)
                continue
            done += 1
            logger.info("[%d/%d] %s", index + 1, len(df), row["title"])
            try:
                _apply_planned_row(
                    row,
                    entry,
                    ebay_api=ebay_api,
                    gcs_client=gcs_client,
                    settings=settings,
                    service=service,
                    run_dir=run_dir,
                    apply=apply,
                    slots=slots,
                )
            except Exception as e:
                entry["status"] = "failed"
                entry["error"] = str(e)
                logger.warning("Failed: %s, error: %s", row["title"], e)
                if entry.get("snapshot") and apply:
                    logger.warning(
                        "If the old listing is gone, rebuild it with: "
                        "shoebox refresh-listings --restore %s",
                        entry["snapshot"],
                    )
            report.append(entry)
            continue

        logger.info("[%d/%d] %s", index + 1, len(df), row["title"])
        try:
            snapshot = build_snapshot(row, ebay_api, gcs_client, settings, rehost=apply)
            snap_path = write_snapshot(snapshot, run_dir)
            entry["snapshot"] = str(snap_path)
            if not apply:
                logger.info("[preview] Would delete + recreate sku=%s (%s)", row["sku"], snap_path)
                entry["status"] = "preview"
            else:
                entry["new_item_id"] = refresh_one(snapshot, service)
                entry["status"] = "refreshed"
                logger.info(
                    "Refreshed sku=%s: %s -> %s",
                    row["sku"],
                    entry["old_item_id"],
                    entry["new_item_id"],
                )
        except Exception as e:
            entry["status"] = "failed"
            entry["error"] = str(e)
            logger.warning("Failed: %s, error: %s", row["title"], e)
            if entry.get("snapshot") and apply:
                logger.warning(
                    "If the old listing is gone, rebuild it with: "
                    "shoebox refresh-listings --restore %s",
                    entry["snapshot"],
                )
        report.append(entry)

    report_df = pd.DataFrame(report)
    if not report_df.empty:
        run_dir.mkdir(parents=True, exist_ok=True)
        report_df.to_csv(run_dir / "report.csv", index=False)
        logger.info("Report: %s", run_dir / "report.csv")
        counts = report_df["status"].value_counts().to_dict()
        logger.info("Statuses: %s", counts)
        if "scheduled_start_utc" in report_df.columns:
            starts = pd.to_datetime(report_df["scheduled_start_utc"].dropna(), utc=True)
            if not starts.empty:
                zone = ZoneInfo(schedule_tz)
                report_df["scheduled_start_local"] = (
                    pd.to_datetime(report_df["scheduled_start_utc"], utc=True)
                    .dt.tz_convert(zone)
                    .dt.strftime("%Y-%m-%d %H:%M %Z")
                )
                report_df.to_csv(run_dir / "report.csv", index=False)
                logger.info(
                    "Scheduled %d listing(s) from %s to %s",
                    len(starts),
                    starts.min().tz_convert(zone).strftime("%a %b %d %H:%M %Z"),
                    starts.max().tz_convert(zone).strftime("%a %b %d %H:%M %Z"),
                )
        failed = counts.get("failed", 0)
        if failed:
            logger.warning("%d listing(s) failed to refresh", failed)
    return report_df

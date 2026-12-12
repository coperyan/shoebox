"""Listing workflows that span more than one eBay API.

Each method here is a multi-step recipe: an inventory upsert followed by an
offer, a publish, and a promotion; a relist that tears down and rebuilds; a
refresh that deletes the inventory item and recreates it from scratch; a
retitle that picks the Inventory or Trading route by what identifies the
listing. None of it is a wrapper around a single eBay call -- that is the
sub-clients' job -- and none of it belongs to any one sub-client.

This is also the layer allowed to know how request bodies are built
(``transforms.listing_builder``); the clients under ``clients/ebay`` never do.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from shoebox.clients.ebay.client import EbayClient
from shoebox.clients.ebay.errors import EbayClientError
from shoebox.clients.ebay.inventory import listing_id_of, offer_id_of
from shoebox.clients.gcs import GCSClient
from shoebox.services.listing_pictures import rehost_live_pictures
from shoebox.settings import get_settings
from shoebox.transforms.listing_builder import (
    offer_body_with_store_categories,
    round_trip_inventory_item_body,
)

logger = logging.getLogger(__name__)


class ListingService:
    """Create, relist, retitle, and recategorize listings through ``EbayClient``."""

    def __init__(self, ebay: EbayClient, gcs: GCSClient | None = None):
        self.ebay = ebay
        self._gcs = gcs

    @property
    def gcs(self) -> GCSClient:
        # Built on first use: only an inventory retitle needs it.
        if self._gcs is None:
            self._gcs = GCSClient()
        return self._gcs

    def create_listing(
        self,
        *,
        sku: str,
        inventory_item: dict[str, Any],
        offer: dict[str, Any],
        publish: bool = True,
        existing_offer_action: str = "delete",
        promote_listing: bool = True,
        campaign_id: str | None = None,
        promote_rate: int = 10,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}

        out["inventory_item"] = self.ebay.inventory.upsert_inventory_item(sku, inventory_item)

        existing = self.ebay.inventory.find_offer(sku)
        if existing is None:
            logger.info("No existing offer found for sku=%s", sku)
            out["offer"] = self.ebay.inventory.create_offer(offer)
            logger.info("Created offer for sku=%s offer_id=%s", sku, offer_id_of(out["offer"]))
        elif existing_offer_action == "delete":
            self.ebay.inventory.delete_offer(existing.offer_id)
            logger.info("Deleted existing offer ID: %s", existing.offer_id)
            out["offer"] = self.ebay.inventory.create_offer(offer)
            logger.info("Created offer for sku=%s offer_id=%s", sku, offer_id_of(out["offer"]))
        elif existing_offer_action == "update":
            self.ebay.inventory.update_offer(existing.offer_id, offer)
            out["offer"] = {"offer_id": existing.offer_id}
            logger.info("Updated offer for sku=%s offer_id=%s", sku, existing.offer_id)
        else:
            raise EbayClientError(
                "Listing exists & existing_offer_action is not update or delete. "
                f"sku={sku} offer_id={existing.offer_id}"
            )

        if publish:
            offer_id = offer_id_of(out["offer"])
            if not offer_id:
                raise EbayClientError(
                    f"Offer create/update response did not contain offer_id: {out['offer']}"
                )

            out["publish"] = self.ebay.inventory.publish_offer(offer_id)
            logger.info(
                "Published offer sku=%s offer_id=%s listing_id=%s",
                sku,
                offer_id,
                listing_id_of(out["publish"]),
            )

            if promote_listing:
                self.ebay.marketing.promote_by_inventory_reference(
                    sku=sku, rate=promote_rate, campaign_id=campaign_id
                )

        return out

    def relist_listing(
        self,
        *,
        sku: str,
        inventory_item_body: dict[str, Any],
        offer_body: dict[str, Any],
        existing_offer_id: str,
        existing_ad_id: str | None = None,
        campaign_id: str | None = None,
        promote_listing: bool = False,
        promote_rate: float = 7,
    ) -> dict[str, Any]:
        """
        Relist flow: replace inventory item, replace offer, publish.
        Optionally deletes an existing promoted ad then recreates it after publish.
        """
        out: dict[str, Any] = {}

        if existing_ad_id and campaign_id:
            try:
                self.ebay.marketing.delete_ad(campaign_id=campaign_id, ad_id=existing_ad_id)
                logger.info("Deleted ad ad_id=%s for sku=%s", existing_ad_id, sku)
            except Exception as e:
                logger.warning("Failed to delete ad ad_id=%s: %s", existing_ad_id, e)

        out["inventory_item"] = self.ebay.inventory.upsert_inventory_item(sku, inventory_item_body)

        self.ebay.inventory.withdraw_offer(existing_offer_id)
        self.ebay.inventory.delete_offer(existing_offer_id)
        logger.info("Withdrew and deleted offer offer_id=%s for sku=%s", existing_offer_id, sku)

        out["offer"] = self.ebay.inventory.create_offer(offer_body)
        new_offer_id = offer_id_of(out["offer"])
        logger.info("Created offer offer_id=%s for sku=%s", new_offer_id, sku)

        out["publish"] = self.ebay.inventory.publish_offer(new_offer_id)
        logger.info("Published sku=%s listing_id=%s", sku, listing_id_of(out["publish"]))

        if promote_listing and campaign_id:
            try:
                self.ebay.marketing.create_ads_by_inventory_reference(
                    sku=sku, rate=promote_rate, campaign_id=campaign_id
                )
                logger.info("Promoted sku=%s campaign_id=%s", sku, campaign_id)
            except Exception as e:
                logger.warning("Failed to promote sku=%s: %s", sku, e)

        return out

    def refresh_listing(
        self,
        *,
        sku: str,
        inventory_item_body: dict[str, Any],
        offer_body: dict[str, Any],
        existing_ad_id: str | None = None,
        campaign_id: str | None = None,
        promote_rate: float = 7,
        settle_seconds: float = 5,
    ) -> dict[str, Any]:
        """
        Fresh-listing flow: delete the inventory item, then build it again.

        Where :meth:`relist_listing` keeps the inventory item and swaps only
        the offer, this goes through deleteInventoryItem -- which ends the live
        listing and deletes every offer on the SKU -- and then recreates the
        item and a brand-new offer from the bodies passed in, so the published
        listing shares nothing with the old one but the SKU.

        Build both bodies (and re-host the pictures) *before* calling this:
        once the delete goes through, eBay no longer has them. The recreate
        half is :meth:`recreate_listing`, safe to re-run on its own if it fails.
        """
        if existing_ad_id and campaign_id:
            try:
                self.ebay.marketing.delete_ad(campaign_id=campaign_id, ad_id=existing_ad_id)
                logger.info("Deleted ad ad_id=%s for sku=%s", existing_ad_id, sku)
            except Exception as e:
                logger.warning("Failed to delete ad ad_id=%s: %s", existing_ad_id, e)

        self.ebay.inventory.delete_inventory_item(sku)
        logger.info("Deleted inventory item sku=%s (old listing ended, offers deleted)", sku)
        if settle_seconds:
            # Give eBay a moment to finish ending the old listing before the
            # same SKU is created again.
            time.sleep(settle_seconds)

        return self.recreate_listing(
            sku=sku,
            inventory_item_body=inventory_item_body,
            offer_body=offer_body,
            campaign_id=campaign_id,
            promote_rate=promote_rate,
        )

    def recreate_listing(
        self,
        *,
        sku: str,
        inventory_item_body: dict[str, Any],
        offer_body: dict[str, Any],
        campaign_id: str | None = None,
        promote_rate: float = 7,
    ) -> dict[str, Any]:
        """
        Second half of :meth:`refresh_listing`: upsert the item, create (or
        reuse an unpublished) offer, publish, promote when ``campaign_id`` is set.

        Idempotent, so it doubles as the recovery step when a refresh fails
        after its delete: an offer a previous attempt already created is
        updated rather than duplicated, and one already published is left alone.
        """
        out: dict[str, Any] = {}

        out["inventory_item"] = self.ebay.inventory.upsert_inventory_item(sku, inventory_item_body)
        logger.info("Recreated inventory item sku=%s", sku)

        existing = self.ebay.inventory.find_offer(sku)
        if existing is not None and existing.status == "PUBLISHED":
            logger.info(
                "sku=%s already has a published offer listing_id=%s; nothing to recreate",
                sku,
                existing.listing_id,
            )
            out["offer"] = {"offer_id": existing.offer_id}
            out["publish"] = {"listing_id": existing.listing_id}
            return out
        if existing is None:
            out["offer"] = self.ebay.inventory.create_offer(offer_body)
            offer_id = offer_id_of(out["offer"])
            logger.info("Created offer offer_id=%s for sku=%s", offer_id, sku)
        else:
            offer_id = existing.offer_id
            self.ebay.inventory.update_offer(offer_id, offer_body)
            out["offer"] = {"offer_id": offer_id}
            logger.info("Reused unpublished offer offer_id=%s for sku=%s", offer_id, sku)
        if not offer_id:
            raise EbayClientError(f"createOffer response did not contain offer_id: {out['offer']}")

        out["publish"] = self.ebay.inventory.publish_offer(offer_id)
        logger.info("Published sku=%s listing_id=%s", sku, listing_id_of(out["publish"]))

        if campaign_id:
            try:
                self.ebay.marketing.create_ads_by_inventory_reference(
                    sku=sku, rate=promote_rate, campaign_id=campaign_id
                )
                logger.info("Promoted sku=%s campaign_id=%s", sku, campaign_id)
            except Exception as e:
                logger.warning("Failed to promote sku=%s: %s", sku, e)

        return out

    def update_title(
        self,
        *,
        new_title: str,
        sku: str | None = None,
        item_id: str | None = None,
    ) -> dict[str, Any]:
        """Change the title of a published single-card listing.

        Two routes, because a store accumulates listings from both APIs:

        - **With a SKU** (created through the Sell Inventory API) the title
          lives on the inventory item, so this is a createOrReplaceInventoryItem
          round-trip: fetch the item, swap ``product.title``, put it back with
          the live listing's pictures (which needs ``item_id``).
        - **Without one** -- listed via the Trading API or eBay's own form --
          the inventory API can't see the listing at all, so it goes through
          Trading `ReviseFixedPriceItem` by item ID.

        Either way the listing keeps its ID, watchers, and search standing.
        When the inventory route fails on a listing that also has an item ID,
        Trading is tried as a fallback; the returned ``method`` says which one
        actually did the work.
        """
        if not sku and not item_id:
            raise ValueError("update_title needs a sku or an item_id")

        if not sku:
            self.ebay.trading.revise_listing_title(item_id, new_title)
            logger.info("Retitled item_id=%s via Trading: %r", item_id, new_title)
            return {"item_id": item_id, "title": new_title, "method": "trading", "skipped": False}

        try:
            item = self.ebay.inventory.get_inventory_item(sku)
            current = item.product.title if item.product else None
            if current == new_title:
                logger.info("Title already current for sku=%s; skipping", sku)
                return {"sku": sku, "title": new_title, "method": "inventory", "skipped": True}

            if not item_id:
                raise ValueError(
                    f"sku={sku}: an inventory retitle needs the item_id to keep its pictures"
                )
            # The item is replaced whole, so its pictures must be sent too --
            # from the live listing, not item.product.image_urls, which often
            # lists only the front (see services/listing_pictures.py).
            image_urls = rehost_live_pictures(
                self.ebay, item_id=item_id, sku=sku, gcs=self.gcs, settings=get_settings()
            )
            body = round_trip_inventory_item_body(item, title=new_title, image_urls=image_urls)
            self.ebay.inventory.upsert_inventory_item(sku, body)
        except Exception as inventory_error:
            if not item_id:
                raise
            logger.warning(
                "Inventory retitle failed for sku=%s (%s); trying Trading API",
                sku,
                inventory_error,
            )
            self.ebay.trading.revise_listing_title(item_id, new_title)
            logger.info("Retitled item_id=%s via Trading fallback: %r", item_id, new_title)
            return {
                "sku": sku,
                "item_id": item_id,
                "title": new_title,
                "method": "trading_fallback",
                "skipped": False,
            }

        logger.info("Retitled sku=%s: %r -> %r", sku, current, new_title)
        return {
            "sku": sku,
            "item_id": item_id,
            "title": new_title,
            "previous_title": current,
            "method": "inventory",
            "skipped": False,
        }

    def update_store_categories(
        self,
        *,
        categories: list[str],
        category_ids: list[str] | None = None,
        sku: str | None = None,
        item_id: str | None = None,
        live_price: float | None = None,
    ) -> dict[str, Any]:
        """Move a published listing into the given store categories.

        Two routes, mirroring :meth:`update_title`:

        - **With a SKU** the categories live on the offer, so this is a
          getOffers/updateOffer round-trip addressing them by name path.
        - **Without one** it goes through Trading `ReviseFixedPriceItem`, which
          addresses them by numeric ID -- hence ``category_ids``, which the
          caller resolves from the store tree.

        ``categories`` is the full replacement list eBay will store, capped at
        two. A listing already in exactly these categories is skipped.

        ``live_price`` is the listing's current price as eBay shows it
        (GetMyeBaySelling / GetItem). The inventory route is a full PUT of the
        offer, and the offer's own price goes stale the moment the listing is
        repriced outside the Inventory API, so the PUT carries the live price
        instead. Required on the inventory route; the Trading route never
        touches price.
        """
        if not sku and not item_id:
            raise ValueError("update_store_categories needs a sku or an item_id")
        if not categories:
            raise ValueError("categories must not be empty")

        if not sku:
            if not category_ids:
                raise ValueError(f"item_id={item_id} has no SKU, so Trading needs category_ids")
            self.ebay.trading.revise_store_category(
                item_id, category_ids[0], category_ids[1] if len(category_ids) > 1 else None
            )
            logger.info("Recategorized item_id=%s via Trading: %s", item_id, categories)
            return {
                "item_id": item_id,
                "categories": categories,
                "method": "trading",
                "skipped": False,
            }

        offer = self.ebay.inventory.find_offer(sku)
        if offer is None:
            raise EbayClientError(f"No offer found for SKU {sku}")

        current = list(offer.store_category_names)
        if current == list(categories):
            logger.info("Store categories already current for sku=%s; skipping", sku)
            return {
                "sku": sku,
                "categories": categories,
                "method": "inventory",
                "skipped": True,
            }

        if live_price is None:
            raise ValueError(
                f"sku={sku}: live_price is required on the inventory route; the offer's own "
                "price may be stale and a PUT without it reverts the listing"
            )
        body = offer_body_with_store_categories(offer.raw, categories, live_price=live_price)
        self.ebay.inventory.update_offer(offer.offer_id, body)
        logger.info("Recategorized sku=%s: %s -> %s", sku, current, categories)
        return {
            "sku": sku,
            "item_id": item_id,
            "categories": categories,
            "previous_categories": current,
            "method": "inventory",
            "skipped": False,
        }

    def create_variation_listing(
        self,
        *,
        group_key: str,
        sku_item_map: dict[str, Any],
        sku_offer_map: dict[str, Any],
        item_group: dict[str, Any],
        publish: bool = True,
        existing_offer_action: str = "delete",
        promote_listing: bool = True,
        campaign_id: str | None = None,
        promote_rate: int = 20,
        volume_discount_tiers: list[dict[int, int]] | None = None,
    ) -> dict[str, Any]:
        """
        Full flow for a multi-variation listing:
          1. Upsert one inventory item per SKU.
          2. Upsert the inventory item group.
          3. Create/replace one offer per SKU (each with its own price).
          4. Publish via publishByInventoryItemGroup and optionally promote.

        Individual offers per SKU are used instead of a single group offer so
        that per-variation pricing is supported and the inventoryItemGroupKey
        field (which some library versions reject) is avoided in createOffer.
        """
        campaign_id = campaign_id or self.ebay.settings.ebay.campaign_id

        out: dict[str, Any] = {}
        total_items = len(sku_item_map)
        total_offers = len(sku_offer_map)

        # Step 1 — individual inventory items (one per variation)
        logger.info("[%s] Step 1/4: Upserting %d inventory items...", group_key, total_items)
        out["inventory_items"] = {}
        for idx, (sku, payload) in enumerate(sku_item_map.items(), 1):
            out["inventory_items"][sku] = self.ebay.inventory.upsert_inventory_item(sku, payload)
            logger.info(
                "[%s] Step 1/4: [%d/%d] Upserted inventory item sku=%s",
                group_key,
                idx,
                total_items,
                sku,
            )
        logger.info("[%s] Step 1/4 done — %d inventory items upserted", group_key, total_items)

        # Step 2 — inventory item group
        logger.info("[%s] Step 2/4: Upserting item group...", group_key)
        out["item_group"] = self.ebay.inventory.upsert_inventory_item_group(group_key, item_group)
        logger.info("[%s] Step 2/4 done — item group upserted", group_key)

        # Step 3 — one offer per SKU (using sku field, not inventoryItemGroupKey)
        logger.info("[%s] Step 3/4: Creating %d offers...", group_key, total_offers)
        out["offers"] = {}
        for idx, (sku, offer_payload) in enumerate(sku_offer_map.items(), 1):
            existing = self.ebay.inventory.find_offer(sku)

            if existing is None:
                resp = self.ebay.inventory.create_offer(offer_payload)
                out["offers"][sku] = resp
                logger.info(
                    "[%s] Step 3/4: [%d/%d] Created offer sku=%s offer_id=%s",
                    group_key,
                    idx,
                    total_offers,
                    sku,
                    offer_id_of(resp),
                )
            elif existing_offer_action == "delete":
                self.ebay.inventory.delete_offer(existing.offer_id)
                resp = self.ebay.inventory.create_offer(offer_payload)
                out["offers"][sku] = resp
                logger.info(
                    "[%s] Step 3/4: [%d/%d] Replaced offer sku=%s offer_id=%s",
                    group_key,
                    idx,
                    total_offers,
                    sku,
                    offer_id_of(resp),
                )
            elif existing_offer_action == "update":
                self.ebay.inventory.update_offer(existing.offer_id, offer_payload)
                out["offers"][sku] = {"offer_id": existing.offer_id}
                logger.info(
                    "[%s] Step 3/4: [%d/%d] Updated offer sku=%s offer_id=%s",
                    group_key,
                    idx,
                    total_offers,
                    sku,
                    existing.offer_id,
                )
            else:
                raise EbayClientError(
                    f"Offer exists for sku={sku} and existing_offer_action is not update or delete."
                )
        logger.info("[%s] Step 3/4 done — %d offers created", group_key, total_offers)

        # Step 4 — publish the entire group as one variation listing
        if publish:
            logger.info("[%s] Step 4/4: Publishing variation listing...", group_key)
            out["publish"] = self.ebay.inventory.publish_offer_by_group(group_key)

            listing_id = listing_id_of(out["publish"])
            logger.info("[%s] Step 4/4 done — listing_id=%s", group_key, listing_id)

            if promote_listing and listing_id:
                logger.info("[%s] Promoting listing listing_id=%s...", group_key, listing_id)
                self.ebay.marketing.promote_by_listing_id(
                    listing_id=listing_id,
                    rate=promote_rate,
                    campaign_id=campaign_id,
                )

            if volume_discount_tiers and listing_id:
                logger.info(
                    "[%s] Creating volume discount promotion listing_id=%s tiers=%s...",
                    group_key,
                    listing_id,
                    volume_discount_tiers,
                )
                try:
                    self.ebay.marketing.create_volume_discount_promotion(
                        listing_id=str(listing_id),
                        name=item_group.get("title", group_key),
                        discount_tiers=volume_discount_tiers,
                    )
                except Exception:
                    logger.warning(
                        "Failed to create volume discount promotion for group=%s",
                        group_key,
                        exc_info=True,
                    )
            elif not listing_id:
                logger.warning(
                    "[%s] Skipping volume discount — listing_id not available", group_key
                )
            elif not volume_discount_tiers:
                logger.info("[%s] No volume_discount_tiers set, skipping promotion", group_key)

        return out

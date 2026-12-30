# eBay API migration notes

Status as of 2026-12-02. Nothing here is implemented. This file is a reminder
that the Trading API client has to move to eBay's newer APIs, plus what was
learned while assessing it.

## Summary

- Around 2026-10-26 eBay declared its "Modernized REST and GraphQL APIs"
  generally available and is retiring the Trading API call by call.
- Most of shoebox is already on the modern side. The exposure is
  `shoebox/clients/ebay/trading.py` and everything that calls it.
- No shutdown date was found for the Trading calls shoebox uses. One
  unverified report says all legacy SOAP/XML APIs end on 2027-06-30.
- Two questions have to be answered before the migration can be designed. See
  [Open questions](#open-questions).

## How this was researched

`developer.ebay.com` returns HTTP 403 to automated fetches, so none of the
official pages were read directly. The notes rest on:

- eBay's own migration repo, `eBay/public-api-migration-skills` (v1.0.2, dated
  2026-07-03). It has the call-by-call mapping tables but no shutdown dates,
  and it predates the general-availability announcement.
- Search-engine snippets of the official Deprecation Status page, the Modern
  APIs Migration Guide and the release notes.
- Three third-party GitHub threads from developers doing the same migration.

Treat every date below as unconfirmed until it has been checked in a browser.

## Already on modern APIs

No action needed for these clients in `shoebox/clients/ebay/`:

- `inventory.py` (Sell Inventory)
- `fulfillment.py` (Sell Fulfillment `getOrders`)
- `marketing.py` (Sell Marketing). Version 1.23.0 removed `setupQuickCampaign`
  and `launchCampaign`; shoebox calls neither.
- `analytics.py`, `negotiation.py`, `stores.py`, `browse.py`

## Trading calls to migrate

| Trading call | Client method | Callers | eBay's replacement |
| --- | --- | --- | --- |
| `GetMyeBaySelling` | `get_active_listings`, `get_scheduled_listings`, `get_out_of_stock_listings`, `get_my_ebay_selling_items` | `sync_active_listings`, `sync_active_listing_details`, `assign_store_categories`, `relist_listings`, `end_oos_listings`, `scripts/price_scheduled_listings.py`, `scripts/recategorize_active_listings.py`, `scripts/reorganize_ad_campaigns.py` | GraphQL `sellerListingSearch` (active, ended and scheduled branches) |
| `GetItem`, own listings | `get_item_details`, `get_item_details_bulk` | `sync_active_listing_details`, `relist_listings`, `send_offers`, `services/listing_pictures.py`, `scripts/price_scheduled_listings.py` | GraphQL `sellerListings`, one listing per call |
| `GetItem`, watched items | `get_item_details_bulk` | `sync_watch_list`, `scripts/export_watch_list.py` | Browse `getItemByLegacyId`; `BrowseClient.get_item_by_legacy_id` already exists |
| `ReviseFixedPriceItem` | `revise_listing_title`, `revise_store_category` | `services/listings.py`, for listings with no SKU and as a fallback | GraphQL `updateListing` |
| `EndItem` | `end_listing`, `end_listings` | `end_oos_listings` | GraphQL `endListing`, or Inventory `withdrawOffer` for SKU listings |
| `GetMyeBayBuying` | `get_watch_list` | `sync_watch_list`, `scripts/export_watch_list.py` | GraphQL Watchlist API `userWatchList` |

`add_sku_to_listing` (also `ReviseFixedPriceItem`) is defined but has no
callers.

## Why this is more than a swap

**Inventory listings may be excluded.** eBay's migration guide says the GraphQL
Listing API "can be used only for listings that were created through the
Trading API", and that listings created through the Inventory API "must
continue to use the Inventory API for all operations". Most shoebox listings
are Inventory API listings. If that rule covers reads as well as writes, there
is no clean replacement for the `GetMyeBaySelling` read.

**Shoebox reads live state from Trading on purpose.** The Inventory API is not
a safe substitute for those reads today:

- An offer's price goes stale once a listing is repriced outside the Inventory
  API, so every `updateOffer` carries the live price from `GetMyeBaySelling`.
- `getInventoryItem` often returns only the front picture, so
  `services/listing_pictures.py` takes pictures from `GetItem`.

**Watch list access is unproven.** The REST token carries sell scopes only. One
developer got `FORBIDDEN` from `userWatchList` on production on 2026-10-29 with
the required scope still unidentified.

**GraphQL needs new plumbing.**

- `ebay_rest` has no GraphQL support. A small client is needed for
  `https://graphqlapi.ebay.com/graphql` (POST, OAuth user token).
- Scopes `sell.listing` and `sell.listing.read` are not in
  `configs/ebay_rest.example.json`. They have to be granted to the keyset and
  the token re-consented.
- `sellerListings` and `endListing` take one listing per call. A search snippet
  of the call-limits page lists `sellerListings` and `sellerListingSearch` at
  5,000 calls a day each, which matters for `sync_active_listing_details`.
- `updateListing` replaces arrays whole (`imageUrls`, `product.aspects`), and
  `endListing` requires an end reason.

**The Auth'n'Auth token is also on the way out.** The Trading client
authenticates with the token in `configs/ebay_legacy.json`. eBay's migration
repo marks `FetchToken` and `GetSessionID`, the calls that mint those tokens,
as "to be decommissioned". Trading calls accept an OAuth token in the
`X-EBAY-API-IAF-TOKEN` header, which is a possible interim step.

## Dates

- **`GetOrders`:** deprecated 2026-11-06, decommissioned 2027-06-30. Not called
  on `main`. Any purchase-history sync built on `GetOrders` with
  `OrderRole=Buyer` inherits that date, and eBay lists the `GetMyeBayBuying`
  WonList as having no replacement.
- **`GeteBayDetails`:** decommissioned 2027-03-15. Not used.
- **Already gone in 2026, not used:** `GetCategories` (2026-04-15),
  `GetCategoryFeatures` (2026-06-04), `UploadSiteHostedPictures` (2026-09-30),
  `GetAdFormatLeads`.
- **The calls shoebox uses:** no date found for `GetItem`, `GetMyeBaySelling`,
  `GetMyeBayBuying`, `ReviseFixedPriceItem` or `EndItem`.
- **Conflicting report:** one GitHub issue cites an eBay email of 2026-11-30
  saying all legacy SOAP/XML APIs are decommissioned on 2027-06-30 with no
  extensions. Another developer read the Deprecation Status table the same day
  and found no date for the listing calls.

## Open questions

1. Is there a blanket Trading API shutdown date? Check the 2026-11-30 email
   from the eBay Developers Program and the Deprecation Status page.
2. Do `sellerListingSearch` and `sellerListings` return Inventory API listings,
   with live price, watcher count, quantity sold and pictures?
3. Which scope or entitlement does `userWatchList` need?
4. What replaces buyer-side order history once `GetOrders` is gone?

## Suggested order of work

- [ ] Confirm the dates in a browser (question 1). This decides whether the
      work is a watch item or has a deadline.
- [ ] Add `sell.listing.read` and run a read-only probe of `sellerListingSearch`
      and `sellerListings` against one SKU listing and one no-SKU listing
      (question 2). The result decides the whole design.
- [ ] Move watched-item detail lookups from Trading `GetItem` to Browse. This is
      the one slice with a known-good target and no entitlement risk.
- [ ] Probe `userWatchList` once the scope is known (question 3).
- [ ] Design the rest: a GraphQL client, the listing reads, then
      `updateListing` and `endListing` for no-SKU listings.
- [ ] Remove `trading.py`, `configs/ebay_legacy.example.json` and the
      `trading_token_path` setting once nothing calls them.

## Sources

Official:

- [eBay/public-api-migration-skills](https://github.com/eBay/public-api-migration-skills)
- [Modern APIs Migration Guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide)
- [API Deprecation Status](https://developer.ebay.com/develop/api-deprecation-status)
- [Listing API](https://developer.ebay.com/develop/api/sell/listing)
- [Sell release notes](https://developer.ebay.com/develop/api/sell/release_notes)
- [Buy release notes](https://developer.ebay.com/develop/api/buy/release_notes)
- [Trading API release notes](https://developer.ebay.com/devzone/xml/docs/releasenotes.html)
- [Traditional Buy User Account APIs](https://developer.ebay.com/develop/api/buy/traditional_buy_user_account_apis)
- [eBay/npm-public-api-mcp](https://github.com/eBay/npm-public-api-mcp), a
  read-only MCP server (REST GET and GraphQL queries on production) that could
  run the probes

Third-party:

- [eratosthene/fbc2 issue 287](https://github.com/eratosthene/fbc2/issues/287),
  a Trading-to-GraphQL migration plan that read the Deprecation Status page on
  2026-11-30
- [blaisepalombo/bagspec-worker issue 87](https://github.com/blaisepalombo/bagspec-worker/issues/87),
  the source of the blanket 2027-06-30 claim
- [andrewtryder/ha-ebay pull 95](https://github.com/andrewtryder/ha-ebay/pull/95),
  the `userWatchList` probe

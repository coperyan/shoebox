import json
import logging
import os
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import Any

import requests
import xmltodict
from requests.adapters import HTTPAdapter

from .errors import TRADING_QUOTA_ERROR_CODE, TradingQuotaExceeded

logger = logging.getLogger(__name__)

# Default namespace used by eBay Trading API responses/requests
EBAY_NS = "urn:ebay:apis:eBLBaseComponents"

# GetMyeBaySelling containers this client knows how to page. The name is
# interpolated into the request XML, so it is checked against this list.
MY_EBAY_SELLING_LISTS = ("ActiveList", "ScheduledList", "SoldList", "UnsoldList")

# GetOrders only reaches back 90 days: a CreateTimeFrom any older fails the
# whole call with error 21920384 ("Orders older than 90 days cannot be
# retrieved"). Purchase history beyond that exists only where it was saved.
BUYER_ORDER_MAX_DAYS = 90
# Kept off the 90-day edge so clock skew and request latency can't push the
# window start past eBay's limit.
_BUYER_ORDER_WINDOW_MARGIN = timedelta(minutes=15)
# eBay's ceiling for GetOrders EntriesPerPage.
_GET_ORDERS_MAX_PAGE_SIZE = 100


def _xml_escape(value: str) -> str:
    """
    Minimal XML escaping for values embedded into request XML bodies.
    """
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _xml_to_dict(xml_text: str) -> dict[str, Any]:
    """
    Parse eBay Trading API XML -> dict.

    Trading responses typically use a *default namespace*:
      <GetItemResponse xmlns="urn:ebay:apis:eBLBaseComponents"> ...

    We strip that namespace so keys are clean (e.g. "GetItemResponse", "Item", "Ack")
    instead of including namespace prefixes.
    """
    return xmltodict.parse(
        xml_text,
        process_namespaces=True,
        namespaces={EBAY_NS: None},
    )


def ensure_list(x: Any) -> list[Any]:
    """Normalize a value that may be list/dict/str/None into a list."""
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


PathElem = str | tuple[str, Any]


def dig(d: Any, path: Iterable[PathElem], default: Any = None) -> Any:
    """
    Safe dict traversal helper.

    - If element is a string: move into d[element]
    - If element is (key, default): move into d.get(key, default)

    Returns `default` if traversal fails.
    """
    cur: Any = d
    for p in path:
        if not isinstance(cur, dict):
            return default
        if isinstance(p, tuple):
            k, df = p
            cur = cur.get(k, df)
        else:
            cur = cur.get(p)
        if cur is None:
            return default
    return cur


def _money_to_parts(m: Any) -> tuple[str | None, str | None]:
    """
    Convert an xmltodict money node to (amount, currency).

    e.g. {"@currencyID": "USD", "#text": "12.34"} -> ("12.34", "USD")
    """
    if isinstance(m, dict):
        return m.get("#text"), m.get("@currencyID")
    if isinstance(m, str):
        return m, None
    return None, None


class TradingClient:
    """
    Lightweight eBay Trading API (XML) client.

    Covers the seller workflows that have no Sell REST equivalent: listing
    sweeps with item specifics (GetItem), active/scheduled lists
    (GetMyeBaySelling), the account's buyer-side watch list (GetMyeBayBuying)
    and purchases (GetOrders as buyer), ending listings (EndItem), and
    revising listings that were not created through the Inventory API
    (ReviseFixedPriceItem).

    Authenticates with an Auth'n'Auth user token read from ``token_path``
    (``{"token": "..."}``). Uses xmltodict for response parsing so downstream
    code works with dictionaries, not ElementTree nodes.
    """

    DEFAULT_TOKEN_PATH = "configs/ebay_legacy.json"
    trading_endpoint = "https://api.ebay.com/ws/api.dll"

    # Connections held open for reuse. Sized for the widest concurrent fan-out
    # in the codebase (get_item_details_bulk); a pool smaller than the worker
    # count silently discards connections and gives the handshake back.
    pool_size = 32

    def __init__(self, token_path: str | os.PathLike[str] | None = None) -> None:
        self.token_path = Path(token_path or self.DEFAULT_TOKEN_PATH)
        self.token: str | None = None
        self._authenticate()
        self._session = self._build_session()

    def _build_session(self) -> requests.Session:
        """A session that keeps its TCP/TLS connections open between calls.

        Every Trading call used to be a bare ``requests.post``: a fresh TCP
        connection and TLS handshake each time, which is most of the latency on
        a small XML request. Pooling removes that per-call cost.

        Deliberately no automatic retries -- this session also carries mutating
        calls (ReviseFixedPriceItem, EndItem), and a silent replay of one of
        those is worse than an error the caller can see.
        """
        session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=self.pool_size,
            pool_maxsize=self.pool_size,
            max_retries=0,
        )
        session.mount("https://", adapter)
        return session

    def _authenticate(self) -> None:
        try:
            d = json.loads(self.token_path.read_text())
        except FileNotFoundError:
            raise FileNotFoundError(
                f"Missing Trading API token file: {self.token_path}. Create it from "
                "configs/ebay_legacy.example.json, or point ebay.trading_token_path at it."
            ) from None
        self.token = d.get("token")
        if not self.token:
            raise RuntimeError(f"Missing 'token' in {self.token_path}")

    def _trading_call(
        self,
        *,
        call_name: str,
        body: str,
        site_id: str,
        compatibility_level: str,
        timeout: int = 60,
    ) -> dict[str, Any]:
        """
        Make a Trading API call and return the *payload dict* under <CallNameResponse>.

        Raises RuntimeError on non-success Ack with a structured error payload.
        """
        headers = {
            "X-EBAY-API-CALL-NAME": call_name,
            "X-EBAY-API-SITEID": site_id,
            "X-EBAY-API-COMPATIBILITY-LEVEL": compatibility_level,
            "Content-Type": "text/xml",
        }

        resp = self._session.post(
            self.trading_endpoint,
            data=body.encode("utf-8"),
            headers=headers,
            timeout=timeout,
        )
        resp.raise_for_status()

        doc = _xml_to_dict(resp.text)

        # Responses are usually a single top-level key: e.g. {"GetItemResponse": {...}}
        if not isinstance(doc, dict) or not doc:
            raise RuntimeError("Empty / invalid XML response")

        top_key = next(iter(doc.keys()))
        payload = doc.get(top_key)

        if not isinstance(payload, dict):
            raise RuntimeError({"message": "Unexpected response shape", "top_key": top_key})

        ack = payload.get("Ack", "")
        if ack not in ("Success", "Warning"):
            errs_out: list[dict[str, Any]] = []
            for err in ensure_list(payload.get("Errors")):
                if not isinstance(err, dict):
                    continue
                errs_out.append(
                    {
                        "code": dig(err, ["ErrorCode"], ""),
                        "severity": dig(err, ["SeverityCode"], ""),
                        "message": dig(err, ["LongMessage"], None)
                        or dig(err, ["ShortMessage"], ""),
                    }
                )
            if any(str(e.get("code")) == TRADING_QUOTA_ERROR_CODE for e in errs_out):
                raise TradingQuotaExceeded(
                    f"eBay daily call allowance exhausted for {call_name}; "
                    "it resets at midnight Pacific."
                )
            raise RuntimeError({"ack": ack, "errors": errs_out, "call_name": call_name})

        return payload

    def get_item_details(
        self,
        item_id: str,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        Fetch full listing details + item specifics using Trading API GetItem.
        Requires a Trading API user token (Auth'n'Auth) with access to the seller account.
        """

        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <GetItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ItemID>{item_id}</ItemID>
                <DetailLevel>ReturnAll</DetailLevel>
                <IncludeItemSpecifics>true</IncludeItemSpecifics>
                </GetItemRequest>"""

        payload = self._trading_call(
            call_name="GetItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        item = payload.get("Item")
        if not isinstance(item, dict):
            raise RuntimeError("GetItem response missing Item node")

        price_node = dig(item, ["SellingStatus", "CurrentPrice"], None)
        price, currency = _money_to_parts(price_node)

        # Parse specifics: ItemSpecifics.NameValueList -> dict[str, list[str]]
        specifics: dict[str, list[str]] = {}
        for nvl in ensure_list(dig(item, ["ItemSpecifics", "NameValueList"], None)):
            if not isinstance(nvl, dict):
                continue
            name = (nvl.get("Name") or "").strip()
            values = [
                v.strip() for v in ensure_list(nvl.get("Value")) if isinstance(v, str) and v.strip()
            ]
            if name:
                specifics[name] = values

        out: dict[str, Any] = {
            "item_id": item_id,
            "title": item.get("Title"),
            "sku": item.get("SKU"),
            "listing_status": dig(item, ["SellingStatus", "ListingStatus"]),
            "quantity": item.get("Quantity"),
            "quantity_sold": dig(item, ["SellingStatus", "QuantitySold"]),
            "price": price,
            "currency": currency,
            "category_id": dig(item, ["PrimaryCategory", "CategoryID"]),
            "category_name": dig(item, ["PrimaryCategory", "CategoryName"]),
            "condition_id": item.get("ConditionID"),
            "condition_display_name": item.get("ConditionDisplayName"),
            "start_time": dig(item, ["ListingDetails", "StartTime"]),
            "end_time": dig(item, ["ListingDetails", "EndTime"]),
            "view_item_url": dig(item, ["ListingDetails", "ViewItemURL"]),
            # Store categories come back as numeric IDs; resolve them against
            # StoresClient.get_store_categories. "1" is eBay's "Other".
            "store_category_id": dig(item, ["Storefront", "StoreCategoryID"]),
            "store_category2_id": dig(item, ["Storefront", "StoreCategory2ID"]),
            "item_specifics": specifics,
        }

        # Optional: picture URLs
        pics = [
            p
            for p in ensure_list(dig(item, ["PictureDetails", "PictureURL"], None))
            if isinstance(p, str) and p
        ]
        if pics:
            out["picture_urls"] = pics

        return out

    def get_item_details_bulk(
        self,
        item_ids: list[str],
        *,
        max_workers: int = 8,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """
        Fetch details for many listings at once, concurrently.

        There is no batch equivalent of GetItem for this data: GetSellerList
        pages 200 listings per call but returns no ItemSpecifics at all, and the
        Browse API's bulk `getItems` needs partner-level access. So the only
        lever is overlapping the calls -- they are almost entirely network wait.

        Results come back in the order the item IDs were given. A listing that
        fails is collected rather than raised, so one bad item cannot throw away
        a sweep of hundreds; callers get ``(details, {item_id: error})`` and
        decide what an acceptable failure count is.

        The exception is running out of daily call allowance: every remaining
        call would fail the same way, so the sweep stops there and raises
        :class:`TradingQuotaExceeded` instead of hammering the wall.

        ``max_workers`` is capped at the connection-pool size. eBay's Trading
        limits are a daily allowance rather than a rate, so concurrency buys
        wall-clock but never additional calls -- a wide fan-out is still worth
        keeping modest.
        """
        if not item_ids:
            return [], {}

        workers = max(1, min(max_workers, self.pool_size, len(item_ids)))
        details: dict[str, dict[str, Any]] = {}
        failures: dict[str, str] = {}
        total = len(item_ids)

        def fetch(item_id: str) -> dict[str, Any]:
            return self.get_item_details(
                item_id,
                site_id=site_id,
                compatibility_level=compatibility_level,
            )

        quota_error: TradingQuotaExceeded | None = None
        remaining = iter(item_ids)
        completed = 0

        # Work is fed in a sliding window rather than submitted all at once.
        # Queued-but-unstarted futures are the only ones cancel() can stop, so
        # submitting everything up front would keep firing doomed calls for a
        # long time after the allowance runs out.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {
                pool.submit(fetch, item_id): item_id for item_id in islice(remaining, workers * 2)
            }
            while pending:
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    item_id = pending.pop(future)
                    try:
                        details[item_id] = future.result()
                    except TradingQuotaExceeded as e:
                        quota_error = quota_error or e
                    except Exception as e:
                        logger.warning("GetItem failed for item_id=%s: %s", item_id, e)
                        failures[item_id] = str(e)
                    completed += 1
                    if on_progress:
                        on_progress(completed, total)

                if quota_error:
                    for future in pending:
                        future.cancel()
                    break

                for item_id in islice(remaining, len(finished)):
                    pending[pool.submit(fetch, item_id)] = item_id

        if quota_error:
            raise TradingQuotaExceeded(
                f"{quota_error} Fetched {len(details)} of {total} listing(s) first."
            ) from quota_error

        ordered = [details[item_id] for item_id in item_ids if item_id in details]
        return ordered, failures

    # ------------------------------------------------------------------
    # GetMyeBaySelling
    # ------------------------------------------------------------------

    def get_my_ebay_selling_items(
        self,
        list_name: str,
        *,
        sort: str,
        entries_per_page: int = 200,
        page_number: int = 1,
        max_pages: int | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        Page through one list of GetMyeBaySelling and return its raw ``Item`` nodes.

        ``list_name`` is the container to include (see ``MY_EBAY_SELLING_LISTS``)
        and ``sort`` its sort key. The nodes are xmltodict dicts exactly as eBay
        sent them. The ``get_*_listings`` methods flatten them to a fixed shape;
        callers that need fields outside that shape (ListingType, Variations,
        the natural-search URL) read the nodes directly.

        Stops at an empty page, at eBay's reported page count, or after
        ``max_pages`` pages from ``page_number``.
        """
        if list_name not in MY_EBAY_SELLING_LISTS:
            raise ValueError(
                f"Unknown GetMyeBaySelling list {list_name!r}; expected one of "
                f"{', '.join(MY_EBAY_SELLING_LISTS)}"
            )
        if entries_per_page < 1:
            raise ValueError("entries_per_page must be >= 1")

        items: list[dict[str, Any]] = []
        current_page = page_number

        while True:
            body = f"""<?xml version="1.0" encoding="utf-8"?>
                    <GetMyeBaySellingRequest xmlns="{EBAY_NS}">
                    <RequesterCredentials>
                        <eBayAuthToken>{self.token}</eBayAuthToken>
                    </RequesterCredentials>
                    <ErrorLanguage>en_US</ErrorLanguage>
                    <WarningLevel>High</WarningLevel>
                    <{list_name}>
                        <Include>true</Include>
                        <Pagination>
                        <EntriesPerPage>{entries_per_page}</EntriesPerPage>
                        <PageNumber>{current_page}</PageNumber>
                        </Pagination>
                        <Sort>{_xml_escape(sort)}</Sort>
                    </{list_name}>
                    </GetMyeBaySellingRequest>"""

            payload = self._trading_call(
                call_name="GetMyeBaySelling",
                body=body,
                site_id=site_id,
                compatibility_level=compatibility_level,
            )

            page_items = [
                item
                for item in ensure_list(dig(payload, [list_name, "ItemArray", "Item"], None))
                if isinstance(item, dict)
            ]
            items.extend(page_items)

            total_pages_text = dig(
                payload, [list_name, "PaginationResult", "TotalNumberOfPages"], None
            )
            try:
                total_pages = int(total_pages_text) if total_pages_text else None
            except (TypeError, ValueError):
                total_pages = None

            if not page_items:
                break
            if total_pages is not None and current_page >= total_pages:
                break
            if max_pages is not None and (current_page - page_number + 1) >= max_pages:
                break

            current_page += 1

        return items

    @staticmethod
    def _flatten_selling_item(item: dict[str, Any]) -> dict[str, Any]:
        """The fixed listing shape that ``sync_active_listings`` loads into BigQuery."""
        price, currency = _money_to_parts(dig(item, ["SellingStatus", "CurrentPrice"], None))
        return {
            "item_id": item.get("ItemID"),
            "title": item.get("Title"),
            "sku": item.get("SKU"),
            "listing_status": dig(item, ["SellingStatus", "ListingStatus"]),
            "quantity": item.get("Quantity"),
            "quantity_sold": dig(item, ["SellingStatus", "QuantitySold"]),
            "price": price,
            "currency": currency,
            "start_time": dig(item, ["ListingDetails", "StartTime"]),
            "end_time": dig(item, ["ListingDetails", "EndTime"]),
            "watchers": item.get("WatchCount"),
            "view_item_url": dig(item, ["ListingDetails", "ViewItemURL"]),
        }

    def get_active_listings(
        self,
        *,
        entries_per_page: int = 200,
        page_number: int = 1,
        max_pages: int | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        All active listings for the authenticated seller, flattened.

        GetMyeBaySelling ``ActiveList`` sorted by time left; one dict per
        listing with item_id, title, sku, quantity, price, and so on.
        """
        items = self.get_my_ebay_selling_items(
            "ActiveList",
            sort="TimeLeft",
            entries_per_page=entries_per_page,
            page_number=page_number,
            max_pages=max_pages,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )
        return [self._flatten_selling_item(item) for item in items]

    def get_scheduled_listings(
        self,
        *,
        entries_per_page: int = 200,
        page_number: int = 1,
        max_pages: int | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        All listings scheduled to start later, flattened like ``get_active_listings``.

        GetMyeBaySelling ``ScheduledList`` sorted by start time.
        """
        items = self.get_my_ebay_selling_items(
            "ScheduledList",
            sort="StartTime",
            entries_per_page=entries_per_page,
            page_number=page_number,
            max_pages=max_pages,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )
        return [self._flatten_selling_item(item) for item in items]

    def get_out_of_stock_listings(
        self,
        *,
        entries_per_page: int = 200,
        page_number: int = 1,
        max_pages: int | None = None,
        site_id: str = "0",
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        Active listings where all quantity has sold (remaining = 0).

        These are Out-of-Stock Control listings that stay active but are hidden
        from eBay search. Same shape as ``get_active_listings`` with
        ``quantity`` / ``quantity_sold`` as ints plus ``quantity_remaining``.
        """
        items = self.get_my_ebay_selling_items(
            "ActiveList",
            sort="TimeLeft",
            entries_per_page=entries_per_page,
            page_number=page_number,
            max_pages=max_pages,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        results: list[dict[str, Any]] = []
        for item in items:
            try:
                quantity = int(item.get("Quantity") or 0)
                quantity_sold = int(dig(item, ["SellingStatus", "QuantitySold"], 0) or 0)
            except (TypeError, ValueError):
                continue
            if quantity - quantity_sold != 0:
                continue

            flat = self._flatten_selling_item(item)
            flat["quantity"] = quantity
            flat["quantity_sold"] = quantity_sold
            flat["quantity_remaining"] = 0
            results.append(flat)
        return results

    # ------------------------------------------------------------------
    # GetMyeBayBuying
    # ------------------------------------------------------------------

    def get_watch_list_items(
        self,
        *,
        sort: str = "EndTime",
        entries_per_page: int = 200,
        page_number: int = 1,
        max_pages: int | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        Page through the authenticated user's watch list and return its raw ``Item`` nodes.

        GetMyeBayBuying ``WatchList``: the listings this account is watching as
        a *buyer*, whoever the seller is. The nodes are xmltodict dicts exactly
        as eBay sent them; ``get_watch_list`` flattens them to a fixed shape.

        ``sort`` is an eBay ItemSortTypeCodeType value (``EndTime``,
        ``EndTimeDescending``, ``CurrentPrice``, ``BidCount``, ``Title``, ...).
        Paging stops at an empty page, at eBay's reported page count, or after
        ``max_pages`` pages from ``page_number``.
        """
        if entries_per_page < 1:
            raise ValueError("entries_per_page must be >= 1")

        items: list[dict[str, Any]] = []
        current_page = page_number

        while True:
            body = f"""<?xml version="1.0" encoding="utf-8"?>
                    <GetMyeBayBuyingRequest xmlns="{EBAY_NS}">
                    <RequesterCredentials>
                        <eBayAuthToken>{self.token}</eBayAuthToken>
                    </RequesterCredentials>
                    <ErrorLanguage>en_US</ErrorLanguage>
                    <WarningLevel>High</WarningLevel>
                    <DetailLevel>ReturnAll</DetailLevel>
                    <WatchList>
                        <Include>true</Include>
                        <Pagination>
                        <EntriesPerPage>{entries_per_page}</EntriesPerPage>
                        <PageNumber>{current_page}</PageNumber>
                        </Pagination>
                        <Sort>{_xml_escape(sort)}</Sort>
                    </WatchList>
                    </GetMyeBayBuyingRequest>"""

            payload = self._trading_call(
                call_name="GetMyeBayBuying",
                body=body,
                site_id=site_id,
                compatibility_level=compatibility_level,
            )

            page_items = [
                item
                for item in ensure_list(dig(payload, ["WatchList", "ItemArray", "Item"], None))
                if isinstance(item, dict)
            ]
            items.extend(page_items)

            total_pages_text = dig(
                payload, ["WatchList", "PaginationResult", "TotalNumberOfPages"], None
            )
            try:
                total_pages = int(total_pages_text) if total_pages_text else None
            except (TypeError, ValueError):
                total_pages = None

            if not page_items:
                break
            if total_pages is not None and current_page >= total_pages:
                break
            if max_pages is not None and (current_page - page_number + 1) >= max_pages:
                break

            current_page += 1

        return items

    @staticmethod
    def _flatten_watched_item(item: dict[str, Any]) -> dict[str, Any]:
        """The fixed shape for a watched listing (someone else's, so no SKU/quantity_sold)."""
        price, currency = _money_to_parts(dig(item, ["SellingStatus", "CurrentPrice"], None))
        bin_price, _ = _money_to_parts(item.get("BuyItNowPrice"))
        return {
            "item_id": item.get("ItemID"),
            "title": item.get("Title"),
            "seller": dig(item, ["Seller", "UserID"]),
            "listing_type": item.get("ListingType"),
            "listing_status": dig(item, ["SellingStatus", "ListingStatus"]),
            "price": price,
            "currency": currency,
            "buy_it_now_price": bin_price,
            "bid_count": dig(item, ["SellingStatus", "BidCount"]),
            "quantity": item.get("Quantity"),
            "time_left": item.get("TimeLeft"),
            "start_time": dig(item, ["ListingDetails", "StartTime"]),
            "end_time": dig(item, ["ListingDetails", "EndTime"]),
            "view_item_url": dig(item, ["ListingDetails", "ViewItemURL"]),
            "gallery_url": dig(item, ["PictureDetails", "GalleryURL"]),
        }

    def get_watch_list(
        self,
        *,
        sort: str = "EndTime",
        entries_per_page: int = 200,
        page_number: int = 1,
        max_pages: int | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        Every listing on the authenticated account's watch list, flattened.

        One dict per listing with item_id, title, seller, price, bid_count,
        time_left, end_time, view_item_url, and so on. Sorted by end time
        (soonest first) unless ``sort`` says otherwise.
        """
        items = self.get_watch_list_items(
            sort=sort,
            entries_per_page=entries_per_page,
            page_number=page_number,
            max_pages=max_pages,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )
        return [self._flatten_watched_item(item) for item in items]

    # ------------------------------------------------------------------
    # GetOrders (buyer side)
    # ------------------------------------------------------------------

    def get_purchase_orders(
        self,
        *,
        days: int = BUYER_ORDER_MAX_DAYS,
        entries_per_page: int = _GET_ORDERS_MAX_PAGE_SIZE,
        now: datetime | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        Raw ``Order`` nodes for every order this account placed as a *buyer*.

        GetOrders with ``OrderRole=Buyer``, over orders created in the last
        ``days`` days (at most 90, eBay's hard limit). Cancelled orders are
        included; their ``OrderStatus`` says so. The nodes are xmltodict dicts
        exactly as eBay sent them; ``get_purchases`` flattens them to one row
        per line item.
        """
        if not 1 <= days <= BUYER_ORDER_MAX_DAYS:
            raise ValueError(f"days must be between 1 and {BUYER_ORDER_MAX_DAYS}, got {days}")
        if not 1 <= entries_per_page <= _GET_ORDERS_MAX_PAGE_SIZE:
            raise ValueError(f"entries_per_page must be between 1 and {_GET_ORDERS_MAX_PAGE_SIZE}")

        end = (now or datetime.now(UTC)).astimezone(UTC)
        start = end - timedelta(days=days) + _BUYER_ORDER_WINDOW_MARGIN

        def iso(d: datetime) -> str:
            return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        orders: list[dict[str, Any]] = []
        page = 1
        while True:
            body = f"""<?xml version="1.0" encoding="utf-8"?>
                    <GetOrdersRequest xmlns="{EBAY_NS}">
                    <RequesterCredentials>
                        <eBayAuthToken>{self.token}</eBayAuthToken>
                    </RequesterCredentials>
                    <ErrorLanguage>en_US</ErrorLanguage>
                    <WarningLevel>High</WarningLevel>
                    <DetailLevel>ReturnAll</DetailLevel>
                    <OrderRole>Buyer</OrderRole>
                    <OrderStatus>All</OrderStatus>
                    <CreateTimeFrom>{iso(start)}</CreateTimeFrom>
                    <CreateTimeTo>{iso(end)}</CreateTimeTo>
                    <Pagination>
                        <EntriesPerPage>{entries_per_page}</EntriesPerPage>
                        <PageNumber>{page}</PageNumber>
                    </Pagination>
                    </GetOrdersRequest>"""

            payload = self._trading_call(
                call_name="GetOrders",
                body=body,
                site_id=site_id,
                compatibility_level=compatibility_level,
            )

            page_orders = [
                o
                for o in ensure_list(dig(payload, ["OrderArray", "Order"], None))
                if isinstance(o, dict)
            ]
            orders.extend(page_orders)

            if not page_orders or str(payload.get("HasMoreOrders", "")).lower() != "true":
                break
            page += 1

        return orders

    @staticmethod
    def _flatten_purchase_order(order: dict[str, Any]) -> list[dict[str, Any]]:
        """
        One dict per line item of a buyer-side order, order fields repeated on each.

        Money comes back as eBay's strings. ``shipping_cost`` and ``tax`` are
        the line's own share (eBay splits a combined-shipping order's postage
        across its lines), so item_price x quantity + shipping_cost + tax is
        what that card cost. A refund (cancellation, item-not-received claim,
        return) leaves the line prices alone and zeroes the order's total and
        amount_paid instead; ``order_refund_amount`` is the sum of its
        succeeded refunds. Delivery and ship times prefer the line's own
        values and fall back to the order's.
        """
        total, currency = _money_to_parts(order.get("Total"))
        subtotal, _ = _money_to_parts(order.get("Subtotal"))
        amount_paid, _ = _money_to_parts(order.get("AmountPaid"))
        order_shipping, _ = _money_to_parts(
            dig(order, ["ShippingServiceSelected", "ShippingServiceCost"], None)
        )
        order_delivered = dig(
            order, ["ShippingServiceSelected", "ShippingPackageInfo", "ActualDeliveryTime"]
        )
        refunded = Decimal("0")
        for refund in ensure_list(dig(order, ["MonetaryDetails", "Refunds", "Refund"], None)):
            if not isinstance(refund, dict) or refund.get("RefundStatus") != "Succeeded":
                continue
            amount, _ = _money_to_parts(refund.get("RefundAmount"))
            try:
                refunded += abs(Decimal(amount or "0"))
            except InvalidOperation:
                logger.warning(
                    "Unparseable refund amount %r on order %s", amount, order.get("OrderID")
                )

        rows: list[dict[str, Any]] = []
        for txn in ensure_list(dig(order, ["TransactionArray", "Transaction"], None)):
            if not isinstance(txn, dict):
                continue
            item_id = dig(txn, ["Item", "ItemID"])
            price, line_currency = _money_to_parts(txn.get("TransactionPrice"))
            shipping, _ = _money_to_parts(txn.get("ActualShippingCost"))
            tax, _ = _money_to_parts(dig(txn, ["Taxes", "TotalTaxAmount"], None))
            package = dig(txn, ["ShippingServiceSelected", "ShippingPackageInfo"], {}) or {}
            tracking = [
                t
                for t in ensure_list(dig(txn, ["ShippingDetails", "ShipmentTrackingDetails"], None))
                if isinstance(t, dict) and t.get("ShipmentTrackingNumber")
            ]
            carriers = [t["ShippingCarrierUsed"] for t in tracking if t.get("ShippingCarrierUsed")]
            rows.append(
                {
                    "order_id": order.get("OrderID"),
                    "order_line_item_id": txn.get("OrderLineItemID"),
                    "item_id": item_id,
                    "transaction_id": txn.get("TransactionID"),
                    "title": dig(txn, ["Item", "Title"]),
                    "variation_title": dig(txn, ["Variation", "VariationTitle"]),
                    "seller": order.get("SellerUserID"),
                    "order_status": order.get("OrderStatus"),
                    "cancel_status": order.get("CancelStatus"),
                    "checkout_status": dig(order, ["CheckoutStatus", "Status"]),
                    "payment_method": dig(order, ["CheckoutStatus", "PaymentMethod"]),
                    "quantity": txn.get("QuantityPurchased"),
                    "item_price": price,
                    "shipping_cost": shipping,
                    "tax": tax,
                    "currency": line_currency or currency,
                    "order_subtotal": subtotal,
                    "order_shipping_cost": order_shipping,
                    "order_total": total,
                    "amount_paid": amount_paid,
                    "order_refund_amount": str(refunded),
                    "shipping_service": dig(order, ["ShippingServiceSelected", "ShippingService"]),
                    "tracking_number": ", ".join(t["ShipmentTrackingNumber"] for t in tracking)
                    or None,
                    "shipping_carrier": ", ".join(carriers) or None,
                    "inquiry_status": dig(txn, ["Status", "InquiryStatus"]),
                    "return_status": dig(txn, ["Status", "ReturnStatus"]),
                    "purchased_time": txn.get("CreatedDate") or order.get("CreatedTime"),
                    "paid_time": order.get("PaidTime"),
                    "shipped_time": txn.get("ShippedTime") or order.get("ShippedTime"),
                    "estimated_delivery_min": package.get("EstimatedDeliveryTimeMin"),
                    "estimated_delivery_max": package.get("EstimatedDeliveryTimeMax"),
                    "delivered_time": package.get("ActualDeliveryTime") or order_delivered,
                    "view_item_url": f"https://www.ebay.com/itm/{item_id}" if item_id else None,
                }
            )
        return rows

    def get_purchases(
        self,
        *,
        days: int = BUYER_ORDER_MAX_DAYS,
        now: datetime | None = None,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        Every card this account bought in the last ``days`` days (max 90), one dict per line item.

        Each row carries the line (item, title, price, quantity, its share of
        shipping and tax, tracking, delivery) and its order (order id, seller,
        status, totals). Values are eBay's strings, unconverted, apart from
        ``order_refund_amount`` (summed here). The buyer's own address, email
        and phone are left out.
        """
        orders = self.get_purchase_orders(
            days=days,
            now=now,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )
        return [row for order in orders for row in self._flatten_purchase_order(order)]

    def end_listing(
        self,
        item_id: str,
        *,
        ending_reason: str = "NotAvailable",
        site_id: str = "0",
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        End a single active listing using the Trading API EndItem call.

        Valid ending_reason values: NotAvailable, LostOrBroken, Incorrect,
        OtherListingError, Sold, SellToHighBidder.
        Returns a dict with item_id, end_time, and ack.
        """
        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <EndItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ErrorLanguage>en_US</ErrorLanguage>
                <WarningLevel>High</WarningLevel>
                <ItemID>{item_id}</ItemID>
                <EndingReason>{_xml_escape(ending_reason)}</EndingReason>
                </EndItemRequest>"""

        payload = self._trading_call(
            call_name="EndItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        return {
            "item_id": item_id,
            "end_time": payload.get("EndTime"),
            "ack": payload.get("Ack", "Success"),
        }

    def end_listings(
        self,
        item_ids: list[str],
        *,
        ending_reason: str = "NotAvailable",
        site_id: str = "0",
        compatibility_level: str = "1259",
    ) -> list[dict[str, Any]]:
        """
        End multiple active listings, one EndItem call per item.

        Returns a list of result dicts (item_id, end_time, ack) in the same
        order as item_ids. A failure on any individual item raises RuntimeError
        and stops processing; catch per-item if partial success is needed.
        """
        return [
            self.end_listing(
                item_id,
                ending_reason=ending_reason,
                site_id=site_id,
                compatibility_level=compatibility_level,
            )
            for item_id in item_ids
        ]

    def revise_listing_title(
        self,
        item_id: str,
        title: str,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        Change the title of a fixed-price listing via Trading `ReviseFixedPriceItem`.

        This is the path for listings that have no SKU -- created outside the
        Sell Inventory API, which is the only way to retitle the ones that do.
        eBay rejects Trading revisions on Inventory-API listings, so callers
        should reach for this only when the inventory path doesn't apply or has
        already failed.
        """
        if not title or not title.strip():
            raise ValueError("title must be a non-empty string")
        if len(title) > 80:
            raise ValueError(f"eBay titles are capped at 80 characters; got {len(title)}")

        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <ReviseFixedPriceItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ErrorLanguage>en_US</ErrorLanguage>
                <WarningLevel>High</WarningLevel>
                <Item>
                    <ItemID>{item_id}</ItemID>
                    <Title>{_xml_escape(title)}</Title>
                </Item>
                </ReviseFixedPriceItemRequest>"""

        payload = self._trading_call(
            call_name="ReviseFixedPriceItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        return {
            "ack": payload.get("Ack", "Success"),
            "item_id": payload.get("ItemID", item_id),
            "title": title,
        }

    def get_item_description(
        self,
        item_id: str,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> str:
        """The listing's description HTML exactly as eBay stores it (GetItem)."""
        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <GetItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ItemID>{item_id}</ItemID>
                <DetailLevel>ReturnAll</DetailLevel>
                <OutputSelector>Item.Description</OutputSelector>
                </GetItemRequest>"""
        payload = self._trading_call(
            call_name="GetItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )
        item = payload.get("Item")
        if not isinstance(item, dict):
            raise RuntimeError("GetItem response missing Item node")
        return item.get("Description") or ""

    def revise_description(
        self,
        item_id: str,
        description: str,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        Replace a fixed-price listing's description via Trading `ReviseFixedPriceItem`.

        The path for listings with no SKU; eBay rejects Trading revisions on
        Inventory-API listings, whose description lives on the offer instead.
        """
        if not description or not description.strip():
            raise ValueError("description must be non-empty")
        if "]]>" in description:
            raise ValueError("description cannot contain ']]>' (it is sent as CDATA)")

        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <ReviseFixedPriceItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ErrorLanguage>en_US</ErrorLanguage>
                <WarningLevel>High</WarningLevel>
                <Item>
                    <ItemID>{item_id}</ItemID>
                    <Description><![CDATA[{description}]]></Description>
                    <DescriptionReviseMode>Replace</DescriptionReviseMode>
                </Item>
                </ReviseFixedPriceItemRequest>"""

        payload = self._trading_call(
            call_name="ReviseFixedPriceItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )
        return {"ack": payload.get("Ack", "Success"), "item_id": payload.get("ItemID", item_id)}

    def revise_price(
        self,
        item_id: str,
        price: float,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        Change the price of a fixed-price listing in place via Trading `ReviseFixedPriceItem`.

        For listings with no Inventory API offer (made in Seller Hub or with the
        Trading API); eBay rejects Trading revisions on Inventory-API listings.
        The item keeps its ID, watchers and history.
        """
        price = round(float(price), 2)
        if price < 0.99:
            raise ValueError(f"eBay's minimum fixed price is $0.99; got ${price:.2f}")

        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <ReviseFixedPriceItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ErrorLanguage>en_US</ErrorLanguage>
                <WarningLevel>High</WarningLevel>
                <Item>
                    <ItemID>{_xml_escape(str(item_id))}</ItemID>
                    <StartPrice currencyID="USD">{price:.2f}</StartPrice>
                </Item>
                </ReviseFixedPriceItemRequest>"""

        payload = self._trading_call(
            call_name="ReviseFixedPriceItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        return {
            "ack": payload.get("Ack", "Success"),
            "item_id": payload.get("ItemID", item_id),
            "price": price,
        }

    def revise_store_category(
        self,
        item_id: str,
        category_id: str | int,
        secondary_category_id: str | int | None = None,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        Move a listing into store categories via Trading `ReviseFixedPriceItem`.

        The counterpart to the Sell Inventory route, which addresses categories
        by name: Trading wants the numeric store category IDs, so callers
        resolve names to IDs from ``StoresClient.get_store_categories`` first.

        This is the path for listings with no SKU. eBay rejects Trading
        revisions on Inventory-API listings, so reach for it only when the
        inventory path doesn't apply.
        """
        primary = str(int(str(category_id).strip()))
        secondary = (
            str(int(str(secondary_category_id).strip()))
            if secondary_category_id is not None
            else None
        )
        if secondary == primary:
            # eBay rejects a listing filed twice in the same category.
            secondary = None

        second_xml = f"<StoreCategory2ID>{secondary}</StoreCategory2ID>" if secondary else ""
        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <ReviseFixedPriceItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ErrorLanguage>en_US</ErrorLanguage>
                <WarningLevel>High</WarningLevel>
                <Item>
                    <ItemID>{item_id}</ItemID>
                    <Storefront>
                        <StoreCategoryID>{primary}</StoreCategoryID>
                        {second_xml}
                    </Storefront>
                </Item>
                </ReviseFixedPriceItemRequest>"""

        payload = self._trading_call(
            call_name="ReviseFixedPriceItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        return {
            "ack": payload.get("Ack", "Success"),
            "item_id": payload.get("ItemID", item_id),
            "store_category_id": primary,
            "store_category_2_id": secondary,
        }

    def add_sku_to_listing(
        self,
        item_id: str,
        sku: str,
        *,
        site_id: str = "0",  # 0 = US
        compatibility_level: str = "1259",
    ) -> dict[str, Any]:
        """
        Add or update the SKU on a listing via the Trading API.

        Uses Trading API `ReviseFixedPriceItem`, which supports revising SKU on fixed-price listings.
        Returns a small response dict (Ack, ItemID, SKU, Fees if present).
        """
        if not sku or not isinstance(sku, str):
            raise ValueError("sku must be a non-empty string")

        body = f"""<?xml version="1.0" encoding="utf-8"?>
                <ReviseFixedPriceItemRequest xmlns="{EBAY_NS}">
                <RequesterCredentials>
                    <eBayAuthToken>{self.token}</eBayAuthToken>
                </RequesterCredentials>
                <ErrorLanguage>en_US</ErrorLanguage>
                <WarningLevel>High</WarningLevel>
                <Item>
                    <ItemID>{item_id}</ItemID>
                    <SKU>{_xml_escape(sku)}</SKU>
                </Item>
                </ReviseFixedPriceItemRequest>"""

        payload = self._trading_call(
            call_name="ReviseFixedPriceItem",
            body=body,
            site_id=site_id,
            compatibility_level=compatibility_level,
        )

        # Fees are optional; collect a simple list if present
        fees: list[dict[str, Any]] = []
        for fee in ensure_list(dig(payload, ["Fees", "Fee"], None)):
            if not isinstance(fee, dict):
                continue
            amount, currency = _money_to_parts(fee.get("Fee"))
            fees.append({"name": fee.get("Name"), "amount": amount, "currency": currency})

        return {
            "ack": payload.get("Ack", "Success"),
            "item_id": payload.get("ItemID", item_id),
            "sku": sku,
            "fees": fees,
        }

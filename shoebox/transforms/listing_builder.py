import ast
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any

from shoebox.models.ebay.inventory_item import InventoryItem
from shoebox.models.ebay_listing import EbayListingDraft
from shoebox.models.listing_queue import ListingQueueRow
from shoebox.settings import get_settings
from shoebox.transforms.store_category_builder import plan_store_category
from shoebox.utils.title_crosswalk import shorten_team_name

# eBay caps Inventory API description fields (inventory item product.description
# and inventory item group description) at 4000 characters. The offer's
# listingDescription -- what buyers actually see on a single-variation listing --
# has a far larger budget, so the long store footer lives there.
MAX_INVENTORY_DESCRIPTION_LEN = 4000

## Condition mapping
_CONDITION_DESCRIPTORS = {
    "NEAR_MINT_OR_BETTER": "400010",
    "EXCELLENT": "400011",
    "VERY_GOOD": "400012",
    "POOR": "400013",
}

# Store description footer appended to every listing. `{store_name}` is filled
# from settings.store.name at build time (see store_footer_html). Keep each
# text run on one line: minify_html drops newlines without leaving a space.
# Shared font/color sit on the wrapper div so the footer stays well under the
# 4000-char cap on multi-variation (Complete Your Set) descriptions.
_STORE_FOOTER_TEMPLATE = """
<div style="font-family: Arial, Helvetica, sans-serif; font-size: 15px; color: #1a1a1a;">
  <p style="margin: 0 0 16px;">
    Thanks for visiting <strong>{store_name}</strong> -- 12,000+ cards shipped, 100% positive feedback. Every card is scanned front and back, so what you see is exactly what ships.
  </p>

  <h3 style="margin: 22px 0 8px; font-size: 16px;">Flat shipping -- buy as many cards as you want</h3>
  <ul style="margin: 0 0 16px; padding-left: 20px;">
    <li><strong>Shipping starts at $0.78 and barely moves.</strong> Add more cards for just $0.30 each -- your cart shows the real total up front, with nothing to refund after the fact. <em>Add everything to your cart and check out once</em> so the combined rate applies.</li>
    <li><strong>Orders ship same day</strong> when placed by 5:00 PM Pacific, Monday through Saturday.</li>
    <li><strong>International buyers welcome</strong> via eBay International Shipping -- duties and delivery handled by eBay, tracked end to end.</li>
  </ul>

  <h3 style="margin: 22px 0 8px; font-size: 16px;">How your cards are packed</h3>
  <ul style="margin: 0 0 16px; padding-left: 20px;">
    <li><strong>Orders under $20:</strong> penny sleeve -&gt; card saver -&gt; team bag -&gt; protective envelope, shipped via eBay Standard Envelope with tracking.</li>
    <li><strong>Orders over $20:</strong> penny sleeve -&gt; top loader -&gt; team bag -&gt; secured between two ding defenders -&gt; bubble mailer, shipped USPS Ground Advantage with full tracking and insurance.</li>
  </ul>
  <p style="margin: 0 0 16px; font-size: 14px; color: #444;">
    <i>A note on envelope tracking: scans sometimes update a day or two behind the actual delivery. This is normal for letter mail and your card is on its way. If anything looks off, message me and I'll sort it out.</i>
  </p>

  <h3 style="margin: 22px 0 8px; font-size: 16px;">Condition</h3>
  <ul style="margin: 0 0 16px; padding-left: 20px;">
    <li>If a card isn't what you expected, tell me and I'll make it right -- no hassle.</li>
    <li>Cards are in the condition shown in the scans. Any notable flaw is called out in the listing; if I haven't mentioned one, the scan is the full story.</li>
    <li><strong>Want a closer look before you buy?</strong> Message me and I'll send additional images or closeups of any corner, edge, or surface. Happy to do it.</li>
  </ul>

  <h3 style="margin: 22px 0 8px; font-size: 16px;">Building a set? Buying in bulk?</h3>
  <ul style="margin: 0 0 16px; padding-left: 20px;">
    <li>I run <strong>Complete Your Set</strong> listings for most modern Topps and Bowman releases -- pick exactly the numbers you still need, with volume discounts as your order grows.</li>
    <li><strong>Bulk deals:</strong> message me. I've put together plenty of 50+ card deals and I'll land on a price that works for both of us.</li>
    <li>Looking for a specific player, team, or parallel that isn't listed? Ask -- there's a good chance it's in the box and not yet scanned.</li>
  </ul>

  <div style="margin: 24px 0 8px; padding: 14px 16px; background: #f5f5f5; border-left: 3px solid #333;">
    <strong>Follow {store_name}</strong> to get first look at new listings -- I add cards several times a week, and set-completion inventory moves quickly. Hit "Save Seller" at the top of this page.
  </div>

  <p style="margin: 16px 0 0; font-size: 14px; color: #444;">
    Questions, offers, or you just want to talk ball -- message me anytime. I usually reply within a few hours.
  </p>
</div>
"""


def minify_html(html: str) -> str:
    """Collapse newline + indentation runs between tags.

    The footer is authored readably but every character counts against eBay's
    4000-char description limits, and inter-tag whitespace does not affect how
    the block renders.
    """
    return re.sub(r"\s*\n\s*", "", html).strip()


def store_footer_html(store_name: str | None = None) -> str:
    """Render the shared listing footer with the configured store name."""
    if store_name is None:
        store_name = get_settings().store.name
    return minify_html(_STORE_FOOTER_TEMPLATE.format(store_name=store_name))


# First words of every version of the footer -- where it starts in a live
# description, whatever HTML it was authored in.
_FOOTER_OPENING = "Thanks for visiting"
# Wrapper the earlier footers sat in, directly ahead of the opening <p>.
_FOOTER_WRAPPER_RE = re.compile(r"<div\b[^>]*>\s*$", re.IGNORECASE)


def _visible_text(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html.replace("&nbsp;", " "))
    return re.sub(r"\s+", " ", unescape(text)).strip()


def replace_store_footer(description: str, store_name: str | None = None) -> str | None:
    """Swap the store footer on a live description for the current one.

    Everything ahead of the footer -- the card's Set / Card # / Player lines --
    is kept byte for byte. Returns ``None`` when the footer already reads the
    same as the current one (only the wording matters, not how its HTML was
    authored), so a listing is only revised when a buyer would see a change.

    Raises ``ValueError`` when the description has no recognizable footer, or
    has buyer-visible text after it: those are hand-edited listings, and a
    blind replace could drop something written on purpose.
    """
    footer = store_footer_html(store_name)
    start = description.find(_FOOTER_OPENING)
    if start < 0:
        raise ValueError("no store footer found in the description")

    # Back up to the tag holding the opening line, then over a wrapper <div>.
    cut = description.rfind("<", 0, start)
    if cut < 0:
        cut = start
    wrapper = _FOOTER_WRAPPER_RE.search(description[:cut])
    if wrapper:
        cut = wrapper.start()

    old_footer = description[cut:]
    current_text = _visible_text(footer)
    if _visible_text(old_footer) == current_text:
        return None

    if not _visible_text(old_footer).endswith("I usually reply within a few hours."):
        raise ValueError("the footer is not the last thing in the description")

    return description[:cut] + footer


def fit_inventory_description(html: str) -> str:
    """Guard an Inventory API description against eBay's 4000-char cap.

    Raises rather than silently truncating: a half-written HTML block on a live
    listing is worse than a failed build we can see and fix.
    """
    if len(html) <= MAX_INVENTORY_DESCRIPTION_LEN:
        return html
    minified = minify_html(html)
    if len(minified) <= MAX_INVENTORY_DESCRIPTION_LEN:
        return minified
    raise ValueError(
        f"Inventory description is {len(minified)} characters; eBay allows at most "
        f"{MAX_INVENTORY_DESCRIPTION_LEN}. Shorten the store footer or the item specifics."
    )


def build_item_specifics(
    set_name: str,
    card_number: str,
    features: list,
    insert: str = None,
    parallel: str = None,
    player: str = None,
    team: str = None,
) -> str:
    """The card-specific detail block, without the store footer."""
    specifics = f"<div>Set: {set_name}</div>"
    if insert:
        specifics += f"<div>Insert: {insert}</div>"
    if parallel:
        specifics += f"<div>Parallel: {parallel}</div>"
    specifics += f"<div>Card #: {card_number}</div>"
    specifics += f"<div>Player: {player}</div>"
    if team:
        specifics += f"<div>Team: {team}</div>"
    if features:
        specifics += f"<div>Features: {', '.join(features)}</div>"
    return specifics


def build_description(
    set_name: str,
    card_number: str,
    features: list,
    insert: str = None,
    parallel: str = None,
    player: str = None,
    team: str = None,
) -> str:
    """Full buyer-facing description: item specifics plus the store footer.

    This is the offer's ``listingDescription``. It is too long for the inventory
    item's ``product.description`` -- use :func:`build_item_specifics` there.
    """
    return (
        build_item_specifics(
            set_name,
            card_number,
            features,
            insert=insert,
            parallel=parallel,
            player=player,
            team=team,
        )
        + store_footer_html()
    )


def multi_str_split(s: str):
    return s.split(" / ")


def insert_set(subset_name: str, subset_type: str) -> str:
    if subset_type == "Insert":
        return subset_name
    else:
        return None


def autographed(subset_name: str) -> bool:
    return True if "auto" in subset_name.lower() else False


def rookie(note: str, note_check: str, subset_name: str) -> bool:
    if note and "RC" in note:
        return True
    elif note_check and "RC" in note_check:
        return True
    elif "Rookie" in subset_name:
        return True
    else:
        return False


def short_print(note: str, parallel_note: str) -> bool:
    if note and "SP" in note:
        return True
    elif parallel_note and "SP" in parallel_note:
        return True
    else:
        return False


def relic(subset_name: str, parallel_note: str) -> bool:
    if "relic" in subset_name.lower():
        return True
    elif parallel_note and "MEM" in parallel_note:
        return True
    else:
        return False


def sport(set_name: str) -> str:
    for sport in ["Football", "Basketball"]:
        if sport in set_name:
            return sport
    return "Baseball"


def league(set_name: str) -> str:
    s = sport(set_name)
    if s == "Football":
        return "National Football League (NFL)"
    elif s == "Basketball":
        return "National Basketball Association (NBA)"
    else:
        return "Major League (MLB)"


def features(r: ListingQueueRow) -> list:
    f = []
    if insert_set(r.subset_name, r.subset_type):
        f.append("Insert")
    else:
        f.append("[Base]")

    if relic(r.subset_name, parallel_note=r.parallel_note):
        f.append("Memorabilia")

    if r.parallel_variety:
        f.append("Parallel/Variety")

    if rookie(r.note, r.note_check, r.subset_name):
        f.append("Rookie")

    if r.print_run:
        f.append("Serial Numbered")

    if short_print(r.note, r.parallel_note):
        f.append("Short Print")

    return f


def replace_title_elements(title: str, ctr: int, card_number) -> str:
    if ctr == 1:
        return title.replace(" -", "")
    elif ctr == 2:
        return title.replace(f" #{card_number}", "")
    elif ctr == 3:
        return title.replace(" Baseball", "").replace(" Basketball", "").replace(" Football", "")
    elif ctr == 4:
        return title.replace(" Refractor", "")
    elif ctr == 5:
        return title.replace(" Chrome", "")


def title(r: ListingQueueRow) -> str:
    suffix_list = []

    if autographed(r.subset_name):
        suffix_list.append("AU")
    if relic(r.subset_name, r.parallel_note):
        suffix_list.append("MEM")
    if rookie(r.note, r.note_check, r.subset_name):
        suffix_list.append("RC")
    if short_print(r.note, r.parallel_note):
        suffix_list.append("SP")

    if len(suffix_list) > 0:
        suffix = f"({','.join(suffix_list)})"
    else:
        suffix = None

    player = multi_str_split(r.player)
    if len(player) > 1:
        player = " ".join([y.split(" ")[-1] for y in player])
    else:
        player = player[0]

    title = " ".join(
        filter(
            None,
            [
                r.set_name,
                "-",
                insert_set(r.subset_name, r.subset_type),
                player,
                f"#{r.card_number}",
                r.parallel_variety,
                (shorten_team_name(r.team) if shorten_team_name(r.team) else None),
                suffix,
                (f"/{r.print_run}" if r.print_run else None),
            ],
        )
    )

    if len(title) > 80:
        ctr = 1
        while True:
            title = replace_title_elements(title, ctr, r.card_number)
            if len(title) <= 80:
                return title
            elif ctr == 5:
                return title[:77] + "..."
            else:
                ctr += 1
    return title


def store_categories(r: ListingQueueRow) -> list[str]:
    """The store category paths a new single-card listing is filed under.

    Primary is the sport branch, broken out by team for baseball; the second
    slot is the Hits category when the card is an autograph, relic, serial
    numbered or short print. The rules live in
    :func:`shoebox.transforms.store_category_builder.plan_store_category`, the
    same ones ``plan-store-categories`` runs over the live store, so a new
    listing lands where a recategorized one would.

    These are full ``/path`` names: the Inventory API matches
    ``storeCategoryNames`` against the live tree and silently files anything it
    cannot find under "Other", which is exactly what the old flat names
    ("Parallels", "Base Cards", ...) did once the tree was restructured.
    """
    plan = plan_store_category(
        title=title(r),
        team=r.team,
        sport=sport(r.set_name),
        features=" | ".join(features(r)),
        subset_name=r.subset_name,
        print_run=r.print_run,
        autographed="Yes" if autographed(r.subset_name) else "No",
    )
    return list(plan.categories)


def store_category(r: ListingQueueRow) -> str:
    """The primary store category path; see :func:`store_categories`."""
    return store_categories(r)[0]


def build_aspects(row: ListingQueueRow) -> dict[str, Any]:
    aspects: dict[str, Any] = {}
    aspects["Sport"] = sport(row.set_name)
    aspects["Player/Athlete"] = multi_str_split(row.player)
    aspects["Season"] = row.set_year
    aspects["Year Manufactured"] = row.set_year if len(row.set_year) == 4 else row.set_year[:4]
    aspects["Features"] = features(row)
    aspects["Set"] = row.set_name
    if row.team:
        aspects["Team"] = multi_str_split(row.team)
    aspects["League"] = league(row.set_name)
    aspects["Autographed"] = "Yes" if autographed(row.subset_name) else "No"
    aspects["Card Number"] = row.card_number
    aspects["Type"] = "Sports Trading Card"
    aspects["Card Size"] = "Standard"
    aspects["Card Thickness"] = "100 Pt." if "Memorabilia" in aspects["Features"] else "35 Pt."
    aspects["Country/Region of Manufacture"] = "United States"
    aspects["Graded"] = "No"
    aspects["Vintage"] = "No"
    aspects["Language"] = "English"
    aspects["Original/Licensed Reprint"] = "Original"
    if row.parallel_variety:
        aspects["Parallel/Variety"] = row.parallel_variety
    if row.print_run:
        aspects["Print Run"] = str(row.print_run).replace(".0", "")
    if "Topps" in row.set_name or "Bowman" in row.set_name:
        aspects["Manufacturer"] = "Topps"
    if insert_set(row.subset_name, row.subset_type):
        aspects["Insert Set"] = insert_set(row.subset_name, row.subset_type)

    for k, v in aspects.items():
        if type(v) in [str, int, float]:
            aspects[k] = [v]
    return aspects


def base_inventory_item_payload(*, quantity: int, product: dict[str, Any]) -> dict[str, Any]:
    """Shared inventory-item skeleton for every card listing.

    Condition descriptor 40001/400010 is eBay's trading-card grade
    "Near Mint or Better"; the package is a one-ounce plain-white-envelope
    style LETTER (7x5x1 in).
    """
    descriptor = get_settings().store.condition_descriptor
    if descriptor not in _CONDITION_DESCRIPTORS:
        # Settings doesn't validate this value, so a typo in app.yaml would
        # otherwise surface as a bare KeyError mid-listing-build.
        raise ValueError(
            f"store.condition_descriptor {descriptor!r} in app.yaml is not one of "
            f"{sorted(_CONDITION_DESCRIPTORS)}"
        )
    if product.get("description"):
        product = {**product, "description": fit_inventory_description(product["description"])}
    return {
        "condition": get_settings().store.condition,
        "conditionDescriptors": [
            {
                "name": "40001",
                "values": [_CONDITION_DESCRIPTORS[descriptor]],
            }
        ],
        "packageWeightAndSize": {
            "dimensions": {"height": 1, "length": 7, "unit": "INCH", "width": 5},
            "packageType": "LETTER",
            "shippingIrregular": False,
            "weight": {"unit": "OUNCE", "value": 1},
        },
        "product": product,
        "availability": {"shipToLocationAvailability": {"quantity": int(quantity)}},
    }


def build_inventory_item_payload(*, draft: EbayListingDraft) -> dict[str, Any]:
    # product.description must stay under 4000 chars, so the item carries only
    # the specifics; the offer's listingDescription supplies the full text
    # (footer included) that buyers see on the listing page.
    return base_inventory_item_payload(
        quantity=int(draft.quantity),
        product={
            "title": draft.title,
            "description": draft.item_description or draft.description,
            "aspects": draft.aspects,
            "imageUrls": draft.image_urls,
        },
    )


def build_offer_payload(*, draft: EbayListingDraft) -> dict[str, Any]:
    store = get_settings().store
    body: dict[str, Any] = {
        "sku": draft.sku,
        "marketplaceId": "EBAY_US",
        "format": "FIXED_PRICE",
        "availableQuantity": int(draft.quantity),
        "categoryId": draft.category_id,
        "listingDescription": draft.description,
        "listingDuration": "GTC",
        "merchantLocationKey": store.merchant_location_key,
        "listingPolicies": {
            "fulfillmentPolicyId": (
                store.policies.fulfillment_policy_id_low
                if float(draft.price) <= store.fulfillment_low_max_price
                else store.policies.fulfillment_policy_id_high
            ),
            "paymentPolicyId": store.policies.payment_policy_id,
            "returnPolicyId": store.policies.return_policy_id,
            "bestOfferTerms": {"bestOfferEnabled": True},
        },
        "storeCategoryNames": list(draft.store_categories) or [draft.store_category],
        "pricingSummary": {"price": {"value": float(draft.price), "currency": "USD"}},
    }
    if draft.listing_start_date:
        body["listingStartDate"] = draft.listing_start_date
    return body


def rebuild_inventory_item_body(existing_item: dict, image_urls: list) -> dict:
    """Rebuild an inventory item payload from an existing eBay API item response."""
    return base_inventory_item_payload(
        quantity=existing_item["availability"]["ship_to_location_availability"]["quantity"],
        product={
            "title": existing_item["product"]["title"],
            "description": store_footer_html(),
            "aspects": ast.literal_eval(existing_item["product"]["aspects"]),
            "imageUrls": image_urls,
        },
    )


def inventory_item_body_with_images(item: InventoryItem, image_urls: list[str]) -> dict[str, Any]:
    """Round-trip an existing inventory item with only ``product.imageUrls`` changed."""
    return round_trip_inventory_item_body(item, image_urls=image_urls)


def round_trip_inventory_item_body(
    item: InventoryItem,
    *,
    title: str | None = None,
    image_urls: list[str] | None = None,
) -> dict[str, Any]:
    """Round-trip an existing inventory item, replacing only what is passed.

    Unlike :func:`rebuild_inventory_item_body`, this preserves the item's own
    description, condition, and packaging rather than rebuilding them from
    settings -- a title or picture edit must not quietly rewrite the rest of a
    live listing. Values eBay omits fall back to the standard single-card
    payload.

    Pass ``image_urls`` from the live listing (services/listing_pictures.py).
    Left out, the item's own ``imageUrls`` are sent back, and eBay often
    returns only the front there: the listing would lose its back picture.
    """
    product = item.product
    if product is None:
        raise ValueError(f"Inventory item {item.sku} has no product to update")

    quantity = 1
    if item.availability and item.availability.ship_to_location_availability:
        quantity = item.availability.ship_to_location_availability.quantity or 1

    body = base_inventory_item_payload(
        quantity=quantity,
        product={
            "title": title if title is not None else product.title,
            "description": product.description,
            # eBay accepts aspects only as arrays; the model normalizes
            # single-value aspects down to plain strings on the way in.
            "aspects": {
                k: (v if isinstance(v, list) else [v]) for k, v in product.aspects.items() if v
            },
            "imageUrls": list(image_urls if image_urls is not None else product.image_urls),
        },
    )

    if item.condition:
        body["condition"] = item.condition
    if item.condition_descriptors:
        body["conditionDescriptors"] = [
            {"name": d.name, "values": list(d.values)} for d in item.condition_descriptors if d.name
        ]
    # Only carry the item's own packaging over when it is complete. Some older
    # listings come back with a weight of 0 or none at all, and sending that
    # back gets the whole update rejected (errorId 25020, "package weight is
    # not valid or is missing") -- the standard single-card package is the
    # safer answer there.
    package = item.package_weight_and_size
    if package and package.weight and package.weight.value and package.weight.unit:
        pkg = package.model_dump(exclude_none=True, by_alias=False)
        body["packageWeightAndSize"] = {
            _to_camel(k): (
                {_to_camel(ik): iv for ik, iv in v.items()} if isinstance(v, dict) else v
            )
            for k, v in pkg.items()
        }

    return body


def _to_camel(snake: str) -> str:
    head, *rest = snake.split("_")
    return head + "".join(word.title() for word in rest)


def live_store_category_names(names: list) -> list[str]:
    """Store category names as read off an offer, in the form eBay accepts back.

    ``getOffers`` reports an empty second slot as the string ``"None"`` and
    drops the leading slash the Inventory API wants on the way in, so a
    round-tripped list needs both put right or the relisted offer lands in
    "Other".
    """
    out: list[str] = []
    for name in names or []:
        text = str(name or "").strip().lstrip("/")
        if not text or text.casefold() == "none":
            continue
        out.append(f"/{text}")
    return out


def _camelize(value: Any) -> Any:
    """Deep snake_case -> camelCase of an ebay_rest response, dropping nulls."""
    if isinstance(value, dict):
        return {
            _to_camel(k): _camelize(v)
            for k, v in value.items()
            if v is not None and v != [] and v != {}
        }
    if isinstance(value, list):
        return [_camelize(v) for v in value if v is not None]
    return value


# Product fields round_trip_inventory_item_body doesn't send, carried by a refresh.
_PRODUCT_EXTRAS = ("subtitle", "brand", "mpn", "epid", "upc", "ean", "isbn", "video_ids")


def refresh_inventory_item_body(item: InventoryItem, image_urls: list[str]) -> dict[str, Any]:
    """The body to recreate a deleted inventory item exactly as it was.

    :func:`round_trip_inventory_item_body` plus the product identifiers and
    condition description it leaves alone (an in-place upsert keeps those; a
    recreate after deleteInventoryItem would lose them). Pass ``image_urls``
    re-hosted from the live listing, for the reason given there.
    """
    body = round_trip_inventory_item_body(item, image_urls=image_urls)
    product = item.product
    for field in _PRODUCT_EXTRAS:
        value = getattr(product, field, None)
        if value:
            body["product"][_to_camel(field)] = value
    if item.condition_description:
        body["conditionDescription"] = item.condition_description
    return body


# getOffer fields that describe the offer's state rather than the listing; a
# createOffer body must not carry them. listing_start_date is in the past for a
# live listing, and the new one should start now.
_OFFER_READ_ONLY = ("offer_id", "offerId", "status", "listing", "listing_start_date")


def round_trip_offer_body(existing_offer: dict, *, price: float | None = None) -> dict[str, Any]:
    """A createOffer body that reproduces ``existing_offer`` field for field.

    Unlike :func:`rebuild_offer_body`, nothing is re-derived from settings:
    policies (best-offer thresholds included), categories, description, tax,
    quantity limits and location are sent back exactly as getOffers returned
    them, so the new listing is the same listing. ``price`` replaces the
    price when given; otherwise it is kept too.
    """
    body = _camelize({k: v for k, v in existing_offer.items() if k not in _OFFER_READ_ONLY})
    if "storeCategoryNames" in body:
        # getOffers drops the leading slash and reports an empty slot as
        # "None"; sent back verbatim the new listing lands in Other.
        body["storeCategoryNames"] = live_store_category_names(body["storeCategoryNames"])
    if price is not None:
        currency = (body.get("pricingSummary", {}).get("price") or {}).get("currency") or "USD"
        body.setdefault("pricingSummary", {})["price"] = {"value": price, "currency": currency}
    return body


def rebuild_offer_body(
    existing_offer: dict, new_price: float, schedule_datetime: str = None
) -> dict:
    """Rebuild an offer payload from an existing eBay API offer response with a new price."""
    store = get_settings().store
    d = {
        "sku": existing_offer["sku"],
        "marketplaceId": "EBAY_US",
        "format": "FIXED_PRICE",
        "availableQuantity": existing_offer["available_quantity"],
        "categoryId": existing_offer["category_id"],
        "listingDescription": existing_offer["listing_description"],
        "listingDuration": "GTC",
        "merchantLocationKey": store.merchant_location_key,
        "listingPolicies": {
            "fulfillmentPolicyId": (
                store.policies.fulfillment_policy_id_low
                if new_price <= store.fulfillment_low_max_price
                else store.policies.fulfillment_policy_id_high
            ),
            "paymentPolicyId": store.policies.payment_policy_id,
            "returnPolicyId": store.policies.return_policy_id,
            "bestOfferTerms": {"bestOfferEnabled": True},
        },
        "storeCategoryNames": live_store_category_names(existing_offer["store_category_names"]),
        "pricingSummary": {"price": {"value": new_price, "currency": "USD"}},
    }
    if schedule_datetime:
        d["listingStartDate"] = schedule_datetime
    return d


def offer_body_with_store_categories(
    existing_offer: dict,
    categories: list[str] | None,
    *,
    live_price: float | None = None,
    listing_description: str | None = None,
) -> dict:
    """Rebuild an offer payload changing only which store categories it sits in.

    Unlike :func:`rebuild_offer_body`, nothing else is recomputed: the price,
    quantity, description and policy IDs are carried across exactly as eBay
    returned them. Re-deriving the fulfillment policy from price here would
    silently reshuffle shipping on every listing whose price has drifted past
    the threshold since it was created.

    ``updateOffer`` is a full PUT, so every required field has to be present
    even though only ``storeCategoryNames`` is changing. **Pass
    ``live_price``.** The offer's own price is only what the Inventory API
    last wrote; a price changed in Seller Hub or via Trading never reaches the
    offer, so a PUT that trusts it silently reverts the listing to the stale
    value -- 25 listings went back to the app's $0.99 default that way. The
    live price comes from GetMyeBaySelling / GetItem.

    ``categories=None`` keeps the offer's current store categories, and
    ``listing_description`` replaces the description; the description update
    (see :func:`offer_body_with_description`) uses both.
    """
    policies = existing_offer.get("listing_policies") or {}
    pricing = existing_offer.get("pricing_summary") or {}
    price = dict(pricing.get("price") or {})
    if live_price is not None:
        price["value"] = live_price

    listing_policies: dict[str, Any] = {
        "fulfillmentPolicyId": policies.get("fulfillment_policy_id"),
        "paymentPolicyId": policies.get("payment_policy_id"),
        "returnPolicyId": policies.get("return_policy_id"),
    }
    if policies.get("best_offer_terms"):
        listing_policies["bestOfferTerms"] = {"bestOfferEnabled": True}
    listing_policies = {k: v for k, v in listing_policies.items() if v is not None}

    body = {
        "sku": existing_offer["sku"],
        "marketplaceId": existing_offer.get("marketplace_id") or "EBAY_US",
        "format": existing_offer.get("format") or "FIXED_PRICE",
        "availableQuantity": existing_offer.get("available_quantity"),
        "categoryId": existing_offer.get("category_id"),
        "listingDescription": (
            existing_offer.get("listing_description")
            if listing_description is None
            else listing_description
        ),
        "listingDuration": existing_offer.get("listing_duration") or "GTC",
        "merchantLocationKey": (
            existing_offer.get("merchant_location_key")
            or get_settings().store.merchant_location_key
        ),
        "listingPolicies": listing_policies,
        "storeCategoryNames": (
            live_store_category_names(existing_offer.get("store_category_names") or [])
            if categories is None
            else list(categories)
        ),
        "pricingSummary": {
            "price": {
                "value": price.get("value"),
                "currency": price.get("currency") or "USD",
            }
        },
    }
    return {k: v for k, v in body.items() if v is not None}


def offer_body_with_description(
    existing_offer: dict,
    listing_description: str,
    *,
    live_price: float | None = None,
    listing_start_date: str | None = None,
) -> dict:
    """Rebuild an offer payload changing only its ``listingDescription``.

    Same full-PUT rules as :func:`offer_body_with_store_categories`: everything
    else is carried across as eBay returned it, and ``live_price`` must be
    passed so a Seller Hub reprice is not reverted.

    For a listing that has not started yet pass ``listing_start_date``, the
    live start time from GetMyeBaySelling, so it keeps its slot. Not the
    offer's own ``listing_start_date``: like its price, that goes stale when a
    listing is rescheduled outside the Inventory API, and sending it back moves
    the listing.
    """
    body = offer_body_with_store_categories(
        existing_offer, None, live_price=live_price, listing_description=listing_description
    )
    if existing_offer.get("secondary_category_id"):
        body["secondaryCategoryId"] = existing_offer["secondary_category_id"]
    if listing_start_date:
        body["listingStartDate"] = listing_start_date
    return body


def item_group_body_with_description(existing_group: dict, description: str) -> dict:
    """Rebuild an inventory item group payload changing only its description.

    createOrReplaceInventoryItemGroup is a full PUT, so the group goes back
    exactly as eBay returned it (title, aspects, images, variant SKUs,
    variesBy) with the new description, held to eBay's 4000-char cap.
    """
    g = existing_group
    varies_by = g.get("varies_by") or {}
    aspects = g.get("aspects")
    if isinstance(aspects, str):
        # ebay_rest hands aspects back as a Python repr, as for inventory items.
        aspects = ast.literal_eval(aspects)
    body: dict[str, Any] = {
        "title": g.get("title"),
        "subtitle": g.get("subtitle"),
        "description": fit_inventory_description(description),
        # Aspect names are eBay's own ("Card Condition"), not snake_case keys.
        "aspects": aspects,
        "imageUrls": g.get("image_urls"),
        "videoIds": g.get("video_ids"),
        # Spelled out: a generic camelCase gives "variantSkus", which eBay
        # ignores -- and a group PUT without its variants guts the listing.
        "variantSKUs": g.get("variant_skus"),
        "variesBy": {
            "aspectsImageVariesBy": varies_by.get("aspects_image_varies_by"),
            "specifications": varies_by.get("specifications"),
        },
    }
    body["variesBy"] = {k: v for k, v in body["variesBy"].items() if v}
    if not body["variantSKUs"] or not body["variesBy"].get("specifications"):
        raise ValueError("item group came back without its variants; refusing to PUT it")
    return {k: v for k, v in body.items() if v not in (None, [], {})}


def build_draft(
    *, row: ListingQueueRow, image_urls: list[str], sku: str, schedule: bool = False
) -> EbayListingDraft:
    draft_title = title(row)
    draft_specifics = build_item_specifics(
        row.set_name,
        row.card_number,
        features(row),
        insert=insert_set(row.subset_name, row.subset_type),
        parallel=row.parallel_variety,
        player=row.player,
        team=row.team,
    )
    draft_desc = draft_specifics + store_footer_html()
    aspects = build_aspects(row)
    categories = store_categories(row)

    if schedule:
        listing_start_date = (datetime.now(UTC) + timedelta(days=19)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        listing_start_date = None

    draft = EbayListingDraft(
        sku=sku,
        title=draft_title,
        description=draft_desc,
        item_description=draft_specifics,
        quantity=row.quantity,
        price=float(row.price),
        category_id=get_settings().store.category_id,
        store_category=categories[0],
        store_categories=categories,
        listing_start_date=listing_start_date,
        condition_id="",
        image_urls=image_urls,
        aspects=aspects,
    )

    draft.inventory_item = build_inventory_item_payload(draft=draft)
    draft.offer = build_offer_payload(draft=draft)
    return draft

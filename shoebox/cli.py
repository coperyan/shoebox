from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from shoebox.settings import ensure_runtime_dirs
from shoebox.utils.logging_setup import setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(prog="shoebox")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ## Sync Metadata
    sub.add_parser("sync-metadata", help="Load checklist/parallels into GCS & BigQuery")

    ## Checklist import: Topps checklist/odds PDFs -> review workbook -> master workbook
    p_ci = sub.add_parser(
        "checklist-import",
        help="Stage a Topps checklist + odds sheet for the master metadata workbook, then append it",
    )
    ci_sub = p_ci.add_subparsers(dest="ci_cmd", required=True)
    p_ci_prep = ci_sub.add_parser(
        "prepare", help="Parse the PDFs (or the skill's workbook) into a review workbook"
    )
    p_ci_prep.add_argument(
        "--set-name", required=True, help='Set Name for the master, e.g. "2026 Topps Chrome Update"'
    )
    p_ci_prep.add_argument("--checklist", help="Topps checklist PDF")
    p_ci_prep.add_argument("--odds", help="Topps odds PDF (optional; gives the parallels)")
    p_ci_prep.add_argument(
        "--from-xlsx", help="Workbook from the topps-checklist-to-excel skill, instead of PDFs"
    )
    p_ci_prep.add_argument(
        "--overrides", help='JSON {"odds label prefix": "CHECKLIST SET HEADER"} for odds labels'
    )
    p_ci_prep.add_argument(
        "--out", help="Review workbook to write (default exports/checklist_import/<set>.xlsx)"
    )
    p_ci_prep.add_argument(
        "--master", help="Master workbook (default tools/checklist_parallel_metadata.xlsm)"
    )
    p_ci_prep.add_argument(
        "--force", action="store_true", help="Overwrite an existing review workbook"
    )
    p_ci_apply = ci_sub.add_parser(
        "apply", help="Append a reviewed workbook's rows to the master (dry run unless --apply)"
    )
    p_ci_apply.add_argument("review", help="Review workbook written by `prepare`")
    p_ci_apply.add_argument(
        "--apply", action="store_true", help="Back up the master and write the rows through Excel"
    )
    p_ci_apply.add_argument(
        "--master", help="Master workbook (default tools/checklist_parallel_metadata.xlsm)"
    )
    p_ci_apply.add_argument(
        "--keep-open", action="store_true", help="Leave the master open in Excel afterwards"
    )
    p_ci_apply.add_argument(
        "--sync", action="store_true", help="Run sync-metadata after a successful --apply"
    )

    sub.add_parser("end-oos-listings", help="Ends active listings with no stock available.")

    ## Create listing queue from excel
    sub.add_parser(
        "create-queue-excel",
        help="Converts Inputs.xlsm into JSONL format created by UI..",
    )

    ## UI
    sub.add_parser("ui", help="Opens streamlit UI to create new listings..")

    ## Create Listings
    p_list = sub.add_parser("create-listings", help="Create/update offers and publish listings")
    p_list.add_argument("--dry-run", action="store_true")
    p_list.add_argument("--publish", action="store_true")
    p_list.add_argument("--schedule", action="store_true")
    p_list.add_argument("--scrape-prices", action="store_true")
    p_list.add_argument(
        "--run-request",
        action="store_true",
        help=(
            "Cloud Run job mode: list the queue the iOS app asked for (reads publish/schedule "
            "from the run record in GCS; never scrapes prices). Ignores the other flags."
        ),
    )
    p_list.add_argument(
        "--queue",
        metavar="PATH_OR_GS_URI",
        help=(
            "Queue file to read: a local JSONL path or a gs:// object. Default: "
            "paths.queue_uri when set, else exports/jsonl/listing_queue_enriched.jsonl"
        ),
    )

    ## Listing-queue HTTP API (the iOS app's backend; runs as a Cloud Run service)
    p_api = sub.add_parser(
        "api", help="Serve the listing-queue HTTP API (FastAPI/uvicorn) for the iOS app"
    )
    p_api.add_argument("--host", default="0.0.0.0")
    p_api.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8080")),
        help="Listen port (default: $PORT, else 8080)",
    )

    ## Orders Awaiting Shipment
    orders = sub.add_parser("orders-awaiting-shipment", help="Display orders awaiting shipment")
    orders.add_argument("--pull-order", action="store_true")
    orders.add_argument("--buyer-order", action="store_true")
    orders.add_argument("--display", action="store_true")
    orders.add_argument("--message", action="store_true")

    ##Active Listings
    sub.add_parser("sync-active-listings", help="Update active listings in GCS/BigQuery..")

    # Active Listing Details
    p_details = sub.add_parser(
        "sync-active-listing-details",
        help="Update active listing details in GCS/BigQuery..",
    )
    p_details.add_argument(
        "--workers",
        type=int,
        help="Concurrent GetItem calls (default 12); lower it if eBay starts throttling",
    )

    # Watch List
    p_watch = sub.add_parser(
        "sync-watch-list",
        help="Update watch list items (with item details) in GCS/BigQuery..",
    )
    p_watch.add_argument(
        "--workers",
        type=int,
        help="Concurrent GetItem calls (default 12); lower it if eBay starts throttling",
    )

    # Purchases (buyer side)
    p_purchases = sub.add_parser(
        "sync-purchases",
        help="Snapshot eBay purchases (orders placed as buyer) into GCS/BigQuery..",
    )
    p_purchases.add_argument(
        "--days",
        type=int,
        default=90,
        help="How far back to pull, 1-90 (default 90, eBay's GetOrders limit)",
    )

    p_notify_purchases = sub.add_parser(
        "notify-purchases",
        help="Post new eBay purchases to Slack with a 'Done in TCDB' button..",
    )
    p_notify_purchases.add_argument(
        "--days",
        type=int,
        default=90,
        help="How far back to look, 1-90 (default 90, eBay's GetOrders limit)",
    )
    p_notify_purchases.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be posted or skipped; post and log nothing",
    )

    # Orders
    sub.add_parser("sync-orders", help="Sync orders in GCS/BigQuery..")

    # Slack bot
    sub.add_parser(
        "slack-bot",
        help="Start the Slack bot service to run CLI commands via chat messages",
    )

    # Create variation ("You Pick") listings from an inventory workbook
    p_var = sub.add_parser(
        "create-variation-listings",
        help="Create multi-variation (You Pick) listings from an inventory Excel workbook",
    )
    p_var.add_argument("--excel-path", required=True, help="Inventory workbook (.xlsx)")
    p_var.add_argument("--sheet-name", default="Checklist")
    p_var.add_argument("--dry-run", action="store_true")
    p_var.add_argument("--publish", action="store_true")
    p_var.add_argument("--schedule", action="store_true")
    p_var.add_argument("--in-stock-only", action="store_true")
    p_var.add_argument("--images-dir", help="Directory of per-card scans (optional)")
    p_var.add_argument("--default-image-path", help="Hero image for the listing (optional)")

    # Checklist -> fill-in template -> segmented variation listings
    p_vt = sub.add_parser(
        "variation-template",
        help="Build a fill-in workbook for a set's You Pick listings, then upload it",
    )
    vt_sub = p_vt.add_subparsers(dest="vt_cmd", required=True)
    p_vt_build = vt_sub.add_parser(
        "build",
        help="Write a template with every card in a subset (e.g. US1-US350), split into segments",
    )
    p_vt_build.add_argument(
        "set_name", help='Set name as in the checklist, e.g. "2026 Topps Update"'
    )
    p_vt_build.add_argument("--subset", default="Base", help="Subset name (default Base)")
    p_vt_build.add_argument(
        "--segments",
        type=int,
        default=2,
        help="Listings to split the subset into (default 2; raised to keep each <= 250 cards)",
    )
    p_vt_build.add_argument(
        "--out", help="Workbook to write (default exports/variation_templates/<set>_<subset>.xlsx)"
    )
    p_vt_build.add_argument("--force", action="store_true", help="Overwrite an existing template")
    p_vt_up = vt_sub.add_parser(
        "upload", help="Create one variation listing per segment of a filled-in template"
    )
    p_vt_up.add_argument("template", help="Filled-in template workbook (.xlsx)")
    p_vt_up.add_argument("--dry-run", action="store_true", help="Validate and build payloads only")
    p_vt_up.add_argument("--publish", action="store_true")
    p_vt_up.add_argument("--schedule", action="store_true")
    p_vt_up.add_argument("--default-image-path", help="Hero image for the listings (optional)")

    # Relist listings
    p_relist = sub.add_parser(
        "relist-listings", help="Relist aged listings with Slack price confirmation"
    )
    p_relist.add_argument("--schedule", action="store_true")
    p_relist.add_argument("--no-scrape", action="store_true")
    p_relist.add_argument("--dry-run", action="store_true")

    # Refresh listings: delete the inventory item, recreate it as a new listing
    p_refresh = sub.add_parser(
        "refresh-listings",
        help="End live listings by deleting their inventory item, then recreate them as new",
    )
    p_refresh.add_argument("--sku", action="append", default=[], help="SKU to refresh (repeat)")
    p_refresh.add_argument(
        "--item-id", action="append", default=[], help="eBay item ID to refresh (repeat)"
    )
    p_refresh.add_argument(
        "--aged",
        action="store_true",
        help="Pick listings by the relist-listings criteria (age, price, impressions)",
    )
    p_refresh.add_argument("--min-age", type=int, default=90, help="--aged: min days live")
    p_refresh.add_argument("--min-price", type=float, default=2, help="--aged: price above")
    p_refresh.add_argument(
        "--min-impressions", type=int, default=100, help="--aged: min 90-day impressions"
    )
    p_refresh.add_argument(
        "--include-watched", action="store_true", help="Refresh watched listings too"
    )
    p_refresh.add_argument("--limit", type=int, help="Cap how many listings are refreshed")
    p_refresh.add_argument(
        "--apply", action="store_true", help="Delete and recreate on eBay (default: preview only)"
    )
    p_refresh.add_argument(
        "--from-plan",
        metavar="PATH",
        help="Refresh the listings in a price plan (CSV, or the markdown workbook's "
        "'Cut Price' sheet) at their planned prices; SKU-less listings are repriced in place",
    )
    p_refresh.add_argument(
        "--group", help="--from-plan: only rows whose test_group matches (e.g. treat)"
    )
    p_refresh.add_argument(
        "--schedule-every",
        type=int,
        metavar="MINUTES",
        help="--from-plan: schedule the recreated listings to start this many minutes apart",
    )
    p_refresh.add_argument(
        "--schedule-start",
        metavar="'YYYY-MM-DD HH:MM'",
        help="--schedule-every: first slot, local to --schedule-tz (default: next hour, "
        "at least 30 min out)",
    )
    p_refresh.add_argument(
        "--schedule-tz",
        default="America/New_York",
        help="--schedule-every: time zone for --schedule-start and --quiet-hours",
    )
    p_refresh.add_argument(
        "--quiet-hours",
        default="1-6",
        metavar="START-END",
        help="--schedule-every: local hours with no start slots (default 1-6, i.e. 1:00-5:59); "
        "'none' to allow any hour",
    )
    p_refresh.add_argument(
        "--restore",
        metavar="PATH",
        help="Recreate listings from a snapshot file or run directory left by a failed refresh",
    )

    # Send offers to watchers
    p_offers = sub.add_parser(
        "send-offers", help="Send negotiation offers to eligible watchers via Slack prompts"
    )
    p_offers.add_argument("--dry-run", action="store_true")
    p_offers.add_argument(
        "--auto",
        action="store_true",
        help="Send discount-matrix offers headlessly instead of prompting via Slack",
    )
    p_offers.add_argument(
        "--timeout-s",
        type=int,
        default=900,
        help="Seconds to wait for Slack replies before unanswered prompts expire (default 900)",
    )

    # Enhance titles on live listings
    p_titles = sub.add_parser(
        "enhance-listing-titles",
        help="Add the team and expand RC/AU shorthand in existing listing titles",
    )
    p_titles.add_argument(
        "--input",
        help=(
            "Listings export to read (.jsonl or .csv); "
            "defaults to the BigQuery view ebay.v_active_listing_details"
        ),
    )
    p_titles.add_argument(
        "--apply", action="store_true", help="Push the new titles to eBay (default: preview only)"
    )
    p_titles.add_argument("--limit", type=int, help="Cap how many listings are updated")

    # Add a combined front+back picture to live listings
    p_combined = sub.add_parser(
        "add-combined-images",
        help="Append a combined front+back picture to live two-picture listings",
    )
    p_combined.add_argument(
        "--input",
        help=(
            "Listings export to read (.jsonl or .csv); "
            "defaults to the BigQuery view ebay.v_active_listing_details"
        ),
    )
    p_combined.add_argument(
        "--apply", action="store_true", help="Push the new pictures to eBay (default: preview only)"
    )
    p_combined.add_argument("--limit", type=int, help="Cap how many listings are updated")
    p_combined.add_argument(
        "--restore-backs",
        action="store_true",
        help="Also restore the back on one-picture listings from the copy stored in GCS",
    )

    # Plan the store category tree for live listings
    p_cats = sub.add_parser(
        "plan-store-categories",
        help="Report the store category each active listing should be filed under",
    )
    p_cats.add_argument(
        "--input",
        help=(
            "Listings export to read (.jsonl or .csv); "
            "defaults to the BigQuery view ebay.v_active_listing_details"
        ),
    )
    p_cats.add_argument("--sport", help="Only report one sport branch, e.g. Baseball")

    # Create the planned store categories on eBay
    p_mkcats = sub.add_parser(
        "create-store-categories",
        help="Create the planned store categories in your eBay store (no listings move)",
    )
    p_mkcats.add_argument("--plan", help="Category plan CSV; defaults to the working copy")
    p_mkcats.add_argument(
        "--apply", action="store_true", help="Create them (default: preview only)"
    )

    # Move live listings into their planned store categories
    p_assign = sub.add_parser(
        "assign-store-categories",
        help="Move live listings into their planned store categories",
    )
    p_assign.add_argument("--plan", help="Category plan CSV; defaults to the working copy")
    p_assign.add_argument(
        "--sport", default="Baseball", help="Sport branch to move; 'all' for every sport"
    )
    p_assign.add_argument(
        "--with-hits",
        action="store_true",
        help="Also push the planned Hits category, overwriting any set by hand",
    )
    p_assign.add_argument(
        "--apply", action="store_true", help="Push to eBay (default: preview only)"
    )
    p_assign.add_argument("--limit", type=int, help="Cap how many listings are moved")

    # Sync Topps Calendar
    sub.add_parser("sync-topps-calendar")

    # Saved eBay searches -> Slack
    p_watch = sub.add_parser(
        "watch-searches",
        help="Run due saved eBay searches and alert Slack about new listings",
    )
    p_watch.add_argument(
        "--force", action="store_true", help="Ignore intervals; run every enabled search"
    )
    p_watch.add_argument(
        "--dry-run",
        action="store_true",
        help="Log what would be posted; no Slack, no state writes, no GCS/BigQuery",
    )
    p_watch.add_argument(
        "--only", action="append", metavar="NAME", help="Restrict to this search (repeatable)"
    )
    p_watch.add_argument(
        "--reseed",
        action="append",
        metavar="NAME",
        help="Discard the seen-cache and silently re-seed this search (repeatable)",
    )
    p_watch.add_argument("--config", help="Path to searches.yaml (overrides paths.searches_file)")
    p_watch.add_argument(
        "--no-flush", action="store_true", help="Skip the GCS/BigQuery flush this run"
    )
    p_watch.add_argument(
        "--list", action="store_true", help="Validate the config and list searches; run nothing"
    )

    # Inspect one saved search's results without alerting or writing state
    p_prev = sub.add_parser(
        "preview-search",
        help="Show every listing a saved search returns, and why any were filtered out",
    )
    p_prev.add_argument("name", help="Search name from searches.yaml")
    p_prev.add_argument("--csv", help="Also write the full result set (all columns) to this path")
    p_prev.add_argument(
        "--passed-only", action="store_true", help="Hide listings rejected by post-filters"
    )
    p_prev.add_argument("--max-results", type=int, help="Cap the fetch (default: seed_max_results)")
    p_prev.add_argument("--rows", type=int, default=40, help="Rows to print (default 40; 0 = all)")
    p_prev.add_argument("--config", help="Path to searches.yaml (overrides paths.searches_file)")

    # Which eBay aspects a saved search could filter on
    p_asp = sub.add_parser(
        "search-aspects",
        help="List the eBay aspects available to filter a saved search on, with counts",
    )
    p_asp.add_argument("name", help="Search name from searches.yaml")
    p_asp.add_argument("--top", type=int, default=8, help="Values shown per aspect (default 8)")
    p_asp.add_argument("--csv", help="Write every aspect/value pair to this path")
    p_asp.add_argument("--config", help="Path to searches.yaml (overrides paths.searches_file)")

    # Interactive TCDB advanced search (real browser, manual login once per session)
    p_tcdb = sub.add_parser(
        "tcdb-search",
        help="Search tcdb.com by card number with saved defaults; results open in Chrome",
    )
    p_tcdb.add_argument(
        "card_numbers",
        nargs="*",
        help="Card numbers to search right away; the interactive prompt follows",
    )
    p_tcdb.add_argument("--category", help="Sport/category (default Baseball or config)")
    p_tcdb.add_argument("--year")
    p_tcdb.add_argument("--set-name", dest="set_name")
    p_tcdb.add_argument(
        "--set-type", dest="set_type", help="Code or label, e.g. M or 'Minor League'"
    )
    p_tcdb.add_argument("--name", help="Player name, e.g. Bonds")
    p_tcdb.add_argument("--team")
    p_tcdb.add_argument("--note")
    p_tcdb.add_argument(
        "--no-login", action="store_true", help="Skip the login check (search anonymously)"
    )
    p_tcdb.add_argument(
        "--rows", type=int, default=0, help="Max result rows to print per search (0 = all)"
    )
    p_tcdb.add_argument("--profile-dir", help="Chrome profile dir (overrides tcdb.profile_dir)")

    # Add cards to the TCDB collection from their titles (real browser, manual login)
    p_tadd = sub.add_parser(
        "tcdb-add",
        help="Add cards to your tcdb.com collection, e.g. "
        "'2009 Bowman Chrome - X-Fractors #171 Matt Cain'",
    )
    p_tadd.add_argument(
        "cards",
        nargs="*",
        help="Cards as TCDB titles them ('<year> <set> #<number> <name>') or ViewCard.cfm links",
    )
    p_tadd.add_argument(
        "--file", "-f", help="Text file with one card per line (blank lines and # comments skipped)"
    )
    p_tadd.add_argument("--category", help="Sport/category (default Baseball or config)")
    p_tadd.add_argument(
        "--dry-run", action="store_true", help="Find each card on TCDB but add nothing"
    )
    p_tadd.add_argument(
        "--allow-duplicates",
        action="store_true",
        help="Add another copy of cards already in the collection (default: skip them)",
    )
    p_tadd.add_argument("--profile-dir", help="Chrome profile dir (overrides tcdb.profile_dir)")

    # Export the TCDB want list (read-only; real browser, manual login)
    p_twant = sub.add_parser(
        "tcdb-wantlist",
        help="Export your tcdb.com want list to CSV or JSONL",
    )
    p_twant.add_argument("--category", help="Sport/category (default Baseball or config)")
    p_twant.add_argument(
        "--all-categories",
        action="store_true",
        help="Every sport, not just one (most will be empty)",
    )
    p_twant.add_argument(
        "--member", help="TCDB username (default: whoever the browser is signed in as)"
    )
    p_twant.add_argument("--out", "-o", help="Output file (default exports/<fmt>/tcdb_wantlist_*)")
    p_twant.add_argument(
        "--format", dest="fmt", choices=("csv", "jsonl"), default="csv", help="Output format"
    )
    p_twant.add_argument(
        "--max-pages", type=int, help="Stop after N pages per category (100 cards a page)"
    )
    p_twant.add_argument("--limit", type=int, help="Stop after N cards in total")
    p_twant.add_argument(
        "--with-team",
        action="store_true",
        help="Also fetch each card's team (one extra page load per card, so slow)",
    )
    p_twant.add_argument("--profile-dir", help="Chrome profile dir (overrides tcdb.profile_dir)")

    # Remove cards sold on eBay from the TCDB collection, one by one (real browser, manual login)
    p_trec = sub.add_parser(
        "tcdb-reconcile",
        help="Remove cards sold on eBay from your tcdb.com collection, one by one",
    )
    p_trec.add_argument(
        "--since",
        help="Reconcile sales created on/after this date (YYYY-MM-DD). Default: the day "
        "after the stored reconciled-through date; required on the first run",
    )
    p_trec.add_argument(
        "--dry-run",
        action="store_true",
        help="List the sales that would be reconciled; no browser, nothing saved",
    )
    p_trec.add_argument("--limit", type=int, help="Stop after N cards")
    p_trec.add_argument("--category", help="Sport/category (default Baseball or config)")
    p_trec.add_argument("--profile-dir", help="Chrome profile dir (overrides tcdb.profile_dir)")

    args = parser.parse_args()

    # Argument parsing (incl. --help) never touches config; do config-dependent
    # setup only once a real command has been selected.
    setup_logging()
    ensure_runtime_dirs()

    if args.cmd == "end-oos-listings":
        from shoebox.pipelines.end_oos_listings import end_oos_listings

        end_oos_listings()
        return

    if args.cmd == "sync-metadata":
        from shoebox.pipelines.sync_metadata import sync_metadata

        sync_metadata()
        return

    if args.cmd == "checklist-import":
        from shoebox.pipelines import checklist_import

        if args.ci_cmd == "prepare":
            if not (args.checklist or args.from_xlsx):
                parser.error("prepare needs --checklist PDF or --from-xlsx WORKBOOK")
            if args.from_xlsx and (args.checklist or args.odds):
                parser.error("--from-xlsx replaces --checklist/--odds; pass one or the other")
            checklist_import.prepare(
                set_name=args.set_name,
                checklist_pdf=args.checklist,
                odds_pdf=args.odds,
                skill_xlsx=args.from_xlsx,
                overrides_path=args.overrides,
                out=args.out,
                master_path=args.master,
                force=args.force,
            )
            return
        from shoebox.utils.excel_mac import ExcelError

        try:
            checklist_import.apply(
                args.review,
                do_apply=args.apply,
                master_path=args.master,
                keep_open=args.keep_open,
            )
        except ExcelError as e:
            raise SystemExit(f"Excel: {e}") from None
        if args.apply and args.sync:
            from shoebox.pipelines.sync_metadata import sync_metadata

            sync_metadata()
        return

    if args.cmd == "create-queue-excel":
        from shoebox.pipelines.load_listing_queue_from_excel import (
            create_queue_file,
        )

        create_queue_file()
        return

    if args.cmd == "create-listings":
        from shoebox.pipelines.create_listings import run_listing_request, run_listings

        if args.run_request:
            if args.scrape_prices or args.queue or args.dry_run:
                parser.error("--run-request takes no other create-listings flags")
            raise SystemExit(run_listing_request())
        run_listings(
            queue=args.queue,
            publish=args.publish,
            dry_run=args.dry_run,
            schedule=args.schedule,
            scrape_prices=args.scrape_prices,
        )
        return

    if args.cmd == "api":
        from shoebox.api.server import serve

        serve(host=args.host, port=args.port)
        return

    if args.cmd == "create-variation-listings":
        from shoebox.pipelines.create_variation_listing import run_variation_listing

        run_variation_listing(
            excel_path=Path(args.excel_path),
            sheet_name=args.sheet_name,
            publish=args.publish,
            dry_run=args.dry_run,
            schedule=args.schedule,
            in_stock_only=args.in_stock_only,
            images_dir=Path(args.images_dir) if args.images_dir else None,
            default_image_path=(Path(args.default_image_path) if args.default_image_path else None),
        )
        return

    if args.cmd == "variation-template":
        from shoebox.pipelines.variation_template import (
            build_variation_template,
            upload_variation_template,
        )
        from shoebox.transforms.variation_template import TemplateError

        if args.vt_cmd == "build":
            try:
                build_variation_template(
                    args.set_name,
                    args.subset,
                    segments=args.segments,
                    out=Path(args.out) if args.out else None,
                    force=args.force,
                )
            except (TemplateError, FileExistsError) as e:
                raise SystemExit(str(e)) from None
            return

        try:
            upload_variation_template(
                Path(args.template),
                publish=args.publish,
                dry_run=args.dry_run,
                schedule=args.schedule,
                default_image_path=(
                    Path(args.default_image_path) if args.default_image_path else None
                ),
            )
        except TemplateError as e:
            raise SystemExit(f"Template has problems; nothing was listed:\n{e}") from None
        return

    if args.cmd == "orders-awaiting-shipment":
        from shoebox.services.orders_awaiting_shipment import display_orders

        display_orders(
            pull_order=args.pull_order,
            buyer_order=args.buyer_order,
            display=args.display,
            message=args.message,
        )
        return

    if args.cmd == "ui":
        subprocess.call(["streamlit", "run", "shoebox/ui/app.py"])

    if args.cmd == "sync-active-listings":
        from shoebox.pipelines.sync_active_listings import sync_active_listings

        sync_active_listings()
        return

    if args.cmd == "sync-orders":
        from shoebox.pipelines.sync_orders import sync_orders

        sync_orders()
        return

    if args.cmd == "sync-purchases":
        from shoebox.pipelines.sync_purchases import sync_purchases

        if not 1 <= args.days <= 90:
            raise SystemExit("--days must be between 1 and 90 (eBay's GetOrders limit)")
        sync_purchases(days=args.days)
        return

    if args.cmd == "notify-purchases":
        from shoebox.pipelines.notify_purchases import notify_purchases

        if not 1 <= args.days <= 90:
            raise SystemExit("--days must be between 1 and 90 (eBay's GetOrders limit)")
        notify_purchases(days=args.days, dry_run=args.dry_run)
        return

    if args.cmd == "sync-active-listing-details":
        from shoebox.pipelines.sync_active_listing_details import (
            sync_active_listing_details,
        )

        kwargs = {"max_workers": args.workers} if args.workers else {}
        sync_active_listing_details(**kwargs)
        return

    if args.cmd == "sync-watch-list":
        from shoebox.pipelines.sync_watch_list import sync_watch_list

        kwargs = {"max_workers": args.workers} if args.workers else {}
        sync_watch_list(**kwargs)
        return

    if args.cmd == "enhance-listing-titles":
        from shoebox.pipelines.enhance_listing_titles import enhance_listing_titles

        enhance_listing_titles(
            input_path=Path(args.input) if args.input else None,
            apply=args.apply,
            limit=args.limit,
        )
        return

    if args.cmd == "add-combined-images":
        from shoebox.pipelines.add_combined_images import add_combined_images

        add_combined_images(
            input_path=Path(args.input) if args.input else None,
            apply=args.apply,
            limit=args.limit,
            restore_backs=args.restore_backs,
        )
        return

    if args.cmd == "plan-store-categories":
        from shoebox.pipelines.plan_store_categories import plan_store_categories

        plan_store_categories(
            input_path=Path(args.input) if args.input else None,
            sport=args.sport,
        )
        return

    if args.cmd == "create-store-categories":
        from shoebox.pipelines.create_store_categories import create_store_categories

        create_store_categories(
            plan_path=Path(args.plan) if args.plan else None,
            apply=args.apply,
        )
        return

    if args.cmd == "assign-store-categories":
        from shoebox.pipelines.assign_store_categories import assign_store_categories

        assign_store_categories(
            plan_path=Path(args.plan) if args.plan else None,
            sport=None if str(args.sport).casefold() == "all" else args.sport,
            with_hits=args.with_hits,
            apply=args.apply,
            limit=args.limit,
        )
        return

    if args.cmd == "slack-bot":
        from shoebox.services.slack_bot_service import start_bot_service

        start_bot_service()
        return

    if args.cmd == "relist-listings":
        from shoebox.pipelines.relist_listings import main as relist_listings

        relist_listings(
            schedule=args.schedule,
            price_scrape=not args.no_scrape,
            dry_run=args.dry_run,
        )
        return

    if args.cmd == "refresh-listings":
        from datetime import datetime

        from shoebox.pipelines import refresh_listings

        if args.from_plan and (args.sku or args.item_id or args.aged or args.restore):
            parser.error("--from-plan can't be combined with --sku/--item-id/--aged/--restore")
        if args.group and not args.from_plan:
            parser.error("--group only applies with --from-plan")
        if args.schedule_every is not None and not args.from_plan:
            parser.error("--schedule-every only applies with --from-plan")
        if args.schedule_start and args.schedule_every is None:
            parser.error("--schedule-start needs --schedule-every")
        quiet_hours = None
        if args.quiet_hours.lower() != "none":
            try:
                quiet_hours = refresh_listings.parse_quiet_hours(args.quiet_hours)
            except ValueError as e:
                parser.error(str(e))
        schedule_start = None
        if args.schedule_start:
            try:
                schedule_start = datetime.strptime(args.schedule_start, "%Y-%m-%d %H:%M")
            except ValueError:
                parser.error("--schedule-start must look like '2026-12-05 09:00'")
        if args.restore:
            refresh_listings.restore(Path(args.restore))
        else:
            refresh_listings.main(
                skus=args.sku,
                item_ids=args.item_id,
                aged=args.aged,
                min_age=args.min_age,
                min_price=args.min_price,
                min_impressions=args.min_impressions,
                include_watched=args.include_watched,
                limit=args.limit,
                apply=args.apply,
                plan_path=Path(args.from_plan) if args.from_plan else None,
                group=args.group,
                schedule_every=args.schedule_every,
                schedule_start=schedule_start,
                schedule_tz=args.schedule_tz,
                quiet_hours=quiet_hours,
            )
        return

    if args.cmd == "send-offers":
        from shoebox.pipelines.send_offers import main as send_offers

        send_offers(dry_run=args.dry_run, auto=args.auto, timeout_s=args.timeout_s)
        return

    if args.cmd == "watch-searches":
        from shoebox.pipelines.watch_searches import watch_searches

        watch_searches(
            force=args.force,
            dry_run=args.dry_run,
            only=args.only,
            reseed=args.reseed,
            config_path=args.config,
            flush=not args.no_flush,
            list_only=args.list,
        )
        return

    if args.cmd == "preview-search":
        from shoebox.pipelines.preview_search import run_preview

        run_preview(
            args.name,
            config_path=args.config,
            max_results=args.max_results,
            passed_only=args.passed_only,
            csv_path=args.csv,
            limit_rows=args.rows or None,
        )
        return

    if args.cmd == "search-aspects":
        from shoebox.pipelines.preview_search import run_aspects

        run_aspects(args.name, config_path=args.config, top=args.top, csv_path=args.csv)
        return

    if args.cmd == "sync-topps-calendar":
        from shoebox.pipelines.sync_topps_calendar import (
            run as sync_topps_calendar,
        )

        sync_topps_calendar(dry_run=False, headless=False)
        return

    if args.cmd == "tcdb-search":
        from shoebox.pipelines.tcdb_search import run_tcdb_search

        overrides = {
            k: getattr(args, k)
            for k in ("category", "year", "set_name", "set_type", "name", "team", "note")
            if getattr(args, k)
        }
        raise SystemExit(
            run_tcdb_search(
                overrides=overrides,
                card_numbers=args.card_numbers,
                login=not args.no_login,
                max_rows=args.rows,
                profile_dir=args.profile_dir,
            )
        )

    if args.cmd == "tcdb-wantlist":
        from shoebox.pipelines.tcdb_wantlist import run_tcdb_wantlist

        raise SystemExit(
            run_tcdb_wantlist(
                member=args.member,
                category=args.category,
                all_categories=args.all_categories,
                with_team=args.with_team,
                limit=args.limit,
                out=args.out,
                fmt=args.fmt,
                max_pages=args.max_pages,
                profile_dir=args.profile_dir,
            )
        )

    if args.cmd == "tcdb-add":
        from shoebox.pipelines.tcdb_add import run_tcdb_add

        raise SystemExit(
            run_tcdb_add(
                cards=args.cards,
                file=args.file,
                category=args.category,
                dry_run=args.dry_run,
                allow_duplicates=args.allow_duplicates,
                profile_dir=args.profile_dir,
            )
        )

    if args.cmd == "tcdb-reconcile":
        from shoebox.pipelines.tcdb_reconcile import run_tcdb_reconcile

        raise SystemExit(
            run_tcdb_reconcile(
                since=args.since,
                dry_run=args.dry_run,
                limit=args.limit,
                category=args.category,
                profile_dir=args.profile_dir,
            )
        )


if __name__ == "__main__":
    main()

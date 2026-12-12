"""Browse quota handling: the getRateLimits parser, the pause/conserve policy,
and how watch-searches behaves when eBay's daily allowance runs low or out."""

from datetime import UTC, datetime, timedelta

import pytest
import yaml

from shoebox.clients.ebay.errors import EbayApiError
from shoebox.clients.ebay.rate_limits import RateLimit, parse_rate_limits, tightest
from shoebox.clients.search_state import QuotaState, SearchStateStore
from shoebox.models.ebay.item_summary import ItemSummary
from shoebox.pipelines.watch_searches import watch_searches
from shoebox.services import browse_quota


def quota_error() -> EbayApiError:
    return EbayApiError(
        "Error number 99429.\nReason: Too Many Requests\nHTTP response headers: {...}",
        error_id=2001,
        number=99429,
        reason="Too Many Requests",
        errors=[
            {
                "errorId": 2001,
                "domain": "ACCESS",
                "message": "Too many requests.",
                "longMessage": "The request limit has been reached for the resource.",
            }
        ],
    )


def token_error() -> EbayApiError:
    return EbayApiError(
        "Error number 96001.\nReason: token_application.error 504 Server Error",
        number=96001,
        reason="token_application.error 504 Server Error",
    )


def item(item_id: str) -> ItemSummary:
    return ItemSummary(
        item_id=item_id,
        title="Michael Jordan Rookie",
        price={"value": "10.00", "currency": "USD"},
        buying_options=["FIXED_PRICE"],
        item_web_url=f"https://ebay.com/itm/{item_id}",
        thumbnail_images=[{"image_url": f"https://i.ebayimg.com/images/g/{item_id}/s-l225.jpg"}],
    )


def reading(remaining: int, limit: int = 5000, reset: datetime | None = None) -> RateLimit:
    return RateLimit(resource="buy.browse", limit=limit, remaining=remaining, reset=reset)


class Recorder:
    def __init__(self):
        self.posts: list[str] = []

    def __call__(self, channel, text, thread_ts, unfurl_links, blocks=None) -> str:
        self.posts.append(text)
        return f"ts{len(self.posts)}"


# ----------------------------------------------------------------------
# getRateLimits parsing
# ----------------------------------------------------------------------
class TestParseRateLimits:
    def test_snake_case_from_ebay_rest(self):
        payload = {
            "rate_limits": [
                {
                    "api_context": "buy",
                    "api_name": "Browse",
                    "resources": [
                        {
                            "name": "buy.browse",
                            "rates": [
                                {
                                    "count": 4100,
                                    "limit": 5000,
                                    "remaining": 900,
                                    "reset": "2026-12-04T08:00:00.000Z",
                                    "time_window": 86400,
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        [limit] = parse_rate_limits(payload, api_name="browse")
        assert limit.resource == "buy.browse"
        assert (limit.limit, limit.remaining) == (5000, 900)
        assert limit.reset == datetime(2026, 12, 4, 8, tzinfo=UTC)
        assert limit.time_window_seconds == 86400
        assert limit.fraction_left == pytest.approx(0.18)

    def test_camel_case_and_other_apis_filtered(self):
        payload = {
            "rateLimits": [
                {
                    "apiName": "Browse",
                    "resources": [{"name": "a", "rates": [{"limit": 10, "remaining": 3}]}],
                },
                {
                    "apiName": "Inventory",
                    "resources": [{"name": "b", "rates": [{"limit": 10, "remaining": 0}]}],
                },
            ]
        }
        assert [r.resource for r in parse_rate_limits(payload, api_name="browse")] == ["a"]

    def test_garbage_is_empty(self):
        assert parse_rate_limits(None) == []
        assert parse_rate_limits({"rate_limits": [{"resources": [{"rates": [{}]}]}]}) == []

    def test_tightest_picks_lowest_fraction(self):
        loose, tight = reading(4000), reading(100, limit=1000)
        assert tightest([loose, tight]) is tight
        assert tightest([]) is None


# ----------------------------------------------------------------------
# Policy
# ----------------------------------------------------------------------
class TestPolicy:
    def test_modes(self):
        assert browse_quota.decide(None).mode == "normal"
        assert browse_quota.decide(reading(4000)).mode == "normal"
        assert browse_quota.decide(reading(700)).mode == "conserve"
        assert browse_quota.decide(reading(10)).mode == "pause"

    def test_error_classification(self):
        assert browse_quota.is_quota_error(quota_error())
        assert not browse_quota.is_quota_error(RuntimeError("Too Many Requests"))
        assert browse_quota.is_transient_error(token_error())
        assert not browse_quota.is_transient_error(quota_error())

    def test_describe_error_is_one_short_line(self):
        text = browse_quota.describe_error(quota_error())
        assert text == (
            "HTTP 429 · errorId 2001 · Too many requests. "
            "The request limit has been reached for the resource."
        )
        assert "headers" not in text
        assert browse_quota.describe_error(token_error()).startswith("error 96001 · Error number")
        assert browse_quota.describe_error(RuntimeError("ebay down\nmore")) == "ebay down"

    def test_next_reset_prefers_ebays_own_time(self):
        now = datetime(2026, 12, 4, 2, 42, tzinfo=UTC)
        ebay_reset = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
        assert browse_quota.next_reset(now, reading(0, reset=ebay_reset)) == ebay_reset

    def test_next_reset_falls_back_to_midnight_pacific(self):
        # 18:42 PST on Dec 3 -> midnight PST is 08:00 UTC on Dec 4.
        now = datetime(2026, 12, 4, 2, 42, tzinfo=UTC)
        stale = reading(0, reset=now - timedelta(hours=1))
        assert browse_quota.next_reset(now, stale) == datetime(2026, 12, 4, 8, tzinfo=UTC)
        assert browse_quota.next_reset(now) == datetime(2026, 12, 4, 8, tzinfo=UTC)


# ----------------------------------------------------------------------
# watch-searches under quota pressure
# ----------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    return SearchStateStore(base_dir=tmp_path / "state")


@pytest.fixture
def config(tmp_path):
    def _write(*searches):
        path = tmp_path / "searches.yaml"
        path.write_text(yaml.safe_dump({"version": 1, "searches": list(searches)}))
        return path

    return _write


def three_searches(config):
    return config(
        *({"name": name, "query": "jordan", "interval": "15m"} for name in ("s1", "s2", "s3"))
    )


def run(path, store, fetch, post, **kwargs):
    return watch_searches(
        config_path=path,
        store=store,
        fetch=fetch,
        post=post,
        flush=False,
        pacing_seconds=0,
        retry_delay_seconds=0,
        **kwargs,
    )


class TestQuotaExhausted:
    def test_429_stops_the_run_and_posts_one_pause_line(self, config, store):
        path = three_searches(config)
        calls: list[str] = []

        def fetch(search, limit):
            calls.append(search.name)
            raise quota_error()

        post = Recorder()
        assert run(path, store, fetch, post) == []

        # One eBay call, not one per search.
        assert calls == ["s1"]
        assert len(post.posts) == 1
        assert post.posts[0].startswith("*⏸️ watch-searches paused")
        assert "0 search(es) ran this tick, 3 waiting" in post.posts[0]
        assert "failed" not in post.posts[0]

        quota = store.load_quota()
        assert quota.paused_until is not None and quota.paused_until > datetime.now(UTC)
        assert "errorId 2001" in quota.pause_reason
        state = store.load_state()
        assert state["s1"].last_status == "quota"
        assert "s2" not in state

    def test_paused_ticks_skip_without_calling_ebay(self, config, store):
        path = three_searches(config)
        store.save_quota(QuotaState(paused_until=datetime.now(UTC) + timedelta(hours=3)))

        def fetch(search, limit):
            raise AssertionError("must not call eBay while paused")

        post = Recorder()
        assert run(path, store, fetch, post) == []
        assert post.posts == []

    def test_force_overrides_the_pause(self, config, store):
        path = three_searches(config)
        store.save_quota(QuotaState(paused_until=datetime.now(UTC) + timedelta(hours=3)))
        results = run(path, store, lambda s, n: [item("a")], Recorder(), force=True)
        assert len(results) == 3

    def test_first_run_after_the_reset_resumes_and_says_so(self, config, store):
        path = three_searches(config)
        store.save_quota(
            QuotaState(
                paused_until=datetime.now(UTC) - timedelta(minutes=1),
                paused_at=datetime.now(UTC) - timedelta(hours=5),
            )
        )
        post = Recorder()
        results = run(path, store, lambda s, n: [item("a")], post)

        assert len(results) == 3
        assert any(p.startswith("*▶️ watch-searches resumed") for p in post.posts)
        assert store.load_quota().paused_until is None

    def test_still_exhausted_after_the_reset_repauses_without_a_resume_line(self, config, store):
        path = three_searches(config)
        store.save_quota(QuotaState(paused_until=datetime.now(UTC) - timedelta(minutes=1)))

        def fetch(search, limit):
            raise quota_error()

        post = Recorder()
        run(path, store, fetch, post)
        assert len(post.posts) == 1
        assert post.posts[0].startswith("*⏸️")
        assert store.load_quota().paused_until > datetime.now(UTC)

    def test_quota_error_during_aspect_checks_stops_the_run(self, config, store):
        path = config(
            {
                "name": "s1",
                "query": "jordan",
                "interval": "15m",
                "category_ids": ["261328"],
                "aspects": {"Graded": ["Yes"]},
            },
            {"name": "s2", "query": "jordan", "interval": "15m"},
        )
        fetched: list[list[ItemSummary]] = [[item("a")], [item("a"), item("b"), item("c")]]
        # First run seeds silently; the second has two new listings to check.
        run(path, store, lambda s, n: fetched[0], Recorder())
        for name in ("s1", "s2"):
            store.mark(name, last_run_at=datetime.now(UTC) - timedelta(minutes=20), status="ok")

        verified: list[str] = []
        fetches: list[str] = []

        def fetch(search, limit):
            fetches.append(search.name)
            return fetched[1]

        def verify(item_id):
            verified.append(item_id)
            raise quota_error()

        post = Recorder()
        watch_searches(
            config_path=path,
            store=store,
            fetch=fetch,
            post=post,
            verify=verify,
            flush=False,
            pacing_seconds=0,
            retry_delay_seconds=0,
        )
        # Stopped at the first 429: no second check, no second search.
        assert verified == ["b"]
        assert fetches == ["s1"]
        assert [p[:3] for p in post.posts] == ["*⏸️"[:3]]


class TestQuotaReading:
    def test_nearly_empty_allowance_pauses_before_calling(self, config, store):
        path = three_searches(config)
        reset = datetime.now(UTC) + timedelta(hours=2)

        def fetch(search, limit):
            raise AssertionError("must not search with the allowance nearly gone")

        post = Recorder()
        run(path, store, fetch, post, quota_check=lambda: reading(12, reset=reset))

        assert len(post.posts) == 1
        assert "12 of 5000 calls left" in post.posts[0]
        quota = store.load_quota()
        assert quota.paused_until == reset
        assert (quota.remaining, quota.limit) == (12, 5000)

    def test_reading_is_recorded_and_normal_runs_proceed(self, config, store):
        path = three_searches(config)
        results = run(
            path, store, lambda s, n: [item("a")], Recorder(), quota_check=lambda: reading(4000)
        )
        assert len(results) == 3
        assert store.load_quota().remaining == 4000

    def test_a_failing_quota_check_never_stops_alerts(self, config, store):
        path = three_searches(config)

        def broken():
            raise RuntimeError("analytics down")

        results = run(path, store, lambda s, n: [item("a")], Recorder(), quota_check=broken)
        assert len(results) == 3

    def test_conserve_runs_searches_half_as_often(self, config, store):
        path = three_searches(config)
        run(path, store, lambda s, n: [item("a")], Recorder())  # seed
        sixteen_ago = datetime.now(UTC) - timedelta(minutes=16)
        for name in ("s1", "s2", "s3"):
            store.mark(name, last_run_at=sixteen_ago, status="ok")

        # 16 minutes is due at a 15m interval, not at the conserving 30m one.
        results = run(
            path, store, lambda s, n: [item("a")], Recorder(), quota_check=lambda: reading(500)
        )
        assert results == []
        results = run(
            path, store, lambda s, n: [item("a")], Recorder(), quota_check=lambda: reading(4000)
        )
        assert len(results) == 3

    def test_conserve_skips_price_drop_sweeps_and_caps_aspect_checks(self, config, store):
        path = config(
            {
                "name": "s1",
                "query": "jordan",
                "interval": "15m",
                "max_results": 50,
                "price_drop_pct": 15,
                "price_drop_channel": "C0PRICEDROP",
                "price_drop_sweep_every": "12h",
                "price_drop_sweep_max_results": 500,
                "category_ids": ["261328"],
                "aspects": {"Graded": ["Yes"]},
            }
        )
        run(path, store, lambda s, n: [item("seed")], Recorder())
        store.mark("s1", last_run_at=datetime.now(UTC) - timedelta(hours=1), status="ok")

        limits: list[int] = []
        new = [item(f"n{i}") for i in range(20)]

        def fetch(search, limit):
            limits.append(limit)
            assert search.verify_aspects_budget == browse_quota.CONSERVE_VERIFY_BUDGET
            return new

        verified: list[str] = []

        def verify(item_id):
            verified.append(item_id)
            return {"Graded": ["Yes"]}

        watch_searches(
            config_path=path,
            store=store,
            fetch=fetch,
            post=Recorder(),
            verify=verify,
            quota_check=lambda: reading(500),
            flush=False,
            pacing_seconds=0,
            retry_delay_seconds=0,
        )
        assert limits == [50]  # max_results, not the 500-listing sweep
        assert len(verified) == browse_quota.CONSERVE_VERIFY_BUDGET


class TestTransientRetry:
    def test_token_blip_is_retried_once(self, config, store):
        path = config({"name": "s1", "query": "jordan", "interval": "15m"})
        attempts: list[int] = []

        def fetch(search, limit):
            attempts.append(1)
            if len(attempts) == 1:
                raise token_error()
            return [item("a")]

        post = Recorder()
        results = run(path, store, fetch, post)
        assert len(attempts) == 2
        assert results[0].seeded
        assert not any("failed" in p for p in post.posts)

    def test_persistent_failure_reports_a_short_error(self, config, store):
        path = config({"name": "s1", "query": "jordan", "interval": "15m"})
        bad = EbayApiError(
            "Error number 99400.\nReason: Bad Request\nHTTP response headers: HTTPHeaderDict(...)",
            error_id=12001,
            number=99400,
            reason="Bad Request",
            errors=[{"errorId": 12001, "message": "The call must have a valid 'q'."}],
        )

        def fetch(search, limit):
            raise bad

        post = Recorder()
        run(path, store, fetch, post)
        [summary] = post.posts
        assert "HTTP 400 · errorId 12001 · The call must have a valid 'q'." in summary
        assert "HTTPHeaderDict" not in summary

"""notify-purchases: post the unseen purchases, log everything, skip the backlog once."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from shoebox.pipelines import notify_purchases as mod
from shoebox.services import purchase_alerts as pa
from tests.test_purchase_alerts import purchase

NOW = datetime(2026, 12, 2, 18, 30, tzinfo=UTC)


class FakeTrading:
    def __init__(self, purchases, pictures=None):
        self.purchases = purchases
        self.pictures = pictures or {}
        self.days = []

    def get_purchases(self, *, days):
        self.days.append(days)
        return self.purchases

    def get_item_details(self, item_id):
        if item_id not in self.pictures:
            raise RuntimeError("GetItem failed")
        return {"picture_urls": [self.pictures[item_id]]}


class FakeLog:
    table_id = "proj.ebay.purchases_tcdb_log"

    def __init__(self, seen=(), unreadable=False):
        self.rows = [{"order_line_item_id": s, "event": "posted"} for s in seen]
        self.unreadable = unreadable
        self.ensured = 0

    def ensure_table(self):
        self.ensured += 1

    def seen_line_ids(self):
        if self.unreadable:
            raise RuntimeError("Not found: Table purchases_tcdb_log")
        return {r["order_line_item_id"] for r in self.rows}

    def append(self, rows):
        self.rows.extend(rows)

    def events(self):
        return [(r["order_line_item_id"], r["event"]) for r in self.rows]


class FakeSlack:
    def __init__(self, reject_images=False):
        self.reject_images = reject_images
        self.posts = []

    def chat_postMessage(self, **kw):
        if self.reject_images and "accessory" in kw["blocks"][0]:
            raise RuntimeError("invalid_blocks: downloading image failed")
        self.posts.append(kw)
        return {"ok": True, "ts": f"171.{len(self.posts):04d}"}


class Settings:
    class slack:
        purchases_channel = "C0PURCH"
        notify_channel = "C0NOTIFY"


def run(trading, log, slack, **kw):
    return mod.notify_purchases(
        trading=trading, log=log, slack=slack, settings=Settings, clock=lambda: NOW, **kw
    )


DELIVERED = purchase("1-1", delivered_time="2026-11-20T10:00:00.000Z")
IN_THE_MAIL = purchase("2-2", purchased_time="2026-12-01T00:00:00.000Z")
CANCELLED = purchase("3-3", order_status="Cancelled")


def test_first_run_posts_only_what_is_still_in_the_mail():
    trading = FakeTrading([DELIVERED, IN_THE_MAIL, CANCELLED], pictures={"2": "https://p/2.jpg"})
    log, slack = FakeLog(), FakeSlack()

    run(trading, log, slack)

    assert trading.days == [90]
    assert log.ensured == 1
    (post,) = slack.posts
    assert post["channel"] == "C0PURCH"
    assert post["blocks"][0]["accessory"]["image_url"] == "https://p/2.jpg"
    assert post["unfurl_links"] is False
    assert sorted(log.events()) == [("1-1", "skipped"), ("2-2", "posted"), ("3-3", "skipped")]
    posted = next(r for r in log.rows if r["event"] == "posted")
    assert (posted["slack_channel"], posted["slack_ts"]) == ("C0PURCH", "171.0001")
    reasons = {r["order_line_item_id"]: r["detail"] for r in log.rows if r["event"] == "skipped"}
    assert reasons == {"1-1": pa.SKIP_DELIVERED, "3-3": pa.SKIP_CANCELLED}


def test_later_runs_post_only_new_purchases():
    newer = purchase("4-4", purchased_time="2026-12-02T09:00:00.000Z")
    log, slack = FakeLog(seen=["1-1", "2-2", "3-3"]), FakeSlack()

    run(FakeTrading([DELIVERED, IN_THE_MAIL, CANCELLED, newer]), log, slack)

    assert [p["text"] for p in slack.posts] == [pa.purchase_text(newer)]
    assert log.events()[-1] == ("4-4", "posted")


def test_nothing_new_posts_nothing_and_never_builds_a_slack_client(monkeypatch):
    monkeypatch.setattr(mod, "commands_bot_client", lambda: pytest.fail("no client needed"))
    log = FakeLog(seen=["2-2"])
    plan = mod.notify_purchases(
        trading=FakeTrading([IN_THE_MAIL]), log=log, settings=Settings, clock=lambda: NOW
    )
    assert plan.post == [] and plan.skip == []
    assert len(log.rows) == 1


def test_a_photo_slack_cannot_fetch_is_dropped_not_the_post():
    trading = FakeTrading([IN_THE_MAIL], pictures={"2": "https://p/broken.jpg"})
    log, slack = FakeLog(seen=["9-9"]), FakeSlack(reject_images=True)

    run(trading, log, slack)

    (post,) = slack.posts
    assert "accessory" not in post["blocks"][0]
    assert log.events()[-1] == ("2-2", "posted")


def test_a_failed_post_keeps_what_already_went_out_logged():
    class FailsSecond(FakeSlack):
        def chat_postMessage(self, **kw):
            if self.posts:
                raise RuntimeError("channel_not_found")
            return super().chat_postMessage(**kw)

    first = purchase("5-5", purchased_time="2026-11-30T00:00:00.000Z")
    second = purchase("6-6", purchased_time="2026-12-01T00:00:00.000Z")
    log = FakeLog(seen=["9-9"])

    with pytest.raises(RuntimeError, match="channel_not_found"):
        run(FakeTrading([first, second]), log, FailsSecond())

    assert log.events()[-1] == ("5-5", "posted")
    assert ("6-6", "posted") not in log.events()


def test_dry_run_posts_and_writes_nothing_even_without_a_table():
    log = FakeLog(unreadable=True)
    plan = mod.notify_purchases(
        trading=FakeTrading([DELIVERED, IN_THE_MAIL]),
        log=log,
        slack=None,
        settings=Settings,
        dry_run=True,
    )
    assert [p["order_line_item_id"] for p in plan.post] == ["2-2"]
    assert log.ensured == 0 and log.rows == []


def test_channel_falls_back_to_notify_channel():
    class NoPurchasesChannel:
        class slack:
            purchases_channel = ""
            notify_channel = "C0NOTIFY"

    slack = FakeSlack()
    mod.notify_purchases(
        trading=FakeTrading([IN_THE_MAIL]),
        log=FakeLog(seen=["9-9"]),
        slack=slack,
        settings=NoPurchasesChannel,
        clock=lambda: NOW,
    )
    assert slack.posts[0]["channel"] == "C0NOTIFY"

"""Purchase to-dos: what gets posted, how a message looks, and Done / Undo clicks."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import pytest
from google.api_core.exceptions import NotFound

from shoebox.api.app import SLACK_BOT_TOKEN_ENV
from shoebox.services import purchase_alerts as pa

NOW = datetime(2026, 12, 2, 18, 30, tzinfo=UTC)


def purchase(line_id="111-1", **overrides):
    base = {
        "order_id": "04-15447-30296",
        "order_line_item_id": line_id,
        "item_id": line_id.split("-")[0],
        "title": "2005 Topps Gold #173 J.T. Snow Jr. #'d/2005",
        "seller": "cardshop",
        "order_status": "Completed",
        "quantity": "1",
        "item_price": "25.0",
        "shipping_cost": "1.25",
        "tax": "2.53",
        "order_refund_amount": "0",
        "purchased_time": "2026-11-30T02:32:09.000Z",
        "delivered_time": None,
        "view_item_url": f"https://www.ebay.com/itm/{line_id.split('-')[0]}",
    }
    return {**base, **overrides}


def test_token_env_matches_the_api():
    assert pa.COMMANDS_BOT_TOKEN_ENV == SLACK_BOT_TOKEN_ENV


class TestPlanAlerts:
    def test_seen_lines_are_never_posted_again(self):
        plan = pa.plan_alerts([purchase("1-1"), purchase("2-2")], {"1-1"})
        assert [p["order_line_item_id"] for p in plan.post] == ["2-2"]
        assert plan.skip == []

    def test_cancelled_and_refunded_are_skipped_with_a_reason(self):
        plan = pa.plan_alerts(
            [
                purchase("1-1", order_status="Cancelled", order_refund_amount="9.02"),
                purchase("2-2", order_refund_amount="4.16"),
                purchase("3-3"),
            ],
            set(),
        )
        assert [p["order_line_item_id"] for p in plan.post] == ["3-3"]
        assert [(p["order_line_item_id"], why) for p, why in plan.skip] == [
            ("1-1", pa.SKIP_CANCELLED),
            ("2-2", pa.SKIP_REFUNDED),
        ]

    def test_first_run_skips_what_has_already_arrived(self):
        delivered = purchase("1-1", delivered_time="2026-11-20T10:00:00.000Z")
        in_the_mail = purchase("2-2")
        first = pa.plan_alerts([delivered, in_the_mail], set(), first_run=True)
        assert [p["order_line_item_id"] for p in first.post] == ["2-2"]
        assert first.skip == [(delivered, pa.SKIP_DELIVERED)]
        # After that, a delivered line nobody has seen (the job was down) still posts.
        later = pa.plan_alerts([delivered], {"9-9"})
        assert later.post == [delivered]

    def test_oldest_first_and_duplicates_dropped(self):
        newer = purchase("1-1", purchased_time="2026-12-01T00:00:00.000Z")
        older = purchase("2-2", purchased_time="2026-11-01T00:00:00.000Z")
        plan = pa.plan_alerts([newer, older, dict(newer)], set())
        assert [p["order_line_item_id"] for p in plan.post] == ["2-2", "1-1"]


class TestMessage:
    def test_price_line_adds_up_what_the_card_cost(self):
        assert pa.price_line(purchase()) == (
            "*$28.78* paid · $25.00 card + $1.25 shipping + $2.53 tax"
        )
        assert pa.price_line(purchase(quantity="2", item_price="12.5", tax="0")) == (
            "*$26.25* paid · 2 × $12.50 + $1.25 shipping"
        )
        assert pa.price_line(purchase(item_price=None)) == "Price unknown"

    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            # The name sits after the number here, so it's left out of the search.
            ("2005 Topps Gold #173 J.T. Snow Jr. #'d/2005", ("Baseball", "2005", "173")),
            (
                "2013 Topps Heritage - Chrome Matt Cain #HC18 Refractor /564",
                ("Baseball", "2013", "HC18"),
            ),
            ("2026 Topps Finest #FMA-LRO Landen Roupp /75", ("Baseball", "2026", "FMA-LRO")),
            ("2020 Panini Prizm Football #301 Justin Herbert", ("Football", "2020", "301")),
        ],
    )
    def test_tcdb_search_uses_year_and_card_number(self, title, expected):
        params = parse_qs(urlparse(pa.tcdb_search_url(title)).query)
        assert (params["Type"][0], params["Year"][0], params["CardNum"][0]) == expected
        assert params["MODE"] == ["ADVANCED"]
        assert "Name" not in params or params["Name"] == [""]

    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            # Year but no number: search the year.
            ("1997 Donruss Signature AUTO Kirk Rueter", ("1997", "")),
            # Number but no year: search the number.
            ("Topps Gold #173 J.T. Snow", ("", "173")),
            # Year not at the front.
            ("Barry Bonds 1987 Topps Traded #6T Rookie", ("1987", "6T")),
            # A "/2005" serial isn't a year.
            ("Topps Gold #173 J.T. Snow #'d/2005", ("", "173")),
        ],
    )
    def test_tcdb_search_uses_whatever_the_title_has(self, title, expected):
        params = parse_qs(urlparse(pa.tcdb_search_url(title)).query, keep_blank_values=True)
        assert (params["Year"][0], params["CardNum"][0]) == expected
        assert params["MODE"] == ["ADVANCED"]

    @pytest.mark.parametrize("title", ["Kirk Rueter auto", "Lot of 5 /25 cards", ""])
    def test_blank_advanced_search_without_year_or_number(self, title):
        assert pa.tcdb_search_url(title) == "https://www.tcdb.com/AdvancedSearch.cfm"

    def test_blocks_carry_the_ref_buttons_and_photo(self):
        p = purchase(title="2010 Topps <Heritage> & Chrome #C16 Pablo Sandoval")
        section, actions = pa.purchase_blocks(p, picture_url="https://i.ebayimg.com/x.jpg")
        text = section["text"]["text"]
        assert text.startswith("*<https://www.ebay.com/itm/111|2010 Topps &lt;Heritage&gt; &amp;")
        assert "*$28.78* paid" in text and "From *cardshop*" in text
        assert "`04-15447-30296`" in text
        assert section["accessory"]["image_url"] == "https://i.ebayimg.com/x.jpg"
        assert actions["block_id"] == pa.ACTIONS_BLOCK_ID
        done, link = actions["elements"]
        assert done["action_id"] == pa.DONE_ACTION_ID
        assert pa.parse_button_ref(done["value"]) == {
            "order_line_item_id": "111-1",
            "order_id": "04-15447-30296",
            "item_id": "111",
            "title": p["title"],
        }
        assert link["action_id"] == pa.TCDB_LINK_ACTION_ID and "CardNum=C16" in link["url"]

    def test_no_photo_but_always_a_tcdb_link(self):
        (section, actions) = pa.purchase_blocks(purchase(title="Kirk Rueter auto"))
        assert "accessory" not in section
        done, link = actions["elements"]
        assert done["action_id"] == pa.DONE_ACTION_ID
        assert link["action_id"] == pa.TCDB_LINK_ACTION_ID
        assert link["url"] == pa.TCDB_ADVANCED_SEARCH_URL

    def test_done_then_undo_round_trips(self):
        blocks = pa.purchase_blocks(purchase())
        value = blocks[1]["elements"][0]["value"]

        handled = pa.handled_blocks(blocks, value=value, user_id="U0ME", at=NOW)
        assert [b.get("block_id") for b in handled] == [
            None,
            pa.STATUS_BLOCK_ID,
            pa.ACTIONS_BLOCK_ID,
        ]
        assert "Handled in TCDB by <@U0ME>" in handled[1]["elements"][0]["text"]
        undo, link = handled[2]["elements"]
        assert undo["action_id"] == pa.UNDO_ACTION_ID and undo["value"] == value
        assert link["action_id"] == pa.TCDB_LINK_ACTION_ID

        # Clicking Done twice doesn't stack status lines.
        again = pa.handled_blocks(handled, value=value, user_id="U0ME", at=NOW)
        assert sum(b.get("block_id") == pa.STATUS_BLOCK_ID for b in again) == 1

        assert pa.reopened_blocks(handled, value=value) == blocks


class FakeLog:
    def __init__(self, fail=False):
        self.fail = fail
        self.rows: list[dict] = []

    def append(self, rows):
        if self.fail:
            raise RuntimeError("BigQuery rejected rows")
        self.rows.extend(rows)


class FakeSlack:
    def __init__(self):
        self.updates: list[dict] = []
        self.ephemeral: list[dict] = []

    def chat_update(self, **kw):
        self.updates.append(kw)

    def chat_postEphemeral(self, **kw):
        self.ephemeral.append(kw)


def _payload(action_id, blocks):
    value = blocks[-1]["elements"][0]["value"]
    action = {"action_id": action_id, "value": value, "type": "button"}
    payload = {
        "type": "block_actions",
        "container": {"type": "message", "channel_id": "C0PURCH", "message_ts": "171.0001"},
        "message": {"ts": "171.0001", "blocks": blocks},
        "actions": [action],
    }
    return action, payload


class TestHandleClick:
    def test_done_logs_then_rewrites_the_message(self):
        log, slack = FakeLog(), FakeSlack()
        blocks = pa.purchase_blocks(purchase())
        action, payload = _payload(pa.DONE_ACTION_ID, blocks)

        pa.handle_click(
            action=action, payload=payload, user_id="U0ME", log=log, slack=slack, clock=lambda: NOW
        )

        (row,) = log.rows
        assert row["event"] == pa.EVENT_HANDLED
        assert row["order_line_item_id"] == "111-1"
        assert row["title"].startswith("2005 Topps Gold")
        assert (row["slack_channel"], row["slack_ts"], row["slack_user"]) == (
            "C0PURCH",
            "171.0001",
            "U0ME",
        )
        assert row["event_time"] == "2026-12-02T18:30:00.000000Z"
        (update,) = slack.updates
        assert (update["channel"], update["ts"]) == ("C0PURCH", "171.0001")
        assert any(b.get("block_id") == pa.STATUS_BLOCK_ID for b in update["blocks"])

    def test_undo_logs_reopened_and_restores_the_button(self):
        log, slack = FakeLog(), FakeSlack()
        blocks = pa.purchase_blocks(purchase())
        value = blocks[1]["elements"][0]["value"]
        handled = pa.handled_blocks(blocks, value=value, user_id="U0ME", at=NOW)
        action, payload = _payload(pa.UNDO_ACTION_ID, handled)

        pa.handle_click(
            action=action, payload=payload, user_id="U0ME", log=log, slack=slack, clock=lambda: NOW
        )

        assert [r["event"] for r in log.rows] == [pa.EVENT_REOPENED]
        assert slack.updates[0]["blocks"] == blocks

    def test_a_failed_log_write_leaves_the_message_alone(self):
        log, slack = FakeLog(fail=True), FakeSlack()
        action, payload = _payload(pa.DONE_ACTION_ID, pa.purchase_blocks(purchase()))

        pa.handle_click(action=action, payload=payload, user_id="U0ME", log=log, slack=slack)

        assert slack.updates == []
        (note,) = slack.ephemeral
        assert note["user"] == "U0ME" and "nothing changed" in note["text"]

    def test_a_click_without_a_ref_does_nothing(self):
        log, slack = FakeLog(), FakeSlack()
        action, payload = _payload(pa.DONE_ACTION_ID, pa.purchase_blocks(purchase()))
        action["value"] = "not json"
        pa.handle_click(action=action, payload=payload, user_id="U0ME", log=log, slack=slack)
        assert log.rows == [] and slack.updates == []


class FakeBQ:
    project_id = "proj"

    def __init__(self, not_found=0):
        self.not_found = not_found
        self.inserts: list[dict] = []
        self.queries: list[str] = []

    def insert_rows(self, **kw):
        if self.not_found:
            self.not_found -= 1
            raise NotFound("table not found")
        self.inserts.append(kw)

    def query_rows(self, sql):
        self.queries.append(sql)
        return [{"order_line_item_id": "1-1"}, {"order_line_item_id": 22}]


class TestPurchaseLog:
    def test_seen_ids_come_from_the_log_table(self):
        bq = FakeBQ()
        log = pa.PurchaseLog(bq, "ebay")
        assert log.seen_line_ids() == {"1-1", "22"}
        assert "`proj.ebay.purchases_tcdb_log`" in bq.queries[0]

    def test_append_retries_while_a_new_table_settles(self):
        bq, sleeps = FakeBQ(not_found=2), []
        log = pa.PurchaseLog(bq, "ebay", sleep=sleeps.append)
        log.append([{"event": "posted"}])
        assert len(bq.inserts) == 1 and len(sleeps) == 2

    def test_append_gives_up_after_the_last_attempt(self):
        log = pa.PurchaseLog(FakeBQ(not_found=5), "ebay", sleep=lambda s: None)
        with pytest.raises(NotFound):
            log.append([{"event": "posted"}])

    def test_log_rows_match_the_schema(self):
        schema = json.loads(pa.LOG_SCHEMA_PATH.read_text("utf-8"))
        row = pa.log_row(pa.EVENT_SKIPPED, purchase(), at=NOW, detail=pa.SKIP_REFUNDED)
        assert list(row) == [f["name"] for f in schema]

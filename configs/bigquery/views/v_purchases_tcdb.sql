-- Every eBay purchase line with where it stands in TCDB, from the
-- notify-purchases log (ebay.purchases_tcdb_log, one row per event; the
-- latest decides). tcdb_status:
--   handled     Done in TCDB was clicked (handled_by / status_time say who and when)
--   pending     posted to Slack (or Undo clicked) and not yet handled
--   skipped     never posted: cancelled, refunded, or delivered before alerts started
--   not posted  in purchases_current but not yet seen by notify-purchases
-- A FULL JOIN because notify-purchases reads eBay every 15 minutes while
-- purchases_current refreshes nightly, so the newest lines are only in the log.
CREATE OR REPLACE VIEW `ebay.v_purchases_tcdb` AS

WITH latest AS (
  SELECT
    *
  FROM
    `ebay.purchases_tcdb_log`
  QUALIFY
    ROW_NUMBER() OVER(PARTITION BY order_line_item_id ORDER BY event_time DESC) = 1
),
posted AS (
  SELECT
    order_line_item_id,
    MIN(event_time) AS posted_time
  FROM
    `ebay.purchases_tcdb_log`
  WHERE
    event = 'posted'
  GROUP BY
    order_line_item_id
)

SELECT
  COALESCE(p.order_line_item_id, l.order_line_item_id) AS order_line_item_id,
  COALESCE(p.order_id, l.order_id) AS order_id,
  COALESCE(p.item_id, l.item_id) AS item_id,
  COALESCE(p.title, l.title) AS title,
  p.seller,
  p.line_total,
  p.order_status,
  DATE(p.purchased_time, "America/Los_Angeles") AS purchased_date,
  DATE(p.delivered_time, "America/Los_Angeles") AS delivered_date,
  CASE l.event
    WHEN 'handled' THEN 'handled'
    WHEN 'skipped' THEN 'skipped'
    WHEN 'posted' THEN 'pending'
    WHEN 'reopened' THEN 'pending'
    ELSE 'not posted'
  END AS tcdb_status,
  DATETIME(l.event_time, "America/Los_Angeles") AS status_time,
  IF(l.event = 'handled', l.slack_user, NULL) AS handled_by,
  l.detail AS skip_reason,
  DATETIME(ps.posted_time, "America/Los_Angeles") AS posted_time,
  COALESCE(p.view_item_url, CONCAT('https://www.ebay.com/itm/', l.item_id)) AS view_item_url
FROM
  `ebay.purchases_current` p
  FULL OUTER JOIN latest l
    ON p.order_line_item_id = l.order_line_item_id
  LEFT JOIN posted ps
    ON ps.order_line_item_id = COALESCE(p.order_line_item_id, l.order_line_item_id)
;

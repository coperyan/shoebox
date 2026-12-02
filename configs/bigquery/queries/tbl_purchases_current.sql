-- Latest snapshot of every purchased line item sync-purchases has ever seen.
-- GetOrders stops returning an order 90 days after it was placed, so its last
-- snapshot here is the final word on it.
CREATE OR REPLACE TABLE `ebay.purchases_current` AS
SELECT
  *
FROM
  `ebay.purchases`
QUALIFY
  ROW_NUMBER() OVER(PARTITION BY order_line_item_id ORDER BY file_date DESC) = 1
;

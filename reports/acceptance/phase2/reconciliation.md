# Meridian — layer reconciliation (bronze -> silver -> gold)

*Run* `clean-05` · *generated* 2026-12-13T04:17:08.303806+00:00

Every row from the source CSV must be accounted for at every layer. A row may only be lost when the transformation that removes it is **named here**. Unexplained gaps fail CI.

**Status: PASS** — 25/25 checks reconcile.

## Bronze — raw landing

| dataset | rows | expectation | explanation |
|---|---:|---|---|
| customers | 99,441 | 99,441 | immutable landing zone; row count must equal the accepted CSV |
| geolocation | 1,000,163 | 1,000,163 | immutable landing zone; row count must equal the accepted CSV |
| order_items | 112,650 | 112,650 | immutable landing zone; row count must equal the accepted CSV |
| order_payments | 103,886 | 103,886 | immutable landing zone; row count must equal the accepted CSV |
| order_reviews | 99,224 | 99,224 | immutable landing zone; row count must equal the accepted CSV |
| orders | 99,441 | 99,441 | immutable landing zone; row count must equal the accepted CSV |
| products | 32,951 | 32,951 | immutable landing zone; row count must equal the accepted CSV |
| sellers | 3,095 | 3,095 | immutable landing zone; row count must equal the accepted CSV |
| category_translation | 71 | 71 | immutable landing zone; row count must equal the accepted CSV |

## Silver — cleaned, conformed, deduplicated, PII-masked

| relation | rows | expected | delta | explanation |
|---|---:|---:|---:|---|
| orders | 99,441 | 99,441 | 0 | every bronze order survives enrichment (left joins only) |
| order_items | 112,650 | 112,650 | 0 | every bronze line survives conforming (left joins only) |
| customers_persons | 96,096 | — | — | 99,441 per-order ids resolve to 96,096 people by design (MDM-lite) |
| products | 32,951 | 32,951 | 0 | one row per product; category translation is a left join |
| sellers | 3,095 | 3,095 | 0 | one row per seller |
| reviews_deduplicated | 98,673 | — | — | 99,224 survey rows collapse to one per reviewed order (547 orders had >1 review) |
| geography_states | 27 | — | — | 27 states derived from 19,010 validated zip prefixes |
| reviews_dedup_arithmetic | 98,673 | 98,673 | -551 | 551 surplus rows removed from 547 orders that carry more than one survey (98,673 reviewed orders); each order keeps the survey answered last |

## Gold — star schema

| relation | rows | expected | delta | explanation |
|---|---:|---:|---:|---|
| fact_orders | 99,441 | 99,441 | 0 | one row per order; no order is dropped (including canceled/unavailable) |
| fact_order_items | 112,650 | 112,650 | 0 | one row per order line; no line is dropped |
| dim_customer | 96,096 | 96,096 | 0 | one row per resolved person |
| dim_seller | 3,095 | 3,095 | 0 | one row per seller |
| dim_product | 32,951 | 32,951 | 0 | one row per product |
| dim_geography | 27 | 27 | 0 | one row per UF |
| dim_date | 1,461 | — | — | 1,461 calendar days (2016-01-01..2019-12-31) |
| gmv_conservation | — | — | — | GMV is preserved silver -> fact_order_items -> fact_orders rollup: 13591643.70 / 13591643.70 / 13591643.70 BRL |

## Failures

None. Every row is accounted for.

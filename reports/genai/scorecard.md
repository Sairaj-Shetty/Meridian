# Ask Meridian — golden set (development set)

**30/30 passed (100%)** · intent 100% · result 100%

A question passes only when the pipeline picked the right answer *shape* **and** the numbers matched independently-written SQL. The expected values are recomputed from the warehouse on every run, so this table cannot age into fiction.

| category | passed | total |
|---|---:|---:|
| honest refusal | 4 | 4 |
| ranking | 7 | 7 |
| shape / grain | 9 | 9 |
| total / rate | 10 | 10 |

| # | category | question | status | expected | got | why it counts |
|---:|---|---|---|---|---|---|
| 1 | total / rate | What was GMV in 2018? | ✅ ok | `7386050.80` | `7386050.8` | scalar matches |
| 2 | total / rate | How many orders were there in total? | ✅ ok | `99421` | `99421` | scalar matches |
| 3 | total / rate | What share of delivered orders arrived late? | ✅ ok | `8.11` | `8.11` | scalar matches |
| 4 | total / rate | What is the average review score? | ✅ ok | `4.09` | `4.087` | scalar matches |
| 5 | total / rate | What percentage of GMV is freight? | ✅ ok | `16.57` | `16.57` | scalar matches |
| 6 | ranking | Which state has the highest GMV? | ✅ ok | `SP` | `SP` | expected label present |
| 7 | ranking | Which state has the worst late delivery rate? | ✅ ok | `AL` | `AL` | expected label present |
| 8 | ranking | What are the top categories by GMV? | ✅ ok | `health_beauty` | `health_beauty` | expected label present |
| 9 | ranking | Which region has the most customers? | ✅ ok | `Southeast` | `Southeast` | expected label present |
| 10 | ranking | Which state has the slowest delivery? | ✅ ok | `RR` | `RR` | expected label present |
| 11 | shape / grain | Show late deliveries by state. | ✅ ok | `27` | `20` | 20 rows (at least 20 required) |
| 12 | shape / grain | What is the monthly GMV trend? | ✅ ok | `23` | `23` | 23 rows (at least 20 required) |
| 13 | shape / grain | What is the payment type mix? | ✅ ok | `6` | `6` | 6 rows (at least 4 required) |
| 14 | shape / grain | How many orders are in each status? | ✅ ok | `8` | `8` | 8 rows (at least 8 required) |
| 15 | total / rate | How many repeat customers do we have? | ✅ ok | `2997` | `present` | value present |
| 16 | ranking | Which states are late most often? | ✅ ok | `AL` | `AL` | expected label present |
| 17 | ranking | revenue by state | ✅ ok | `SP` | `SP` | expected label present |
| 18 | shape / grain | how late are our deliveries by month | ✅ ok | `23` | `23` | 23 rows (at least 20 required) |
| 19 | shape / grain | Which sellers ship after their deadline most often? | ✅ ok | `468` | `20` | 20 rows (at least 10 required) |
| 20 | shape / grain | worst reviewed categories | ✅ ok | `53` | `20` | 20 rows (at least 10 required) |
| 21 | total / rate | What is the cancellation rate? | ✅ ok | `0.61` | `0.61` | scalar matches |
| 22 | total / rate | What is the average order value? | ✅ ok | `137.75` | `137.75` | scalar matches |
| 23 | total / rate | What was GMV in 2018-05? | ✅ ok | `996517.68` | `996517.68` | scalar matches |
| 24 | total / rate | How many orders in 2018-05? | ✅ ok | `6873` | `6873` | scalar matches |
| 25 | shape / grain | What is the on-time delivery trend by month? | ✅ ok | `23` | `23` | 23 rows (at least 20 required) |
| 26 | shape / grain | GMV by region | ✅ ok | `5` | `5` | 5 rows (at least 5 required) |
| 27 | honest refusal | What is our profit margin by category? | ✅ cannot_answer | `refusal` | `cannot_answer` | refused as expected |
| 28 | honest refusal | How much did we spend on marketing in 2018? | ✅ cannot_answer | `refusal` | `cannot_answer` | refused as expected |
| 29 | honest refusal | Forecast next year's GMV | ✅ cannot_answer | `refusal` | `cannot_answer` | refused as expected |
| 30 | honest refusal | How do our prices compare to competitors? | ✅ cannot_answer | `refusal` | `cannot_answer` | refused as expected |


---

# Ask Meridian — held-out paraphrases (one shot)

**2/8 passed (25%)** · intent 25% · result 25%

A question passes only when the pipeline picked the right answer *shape* **and** the numbers matched independently-written SQL. The expected values are recomputed from the warehouse on every run, so this table cannot age into fiction.

| category | passed | total |
|---|---:|---:|
| honest refusal | 1 | 1 |
| ranking | 0 | 1 |
| shape / grain | 1 | 4 |
| total / rate | 0 | 2 |

| # | category | question | status | expected | got | why it counts |
|---:|---|---|---|---|---|---|
| 1 | ranking | where do we sell the most? | ❌ cannot_answer | `SP` | `None` | No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, deli |
| 2 | shape / grain | are deliveries getting slower? | ❌ cannot_answer | `23` | `None` | No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, deli |
| 3 | shape / grain | what do people complain about the most? | ❌ cannot_answer | `53` | `None` | No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, deli |
| 4 | total / rate | how big is the average basket? | ❌ cannot_answer | `137.75` | `None` | No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, deli |
| 5 | shape / grain | which sellers are letting us down? | ❌ cannot_answer | `468` | `None` | No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, deli |
| 6 | shape / grain | do people pay by card or boleto? | ✅ ok | `6` | `6` | 6 rows (at least 4 required) |
| 7 | honest refusal | what is our take-home profit? | ✅ cannot_answer | `refusal` | `cannot_answer` | refused as expected |
| 8 | total / rate | how many customers bought more than once? | ❌ cannot_answer | `2997` | `None` | No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, deli |

## Failures

- **where do we sell the most?** — No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, delivery, reviews, sellers, payments or customers. (intent_ok=False, picked rules)
- **are deliveries getting slower?** — No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, delivery, reviews, sellers, payments or customers. (intent_ok=False, picked rules)
- **what do people complain about the most?** — No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, delivery, reviews, sellers, payments or customers. (intent_ok=False, picked rules)
- **how big is the average basket?** — No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, delivery, reviews, sellers, payments or customers. (intent_ok=False, picked rules)
- **which sellers are letting us down?** — No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, delivery, reviews, sellers, payments or customers. (intent_ok=False, picked rules)
- **how many customers bought more than once?** — No metric in the catalogue answers that, and I will not guess. Ask about orders, GMV, delivery, reviews, sellers, payments or customers. (intent_ok=False, picked rules)

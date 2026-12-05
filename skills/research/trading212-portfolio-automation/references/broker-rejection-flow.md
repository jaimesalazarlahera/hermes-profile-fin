# Order-level broker rejection flow

## Pre-order preflight (execute_orders)

Before any buy order reaches `place_limit_order`, compute the instrument's
minimum tradable lot from the account instrument catalogue record
(`minTradeQuantity` / `min_trade_quantity`) and reject anything below it
before the broker ever sees it:

```text
min_lot = instrument_min_trade_quantity(catalog_records, order.ticker)
if min_lot is not None and order.quantity < min_lot:
    results.append({ticker, status: "REJECTED_BY_BROKER",
                    reason: f"below minimum tradable lot ({min_lot} shares)",
                    quantity, limit_price})
    continue   # no broker call for this order
```

This gate converts a never-contracted broker failure into a deterministic
row that is carried into the report's **Next actions**.

Catalogue entry with `minTradeQuantity` unset is *unknown*, not *zero*:
do not hard-block; log the miss and let the broker's rule layer be the
fallback (e.g. IWLEq_EQ `must trade at least 0.09900500` in the LIVE
account).

## PENDING_FLOOR_MISSING deferral (new)

A limit order whose candle floor cannot be resolved is never sent to the broker. When
`candles[ticker].last_close` is absent, `execute_orders` appends
`{ticker, status: "PENDING_FLOOR_MISSING", limit_price, reason: "no candle floor data available"}`
and continues. The order is re-attempted next run with freshly re-fetched candles. The
rendered report carries the row verbatim (quantity 0.0 = deferred, not placed); the run's
**Next actions** keeps it on the to-do list. This is a deliberate, non-retryable deferral —
not an error and not a retryable write failure.

## Place-limit retry contract (new evidence)

`place_limit_order` is a bounded-retry write: 4 attempts, 2s → 4s → 8s (cap 30 s),
non-JSON transport blips included (the trading212 free tier answers ordinary tool calls
with `non-JSON data`, e.g. `HTTP/1.1 400 Bad Request` with an empty body). If retries are
exhausted the order is recorded as `REJECTED_BY_BROKER` (reason = broker response), and a
4xx payload/broker-rule failure (e.g. `price too far`, `instrument can not be traded`)
non-retryable; either way the run continues with the remaining orders. A single failed
placement must never turn the whole execution into a failed run; the run reports, then moves on.

## Carry-over into the report

- Order-level `REJECTED_BY_BROKER`/`ERROR` result rows are merged into `plan.rejections`
  (dedup on ticker + reason) by `_carry_over_order_rejections`; the template renders
  `next_actions = plan.rejections[:5]`, so broker rejections are explained in **Next
  actions**, not only as muted rows under **Orders this run**.
- Uniform result shape: result `ticker` falls back to request.ticker; result `reason`
  falls back to request.arguments limit/target price.
- Pre-trade lot gate: `min_lot = instrument_min_trade_quantity(catalog_records, order.ticker)`;
  unset minimum is *unknown*, not zero — never hard-block, log the miss, let the broker rule
  layer be the fallback (IWLEq_EQ `must trade at least 0.09900500` in the LIVE account).
- Keep every one of these writes verified: a 4xx with no order id is a rejection row — never
  misreport it as a NEW order or as a run failure.
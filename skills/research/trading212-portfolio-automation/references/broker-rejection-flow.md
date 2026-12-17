# Order-level broker rejection flow

## Pre-order preflight (execute_orders)

Before any buy order reaches `place_limit_order`, resolve the instrument's
minimum tradable lot and reject anything below it before the broker ever
sees it. The resolved lot is the **broker-learned** value when known, else
the account instrument catalogue record (`minTradeQuantity` /
`min_trade_quantity`):

```text
min_lot = resolve_min_trade_quantity(order.ticker, order.isin,
                                     catalog_records, learned_min_lots)
if min_lot is not None and sent_quantity < min_lot:
    results.append({ticker, status: "REJECTED_BY_BROKER",
                    reason: f"below minimum tradable lot ({min_lot} shares)",
                    quantity: sent_quantity, limit_price})
    continue   # no broker call for this order
```

`learned_min_lots` is a persistent ISIN/ticker -> min-lot map at
`cache/trading212/min-lots-{environment}.json`. It is seeded with the
broker-enforced value for instruments whose catalogue entry is unset (e.g.
IWLEq_EQ / IE00BKBF6H24 `must trade at least 0.09933939` in LIVE) and is
**auto-learned** whenever a broker `min-quantity-exceeded` rejection arrives:
the `must trade at least <qty>` detail is parsed and persisted, so the next
run blocks that instrument before the broker. This gate converts a
never-contracted broker failure into a deterministic row carried into the
report's **Next actions**.

Catalogue entry with `minTradeQuantity` unset and no learned value is
*unknown*, not *zero*: do not hard-block on the unknown; log the miss and
let the broker's rule layer be the fallback.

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
- Pre-trade lot gate: `min_lot = resolve_min_trade_quantity(order.ticker, order.isin,
  catalog_records, learned_min_lots)` (broker-learned first, then catalogue). An unset
  catalogue minimum with no learned value is *unknown*, not zero — never hard-block on the
  unknown; the broker rule layer is the fallback. A learned min (seed or auto-learned from a
  `min-quantity-exceeded` "must trade at least <qty>" rejection) hard-blocks below it.
  Live IWLEq_EQ (IE00BKBF6H24) `must trade at least 0.09933939`.
- Keep every one of these writes verified: a 4xx with no order id is a rejection row — never
  misreport it as a NEW order or as a run failure.
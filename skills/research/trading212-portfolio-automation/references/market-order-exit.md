# Market order stop-loss exit reporting

## Rule

A stop-loss exit that sells a full position goes out as a market order (`place_market_order`).
The broker's 2xx response is the execution confirmation: the sale happened. The subsequent
read-back (`fetch_order`) is best-effort evidence only. If the read-back returns empty,
non-JSON, or an order-not-found platform quirk, **never** escalate it to an order
`ERROR`.

## Procedure

1. Detect the stop-loss breach from the collected account state (current price <= averagePrice
   * (1 - stop_loss_pct)); read each position's average fill and quantity plus the pending
   take-profit order id.
2. Cancel the breached take-profit order, then place `place_market_order` for the full position.
3. 2xx = the order was accepted and the sale executed. Picky about the response shape: an
   order id helps the report, but nothing blocks on it.
4. Read the order back for evidence. If the response is empty, non-JSON, or the order
   vanishes (already filled / not returned by the broker), record
   `STOP_LOSS_PLACED` with a note: "market order executed on broker side; position closed;
   do not retry" and continue the run.
5. Render the order line **plus** the note as plain text. Do not add a separate error
   section and do not re-deliver the run as failed.

## Report wording

- Order line: `STOP_LOSS_PLACED VUSA SELL 0.03 @ €0.00 (#)` (market orders carry no
  limit price, so €0.00 is the placeholder until a real limit lands).
- Note appended after the line: *market order executed on broker side; position closed;
  do not retry*.

## Verification probe (handy when this path regresses)

Mock the MCP session: cancel_order -> empty content, place_market_order ->
`{"id":"60956963727"}`, fetch_order -> raises UnknownWriteState. Expectations:
`STOP_LOSS_PLACED` status, note present, status never ERROR. Suggested probe lives in
`$HERMES_HOME/cache/scratch/` as a standalone script exercising `execute_stop_loss_actions`.

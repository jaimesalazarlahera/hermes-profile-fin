# Order planning catalogue gate

Catalogue cross-reference every candidate against the environment-keyed Trading 212 instrument catalogue cache
(`$HERMES_HOME/cache/trading212/instruments-{demo,live}.json`) before sizing. A candidate may be ordered
only when the catalogue yields exactly one tradable record.

Gate rule — reject deterministically, no broker call:
1. Resolve the candidate against the catalogue: the exact ticker + ISIN pair wins; an ISIN family
   (same ISIN on several settlement currencies / listing venues, e.g. VGWLd_EQ → 5 rows, IMEUa_EQ
   → 4 rows) is one tradable instrument and collapses to a single resolved row (exact ticker
   match first, then EUR settlement, then catalogue order).
2. If several DISTINCT ISINs remain behind one ticker, the candidate is ambiguous: `<ticker>: N
   instrument catalogue records match (ambiguous, rejected)` — the owner decides the share class;
   re-plan after the decision, never chain a broker call against it.
3. Require the matched record to be tradable in this account: type ETF or STOCK, EUR settlement.

Every mismatch becomes a deterministic plan rejection (`<ticker>: <reason>`):
- no record: `<ticker>: no instrument catalogue record (not tradable in this account)`
- distinct-ISIN ambiguity: `<ticker>: N instrument catalogue records match (ambiguous, rejected)`
- non-ETF/STOCK: `<ticker>: catalogue record type '<TYPE>' is not an orderable equity/ETF`
- non-EUR: `<ticker>: catalogue record is <CCY>, not EUR`

Re-check triggers: unknown tickers from the selector; broker rejections of previously catalogue-matched
instruments; any catalogue refresh (7-day (weekly) TTL). When the catalogue cannot be loaded, do not place new orders.

Re-check triggers: unknown tickers from the selector; broker rejections of previously catalogue-matched
instruments; any catalogue refresh (7-day (weekly) TTL). When the catalogue cannot be loaded, do not place new orders.
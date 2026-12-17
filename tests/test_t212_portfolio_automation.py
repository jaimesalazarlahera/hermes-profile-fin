import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from scripts.t212_portfolio_automation import (
    Candidate,
    OrderPlan,
    PlannedOrder,
    Policy,
    ProposalError,
    UnknownWriteState,
    build_order_plan,
    execute_orders,
    parse_llm_proposal,
)


def candidate(**overrides):
    values = {
        "ticker": "VWCEd_EQ",
        "isin": "IE00BK5BQT80",
        "currency": "EUR",
        "exchange": "XETRA",
        "price": 100.0,
        "allocation_pct": 0.5,
        "rationale": "broad global ETF",
    }
    values.update(overrides)
    return Candidate(**values)


def account_catalog() -> list[dict[str, object]]:
    """Small extract of the account trading catalogue (shape of the live
    instrument cache: ticker, ISIN, type, currency, name, listing id).
    """
    return [
        {
            "ticker": "VWCEd_EQ",
            "isin": "IE00BK5BQT80",
            "type": "ETF",
            "currencyCode": "EUR",
            "name": "Vanguard FTSE All-World (Acc)",
            "workingScheduleId": 166,
        },
        {
            "ticker": "VGWLd_EQ",
            "isin": "IE00B3RBWM25",
            "type": "ETF",
            "currencyCode": "EUR",
            "name": "Vanguard FTSE All-World (Dist)",
            "workingScheduleId": 166,
        },
        {
            "ticker": "VWCEa_EQ",
            "isin": "IE00027FOAR9",
            "type": "STOCK",
            "currencyCode": "EUR",
            "name": "Vanguard FTSE All-World (Acc)",
            "workingScheduleId": 166,
        },
        {
            "ticker": "VBND",
            "isin": "IE00027FOAR9",
            "type": "BOND",
            "currencyCode": "EUR",
            "name": "Vanguard Euro Investment Grade Bond",
            "workingScheduleId": 166,
        },
    ]


class PortfolioPolicyTests(unittest.TestCase):
    def test_duplicate_position_is_rejected_before_sizing(self):
        plan = build_order_plan(
            free_cash=1000,
            positions=[{"ticker": "VWCEd_EQ", "isin": "IE00BK5BQT80", "quantity": 1}],
            pending_orders=[],
            candidates=[candidate()],
            policy=Policy(),
            catalog=account_catalog(),
        )
        self.assertEqual(plan.orders, [])
        self.assertTrue(plan.rejections[0].startswith("VWCEd_EQ: duplicate exposure"))

    def test_staged_sizing_keeps_reserve_and_caps_first_tranche(self):
        plan = build_order_plan(
            free_cash=1000,
            positions=[],
            pending_orders=[],
            candidates=[candidate(allocation_pct=0.9, price=100)],
            policy=Policy(reserve_pct=0.1, first_tranche_pct=0.5, max_allocation_pct=1.0),
            catalog=account_catalog(),
        )
        self.assertEqual(len(plan.orders), 1)
        self.assertEqual(plan.orders[0].quantity, 4.5)
        self.assertEqual(plan.orders[0].notional, 450)
        self.assertEqual(plan.remaining_cash, 450)

    def test_allocation_is_capped_at_twenty_percent(self):
        plan = build_order_plan(
            free_cash=20,
            positions=[],
            pending_orders=[],
            candidates=[candidate(allocation_pct=1.0, price=1)],
            policy=Policy(),
            catalog=account_catalog(),
        )
        self.assertEqual(len(plan.orders), 1)
        self.assertEqual(plan.orders[0].notional, 3.6)

    def test_small_allocation_is_promoted_to_one_euro(self):
        plan = build_order_plan(
            free_cash=20,
            positions=[],
            pending_orders=[],
            candidates=[candidate(allocation_pct=0.01, price=100)],
            policy=Policy(),
            catalog=account_catalog(),
        )
        self.assertEqual(len(plan.orders), 1)
        self.assertEqual(plan.orders[0].quantity, 0.01)
        self.assertEqual(plan.orders[0].notional, 1.0)

    def test_pending_order_matching_is_rejected_even_without_position(self):
        plan = build_order_plan(
            free_cash=1000,
            positions=[],
            pending_orders=[{"ticker": "VWCEd_EQ", "isin": "IE00BK5BQT80", "quantity": 2}],
            candidates=[candidate()],
            policy=Policy(),
            catalog=account_catalog(),
        )
        self.assertEqual(plan.orders, [])
        self.assertIn("pending order", plan.rejections[0])


class ExecuteOrdersBrokerRejectTests(unittest.IsolatedAsyncioTestCase):
    """A rejected-by-broker order must never abort the whole run."""

    async def _run_order_with_responses(self, plan, responses, calls=None):
        if calls is None:
            calls = []

        class _Block:
            def __init__(self, text):
                self.text = text

        class _FakeResponse:
            # A single MCP tool result = one text block whose .text is the raw
            # payload (valid or invalid JSON). Exactly what the MCP server
            # streams back for a tool call.
            def __init__(self, block_text):
                self.content = [_Block(block_text)]

        async def call_tool(name, args=None):
            calls.append(name)
            return _FakeResponse(responses.pop(0))

        session = type("S", (), {})()
        session.call_tool = call_tool
        results = await execute_orders(session, plan, execute=True, candles=None)
        return calls, results

    async def test_price_too_far_rejection_records_status_and_continues(self):
        from scripts.t212_portfolio_automation import (
            OrderPlan, PlannedOrder, execute_orders,
        )

        plan = OrderPlan(
            orders=[
                PlannedOrder("VWCEd_EQ", "IE00BK5BQT80", 0.02, 153.9,
                             3.078, "broad global ETF"),
                PlannedOrder("IMEUa_EQ", "IE000MAO75G5", 0.32, 6.8152,
                             2.1809, "european core"),
            ],
            rejections=[],
            remaining_cash=100.0,
        )

        # Order 1 (VWCEd_EQ) is rejected by the broker on all four attempts
        # (each attempt a non-JSON payload). Order 2 (IMEUa_EQ) places a valid
        # order on attempt 1; its readback verifies the fill. There is no
        # per-order tradability pre-flight call.
        responses = (
            ["not-json-at-all"] * 4
            + ['{"id": 77, "status": "PENDING", "ticker": "IMEUa_EQ", "quantity": 0.32}']
            + ['{"id": 77, "status": "PENDING", "ticker": "IMEUa_EQ", "quantity": 0.32}']
        )
        calls, results = await self._run_order_with_responses(
            plan, responses, [] if False else None)
        results = results
        self.assertEqual(results[0], {
            "ticker": "VWCEd_EQ", "status": "REJECTED_BY_BROKER",
            "reason": "place_limit_order returned non-JSON data",
            "quantity": 0.02, "limit_price": 153.9,
            "diagnostic": "not-json-at-all",
        })
        self.assertEqual(results[1]["response"]["id"], 77)

    async def test_transient_write_failure_not_aborts_batch(self):
        from scripts.t212_portfolio_automation import (
            OrderPlan, PlannedOrder, execute_orders,
        )

        plan = OrderPlan(
            orders=[PlannedOrder("VWCEd_EQ", "IE00BK5BQT80", 0.02, 153.9,
                                 3.078, "buy")],
            rejections=[],
            remaining_cash=100.0,
        )

        async def fail_call_tool(name, args=None):
            raise Exception("timeout")

        session = type("S", (), {})()
        session.call_tool = fail_call_tool
        results = await execute_orders(session, plan, execute=True, candles=None)
        self.assertEqual(results[0]["status"], "ERROR")
        self.assertIn("timeout", results[0]["reason"])

    async def test_order_below_minimum_tradable_lot_is_rejected_before_broker(self):
        from scripts.t212_portfolio_automation import OrderPlan, PlannedOrder, execute_orders

        # The LIVE account tradable minimum lot for this instrument: 0.09900500
        # shares. A planned 0.05 lot must never reach the broker.
        catalog_records = [
            {
                "ticker": "IWLEq_EQ",
                "isin": "IE000MAO75G5",
                "type": "ETF",
                "currencyCode": "EUR",
                "name": "iShares Core MSCI World (Dist)",
                "workingScheduleId": 166,
                "minTradeQuantity": 0.09900500,
            },
        ]
        plan = OrderPlan(
            orders=[
                PlannedOrder("IWLEq_EQ", "IE000MAO75G5", 0.05, 10.1005,
                             3.0302, "below minimum tradable lot")
            ],
            rejections=[],
            remaining_cash=100.0,
        )

        class _Block:
            def __init__(self, text):
                self.text = text

        class _FakeResponse:
            def __init__(self, block_text):
                self.content = [_Block(block_text)]

        calls = []

        async def call_tool(name, args=None):
            calls.append(name)
            return _FakeResponse('{}')

        session = type("S", (), {})()
        session.call_tool = call_tool
        results = await execute_orders(
            session, plan, execute=True, candles=None,
            catalog_records=catalog_records,
        )

        self.assertEqual(results[0]["status"], "REJECTED_BY_BROKER")
        self.assertIn("minimum tradable lot", results[0]["reason"])
        self.assertEqual(calls, [])  # lot check happens before any broker call

    async def test_broker_non_tradable_rejection_is_persisted(self):
        from scripts.t212_portfolio_automation import OrderPlan, PlannedOrder, execute_orders

        # The broker is authoritative: a non-tradable response is recorded and
        # the ticker is persisted for later research runs.
        catalog_records = [
            {
                "ticker": "DELISTED_EQ",
                "isin": "IE0000000000",
                "type": "ETF",
                "currencyCode": "EUR",
                "name": "Sample Fund",
                "workingScheduleId": 166,
            },
        ]
        plan = OrderPlan(
            orders=[
                PlannedOrder("DELISTED_EQ", "IE0000000000", 0.02, 10.0,
                             3.0302, "delisted, USD-listed, EUR account")
            ],
            rejections=[],
            remaining_cash=100.0,
        )

        class _Block:
            def __init__(self, text):
                self.text = text

        class _FakeResponse:
            def __init__(self, block_text):
                self.content = [_Block(block_text)]

        async def call_tool(name, args=None):
            calls.append(name)
            if name == "place_limit_order":
                return _FakeResponse("Instrument can not be traded.")
            return _FakeResponse("{}")

        session = type("S", (), {})()
        session.call_tool = call_tool
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "non-tradable-live.json"
            blocked = set()
            results = await execute_orders(
                session, plan, execute=True, candles=None,
                catalog_records=catalog_records,
                non_tradable_tickers=blocked,
                non_tradable_path=path,
                non_tradable_environment="live",
            )
            self.assertEqual(json.loads(path.read_text())["tickers"], ["DELISTED_EQ"])
            self.assertEqual(blocked, {"DELISTED_EQ"})
        self.assertEqual(calls, ["place_limit_order"])
        self.assertEqual(results[0]["status"], "REJECTED_BY_BROKER")
        self.assertEqual(results[0]["reason"], "instrument cannot be traded")

    async def test_lot_within_limit_places_through_broker(self):
        from scripts.t212_portfolio_automation import OrderPlan, PlannedOrder, execute_orders

        catalog_records = [
            {
                "ticker": "VWCEd_EQ",
                "isin": "IE00BK5BQT80",
                "type": "ETF",
                "currencyCode": "EUR",
                "name": "Vanguard FTSE All-World (Dist)",
                "workingScheduleId": 166,
                "minTradeQuantity": 0.01,
            },
        ]
        plan = OrderPlan(
            orders=[PlannedOrder("VWCEd_EQ", "IE00BK5BQT80", 0.02, 153.9,
                                 3.078, "within minimum tradable lot")],
            rejections=[],
            remaining_cash=100.0,
        )

        class _Block:
            def __init__(self, text):
                self.text = text

        class _FakeResponse:
            def __init__(self, block_text):
                self.content = [_Block(block_text)]

        calls = []

        async def call_tool(name, args=None):
            calls.append(name)
            if name == "search_instrument":
                return _FakeResponse(
                    '{"ticker":"VWCEd_EQ","currencyCode":"EUR","primaryExchange":"XETRA"}'
                )
            return _FakeResponse('{"id": 99, "status": "PENDING"}')

        session = type("S", (), {})()
        session.call_tool = call_tool
        results = await execute_orders(
            session, plan, execute=True, candles=None,
            catalog_records=catalog_records,
        )

        self.assertEqual(results[0]["status"], "PLACED")
        self.assertEqual(calls, ["place_limit_order", "fetch_order"])


class NonTradableBlocklistTests(unittest.TestCase):
    def test_prompt_contains_persisted_blocklist(self):
        from scripts.t212_portfolio_automation import build_llm_prompt

        prompt = build_llm_prompt({}, {"candidates": []}, set(), {"DELISTED_EQ"})
        self.assertIn("NON-TRADABLE BLOCKLIST", prompt)
        self.assertIn("DELISTED_EQ", prompt)

    def test_blocklist_is_case_insensitive(self):
        from scripts.t212_portfolio_automation import _read_non_tradable

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blocklist.json"
            path.write_text(json.dumps({"tickers": ["delisted_eq", "  Other_EQ "]}))
            self.assertEqual(_read_non_tradable(path), {"DELISTED_EQ", "OTHER_EQ"})


class CatalogueCrossReferenceTests(unittest.TestCase):
    """Every order candidate must resolve to exactly one tradable
    catalogue record before sizing touches the broker."""

    def setUp(self):
        from scripts.t212_portfolio_automation import build_order_plan
        self.build_order_plan = build_order_plan

    def test_no_catalogue_record_is_a_deterministic_rejection(self):
        plan = self.build_order_plan(
            free_cash=1000, positions=[], pending_orders=[],
            candidates=[candidate(ticker="VWCEd_XXX", isin="IE0000000000")],
            policy=Policy(), catalog=account_catalog(),
        )
        self.assertEqual(plan.orders, [])
        self.assertTrue(
            plan.rejections[0].startswith(
                "VWCEd_XXX: no instrument catalogue record")
        )

    def test_ambiguous_catalogue_match_is_rejected_before_broker(self):
        # Two catalogue records share one ticker: the candidate must not be
        # sized for the broker when the catalogue itself is ambiguous.
        ambiguous_catalog = [
            {
                "ticker": "VWCEd_EQ",
                "isin": "IE00BK5BQT80",
                "type": "ETF",
                "currencyCode": "EUR",
                "name": "Vanguard FTSE All-World (Acc) - venue A",
                "workingScheduleId": 166,
            },
            {
                "ticker": "VWCEd_EQ",
                "isin": "IE00B3RBWM25",
                "type": "ETF",
                "currencyCode": "EUR",
                "name": "Vanguard FTSE All-World (Acc) - venue B",
                "workingScheduleId": 166,
            },
        ]
        plan = self.build_order_plan(
            free_cash=1000, positions=[], pending_orders=[],
            candidates=[candidate()],
            policy=Policy(), catalog=ambiguous_catalog,
        )
        self.assertEqual(plan.orders, [])
        self.assertTrue(
            any("ambiguous" in r for r in plan.rejections)
        )

    def test_non_orderable_record_is_rejected(self):
        catalog = [
            {
                "ticker": "VBND",
                "isin": "IE00027FOAR9",
                "type": "BOND",
                "currencyCode": "EUR",
                "name": "Vanguard Euro Investment Grade Bond",
                "workingScheduleId": 166,
            },
        ]
        plan = self.build_order_plan(
            free_cash=1000, positions=[], pending_orders=[],
            candidates=[candidate(ticker="VBND", isin="IE00027FOAR9")],
            policy=Policy(), catalog=catalog,
        )
        self.assertEqual(plan.orders, [])
        self.assertTrue(
            plan.rejections[0].startswith("VBND: catalogue record type 'BOND'")
        )

    def test_orderable_record_sized_for_broker(self):
        plan = self.build_order_plan(
            free_cash=20, positions=[], pending_orders=[],
            candidates=[candidate(ticker="VGWLd_EQ", isin="IE00B3RBWM25",
                                  price=157.0, allocation_pct=0.5)],
            policy=Policy(), catalog=account_catalog(),
        )
        self.assertEqual(len(plan.orders), 1)
        self.assertEqual(plan.orders[0].ticker, "VGWLd_EQ")
        self.assertEqual(plan.orders[0].quantity, 0.02)
        self.assertEqual(plan.orders[0].notional, 3.14)


class OrderRejectionCarryOverTests(unittest.TestCase):
    """Order-level broker rejections are carried into the plan rejection
    block so the rendered report's Next actions list the rejected orders."""

    def setUp(self):
        from scripts.t212_portfolio_automation import (
            OrderPlan, PlannedOrder, _carry_over_order_rejections,
        )
        self.OrderPlan = OrderPlan
        self._carry_over = _carry_over_order_rejections

    def test_rejected_buy_is_carried_into_next_actions(self):
        plan = self.OrderPlan(
            orders=[PlannedOrder("VGWLd_EQ", "IE00B3RBWM25", 0.02, 157.0,
                                 3.14, "distributing share")],
            rejections=[],
            remaining_cash=100.0,
        )
        results = [
            {"ticker": "VGWLd_EQ", "status": "REJECTED_BY_BROKER",
             "reason": "place_limit_order returned non-JSON data",
             "quantity": 0.02, "limit_price": 157.0},
            {"ticker": "VUSA", "status": "PLACED",
             "response": {"id": 77, "status": "FILLED"}},
        ]
        plan = self._carry_over(plan, results)
        self.assertEqual(len(plan.rejections), 1)
        self.assertIn("VGWLd_EQ: broker rejected order",
                      plan.rejections[0])

    def test_error_result_is_preserved_as_deterministic_rejection(self):
        plan = self.OrderPlan(orders=[], rejections=["existing"],
                              remaining_cash=100.0)
        results = [{"ticker": "VWCEd_EQ", "status": "ERROR",
                    "reason": "time out after 4 attempts"}]
        plan = self._carry_over(plan, results)
        self.assertTrue(any("VWCEd_EQ: broker rejected order" in r
                            for r in plan.rejections))

    def test_duplicate_rejections_are_deduplicated(self):
        plan = self.OrderPlan(orders=[], rejections=[], remaining_cash=100.0)
        results = [
            {"ticker": "VGWLd_EQ", "status": "REJECTED_BY_BROKER",
             "reason": "instrument can not be traded",
             "quantity": 0.02, "limit_price": 157.0},
            {"ticker": "VGWLd_EQ", "status": "REJECTED_BY_BROKER",
             "reason": "instrument can not be traded",
             "quantity": 0.02, "limit_price": 157.0},
        ]
        plan = self._carry_over(plan, results)
        self.assertEqual(len(plan.rejections), 1)


class DistributingSwapExchangeTests(unittest.TestCase):
    """A distributing swap must re-derive the exchange from the sibling's
    venue so candle auto-resolution targets the right listing (e.g. an
    Amsterdam resolving sibling must not keep a Xetra exchange)."""

    def test_exchange_from_ticker_venue(self):
        from scripts.t212_portfolio_automation import _exchange_from_ticker_venue
        self.assertEqual(_exchange_from_ticker_venue("IMEUa_EQ"), "XAMS")
        self.assertEqual(_exchange_from_ticker_venue("CEBZd_EQ"), "XETRA")
        self.assertEqual(_exchange_from_ticker_venue("VGWLd_EQ"), "XETRA")
        self.assertEqual(_exchange_from_ticker_venue("XYZ"), "")
        self.assertEqual(_exchange_from_ticker_venue("XYZL_EQ"), "")

    def test_swapped_sibling_gets_its_own_venue_exchange(self):
        from scripts.t212_portfolio_automation import Candidate, _validated_candidate
        catalog = [
            {"ticker": "CEBZd_EQ", "isin": "IE000MAO75G5", "type": "ETF",
             "currencyCode": "EUR", "name": "iShares Core MSCI Europe (Acc)",
             "shortName": "CEBZ"},
            {"ticker": "IMEUa_EQ", "isin": "IE00B1YZSC51", "type": "ETF",
             "currencyCode": "EUR", "name": "iShares Core MSCI Europe (Dist)",
             "shortName": "IMEU"},
        ]
        candidate = Candidate(
            ticker="CEBZd_EQ", isin="IE000MAO75G5", currency="EUR",
            exchange="XETRA", price=7.0, allocation_pct=0.5, rationale="x",
        )
        resolved, note, match_count = _validated_candidate(candidate, catalog, "EUR")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.ticker, "IMEUa_EQ")
        self.assertEqual(resolved.exchange, "XAMS")
        self.assertTrue(note.startswith("swapped"))
        self.assertEqual(match_count, 1)

    def test_non_swapped_candidate_keeps_original_exchange(self):
        from scripts.t212_portfolio_automation import Candidate, _validated_candidate
        catalog = [
            {"ticker": "VGWLd_EQ", "isin": "IE00B3RBWM25", "type": "ETF",
             "currencyCode": "EUR", "name": "Vanguard FTSE All-World (Dist)",
             "shortName": "VGWL"},
        ]
        candidate = Candidate(
            ticker="VGWLd_EQ", isin="IE00B3RBWM25", currency="EUR",
            exchange="XETRA", price=157.0, allocation_pct=0.5, rationale="x",
        )
        resolved, note, _ = _validated_candidate(candidate, catalog, "EUR")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.ticker, "VGWLd_EQ")
        self.assertEqual(resolved.exchange, "XETRA")
        self.assertEqual(note, "resolved")


class ExecuteOrdersCashGuardTests(unittest.IsolatedAsyncioTestCase):
    """Pre-trade affordability guard: an order whose notional exceeds the
    available free cash must be skipped before the broker is called, so a
    sizing/execution cash mismatch cannot surface as an
    insufficient-funds rejection."""

    async def test_unaffordable_order_skipped_without_broker_call(self):
        plan = OrderPlan(
            orders=[PlannedOrder("VWCEd_EQ", "IE00BK5BQT80", 1.0, 20.0, 20.0, "x")],
            rejections=[], remaining_cash=100.0,
        )
        catalog_records = [
            {"ticker": "VWCEd_EQ", "isin": "IE00BK5BQT80", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": 0.01},
        ]
        calls = []

        class _Block:
            def __init__(self, text):
                self.text = text

        class _FakeResponse:
            def __init__(self, text):
                self.content = [_Block(text)]

        async def call_tool(name, args=None):
            calls.append(name)
            return _FakeResponse('{"id": 99, "status": "PENDING"}')

        session = type("S", (), {})()
        session.call_tool = call_tool
        results = await execute_orders(
            session, plan, execute=True, candles=None,
            catalog_records=catalog_records, free_cash=10.0,
        )
        self.assertEqual(calls, [])  # no broker call at all
        self.assertEqual(results[0]["status"], "REJECTED_BY_BROKER")
        self.assertIn("insufficient free cash", results[0]["reason"])

    async def test_affordable_order_still_places(self):
        plan = OrderPlan(
            orders=[PlannedOrder("VWCEd_EQ", "IE00BK5BQT80", 1.0, 20.0, 20.0, "x")],
            rejections=[], remaining_cash=100.0,
        )
        catalog_records = [
            {"ticker": "VWCEd_EQ", "isin": "IE00BK5BQT80", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": 0.01},
        ]
        calls = []

        class _Block:
            def __init__(self, text):
                self.text = text

        class _FakeResponse:
            def __init__(self, text):
                self.content = [_Block(text)]

        async def call_tool(name, args=None):
            calls.append(name)
            return _FakeResponse('{"id": 99, "status": "PENDING"}')

        session = type("S", (), {})()
        session.call_tool = call_tool
        results = await execute_orders(
            session, plan, execute=True, candles=None,
            catalog_records=catalog_records, free_cash=100.0,
        )
        self.assertEqual(results[0]["status"], "PLACED")
        self.assertEqual(calls[0], "place_limit_order")


class _RespBlock:
    def __init__(self, text):
        self.text = text


class _Resp:
    def __init__(self, text):
        self.content = [_RespBlock(text)]


async def _instant_sleep(_seconds):
    return None


async def _run_execute(plan, *, catalog_records=None, learned_min_lots=None,
                      min_lots_path=None, min_order_value=1.0, candles=None,
                      place_responses=None, fetch_response='{"id": 99, "status": "PENDING"}'):
    """Run execute_orders with a scripted MCP session; returns
    (results, place_args, calls) where place_args captures each
    place_limit_order payload (so the sent/bumped quantity is assertable)."""
    place_args = []
    calls = []
    responses = list(place_responses or [])

    async def call_tool(name, args=None):
        calls.append((name, args))
        if name == "place_limit_order":
            place_args.append(args)
            if responses:
                return _Resp(responses.pop(0))
            return _Resp('{"id": 99, "status": "PENDING"}')
        if name == "fetch_order":
            return _Resp(fetch_response)
        return _Resp('{}')

    session = type("S", (), {})()
    session.call_tool = call_tool  # type: ignore[attr-defined]
    results = await execute_orders(
        session, plan, execute=True, candles=candles,
        catalog_records=catalog_records,
        learned_min_lots=learned_min_lots,
        min_lots_path=min_lots_path,
        min_order_value=min_order_value,
    )
    return results, place_args, calls


class MinLotsAndFloorTests(unittest.IsolatedAsyncioTestCase):
    """Fix 1: the pre-trade lot gate blocks sub-min orders once the minimum
    lot is known (catalogue or broker-learned). Fix 2: orders meet the EUR
    minimum order value at the price actually sent, and a price refresh
    preserves the planned order value instead of leaving a stale quantity."""

    async def test_learned_min_lot_blocks_iwleq_below_min_before_broker(self):
        # Live catalogue has IWLEq_EQ minTradeQuantity null; the broker-learned
        # min (0.09933939) must still block a 0.03 order before any broker call.
        catalog_records = [
            {"ticker": "IWLEq_EQ", "isin": "IE00BKBF6H24", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": None},
        ]
        learned = {"IE00BKBF6H24": 0.09933939, "IWLEQ_EQ": 0.09933939}
        plan = OrderPlan(
            orders=[PlannedOrder("IWLEq_EQ", "IE00BKBF6H24", 0.03, 10.07, 0.3021, "stale-price small order")],
            rejections=[], remaining_cash=100.0,
        )
        results, place_args, calls = await _run_execute(
            plan, catalog_records=catalog_records, learned_min_lots=learned)
        self.assertEqual(results[0]["status"], "REJECTED_BY_BROKER")
        self.assertIn("minimum tradable lot", results[0]["reason"])
        self.assertEqual(results[0]["quantity"], 0.03)
        self.assertEqual(calls, [])  # no broker call at all

    async def test_min_order_value_bumps_sub_euro_order_to_floor(self):
        # 0.02 >= min lot 0.01 but 0.02 x 10.0 = EUR0.20 < EUR1.0 floor:
        # must be bumped to EUR1.0 (0.10 shares) before sending.
        catalog_records = [
            {"ticker": "VWCEd_EQ", "isin": "IE00BK5BQT80", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": 0.01},
        ]
        plan = OrderPlan(
            orders=[PlannedOrder("VWCEd_EQ", "IE00BK5BQT80", 0.02, 10.0, 0.20, "sub-euro")],
            rejections=[], remaining_cash=100.0,
        )
        results, place_args, calls = await _run_execute(
            plan, catalog_records=catalog_records, min_order_value=1.0)
        self.assertEqual(results[0]["status"], "PLACED")
        self.assertAlmostEqual(place_args[0]["quantity"], 0.10)
        self.assertAlmostEqual(place_args[0]["limit_price"], 10.0)

    async def test_refresh_recompute_preserves_notional_for_stale_price(self):
        # Plan sized EUR1.0 on a stale price (33.333 -> 0.03 shares); execution
        # refreshes to the 10.07 close and must recompute the quantity from the
        # notional so the order is 0.10, not the stale 0.03.
        catalog_records = [
            {"ticker": "IWLEq_EQ", "isin": "IE00BKBF6H24", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": 0.09933939},
        ]
        plan = OrderPlan(
            orders=[PlannedOrder("IWLEq_EQ", "IE00BKBF6H24", 0.03, 33.333, 1.0, "stale price")],
            rejections=[], remaining_cash=100.0,
        )
        candles = {"IWLEq_EQ": {"candles": {"last_close": 10.07}}}
        results, place_args, calls = await _run_execute(
            plan, catalog_records=catalog_records, candles=candles)
        self.assertEqual(results[0]["status"], "PLACED")
        self.assertAlmostEqual(place_args[0]["quantity"], 0.10)
        self.assertAlmostEqual(place_args[0]["limit_price"], 10.07)

    async def test_auto_learn_parses_persists_and_gate_blocks_next_run(self):
        from scripts.t212_portfolio_automation import (
            _extract_min_quantity_error, _learn_min_lot, _read_min_lots,
            resolve_min_trade_quantity,
        )
        self.assertEqual(
            _extract_min_quantity_error('{"detail":"must trade at least 0.09933939"}'),
            0.09933939)
        self.assertIsNone(_extract_min_quantity_error("price too far"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "min-lots-live.json"
            learned: dict[str, float] = {}
            self.assertTrue(_learn_min_lot(
                learned, "IE00BKBF6H24", "IWLEq_EQ", 0.09933939, path, "live"))
            self.assertEqual(_read_min_lots(path).get("IE00BKBF6H24"), 0.09933939)
            # resolve prefers the learned value over a null catalogue entry
            self.assertEqual(
                resolve_min_trade_quantity(
                    "IWLEq_EQ", "IE00BKBF6H24",
                    [{"ticker": "IWLEq_EQ", "isin": "IE00BKBF6H24", "minTradeQuantity": None}],
                    learned), 0.09933939)

    async def test_broker_min_quantity_rejection_learns_and_next_run_blocks(self):
        from scripts.t212_portfolio_automation import OrderPlan, PlannedOrder, _read_min_lots
        # BIGMIN_EQ has an unknown catalogue lot; a 2-share EUR20 order is below
        # the broker's 5-share lot. The rejection must be learned + persisted,
        # and the next run blocks 2 < 5 before the broker.
        catalog_records = [
            {"ticker": "BIGMIN_EQ", "isin": "IE00BIGMIN01", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": None},
        ]
        plan = OrderPlan(
            orders=[PlannedOrder("BIGMIN_EQ", "IE00BIGMIN01", 2.0, 10.0, 20.0, "below large min lot")],
            rejections=[], remaining_cash=100.0,
        )
        err = "not-json must trade at least 5"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "min-lots-live.json"
            learned: dict[str, float] = {}
            # Patch retry backoff so the 4-attempt non-JSON path is instant.
            with mock.patch("asyncio.sleep", _instant_sleep):
                results, place_args, calls = await _run_execute(
                    plan, catalog_records=catalog_records, learned_min_lots=learned,
                    min_lots_path=path, place_responses=[err] * 4)
            self.assertEqual(results[0]["status"], "REJECTED_BY_BROKER")
            self.assertIn("must trade at least 5", results[0]["diagnostic"])
            self.assertEqual(learned.get("IE00BIGMIN01"), 5.0)
            self.assertEqual(_read_min_lots(path).get("IE00BIGMIN01"), 5.0)
            # Next run with the learned min: gate blocks 2 < 5 before the broker.
            plan2 = OrderPlan(
                orders=[PlannedOrder("BIGMIN_EQ", "IE00BIGMIN01", 2.0, 10.0, 20.0, "below large min lot")],
                rejections=[], remaining_cash=100.0,
            )
            results2, place_args2, calls2 = await _run_execute(
                plan2, catalog_records=catalog_records, learned_min_lots=learned)
            self.assertEqual(results2[0]["status"], "REJECTED_BY_BROKER")
            self.assertIn("minimum tradable lot", results2[0]["reason"])
            self.assertEqual(calls2, [])

    async def test_seeded_live_min_lot_blocks_iwleq(self):
        from scripts.t212_portfolio_automation import (
            OrderPlan, PlannedOrder, _min_lots_path, _read_min_lots,
        )
        home = Path(os.environ.get("HERMES_HOME", "/opt/data/profiles/fin"))
        path = _min_lots_path(home, "live")
        if not path.exists():
            self.skipTest(f"seed file not present: {path}")
        learned = _read_min_lots(path)
        self.assertEqual(learned.get("IE00BKBF6H24"), 0.09933939)
        catalog_records = [
            {"ticker": "IWLEq_EQ", "isin": "IE00BKBF6H24", "type": "ETF",
             "currencyCode": "EUR", "minTradeQuantity": None},
        ]
        plan = OrderPlan(
            orders=[PlannedOrder("IWLEq_EQ", "IE00BKBF6H24", 0.03, 10.07, 0.3021, "stale-price small order")],
            rejections=[], remaining_cash=100.0,
        )
        results, place_args, calls = await _run_execute(
            plan, catalog_records=catalog_records, learned_min_lots=learned)
        self.assertEqual(results[0]["status"], "REJECTED_BY_BROKER")
        self.assertIn("minimum tradable lot", results[0]["reason"])
        self.assertEqual(calls, [])

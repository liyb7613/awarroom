from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import httpx

from app.services import ibkr_sync
from app.services.portfolio_store import PortfolioStore

ACTIVITY_XML = """<FlexQueryResponse queryName="activity" type="AF"><FlexStatements count="1">
<FlexStatement accountId="U0000000" fromDate="20251201" toDate="20261130" period="Last365CalendarDays">
<Trades>
<Trade tradeID="1" ibOrderID="100" ibExecID="e1" symbol="NVDA" description="NVIDIA CORP" conid="4815747" buySell="BUY" quantity="6" tradePrice="146.75" ibCommission="-0.34" dateTime="20261127;101325" currency="USD" assetCategory="STK" />
<Trade tradeID="2" ibOrderID="101" ibExecID="e2" symbol="NVDA" description="NVIDIA CORP" conid="4815747" buySell="BUY" quantity="4" tradePrice="148.51" ibCommission="-0.35" dateTime="20261130;095613" currency="USD" assetCategory="STK" />
<Trade tradeID="3" ibOrderID="101" ibExecID="e3" symbol="NVDA" description="NVIDIA CORP" conid="4815747" buySell="BUY" quantity="0.0202" tradePrice="148.44" ibCommission="-0.03" dateTime="20261130;095630" currency="USD" assetCategory="STK" />
<Trade tradeID="9" ibOrderID="900" ibExecID="fx" symbol="USD.CAD" description="USD.CAD" conid="15016062" buySell="BUY" quantity="2143.69" tradePrice="1.39945" ibCommission="-2.79" dateTime="20261103;094743" currency="CAD" assetCategory="CASH" />
</Trades></FlexStatement></FlexStatements></FlexQueryResponse>"""

TODAY_XML = """<FlexQueryResponse queryName="trades" type="TCF"><FlexStatements count="1">
<FlexStatement accountId="U0000000" fromDate="20261201" toDate="20261201" period="Today"><TradeConfirms>
<TradeConfirm tradeID="4" execID="e4" orderID="102" symbol="NVDA" buySell="SELL" quantity="-10" price="157.31" commission="-0.41" dateTime="20261201;100430" currency="USD" assetCategory="STK" description="NVIDIA CORP" conid="4815747" />
<TradeConfirm tradeID="5" execID="e5" orderID="102" symbol="NVDA" buySell="SELL" quantity="-0.0202" price="157.33" commission="-0.0001" dateTime="20261201;100431" currency="USD" assetCategory="STK" description="NVIDIA CORP" conid="4815747" />
</TradeConfirms></FlexStatement></FlexStatements></FlexQueryResponse>"""

POSITIONS_XML = """<FlexQueryResponse queryName="positions" type="AF"><FlexStatements count="1">
<FlexStatement accountId="U0000000" fromDate="20261130" toDate="20261130" period="LastBusinessDay"><OpenPositions>
<OpenPosition symbol="NVDA" description="NVIDIA CORP" conid="4815747" currency="USD" position="10.0202" costBasisPrice="147.53" markPrice="152.55" reportDate="20261130" />
</OpenPositions></FlexStatement></FlexStatements></FlexQueryResponse>"""

CONFIG = {"token": "t", "queries": {"trades_today": "trades_today", "activity": "activity", "positions": "positions"}}
FILES = {"trades_today": TODAY_XML, "activity": ACTIVITY_XML, "positions": POSITIONS_XML}


def fake_fetch(token, query_id):
    return FILES[query_id]


class IbkrSyncTests(unittest.TestCase):
    def make_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return PortfolioStore(Path(directory.name) / "t.duckdb")

    def test_parse_skips_fx_and_normalizes_both_statement_kinds(self):
        activity = ibkr_sync.parse_executions(ACTIVITY_XML)
        self.assertEqual([item["ibkr_trade_id"] for item in activity], ["1", "2", "3"])
        today = ibkr_sync.parse_executions(TODAY_XML)
        self.assertEqual(today[0]["side"], "sell")
        self.assertEqual(today[0]["quantity"], Decimal("10"))
        self.assertAlmostEqual(today[0]["commission"], 0.41)
        self.assertEqual(today[0]["order_id"], "102")
        self.assertEqual(today[0]["trade_date"], "2026-12-01")
        self.assertEqual(today[0]["executed_at"].utcoffset().total_seconds(), -5 * 3600)  # US Eastern, winter

    def test_one_ledger_row_per_order_and_resync_is_a_no_op(self):
        store = self.make_store()
        first = ibkr_sync.run_sync(store, "activity", config=CONFIG, fetch=fake_fetch)
        self.assertEqual((first["new_executions"], first["updated_orders"]), (3, 2))
        again = ibkr_sync.run_sync(store, "activity", config=CONFIG, fetch=fake_fetch)
        self.assertEqual((again["new_executions"], again["updated_orders"]), (0, 0))
        trades = store.get_us_stock_trades()
        self.assertEqual(len(trades), 2)
        merged = next(trade for trade in trades if trade["trade_id"] == "ibkr-101")
        self.assertEqual(merged["quantity"], Decimal("4.0202"))
        self.assertAlmostEqual(merged["price"], (4 * 148.51 + 0.0202 * 148.44) / 4.0202, places=5)
        self.assertEqual(merged["source"], "ibkr")
        self.assertEqual(merged["stock_name"], "NVIDIA CORP")
        position = store.get_us_stock_positions()[0]
        self.assertEqual(position["quantity"], Decimal("10.0202"))

    def test_fractional_round_trip_closes_the_position_exactly(self):
        store = self.make_store()
        ibkr_sync.run_sync(store, "activity", config=CONFIG, fetch=fake_fetch)
        ibkr_sync.run_sync(store, "trades_today", config=CONFIG, fetch=fake_fetch)
        self.assertEqual(store.get_us_stock_positions(), [])
        episodes = store.get_us_stock_episodes()
        self.assertEqual(len(episodes["completed"]), 1)
        self.assertEqual(episodes["open_count"], 0)

    def test_user_reversal_and_rationale_survive_an_order_rebuild(self):
        store = self.make_store()
        ibkr_sync.run_sync(store, "activity", config=CONFIG, fetch=fake_fetch)
        store.reverse_us_stock_trade("ibkr-100", "测试撤销")
        store.import_ibkr_executions([{
            **ibkr_sync.parse_executions(ACTIVITY_XML)[0], "ibkr_trade_id": "1b", "quantity": Decimal("1"),
        }], source_query="activity")
        row = next(trade for trade in store.get_us_stock_trades() if trade["trade_id"] == "ibkr-100")
        self.assertEqual(row["status"], "reversed")
        self.assertEqual(row["quantity"], 7)

    def test_positions_reconciliation_flags_a_drift(self):
        store = self.make_store()
        ibkr_sync.run_sync(store, "positions", config=CONFIG, fetch=fake_fetch)
        drift = store.get_ibkr_reconciliation()
        self.assertFalse(drift["matched"])
        self.assertEqual(drift["differences"][0]["symbol"], "NVDA")
        ibkr_sync.run_sync(store, "activity", config=CONFIG, fetch=fake_fetch)
        matched = store.get_ibkr_reconciliation()
        self.assertTrue(matched["matched"])
        self.assertEqual(matched["report_date"], "2026-11-30")

    def test_failures_are_logged_not_raised(self):
        store = self.make_store()

        def broken(token, query_id):
            raise ibkr_sync.IbkrSyncError("令牌已失效")

        result = ibkr_sync.run_sync(store, "trades_today", config=CONFIG, fetch=broken)
        self.assertEqual(result["status"], "error")
        run = store.get_latest_ibkr_sync_runs()["trades_today"]
        self.assertEqual((run["status"], run["message"]), ("error", "令牌已失效"))

    def test_not_configured_does_nothing(self):
        store = self.make_store()
        self.assertIsNone(ibkr_sync.load_config({}))
        result = ibkr_sync.run_sync(store, "activity", config={}, fetch=fake_fetch)
        self.assertEqual(result["status"], "not_configured")
        self.assertEqual(store.get_us_stock_trades(), [])

    def test_load_config_reads_the_instance_env_file(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "ibkr.env"
        path.write_text("IBKR_FLEX_TOKEN=abc\nIBKR_FLEX_QUERY_TRADES=1\nIBKR_FLEX_QUERY_ACTIVITY=2\n", encoding="utf-8")
        config = ibkr_sync.load_config({"IBKR_FLEX_ENV_FILE": str(path)})
        self.assertEqual(config["token"], "abc")
        self.assertEqual(config["queries"], {"trades_today": "1", "activity": "2", "positions": ""})

    def test_fetch_waits_while_the_statement_is_generating(self):
        responses = iter([
            "<FlexStatementResponse><Status>Success</Status><ReferenceCode>R1</ReferenceCode></FlexStatementResponse>",
            "<FlexStatementResponse><Status>Warn</Status><ErrorCode>1019</ErrorCode>"
            "<ErrorMessage>Statement generation in progress</ErrorMessage></FlexStatementResponse>",
            ACTIVITY_XML,
        ])
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=next(responses)))
        with httpx.Client(transport=transport) as client:
            text = ibkr_sync.fetch_statement("t", "q", client=client, sleep=lambda seconds: None)
        self.assertIn("<Trades>", text)

    def test_fetch_reports_an_ibkr_rejection(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=(
            "<FlexStatementResponse><Status>Fail</Status><ErrorCode>1012</ErrorCode>"
            "<ErrorMessage>Token has expired.</ErrorMessage></FlexStatementResponse>"
        )))
        with httpx.Client(transport=transport) as client, self.assertRaises(ibkr_sync.IbkrSyncError) as raised:
            ibkr_sync.fetch_statement("t", "q", client=client, sleep=lambda seconds: None)
        self.assertIn("Token has expired", str(raised.exception))

    def test_manual_entry_accepts_fractional_shares(self):
        store = self.make_store()
        store.add_us_stock_trade(trade_date="2026-11-30", side="buy", ticker="aapl", stock_name="Apple",
                                 quantity="0.5", price="200", commission="0")
        self.assertEqual(store.get_us_stock_positions()[0]["quantity"], Decimal("0.5"))


if __name__ == "__main__":
    unittest.main()

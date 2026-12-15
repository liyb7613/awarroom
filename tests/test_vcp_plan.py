"""VCP 计划：候选 / 强弱筛选 / 暂停开新仓 / 今天突破 / 持仓第几天该卖 / 设置校验 / 邮件发送记录。"""
import json
import math
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from app.services import vcp_mailer, vcp_plan
from app.services.market_cache_store import MarketCacheStore

START = date(2026, 1, 5)
TODAY_INDEX = 140
NOW = datetime(2026, 5, 25, 20, 0, tzinfo=vcp_plan.SHANGHAI)


def _day(index: int) -> str:
    return (START + timedelta(days=index)).isoformat()


# 每只票每天按固定比例涨跌，用来排 3 个月强弱
GROWTH = {
    "600001.SH": 0.0045,  # A：第 134 天入选，第 135 天突破（持仓用）
    "600002.SH": 0.003,   # B：第 138 天入选，还没突破 → 明天可买
    "600003.SH": 0.004,   # C：第 139 天入选，今天（第 140 天）突破
    "600004.SH": -0.002,  # W：第 138 天入选，最弱 → 被筛掉
    "600005.SH": 0.0, "600006.SH": 0.001, "600007.SH": 0.002, "600008.SH": -0.001, "600009.SH": 0.0015,
}


def _close(code: str, index: int) -> float:
    return round(10 * (1 + GROWTH[code]) ** index, 4)


class _FakeMarketData:
    def __init__(self, store):
        self.market_cache = store

    def _cached_known_holidays(self):
        return {"dates": set()}

    def get_stock_research_market(self, tickers, include_history=False):
        return {"facts": {t: {"close": 11.0, "change_pct": 2.0} for t in tickers}}


class _FakePlanStore:
    def __init__(self):
        self.values = {}

    def get_text_setting(self, key, default=""):
        return self.values.get(key, default)

    def set_text_setting(self, key, value):
        self.values[key] = value


class _FakePortfolio:
    def __init__(self, positions=(), trades=(), completed=()):
        self.positions, self.trades, self.completed = list(positions), list(trades), list(completed)

    def get_portfolio(self):
        return {"positions": self.positions, "trades": self.trades}

    def get_opening_positions(self):
        return []

    def get_trade_episodes(self):
        return {"completed": self.completed}


def _buy(ticker, index, quantity=500):
    return {"status": "active", "ticker": ticker, "side": "buy", "quantity": quantity, "trade_date": _day(index),
            "occurred_at": datetime.combine(START + timedelta(days=index), datetime.min.time()),
            "execution_id": f"{ticker}-{index}", "realized_pnl": None}


class VcpPlanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MarketCacheStore(Path(self._tmp.name) / "market-cache.duckdb")
        self.store.upsert_symbols([
            {"thscode": code, "ticker": code[:6], "name": f"票{code[5]}", "exchange": "SH"} for code in GROWTH])
        bars = []
        for code in GROWTH:
            for i in range(TODAY_INDEX + 1):
                c = _close(code, i)
                bars.append({"thscode": code, "trade_date": _day(i), "open": round(c * 0.999, 4),
                             "high": round(c * 1.01, 4), "low": round(c * 0.99, 4), "close": c,
                             "volume": 1_000_000, "amount": 1_000_000 * c})
        self.store.upsert_daily_bars(bars, source="test")
        self.store.upsert_trading_calendar([_day(i) for i in range(TODAY_INDEX + 30)])
        signals = {
            134: [("600001.SH", _close("600001.SH", 134) * 1.005)],
            138: [("600002.SH", _close("600002.SH", 138) * 1.05), ("600004.SH", _close("600004.SH", 138) * 1.05)],
            139: [("600003.SH", _close("600003.SH", 139) * 1.005)],
        }
        days = []
        for i in range(TODAY_INDEX + 1):
            rows = [{"thscode": code, "score": 2, "detail": {"pivot_price": round(p, 2), "contraction_count": 2}}
                    for code, p in signals.get(i, [])]
            days.append(("vcp", _day(i), rows))
        self.store.replace_backtest_days(days)
        vcp_plan.refresh_market_snapshot(self.store, now=NOW)
        self.plan_store = _FakePlanStore()

    def tearDown(self):
        self._tmp.cleanup()

    def _build(self, portfolio=None, **settings):
        service = vcp_plan.VcpPlanService(_FakeMarketData(self.store), portfolio or _FakePortfolio(), self.plan_store)
        return service.build(now=NOW, settings={**vcp_plan.get_settings(self.plan_store), **settings})

    def test_candidates_shares_and_weak_filtered_out(self):
        with mock.patch.object(vcp_plan, "GATE_MIN_BREAKOUTS", 1):
            plan = self._build()
        self.assertEqual(plan["today"], _day(TODAY_INDEX))
        self.assertTrue(plan["gate"]["open"])
        self.assertEqual([c["ticker"] for c in plan["candidates"]], ["600002"])
        b = plan["candidates"][0]
        self.assertEqual(b["shares"], math.ceil(5000 / (b["pivot"] * 100)) * 100)
        self.assertEqual(b["days_left"], 8)  # 第 138 天入选，已经过了 2 天
        self.assertIsNone(b["stop_price"])
        self.assertEqual([c["ticker"] for c in plan["filtered_out"]], ["600004"])
        self.assertIn("3个月涨幅在全市场后20%", plan["filtered_out"][0]["reasons"])

    def test_stop_price_only_when_enabled(self):
        with mock.patch.object(vcp_plan, "GATE_MIN_BREAKOUTS", 1):
            plan = self._build(stop_enabled=True, stop_pct=8)
        b = plan["candidates"][0]
        self.assertAlmostEqual(b["stop_price"], round(b["pivot"] * 0.92, 2))

    def test_gate_closed_moves_candidates_to_watch_only(self):
        plan = self._build()  # 默认门槛 35 笔，这里一共才几笔突破
        self.assertFalse(plan["gate"]["open"])
        self.assertEqual(plan["candidates"], [])
        self.assertEqual([c["ticker"] for c in plan["paused_candidates"]], ["600002"])
        self.assertIn("当天暂停开新仓", plan["breakouts"][0]["reasons"])

    def test_today_breakout_sells_on_seventh_trading_day(self):
        with mock.patch.object(vcp_plan, "GATE_MIN_BREAKOUTS", 1):
            plan = self._build()
        self.assertEqual([b["ticker"] for b in plan["breakouts"]], ["600003"])
        c = plan["breakouts"][0]
        self.assertTrue(c["ok"])
        self.assertEqual(c["sell_day"], _day(TODAY_INDEX + 6))  # 今天算第 1 天

    def test_holding_bought_on_breakout_is_vcp_and_sells_tomorrow(self):
        portfolio = _FakePortfolio(
            positions=[{"ticker": "600001", "stock_name": "票1", "quantity": 500, "average_cost": 10.0},
                       {"ticker": "600009", "stock_name": "票9", "quantity": 200, "average_cost": 12.0}],
            trades=[_buy("600001", 135), _buy("600009", 120, 200)])
        plan = self._build(portfolio)
        held = {r["ticker"]: r for r in plan["holdings"]}
        self.assertTrue(held["600001"]["is_vcp"])
        self.assertEqual(held["600001"]["day_no"], 6)
        self.assertEqual(held["600001"]["sell_day"], plan["tomorrow"])
        self.assertEqual(held["600001"]["sell_note"], "明天收盘卖")
        self.assertFalse(held["600009"]["is_vcp"])
        self.assertEqual([r["ticker"] for r in plan["sell_tomorrow"]], ["600001"])
        self.assertAlmostEqual(plan["account"]["value"], 11.0 * 700)
        self.assertAlmostEqual(plan["account"]["pnl"], 500 * 1.0 + 200 * -1.0)

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            vcp_plan.save_settings(self.plan_store, {"enabled": "true", "recipients": "", "trade_amount": "5000", "stop_pct": "8"})
        with self.assertRaises(ValueError):
            vcp_plan.save_settings(self.plan_store, {"recipients": "not-an-email", "trade_amount": "5000", "stop_pct": "8"})
        saved = vcp_plan.save_settings(self.plan_store, {"enabled": "true", "recipients": "a@x.com；b@y.cn",
                                                         "trade_amount": "8000", "stop_enabled": "false", "stop_pct": "8"})
        self.assertEqual(saved["recipient_list"], ["a@x.com", "b@y.cn"])
        self.assertEqual(saved["trade_amount"], 8000)
        self.assertFalse(saved["stop_enabled"])

    def test_email_renders_and_send_is_logged_with_manual_cooldown(self):
        vcp_plan.save_settings(self.plan_store, {"enabled": "true", "recipients": "me@example.com",
                                                 "trade_amount": "5000", "stop_pct": "8"})
        service = vcp_plan.VcpPlanService(_FakeMarketData(self.store), _FakePortfolio(), self.plan_store)
        plan = service.build(now=NOW)
        html = vcp_mailer.render_html(plan, base_url="https://dash.example")
        self.assertIn("票2", html)
        self.assertIn("https://dash.example/vcp-plan", html)
        self.assertIn("暂停开新仓", vcp_mailer.subject_for(plan))
        self.assertIn("票2", vcp_mailer.render_text(plan))

        smtp_file = Path(self._tmp.name) / "smtp.env"
        smtp_file.write_text("SMTP_USER=notify@example.com\nSMTP_PASSWORD=x\n", encoding="utf-8")
        with mock.patch.dict("os.environ", {"VCP_SMTP_FILE": str(smtp_file)}), \
                mock.patch.object(vcp_mailer.smtplib, "SMTP_SSL") as smtp:
            result = vcp_mailer.send_plan(service, self.plan_store, manual=True, now=NOW)
            self.assertEqual(result["status"], "sent")
            sent = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
            self.assertEqual(sent["To"], "me@example.com")
            with self.assertRaises(vcp_mailer.MailError):
                vcp_mailer.send_plan(service, self.plan_store, manual=True, now=NOW + timedelta(seconds=10))
        log = vcp_plan.get_send_log(self.plan_store)
        self.assertEqual(log["last_success"]["trade_date"], _day(TODAY_INDEX))

    def test_missing_smtp_config_is_reported(self):
        vcp_plan.save_settings(self.plan_store, {"enabled": "true", "recipients": "me@example.com",
                                                 "trade_amount": "5000", "stop_pct": "8"})
        service = vcp_plan.VcpPlanService(_FakeMarketData(self.store), _FakePortfolio(), self.plan_store)
        with mock.patch.dict("os.environ", {"VCP_SMTP_FILE": str(Path(self._tmp.name) / "none.env")}):
            with self.assertRaises(vcp_mailer.MailError):
                vcp_mailer.send_plan(service, self.plan_store, manual=False, now=NOW)
        self.assertEqual(vcp_plan.get_send_log(self.plan_store)["last_attempt"]["status"], "failed")


if __name__ == "__main__":
    unittest.main()

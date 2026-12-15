from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb


SHANGHAI = ZoneInfo("Asia/Shanghai")
CENT = Decimal("0.01")
PLAN_SCOPE_LABELS = {"planned": "计划内", "unplanned": "计划外", "general": "市场记录"}


def _share_quantity(value) -> int | Decimal:
    """US share counts can be fractional (IBKR fractional shares). Whole
    numbers come back as plain ints (so templates print "10", not
    "10.000000"); fractional ones as a normalized Decimal ("0.0202")."""
    quantity = Decimal(str(value))
    if quantity == quantity.to_integral_value():
        return int(quantity)
    return quantity.normalize()


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


class PortfolioStore:
    """Personal accounts, opening positions and immutable trade evidence."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self):
        return duckdb.connect(str(self.path))

    def _initialize(self) -> None:
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS trading_accounts (
                    account_id VARCHAR PRIMARY KEY,
                    account_name VARCHAR NOT NULL,
                    broker_name VARCHAR NOT NULL,
                    is_default BOOLEAN NOT NULL,
                    is_active BOOLEAN NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trading_fee_profiles (
                    account_id VARCHAR PRIMARY KEY,
                    composite_rate_per_10k DOUBLE NOT NULL,
                    minimum_fee DOUBLE NOT NULL,
                    stamp_duty_rate_per_10k DOUBLE NOT NULL,
                    sh_transfer_rate_per_10k DOUBLE NOT NULL,
                    sz_transfer_rate_per_10k DOUBLE NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS opening_positions (
                    opening_id VARCHAR PRIMARY KEY,
                    account_id VARCHAR NOT NULL,
                    as_of_date DATE NOT NULL,
                    ticker VARCHAR NOT NULL,
                    thscode VARCHAR,
                    stock_name VARCHAR NOT NULL,
                    market VARCHAR NOT NULL,
                    quantity BIGINT NOT NULL,
                    available_quantity BIGINT NOT NULL,
                    unit_cost DOUBLE NOT NULL,
                    note VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(account_id, ticker)
                );
                CREATE TABLE IF NOT EXISTS trade_executions (
                    execution_id VARCHAR PRIMARY KEY,
                    account_id VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    occurred_at TIMESTAMPTZ NOT NULL,
                    side VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    thscode VARCHAR,
                    stock_name VARCHAR NOT NULL,
                    market VARCHAR NOT NULL,
                    quantity BIGINT NOT NULL,
                    price DOUBLE NOT NULL,
                    gross_amount DOUBLE NOT NULL,
                    composite_fee DOUBLE NOT NULL,
                    stamp_duty DOUBLE NOT NULL,
                    transfer_fee DOUBLE NOT NULL,
                    other_fee DOUBLE NOT NULL,
                    total_fee DOUBLE NOT NULL,
                    cash_effect DOUBLE NOT NULL,
                    composite_rate_per_10k DOUBLE NOT NULL,
                    minimum_fee DOUBLE NOT NULL,
                    stamp_duty_rate_per_10k DOUBLE NOT NULL,
                    transfer_rate_per_10k DOUBLE NOT NULL,
                    source_type VARCHAR NOT NULL,
                    source_event_id VARCHAR,
                    rationale VARCHAR,
                    status VARCHAR NOT NULL,
                    reversed_at TIMESTAMPTZ,
                    reversal_reason VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                -- Manually-logged 美股 trades (see the "美股手动记账" feature
                -- toggle, plan_store.FEATURE_US_STOCK) -- deliberately its own
                -- table, not folded into trade_executions: that table's fee
                -- model (composite/stamp-duty/transfer rates) and ticker
                -- format (normalize_ticker requires 6 digits) are both A股-
                -- specific, and there is no live quote source for US tickers
                -- at all, so none of get_portfolio's T+1 available_quantity
                -- tracking or opening_positions concept applies either --
                -- this is intentionally a much simpler flat ledger: one
                -- manually-entered total commission per trade, no computed
                -- fee breakdown, no same-day-buy locking, no date/timing
                -- validation (see add_us_stock_trade). ticker is free text
                -- (e.g. "AAPL"), not validated against any symbol catalog --
                -- there isn't one for US tickers in this app.
                CREATE TABLE IF NOT EXISTS us_stock_trades (
                    trade_id VARCHAR PRIMARY KEY,
                    account_id VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    occurred_at TIMESTAMPTZ NOT NULL,
                    side VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    stock_name VARCHAR NOT NULL,
                    quantity BIGINT NOT NULL,
                    price DOUBLE NOT NULL,
                    commission DOUBLE NOT NULL,
                    rationale VARCHAR,
                    status VARCHAR NOT NULL,
                    reversed_at TIMESTAMPTZ,
                    reversal_reason VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            if not connection.execute("SELECT 1 FROM trading_accounts WHERE account_id='main'").fetchone():
                connection.execute(
                    "INSERT INTO trading_accounts VALUES ('main', '主账户', '国泰海通', true, true, ?, ?)",
                    [now, now],
                )
            if not connection.execute("SELECT 1 FROM trading_fee_profiles WHERE account_id='main'").fetchone():
                connection.execute(
                    "INSERT INTO trading_fee_profiles VALUES ('main', 0.8540001, 0, 5, 0.1, 0, ?, ?)",
                    [now, now],
                )
            # ---- IBKR 自动同步 (see ibkr_sync.py) ----
            # Fractional shares (IBKR sells e.g. 0.0003 of a share) need a
            # non-integer quantity; DECIMAL keeps the ledger replay's
            # "position back to exactly 0" check exact, which a DOUBLE
            # wouldn't be.
            quantity_type = connection.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name='us_stock_trades' AND column_name='quantity'"
            ).fetchone()
            if quantity_type and quantity_type[0] == "BIGINT":
                connection.execute("ALTER TABLE us_stock_trades ALTER quantity TYPE DECIMAL(18,6)")
            # source: 'manual' (typed in) or 'ibkr' (one row per IBKR order,
            # rebuilt from ibkr_executions — trade_id is then 'ibkr-<orderID>').
            connection.execute("ALTER TABLE us_stock_trades ADD COLUMN IF NOT EXISTS source VARCHAR DEFAULT 'manual'")
            connection.execute("ALTER TABLE us_stock_trades ADD COLUMN IF NOT EXISTS external_order_id VARCHAR")
            connection.execute(
                """
                -- Raw IBKR executions, one row per IBKR tradeID, exactly as
                -- the Flex statements reported them (quantity/commission as
                -- positive magnitudes). Re-importing the same execution is a
                -- no-op, which is what makes every sync idempotent.
                CREATE TABLE IF NOT EXISTS ibkr_executions (
                    ibkr_trade_id VARCHAR PRIMARY KEY,
                    account_id VARCHAR NOT NULL,
                    order_id VARCHAR NOT NULL,
                    exec_id VARCHAR,
                    symbol VARCHAR NOT NULL,
                    description VARCHAR,
                    conid VARCHAR,
                    currency VARCHAR,
                    side VARCHAR NOT NULL,
                    quantity DECIMAL(18,6) NOT NULL,
                    price DOUBLE NOT NULL,
                    commission DOUBLE NOT NULL,
                    executed_at TIMESTAMPTZ NOT NULL,
                    trade_date DATE NOT NULL,
                    source_query VARCHAR,
                    imported_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ibkr_sync_runs (
                    run_id VARCHAR PRIMARY KEY,
                    kind VARCHAR NOT NULL,
                    started_at TIMESTAMPTZ NOT NULL,
                    finished_at TIMESTAMPTZ,
                    status VARCHAR NOT NULL,
                    message VARCHAR,
                    new_executions INTEGER,
                    updated_orders INTEGER
                );
                CREATE TABLE IF NOT EXISTS ibkr_positions_snapshot (
                    report_date DATE NOT NULL,
                    symbol VARCHAR NOT NULL,
                    description VARCHAR,
                    conid VARCHAR,
                    currency VARCHAR,
                    position DECIMAL(18,6) NOT NULL,
                    cost_basis_price DOUBLE,
                    mark_price DOUBLE,
                    fetched_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (report_date, symbol)
                );
                """
            )

    @staticmethod
    def _text(value: str | None, maximum: int) -> str:
        return re.sub(r"\s+", " ", str(value or "").strip())[:maximum]

    @staticmethod
    def _date(value: str) -> str:
        datetime.strptime(value, "%Y-%m-%d")
        return value

    @staticmethod
    def normalize_ticker(value: str) -> str:
        ticker = re.sub(r"\D", "", str(value or ""))
        if len(ticker) != 6:
            raise ValueError("股票代码必须是 6 位数字")
        return ticker

    @staticmethod
    def infer_market(ticker: str) -> str:
        if ticker.startswith(("6", "68")):
            return "SH"
        if ticker.startswith(("0", "3")):
            return "SZ"
        return "BJ"

    @staticmethod
    def _decimal(value, label: str, *, positive: bool = False) -> Decimal:
        try:
            number = Decimal(str(value or "0"))
        except InvalidOperation as exc:
            raise ValueError(f"{label}格式无效") from exc
        if number < 0 or (positive and number <= 0):
            raise ValueError(f"{label}必须{'大于 0' if positive else '不能为负数'}")
        return number

    def get_settings(self, account_id: str = "main") -> dict:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """SELECT a.account_id, a.account_name, a.broker_name,
                          f.composite_rate_per_10k, f.minimum_fee,
                          f.stamp_duty_rate_per_10k, f.sh_transfer_rate_per_10k,
                          f.sz_transfer_rate_per_10k
                   FROM trading_accounts a JOIN trading_fee_profiles f USING(account_id)
                   WHERE a.account_id = ?""",
                [account_id],
            ).fetchone()
        if not row:
            raise ValueError("账户不存在")
        keys = ("account_id", "account_name", "broker_name", "composite_rate_per_10k", "minimum_fee",
                "stamp_duty_rate_per_10k", "sh_transfer_rate_per_10k", "sz_transfer_rate_per_10k")
        return dict(zip(keys, row))

    def update_settings(self, **values) -> None:
        account_id = values.get("account_id", "main")
        account_name = self._text(values.get("account_name"), 30)
        broker_name = self._text(values.get("broker_name"), 40)
        if not account_name or not broker_name:
            raise ValueError("账户名称和券商名称不能为空")
        rates = [self._decimal(values.get(key), label) for key, label in (
            ("composite_rate_per_10k", "综合费率"), ("minimum_fee", "最低费用"),
            ("stamp_duty_rate_per_10k", "印花税率"), ("sh_transfer_rate_per_10k", "沪市过户费率"),
            ("sz_transfer_rate_per_10k", "深市过户费率"))]
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute("UPDATE trading_accounts SET account_name=?, broker_name=?, updated_at=? WHERE account_id=?",
                               [account_name, broker_name, now, account_id])
            connection.execute(
                """UPDATE trading_fee_profiles SET composite_rate_per_10k=?, minimum_fee=?,
                   stamp_duty_rate_per_10k=?, sh_transfer_rate_per_10k=?, sz_transfer_rate_per_10k=?, updated_at=?
                   WHERE account_id=?""", [*[float(item) for item in rates], now, account_id])

    def calculate_fees(self, *, account_id: str, side: str, ticker: str, quantity, price, other_fee=0) -> dict:
        side = str(side).lower()
        if side not in {"buy", "sell"}:
            raise ValueError("成交方向必须是买入或卖出")
        ticker = self.normalize_ticker(ticker)
        qty = int(quantity)
        if qty <= 0:
            raise ValueError("成交数量必须大于 0")
        unit_price = self._decimal(price, "成交价格", positive=True)
        extra = _money(self._decimal(other_fee, "其他费用"))
        settings = self.get_settings(account_id)
        if settings["broker_name"] == "待配置":
            raise ValueError("请先在系统设置中配置券商和交易费率，再登记成交")
        gross = _money(unit_price * qty)
        composite = _money(gross * Decimal(str(settings["composite_rate_per_10k"])) / Decimal("10000"))
        composite = max(composite, _money(Decimal(str(settings["minimum_fee"]))))
        stamp = _money(gross * Decimal(str(settings["stamp_duty_rate_per_10k"])) / Decimal("10000")) if side == "sell" else Decimal("0.00")
        market = self.infer_market(ticker)
        transfer_rate = settings["sh_transfer_rate_per_10k"] if market == "SH" else settings["sz_transfer_rate_per_10k"]
        transfer = _money(gross * Decimal(str(transfer_rate)) / Decimal("10000"))
        total = _money(composite + stamp + transfer + extra)
        cash = _money((-gross - total) if side == "buy" else (gross - total))
        return {"gross_amount": float(gross), "composite_fee": float(composite), "stamp_duty": float(stamp),
                "transfer_fee": float(transfer), "other_fee": float(extra), "total_fee": float(total),
                "cash_effect": float(cash), "market": market, "transfer_rate_per_10k": float(transfer_rate),
                "settings": settings}

    def add_opening_position(self, *, account_id="main", as_of_date: str, ticker: str, stock_name: str,
                             quantity, available_quantity, unit_cost, note="") -> str:
        as_of_date = self._date(as_of_date)
        ticker = self.normalize_ticker(ticker)
        name = self._text(stock_name, 40)
        qty, available = int(quantity), int(available_quantity)
        cost = self._decimal(unit_cost, "持仓成本", positive=True)
        if not name or qty <= 0 or not 0 <= available <= qty:
            raise ValueError("请填写有效的股票名称、持仓数量和可用数量")
        opening_id, now = uuid.uuid4().hex, datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM opening_positions WHERE account_id=? AND ticker=?", [account_id, ticker])
            connection.execute("INSERT INTO opening_positions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               [opening_id, account_id, as_of_date, ticker, f"{ticker}.{'SH' if self.infer_market(ticker) == 'SH' else 'SZ'}",
                                name, self.infer_market(ticker), qty, available, float(cost), self._text(note, 500), now, now])
        return opening_id

    def get_opening_positions(self, account_id: str = "main") -> list[dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """SELECT opening_id, as_of_date, ticker, stock_name, market, quantity,
                          available_quantity, unit_cost, note, updated_at
                   FROM opening_positions WHERE account_id=? ORDER BY ticker""", [account_id]
            ).fetchall()
        keys = ("opening_id", "as_of_date", "ticker", "stock_name", "market", "quantity",
                "available_quantity", "unit_cost", "note", "updated_at")
        result = []
        for raw in rows:
            item = dict(zip(keys, raw))
            item["as_of_date"] = str(item["as_of_date"])
            result.append(item)
        return result

    def add_execution(self, *, account_id="main", trade_date: str, occurred_time: str, side: str, ticker: str,
                      stock_name: str, quantity, price, other_fee=0, rationale="", source_type="manual",
                      source_event_id: str | None = None) -> str:
        trade_date = self._date(trade_date)
        side = str(side).lower()
        try:
            occurred_at = datetime.strptime(f"{trade_date} {occurred_time}", "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI)
        except ValueError as exc:
            raise ValueError("成交时间格式无效") from exc
        ticker, name = self.normalize_ticker(ticker), self._text(stock_name, 40)
        if not name:
            raise ValueError("股票名称不能为空")
        qty = int(quantity)
        price_value = self._decimal(price, "成交价格", positive=True)
        fees = self.calculate_fees(account_id=account_id, side=side, ticker=ticker, quantity=qty, price=price_value, other_fee=other_fee)
        settings, execution_id, now = fees.pop("settings"), uuid.uuid4().hex, datetime.now(SHANGHAI)
        if side == "sell":
            position = next((item for item in self.get_portfolio(account_id)["positions"] if item["ticker"] == ticker), None)
            if not position or position["quantity"] < qty:
                raise ValueError("卖出数量超过当前账面持仓，请先补录初始持仓或更早的买入成交")
            if position["available_quantity"] < qty:
                raise ValueError("卖出数量超过当前可用数量；当日买入部分受 T+1 限制")
        if source_event_id:
            with self._lock, self._connect() as connection:
                if connection.execute("SELECT 1 FROM trade_executions WHERE source_event_id=? AND status='active'", [source_event_id]).fetchone():
                    raise ValueError("这条盘中记录已经登记过正式成交")
        values = [execution_id, account_id, trade_date, occurred_at, side, ticker,
                  f"{ticker}.{'SH' if fees['market'] == 'SH' else 'SZ'}", name, fees["market"], qty, float(price_value),
                  fees["gross_amount"], fees["composite_fee"], fees["stamp_duty"], fees["transfer_fee"],
                  fees["other_fee"], fees["total_fee"], fees["cash_effect"], settings["composite_rate_per_10k"],
                  settings["minimum_fee"], settings["stamp_duty_rate_per_10k"], fees["transfer_rate_per_10k"],
                  self._text(source_type, 20) or "manual", self._text(source_event_id, 40) or None,
                  self._text(rationale, 1000), "active", None, None, now, now]
        with self._lock, self._connect() as connection:
            connection.execute(f"INSERT INTO trade_executions VALUES ({','.join(['?'] * len(values))})", values)
        return execution_id

    def reverse_execution(self, execution_id: str, reason: str) -> None:
        reason = self._text(reason, 500)
        if not reason:
            raise ValueError("请填写撤销原因")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            result = connection.execute("SELECT status FROM trade_executions WHERE execution_id=?", [execution_id]).fetchone()
            if not result or result[0] != "active":
                raise ValueError("成交不存在或已经撤销")
            connection.execute("UPDATE trade_executions SET status='reversed', reversed_at=?, reversal_reason=?, updated_at=? WHERE execution_id=?",
                               [now, reason, now, execution_id])

    def get_event_executions(self, event_ids: list[str]) -> dict[str, dict]:
        """Only 'active' executions count as an event's real formal_execution
        -- a reversed one means the trade was a mistake that got undone, not
        a real record of what happened that day, so it shouldn't make an
        event look "✓ 已登记成交" (daily_dossier.html/intraday_records.html)
        or count as the one real anchor a same-day/same-ticker note merge
        (enrich_intraday_events, merge_ticker_timeline_intraday) folds
        everything else into."""
        if not event_ids:
            return {}
        placeholders = ",".join(["?"] * len(event_ids))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"""SELECT source_event_id, execution_id, side, quantity, price, total_fee, status
                    FROM trade_executions WHERE source_event_id IN ({placeholders}) AND status='active'
                    ORDER BY created_at""", event_ids
            ).fetchall()
        result = {}
        for event_id, execution_id, side, quantity, price, total_fee, status in rows:
            result[event_id] = {"execution_id": execution_id, "side_label": "买入" if side == "buy" else "卖出",
                                "quantity": quantity, "price": price, "total_fee": total_fee, "status": status}
        return result

    def get_portfolio(self, account_id: str = "main", *, as_of_date: str | None = None, include_closed: bool = False) -> dict:
        """Reconstruct the account's state from the full ledger.

        With `as_of_date`, only openings and trades up to and including that
        date are replayed, giving the position snapshot as it stood at that
        session's close — used by historical exports, not just "now".

        With `include_closed`, fully sold-out tickers (quantity back to 0)
        stay in `positions` instead of being dropped, keeping their
        accumulated realized_pnl — used to summarize every stock ever
        traded, not just what's still held."""
        settings = self.get_settings(account_id)
        with self._lock, self._connect() as connection:
            opening_sql = """SELECT as_of_date, ticker, stock_name, market, quantity, available_quantity,
                          unit_cost, note, updated_at
                   FROM opening_positions WHERE account_id=?"""
            opening_params = [account_id]
            trade_sql = """SELECT execution_id, trade_date, occurred_at, side, ticker, stock_name, market, quantity, price,
                          gross_amount, composite_fee, stamp_duty, transfer_fee, other_fee, total_fee, cash_effect,
                          source_type, source_event_id, rationale, status, reversal_reason, created_at
                   FROM trade_executions WHERE account_id=?"""
            trade_params = [account_id]
            if as_of_date:
                opening_sql += " AND as_of_date<=?"
                opening_params.append(as_of_date)
                trade_sql += " AND trade_date<=?"
                trade_params.append(as_of_date)
            openings = connection.execute(opening_sql, opening_params).fetchall()
            trades = connection.execute(trade_sql + " ORDER BY occurred_at, created_at", trade_params).fetchall()
        positions = {}
        today = as_of_date or datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        for date_value, ticker, name, market, qty, available, cost, note, baseline_recorded_at in openings:
            positions[ticker] = {"ticker": ticker, "stock_name": name, "market": market, "quantity": int(qty),
                                 "available_quantity": int(available), "locked_quantity": int(qty) - int(available),
                                 "average_cost": float(cost), "cost_amount": float(_money(Decimal(str(cost)) * int(qty))),
                                 "opening_date": str(date_value), "note": note or "", "realized_pnl": 0.0,
                                 "_baseline_recorded_at": baseline_recorded_at}
        ledger, realized_total, fees_total = [], Decimal("0") , Decimal("0")
        keys = ("execution_id", "trade_date", "occurred_at", "side", "ticker", "stock_name", "market", "quantity", "price",
                "gross_amount", "composite_fee", "stamp_duty", "transfer_fee", "other_fee", "total_fee", "cash_effect",
                "source_type", "source_event_id", "rationale", "status", "reversal_reason", "created_at")
        for raw in trades:
            row = dict(zip(keys, raw)); row["trade_date"] = str(row["trade_date"]); row["occurred_time"] = row["occurred_at"].astimezone(SHANGHAI).strftime("%H:%M")
            row["side_label"] = "买入" if row["side"] == "buy" else "卖出"; row["realized_pnl"] = None; row["realized_pnl_pct"] = None
            if row["status"] == "active":
                position = positions.setdefault(row["ticker"], {"ticker": row["ticker"], "stock_name": row["stock_name"], "market": row["market"],
                    "quantity": 0, "available_quantity": 0, "locked_quantity": 0, "average_cost": 0.0, "cost_amount": 0.0,
                    "opening_date": None, "note": "", "realized_pnl": 0.0})
                fees_total += Decimal(str(row["total_fee"]))
                baseline_recorded_at = position.get("_baseline_recorded_at")
                if baseline_recorded_at and row["created_at"] <= baseline_recorded_at:
                    row["position_effect"] = "superseded_by_opening"
                    ledger.append(row)
                    continue
                if row["side"] == "buy":
                    new_cost = Decimal(str(position["cost_amount"])) + Decimal(str(row["gross_amount"])) + Decimal(str(row["total_fee"]))
                    position["quantity"] += int(row["quantity"])
                    if row["trade_date"] < today:
                        position["available_quantity"] += int(row["quantity"])
                    else:
                        position["locked_quantity"] += int(row["quantity"])
                    position["cost_amount"] = float(_money(new_cost)); position["average_cost"] = float(new_cost / position["quantity"])
                else:
                    basis = Decimal(str(position["average_cost"])) * int(row["quantity"])
                    realized = _money(Decimal(str(row["gross_amount"])) - Decimal(str(row["total_fee"])) - basis)
                    row["realized_pnl"] = float(realized); realized_total += realized
                    row["realized_pnl_pct"] = float(realized / basis * 100) if basis else None
                    position["realized_pnl"] = float(_money(Decimal(str(position["realized_pnl"])) + realized))
                    position["quantity"] -= int(row["quantity"]); position["available_quantity"] = max(0, position["available_quantity"] - int(row["quantity"]))
                    position["cost_amount"] = float(_money(Decimal(str(position["average_cost"])) * position["quantity"]))
                    if position["quantity"] == 0: position["average_cost"] = 0.0
                position["locked_quantity"] = max(0, position["quantity"] - position["available_quantity"])
            ledger.append(row)
        position_list = sorted(
            (item for item in positions.values() if include_closed or item["quantity"] > 0),
            key=lambda x: x["ticker"],
        )
        for item in position_list:
            item.pop("_baseline_recorded_at", None)
        ledger.reverse()
        return {"settings": settings, "positions": position_list, "trades": ledger,
                "position_count": len(position_list), "holding_cost": float(_money(sum((Decimal(str(x["cost_amount"])) for x in position_list), Decimal("0")))),
                "realized_pnl": float(_money(realized_total)), "total_fees": float(_money(fees_total)),
                "trade_count": sum(1 for item in ledger if item["status"] == "active")}

    def get_traded_tickers(self, account_id: str = "main") -> list[dict]:
        """Every ticker actually BOUGHT at least once through this app —
        still held or fully closed out — each with its cumulative realized
        P&L and its most recent BUY date (not just any trade: a ticker only
        ever sold through the app, e.g. an opening-position import later
        liquidated here, was never itself bought through the app and
        doesn't belong in a "曾经买入过" list). A ticker bought more than
        once (sold out and re-bought later) sorts/groups by the latest of
        those buys, not the first.

        Sorted by the full buy TIMESTAMP, not just the calendar date — two
        stocks both last bought "today" still need to land in the right
        order relative to each other. Sorting on the date string alone left
        same-day ties to Python's stable sort, which silently fell back to
        whatever order they arrived in (portfolio["positions"], itself
        sorted by ticker) — i.e. alphabetical by ticker, not by which was
        actually bought more recently that day."""
        portfolio = self.get_portfolio(account_id, include_closed=True)
        last_buy_at: dict[str, datetime] = {}
        last_buy_date: dict[str, str] = {}
        for row in portfolio["trades"]:
            if row["status"] != "active" or row["side"] != "buy":
                continue
            ticker = row["ticker"]
            if ticker not in last_buy_at or row["occurred_at"] > last_buy_at[ticker]:
                last_buy_at[ticker] = row["occurred_at"]
                last_buy_date[ticker] = row["trade_date"]
        items = [
            {**item, "last_buy_date": last_buy_date[item["ticker"]]}
            for item in portfolio["positions"] if item["ticker"] in last_buy_date
        ]
        items.sort(key=lambda item: last_buy_at[item["ticker"]], reverse=True)
        return items

    def get_trade_episodes(self, account_id: str = "main") -> dict:
        """Replay the ledger per ticker, in chronological order, cutting a new
        "episode" every time a position's quantity returns to exactly 0 —
        one episode = one complete round trip (open to flat), regardless of
        how many partial buys/sells happened in between. An episode's P&L is
        the sum of every sell's realized_pnl within it (already net of both
        sides' fees, via how get_portfolio computes realized_pnl).

        An opening-position import (a ticker never bought through this app,
        only carried in from the account's starting baseline) seeds its
        ticker's running quantity and episode start date from the opening
        record itself, so a later sale of it closes a real episode instead
        of looking like a sell with no matching buy.

        Positions still open (quantity never returned to 0) aren't episodes
        yet — no completed outcome to report — so they're excluded from
        `completed` and only counted in `open_count`."""
        portfolio = self.get_portfolio(account_id, include_closed=True)
        trades_by_ticker: dict[str, list[dict]] = {}
        for row in portfolio["trades"]:
            if row["status"] == "active":
                trades_by_ticker.setdefault(row["ticker"], []).append(row)
        for ticker_trades in trades_by_ticker.values():
            ticker_trades.sort(key=lambda r: (r["occurred_at"], r["execution_id"]))

        with self._lock, self._connect() as connection:
            opening_rows = connection.execute(
                "SELECT ticker, as_of_date, quantity FROM opening_positions WHERE account_id=?",
                [account_id],
            ).fetchall()
        openings = {ticker: {"as_of_date": str(as_of_date), "quantity": int(quantity)}
                    for ticker, as_of_date, quantity in opening_rows}

        completed = []
        open_count = 0
        for ticker in set(trades_by_ticker) | set(openings):
            quantity = 0
            episode_open_date = None
            episode_pnl = Decimal("0")
            # Total buy-side gross_amount within just this one episode (not
            # a date-range filter) — lets a caller compute a genuine "return
            # on capital deployed" % per episode/ticker regardless of
            # whether the buy and the close land in the same reporting
            # window. Stays 0 for an opening-position-seeded episode (never
            # bought through this app, so there's no known cost basis) —
            # callers treat 0 as "percentage not computable", not "0% return".
            episode_buy_cost = Decimal("0")
            episode_buy_qty = 0
            episode_sell_amount = Decimal("0")
            episode_sell_qty = 0
            opening = openings.get(ticker)
            if opening and opening["quantity"] > 0:
                quantity = opening["quantity"]
                episode_open_date = opening["as_of_date"]
            for trade in trades_by_ticker.get(ticker, []):
                if quantity == 0 and trade["side"] == "buy":
                    episode_open_date = trade["trade_date"]
                    episode_pnl = Decimal("0")
                    episode_buy_cost = Decimal("0")
                    episode_buy_qty = 0
                    episode_sell_amount = Decimal("0")
                    episode_sell_qty = 0
                if trade["side"] == "buy":
                    quantity += trade["quantity"]
                    if trade["gross_amount"] is not None:
                        episode_buy_cost += Decimal(str(trade["gross_amount"]))
                    episode_buy_qty += trade["quantity"]
                else:
                    quantity -= trade["quantity"]
                    if trade["realized_pnl"] is not None:
                        episode_pnl += Decimal(str(trade["realized_pnl"]))
                    if trade["gross_amount"] is not None:
                        episode_sell_amount += Decimal(str(trade["gross_amount"]))
                    episode_sell_qty += trade["quantity"]
                    if quantity == 0:
                        completed.append({
                            "ticker": ticker, "stock_name": trade["stock_name"],
                            "open_date": episode_open_date, "close_date": trade["trade_date"],
                            "pnl": float(_money(episode_pnl)), "buy_cost": float(_money(episode_buy_cost)),
                            # Average execution price on each side (an
                            # episode can be several partial buys/sells, so
                            # there's rarely one single "the buy price") --
                            # None when a side has no known quantity/cost,
                            # same "can't tell" reasoning as buy_cost above.
                            "buy_vwap": float(_money(episode_buy_cost / episode_buy_qty)) if episode_buy_qty else None,
                            "sell_vwap": float(_money(episode_sell_amount / episode_sell_qty)) if episode_sell_qty else None,
                        })
                        episode_open_date = None
                        episode_pnl = Decimal("0")
                        episode_buy_cost = Decimal("0")
                        episode_buy_qty = 0
                        episode_sell_amount = Decimal("0")
                        episode_sell_qty = 0
            if quantity > 0:
                open_count += 1
        completed.sort(key=lambda item: item["close_date"])
        return {"completed": completed, "open_count": open_count}

    def get_ticker_chart_markers(self, ticker: str, account_id: str = "main") -> dict:
        """Buy/sell executions and current cost basis for one ticker, shaped for
        plotting directly onto its K-line chart (markers + a cost price line)."""
        ticker = self.normalize_ticker(ticker)
        portfolio = self.get_portfolio(account_id)
        executions = [
            {"trade_date": item["trade_date"], "side": item["side"], "quantity": item["quantity"],
             "price": item["price"], "amount": item["gross_amount"],
             "occurred_at": item["occurred_at"].isoformat(), "occurred_time": item["occurred_time"],
             # Real wall-clock moment the trade was actually registered --
             # lets a caller merging this with other decision-journal
             # entries (see _ticker_timeline) sort by "what really happened
             # most recently" rather than by trade_date/occurred_at, which
             # (like a note's own occurred_at) is a business-day attribution
             # a late/backfilled entry can lag behind.
             "created_at": item["created_at"].astimezone(SHANGHAI).isoformat(),
             "source_event_id": item["source_event_id"]}
            for item in portfolio["trades"] if item["ticker"] == ticker and item["status"] == "active"
        ]
        executions.sort(key=lambda item: item["trade_date"])
        position = next((item for item in portfolio["positions"] if item["ticker"] == ticker), None)
        return {
            "executions": executions,
            "average_cost": position["average_cost"] if position else None,
            "quantity": position["quantity"] if position else None,
        }

    def get_trade_day_summary(self, trade_date: str, account_id: str = "main") -> dict:
        """Aggregate the immutable execution ledger into one daily card per stock."""
        trade_date = self._date(trade_date)
        portfolio = self.get_portfolio(account_id)
        day_trades = [
            item for item in portfolio["trades"]
            if item["trade_date"] == trade_date and item["status"] == "active"
        ]
        source_ids = [item["source_event_id"] for item in day_trades if item.get("source_event_id")]
        with self._lock, self._connect() as connection:
            planned_tickers = {
                str(row[0]) for row in connection.execute(
                    "SELECT ticker FROM daily_watchlist_items WHERE trade_date=? AND ticker IS NOT NULL",
                    [trade_date],
                ).fetchall()
            }
            event_scopes = {}
            event_content = {}
            if source_ids:
                placeholders = ",".join(["?"] * len(source_ids))
                rows = connection.execute(
                    f"""SELECT event_id, plan_scope, content, system_note
                        FROM intraday_decision_events WHERE event_id IN ({placeholders})""",
                    source_ids,
                ).fetchall()
                event_scopes = {str(row[0]): str(row[1] or "general") for row in rows}
                event_content = {str(row[0]): str(row[2] or row[3] or "") for row in rows}

        current_positions = {item["ticker"]: item for item in portfolio["positions"]}
        groups: dict[str, dict] = {}
        for trade in sorted(day_trades, key=lambda item: (item["occurred_at"], item["execution_id"])):
            ticker = trade["ticker"]
            group = groups.setdefault(ticker, {
                "ticker": ticker,
                "stock_name": trade["stock_name"],
                "market": trade["market"],
                "executions": [],
                "buy_count": 0,
                "sell_count": 0,
                "buy_quantity": 0,
                "sell_quantity": 0,
                "buy_amount": Decimal("0"),
                "sell_amount": Decimal("0"),
                "fees": Decimal("0"),
                "realized_pnl": Decimal("0"),
                "sell_cost_basis": Decimal("0"),
                "has_realized_pnl": False,
                "scope_values": set(),
                "first_time": trade["occurred_time"],
            })
            source_id = trade.get("source_event_id")
            scope = event_scopes.get(source_id) if source_id else None
            if not scope:
                scope = "planned" if ticker in planned_tickers else "unplanned"
            group["scope_values"].add(scope)
            trade_view = dict(trade)
            trade_view["plan_scope"] = scope
            trade_view["plan_scope_label"] = PLAN_SCOPE_LABELS.get(scope, "市场记录")
            trade_view["linked_note"] = event_content.get(source_id, "") if source_id else ""
            group["executions"].append(trade_view)
            group["fees"] += Decimal(str(trade["total_fee"]))
            if trade["side"] == "buy":
                group["buy_count"] += 1
                group["buy_quantity"] += int(trade["quantity"])
                group["buy_amount"] += Decimal(str(trade["gross_amount"]))
            else:
                group["sell_count"] += 1
                group["sell_quantity"] += int(trade["quantity"])
                group["sell_amount"] += Decimal(str(trade["gross_amount"]))
                if trade.get("realized_pnl") is not None:
                    realized = Decimal(str(trade["realized_pnl"]))
                    group["realized_pnl"] += realized
                    # Back out the cost basis get_portfolio used for this sell
                    # (gross - fee - realized == basis, from how realized was
                    # derived there) instead of re-deriving it from position
                    # state here -- keeps a single source of truth for the
                    # per-trade math and lets multiple sells on the same day
                    # roll up into one weighted-by-basis percentage, not an
                    # average of percentages.
                    group["sell_cost_basis"] += (
                        Decimal(str(trade["gross_amount"])) - Decimal(str(trade["total_fee"])) - realized
                    )
                    group["has_realized_pnl"] = True

        items = []
        for group in groups.values():
            buy_qty, sell_qty = group["buy_quantity"], group["sell_quantity"]
            scopes = group.pop("scope_values")
            if scopes == {"planned"}:
                plan_scope = "planned"
            elif "unplanned" in scopes:
                plan_scope = "unplanned"
            else:
                plan_scope = "mixed"
            realized_pnl_pct = (
                float(group["realized_pnl"] / group["sell_cost_basis"] * 100)
                if group["has_realized_pnl"] and group["sell_cost_basis"] else None
            )
            group.update({
                "action_label": "买卖" if group["buy_count"] and group["sell_count"] else "买入" if group["buy_count"] else "卖出",
                "plan_scope": plan_scope,
                "plan_scope_label": {"planned": "计划内", "unplanned": "计划外", "mixed": "混合来源"}[plan_scope],
                "buy_vwap": float(group["buy_amount"] / buy_qty) if buy_qty else None,
                "sell_vwap": float(group["sell_amount"] / sell_qty) if sell_qty else None,
                "fees": float(_money(group["fees"])),
                "realized_pnl": float(_money(group["realized_pnl"])) if group["has_realized_pnl"] else None,
                "realized_pnl_pct": realized_pnl_pct,
                "execution_count": len(group["executions"]),
                "current_position": current_positions.get(group["ticker"]),
            })
            group.pop("buy_amount")
            group.pop("sell_amount")
            group.pop("sell_cost_basis")
            group.pop("has_realized_pnl")
            items.append(group)
        items.sort(key=lambda item: (item["first_time"], item["ticker"]))
        return {
            "trade_date": trade_date,
            "items": items,
            "execution_count": len(day_trades),
            "stock_count": len(items),
            "buy_count": sum(item["buy_count"] for item in items),
            "sell_count": sum(item["sell_count"] for item in items),
            "total_fees": float(_money(sum((Decimal(str(item["fees"])) for item in items), Decimal("0")))),
            "realized_pnl": float(_money(sum((Decimal(str(item["realized_pnl"])) for item in items if item["realized_pnl"] is not None), Decimal("0")))),
        }

    # ---- 美股手动记账 (see us_stock_trades' own schema comment) ----
    # Deliberately its own smaller family of methods, not layered onto the
    # A股 ones above via a market parameter -- the A股 methods' shared
    # plumbing (get_portfolio's T+1 available_quantity tracking,
    # opening_positions, calculate_fees' rate model, plan_scope sourced from
    # daily_watchlist_items/intraday_decision_events) is either meaningless
    # or outright wrong for a US trade, so bolting US support onto it would
    # mean threading a market check through nearly every line of that logic
    # for a currency this app otherwise never touches. A flat, independent
    # ledger replay is simpler and safer here.

    def add_us_stock_trade(
        self, *, account_id="main", trade_date: str, side: str, ticker: str, stock_name: str,
        quantity, price, commission=0, rationale="",
    ) -> str:
        """No date/timing validation at all (unlike add_execution) -- this is
        a plain backfill/bookkeeping tool for trades that already happened,
        not a same-day order-entry flow, and there is no US market-hours or
        holiday calendar in this app to validate against anyway. The one
        check kept is quantity sanity (can't sell more than currently
        held) -- that catches real typos regardless of market, the same
        reason add_execution keeps its own equivalent check."""
        trade_date = self._date(trade_date)
        side = str(side).lower()
        if side not in {"buy", "sell"}:
            raise ValueError("成交方向必须是买入或卖出")
        ticker = self._text(ticker, 20).upper()
        name = self._text(stock_name, 60)
        if not ticker or not name:
            raise ValueError("股票代码和名称不能为空")
        qty = _share_quantity(self._decimal(quantity, "成交数量", positive=True).quantize(Decimal("0.000001")))
        if qty <= 0:
            raise ValueError("成交数量必须大于 0")
        price_value = self._decimal(price, "成交价格", positive=True)
        commission_value = _money(self._decimal(commission, "手续费"))
        if side == "sell":
            position = next((item for item in self.get_us_stock_positions(account_id) if item["ticker"] == ticker), None)
            if not position or position["quantity"] < qty:
                raise ValueError("卖出数量超过当前账面持仓")
        trade_id, now = uuid.uuid4().hex, datetime.now(SHANGHAI)
        # occurred_at has no real intraday meaning here (no time-of-day is
        # captured from the user) -- set to trade_date's own midnight, purely
        # so this table's own chronological replay (get_us_stock_episodes)
        # has a stable, real timestamp to sort same-day trades by (insertion
        # order, via created_at, breaks the tie for two trades entered
        # backdated to the same day in an order that matters).
        occurred_at = datetime.strptime(trade_date, "%Y-%m-%d").replace(tzinfo=SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO us_stock_trades
                       (trade_id, account_id, trade_date, occurred_at, side, ticker, stock_name, quantity, price,
                        commission, rationale, status, reversed_at, reversal_reason, created_at, updated_at, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, NULL, ?, ?, 'manual')""",
                [trade_id, account_id, trade_date, occurred_at, side, ticker, name, Decimal(str(qty)),
                 float(price_value), float(commission_value), self._text(rationale, 1000), now, now],
            )
        return trade_id

    def reverse_us_stock_trade(self, trade_id: str, reason: str) -> None:
        reason = self._text(reason, 500)
        if not reason:
            raise ValueError("请填写撤销原因")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            result = connection.execute("SELECT status FROM us_stock_trades WHERE trade_id=?", [trade_id]).fetchone()
            if not result or result[0] != "active":
                raise ValueError("成交不存在或已经撤销")
            connection.execute(
                "UPDATE us_stock_trades SET status='reversed', reversed_at=?, reversal_reason=?, updated_at=? WHERE trade_id=?",
                [now, reason, now, trade_id],
            )

    def _get_us_stock_trades_raw(self, account_id: str) -> list[dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """SELECT trade_id, trade_date, occurred_at, side, ticker, stock_name, quantity, price,
                          commission, rationale, status, created_at, reversal_reason, COALESCE(source, 'manual')
                   FROM us_stock_trades WHERE account_id=? ORDER BY occurred_at, created_at""",
                [account_id],
            ).fetchall()
        keys = ("trade_id", "trade_date", "occurred_at", "side", "ticker", "stock_name", "quantity", "price",
                "commission", "rationale", "status", "created_at", "reversal_reason", "source")
        trades = []
        for raw in rows:
            row = dict(zip(keys, raw))
            row["trade_date"] = str(row["trade_date"])
            row["quantity"] = _share_quantity(row["quantity"])
            row["gross_amount"] = float(_money(Decimal(str(row["price"])) * row["quantity"]))
            trades.append(row)
        return trades

    def get_us_stock_trades(self, account_id: str = "main") -> list[dict]:
        """Full ledger, most recent first -- for the 成交账本 ledger view.
        Realized P&L per sell is computed via the same running-average-cost
        replay get_us_stock_positions does, not stored on the row itself."""
        trades = self._get_us_stock_trades_raw(account_id)
        positions: dict[str, dict] = {}
        for trade in trades:
            trade["side_label"] = "买入" if trade["side"] == "buy" else "卖出"
            trade["realized_pnl"] = None
            trade["realized_pnl_pct"] = None
            if trade["status"] != "active":
                continue
            ticker = trade["ticker"]
            position = positions.setdefault(ticker, {"quantity": 0, "average_cost": 0.0, "cost_amount": 0.0})
            if trade["side"] == "buy":
                new_cost = Decimal(str(position["cost_amount"])) + Decimal(str(trade["gross_amount"])) + Decimal(str(trade["commission"]))
                position["quantity"] += trade["quantity"]
                position["cost_amount"] = float(_money(new_cost))
                position["average_cost"] = float(new_cost / position["quantity"]) if position["quantity"] else 0.0
            else:
                basis = Decimal(str(position["average_cost"])) * trade["quantity"]
                realized = _money(Decimal(str(trade["gross_amount"])) - Decimal(str(trade["commission"])) - basis)
                trade["realized_pnl"] = float(realized)
                trade["realized_pnl_pct"] = float(realized / basis * 100) if basis else None
                position["quantity"] -= trade["quantity"]
                position["cost_amount"] = float(_money(Decimal(str(position["average_cost"])) * position["quantity"]))
                if position["quantity"] == 0:
                    position["average_cost"] = 0.0
        trades.reverse()
        return trades

    def get_us_stock_positions(self, account_id: str = "main", *, as_of_date: str | None = None) -> list[dict]:
        """Current holdings by cost basis only -- there is no live US quote
        source in this app, so unlike get_portfolio there is no market
        value / unrealized P&L here at all, only what was actually paid.

        With `as_of_date`, only trades up to and including that date are
        replayed -- same idea as get_portfolio's own as_of_date, for the
        daily dossier PDF's 收盘后持仓状况 section: showing TODAY's US
        holdings on a PAST archive day's report would silently misattribute
        whatever was bought/sold since then to a day that hadn't seen it."""
        trades = self._get_us_stock_trades_raw(account_id)
        if as_of_date:
            trades = [trade for trade in trades if trade["trade_date"] <= as_of_date]
        positions: dict[str, dict] = {}
        for trade in trades:
            if trade["status"] != "active":
                continue
            ticker = trade["ticker"]
            position = positions.setdefault(ticker, {
                "ticker": ticker, "stock_name": trade["stock_name"], "quantity": 0,
                "average_cost": 0.0, "cost_amount": 0.0, "realized_pnl": 0.0,
            })
            position["stock_name"] = trade["stock_name"]
            if trade["side"] == "buy":
                new_cost = Decimal(str(position["cost_amount"])) + Decimal(str(trade["gross_amount"])) + Decimal(str(trade["commission"]))
                position["quantity"] += trade["quantity"]
                position["cost_amount"] = float(_money(new_cost))
                position["average_cost"] = float(new_cost / position["quantity"]) if position["quantity"] else 0.0
            else:
                basis = Decimal(str(position["average_cost"])) * trade["quantity"]
                realized = _money(Decimal(str(trade["gross_amount"])) - Decimal(str(trade["commission"])) - basis)
                position["realized_pnl"] = float(_money(Decimal(str(position["realized_pnl"])) + realized))
                position["quantity"] -= trade["quantity"]
                position["cost_amount"] = float(_money(Decimal(str(position["average_cost"])) * position["quantity"]))
                if position["quantity"] == 0:
                    position["average_cost"] = 0.0
        open_positions = [item for item in positions.values() if item["quantity"] > 0]
        for item in open_positions:
            item["quantity"] = _share_quantity(item["quantity"])
        return sorted(open_positions, key=lambda item: item["ticker"])

    def get_us_stock_episodes(self, account_id: str = "main") -> dict:
        """Same completed-round-trip replay as get_trade_episodes, over
        us_stock_trades instead of trade_executions -- no opening_positions
        equivalent (a pre-existing US holding is just entered as its own
        buy trade dated whenever it was actually bought)."""
        # get_us_stock_trades' own realized_pnl per sell is what actually
        # nets both sides' commission correctly (via a running average_cost
        # that folds each buy's own commission into the cost basis) -- each
        # sell's episode_pnl contribution is pulled from there, not re-
        # derived from episode_buy_cost/episode_buy_qty below (that pair is
        # kept purely as a buy_vwap/informational figure, same as
        # get_trade_episodes' own A股 version -- deriving a SEPARATE basis
        # from it here once excluded buy-side commission entirely, quietly
        # overstating every episode's pnl by however much commission the
        # opening buy(s) actually cost).
        realized_by_trade_id = {t["trade_id"]: t["realized_pnl"] for t in self.get_us_stock_trades(account_id)}
        trades = self._get_us_stock_trades_raw(account_id)
        by_ticker: dict[str, list[dict]] = {}
        for trade in trades:
            if trade["status"] == "active":
                by_ticker.setdefault(trade["ticker"], []).append(trade)

        completed = []
        open_count = 0
        for ticker, ticker_trades in by_ticker.items():
            quantity = 0
            episode_open_date = None
            episode_pnl = Decimal("0")
            episode_buy_cost = Decimal("0")
            episode_buy_qty = 0
            episode_sell_amount = Decimal("0")
            episode_sell_qty = 0
            for trade in ticker_trades:
                if quantity == 0 and trade["side"] == "buy":
                    episode_open_date = trade["trade_date"]
                    episode_pnl = Decimal("0")
                    episode_buy_cost = Decimal("0")
                    episode_buy_qty = 0
                    episode_sell_amount = Decimal("0")
                    episode_sell_qty = 0
                if trade["side"] == "buy":
                    quantity += trade["quantity"]
                    episode_buy_cost += Decimal(str(trade["gross_amount"]))
                    episode_buy_qty += trade["quantity"]
                else:
                    quantity -= trade["quantity"]
                    realized = realized_by_trade_id.get(trade["trade_id"])
                    if realized is not None:
                        episode_pnl += Decimal(str(realized))
                    episode_sell_amount += Decimal(str(trade["gross_amount"]))
                    episode_sell_qty += trade["quantity"]
                    if quantity == 0:
                        completed.append({
                            "ticker": ticker, "stock_name": trade["stock_name"],
                            "open_date": episode_open_date, "close_date": trade["trade_date"],
                            "pnl": float(_money(episode_pnl)), "buy_cost": float(_money(episode_buy_cost)),
                            "buy_vwap": float(_money(episode_buy_cost / episode_buy_qty)) if episode_buy_qty else None,
                            "sell_vwap": float(_money(episode_sell_amount / episode_sell_qty)) if episode_sell_qty else None,
                        })
                        episode_open_date = None
                        episode_pnl = Decimal("0")
                        episode_buy_cost = Decimal("0")
                        episode_buy_qty = 0
                        episode_sell_amount = Decimal("0")
                        episode_sell_qty = 0
            if quantity > 0:
                open_count += 1
        completed.sort(key=lambda item: item["close_date"])
        return {"completed": completed, "open_count": open_count}

    def get_us_stock_day_summary(self, trade_date: str, account_id: str = "main") -> dict:
        """Same shape as get_trade_day_summary's own per-ticker groups (so
        交易日档案's card template can render either kind without a special
        case), minus the plan_scope/scope_badge concept entirely -- there is
        no 当日计划/盘中记录 workflow for US stocks (see the review-plan
        design notes), so every US execution is simply labeled as such by
        the caller instead of carrying a scope."""
        trade_date = self._date(trade_date)
        day_trades = [t for t in self._get_us_stock_trades_raw(account_id) if t["trade_date"] == trade_date and t["status"] == "active"]
        positions_by_ticker = {item["ticker"]: item for item in self.get_us_stock_positions(account_id)}

        groups: dict[str, dict] = {}
        for trade in sorted(day_trades, key=lambda item: (item["occurred_at"], item["created_at"])):
            ticker = trade["ticker"]
            group = groups.setdefault(ticker, {
                "ticker": ticker, "stock_name": trade["stock_name"], "market": "US",
                "executions": [], "buy_count": 0, "sell_count": 0,
                "buy_quantity": 0, "sell_quantity": 0,
                "buy_amount": Decimal("0"), "sell_amount": Decimal("0"),
                "fees": Decimal("0"), "realized_pnl": Decimal("0"), "sell_cost_basis": Decimal("0"),
                "has_realized_pnl": False, "first_time": trade["trade_date"],
            })
            trade_view = dict(trade)
            trade_view["side_label"] = "买入" if trade["side"] == "buy" else "卖出"
            group["executions"].append(trade_view)
            group["fees"] += Decimal(str(trade["commission"]))
            if trade["side"] == "buy":
                group["buy_count"] += 1
                group["buy_quantity"] += trade["quantity"]
                group["buy_amount"] += Decimal(str(trade["gross_amount"]))
            else:
                group["sell_count"] += 1
                group["sell_quantity"] += trade["quantity"]
                group["sell_amount"] += Decimal(str(trade["gross_amount"]))

        # _get_us_stock_trades_raw (used to build day_trades above) doesn't
        # carry realized_pnl -- only get_us_stock_trades' own running-cost
        # replay computes that, across the FULL ledger (a sell's realized
        # P&L depends on cost basis built up from possibly-earlier-than-
        # today buys) -- reuse it instead of duplicating that replay here.
        all_us_trades = {t["trade_id"]: t for t in self.get_us_stock_trades(account_id)}
        for group in groups.values():
            for execution in group["executions"]:
                source = all_us_trades.get(execution["trade_id"])
                execution["realized_pnl"] = source["realized_pnl"] if source else None
                execution["realized_pnl_pct"] = source["realized_pnl_pct"] if source else None
                if execution["side"] == "sell" and execution["realized_pnl"] is not None:
                    realized_dec = Decimal(str(execution["realized_pnl"]))
                    group["realized_pnl"] += realized_dec
                    group["sell_cost_basis"] += Decimal(str(execution["gross_amount"])) - Decimal(str(execution["commission"])) - realized_dec
                    group["has_realized_pnl"] = True

        items = []
        for group in groups.values():
            buy_qty, sell_qty = group["buy_quantity"], group["sell_quantity"]
            realized_pnl_pct = (
                float(group["realized_pnl"] / group["sell_cost_basis"] * 100)
                if group["has_realized_pnl"] and group["sell_cost_basis"] else None
            )
            group.update({
                "action_label": "买卖" if group["buy_count"] and group["sell_count"] else "买入" if group["buy_count"] else "卖出",
                "buy_vwap": float(group["buy_amount"] / buy_qty) if buy_qty else None,
                "sell_vwap": float(group["sell_amount"] / sell_qty) if sell_qty else None,
                "fees": float(_money(group["fees"])),
                "realized_pnl": float(_money(group["realized_pnl"])) if group["has_realized_pnl"] else None,
                "realized_pnl_pct": realized_pnl_pct,
                "execution_count": len(group["executions"]),
                "current_position": positions_by_ticker.get(group["ticker"]),
            })
            group.pop("buy_amount"); group.pop("sell_amount"); group.pop("sell_cost_basis"); group.pop("has_realized_pnl")
            items.append(group)
        items.sort(key=lambda item: (item["first_time"], item["ticker"]))
        return {
            "trade_date": trade_date, "items": items, "execution_count": len(day_trades),
            "stock_count": len(items),
            "buy_count": sum(item["buy_count"] for item in items),
            "sell_count": sum(item["sell_count"] for item in items),
            "total_fees": float(_money(sum((Decimal(str(item["fees"])) for item in items), Decimal("0")))),
            "realized_pnl": float(_money(sum((Decimal(str(item["realized_pnl"])) for item in items if item["realized_pnl"] is not None), Decimal("0")))),
        }

    # ---- IBKR 自动同步 (driven by app/services/ibkr_sync.py) ----
    # Raw executions land in ibkr_executions (one row per IBKR tradeID, so a
    # re-import is a no-op); each IBKR order is then (re)built into exactly
    # one us_stock_trades row, trade_id 'ibkr-<orderID>': quantities summed,
    # price the quantity-weighted average, commissions summed, time of the
    # first fill. An order that keeps filling across syncs just gets its one
    # row recomputed. The user's own rationale / 撤销 on that row survive.

    def import_ibkr_executions(self, executions: list[dict], *, source_query: str, account_id: str = "main") -> dict:
        """Insert executions not seen before; rebuild the orders they belong
        to. Returns {"new_executions": n, "updated_orders": m}."""
        now = datetime.now(SHANGHAI)
        new_rows = []
        with self._lock, self._connect() as connection:
            known = {
                row[0] for row in connection.execute(
                    "SELECT ibkr_trade_id FROM ibkr_executions WHERE account_id=?", [account_id]
                ).fetchall()
            }
            for item in executions:
                if item["ibkr_trade_id"] in known:
                    continue
                known.add(item["ibkr_trade_id"])
                new_rows.append(item)
                connection.execute(
                    """INSERT INTO ibkr_executions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [item["ibkr_trade_id"], account_id, item["order_id"], item.get("exec_id"), item["symbol"],
                     item.get("description"), item.get("conid"), item.get("currency"), item["side"],
                     Decimal(str(item["quantity"])), float(item["price"]), float(item["commission"]),
                     item["executed_at"], item["trade_date"], source_query, now],
                )
        orders = sorted({item["order_id"] for item in new_rows})
        for order_id in orders:
            self._rebuild_ibkr_order(order_id, account_id=account_id)
        return {"new_executions": len(new_rows), "updated_orders": len(orders)}

    def _rebuild_ibkr_order(self, order_id: str, *, account_id: str = "main") -> None:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """SELECT symbol, description, side, quantity, price, commission, executed_at, trade_date
                   FROM ibkr_executions WHERE account_id=? AND order_id=? ORDER BY executed_at, ibkr_trade_id""",
                [account_id, order_id],
            ).fetchall()
            if not rows:
                return
            quantity = sum((Decimal(str(row[3])) for row in rows), Decimal("0"))
            if quantity <= 0:
                return
            notional = sum((Decimal(str(row[3])) * Decimal(str(row[4])) for row in rows), Decimal("0"))
            price = (notional / quantity).quantize(Decimal("0.000001"))
            commission = _money(sum((Decimal(str(row[5])) for row in rows), Decimal("0")))
            first = rows[0]
            symbol, description, side, occurred_at, trade_date = first[0], first[1], first[2], first[6], first[7]
            trade_id = f"ibkr-{order_id}"
            now = datetime.now(SHANGHAI)
            existing = connection.execute("SELECT 1 FROM us_stock_trades WHERE trade_id=?", [trade_id]).fetchone()
            if existing:
                connection.execute(
                    """UPDATE us_stock_trades SET trade_date=?, occurred_at=?, side=?, ticker=?, stock_name=?,
                              quantity=?, price=?, commission=?, updated_at=? WHERE trade_id=?""",
                    [trade_date, occurred_at, side, symbol, description or symbol, quantity, float(price),
                     float(commission), now, trade_id],
                )
            else:
                connection.execute(
                    """INSERT INTO us_stock_trades
                           (trade_id, account_id, trade_date, occurred_at, side, ticker, stock_name, quantity, price,
                            commission, rationale, status, reversed_at, reversal_reason, created_at, updated_at,
                            source, external_order_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'active', NULL, NULL, ?, ?, 'ibkr', ?)""",
                    [trade_id, account_id, trade_date, occurred_at, side, symbol, description or symbol, quantity,
                     float(price), float(commission), now, now, order_id],
                )

    def replace_ibkr_positions_snapshot(self, report_date: str, positions: list[dict]) -> None:
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM ibkr_positions_snapshot WHERE report_date=?", [report_date])
            for item in positions:
                connection.execute(
                    "INSERT INTO ibkr_positions_snapshot VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [report_date, item["symbol"], item.get("description"), item.get("conid"), item.get("currency"),
                     Decimal(str(item["position"])), item.get("cost_basis_price"), item.get("mark_price"), now],
                )

    def get_ibkr_reconciliation(self, account_id: str = "main") -> dict | None:
        """Ledger holdings (replayed up to the snapshot's report date) vs the
        latest IBKR Open Positions snapshot. None until a snapshot exists."""
        with self._lock, self._connect() as connection:
            latest = connection.execute("SELECT MAX(report_date) FROM ibkr_positions_snapshot").fetchone()[0]
            if latest is None:
                return None
            rows = connection.execute(
                "SELECT symbol, description, position, mark_price FROM ibkr_positions_snapshot WHERE report_date=?",
                [latest],
            ).fetchall()
        report_date = str(latest)
        broker = {row[0]: {"description": row[1], "position": Decimal(str(row[2])), "mark_price": row[3]} for row in rows}
        ledger = {
            item["ticker"]: Decimal(str(item["quantity"]))
            for item in self.get_us_stock_positions(account_id, as_of_date=report_date)
        }
        differences = []
        for symbol in sorted(set(broker) | set(ledger)):
            broker_qty = broker.get(symbol, {}).get("position", Decimal("0"))
            ledger_qty = ledger.get(symbol, Decimal("0"))
            if abs(broker_qty - ledger_qty) > Decimal("0.0001"):
                differences.append({
                    "symbol": symbol, "broker_quantity": _share_quantity(broker_qty),
                    "ledger_quantity": _share_quantity(ledger_qty),
                })
        mark_prices = {symbol: data["mark_price"] for symbol, data in broker.items()}
        return {"report_date": report_date, "differences": differences, "matched": not differences,
                "mark_prices": mark_prices}

    def record_ibkr_sync_run(self, run_id: str, kind: str, *, status: str, message: str = "",
                             new_executions: int | None = None, updated_orders: int | None = None,
                             started_at: datetime | None = None) -> None:
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM ibkr_sync_runs WHERE run_id=?", [run_id])
            connection.execute(
                "INSERT INTO ibkr_sync_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [run_id, kind, started_at or now, now, status, self._text(message, 1000), new_executions, updated_orders],
            )

    def get_latest_ibkr_sync_runs(self) -> dict[str, dict]:
        """Most recent run per kind (trades_today / activity / positions)."""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """SELECT kind, started_at, finished_at, status, message, new_executions, updated_orders
                   FROM ibkr_sync_runs QUALIFY ROW_NUMBER() OVER (PARTITION BY kind ORDER BY started_at DESC) = 1"""
            ).fetchall()
        keys = ("kind", "started_at", "finished_at", "status", "message", "new_executions", "updated_orders")
        return {row[0]: dict(zip(keys, row)) for row in rows}

"""IBKR → 美股账本 automatic sync, via IBKR's Flex Web Service.

Three Flex Queries, all created by the user in IBKR Client Portal:

- trades  (Trade Confirmation, period "Today"): today's executions, pulled
  several times during the US session so the ledger is near real time.
- activity (Activity, last 365 days, Trades section): the backstop — any
  execution a missed "today" run never saw is picked up the next morning,
  and the very first run backfills the whole year.
- positions (Activity, last business day, Open Positions): IBKR's own
  holdings, compared against the ledger so a drift is shown, never hidden.

Configuration is per instance and deliberately NOT in the shared
XDG_CONFIG_HOME (both dashboard instances share that): the service unit sets
IBKR_FLEX_ENV_FILE to a file holding IBKR_FLEX_TOKEN plus the three query
ids. No file → the feature reports itself as 未配置 and does nothing.

Every execution is keyed by IBKR's own tradeID, so running any sync any
number of times never double-books (see PortfolioStore.import_ibkr_executions).
"""
from __future__ import annotations

import os
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

US_EASTERN = ZoneInfo("America/New_York")
SHANGHAI = ZoneInfo("Asia/Shanghai")
FLEX_BASE_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
# 1019 = statement still being generated; 1018 = too many requests. Both are
# "wait and ask again", not failures.
_RETRYABLE_CODES = {"1018", "1019"}
QUERY_KEYS = {
    "trades_today": "IBKR_FLEX_QUERY_TRADES",
    "activity": "IBKR_FLEX_QUERY_ACTIVITY",
    "positions": "IBKR_FLEX_QUERY_POSITIONS",
}
KIND_LABELS = {"trades_today": "当日成交", "activity": "一年历史", "positions": "持仓核对"}


class IbkrSyncError(RuntimeError):
    pass


# ---- configuration ----

def load_config(env: dict | None = None) -> dict | None:
    """Token + query ids from the file named by IBKR_FLEX_ENV_FILE (KEY=value
    lines). Returns None when not configured for this instance."""
    env = os.environ if env is None else env
    path_text = (env.get("IBKR_FLEX_ENV_FILE") or "").strip()
    if not path_text:
        return None
    path = Path(path_text)
    if not path.is_file():
        return None
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    token = values.get("IBKR_FLEX_TOKEN", "")
    if not token:
        return None
    return {"token": token, "queries": {kind: values.get(key, "") for kind, key in QUERY_KEYS.items()}}


# ---- Flex Web Service ----

def _parse_flex_status(text: str) -> tuple[str, str, str, str]:
    """(status, reference_code, error_code, error_message) of a
    FlexStatementResponse envelope; status '' when `text` isn't one."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise IbkrSyncError(f"IBKR 返回的内容无法解析：{exc}") from exc
    if root.tag != "FlexStatementResponse":
        return "", "", "", ""
    return (
        (root.findtext("Status") or "").strip(),
        (root.findtext("ReferenceCode") or "").strip(),
        (root.findtext("ErrorCode") or "").strip(),
        (root.findtext("ErrorMessage") or "").strip(),
    )


def fetch_statement(token: str, query_id: str, *, client: httpx.Client | None = None,
                    max_wait_seconds: float = 90, sleep=time.sleep) -> str:
    """SendRequest → GetStatement, waiting while IBKR is still generating the
    report. Returns the statement XML text. Honors the documented limit of
    1 request/second, 10/minute per token."""
    if not query_id:
        raise IbkrSyncError("没有配置这个查询的编号")
    own_client = client is None
    client = client or httpx.Client(timeout=30, headers={"User-Agent": "warroom-dashboard/1.0"})
    try:
        response = client.get(f"{FLEX_BASE_URL}/SendRequest", params={"t": token, "q": query_id, "v": 3})
        response.raise_for_status()
        status, reference, code, message = _parse_flex_status(response.text)
        if status != "Success" or not reference:
            raise IbkrSyncError(f"IBKR 拒绝了请求（{code or status}）：{message or '无说明'}")
        waited = 0.0
        delay = 3.0
        while True:
            sleep(delay)
            waited += delay
            response = client.get(f"{FLEX_BASE_URL}/GetStatement", params={"t": token, "q": reference, "v": 3})
            response.raise_for_status()
            status, _, code, message = _parse_flex_status(response.text)
            if not status:
                return response.text
            if code in _RETRYABLE_CODES and waited < max_wait_seconds:
                delay = min(delay * 2, 20.0)
                continue
            raise IbkrSyncError(f"IBKR 报表获取失败（{code or status}）：{message or '无说明'}")
    except httpx.HTTPError as exc:
        raise IbkrSyncError(f"连接 IBKR 失败：{exc}") from exc
    finally:
        if own_client:
            client.close()


# ---- parsing ----

def _parse_datetime(value: str) -> datetime:
    """IBKR Flex dateTime 'yyyyMMdd;HHmmss', US Eastern wall time."""
    value = (value or "").strip()
    for fmt in ("%Y%m%d;%H%M%S", "%Y%m%d %H%M%S", "%Y%m%d;%H:%M:%S", "%Y-%m-%d;%H:%M:%S", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=US_EASTERN)
        except ValueError:
            continue
    raise IbkrSyncError(f"无法识别的成交时间：{value!r}")


def _first(attrs: dict, *names: str) -> str:
    for name in names:
        value = attrs.get(name)
        if value not in (None, ""):
            return value
    return ""


def parse_executions(xml_text: str) -> list[dict]:
    """Stock executions from a Trade Confirmation (<TradeConfirm>) or Activity
    (<Trade>) statement, normalized to one shape. Anything that isn't a
    stock/ETF (FX conversions — assetCategory CASH — options, ...) is
    skipped. Quantity and commission come back as positive magnitudes."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise IbkrSyncError(f"IBKR 报表无法解析：{exc}") from exc
    executions = []
    for element in [*root.iter("TradeConfirm"), *root.iter("Trade")]:
        attrs = element.attrib
        category = attrs.get("assetCategory", "")
        symbol = (attrs.get("symbol") or "").strip()
        if category and category != "STK":
            continue
        if not category and (len(symbol) == 7 and symbol[3] == "."):
            continue  # an FX pair like USD.CAD on a statement without assetCategory
        trade_id = _first(attrs, "tradeID")
        order_id = _first(attrs, "ibOrderID", "orderID")
        if not trade_id or not order_id or not symbol:
            raise IbkrSyncError("IBKR 报表缺少交易编号、订单编号或代码，请检查 Flex 查询的字段")
        side = (attrs.get("buySell") or "").upper()
        if side not in {"BUY", "SELL"}:
            continue
        executed_at = _parse_datetime(_first(attrs, "dateTime", "tradeDate"))
        executions.append({
            "ibkr_trade_id": trade_id,
            "order_id": order_id,
            "exec_id": _first(attrs, "ibExecID", "execID") or None,
            "symbol": symbol.upper(),
            "description": (attrs.get("description") or "").strip() or None,
            "conid": attrs.get("conid") or None,
            "currency": attrs.get("currency") or None,
            "side": side.lower(),
            "quantity": abs(Decimal(_first(attrs, "quantity") or "0")),
            "price": float(_first(attrs, "tradePrice", "price") or 0),
            "commission": abs(float(_first(attrs, "ibCommission", "commission") or 0)),
            "executed_at": executed_at,
            "trade_date": executed_at.date().isoformat(),
        })
    return executions


def parse_positions(xml_text: str) -> tuple[str | None, list[dict]]:
    """(report_date, positions) from an Open Positions statement."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise IbkrSyncError(f"IBKR 报表无法解析：{exc}") from exc
    positions = []
    report_date = None
    statement = next(root.iter("FlexStatement"), None)
    if statement is not None and statement.get("toDate"):
        report_date = datetime.strptime(statement.get("toDate"), "%Y%m%d").date().isoformat()
    for element in root.iter("OpenPosition"):
        attrs = element.attrib
        category = attrs.get("assetCategory", "STK")
        if category != "STK":
            continue
        if attrs.get("reportDate"):
            report_date = datetime.strptime(attrs["reportDate"], "%Y%m%d").date().isoformat()

        def _float(name):
            return float(attrs[name]) if attrs.get(name) not in (None, "") else None

        positions.append({
            "symbol": (attrs.get("symbol") or "").strip().upper(),
            "description": attrs.get("description") or None,
            "conid": attrs.get("conid") or None,
            "currency": attrs.get("currency") or None,
            "position": Decimal(attrs.get("position") or "0"),
            "cost_basis_price": _float("costBasisPrice"),
            "mark_price": _float("markPrice"),
        })
    return report_date, positions


# ---- orchestration ----

def run_sync(portfolio_store, kind: str, *, config: dict | None = None, fetch=fetch_statement) -> dict:
    """One sync of `kind` (trades_today / activity / positions), always
    logged to ibkr_sync_runs whether it succeeds or not."""
    if kind not in QUERY_KEYS:
        raise ValueError(f"未知的同步类型：{kind}")
    config = config if config is not None else load_config()
    run_id = uuid.uuid4().hex
    started_at = datetime.now(SHANGHAI)
    if not config:
        result = {"kind": kind, "status": "not_configured", "message": "IBKR 同步尚未配置"}
        return result
    try:
        xml_text = fetch(config["token"], config["queries"].get(kind, ""))
        if kind == "positions":
            report_date, positions = parse_positions(xml_text)
            if not report_date:
                raise IbkrSyncError("持仓报表没有日期")
            portfolio_store.replace_ibkr_positions_snapshot(report_date, positions)
            message = f"{report_date} 持仓 {len(positions)} 只"
            counts = {"new_executions": None, "updated_orders": None}
        else:
            executions = parse_executions(xml_text)
            counts = portfolio_store.import_ibkr_executions(executions, source_query=kind)
            message = f"报表 {len(executions)} 笔成交，新导入 {counts['new_executions']} 笔"
        portfolio_store.record_ibkr_sync_run(run_id, kind, status="ok", message=message, started_at=started_at, **counts)
        return {"kind": kind, "status": "ok", "message": message, **counts}
    except Exception as exc:  # logged, never raised to the caller's page
        message = str(exc) if isinstance(exc, IbkrSyncError) else f"同步出错：{exc}"
        portfolio_store.record_ibkr_sync_run(run_id, kind, status="error", message=message, started_at=started_at)
        return {"kind": kind, "status": "error", "message": message}

"""VCP 计划的提醒邮件：排版（HTML + 纯文本）、发送、发送记录。

发信账号放在服务器上的一个文件里（默认 /etc/stock-dashboard/smtp.env，可用环境变量
VCP_SMTP_FILE 换路径），程序只读不写，密码不进数据库、不进页面：

    SMTP_HOST=smtp.qiye.aliyun.com
    SMTP_PORT=465
    SMTP_USER=notify@你的域名
    SMTP_PASSWORD=...
    SMTP_FROM_NAME=VCP 提醒
"""
from __future__ import annotations

import os
import smtplib
import socket
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import vcp_plan

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
DEFAULT_SMTP_FILE = "/etc/stock-dashboard/smtp.env"
MANUAL_COOLDOWN_SECONDS = 60

_env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=select_autoescape(["html"]))


def _money(value) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f}"


def _signed(value, digits: int = 0, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:+,.{digits}f}{suffix}"


def _price(value) -> str:
    return "—" if value is None else f"{value:.2f}"


def _mmdd(value) -> str:
    return value[5:] if value else "—"


_WEEKDAYS = "一二三四五六日"


def _weekday(value) -> str:
    return f"周{_WEEKDAYS[datetime.strptime(value, '%Y-%m-%d').weekday()]}" if value else ""


_env.filters.update(money=_money, signed=_signed, price=_price, mmdd=_mmdd, weekday=_weekday)


def render_html(plan: dict, *, base_url: str = "", embedded: bool = False) -> str:
    """embedded=True 时给看板页面用（不要 <html> 外壳，链接用站内地址）。"""
    return _env.get_template("email/vcp_daily.html").render(
        plan=plan, base_url=(base_url or "").rstrip("/"), embedded=embedded)


def subject_for(plan: dict) -> str:
    if not plan.get("available"):
        return "VCP 提醒｜今天的计划还没算出来"
    parts = [f"VCP {plan['today'][5:]}"]
    parts.append("可以开新仓" if plan["gate"]["open"] else "暂停开新仓")
    if plan["sell_tomorrow"]:
        parts.append(f"明天卖 {len(plan['sell_tomorrow'])} 只")
    if plan["candidates"]:
        parts.append(f"明天盯 {len(plan['candidates'])} 只")
    return "｜".join(parts)


def render_text(plan: dict, *, base_url: str = "") -> str:
    if not plan.get("available"):
        return plan.get("reason") or "今天的计划还没算出来"
    s = plan["settings"]
    lines = [f"VCP 计划 · {plan['today']} 收盘后（明天 {plan['tomorrow']}）", ""]
    gate = plan["gate"]
    lines.append(("可以开新仓" if gate["open"] else "暂停开新仓") +
                 f"：前 {plan['rules']['gate_lookback']} 个交易日突破 {gate['count']} 笔（门槛 {gate['min']}）")
    a = plan["account"]
    lines += ["", f"账户：市值 {_money(a['value'])}，浮动盈亏 {_signed(a['pnl'])}，今天 {_signed(a['day_pnl'])}，"
                  f"本月已实现 {_signed(a['realized_month'])}，今年已实现 {_signed(a['realized_year'])}"]
    lines += ["", f"【明天卖出】{len(plan['sell_tomorrow'])} 只"]
    for r in plan["sell_tomorrow"]:
        lines.append(f"  {r['name']} {r['ticker']}  {r['quantity']} 股  {r['sell_note']}  盈亏 {_signed(r['pnl'])}（{_signed(r['pnl_pct'], 1, '%')}）")
    buy = plan["candidates"] or plan["paused_candidates"]
    if plan["gate"]["open"]:
        lines += ["", f"【明天要盯的：涨过买入价就买】{len(buy)} 只",
                  "  开盘前给每只挂条件单（价格 ≥ 买入价时买入），没涨过就不成交；钱不够就先触发的先买。"]
    else:
        lines += ["", f"【在等突破的票（暂停中，涨过买入价也不买）】{len(buy)} 只"]
    for c in buy:
        extra = f"  跌到 {_price(c['stop_price'])} 卖" if c.get("stop_price") else ""
        lines.append(f"  {c['name']} {c['ticker']}  条件单：价格 ≥ {_price(c['pivot'])} 买 {c['shares']} 股（≈{_money(c['amount'])} 元）"
                     f"  还差 {_signed(c['distance_pct'], 1, '%')}  最晚 {_mmdd(c['last_buy_day'])}{extra}")
    if plan["filtered_out"]:
        lines.append("  不够强、不买：" + "、".join(f"{c['name']}（{'，'.join(c['reasons'])}）" for c in plan["filtered_out"]))
    lines += ["", f"【今天已突破（只做记录，不追）】{len(plan['breakouts'])} 只",
              "  按规则今天盘中突破时就该买；今天买到了的第 7 天收盘卖，没买到的明天不追。"]
    for b in plan["breakouts"]:
        note = f"买到的话 {_mmdd(b['sell_day'])} 收盘卖" if b["ok"] else "按规则不买：" + "，".join(b["reasons"])
        lines.append(f"  {b['name']} {b['ticker']}  买入价 {_price(b['entry'])}  收盘 {_price(b['close'])}  {note}")
    lines += ["", f"【持仓】{len(plan['holdings'])} 只"]
    for r in plan["holdings"]:
        tag = f"VCP 第 {r['day_no']}/7 天，{_mmdd(r['sell_day'])} 收盘卖" if r["is_vcp"] else "其他持仓"
        lines.append(f"  {r['name']} {r['ticker']}  {r['quantity']} 股  成本 {_price(r['cost'])}  收盘 {_price(r['close'])}"
                     f"  {_signed(r['pnl'])}（{_signed(r['pnl_pct'], 1, '%')}）  {tag}")
    t = plan["track"]
    lines += ["", f"【{t['year']} 年 VCP 战绩】实盘 {t['real']['count']} 笔，赚钱 {t['real']['wins']} 笔，"
                  f"累计 {_signed(t['real']['pnl'])} 元；回测同期 {t['backtest']['count']} 笔，"
                  f"平均每笔 {_signed(t['backtest']['avg_pct'], 2, '%')}"]
    lines += ["", f"每笔 {s['trade_amount']} 元，拿满 7 个交易日收盘卖" +
              (f"，保险止损 {s['stop_pct']}%" if s["stop_enabled"] else "") + "。按历史回测规则生成，不构成投资建议。"]
    if base_url:
        lines.append(f"打开看板：{base_url.rstrip('/')}/vcp-plan")
    return "\n".join(lines)


# ---------------------------------------------------------------- 发送

class MailError(Exception):
    pass


def load_smtp_config() -> dict | None:
    path = Path(os.environ.get("VCP_SMTP_FILE") or DEFAULT_SMTP_FILE)
    values = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError):
        text = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM_NAME"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    if not values.get("SMTP_USER") or not values.get("SMTP_PASSWORD"):
        return None
    return {
        "host": values.get("SMTP_HOST") or "smtp.qiye.aliyun.com",
        "port": int(values.get("SMTP_PORT") or 465),
        "user": values["SMTP_USER"],
        "password": values["SMTP_PASSWORD"],
        "from_name": values.get("SMTP_FROM_NAME") or "VCP 提醒",
    }


def smtp_status() -> dict:
    config = load_smtp_config()
    path = os.environ.get("VCP_SMTP_FILE") or DEFAULT_SMTP_FILE
    return {"configured": bool(config), "sender": config["user"] if config else None, "file": path}


def send_mail(*, subject: str, html: str, text: str, recipients: list[str]) -> None:
    config = load_smtp_config()
    if not config:
        raise MailError("服务器上还没配好发信邮箱（smtp.env 里缺账号或密码）")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((config["from_name"], config["user"]))
    message["To"] = ", ".join(recipients)
    domain = config["user"].split("@")[-1]
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    try:
        if config["port"] == 465:
            with smtplib.SMTP_SSL(config["host"], config["port"], timeout=30,
                                  context=ssl.create_default_context()) as smtp:
                smtp.login(config["user"], config["password"])
                smtp.send_message(message)
        else:
            with smtplib.SMTP(config["host"], config["port"], timeout=30) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(config["user"], config["password"])
                smtp.send_message(message)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError("邮箱登录被拒：账号或密码不对，或者邮箱后台没开 SMTP / 要用客户端专用密码") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise MailError(f"收件地址被拒：{'、'.join(exc.recipients)}") from exc
    except (socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
        if isinstance(exc, smtplib.SMTPException):
            raise MailError(f"发信失败：{exc}") from exc
        raise MailError(f"连不上邮件服务器 {config['host']}:{config['port']}（{exc.__class__.__name__}）") from exc
    except smtplib.SMTPException as exc:
        raise MailError(f"发信失败：{exc}") from exc


def send_plan(plan_service, plan_store, *, manual: bool, now: datetime | None = None) -> dict:
    """把今天的计划发出去，结果记进发送记录。手动发 1 分钟内只能点一次。"""
    now = now or datetime.now(vcp_plan.SHANGHAI)
    settings = vcp_plan.get_settings(plan_store)
    log = vcp_plan.get_send_log(plan_store)
    if manual:
        last = (log.get("last_attempt") or {}).get("at")
        if last:
            try:
                elapsed = (now - datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                elapsed = MANUAL_COOLDOWN_SECONDS
            if 0 <= elapsed < MANUAL_COOLDOWN_SECONDS:
                raise MailError(f"刚发过，{int(MANUAL_COOLDOWN_SECONDS - elapsed)} 秒后再试")
    if not settings["recipient_list"]:
        raise MailError("还没填收件邮箱")
    plan = plan_service.build(now=now, settings=settings)
    base_url = plan_store.get_text_setting(vcp_plan.BASE_URL_KEY, "")
    entry = {"at": now.isoformat(timespec="seconds"), "manual": manual, "trade_date": plan.get("today"),
             "recipients": settings["recipient_list"]}
    try:
        send_mail(subject=subject_for(plan), html=render_html(plan, base_url=base_url),
                  text=render_text(plan, base_url=base_url), recipients=settings["recipient_list"])
    except MailError as exc:
        vcp_plan.record_send(plan_store, {**entry, "status": "failed", "error": str(exc)})
        raise
    vcp_plan.record_send(plan_store, {**entry, "status": "sent"})
    return {**entry, "status": "sent", "plan": plan}

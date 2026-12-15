"""Bundled A-share (SSE/SZSE) market-holiday reference schedule.

No upstream endpoint offers a forward-looking trading calendar — the remote
"trading calendar" API only ever returns a trailing one-year window ending
today (verified 2026-08). This module is the app's own manually-maintained
substitute for the near-future gap that leaves, sourced from the official
exchange closure notices for each year and re-applied via the "同步节假日
名单" button in Settings whenever it's updated.

This needs a manual refresh once a year: the State Council publishes each
year's detailed holiday schedule (with the exact makeup-workday adjustments)
around November/December of the preceding year. Add the new year to
KNOWN_HOLIDAYS then; each instance picks it up on its next start (see
MarketDataService.ensure_known_holidays_current). Until then, dates past
MAX_KNOWN_DATE fall back to a weekend-only guess with a visible warning
rather than silently guessing wrong.

Only closed days are listed. Makeup workdays (调休上班) always fall on a
weekend, and the exchanges stay closed on weekends regardless, so they need
no entry.

2026 dates sourced from the official SSE notice (2025-12-22):
https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml
2027 dates sourced from the State Council notice 国办发明电〔2026〕10号
(2026-11-05), 国务院办公厅关于2027年部分节假日安排的通知. The exchanges
publish their own closure notice in late December; they have always matched
the State Council's schedule plus weekends, but check once it is out.
"""

KNOWN_HOLIDAYS: list[dict] = [
    # 元旦 New Year's Day: 2026-01-01 (Thu) - 01-03 (Sat), reopens 01-05 (Mon)
    {"date": "2026-01-01", "name": "元旦"},
    {"date": "2026-01-02", "name": "元旦"},
    {"date": "2026-01-03", "name": "元旦"},
    # 春节 Spring Festival: 02-15 (Sun) - 02-23 (Mon), reopens 02-24 (Tue)
    {"date": "2026-02-15", "name": "春节"},
    {"date": "2026-02-16", "name": "春节"},
    {"date": "2026-02-17", "name": "春节"},
    {"date": "2026-02-18", "name": "春节"},
    {"date": "2026-02-19", "name": "春节"},
    {"date": "2026-02-20", "name": "春节"},
    {"date": "2026-02-21", "name": "春节"},
    {"date": "2026-02-22", "name": "春节"},
    {"date": "2026-02-23", "name": "春节"},
    # 清明节 Qingming: 04-04 (Sat) - 04-06 (Mon), reopens 04-07 (Tue)
    {"date": "2026-04-04", "name": "清明节"},
    {"date": "2026-04-05", "name": "清明节"},
    {"date": "2026-04-06", "name": "清明节"},
    # 劳动节 Labour Day: 05-01 (Fri) - 05-05 (Tue), reopens 05-06 (Wed)
    {"date": "2026-05-01", "name": "劳动节"},
    {"date": "2026-05-02", "name": "劳动节"},
    {"date": "2026-05-03", "name": "劳动节"},
    {"date": "2026-05-04", "name": "劳动节"},
    {"date": "2026-05-05", "name": "劳动节"},
    # 端午节 Dragon Boat Festival: 06-19 (Fri) - 06-21 (Sun), reopens 06-22 (Mon)
    {"date": "2026-06-19", "name": "端午节"},
    {"date": "2026-06-20", "name": "端午节"},
    {"date": "2026-06-21", "name": "端午节"},
    # 中秋节 Mid-Autumn Festival: 09-25 (Fri) - 09-27 (Sun), reopens 09-28 (Mon)
    {"date": "2026-09-25", "name": "中秋节"},
    {"date": "2026-09-26", "name": "中秋节"},
    {"date": "2026-09-27", "name": "中秋节"},
    # 国庆节 National Day: 10-01 (Thu) - 10-07 (Wed), reopens 10-08 (Thu)
    {"date": "2026-10-01", "name": "国庆节"},
    {"date": "2026-10-02", "name": "国庆节"},
    {"date": "2026-10-03", "name": "国庆节"},
    {"date": "2026-10-04", "name": "国庆节"},
    {"date": "2026-10-05", "name": "国庆节"},
    {"date": "2026-10-06", "name": "国庆节"},
    {"date": "2026-10-07", "name": "国庆节"},
    # 2027 (国办发明电〔2026〕10号)
    # 元旦: 01-01 (Fri) - 01-03 (Sun), reopens 01-04 (Mon)
    {"date": "2027-01-01", "name": "元旦"},
    {"date": "2027-01-02", "name": "元旦"},
    {"date": "2027-01-03", "name": "元旦"},
    # 春节: 02-05 (Fri, 除夕) - 02-13 (Sat), reopens 02-15 (Mon)
    *({"date": f"2027-02-{day:02d}", "name": "春节"} for day in range(5, 14)),
    # 清明节: 04-03 (Sat) - 04-05 (Mon), reopens 04-06 (Tue)
    {"date": "2027-04-03", "name": "清明节"},
    {"date": "2027-04-04", "name": "清明节"},
    {"date": "2027-04-05", "name": "清明节"},
    # 劳动节: 05-01 (Sat) - 05-05 (Wed), reopens 05-06 (Thu)
    *({"date": f"2027-05-{day:02d}", "name": "劳动节"} for day in range(1, 6)),
    # 端午节: 06-09 (Wed), one day
    {"date": "2027-06-09", "name": "端午节"},
    # 中秋节: 09-15 (Wed), one day
    {"date": "2027-09-15", "name": "中秋节"},
    # 国庆节: 10-01 (Fri) - 10-07 (Thu), reopens 10-08 (Fri)
    *({"date": f"2027-10-{day:02d}", "name": "国庆节"} for day in range(1, 8)),
]

# The last date this bundled schedule can vouch for. Anything requested past
# this falls back to the weekend-only guess.
MAX_KNOWN_DATE = max(entry["date"] for entry in KNOWN_HOLIDAYS)


def parse_holiday_text(text: str) -> list[dict]:
    """Parse a manually pasted holiday list — one date per line, an optional
    name after a space or comma, blank lines and #-comments ignored:

        2026-10-01 国庆节
        2026-10-02,国庆节
        2026-10-03

    Dates accepted as YYYY-MM-DD, YYYY/MM/DD or YYYYMMDD. This is the escape
    hatch for whenever the bundled schedule (this module) hasn't been
    updated yet — paste a list from any source you trust and it replaces
    the known-holiday table directly, no code change or redeploy needed."""
    import re
    from datetime import datetime

    entries: list[dict] = []
    seen: set[str] = set()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(\d{4}[-/]?\d{2}[-/]?\d{2})[,\s]*(.*)$", line)
        if not match:
            raise ValueError(f"第 {line_number} 行无法识别为日期：{raw_line!r}")
        raw_date, name = match.group(1), match.group(2).strip()
        normalized = re.sub(r"[-/]", "", raw_date)
        try:
            parsed = datetime.strptime(normalized, "%Y%m%d")
        except ValueError as exc:
            raise ValueError(f"第 {line_number} 行日期无效：{raw_line!r}") from exc
        date_text = parsed.strftime("%Y-%m-%d")
        if date_text in seen:
            continue
        seen.add(date_text)
        entries.append({"date": date_text, "name": name or "自定义"})
    if not entries:
        raise ValueError("没有识别到任何日期，请检查格式")
    return sorted(entries, key=lambda entry: entry["date"])

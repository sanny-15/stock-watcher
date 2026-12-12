#!/usr/bin/env python3
"""
Stock watcher (open source stack: yfinance, pandas, pandas_market_calendars, VADER)

What it does
  1. Emails a summary shortly after the US market opens and after it closes.
  2. Emails stock and news updates every configured interval while the market is closed.
  3. Emails you when a stock crosses your LOW / HIGH / STOP-LOSS price.
  4. Emails you on unusual volume and newly detected headlines.
  5. Analyses news headlines with sentiment and event keywords.

Run:   python monitor.py            (runs continuously)
Test:  python monitor.py --test-email
       python monitor.py --now open | close | closed | alerts | news

Informational only. Not financial advice. Data comes from Yahoo Finance (unofficial,
may be delayed or wrong) so do not rely on it alone for real trading decisions.
"""
import argparse
import datetime as dt
import html
from io import BytesIO
import json
import logging
import math
import os
import smtplib
import ssl
import time
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
import pandas as pd
import pandas_market_calendars as mcal
import yfinance as yf
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

BASE = Path(__file__).parent
CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", BASE / "config.json"))
STATE_FILE = Path(os.environ.get("STATE_FILE", BASE / "state.json"))
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

log = logging.getLogger("watcher")
sentiment = SentimentIntensityAnalyzer()
nyse = mcal.get_calendar("NYSE")

# Words in a headline that usually mean "this could move the stock".
EVENT_WORDS = [
    "earnings", "guidance", "outlook", "downgrade", "upgrade", "lawsuit", "sued",
    "investigation", "probe", "recall", "merger", "acquisition", "buyout",
    "bankruptcy", "fda", "offering", "dividend", "split", "layoffs", "tariff",
    "ceo", "resigns", "fraud", "partnership", "contract", "forecast",
]


# --------------------------------------------------------------------------- #
# Config / state / email
# --------------------------------------------------------------------------- #
def load_config():
    with open(CONFIG_FILE) as f:
        return json.load(f)


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=1))


def new_day_state(old, today):
    """Daily flags reset each day; news memory is kept so old headlines don't repeat."""
    return {
        "date": str(today),
        "sent_open": False,
        "sent_close": False,
        "sides": {},
        "vol_alerted": [],
        "last_alert_check": 0,
        "last_news_check": 0,
        "last_closed_report": old.get("last_closed_report", 0),
        "seen_news": old.get("seen_news", [])[-1000:],
        "news_seeded": old.get("news_seeded", []),
    }


def send_email(cfg, subject, html_body, text_body, inline_images=None):
    user = os.environ.get("GMAIL_ADDRESS")
    pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    if not user or not pw:
        raise RuntimeError("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD environment variables.")
    to = cfg["email_to"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to) if isinstance(to, list) else to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    if inline_images:
        html_part = msg.get_payload()[-1]
        for cid, image in inline_images.items():
            html_part.add_related(image, maintype="image", subtype="png", cid=f"<{cid}>")
    ctx = ssl.create_default_context()
    for attempt in range(3):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=30) as s:
                s.login(user, pw)
                s.send_message(msg)
            log.info("Email sent: %s", subject)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Email attempt %d failed: %s", attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    log.error("Email could not be sent: %s", subject)
    return False


# --------------------------------------------------------------------------- #
# Market data
# --------------------------------------------------------------------------- #
def rsi(close, n=14):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss
    return 100 - 100 / (1 + rs)


def next_earnings(ticker):
    try:
        cal = ticker.calendar
        d = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if d:
            d = d[0] if isinstance(d, (list, tuple)) else d
            return pd.to_datetime(d).date()
    except Exception:  # noqa: BLE001
        pass
    return None


def snapshot(sym, today):
    """Daily-data snapshot with indicators. Returns None if no data."""
    try:
        t = yf.Ticker(sym)
        h = t.history(period="1y", interval="1d", auto_adjust=False)
    except Exception as e:  # noqa: BLE001
        log.warning("History failed for %s: %s", sym, e)
        return None
    if h is None or h.empty:
        return None
    h.index = pd.to_datetime(h.index).tz_localize(None)
    close = h["Close"].dropna()
    has_today = h.index[-1].date() == today
    price = float(close.iloc[-1])
    prev_close = float(close.iloc[-2]) if len(close) > 1 else price
    day_open = float(h["Open"].iloc[-1]) if has_today else None
    vol_hist = h["Volume"].iloc[:-1] if len(h) > 1 else h["Volume"]
    avg_vol = float(vol_hist.tail(20).mean()) if len(vol_hist) else None
    vol = float(h["Volume"].iloc[-1])
    return {
        "symbol": sym,
        "price": price,
        "prev_close": prev_close,
        "change_pct": (price / prev_close - 1) * 100 if prev_close else 0.0,
        "open": day_open,
        "gap_pct": (day_open / prev_close - 1) * 100 if day_open and prev_close else None,
        "day_high": float(h["High"].iloc[-1]),
        "day_low": float(h["Low"].iloc[-1]),
        "data_date": h.index[-1].date(),
        "volume": vol,
        "avg_volume": avg_vol,
        "rel_volume": (vol / avg_vol) if vol and avg_vol else None,
        "high_52w": float(h["High"].max()),
        "low_52w": float(h["Low"].min()),
        "sma": {n: float(close.tail(n).mean()) for n in (20, 50, 200) if len(close) >= n},
        "rsi": float(rsi(close).iloc[-1]) if len(close) > 20 else None,
        "earnings": next_earnings(t),
        "has_today": has_today,
        "chart_dates": close.tail(63).index.strftime("%b %d").tolist(),
        "chart_prices": [float(value) for value in close.tail(63)],
    }


def price_chart(sym, dates, prices):
    """Render the most recent three months of daily closing prices as an inline PNG."""
    fig = Figure(figsize=(6.4, 2.7), dpi=90)
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    x_values = list(range(len(prices)))
    ax.plot(x_values, prices, color="#1769aa", linewidth=1.7)
    ax.set_title(f"{sym} closing price - last 3 months")
    ax.set_ylabel("USD")
    ax.grid(axis="y", alpha=0.3)
    if len(prices) > 1:
        tick_indexes = sorted({
            round(index * (len(prices) - 1) / min(5, len(prices) - 1))
            for index in range(min(5, len(prices) - 1) + 1)
        })
    else:
        tick_indexes = [0]
    ax.set_xticks(tick_indexes)
    ax.set_xticklabels([dates[index] for index in tick_indexes], rotation=25, ha="right")
    fig.tight_layout()
    image = BytesIO()
    fig.savefig(image, format="png", dpi=90)
    return image.getvalue()


def live_quote(sym):
    """(price, volume_so_far) from 1-minute bars, or None."""
    try:
        h = yf.Ticker(sym).history(period="1d", interval="1m")
        if h is None or h.empty:
            return None
        return float(h["Close"].iloc[-1]), float(h["Volume"].sum())
    except Exception as e:  # noqa: BLE001
        log.warning("Live quote failed for %s: %s", sym, e)
        return None


_avg_vol_cache = {}


def avg_volume(sym):
    key = (dt.date.today().isoformat(), sym)
    if key not in _avg_vol_cache:
        try:
            h = yf.Ticker(sym).history(period="2mo", interval="1d", auto_adjust=False)
            vols = h["Volume"].iloc[:-1] if len(h) > 1 else h["Volume"]
            _avg_vol_cache[key] = float(vols.tail(20).mean()) if len(vols) else None
        except Exception:  # noqa: BLE001
            _avg_vol_cache[key] = None
    return _avg_vol_cache[key]


# --------------------------------------------------------------------------- #
# News analysis
# --------------------------------------------------------------------------- #
def get_news(sym, limit=8):
    try:
        items = yf.Ticker(sym).news or []
    except Exception as e:  # noqa: BLE001
        log.warning("News failed for %s: %s", sym, e)
        return []
    out = []
    for it in items[:limit]:
        c = it.get("content") or it
        title = (c.get("title") or "").strip()
        if not title:
            continue
        summary = (c.get("summary") or "").strip()
        link_obj = c.get("canonicalUrl") or c.get("clickThroughUrl") or {}
        url = (link_obj.get("url") if isinstance(link_obj, dict) else "") or c.get("link") or ""
        prov = c.get("provider")
        source = prov.get("displayName", "") if isinstance(prov, dict) else (c.get("publisher") or "")
        text = f"{title}. {summary}"
        low = text.lower()
        out.append({
            "id": str(it.get("id") or url or title),
            "title": title,
            "summary": summary,
            "url": url,
            "source": source,
            "score": sentiment.polarity_scores(text)["compound"],
            "tags": sorted({w for w in EVENT_WORDS if w in low}),
        })
    return out


def news_label(items):
    if not items:
        return "no recent news", 0.0
    avg = sum(i["score"] for i in items) / len(items)
    label = "positive" if avg >= 0.15 else "negative" if avg <= -0.15 else "neutral"
    return label, avg


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def fmt(x, d=2):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "n/a"
    return f"{x:,.{d}f}"


def now_stamp():
    n = dt.datetime.now(ET)
    return f"{n:%a %d %b %Y, %I:%M %p} ET  /  {n.astimezone(IST):%I:%M %p} IST"


def stock_section(s, snap, news, cfg, kind):
    sym = s["symbol"].upper()
    p, prev = snap["price"], snap["prev_close"]
    rows, flags = [], []

    rows.append(("Price", f"${fmt(p)}  ({snap['change_pct']:+.2f}% vs prev close ${fmt(prev)})"))
    if kind == "closed":
        rows.append(("Latest daily data", str(snap["data_date"])))
    if kind == "open" and snap["open"]:
        rows.append(("Open / gap", f"${fmt(snap['open'])}  ({snap['gap_pct']:+.2f}%)"))
        if abs(snap["gap_pct"]) >= 2:
            flags.append(f"Gap of {snap['gap_pct']:+.1f}% at the open")
    if kind in ("close", "closed") and snap["day_high"]:
        range_label = "Last session range" if kind == "closed" else "Day range"
        volume_label = "Last session volume" if kind == "closed" else "Volume"
        rows.append((range_label, f"${fmt(snap['day_low'])} - ${fmt(snap['day_high'])}"))
        if snap["volume"]:
            rv = snap["rel_volume"]
            rows.append((volume_label, f"{snap['volume']:,.0f}" + (f"  ({rv:.1f}x 20-day avg)" if rv else "")))
            if rv and rv >= cfg.get("unusual_volume_multiple", 1.5):
                flags.append(f"Unusual volume ({rv:.1f}x average)")

    rng = snap["high_52w"] - snap["low_52w"]
    pos = (p - snap["low_52w"]) / rng * 100 if rng else 0
    rows.append(("52-week range", f"${fmt(snap['low_52w'])} - ${fmt(snap['high_52w'])}  (price at {pos:.0f}% of range)"))
    if p >= 0.97 * snap["high_52w"]:
        flags.append("Near 52-week high")
    if p <= 1.03 * snap["low_52w"]:
        flags.append("Near 52-week low")

    if snap["sma"]:
        parts = [f"{n}d ${fmt(v)} ({'above' if p >= v else 'below'})" for n, v in snap["sma"].items()]
        rows.append(("Moving averages", ",  ".join(parts)))
    if snap["rsi"] is not None:
        r = snap["rsi"]
        tag = "overbought zone" if r >= 70 else "oversold zone" if r <= 30 else "neutral"
        rows.append(("RSI (14)", f"{r:.0f}  ({tag})"))
        if r >= 70 or r <= 30:
            flags.append(f"RSI {r:.0f} ({tag})")

    if snap["earnings"]:
        days = (snap["earnings"] - dt.datetime.now(ET).date()).days
        if days >= 0:
            rows.append(("Next earnings", f"{snap['earnings']}  (in {days} day{'s' if days != 1 else ''})"))
            if days <= 7:
                flags.append(f"Earnings in {days} day(s): expect bigger moves")

    lv = []
    if s.get("low") is not None:
        lv.append(f"low ${fmt(s['low'])}")
    if s.get("high") is not None:
        lv.append(f"high ${fmt(s['high'])}")
    if s.get("stop_loss") is not None:
        lv.append(f"stop ${fmt(s['stop_loss'])}")
    if lv:
        rows.append(("Your levels", ",  ".join(lv)))
    if s.get("high") is not None and p >= s["high"]:
        flags.append("Price is above your HIGH level")
    if s.get("low") is not None and p <= s["low"]:
        flags.append("Price is below your LOW level")
    if s.get("stop_loss") is not None and p <= s["stop_loss"]:
        flags.append("Price is at/below your STOP-LOSS")

    buy, qty, stop, tgt = s.get("buy_price"), s.get("quantity"), s.get("stop_loss"), s.get("high")
    if buy and qty:
        pl = (p - buy) * qty
        rows.append(("Your position", f"{qty} @ ${fmt(buy)}  ->  P/L {'+' if pl >= 0 else '-'}${abs(pl):,.2f} ({(p / buy - 1) * 100:+.1f}%)"))
    if buy and stop and buy > stop:
        risk_ps = buy - stop
        line = f"risk/share ${fmt(risk_ps)}"
        if tgt and tgt > buy:
            line += f",  reward/risk to your high level {(tgt - buy) / risk_ps:.1f}:1"
        acct, rpct = cfg.get("account_size"), cfg.get("risk_per_trade_pct")
        if acct and rpct:
            line += f",  max size at {rpct}% account risk: {math.floor(acct * rpct / 100 / risk_ps)} shares"
        rows.append(("Risk check", line))

    label, avg = news_label(news)
    return {
        "symbol": sym, "price": p, "change_pct": snap["change_pct"], "flags": flags,
        "rows": rows, "news": news, "news_label": label, "news_avg": avg,
        "rel_volume": snap["rel_volume"],
    }


def build_report(cfg, kind):
    today = dt.datetime.now(ET).date()
    sections, ctx, inline_images = [], [], {}
    for s in cfg["stocks"]:
        sym = s["symbol"].upper()
        snap = snapshot(sym, today)
        if not snap:
            sections.append({"symbol": sym, "error": "no data returned"})
            continue
        cid = f"stock-chart-{len(inline_images)}"
        inline_images[cid] = price_chart(sym, snap["chart_dates"], snap["chart_prices"])
        section = stock_section(s, snap, get_news(sym), cfg, kind)
        section["chart_cid"] = cid
        sections.append(section)
    for sym in cfg.get("market_context", ["SPY", "QQQ"]):
        sn = snapshot(sym.upper(), today)
        if sn:
            ctx.append((sym.upper(), sn["price"], sn["change_pct"]))

    title = {
        "open": "Market OPEN summary",
        "close": "Market CLOSE summary",
        "closed": "Market CLOSED update",
    }[kind]
    stamp = dt.datetime.now(ET)
    subject = f"{title} - {stamp:%d %b %Y}"
    if kind == "closed":
        subject = f"{title} - {stamp:%d %b %Y %I:%M %p ET}"
    return (
        subject,
        render_html(title, ctx, sections),
        render_text(title, ctx, sections),
        inline_images,
    )


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
FOOTER = ("Informational only, not financial advice. Data from Yahoo Finance (via yfinance) "
          "may be delayed or inaccurate. Sentiment scores are rough and can miss context.")


def color(v):
    return "#0a7d33" if v >= 0 else "#c0262d"


def render_html(title, ctx, sections):
    h = [f"<div style='font-family:Arial,sans-serif;max-width:720px'>",
         f"<h2 style='margin-bottom:2px'>{html.escape(title)}</h2>",
         f"<div style='color:#666;font-size:12px'>{now_stamp()}</div>"]
    if title == "Market CLOSED update":
        h.append("<p>Market is closed. Prices and indicators use the latest available daily data; "
                 "news reflects the latest items returned by Yahoo Finance.</p>")
    if ctx:
        h.append("<p><b>Market:</b> " + " &nbsp; ".join(
            f"{a} <span style='color:{color(c)}'>{c:+.2f}%</span>" for a, _, c in ctx) + "</p>")
    h.append("<table style='border-collapse:collapse;width:100%;font-size:14px'>"
             "<tr style='background:#f2f2f2'><th align=left>Symbol</th><th align=right>Price</th>"
             "<th align=right>Change</th><th align=left>News</th><th align=left>Flags</th></tr>")
    for s in sections:
        if "error" in s:
            h.append(f"<tr><td>{s['symbol']}</td><td colspan=4>{s['error']}</td></tr>")
            continue
        h.append(f"<tr style='border-top:1px solid #ddd'><td><b>{s['symbol']}</b></td>"
                 f"<td align=right>${fmt(s['price'])}</td>"
                 f"<td align=right style='color:{color(s['change_pct'])}'>{s['change_pct']:+.2f}%</td>"
                 f"<td>{s['news_label']}</td><td>{len(s['flags']) or '-'}</td></tr>")
    h.append("</table>")
    for s in sections:
        if "error" in s:
            continue
        h.append(f"<h3 style='margin:22px 0 4px'>{s['symbol']}</h3>")
        for f in s["flags"]:
            h.append(f"<div style='color:#b35c00'>&#9888; {html.escape(f)}</div>")
        h.append("<table style='font-size:13px;border-collapse:collapse'>")
        for k, v in s["rows"]:
            h.append(f"<tr><td style='color:#666;padding:2px 12px 2px 0;vertical-align:top'>{k}</td>"
                     f"<td>{html.escape(v)}</td></tr>")
        h.append("</table>")
        if s.get("chart_cid"):
            h.append(f"<div><img src='cid:{html.escape(s['chart_cid'])}' "
                     f"alt='{html.escape(s['symbol'])} closing price for the last 3 months' "
                     "style='display:block;width:100%;max-width:640px;height:auto'></div>")
        if s["news"]:
            h.append(f"<div style='margin-top:6px;font-size:13px'><b>News: {s['news_label']}</b> "
                     f"(avg score {s['news_avg']:+.2f})<ul style='margin:4px 0'>")
            for n in s["news"]:
                tag = f" <i style='color:#b35c00'>[{', '.join(n['tags'])}]</i>" if n["tags"] else ""
                t = html.escape(n["title"])
                link = f"<a href='{html.escape(n['url'])}'>{t}</a>" if n["url"] else t
                h.append(f"<li>{link} <span style='color:#888'>({n['score']:+.2f}, "
                         f"{html.escape(n['source'])})</span>{tag}")
                if n["summary"]:
                    h.append(f"<div>{html.escape(n['summary'])}</div>")
                h.append("</li>")
            h.append("</ul></div>")
    h.append(f"<hr><div style='color:#888;font-size:11px'>{FOOTER}</div></div>")
    return "".join(h)


def render_text(title, ctx, sections):
    L = [title, now_stamp(), ""]
    if title == "Market CLOSED update":
        L += ["Market is closed. Prices and indicators use the latest available daily data; "
              "news reflects the latest items returned by Yahoo Finance.", ""]
    if ctx:
        L.append("Market: " + "  ".join(f"{a} {c:+.2f}%" for a, _, c in ctx))
        L.append("")
    for s in sections:
        if "error" in s:
            L.append(f"{s['symbol']}: {s['error']}\n")
            continue
        L.append(f"== {s['symbol']}  ${fmt(s['price'])}  ({s['change_pct']:+.2f}%) ==")
        L += [f"  ! {f}" for f in s["flags"]]
        L += [f"  {k}: {v}" for k, v in s["rows"]]
        if s.get("chart_cid"):
            L.append("  Inline chart: daily closing prices for the last 3 months (view HTML email)")
        if s["news"]:
            L.append(f"  News: {s['news_label']} (avg {s['news_avg']:+.2f})")
            for n in s["news"]:
                tag = f" [{', '.join(n['tags'])}]" if n["tags"] else ""
                L.append(f"   - {n['title']} ({n['score']:+.2f}, {n['source']}){tag}")
                if n["summary"]:
                    L.append(f"     {n['summary']}")
                if n["url"]:
                    L.append(f"     {n['url']}")
        L.append("")
    L.append(FOOTER)
    return "\n".join(L)


def render_alert(alerts):
    """alerts = list of (headline, detail, url)"""
    h = ["<div style='font-family:Arial,sans-serif;max-width:640px'>",
         f"<h3>Stock alert</h3><div style='color:#666;font-size:12px'>{now_stamp()}</div><ul>"]
    t = [f"Stock alert - {now_stamp()}", ""]
    for head, detail, url in alerts:
        link = f" <a href='{html.escape(url)}'>link</a>" if url else ""
        h.append(f"<li><b>{html.escape(head)}</b><br>{html.escape(detail)}{link}</li>")
        t.append(f"* {head}\n  {detail}" + (f"\n  {url}" if url else ""))
    h.append(f"</ul><hr><div style='color:#888;font-size:11px'>{FOOTER}</div></div>")
    t += ["", FOOTER]
    return "".join(h), "\n".join(t)


# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #
def check_price_alerts(cfg, state):
    """Email once per crossing; re-arms when price returns inside your range."""
    alerts = []
    mult = cfg.get("unusual_volume_multiple", 1.5)
    for s in cfg["stocks"]:
        sym = s["symbol"].upper()
        q = live_quote(sym)
        if not q:
            continue
        price, vol = q
        low, high, stop = s.get("low"), s.get("high"), s.get("stop_loss")
        side = None
        if stop is not None and price <= stop:
            side = "stop"
        elif low is not None and price <= low:
            side = "low"
        elif high is not None and price >= high:
            side = "high"
        if side and side != state["sides"].get(sym):
            lvl = {"stop": stop, "low": low, "high": high}[side]
            word = {"stop": "hit STOP-LOSS", "low": "fell below LOW", "high": "rose above HIGH"}[side]
            extra = ""
            if s.get("buy_price") and s.get("quantity"):
                extra = f" Your P/L: {'+' if price >= s['buy_price'] else '-'}${abs((price - s['buy_price']) * s['quantity']):,.2f}."
            alerts.append((f"{sym} {word} ${fmt(lvl)}", f"Now ${fmt(price)}.{extra}", ""))
        state["sides"][sym] = side

        avg = avg_volume(sym)
        if avg and vol >= mult * avg and sym not in state["vol_alerted"]:
            state["vol_alerted"].append(sym)
            alerts.append((f"{sym} unusual volume",
                           f"{vol:,.0f} shares so far today = {vol / avg:.1f}x the 20-day average. Price ${fmt(price)}.", ""))
    return alerts


def check_news_alerts(cfg, state):
    """Alert on every newly discovered headline, skipping existing headlines on first run."""
    alerts = []
    seen = set(state["seen_news"])
    for s in cfg["stocks"]:
        sym = s["symbol"].upper()
        items = get_news(sym, limit=10)
        first_time = sym not in state["news_seeded"]
        for n in items:
            if n["id"] in seen:
                continue
            seen.add(n["id"])
            state["seen_news"].append(n["id"])
            if first_time:
                continue  # don't flood with old headlines on first run
            tone = "positive" if n["score"] > 0.15 else "negative" if n["score"] < -0.15 else "neutral"
            source = f"Source: {n['source'] or 'unknown'}."
            summary = f" Summary: {n['summary']}" if n["summary"] else ""
            tags = f" Keywords: {', '.join(n['tags'])}." if n["tags"] else ""
            alerts.append((f"{sym} news ({tone}, {n['score']:+.2f}): {n['title']}",
                           f"{source}{summary}{tags}", n["url"]))
        if first_time:
            state["news_seeded"].append(sym)
    return alerts


def send_alerts(cfg, alerts):
    if not alerts:
        return
    subject = alerts[0][0] if len(alerts) == 1 else f"{len(alerts)} stock alerts: " + alerts[0][0]
    html_body, text_body = render_alert(alerts)
    send_email(cfg, "ALERT: " + subject[:120], html_body, text_body)


# --------------------------------------------------------------------------- #
# Scheduler loop
# --------------------------------------------------------------------------- #
_sched_cache = {}


def schedule_for(day):
    """(open, close) in ET for a trading day, or None. Handles holidays and early closes."""
    if day not in _sched_cache:
        sc = nyse.schedule(start_date=day, end_date=day)
        _sched_cache.clear()
        _sched_cache[day] = None if sc.empty else (
            sc.iloc[0]["market_open"].tz_convert(ET), sc.iloc[0]["market_close"].tz_convert(ET))
    return _sched_cache[day]


def run_loop():
    state = load_state()
    log.info("Watcher started. Monitoring US sessions and closed-market reports...")
    while True:
        try:
            cfg = load_config()  # re-read each cycle: edit levels without restarting
            now = dt.datetime.now(ET)
            today = now.date()
            if state.get("date") != str(today):
                state = new_day_state(state, today)
            sched = schedule_for(today)
            market_open = False
            if sched:
                open_t, close_t = sched
                grace = dt.timedelta(minutes=2)

                if now >= open_t + grace and not state["sent_open"]:
                    state["sent_open"] = True
                    if now <= open_t + dt.timedelta(minutes=45):
                        send_email(cfg, *build_report(cfg, "open"))
                    save_state(state)

                market_open = open_t <= now <= close_t
                if market_open:
                    iv = cfg.get("check_interval_minutes", 5) * 60
                    if time.time() - state["last_alert_check"] >= iv:
                        state["last_alert_check"] = time.time()
                        send_alerts(cfg, check_price_alerts(cfg, state))
                        save_state(state)
                    nv = cfg.get("news_check_minutes", 15) * 60
                    if time.time() - state["last_news_check"] >= nv:
                        state["last_news_check"] = time.time()
                        send_alerts(cfg, check_news_alerts(cfg, state))
                        save_state(state)

                if now >= close_t + grace and not state["sent_close"]:
                    state["sent_close"] = True
                    if now <= close_t + dt.timedelta(hours=3):
                        state["last_closed_report"] = time.time()
                        save_state(state)
                        send_email(cfg, *build_report(cfg, "close"))
                    save_state(state)
            if not market_open:
                report_interval = cfg.get("closed_market_report_hours", 4) * 60 * 60
                now_epoch = time.time()
                if now_epoch - state.get("last_closed_report", 0) >= report_interval:
                    state["last_closed_report"] = now_epoch
                    save_state(state)
                    send_email(cfg, *build_report(cfg, "closed"))
        except Exception:  # noqa: BLE001
            log.exception("Loop error (will keep running)")
        time.sleep(30)


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-email", action="store_true", help="send a test email and exit")
    ap.add_argument("--dashboard", action="store_true",
                    help="run the local stock editor alongside the watcher")
    ap.add_argument("--now", choices=["open", "close", "closed", "alerts", "news"],
                    help="run one task immediately (for testing) and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.dashboard and (args.test_email or args.now):
        ap.error("--dashboard can only be used with continuous monitoring.")
    cfg = load_config()

    if args.test_email:
        send_email(cfg, "Stock watcher test", "<p>It works.</p>", "It works.")
    elif args.dashboard:
        from dashboard import start_dashboard

        start_dashboard()
        run_loop()
    elif args.now in ("open", "close", "closed"):
        send_email(cfg, *build_report(cfg, args.now))
    elif args.now == "alerts":
        st = new_day_state({}, dt.datetime.now(ET).date())
        a = check_price_alerts(cfg, st)
        print(f"{len(a)} alert(s)")
        send_alerts(cfg, a)
    elif args.now == "news":
        st = new_day_state({}, dt.datetime.now(ET).date())
        check_news_alerts(cfg, st)          # first pass only seeds
        for s in cfg["stocks"]:
            for n in get_news(s["symbol"].upper(), 5):
                print(f"{s['symbol']}  {n['score']:+.2f}  {n['tags']}  {n['title']}")
    else:
        run_loop()


if __name__ == "__main__":
    main()

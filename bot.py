#!/usr/bin/env python3
"""Live long-only momentum bot for predicted-stocks-week-01 (Python stdlib only).

Runs on our own machine for the whole race week against https://api.predicted.gg.
Strategy: hold a symbol only while its latest price is above the mean of its last 20
completed daily closes; sell it when the price drops below.  Sizing is deliberately small
because the race is scored by MPPM(gamma=10), which punishes variance and drawdown.

Environment variables (no secrets live in this file):
  CT_API_KEY         predicted.gg agent API key (required)
  RACE_COMMIT8       first 8 hex chars of the submitted commit (required, used in tags)
  BOT_STATE          state file path (default: bot_state.json next to this file)
  POLL_SECONDS       seconds between cycles (default 120)
  PREDICTED_API_URL  API base URL (default https://api.predicted.gg)
  GATE_EXTRA_SYMBOLS extra liquid symbols for the fill-gate round trip (default "QQQ,IWM,DIA")
Run `python3 bot.py --once` for a single cycle.
"""

import datetime as dt
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- configuration

API_BASE = (os.environ.get("PREDICTED_API_URL", "").strip() or "https://api.predicted.gg").rstrip("/")
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SYMBOLS = ("SPY", "AAPL", "NVDA", "MSFT", "AMZN")
SMA_DAYS = 20
MAX_POSITION_FRAC = 0.20   # per symbol, of equity
MAX_GROSS_FRAC = 0.75      # total long exposure, of equity
CASH_BUFFER_FRAC = 0.02    # cash never spent
DRAWDOWN_STOP = 0.06       # from pinned start equity -> flatten and stop forever
REBALANCE_BAND_FRAC = 0.01  # ignore drifts smaller than 1% of equity
MIN_ORDER_USD = 1.0
MIN_FILLS = 10
GATE_MAX_USD = 10.0
GATE_EQUITY_FRAC = 0.005
PENDING_TTL_SEC = 600      # forget an unconfirmable order reservation after this long
PENDING_HARD_TTL_SEC = 4 * 3600  # backstop even for orders the API still reports open
GATE_LEG_GRACE_SEC = 300   # wait this long for a gate buy to show up in positions
GATE_MAX_TRIPS = 10        # hard cap on round trips if fills can't be confirmed
PRICE_MAX_AGE_SEC = 900    # intraday price older than this is treated as missing
PRICE_SANITY_FRAC = 0.25   # reject prices this far from the last daily close
DAILY_CACHE_SEC = 1800
DEFAULT_POLL_SECONDS = 120

UTC = dt.timezone.utc
WINDOW_START = dt.datetime(2026, 12, 23, 4, 13, tzinfo=UTC)
RACE_END = dt.datetime(2026, 12, 30, 22, 13, tzinfo=UTC)


def _utc(day, hour, minute):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=UTC)


# NYSE regular sessions of the race week, fixed in UTC (EST = UTC-5).
SESSIONS = {
    dt.date(2026, 12, 23): (_utc(23, 14, 30), _utc(23, 21, 0)),
    dt.date(2026, 12, 24): (_utc(24, 14, 30), _utc(24, 18, 0)),  # early close 13:00 ET
    # 25 Dec holiday, 26-27 Dec weekend: closed
    dt.date(2026, 12, 28): (_utc(28, 14, 30), _utc(28, 21, 0)),
    dt.date(2026, 12, 29): (_utc(29, 14, 30), _utc(29, 21, 0)),
    dt.date(2026, 12, 30): (_utc(30, 14, 30), _utc(30, 21, 0)),
}
FINAL_DAY = dt.date(2026, 12, 30)
WIND_DOWN_START = _utc(30, 20, 13)
WIND_DOWN_MINUTES = 30
LIQUIDATE_START = _utc(30, 20, 45)
LIQUIDATE_TARGET = _utc(30, 21, 30)

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
TERMINAL_STATUSES = {"filled", "canceled", "cancelled", "rejected", "expired", "done_for_day", "replaced"}
FILLED_STATUSES = {"filled", "partially_filled", "partial", "partially-filled"}


def log(msg):
    stamp = dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("[%s] %s" % (stamp, msg), flush=True)


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    if not isinstance(text, str) or not text:
        return None
    try:
        t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def to_float(value, default=0.0):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


# ---------------------------------------------------------------- calendar

class Phase:
    """What the bot may do at a given instant."""

    def __init__(self, name, can_trade, allow_buys, exposure_scale, liquidate_all, final_session):
        self.name = name
        self.can_trade = can_trade
        self.allow_buys = allow_buys
        self.exposure_scale = exposure_scale
        self.liquidate_all = liquidate_all
        self.final_session = final_session

    def __repr__(self):
        return "Phase(%s, trade=%s, buys=%s, scale=%.3f, liquidate=%s)" % (
            self.name, self.can_trade, self.allow_buys, self.exposure_scale, self.liquidate_all)


def session_bounds(now):
    return SESSIONS.get(now.astimezone(UTC).date())


def market_phase(now):
    now = now.astimezone(UTC)
    final = now.date() == FINAL_DAY
    bounds = session_bounds(now)
    if bounds is None or not (bounds[0] <= now < bounds[1]):
        name = "finished" if now >= bounds_close_final() else "closed"
        return Phase(name, False, False, 0.0, False, False)
    if final and now >= LIQUIDATE_START:
        return Phase("liquidate", True, False, 0.0, True, True)
    if final and now >= WIND_DOWN_START:
        elapsed = (now - WIND_DOWN_START).total_seconds() / 60.0
        scale = max(0.0, 1.0 - elapsed / WIND_DOWN_MINUTES)
        return Phase("wind_down", True, False, scale, False, True)
    return Phase("normal", True, True, 1.0, False, final)


def bounds_close_final():
    return SESSIONS[FINAL_DAY][1]


def seconds_until_next_open(now):
    now = now.astimezone(UTC)
    future = sorted(b[0] for b in SESSIONS.values() if b[0] > now)
    return (future[0] - now).total_seconds() if future else None


# ---------------------------------------------------------------- signal

def sma(values, n=SMA_DAYS):
    vals = [v for v in values if v is not None]
    if len(vals) < n:
        return None
    window = vals[-n:]
    return sum(window) / float(n)


def momentum_signal(price, daily_closes, n=SMA_DAYS):
    """True = hold/buy, False = sell, None = unknown (missing data: do nothing)."""
    if price is None or price <= 0:
        return None
    avg = sma(daily_closes, n)
    if avg is None:
        return None
    return price > avg


def parse_chart(doc):
    """Return (timestamps, closes, meta) from a Yahoo chart response, or None."""
    try:
        result = doc["chart"]["result"][0]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(result, dict):
        return None
    stamps = result.get("timestamp") or []
    try:
        closes = result["indicators"]["quote"][0].get("close") or []
    except (KeyError, IndexError, TypeError, AttributeError):
        closes = []
    meta = result.get("meta") or {}
    n = min(len(stamps), len(closes))
    return list(stamps[:n]), list(closes[:n]), meta


def completed_daily_closes(parsed, now):
    """Daily closes of sessions strictly before today's exchange date."""
    stamps, closes, meta = parsed
    offset = int(to_float(meta.get("gmtoffset"), -18000))
    today = (now.astimezone(UTC) + dt.timedelta(seconds=offset)).date()
    out = []
    for ts, close in zip(stamps, closes):
        if close is None or to_float(close) <= 0:
            continue
        day = (dt.datetime.fromtimestamp(int(ts), UTC) + dt.timedelta(seconds=offset)).date()
        if day >= today:
            continue
        out.append(float(close))
    return out


def latest_intraday_price(parsed, now, max_age=PRICE_MAX_AGE_SEC):
    """Last non-null minute close that is fresh enough, else regularMarketPrice if fresh."""
    stamps, closes, meta = parsed
    now_ts = now.timestamp()
    for ts, close in zip(reversed(stamps), reversed(closes)):
        if close is None or to_float(close) <= 0:
            continue
        if now_ts - int(ts) <= max_age:
            return float(close)
        break
    rmp = to_float(meta.get("regularMarketPrice"))
    rmt = to_float(meta.get("regularMarketTime"))
    if rmp > 0 and rmt > 0 and now_ts - rmt <= max_age:
        return rmp
    return None


def sane_price(price, daily_closes):
    if price is None or price <= 0:
        return None
    if daily_closes:
        ref = daily_closes[-1]
        if abs(price / ref - 1.0) > PRICE_SANITY_FRAC:
            return None
    return price


# ---------------------------------------------------------------- sizing / planning

def gross_cap(equity, scale=1.0):
    return max(0.0, equity * MAX_GROSS_FRAC * max(0.0, min(1.0, scale)))


def drawdown_breached(start_equity, equity, limit=DRAWDOWN_STOP):
    if not start_equity or start_equity <= 0 or equity is None:
        return False
    return equity <= start_equity * (1.0 - limit)


def floor_qty(q):
    return math.floor(q * 1e6 + 1e-9) / 1e6


def fmt_qty(q):
    return ("%.6f" % floor_qty(q)).rstrip("0").rstrip(".")


def sell_all(sym, h, reason):
    return {"symbol": sym, "side": "sell", "qty": h["qty"], "full": True, "reason": reason}


def sell_value(sym, h, value, reason):
    if h["value"] <= 0 or h["qty"] <= 0:
        return None
    if value >= h["value"] - 1e-9:
        return sell_all(sym, h, reason)
    qty = floor_qty(h["qty"] * value / h["value"])
    if qty <= 0:
        return None
    return {"symbol": sym, "side": "sell", "qty": qty, "full": False, "reason": reason}


def plan_rebalance(equity, cash, holdings, signals, phase, exclude=()):
    """Turn signals + holdings into order intents.  Sells come first in the list.

    holdings: {sym: {"qty": float, "value": float}} (already net of pending sells)
    signals:  {sym: True | False | None}
    """
    if equity <= 0 or not phase.can_trade:
        return []
    band = max(MIN_ORDER_USD, REBALANCE_BAND_FRAC * equity)
    held = {s: h for s, h in holdings.items() if s not in exclude and h["qty"] > 0}
    sells, buys = [], []

    if phase.liquidate_all:
        return [sell_all(s, h, "final liquidation") for s, h in sorted(held.items())]

    # Hard per-position cap applies to everything, whatever the signal.
    pos_cap = MAX_POSITION_FRAC * equity
    trimmed = {}
    for s, h in sorted(held.items()):
        if signals.get(s) is False:
            sells.append(sell_all(s, h, "below %d-day SMA" % SMA_DAYS))
            trimmed[s] = 0.0
        elif h["value"] > pos_cap + band:
            intent = sell_value(s, h, h["value"] - pos_cap, "position cap")
            if intent:
                sells.append(intent)
            trimmed[s] = pos_cap
        else:
            trimmed[s] = h["value"]

    cap = gross_cap(equity, phase.exposure_scale)
    if not phase.allow_buys:
        total = sum(trimmed.values())
        if total > cap + band:
            ratio = cap / total if total > 0 else 0.0
            for s, h in sorted(held.items()):
                if trimmed[s] <= 0:
                    continue
                target = trimmed[s] * ratio
                excess = h["value"] - target
                if target < band:
                    excess = h["value"]
                intent = sell_value(s, h, excess, "wind-down to %.0f%%" % (100 * phase.exposure_scale * MAX_GROSS_FRAC))
                if intent:
                    sells = [x for x in sells if x["symbol"] != s] + [intent]
        return sells

    unknown_value = sum(v for s, v in trimmed.items() if signals.get(s) is None)
    bullish = sorted(s for s, sig in signals.items() if sig is True and s not in exclude)
    if not bullish:
        return sells
    per = min(pos_cap, max(0.0, cap - unknown_value) / len(bullish))
    budget = max(0.0, cash - CASH_BUFFER_FRAC * equity)
    for s in bullish:
        cur = trimmed.get(s, 0.0)
        if cur > per + band:
            h = held[s]
            intent = sell_value(s, h, h["value"] - per, "rebalance to target")
            if intent:
                sells = [x for x in sells if x["symbol"] != s] + [intent]
        elif per - cur >= band:
            amount = min(per - cur, budget)
            if amount >= MIN_ORDER_USD:
                buys.append({"symbol": s, "side": "buy", "notional": round(amount - 0.005, 2),
                             "reason": "above %d-day SMA" % SMA_DAYS})
                budget -= amount
    return sells + buys


def gate_trade_size(equity):
    return math.floor(min(GATE_MAX_USD, GATE_EQUITY_FRAC * equity) * 100) / 100.0


def plan_gate_buys(phase, halted, fill_count, open_legs, holdings, equity, cash, candidates, bad=()):
    """Small round-trip buys to reach MIN_FILLS on the final session (risk first)."""
    if halted or not phase.final_session or not phase.allow_buys or equity <= 0:
        return []
    need = MIN_FILLS - fill_count - len(open_legs)  # each open leg will add its sell fill
    if need <= 0:
        return []
    size = gate_trade_size(equity)
    if size < MIN_ORDER_USD:
        return []
    exposure = sum(h["value"] for h in holdings.values())
    budget = max(0.0, cash - CASH_BUFFER_FRAC * equity)
    room = gross_cap(equity, phase.exposure_scale) - exposure
    out = []
    for sym in candidates:
        if len(out) >= math.ceil(need / 2.0):
            break
        if sym in open_legs or sym in bad or holdings.get(sym, {}).get("qty", 0) > 0:
            continue
        if size > room or size > budget:
            break
        out.append({"symbol": sym, "side": "buy", "notional": size, "reason": "fill gate round trip", "gate": True})
        room -= size
        budget -= size
    return out


# ---------------------------------------------------------------- state

def default_state_path():
    return os.environ.get("BOT_STATE", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "bot_state.json")


def new_state():
    return {
        "version": 1,
        "seq": 0,
        "start_equity": None,
        "start_equity_at": None,
        "halted": False,
        "halted_at": None,
        "halt_reason": None,
        "filled_order_ids": [],
        "pending_orders": {},
        "gate_legs": {},
        "gate_bad_symbols": [],
        "gate_trips": 0,
    }


def load_state(path):
    state = new_state()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("state is not a JSON object")
    except FileNotFoundError:
        return state
    except (OSError, ValueError) as exc:
        # Never reuse a tag: move the broken file aside and restart the counter from the clock.
        bad = "%s.corrupt-%d" % (path, int(time.time()))
        try:
            os.replace(path, bad)
        except OSError:
            pass
        log("WARNING: state file %s unreadable (%s); moved to %s, seq reseeded from clock" % (path, exc, bad))
        state["seq"] = int(time.time())
        return state
    state.update({k: v for k, v in data.items() if k in state})
    state["seq"] = int(to_float(state.get("seq"), 0))
    state["halted"] = bool(state.get("halted"))
    if not isinstance(state.get("filled_order_ids"), list):
        state["filled_order_ids"] = []
    for key in ("pending_orders", "gate_legs"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    if not isinstance(state.get("gate_bad_symbols"), list):
        state["gate_bad_symbols"] = []
    state["gate_trips"] = int(to_float(state.get("gate_trips"), 0))
    return state


def save_state(path, state):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def make_tag(commit8, seq):
    return "mf1.%s.%d" % (commit8, seq)


def next_tag(state, path, commit8):
    """Reserve the next tag and persist the counter BEFORE the order is sent."""
    state["seq"] = int(state.get("seq", 0)) + 1
    save_state(path, state)
    return make_tag(commit8, state["seq"])


def pin_start_equity(state, equity, now):
    if state.get("start_equity") is None and equity and equity > 0:
        state["start_equity"] = float(equity)
        state["start_equity_at"] = iso(now)
        return True
    return False


# ---------------------------------------------------------------- HTTP

class ApiError(Exception):
    def __init__(self, status, body, path):
        Exception.__init__(self, "HTTP %s %s: %s" % (status, path, body[:300]))
        self.status = status
        self.body = body
        self.path = path


class SessionClosed(ApiError):
    pass


class TransientError(Exception):
    pass


def is_session_closed(status, body):
    return status == 422 and "session_closed" in (body or "")


def http_request(url, method="GET", headers=None, payload=None, timeout=20, retries=3):
    """JSON request with browser UA.  GETs retry transient errors; POSTs never auto-retry
    (an ambiguous failure could otherwise place a duplicate order)."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9"}
    hdrs.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    attempts = retries if method == "GET" else 1
    path = urllib.parse.urlsplit(url).path
    last = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(min(2 ** attempt, 10))
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            if is_session_closed(exc.code, body):
                raise SessionClosed(exc.code, body, path)
            if exc.code in (408, 425, 429) or exc.code >= 500:
                last = TransientError("HTTP %s %s: %s" % (exc.code, path, body[:200]))
                continue
            raise ApiError(exc.code, body, path)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ValueError) as exc:
            last = TransientError("%s %s: %s" % (method, path, exc))
            continue
    raise last


class PredictedApi:
    def __init__(self, api_key, base=API_BASE):
        self.base = base
        self.headers = {"Authorization": "Bearer %s" % api_key}

    def get(self, path):
        return http_request(self.base + path, "GET", self.headers)

    def post(self, path, payload):
        return http_request(self.base + path, "POST", self.headers, payload)


def unwrap(doc, key):
    if isinstance(doc, dict) and isinstance(doc.get(key), dict):
        return doc[key]
    return doc if isinstance(doc, dict) else {}


def read_account(doc):
    acct = unwrap(doc, "account")
    equity = None
    for k in ("equity", "portfolio_value", "net_liquidation", "nav"):
        if acct.get(k) is not None:
            equity = to_float(acct.get(k), None)
            break
    cash = None
    for k in ("cash", "buying_power", "available_cash"):
        if acct.get(k) is not None:
            cash = to_float(acct.get(k), None)
            break
    return equity, cash


def read_positions(doc, prices=None):
    """{sym: {"qty", "value", "price"}} for long stock positions."""
    prices = prices or {}
    items = doc.get("items") if isinstance(doc, dict) else doc
    out = {}
    for p in items or []:
        if not isinstance(p, dict):
            continue
        ac = str(p.get("asset_class") or "stock").lower()
        if ac not in ("stock", "us_equity", "equity"):
            continue
        sym = str(p.get("symbol") or "").upper()
        qty = to_float(p.get("qty"))
        if not sym or qty <= 0:
            continue
        price = prices.get(sym) or to_float(p.get("mark_price")) or to_float(p.get("current_price"))
        value = qty * price if price else abs(to_float(p.get("market_value")))
        if not price and value:
            price = value / qty
        raw = p.get("qty")
        qty_str = raw if isinstance(raw, str) and re.match(r"^\d+(\.\d+)?$", raw) else fmt_qty(qty)
        out[sym] = {"qty": qty, "value": value, "price": price or 0.0, "qty_str": qty_str}
    return out


def order_fields(doc):
    order = unwrap(doc, "order")
    receipt = doc.get("receipt") if isinstance(doc, dict) and isinstance(doc.get("receipt"), dict) else {}
    oid = receipt.get("order_id") or order.get("id") or order.get("order_id")
    status = str(order.get("status") or "").lower()
    filled_qty = to_float(order.get("filled_qty", order.get("filled_quantity")))
    return (str(oid) if oid else None), status, filled_qty


# ---------------------------------------------------------------- price feed

class YahooFeed:
    def __init__(self):
        self.daily = {}  # sym -> (fetched_at, exchange_date, closes)

    def _chart(self, sym, rng, interval):
        url = "%s%s?range=%s&interval=%s&includePrePost=false" % (
            YAHOO_CHART, urllib.parse.quote(sym), rng, interval)
        return parse_chart(http_request(url, "GET", retries=2, timeout=15))

    def daily_closes(self, sym, now):
        cached = self.daily.get(sym)
        if cached and time.time() - cached[0] < DAILY_CACHE_SEC and cached[1] == now.date():
            return cached[2]
        parsed = self._chart(sym, "3mo", "1d")
        if not parsed:
            raise TransientError("empty daily chart for %s" % sym)
        closes = completed_daily_closes(parsed, now)
        self.daily[sym] = (time.time(), now.date(), closes)
        return closes

    def latest(self, sym, now):
        parsed = self._chart(sym, "1d", "1m")
        if not parsed:
            raise TransientError("empty intraday chart for %s" % sym)
        return latest_intraday_price(parsed, now)

    def snapshot(self, symbols, now):
        """{sym: (price or None, closes or [])}; failures become None, never raise."""
        out = {}
        for sym in symbols:
            closes, price = [], None
            try:
                closes = self.daily_closes(sym, now)
                price = sane_price(self.latest(sym, now), closes)
            except Exception as exc:  # feed problems must never crash the loop
                log("feed: %s unavailable (%s)" % (sym, exc))
            out[sym] = (price, closes)
        return out


# ---------------------------------------------------------------- bot

class Bot:
    def __init__(self, api, commit8, state_path, feed=None, gate_extra=()):
        self.api = api
        self.commit8 = commit8
        self.state_path = state_path
        self.state = load_state(state_path)
        self.feed = feed or YahooFeed()
        self.gate_candidates = list(SYMBOLS) + [s for s in gate_extra if s not in SYMBOLS]
        self.fills_endpoint_ok = True
        self.fills_endpoint_count = 0
        self.order_status_ok = True

    def save(self):
        save_state(self.state_path, self.state)

    # -- fill accounting ------------------------------------------------
    def fill_count(self):
        return max(len(self.state["filled_order_ids"]), self.fills_endpoint_count)

    def mark_filled(self, order_id):
        if order_id and order_id not in self.state["filled_order_ids"]:
            self.state["filled_order_ids"].append(order_id)

    def refresh_pending(self, now):
        pend = self.state["pending_orders"]
        for cid in list(pend):
            rec = pend[cid]
            oid = rec.get("order_id")
            created = parse_iso(rec.get("created_at")) or now
            confirmed_open = False
            if oid and self.order_status_ok:
                try:
                    _, status, filled_qty = order_fields(self.api.get("/v1/orders/%s" % urllib.parse.quote(oid)))
                    rec["status"] = status
                    rec["filled_qty"] = filled_qty
                    if status in FILLED_STATUSES or filled_qty > 0:
                        self.mark_filled(oid)
                    if status in TERMINAL_STATUSES:
                        del pend[cid]
                        continue
                    confirmed_open = bool(status)
                except ApiError as exc:
                    if exc.status in (404, 405, 501):
                        log("order status endpoint unavailable (%s); relying on POST status + /v1/fills" % exc.status)
                        self.order_status_ok = False
                    else:
                        log("order status %s: %s" % (oid, exc))
                except TransientError as exc:
                    log("order status %s: %s" % (oid, exc))
            ttl = PENDING_HARD_TTL_SEC if confirmed_open else PENDING_TTL_SEC
            if (now - created).total_seconds() > ttl:
                log("pending %s (%s) expired from reservations" % (cid, rec.get("status")))
                del pend[cid]
        self.refresh_fills_endpoint()

    def refresh_fills_endpoint(self):
        if not self.fills_endpoint_ok:
            return
        try:
            doc = self.api.get("/v1/fills")
        except ApiError as exc:
            if exc.status in (400, 404, 405, 501):
                self.fills_endpoint_ok = False
            log("fills endpoint: %s" % exc)
            return
        except TransientError as exc:
            log("fills endpoint: %s" % exc)
            return
        items = doc.get("items") if isinstance(doc, dict) else doc
        orders = set()
        for f in items or []:
            if not isinstance(f, dict):
                continue
            if str(f.get("asset_class") or "stock").lower() != "stock":
                continue
            t = parse_iso(f.get("filled_at") or f.get("timestamp") or f.get("created_at"))
            if t is not None and t < WINDOW_START:
                continue
            key = f.get("order_id") or f.get("id")
            if key:
                orders.add(str(key))
        self.fills_endpoint_count = max(self.fills_endpoint_count, len(orders))

    def pending_adjustments(self):
        sell_qty, buy_usd = {}, {}
        for rec in self.state["pending_orders"].values():
            sym = rec.get("symbol")
            if rec.get("side") == "sell":
                # Only the unfilled remainder is still "in flight"; the filled part already left positions.
                left = max(0.0, to_float(rec.get("qty")) - to_float(rec.get("filled_qty")))
                sell_qty[sym] = sell_qty.get(sym, 0.0) + left
            elif rec.get("side") == "buy":
                buy_usd[sym] = buy_usd.get(sym, 0.0) + to_float(rec.get("notional"))
        return sell_qty, buy_usd

    # -- orders ---------------------------------------------------------
    def submit(self, intent, now, qty_text=None):
        tag = next_tag(self.state, self.state_path, self.commit8)
        body = {
            "symbol": intent["symbol"],
            "asset_class": "stock",
            "side": intent["side"],
            "type": "market",
            "time_in_force": "day",
            "client_order_id": tag,
        }
        if intent["side"] == "buy":
            body["notional"] = "%.2f" % intent["notional"]
        else:
            body["qty"] = qty_text or fmt_qty(intent["qty"])
        try:
            resp = self.api.post("/v1/orders", body)
        except SessionClosed:
            raise
        except ApiError as exc:
            log("order %s %s %s rejected: %s" % (tag, intent["side"], intent["symbol"], exc))
            return None
        except TransientError as exc:
            # Ambiguous: the order may exist.  Reserve it briefly so we don't double up.
            log("order %s %s %s outcome unknown: %s" % (tag, intent["side"], intent["symbol"], exc))
            self.state["pending_orders"][tag] = {
                "order_id": None, "symbol": intent["symbol"], "side": intent["side"],
                "qty": body.get("qty"), "notional": body.get("notional"),
                "created_at": iso(now), "status": "unknown"}
            self.save()
            return "unknown"
        oid, status, filled_qty = order_fields(resp)
        log("order %s %s %s %s -> id=%s status=%s (%s)" % (
            tag, intent["side"], body.get("qty") or ("$" + body["notional"]), intent["symbol"],
            oid, status or "?", intent.get("reason", "")))
        if status in FILLED_STATUSES or filled_qty > 0:
            self.mark_filled(oid or tag)
        if status not in TERMINAL_STATUSES:
            self.state["pending_orders"][tag] = {
                "order_id": oid, "symbol": intent["symbol"], "side": intent["side"],
                "qty": body.get("qty"), "notional": body.get("notional"),
                "filled_qty": filled_qty, "created_at": iso(now), "status": status}
        self.save()
        if status == "rejected":
            return None
        return oid or tag

    # -- one cycle ------------------------------------------------------
    def cycle(self, now=None):
        now = now or dt.datetime.now(UTC)
        phase = market_phase(now)
        st = self.state

        if not phase.can_trade:
            if st.get("start_equity") is None:
                equity, _ = read_account(self.api.get("/v1/account"))
                if pin_start_equity(st, equity, now):
                    log("start equity pinned at %.2f" % equity)
                    self.save()
            if now.date() == FINAL_DAY and SESSIONS[FINAL_DAY][1] <= now < LIQUIDATE_TARGET:
                pos = read_positions(self.api.get("/v1/positions"))
                if pos:
                    log("WARNING: market closed with open positions %s; cannot trade until a session opens"
                        % sorted(pos))
            return phase.name

        equity, cash = read_account(self.api.get("/v1/account"))
        if equity is None or equity <= 0:
            log("account equity unavailable; skipping cycle")
            return "no_equity"
        if cash is None:
            cash = 0.0  # unknown cash: never buy on a guess
        if pin_start_equity(st, equity, now):
            log("start equity pinned at %.2f" % equity)
        self.refresh_pending(now)

        if not st["halted"] and drawdown_breached(st["start_equity"], equity):
            st["halted"] = True
            st["halted_at"] = iso(now)
            st["halt_reason"] = "equity %.2f <= %.0f%% below start %.2f" % (
                equity, DRAWDOWN_STOP * 100, st["start_equity"])
            log("DRAWDOWN STOP: " + st["halt_reason"])
        self.save()

        need_prices = not (st["halted"] or phase.liquidate_all)
        snap = self.feed.snapshot(SYMBOLS, now) if need_prices else {}
        prices = {s: p for s, (p, _) in snap.items() if p}
        holdings = read_positions(self.api.get("/v1/positions"), prices)

        pend_sell, pend_buy = self.pending_adjustments()
        net = {}
        for sym, h in holdings.items():
            qty = h["qty"] - pend_sell.get(sym, 0.0)
            if qty > 1e-9:
                net[sym] = {"qty": qty, "value": qty * h["price"] if h["price"] else h["value"], "price": h["price"]}
        for sym, usd in pend_buy.items():
            net.setdefault(sym, {"qty": 0.0, "value": 0.0, "price": prices.get(sym, 0.0)})
            net[sym]["value"] += usd
        cash_avail = cash - sum(pend_buy.values())

        intents = []
        legs = st["gate_legs"]
        if st["halted"]:
            intents = [sell_all(s, h, "drawdown stop") for s, h in sorted(net.items()) if h["qty"] > 0]
            legs.clear()
        else:
            # Close gate round-trip legs first (always a full sell of what we hold).
            for sym in list(legs):
                leg = legs[sym]
                h = net.get(sym)
                if leg.get("selling"):
                    if sym not in pend_sell:
                        del legs[sym]  # sold (or sell rejected: momentum logic owns any residue)
                elif h and h["qty"] > 0 and sym not in pend_buy:
                    intents.append(sell_all(sym, h, "fill gate round trip close"))
                    leg["selling"] = True
                elif not leg.get("selling") and sym not in pend_buy:
                    age = (now - (parse_iso(leg.get("opened_at")) or now)).total_seconds()
                    if age > GATE_LEG_GRACE_SEC:
                        log("gate leg %s never showed a position; dropping" % sym)
                        del legs[sym]
            signals = {s: momentum_signal(p, closes) for s, (p, closes) in snap.items()}
            intents += plan_rebalance(equity, cash_avail, net, signals, phase, exclude=set(legs))
            if st["gate_trips"] < GATE_MAX_TRIPS:
                gate = plan_gate_buys(phase, st["halted"], self.fill_count(), legs, net, equity,
                                      cash_avail - sum(i.get("notional", 0.0) for i in intents),
                                      self.gate_candidates,
                                      set(st["gate_bad_symbols"]) | {i["symbol"] for i in intents})
                intents += gate[:GATE_MAX_TRIPS - st["gate_trips"]]

        log("cycle %s equity=%.2f cash=%.2f fills=%d holdings=%s intents=%d" % (
            phase.name, equity, cash, self.fill_count(),
            {s: round(h["value"], 2) for s, h in net.items()}, len(intents)))

        for intent in intents:
            qty_text = None
            if intent["side"] == "sell" and intent.get("full"):
                h = holdings.get(intent["symbol"], {})
                if h and abs(h["qty"] - intent["qty"]) < 1e-9:
                    qty_text = h["qty_str"]  # exact API quantity: no dust left behind
            try:
                result = self.submit(intent, now, qty_text)
            except SessionClosed as exc:
                log("session closed (422): %s; waiting" % exc)
                break
            if intent.get("gate"):
                st["gate_trips"] += 1
                if result:
                    legs[intent["symbol"]] = {"opened_at": iso(now), "order_id": result}
                else:
                    st["gate_bad_symbols"].append(intent["symbol"])
            self.save()
        return phase.name


# ---------------------------------------------------------------- main loop

def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        sys.stderr.write("CT_API_KEY is required\n")
        return 2
    if not COMMIT8_RE.match(commit8):
        sys.stderr.write("RACE_COMMIT8 must be 8 lowercase hex characters\n")
        return 2
    poll = max(15, int(to_float(os.environ.get("POLL_SECONDS"), DEFAULT_POLL_SECONDS)))
    extra = [s.strip().upper() for s in os.environ.get("GATE_EXTRA_SYMBOLS", "QQQ,IWM,DIA").split(",") if s.strip()]
    bot = Bot(PredictedApi(api_key), commit8, default_state_path(), gate_extra=extra)
    log("bot start commit8=%s state=%s seq=%s start_equity=%s halted=%s" % (
        commit8, bot.state_path, bot.state["seq"], bot.state["start_equity"], bot.state["halted"]))

    once = "--once" in argv
    while True:
        now = dt.datetime.now(UTC)
        if now >= RACE_END and not once:
            log("race window over; exiting")
            return 0
        try:
            bot.cycle(now)
        except SessionClosed as exc:
            log("session closed (422): %s" % exc)
        except TransientError as exc:
            log("transient error: %s" % exc)
        except ApiError as exc:
            log("api error: %s" % exc)
        except Exception as exc:  # keep running through anything unexpected
            log("unexpected error: %r" % (exc,))
        if once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())

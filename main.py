import html
import io
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import quote

import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import yfinance as yf
    HAS_YFINANCE = True
except ImportError:
    yf = None
    HAS_YFINANCE = False

try:
    from deep_translator import GoogleTranslator
    HAS_TRANSLATOR = True
except ImportError:
    GoogleTranslator = None
    HAS_TRANSLATOR = False


# ---------------------------------------------------------------------------
# Configuration — environment variables override defaults
# ---------------------------------------------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip()
ENABLE_AI_ANALYSIS = (os.getenv("ENABLE_AI_ANALYSIS") or "true").lower() in {
    "1", "true", "yes", "on"
}
AI_MAX_ALERTS_PER_CYCLE = int(os.getenv("AI_MAX_ALERTS_PER_CYCLE", "5"))
AI_MIN_JUMP_PCT = float(os.getenv("AI_MIN_JUMP_PCT", "3.0"))
ALERT_COOLDOWN_SECONDS = int(os.getenv("RADAR_ALERT_COOLDOWN_SECONDS", "900"))
RECENT_SPLIT_LOOKBACK_DAYS = int(os.getenv("RECENT_SPLIT_LOOKBACK_DAYS", "90"))

PLAN_ATR_MULT = float(os.getenv("PLAN_ATR_MULT", "1.5"))
PLAN_SWING_LEN = int(os.getenv("PLAN_SWING_LEN", "5"))
LATE_ENTRY_PCT = float(os.getenv("LATE_ENTRY_PCT", "8.0"))

STATE_FILE = os.getenv("RADAR_STATE_FILE", "radar_state.json")
RADAR_SESSION_ENV = (os.getenv("RADAR_SESSION") or "").strip().upper()
INTERVAL_SECONDS = int(os.getenv("RADAR_INTERVAL_SECONDS", "180"))
MAX_RUN_SECONDS = int(os.getenv("RADAR_MAX_RUN_SECONDS", "0"))
CYCLE_SAFETY_BUFFER = int(os.getenv("RADAR_CYCLE_BUFFER", "20"))

SEC_USER_AGENT = os.getenv(
    "SEC_USER_AGENT", "StockRadarBot/1.2 contact@example.com"
).strip()
FINVIZ_LIMIT = int(os.getenv("FINVIZ_LIMIT", "25"))
SUMMARY_LIMIT = int(os.getenv("SUMMARY_LIMIT", "20"))

FINVIZ_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://finviz.com/",
    "Connection": "keep-alive",
}
SEC_HEADERS = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}

SESSION_CONFIG = {
    "PRE_MARKET": {
        "key": "Pre-Market",
        "title": "الأسهم الفعالة ما قبل السوق",
        "min_volume": 1000,
    },
    "REGULAR": {
        "key": "Main Session",
        "title": "الأسهم الفعالة للجلسة الرئيسية",
        "min_volume": 10000,
    },
    "AFTER_HOURS": {
        "key": "Post-Market",
        "title": "الأسهم الفعالة بعد الإغلاق",
        "min_volume": 10000,
    },
}

FINVIZ_SIGNALS = [
    ("ta_topgainers", "Top Gainers", False),
    ("ta_newhigh", "New High", False),
    ("ta_mostactive", "Most Active", True),
    ("ta_unusualvolume", "Unusual Volume", True),
]

# ---------------------------------------------------------------------------
# HTTP sessions and caches
# ---------------------------------------------------------------------------

def create_http_session(headers, total_retries=3):
    session = requests.Session()
    retry = Retry(
        total=total_retries,
        backoff_factor=1.5,
        status_forcelist=[403, 429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(headers)
    return session


finviz_session = create_http_session(FINVIZ_HEADERS, 3)
sec_session = create_http_session(SEC_HEADERS, 2)

_cik_cache = None
_cik_cache_time = 0.0
_news_cache = {}
_sec_cache = {}
_tech_cache = {}
_ai_cache = {}
_split_cache = {}


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

def load_state():
    today_ny = datetime.now(pytz.timezone("America/New_York")).strftime("%Y-%m-%d")
    default_state = {
        "date": today_ny,
        "stocks": {},
        "last_summary_tickers": [],
        "was_open": False,
        "perf_log": {},
        "perf_report_date": None,
    }
    if not os.path.exists(STATE_FILE):
        return default_state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date") != today_ny:
            default_state["was_open"] = bool(data.get("was_open", False))
            return default_state
        return {
            "date": today_ny,
            "stocks": data.get("stocks", {}),
            "last_summary_tickers": data.get("last_summary_tickers", []),
            "was_open": bool(data.get("was_open", False)),
            "perf_log": data.get("perf_log", {}),
            "perf_report_date": data.get("perf_report_date"),
        }
    except Exception as exc:
        print(f"⚠️ تعذر قراءة ملف الحالة: {exc}")
        return default_state


def save_state(state):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(STATE_FILE)), exist_ok=True)
        tmp = f"{STATE_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as exc:
        print(f"⚠️ تعذر حفظ الحالة: {exc}")


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def translate_to_arabic(text):
    if not text or text in {"لايوجد", "لا يوجد خبر جديد اليوم"}:
        return text or "لا يوجد خبر جديد اليوم"
    if not HAS_TRANSLATOR:
        return text
    try:
        result = GoogleTranslator(source="auto", target="ar").translate(text)
        return result.strip() if result else text
    except Exception as exc:
        print(f"⚠️ تعذر ترجمة الخبر: {exc}")
        return text


def to_float(value):
    if value is None:
        return None
    s = str(value).replace(",", "").replace("%", "").replace("x", "").strip()
    if not s or s.lower() in {"-", "nan", "none"}:
        return None
    multiplier = 1.0
    suffix = s[-1].upper()
    if suffix == "K":
        multiplier, s = 1_000.0, s[:-1]
    elif suffix == "M":
        multiplier, s = 1_000_000.0, s[:-1]
    elif suffix == "B":
        multiplier, s = 1_000_000_000.0, s[:-1]
    try:
        return float(s) * multiplier
    except (TypeError, ValueError):
        return None


def get_stock_field(stock, *keys, default=""):
    for key in keys:
        value = stock.get(key)
        if value is not None and str(value).strip() not in {"", "-", "nan", "None"}:
            return str(value).strip()
    return default


def fmt_pct_from(base_val, target_val):
    if not base_val or base_val <= 0 or target_val is None:
        return ""
    pct = (target_val - base_val) / base_val * 100.0
    return f" ({pct:+.1f}%)"


def fmt_target_pct(price, target):
    if price and target is not None and target <= price:
        return " ✅ تم تحقيقه"
    return fmt_pct_from(price, target)


def get_rel_vol_status(value):
    val = to_float(value)
    if val is None:
        return ""
    if val > 3:
        return "استثنائي"
    if val >= 1.5:
        return "أعلى من المعتاد"
    if val >= 0.8:
        return "عادي"
    return "ضعيف"


def compute_momentum_badge(change_val, rel_vol_val, price, tech):
    score = 45
    if change_val is not None:
        if change_val >= 25:
            score += 25
        elif change_val >= 15:
            score += 20
        elif change_val >= 8:
            score += 14
        elif change_val >= 3:
            score += 8
        elif change_val < 0:
            score -= 12

    if rel_vol_val is not None:
        if rel_vol_val >= 10:
            score += 20
        elif rel_vol_val >= 3:
            score += 14
        elif rel_vol_val >= 1.5:
            score += 8

    vwap = tech.get("vwap") if tech else None
    if vwap and price > vwap:
        score += 7

    session_high = tech.get("session_high") if tech else None
    if session_high and session_high > 0 and price >= session_high * 0.97:
        score += 5

    score = max(10, min(99, score))
    if score >= 80:
        label = "زخم قوي"
    elif score >= 65:
        label = "زخم جيد"
    elif score >= 50:
        label = "زخم متوسط"
    else:
        label = "زخم هادئ"
    return f"🔥 {label} ({score})"


def get_shariah_status(stock):
    sector = str(stock.get("sector", "")).lower()
    industry = str(stock.get("industry", "")).lower()
    text = f"{sector} {industry}"
    non_compliant = [
        "bank", "insurance", "mortgage", "reit", "credit", "capital markets",
        "asset management", "financial", "gambling", "casino", "resort",
        "tobacco", "beverage", "brewers", "distillers", "wineries",
        "entertainment", "broadcasting"
    ]
    if any(word in text for word in non_compliant):
        return "☪️ غير متوافق / مشبوه (فحص ذاتي) ⚠️"
    return "☪️ متوافق (فحص ذاتي) ✅"


def format_saudi_time():
    now_sa = datetime.now(pytz.timezone("Asia/Riyadh"))
    hour_12 = now_sa.strftime("%I:%M").lstrip("0") or "12:00"
    meridiem = "ص" if now_sa.hour < 12 else "م"
    return f"{hour_12} {meridiem}"


def is_excluded_sector(stock):
    sector = str(stock.get("sector", "")).lower()
    industry = str(stock.get("industry", "")).lower()
    excluded = ["bank", "insurance", "restaurant", "beverage"]
    return any(word in sector or word in industry for word in excluded)


# ---------------------------------------------------------------------------
# Recent Reverse Split check (Yahoo Finance)
# ---------------------------------------------------------------------------

def fetch_recent_reverse_split(ticker, lookback_days=RECENT_SPLIT_LOOKBACK_DAYS):
    ticker = str(ticker or "").upper().strip()
    if not ticker or not HAS_YFINANCE:
        return None
    now = time.time()
    cached = _split_cache.get(ticker)
    if cached and now - cached[0] < 6 * 3600:
        return cached[1]

    result = None
    try:
        splits = yf.Ticker(ticker).splits
        if splits is not None and not splits.empty:
            today_ny = datetime.now(pytz.timezone("America/New_York")).date()
            for idx, ratio in reversed(list(splits.items())):
                ratio_val = float(ratio)
                if 0 < ratio_val < 1.0:
                    split_date = idx.date() if hasattr(idx, "date") else idx
                    days_ago = (today_ny - split_date).days
                    if 0 <= days_ago <= lookback_days:
                        merged = round(1.0 / ratio_val)
                        ratio_text = (
                            f"دمج {merged} سهم في 1"
                            if abs((1.0 / ratio_val) - merged) < 0.05
                            else f"دمج {1.0 / ratio_val:.2f} سهم في 1"
                        )
                        result = {
                            "ratio_text": ratio_text,
                            "date_str": split_date.strftime("%d/%m/%Y"),
                            "days_ago": days_ago,
                        }
                    break
    except Exception as exc:
        print(f"⚠️ فحص التقسيم العكسي {ticker}: {exc}")

    _split_cache[ticker] = (now, result)
    return result


# ---------------------------------------------------------------------------
# Finviz scanner
# ---------------------------------------------------------------------------

class FinvizRowsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.current_row = None
        self.cell_id = None
        self.cell_depth = 0
        self.cell_text = []

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        attrs = dict(attrs)
        if self.cell_id is not None:
            self.cell_depth += 1
            return
        if "data-row-key" in attrs:
            self.current_row = {"row_key": attrs["data-row-key"]}
            self.rows.append(self.current_row)
        elif self.current_row is not None and "data-column-id" in attrs:
            self.cell_id = attrs["data-column-id"]
            self.cell_depth = 1
            self.cell_text = []

    def handle_endtag(self, tag):
        if tag != "div" or self.cell_id is None:
            return
        self.cell_depth -= 1
        if self.cell_depth == 0:
            self.current_row[self.cell_id] = "".join(self.cell_text).strip()
            self.cell_id = None

    def handle_data(self, data):
        if self.cell_id is not None:
            self.cell_text.append(data)


class FinvizNewsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self.in_news_table = False
        self.in_tr = False
        self.in_td = False
        self.td_index = 0
        self.in_a = False
        self.current_date = []
        self.current_headline = []
        self.last_date_str = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table" and attrs.get("id") == "news-table":
            self.in_news_table = True
        elif self.in_news_table and tag == "tr":
            self.in_tr = True
            self.td_index = 0
            self.current_date = []
            self.current_headline = []
        elif self.in_tr and tag == "td":
            self.in_td = True
            self.td_index += 1
        elif self.in_tr and self.td_index == 2 and tag == "a":
            self.in_a = True

    def handle_endtag(self, tag):
        if tag == "table" and self.in_news_table:
            self.in_news_table = False
        elif tag == "tr" and self.in_tr:
            self.in_tr = False
            raw_dt = "".join(self.current_date).strip()
            parts = raw_dt.split()
            if len(parts) >= 2:
                self.last_date_str = parts[0]
            headline = "".join(self.current_headline).strip()
            if headline:
                self.items.append((self.last_date_str, headline))
        elif tag == "td" and self.in_td:
            self.in_td = False
        elif tag == "a" and self.in_a:
            self.in_a = False

    def handle_data(self, data):
        if self.in_td and self.td_index == 1:
            self.current_date.append(data)
        elif self.in_a:
            self.current_headline.append(data)


def fetch_finviz_signal(signal, limit=FINVIZ_LIMIT):
    url = f"https://finviz.com/screener.ashx?v=111&s={quote(signal)}"
    time.sleep(random.uniform(0.8, 1.5))
    response = finviz_session.get(url, timeout=20)
    response.raise_for_status()
    parser = FinvizRowsParser()
    parser.feed(response.text)

    rows, seen = [], set()
    for row in parser.rows:
        ticker = str(row.get("row_key", "")).strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        row["row_key"] = ticker
        rows.append(row)
    return rows[:limit]


def fetch_all_signals():
    result = {}
    for signal, _, _ in FINVIZ_SIGNALS:
        try:
            result[signal] = fetch_finviz_signal(signal)
        except Exception as exc:
            print(f"❌ Finviz {signal}: {exc}")
            result[signal] = []
    return result


def fetch_stock_news(ticker):
    now = time.time()
    cached = _news_cache.get(ticker)
    if cached and now - cached[0] < 900:
        return cached[1]

    result = "لا يوجد خبر جديد اليوم"
    try:
        response = finviz_session.get(
            f"https://finviz.com/quote.ashx?t={quote(ticker)}", timeout=15
        )
        if response.status_code == 200:
            parser = FinvizNewsParser()
            parser.feed(response.text)
            ny_now = datetime.now(pytz.timezone("America/New_York"))
            today_finviz = ny_now.strftime("%b-%d-%y")
            today_headlines = [
                h for d, h in parser.items
                if d.lower() in {"today", today_finviz.lower()}
            ]
            if today_headlines:
                headline = today_headlines[0]
                if len(headline) > 180:
                    headline = headline[:177] + "..."
                result = translate_to_arabic(headline)
    except Exception as exc:
        print(f"⚠️ أخبار {ticker}: {exc}")

    _news_cache[ticker] = (now, result)
    return result


# ---------------------------------------------------------------------------
# Yahoo Finance technical data — including calculated session VWAP
# ---------------------------------------------------------------------------

def _safe_float(value):
    try:
        value = float(value)
        return value if value == value else None
    except (TypeError, ValueError):
        return None


def calculate_session_vwap(intraday):
    if intraday is None or intraday.empty:
        return None, 0
    frame = intraday.copy()
    try:
        index = frame.index
        if getattr(index, "tz", None) is None:
            frame.index = index.tz_localize("UTC")
        frame.index = frame.index.tz_convert("America/New_York")
        today_ny = datetime.now(pytz.timezone("America/New_York")).date()
        frame = frame[[x.date() == today_ny for x in frame.index]]
    except Exception:
        return None, 0

    if frame.empty or not {"High", "Low", "Close", "Volume"}.issubset(frame.columns):
        return None, 0

    highs = frame["High"].astype(float)
    lows = frame["Low"].astype(float)
    closes = frame["Close"].astype(float)
    volumes = frame["Volume"].fillna(0).astype(float)
    typical = (highs + lows + closes) / 3.0
    total_volume = float(volumes.sum())
    if total_volume <= 0:
        return None, 0
    vwap = float((typical * volumes).sum() / total_volume)
    return round(vwap, 4), int(total_volume)


def fetch_technical_context(ticker, current_price, session_name="Main Session"):
    now = time.time()
    cache_key = f"{ticker}:{session_name}"
    cached = _tech_cache.get(cache_key)
    if cached and now - cached[0] < 120:
        return cached[1]

    context = {
        "live_price": current_price,
        "session_low": None,
        "session_high": None,
        "prev_close": None,
        "last_high": None,
        "last_low": None,
        "avg_volume_20d": None,
        "atr_14": None,
        "swing_low": None,
        "swing_high": None,
        "breakout_level": None,
        "final_stop": None,
        "watch_zone": None,
        "targets": [],
        "supports": [],
        "resistances": [],
        "stop_zone": None,
        "vwap": None,
        "vwap_volume": 0,
        "vwap_status": "غير متاح",
    }

    if not HAS_YFINANCE:
        _tech_cache[cache_key] = (now, context)
        return context

    try:
        ticker_obj = yf.Ticker(ticker)
        hist = ticker_obj.history(period="2mo", interval="1d", auto_adjust=False)
        intraday_all = ticker_obj.history(
            period="2d", interval="5m", prepost=True, auto_adjust=False
        )

        if intraday_all is not None and not intraday_all.empty:
            intraday = intraday_all.copy()
            try:
                idx = intraday.index
                if getattr(idx, "tz", None) is None:
                    intraday.index = idx.tz_localize("UTC")
                intraday.index = intraday.index.tz_convert("America/New_York")
                today = datetime.now(pytz.timezone("America/New_York")).date()
                today_frame = intraday[[x.date() == today for x in intraday.index]]
            except Exception:
                today_frame = intraday.iloc[0:0]

            if not today_frame.empty:
                lows = [float(x) for x in today_frame["Low"].dropna() if float(x) > 0]
                highs = [float(x) for x in today_frame["High"].dropna() if float(x) > 0]
                closes = [float(x) for x in today_frame["Close"].dropna() if float(x) > 0]
                if lows:
                    context["session_low"] = round(min(lows), 2)
                if highs:
                    context["session_high"] = round(max(highs), 2)
                if closes:
                    context["live_price"] = round(closes[-1], 2)

                vwap, vwap_vol = calculate_session_vwap(intraday_all)
                context["vwap"] = vwap
                context["vwap_volume"] = vwap_vol
                if vwap is not None:
                    live = context["live_price"] or current_price
                    context["vwap_status"] = "أعلى من VWAP" if live > vwap else (
                        "أقل من VWAP" if live < vwap else "عند VWAP"
                    )

        if hist is not None and not hist.empty and len(hist) >= 2:
            closes = [float(x) for x in hist["Close"].dropna()]
            highs = [float(x) for x in hist["High"].dropna()]
            lows = [float(x) for x in hist["Low"].dropna()]
            vols = [float(x) for x in hist["Volume"].dropna()]

            if len(closes) >= 2:
                context["prev_close"] = round(closes[-2], 2)
            if highs:
                context["last_high"] = round(highs[-1], 2)
            if lows:
                context["last_low"] = round(lows[-1], 2)
            if vols:
                context["avg_volume_20d"] = int(sum(vols[-20:]) / len(vols[-20:]))

            trs = []
            n = min(len(highs), len(lows), len(closes))
            for i in range(1, n):
                trs.append(max(
                    highs[i] - lows[i],
                    abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]),
                ))
            atr_values = trs[-14:]
            atr = sum(atr_values) / len(atr_values) if atr_values else None
            if atr is not None:
                context["atr_14"] = round(atr, 4)

            width = max(2, PLAN_SWING_LEN)
            swing_low = None
            swing_high = None
            for i in range(width, len(lows) - width):
                if lows[i] == min(lows[i-width:i+width+1]):
                    swing_low = lows[i]
            for i in range(width, len(highs) - width):
                if highs[i] == max(highs[i-width:i+width+1]):
                    swing_high = highs[i]

            if swing_low is not None:
                context["swing_low"] = round(swing_low, 2)
            if swing_high is not None:
                context["swing_high"] = round(swing_high, 2)

            ref_price = current_price or context["live_price"] or context["prev_close"]
            stop_candidates = []
            if swing_low is not None and swing_low < ref_price:
                stop_candidates.append(swing_low * 0.995)
            if context["session_low"] and context["session_low"] < ref_price:
                stop_candidates.append(context["session_low"] * 0.995)
            if atr and ref_price:
                stop_candidates.append(ref_price - atr * PLAN_ATR_MULT)

            valid = [x for x in stop_candidates if 0 < x < ref_price]
            if valid:
                stop = max(valid)
                if ref_price - stop > ref_price * 0.12 and atr:
                    stop = max(stop, ref_price - atr * PLAN_ATR_MULT)
                context["final_stop"] = round(stop, 2)
                context["stop_zone"] = f"{stop:.2f}"

            watch_low = context["session_low"] or swing_low or (
                lows[-2] if len(lows) >= 2 else None
            )
            if watch_low and watch_low > 0:
                context["watch_zone"] = f"{watch_low:.2f}-{watch_low * 1.028:.2f}"

            base = current_price or context["live_price"] or (closes[-1] if closes else 0)
            if base and base > 0:
                breakout_candidate = max(
                    context["session_high"] or 0,
                    swing_high or 0,
                    highs[-2] if len(highs) >= 2 else 0,
                )
                if breakout_candidate and 0.92 * base <= breakout_candidate <= 1.03 * base:
                    breakout = round(breakout_candidate, 2)
                else:
                    breakout = round(base * 0.995, 2)
                context["breakout_level"] = breakout

                target_base = max(breakout, base * 1.008)
                context["targets"] = [
                    round(target_base * 1.04, 2),
                    round(target_base * 1.09, 2),
                    round(target_base * 1.16, 2),
                ]

                candidates = {
                    round(float(x), 2)
                    for x in (lows[-10:] + highs[-10:] + closes[-10:])
                    if x and x > 0
                }
                step = 0.5 if base < 10 else (1.0 if base < 50 else 2.5)
                anchor = (int(base / step) - 2) * step
                for k in range(6):
                    level = round(anchor + k * step, 2)
                    if level > 0:
                        candidates.add(level)
                context["supports"] = sorted(
                    [x for x in candidates if x < base], reverse=True
                )[:3]
                context["resistances"] = sorted(
                    [x for x in candidates if x > base]
                )[:4]

    except Exception as exc:
        print(f"⚠️ تعذر جلب بيانات Yahoo الفنية لـ {ticker}: {exc}")

    _tech_cache[cache_key] = (now, context)
    return context


# ---------------------------------------------------------------------------
# Trade-stage tracking
# ---------------------------------------------------------------------------

def compute_live_stop(price, high_price, entry_price, previous_stop, tech):
    candidates = []
    if tech:
        final_stop = tech.get("final_stop")
        session_low = tech.get("session_low")
        atr = tech.get("atr_14")
        if final_stop and 0 < float(final_stop) < price:
            candidates.append(float(final_stop))
        if session_low and 0 < float(session_low) < price:
            candidates.append(float(session_low) * 0.995)
        if atr and float(atr) > 0:
            candidate = price - float(atr) * PLAN_ATR_MULT
            if 0 < candidate < price:
                candidates.append(candidate)

    if high_price and high_price > price:
        pullback_stop = high_price * 0.955
        if 0 < pullback_stop < price:
            candidates.append(pullback_stop)

    if candidates:
        live_stop = max(candidates)
        min_stop = price * 0.88
        if live_stop < min_stop:
            tighter = [x for x in candidates if x >= min_stop]
            live_stop = max(tighter) if tighter else price * 0.95
        if previous_stop and 0 < float(previous_stop) < price:
            if abs(price - float(previous_stop)) / price > 0.14:
                return round(live_stop, 2)
            return round(max(float(previous_stop), live_stop), 2)
        return round(live_stop, 2)

    if previous_stop and 0 < float(previous_stop) < price:
        if (price - float(previous_stop)) / price <= 0.14:
            return round(float(previous_stop), 2)
    return round(price * 0.95, 2)


TARGET_STEPS = (1.05, 1.11, 1.18)


def roll_targets_forward(price, t1, t2, t3, max_rolls=60):
    rolled = False
    if not t3 or t3 <= 0:
        return t1, t2, t3, rolled
    for _ in range(max_rolls):
        if price < t3:
            break
        t1, t2, t3 = (round(t3 * m, 4) for m in TARGET_STEPS)
        rolled = True
    return t1, t2, t3, rolled


def determine_trade_stage(price, previous, tech=None):
    if not previous:
        entry = round(price * 0.998, 2)
        stop = compute_live_stop(price, price, entry, None, tech)
        return {
            "stage": "EARLY_PLAN",
            "badge": "🚀 خطة دخول للمراقبة",
            "status_line": "🟢 السعر قريب من مستوى المتابعة · يلزم تأكيد الحجم والثبات",
            "entry_price": entry,
            "stop_price": stop,
            "high_since_entry": price,
            "t1": round(entry * 1.05, 2),
            "t2": round(entry * 1.11, 2),
            "t3": round(entry * 1.18, 2),
            "t1_hit": False,
            "t2_hit": False,
            "action_note": "مستويات آلية للمراقبة وليست أمر تداول.",
        }

    entry = float(previous.get("entry_price") or price)
    high = max(float(previous.get("high_since_entry") or price), price)
    stop = compute_live_stop(price, high, entry, previous.get("stop_price"), tech)
    t1 = float(previous.get("t1") or entry * 1.05)
    t2 = float(previous.get("t2") or entry * 1.11)
    t3 = float(previous.get("t3") or entry * 1.18)
    t1_hit = bool(previous.get("t1_hit", False))
    t2_hit = bool(previous.get("t2_hit", False))

    t1, t2, t3, rolled = roll_targets_forward(price, t1, t2, t3)
    if rolled:
        t1_hit = False
        t2_hit = False

    extension = (price - entry) / entry * 100 if entry > 0 else 0

    common = {
        "entry_price": entry, "stop_price": stop, "high_since_entry": high,
        "t1": t1, "t2": t2, "t3": t3,
        "t1_hit": t1_hit, "t2_hit": t2_hit,
    }

    if price <= stop:
        return {
            **common, "stage": "STOPPED_OUT",
            "badge": "🛑 كسر مستوى الوقف",
            "status_line": f"🔴 السعر عند/دون مستوى الوقف ${stop:.2f}",
            "action_note": "إشارة انتهاء الخطة الحسابية؛ تحقق من السعر والتنفيذ الفعلي.",
        }

    if price >= t2 and not t2_hit:
        trail = min(price * 0.99, max(stop, t1))
        return {
            **common, "stage": "TARGET_HIT_TRAIL",
            "badge": "🎯 تجاوز الهدف الثاني",
            "status_line": f"وصل السعر إلى الهدف الثاني ${t2:.2f} · الوقف الحسابي ${trail:.2f}",
            "stop_price": trail, "t1_hit": True, "t2_hit": True,
            "action_note": "تم تحديث مستوى الحماية الحسابي.",
        }

    if price >= t1 and not t1_hit:
        trail = min(price * 0.99, max(stop, entry * 1.01))
        return {
            **common, "stage": "TARGET_HIT_TRAIL",
            "badge": "🎯 تجاوز الهدف الأول",
            "status_line": f"وصل السعر إلى الهدف الأول ${t1:.2f} · الوقف الحسابي ${trail:.2f}",
            "stop_price": trail, "t1_hit": True,
            "action_note": "تم تحديث مستوى الحماية الحسابي.",
        }

    if price < entry:
        return {
            **common, "stage": "RETEST_BELOW",
            "badge": "⚠️ عودة أسفل مستوى المتابعة",
            "status_line": f"السعر أسفل مستوى ${entry:.2f}",
            "action_note": "راقب استعادة المستوى أو استمرار الضعف.",
        }

    if extension >= LATE_ENTRY_PCT:
        return {
            **common, "stage": "EXTENDED_LATE",
            "badge": "🟠 ابتعاد سعري عن مستوى المتابعة",
            "status_line": f"السعر ابتعد {extension:.1f}% عن المستوى المرجعي",
            "action_note": "تجنب اعتبار الارتفاع وحده إشارة دخول.",
        }

    return {
        **common, "stage": "CONFIRMED_BREAKOUT",
        "badge": "✅ أعلى من مستوى المتابعة",
        "status_line": f"السعر أعلى من ${entry:.2f} بنسبة {extension:.1f}%",
        "action_note": "راقب الثبات والحجم بالنسبة إلى VWAP.",
    }


def enrich_plan_with_technical(plan, tech, price=None):
    if not tech or plan.get("stage") != "EARLY_PLAN":
        return plan
    if tech.get("breakout_level"):
        plan["entry_price"] = float(tech["breakout_level"])
    reference = price or plan["entry_price"]
    plan["stop_price"] = compute_live_stop(
        reference, plan.get("high_since_entry") or reference,
        plan["entry_price"], plan.get("stop_price"), tech
    )
    targets = tech.get("targets") or []
    if len(targets) >= 3:
        plan["t1"], plan["t2"], plan["t3"] = map(float, targets[:3])
    return plan


# ---------------------------------------------------------------------------
# SEC EDGAR — public submissions, filing classifications and dilution flags
# ---------------------------------------------------------------------------

SEC_8K_ITEMS = {
    "1.01": "اتفاقية جوهرية",
    "1.02": "إنهاء اتفاقية جوهرية",
    "1.03": "إفلاس/حراسة قضائية",
    "2.01": "استحواذ/بيع أصول",
    "2.02": "إعلان نتائج مالية",
    "2.03": "التزام مالي/دين جديد",
    "2.04": "تسريع التزام مالي",
    "2.05": "إعادة هيكلة",
    "2.06": "انخفاض قيمة أصول",
    "3.01": "مخالفة شروط الإدراج",
    "3.02": "إصدار أسهم غير مسجل",
    "3.03": "تعديل حقوق المساهمين",
    "4.01": "تغيير المدقق",
    "4.02": "إعادة صياغة قوائم مالية",
    "5.01": "تغيّر السيطرة",
    "5.02": "تغييرات الإدارة",
    "5.03": "حوكمة الشركة",
    "5.07": "تصويت المساهمين",
    "7.01": "إفصاح Reg FD",
    "8.01": "أحداث أخرى",
}

SEC_FORM_NAMES = {
    "10-K": "التقرير السنوي",
    "10-Q": "التقرير الفصلي",
    "20-F": "التقرير السنوي لمصدر أجنبي",
    "6-K": "تقرير مصدر أجنبي",
    "3": "بيان ملكية لمطلع",
    "4": "تغير ملكية لمطلع",
    "5": "بيان ملكية سنوي لمطلع",
    "144": "إشعار بيع أسهم لمطلع",
    "S-1": "تسجيل طرح/أوراق مالية",
    "S-3": "تسجيل طرح/أوراق مالية",
    "F-1": "تسجيل طرح لمصدر أجنبي",
    "F-3": "تسجيل طرح لمصدر أجنبي",
    "S-8": "تسجيل أسهم برامج الموظفين",
    "DEF 14A": "بيان الجمعية العمومية",
    "PRE 14A": "بيان أولي للجمعية العمومية",
}


def get_sec_description(form, items=""):
    form = str(form or "").upper().strip()
    amended = form.endswith("/A")
    base = form[:-2] if amended else form
    prefix = "تعديل: " if amended else ""
    if base == "8-K":
        names = []
        for code in str(items or "").split(","):
            label = SEC_8K_ITEMS.get(code.strip())
            if label and label not in names:
                names.append(label)
        return prefix + (" / ".join(names[:2]) if names else "إفصاح جوهري")
    if "13D" in base:
        return prefix + "ملكية جوهرية (13D)"
    if "13G" in base:
        return prefix + "ملكية جوهرية (13G)"
    if base.startswith("424B"):
        return prefix + "نشرة طرح"
    if base.startswith("NT "):
        return "إشعار تأخر تقديم تقرير"
    return prefix + SEC_FORM_NAMES.get(base, "إفصاح رسمي")


def get_sec_cik_map():
    global _cik_cache, _cik_cache_time
    now = time.time()
    if _cik_cache is not None and now - _cik_cache_time < 86400:
        return _cik_cache
    try:
        response = sec_session.get(
            "https://www.sec.gov/files/company_tickers.json", timeout=12
        )
        response.raise_for_status()
        mapping = {}
        for row in response.json().values():
            ticker = str(row.get("ticker", "")).upper().strip()
            cik = str(row.get("cik_str", "")).strip()
            if ticker and cik:
                mapping[ticker] = cik.zfill(10)
        _cik_cache, _cik_cache_time = mapping, now
    except Exception as exc:
        print(f"⚠️ SEC ticker map: {exc}")
    return _cik_cache or {}


def get_sec_cik_only(ticker):
    return get_sec_cik_map().get(str(ticker).upper().strip())


def fetch_sec_filings(ticker, cik=None, lookback_days=120):
    ticker = str(ticker or "").upper().strip()
    now = time.time()
    cached = _sec_cache.get(ticker)
    if cached and now - cached[0] < 1800:
        return cached[1]

    empty = {"filings": [], "dilution_flags": [], "source_date": None}
    try:
        cik_value = str(cik).zfill(10) if cik else get_sec_cik_only(ticker)
        if not cik_value:
            return empty
        response = sec_session.get(
            f"https://data.sec.gov/submissions/CIK{cik_value}.json", timeout=15
        )
        response.raise_for_status()
        recent = (response.json().get("filings") or {}).get("recent") or {}

        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        accessions = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []
        items_array = recent.get("items") or []

        today = datetime.now(pytz.timezone("America/New_York")).date()
        filings, flags = [], []
        for i, form in enumerate(forms):
            if i >= len(dates):
                continue
            date_text = str(dates[i])
            try:
                filing_date = datetime.strptime(date_text, "%Y-%m-%d").date()
            except ValueError:
                continue
            if (today - filing_date).days > lookback_days:
                continue

            items = items_array[i] if i < len(items_array) else ""
            accession = accessions[i] if i < len(accessions) else ""
            document = docs[i] if i < len(docs) else ""
            accession_clean = str(accession).replace("-", "")
            cik_numeric = str(int(cik_value))
            filing_url = ""
            if accession_clean and document:
                filing_url = (
                    f"https://www.sec.gov/Archives/edgar/data/{cik_numeric}/"
                    f"{accession_clean}/{quote(str(document))}"
                )

            row = {
                "form": str(form),
                "date": date_text,
                "label": get_sec_description(form, items),
                "items": str(items or ""),
                "url": filing_url,
            }
            filings.append(row)

            upper_form = str(form).upper()
            if (
                upper_form.startswith(("S-1", "S-3", "F-1", "F-3", "424B"))
                or (upper_form == "8-K" and "3.02" in str(items))
            ):
                flags.append(row)

        result = {
            "filings": filings[:6],
            "dilution_flags": flags[:4],
            "source_date": datetime.now(pytz.timezone("America/New_York")).isoformat(
                timespec="minutes"
            ),
        }
        _sec_cache[ticker] = (now, result)
        return result
    except Exception as exc:
        print(f"⚠️ SEC filings {ticker}: {exc}")
        return empty


def build_free_intelligence_section(ticker, cik):
    lines = []
    sec = fetch_sec_filings(ticker, cik=cik)
    flags = sec.get("dilution_flags") or []
    if flags:
        lines.append("\n⚠️ <b>SEC – تسجيلات/إشارات تمويل تستحق المراجعة:</b>")
        for row in flags[:3]:
            title = f'{row["form"]} · {row["date"]} · {row["label"]}'
            if row.get("url"):
                lines.append(f'<a href="{row["url"]}">{html.escape(title)}</a>')
            else:
                lines.append(html.escape(title))
        lines.append(
            "<i>وجود تسجيل لا يثبت وحده تنفيذ بيع أسهم أو تحقق تخفيف فعلي.</i>"
        )
    else:
        lines.append(
            "\n🏛️ <b>SEC – التخفيف:</b> لم يُعثر على نموذج تسجيل/طرح ضمن "
            "الإفصاحات الحديثة المفحوصة؛ وهذا لا ينفي وجود ترتيبات تمويل أخرى."
        )
    return lines


# ---------------------------------------------------------------------------
# Gemini technical note
# ---------------------------------------------------------------------------

def build_fallback_technical_note(ticker, price, tech):
    supports = tech.get("supports") or []
    resistances = tech.get("resistances") or []
    lines = ["\n🧭 <b>المستويات الفنية المرجعية:</b>"]
    if supports:
        lines.append("🟡 دعم: <code>" + " - ".join(f"{x:.2f}" for x in supports) + "</code>")
    if resistances:
        lines.append("🟢 مقاومة: <code>" + " - ".join(f"{x:.2f}" for x in resistances) + "</code>")
    if tech.get("vwap") is not None:
        lines.append(
            f'📊 VWAP الجلسة: <code>${tech["vwap"]:.2f}</code> · '
            f'{html.escape(tech.get("vwap_status", ""))}'
        )
    lines.append("⚠️ <i>قراءة استرشادية وليست توصية استثمارية.</i>")
    return "\n".join(lines)


def generate_ai_technical_note(
    ticker, price, change_str, volume_str, rel_vol, news_text, tech, plan
):
    if not ENABLE_AI_ANALYSIS or not GEMINI_API_KEY:
        return build_fallback_technical_note(ticker, price, tech)

    bucket = round(price * 2) / 2.0
    cache_key = f"{ticker}:{bucket}:{plan.get('stage')}"
    now = time.time()
    cached = _ai_cache.get(cache_key)
    if cached and now - cached[0] < 1800:
        return cached[1]

    prompt = (
        "أنت محلل فني للأسهم الأمريكية. اكتب قراءة عربية مختصرة من 4 إلى 6 أسطر. "
        "لا تقدم توصية قطعية ولا تعد بالربح. لا تخترع بيانات أو مستويات. "
        "اشرح وضع السعر بالنسبة إلى VWAP والدعوم والمقاومات ومرحلة المتابعة. "
        "اذكر أن البيانات قد تكون متأخرة وأن القراءة ليست توصية.\n\n"
        f"Ticker: {ticker}\nPrice: {price:.4f}\nChange: {change_str}\n"
        f"Volume: {volume_str}\nRVOL: {rel_vol or 'N/A'}\n"
        f"Stage: {plan.get('stage')}\n"
        f"Reference level: {plan.get('entry_price')}\n"
        f"Stop reference: {plan.get('stop_price')}\n"
        f"VWAP: {tech.get('vwap')}\n"
        f"VWAP status: {tech.get('vwap_status')}\n"
        f"Supports: {tech.get('supports')}\n"
        f"Resistances: {tech.get('resistances')}\n"
        f"ATR14: {tech.get('atr_14')}\nNews: {news_text}"
    )

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.25, "maxOutputTokens": 300},
    }
    try:
        response = requests.post(url, json=payload, timeout=20)
        if response.status_code == 200:
            data = response.json()
            candidates = data.get("candidates") or []
            if candidates:
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "\n".join(
                    p.get("text", "").strip() for p in parts if p.get("text")
                ).strip()
                if text:
                    result = (
                        "\n🤖 <b>تحليل فني بالذكاء الاصطناعي:</b>\n"
                        + html.escape(text)
                    )
                    _ai_cache[cache_key] = (now, result)
                    return result
        else:
            print(
                f"⚠️ Gemini {ticker} HTTP {response.status_code}: "
                f"{response.text[:180]}"
            )
    except Exception as exc:
        print(f"⚠️ Gemini {ticker}: {exc}")

    fallback = build_fallback_technical_note(ticker, price, tech)
    _ai_cache[cache_key] = (now, fallback)
    return fallback


# ---------------------------------------------------------------------------
# Telegram and alert formatting
# ---------------------------------------------------------------------------

def send_telegram_message(message, parse_mode="HTML"):
    if not BOT_TOKEN or not CHAT_ID:
        print("❌ BOT_TOKEN أو CHAT_ID غير مضبوط.")
        return False

    if len(message) > 4000:
        message = message[:3970] + "\n…"
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    try:
        response = requests.post(url, json=payload, timeout=15)
        if response.status_code != 200:
            print(f"❌ Telegram: {response.status_code} {response.text[:300]}")
            return False
        return True
    except Exception as exc:
        print(f"❌ Telegram connection: {exc}")
        return False


def get_min_volume(session_name):
    for cfg in SESSION_CONFIG.values():
        if cfg["key"] == session_name:
            return cfg["min_volume"]
    return 10000


def send_stock_cards(
    session_name, stocks, signal_label, stock_state,
    positive_only=False, skip_tickers=None, deadline=None,
    on_sent=None, ai_budget=None, perf_log=None
):
    sent = 0
    skip_tickers = skip_tickers or set()
    min_volume = get_min_volume(session_name)

    for stock in stocks:
        if deadline is not None and time.time() >= deadline:
            print("⏳ انتهت مهلة الدورة؛ تأجيل بقية الأسهم.")
            break

        ticker = str(stock.get("row_key", "")).strip().upper()
        price = to_float(get_stock_field(stock, "price", "last"))
        if not ticker or price is None or price <= 0 or ticker in skip_tickers:
            continue

        volume_raw = get_stock_field(stock, "volume", "vol")
        volume = to_float(volume_raw)
        if volume is None or volume < min_volume or is_excluded_sector(stock):
            continue

        change_raw = get_stock_field(stock, "change", "chg", default="-")
        change_val = to_float(change_raw)
        if positive_only and (change_val is None or change_val <= 0):
            continue

        key = f"{session_name}:{ticker}"
        previous = stock_state.get(key)
        jump_pct = (
            (price - float(previous["price"])) / float(previous["price"]) * 100
            if previous and previous.get("price") else 100.0
        )

        tech = fetch_technical_context(ticker, price, session_name)
        plan = determine_trade_stage(price, previous, tech)
        stage_changed = not previous or plan["stage"] != previous.get("stage")
        stop_changed = (
            bool(previous)
            and previous.get("stop_price") is not None
            and abs(float(plan["stop_price"]) - float(previous["stop_price"]))
            / max(price, 0.01) >= 0.025
        )
        now = time.time()
        last_alert = float(previous.get("last_alert_ts") or 0) if previous else 0
        cooldown_ok = now - last_alert >= ALERT_COOLDOWN_SECONDS
        significant = (
            abs(jump_pct) >= AI_MIN_JUMP_PCT or stop_changed
        ) and cooldown_ok

        if previous and not stage_changed and not significant:
            continue

        alert_no = int(previous.get("alert_no", 0)) + 1 if previous else 1
        news = fetch_stock_news(ticker)
        cik = get_sec_cik_only(ticker)
        recent_split = fetch_recent_reverse_split(ticker)
        rel_vol = get_stock_field(stock, "revol", "rel_volume", "relvolume")
        rel_vol_val = to_float(rel_vol)
        float_value = get_stock_field(stock, "float")

        plan = enrich_plan_with_technical(plan, tech, price)
        ai_section = ""
        should_analyze = alert_no == 1 or abs(jump_pct) >= AI_MIN_JUMP_PCT
        if should_analyze and (ai_budget is None or ai_budget["remaining"] > 0):
            if ai_budget is not None:
                ai_budget["remaining"] -= 1
            ai_section = generate_ai_technical_note(
                ticker, price, change_raw, volume_raw or "-", rel_vol,
                news, tech, plan
            )

        entry = float(plan["entry_price"])
        stop = float(plan["stop_price"])
        t1, t2, t3 = float(plan["t1"]), float(plan["t2"]), float(plan["t3"])

        momentum_badge = compute_momentum_badge(change_val, rel_vol_val, price, tech)
        avg_vol = tech.get("avg_volume_20d")
        vol_mult_text = ""
        if avg_vol and avg_vol > 0 and volume:
            vol_mult_text = f" (<code>{volume / avg_vol:.1f}×</code> المعتاد)"

        stop_dist_pct = ((price - stop) / price * 100.0) if price > 0 else 0.0
        supports = tech.get("supports") or []
        nearest_support = supports[0] if supports else tech.get("session_low")
        session_high = tech.get("session_high")

        tv_url = f"https://www.tradingview.com/chart/?symbol={quote(ticker)}"
        sec_url = "https://www.sec.gov/edgar/search/#/q=" + quote(ticker)

        lines = [
            f"⚡ <b>{html.escape(plan['badge'])}</b> · "
            f"<b>{html.escape(ticker)}</b> · {html.escape(session_name)} (#{alert_no})",
            f"📡 الإشارة: <b>{html.escape(signal_label)}</b>",
            html.escape(plan["status_line"]),
            f"💵 السعر المرصود: <code>${price:.2f}</code> · "
            f"📈 <code>{html.escape(change_raw)}</code> · <b>{momentum_badge}</b>",
            f"📊 الحجم: <code>{html.escape(volume_raw or '-')}</code>{vol_mult_text} · "
            f"🏭 <code>{html.escape(str(stock.get('sector', '-')))}</code>",
            f"🏷️ الصناعة: <code>{html.escape(str(stock.get('industry', '-')))}</code>",
        ]

        if rel_vol:
            status = get_rel_vol_status(rel_vol)
            lines.append(
                f"🔥 الحجم النسبي: <code>{html.escape(rel_vol)}</code>"
                + (f" ({status})" if status else "")
            )
        if float_value:
            lines.append(f"🌊 الفلوت (الأسهم الحرة): <code>{html.escape(float_value)}</code>")

        if recent_split:
            lines.extend([
                "\n🔴 <b>تحذير: تقسيم عكسي حديث</b>",
                f"📊 {html.escape(recent_split['ratio_text'])}",
                f"📅 تاريخ التقسيم: <code>{recent_split['date_str']}</code>",
                f"⏳ عدد الأيام منذ التقسيم: <code>{recent_split['days_ago']}</code>\n",
            ])

        lines.extend([
            f"📍 المستوى المرجعي: <code>${entry:.2f}</code>{fmt_pct_from(entry, price)}",
            f"🛑 الوقف الحسابي: <code>${stop:.2f}</code>{fmt_pct_from(price, stop)}",
        ])

        if stop_dist_pct >= 6.0:
            lines.append(
                "⚠️ <b>سهم سريع الحركة · الوقف واسع · خفّف الكمية حسب مسافة الوقف</b>"
            )

        lines.extend([
            f"🎯 الهدف 1: <code>${t1:.2f}</code>{fmt_target_pct(price, t1)}",
            f"🎯 الهدف 2: <code>${t2:.2f}</code>{fmt_target_pct(price, t2)}",
            f"🚀 الهدف 3: <code>${t3:.2f}</code>{fmt_target_pct(price, t3)}",
        ])

        level_parts = []
        if nearest_support:
            level_parts.append(f"🛡️ الدعم: <code>${nearest_support:.2f}</code>")
        if session_high:
            level_parts.append(f"قمة اليوم: <code>${session_high:.2f}</code>")
        if level_parts:
            lines.append(" · ".join(level_parts))

        if tech.get("vwap") is not None:
            lines.append(
                f'📐 VWAP الجلسة: <code>${tech["vwap"]:.2f}</code> · '
                f'{html.escape(tech.get("vwap_status", ""))}'
            )
        else:
            lines.append("📐 VWAP الجلسة: غير متاح من بيانات الشموع الحالية")

        lines.append(f"📰 خبر اليوم: {html.escape(news)}")
        lines.append(get_shariah_status(stock))
        lines.extend(build_free_intelligence_section(ticker, cik))

        if ai_section:
            lines.append(ai_section)

        lines.append(
            f'\n🕓 {format_saudi_time()} · '
            f'📈 <a href="{tv_url}">TradingView</a> · '
            f'🏛️ <a href="{sec_url}">SEC EDGAR</a>'
        )
        message = "\n".join(lines)

        if send_telegram_message(message):
            stock_state[key] = {
                "price": price,
                "alert_no": alert_no,
                "stage": plan["stage"],
                "entry_price": entry,
                "stop_price": stop,
                "high_since_entry": plan["high_since_entry"],
                "t1": t1, "t2": t2, "t3": t3,
                "t1_hit": plan["t1_hit"],
                "t2_hit": plan["t2_hit"],
                "last_alert_ts": time.time(),
            }
            record_opportunity(perf_log, ticker, price, entry, stop, (t1, t2, t3))
            sent += 1
            if on_sent:
                on_sent()
            time.sleep(0.8)

    return sent


# ---------------------------------------------------------------------------
# Filtering, summaries and session scheduler
# ---------------------------------------------------------------------------

def filter_signal_stocks(raw_stocks, session_key, positive_only=False, skip_tickers=None):
    skip_tickers = skip_tickers or set()
    minimum = get_min_volume(session_key)
    valid = []

    for stock in raw_stocks:
        ticker = str(stock.get("row_key", "")).strip().upper()
        if not ticker or ticker in skip_tickers or is_excluded_sector(stock):
            continue
        price = to_float(get_stock_field(stock, "price", "last"))
        volume = to_float(get_stock_field(stock, "volume", "vol"))
        if price is None or price <= 0 or volume is None or volume < minimum:
            continue
        change_raw = get_stock_field(stock, "change", "chg", default="0%")
        change = to_float(change_raw)
        if positive_only and (change is None or change <= 0):
            continue
        change = change if change is not None else 0.0
        change_text = change_raw
        if change > 0 and not change_text.startswith(("+", "-")):
            change_text = "+" + change_text
        valid.append({
            "ticker": ticker, "price": price,
            "change": change, "change_str": change_text,
        })
    return valid


def build_summary_report(session_key, session_title, signals_data, state):
    previous_set = set(state.get("last_summary_tickers", []))
    used = set()
    combined = []

    for signal, label, positive_only in FINVIZ_SIGNALS:
        batch = filter_signal_stocks(
            signals_data.get(signal, []), session_key,
            positive_only=positive_only, skip_tickers=used
        )
        for item in batch:
            used.add(item["ticker"])
            combined.append(item)

    unique = {}
    for item in combined:
        ticker = item["ticker"]
        if ticker not in unique or item["change"] > unique[ticker]["change"]:
            unique[ticker] = item

    final = sorted(unique.values(), key=lambda x: x["change"], reverse=True)[:SUMMARY_LIMIT]
    if not final:
        return None, []

    now_sa = datetime.now(pytz.timezone("Asia/Riyadh")).strftime("%I:%M %p")
    lines = [
        f"⏱️ <b>{session_title} · ملخص الرادار · {now_sa} بتوقيت السعودية</b>\n"
    ]
    tickers = []
    for index, item in enumerate(final, 1):
        ticker = item["ticker"]
        tickers.append(ticker)
        url = f"https://www.tradingview.com/chart/?symbol={quote(ticker)}"
        marker = " 🆕" if ticker not in previous_set else ""
        lines.append(
            f'{index}. <a href="{url}">{html.escape(ticker)}</a> '
            f'{html.escape(item["change_str"])} · ${item["price"]:.2f}{marker}'
        )
    return "\n".join(lines), tickers


def get_market_session_and_name():
    ny = pytz.timezone("America/New_York")
    now = datetime.now(ny)
    if now.weekday() >= 5 or RADAR_SESSION_ENV == "CLOSED":
        return None, None
    if RADAR_SESSION_ENV in SESSION_CONFIG:
        cfg = SESSION_CONFIG[RADAR_SESSION_ENV]
        return cfg["key"], cfg["title"]

    current = now.time()
    pre_start = datetime.strptime("03:55", "%H:%M").time()
    main_start = datetime.strptime("09:30", "%H:%M").time()
    main_end = datetime.strptime("16:00", "%H:%M").time()
    post_end = datetime.strptime("20:05", "%H:%M").time()

    if pre_start <= current < main_start:
        cfg = SESSION_CONFIG["PRE_MARKET"]
    elif main_start <= current < main_end:
        cfg = SESSION_CONFIG["REGULAR"]
    elif main_end <= current <= post_end:
        cfg = SESSION_CONFIG["AFTER_HOURS"]
    else:
        return None, None
    return cfg["key"], cfg["title"]


def run_individual_alerts(session_name, signals_data, state, deadline=None):
    stock_state = state.setdefault("stocks", {})
    seen = set()
    persist = lambda: save_state(state)
    ai_budget = {"remaining": max(0, AI_MAX_ALERTS_PER_CYCLE)}

    for signal, label, positive_only in FINVIZ_SIGNALS:
        if deadline is not None and time.time() >= deadline:
            break
        batch = signals_data.get(signal, [])
        send_stock_cards(
            session_name, batch, label, stock_state,
            positive_only=positive_only, skip_tickers=seen,
            deadline=deadline, on_sent=persist, ai_budget=ai_budget,
            perf_log=state.setdefault("perf_log", {})
        )
        for stock in batch:
            ticker = str(stock.get("row_key", "")).strip().upper()
            if ticker:
                seen.add(ticker)


def seconds_to_next_session_start():
    ny = pytz.timezone("America/New_York")
    now = datetime.now(ny)
    starts = [(3, 55), (9, 30), (16, 0)]
    for offset in range(0, 8):
        day = now + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        for hour, minute in starts:
            candidate = ny.localize(
                datetime(day.year, day.month, day.day, hour, minute)
            )
            if candidate > now:
                return (candidate - now).total_seconds()
    return None


# ---------------------------------------------------------------------------
# Performance report at regular-session close (16:00 New York)
# ---------------------------------------------------------------------------

NY = pytz.timezone("America/New_York")
SA = pytz.timezone("Asia/Riyadh")
ROWS_PER_IMAGE = 40
DAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]


def record_opportunity(perf_log, ticker, price, entry, stop, targets):
    now = datetime.now(NY)
    if perf_log is None or ticker in perf_log or now.hour >= 16:
        return
    perf_log[ticker] = {
        "ts": time.time(),
        "price": price,
        "entry": max(entry, price),
        "stop": stop,
        "targets": list(targets),
    }


def _fetch_bars(ticker, start_ts, day):
    import yfinance as yf
    frame = yf.Ticker(ticker).history(
        start=day.isoformat(), end=(day + timedelta(days=1)).isoformat(),
        interval="1m", prepost=True, auto_adjust=False,
    )
    bars = []
    for stamp, row in frame.iterrows():
        local = stamp.tz_convert(NY)
        if local.date() != day or local.hour >= 16 or local.timestamp() < start_ts:
            continue
        high, low = float(row["High"]), float(row["Low"])
        if high > 0 and low > 0:
            bars.append((high, low))
    return bars


def evaluate(item, bars):
    entry, stop = item["entry"], item["stop"]
    entered = entry <= item["price"]
    high, hits, stopped = entry, [], False
    for bar_high, bar_low in bars:
        if not entered:
            if bar_high < entry:
                continue
            entered = True
        if bar_low <= stop:
            stopped = True
            break
        high = max(high, bar_high)
        hits = [t for t in item["targets"] if high >= t]
    if not entered:
        return {"status": "cancelled"}
    status = "hit" if hits else ("stopped" if stopped else "open")
    return {"status": status, "entry": entry, "high": high, "hits": hits,
            "pct": (high - entry) / entry * 100}


def _price(value):
    return f"${value:.4f}" if value < 1 else f"${value:.2f}"


def render_image(rows, stats, page_rows, first_no):
    from PIL import Image, ImageDraw, ImageFont, features
    if not features.check("raqm"):
        raise RuntimeError("Pillow بدون دعم العربية (raqm)")

    def font(size, bold=True):
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        return ImageFont.truetype(f"/usr/share/fonts/truetype/dejavu/{name}", size)

    width, row_h, top = 1600, 40, 150
    height = max(top + 50 + row_h * len(page_rows) + 70, 900)
    img = Image.new("RGB", (width, height), "#050d1f")
    draw = ImageDraw.Draw(img)
    white, green, red, yellow, line = "#ffffff", "#22c55e", "#ef4444", "#facc15", "#274066"

    def text(x, y, value, size=22, color=white, bold=True):
        arabic = any("\u0600" <= c <= "\u06ff" for c in value)
        draw.text((x, y), value, font=font(size, bold), fill=color, anchor="mm",
                  direction="rtl" if arabic else "ltr")

    def box(x1, y1, x2, y2, fill="#0b1a33"):
        draw.rounded_rectangle((x1, y1, x2, y2), radius=12, fill=fill, outline=line, width=2)

    now_sa = datetime.now(SA)
    day = datetime.now(NY).date()
    text(width // 2, 60, "إحصائيات الرادار", 52, yellow)
    box(20, 30, 390, 95)
    text(205, 63, f"{DAYS_AR[day.weekday()]}  {day:%d-%m-%Y}", 24)
    box(1180, 30, 1580, 95)
    text(1380, 63, f"الساعة {now_sa:%H:%M} بتوقيت السعودية", 22)

    box(1150, 120, 1580, 390)
    text(1365, 150, "ملخص الأداء", 30)
    cards = [("الفرص المطروحة", stats["total"]), ("الصفقات المفعلة", len(rows)),
             ("حققت الأهداف", stats["hit"]), ("ملغاة قبل الدخول", stats["cancelled"])]
    for i, (label, value) in enumerate(cards):
        x = 1370 if i % 2 == 0 else 1162
        y = 180 + (i // 2) * 100
        box(x, y, x + 198, y + 90)
        text(x + 99, y + 28, label, 19)
        text(x + 99, y + 64, str(value), 34, green if i == 2 else white)

    rate = stats["hit"] / len(rows) * 100 if rows else 0
    box(1150, 405, 1580, 660)
    text(1365, 435, "نسبة تحقيق الأهداف", 28)
    ring = (1170, 465, 1350, 645)
    angle = -90
    for count, color in ((stats["hit"], green), (stats["stopped"], red), (stats["open"], yellow)):
        sweep = 360 * count / len(rows) if rows else 0
        if sweep:
            draw.arc(ring, angle, angle + sweep, fill=color, width=20)
        angle += sweep
    text(1260, 555, f"{rate:.1f}%", 32)
    legend = [("حققت", stats["hit"], green), ("ضربت الوقف", stats["stopped"], red),
              ("لم تحسم", stats["open"], yellow)]
    for i, (label, count, color) in enumerate(legend):
        y = 505 + i * 50
        draw.ellipse((1545, y - 8, 1561, y + 8), fill=color)
        text(1455, y, f"{label}: {count}", 21)

    box(1150, 675, 1580, 850)
    text(1365, 705, "أبرز الأرقام", 28)
    if rows:
        best = max(rows, key=lambda r: r["pct"])
        most = max(rows, key=lambda r: len(r["hits"]))
        pricey = max(rows, key=lambda r: r["high"])
        tops = [("أعلى صعود", f"+{best['pct']:.1f}%", best["ticker"]),
                ("أكثر أهداف", str(len(most["hits"])), most["ticker"]),
                ("أعلى سعر", _price(pricey["high"]), pricey["ticker"])]
        for i, (label, value, ticker) in enumerate(tops):
            x = 1162 + i * 139
            box(x, 730, x + 128, 840)
            text(x + 64, 752, label, 18)
            text(x + 64, 788, value, 22, green)
            text(x + 64, 820, ticker, 18)

    cols = [("#", 1060, 1130), ("السهم", 900, 1060), ("سعر الدخول", 750, 900),
            ("الأهداف المحققة", 320, 750), ("أعلى سعر", 170, 320), ("نسبة الصعود", 20, 170)]
    box(20, 120, 1130, top + 30 + row_h * len(page_rows) + 10)
    for label, x1, x2 in cols:
        text((x1 + x2) // 2, top, label, 22)
    for i, row in enumerate(page_rows):
        y = top + 30 + i * row_h
        mid = y + row_h // 2
        color = {"hit": green, "stopped": red, "open": yellow}[row["status"]]
        draw.line((20, y, 1130, y), fill=line, width=1)
        draw.rectangle((22, y + 2, 168, y + row_h - 2),
                       fill={"hit": "#0d3b22", "stopped": "#431418", "open": "#3d3508"}[row["status"]])
        hits = " • ".join(_price(t) for t in row["hits"])
        if not hits:
            hits = "لم يحقق" if row["status"] == "stopped" else "قيد المتابعة"
        text(1095, mid, str(first_no + i), 20)
        text(980, mid, row["ticker"], 22)
        draw.ellipse((1032, mid - 9, 1050, mid + 9), fill=color)
        text(825, mid, _price(row["entry"]), 21)
        text(535, mid, hits, 21, white if row["hits"] else color)
        text(245, mid, _price(row["high"]), 21)
        text(95, mid, f"+{row['pct']:.1f}%", 22)

    footer = "آلي من شموع الدقيقة (Yahoo) وقد يختلف عن التنفيذ الفعلي"
    if stats["missing"]:
        footer += f" · بدون بيانات: {stats['missing']}"
    text(575, height - 30, footer, 20, "#94a3b8", False)

    buffer = io.BytesIO()
    img.save(buffer, "PNG")
    return buffer.getvalue()


def _text_report(rows, stats):
    rate = stats["hit"] / len(rows) * 100 if rows else 0
    lines = [
        "🎯 <b>إحصائيات الرادار · إغلاق الجلسة الرئيسية</b>",
        f"الفرص: {stats['total']} · المفعلة: {len(rows)} · ملغاة: {stats['cancelled']}",
        f"✅ {stats['hit']} · ❌ {stats['stopped']} · 🟡 {stats['open']} · النسبة {rate:.1f}%\n",
    ]
    icons = {"hit": "✅", "stopped": "❌", "open": "🟡"}
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. {icons[r['status']]} {r['ticker']} · دخول {_price(r['entry'])} · "
                     f"أعلى {_price(r['high'])} · +{r['pct']:.1f}% · أهداف {len(r['hits'])}")
    return lines


def send_performance_report(state, token, chat_id, save_state, send_message):
    now = datetime.now(NY)
    today = now.date()
    if now.weekday() >= 5 or (now.hour, now.minute) < (16, 2):
        return
    perf_log = state.get("perf_log") or {}
    if not perf_log or state.get("perf_report_date") == today.isoformat():
        return

    try:
        rows, missing, cancelled = [], 0, 0
        for ticker, item in perf_log.items():
            try:
                bars = _fetch_bars(ticker, item["ts"], today)
            except Exception as exc:
                print(f"⚠️ تقرير الأداء {ticker}: {exc}")
                bars = []
            if not bars:
                missing += 1
                continue
            result = evaluate(item, bars)
            if result["status"] == "cancelled":
                cancelled += 1
            else:
                rows.append({"ticker": ticker, **result})
        if missing == len(perf_log):
            print("⚠️ لا توجد بيانات للتقرير؛ إعادة المحاولة في الدورة التالية.")
            return

        rows.sort(key=lambda r: r["pct"], reverse=True)
        stats = {"total": len(perf_log), "cancelled": cancelled, "missing": missing}
        for key in ("hit", "stopped", "open"):
            stats[key] = sum(r["status"] == key for r in rows)

        try:
            for start in range(0, max(len(rows), 1), ROWS_PER_IMAGE):
                png = render_image(rows, stats, rows[start:start + ROWS_PER_IMAGE], start + 1)
                response = requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id},
                    files={"photo": ("report.png", png, "image/png")}, timeout=30,
                )
                response.raise_for_status()
        except Exception as exc:
            print(f"⚠️ تعذر إرسال صورة التقرير ({type(exc).__name__})؛ إرسال نصي.")
            lines = _text_report(rows, stats)
            for start in range(0, len(lines), 40):
                if not send_message("\n".join(lines[start:start + 40])):
                    return

        state["perf_report_date"] = today.isoformat()
        save_state(state)
    except Exception as exc:
        print(f"⚠️ تقرير الأداء: {exc}")


def run_session_batch():
    mode_label = "24/7 مستمر" if MAX_RUN_SECONDS <= 0 else f"{MAX_RUN_SECONDS}s"
    print(
        f"🚀 Stock Radar | session={RADAR_SESSION_ENV or 'AUTO'} | "
        f"max_runtime={mode_label} | interval={INTERVAL_SECONDS}s"
    )
    start = time.time()
    state = load_state()
    last_session = None
    next_tick = start

    def within_runtime():
        return MAX_RUN_SECONDS <= 0 or (time.time() - start < MAX_RUN_SECONDS)

    try:
        while within_runtime():
            send_performance_report(state, BOT_TOKEN, CHAT_ID, save_state, send_telegram_message)
            session_key, session_title = get_market_session_and_name()

            if session_key:
                today_ny = datetime.now(NY).strftime("%Y-%m-%d")
                if state.get("date") != today_ny:
                    tg_offset = state.get("tg_offset", 0)
                    state = load_state()
                    state["tg_offset"] = tg_offset

                if not state.get("was_open"):
                    if send_telegram_message(
                        f"🟢 <b>بدء رادار التداول الحركي: {html.escape(session_title)}</b>"
                    ):
                        state["was_open"] = True
                        save_state(state)
                elif last_session and session_key != last_session:
                    send_telegram_message(
                        f"🟢 <b>بدء فترة التداول: {html.escape(session_title)}</b>"
                    )

                if session_key != last_session:
                    next_tick = time.time()
                last_session = session_key

                cycle_start = time.time()
                if MAX_RUN_SECONDS > 0:
                    max_end = start + MAX_RUN_SECONDS - 2
                    deadline = min(
                        cycle_start + max(30, INTERVAL_SECONDS - CYCLE_SAFETY_BUFFER),
                        max_end
                    )
                else:
                    deadline = cycle_start + max(30, INTERVAL_SECONDS - CYCLE_SAFETY_BUFFER)

                try:
                    data = fetch_all_signals()
                    report, tickers = build_summary_report(
                        session_key, session_title, data, state
                    )
                    if report and send_telegram_message(report):
                        state["last_summary_tickers"] = tickers
                        save_state(state)
                    run_individual_alerts(
                        session_key, data, state, deadline=deadline
                    )
                    save_state(state)
                except Exception as exc:
                    print(f"❌ خطأ في دورة الرادار: {exc}")

                now = time.time()
                next_tick += INTERVAL_SECONDS
                while next_tick <= now:
                    next_tick += INTERVAL_SECONDS

                wake_at = next_tick
                boundary = seconds_to_next_session_start()
                if boundary is not None:
                    wake_at = min(wake_at, now + boundary + 0.2)
                if MAX_RUN_SECONDS > 0 and (wake_at - start >= MAX_RUN_SECONDS):
                    break
                sleep_for = max(0, wake_at - time.time())
                print(f"💤 الدورة التالية بعد {int(sleep_for)} ثانية.")
                time.sleep(sleep_for)

            else:
                if state.get("was_open"):
                    send_telegram_message(
                        "🔴 <b>انتهت فترة التداول الحالية. الرادار في وضع الاستعداد والرد على التقارير حتى الجلسة القادمة.</b>"
                    )
                    state["was_open"] = False
                    state["last_summary_tickers"] = []
                    save_state(state)

                wait = seconds_to_next_session_start()
                if MAX_RUN_SECONDS > 0:
                    elapsed = time.time() - start
                    remaining = MAX_RUN_SECONDS - elapsed
                    if remaining <= 2:
                        break
                    sleep_chunk = min(wait + 0.2 if wait else 60, remaining - 1)
                else:
                    sleep_chunk = min(wait + 0.2 if wait else 60, 60)

                print(f"😴 السوق مغلق (الرد على التقارير نشط)؛ فحص الجلسة بعد {int(sleep_chunk)} ثانية.")
                time.sleep(sleep_chunk)
                last_session = None

    except KeyboardInterrupt:
        print("\n🛑 إيقاف يدوي؛ حفظ الحالة.")
    finally:
        save_state(state)
        print("✅ انتهى تشغيل الرادار.")


if __name__ == "__main__":
    import radar_extras
    radar_extras.install(sys.modules[__name__])
    run_session_batch()

import html
from html.parser import HTMLParser
import json
import os
import random
import time
from datetime import datetime, timedelta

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

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip()
ENABLE_AI_ANALYSIS = (os.getenv("ENABLE_AI_ANALYSIS") or "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
AI_MAX_ALERTS_PER_CYCLE = int(os.getenv("AI_MAX_ALERTS_PER_CYCLE", "5"))
AI_MIN_JUMP_PCT = float(os.getenv("AI_MIN_JUMP_PCT", "3.0"))
ALERT_COOLDOWN_SECONDS = int(os.getenv("RADAR_ALERT_COOLDOWN_SECONDS", "900"))

PLAN_ATR_MULT = float(os.getenv("PLAN_ATR_MULT", "1.5"))
PLAN_SWING_LEN = int(os.getenv("PLAN_SWING_LEN", "5"))
LATE_ENTRY_PCT = float(os.getenv("LATE_ENTRY_PCT", "8.0"))

STATE_FILE = os.getenv("RADAR_STATE_FILE", "radar_state.json")
RADAR_SESSION_ENV = (os.getenv("RADAR_SESSION") or "").strip().upper()
INTERVAL_SECONDS = int(os.getenv("RADAR_INTERVAL_SECONDS", "180"))
MAX_RUN_SECONDS = int(os.getenv("RADAR_MAX_RUN_SECONDS", "3600"))
CYCLE_SAFETY_BUFFER = int(os.getenv("RADAR_CYCLE_BUFFER", "20"))

FINVIZ_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://finviz.com/",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

SEC_HEADERS = {
    "User-Agent": os.getenv("SEC_USER_AGENT", "StockRadarBot/1.2 (contact@stockradar.com)")
}

SESSION_CONFIG = {
    "PRE_MARKET": {
        "key": "Pre-Market",
        "title": "الأسهم الفعالة ماقبل السوق",
        "min_volume": 1000,
    },
    "REGULAR": {
        "key": "Main Session",
        "title": "الأسهم الفعالة للجلسة الرئيسة",
        "min_volume": 10000,
    },
    "AFTER_HOURS": {
        "key": "Post-Market",
        "title": "الأسهم الفعالة لجلسة post",
        "min_volume": 10000,
    },
}


def create_http_session(headers, total_retries=3):
    session = requests.Session()
    retry = Retry(
        total=total_retries,
        backoff_factor=1.5,
        status_forcelist=[403, 429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(headers)
    return session


finviz_session = create_http_session(FINVIZ_HEADERS, total_retries=3)
sec_session = create_http_session(SEC_HEADERS, total_retries=2)

_cik_cache = None
_cik_cache_time = 0.0
_news_cache = {}
_sec_cache = {}
_tech_cache = {}
_ai_cache = {}


def load_state():
    today_ny = datetime.now(pytz.timezone("America/New_York")).strftime("%Y-%m-%d")
    default_state = {
        "date": today_ny,
        "stocks": {},
        "last_summary_tickers": [],
        "was_open": False,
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
        }
    except Exception as e:
        print(f"⚠️ تعذر قراءة ملف الحالة {STATE_FILE}: {e}")
        return default_state


def save_state(state):
    try:
        state_dir = os.path.dirname(os.path.abspath(STATE_FILE))
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
        tmp_file = f"{STATE_FILE}.tmp.{os.getpid()}"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, STATE_FILE)
    except Exception as e:
        print(f"⚠️ تعذر حفظ ملف الحالة {STATE_FILE}: {e}")


def translate_to_arabic(text):
    if not text or text == "لايوجد":
        return "لايوجد"
    if not HAS_TRANSLATOR or GoogleTranslator is None:
        return text
    for attempt in range(2):
        try:
            translated = GoogleTranslator(source="auto", target="ar").translate(text)
            if translated and isinstance(translated, str) and translated.strip():
                return translated.strip()
        except Exception as e:
            if attempt == 0:
                time.sleep(0.5)
            else:
                print(f"⚠️ خطأ في الترجمة: {e}")
    return text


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
        a = dict(attrs)
        if self.cell_id is not None:
            self.cell_depth += 1
            return
        if "data-row-key" in a:
            self.current_row = {"row_key": a["data-row-key"]}
            self.rows.append(self.current_row)
        elif self.current_row is not None and "data-column-id" in a:
            self.cell_id = a["data-column-id"]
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
        self.headlines = []
        self.in_news_table = False
        self.in_a = False
        self.current_headline = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table" and a.get("id") == "news-table":
            self.in_news_table = True
        elif self.in_news_table and tag == "a":
            self.in_a = True
            self.current_headline = []

    def handle_endtag(self, tag):
        if tag == "table" and self.in_news_table:
            self.in_news_table = False
        elif self.in_a and tag == "a":
            self.in_a = False
            headline = "".join(self.current_headline).strip()
            if headline and headline not in self.headlines:
                self.headlines.append(headline)

    def handle_data(self, data):
        if self.in_a:
            self.current_headline.append(data)


def get_stock_field(stock, *keys, default=""):
    for k in keys:
        val = stock.get(k)
        if val is not None and str(val).strip() not in {"", "-", "nan", "None"}:
            return str(val).strip()
    return default


def fetch_finviz_signal(signal, limit=30):
    url = f"https://finviz.com/screener.ashx?v=111&s={signal}"
    time.sleep(random.uniform(1.0, 2.0))
    res = finviz_session.get(url, timeout=20)
    res.raise_for_status()
    parser = FinvizRowsParser()
    parser.feed(res.text)

    rows = []
    seen_keys = set()
    for row in parser.rows:
        key = str(row.get("row_key", "")).strip().upper()
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        row["row_key"] = key
        rows.append(row)
    return rows[:limit]


def fetch_stock_news(ticker):
    now = time.time()
    cached = _news_cache.get(ticker)
    if cached and (now - cached[0]) < 900:
        return cached[1]

    result = "لايوجد"
    try:
        url = f"https://finviz.com/quote.ashx?t={ticker}"
        time.sleep(random.uniform(0.6, 1.2))
        res = finviz_session.get(url, timeout=12)
        if res.status_code == 200:
            parser = FinvizNewsParser()
            parser.feed(res.text)
            if parser.headlines:
                latest_news = parser.headlines[0]
                if len(latest_news) > 90:
                    latest_news = latest_news[:87] + "..."
                result = translate_to_arabic(latest_news)
    except Exception as e:
        print(f"⚠️ خطأ في جلب أخبار السهم لـ {ticker}: {e}")

    _news_cache[ticker] = (now, result)
    return result


def fetch_technical_context(ticker, current_price, session_name="Main Session"):
    now = time.time()
    cache_key = f"{ticker}:{session_name}"
    cached = _tech_cache.get(cache_key)
    if cached and (now - cached[0]) < 300:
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
    }

    if HAS_YFINANCE and yf is not None:
        try:
            tk = yf.Ticker(ticker)
            hist = tk.history(period="2mo", interval="1d", auto_adjust=False)

            # بيانات جلسة حية (تشمل ما قبل السوق وبعد الإغلاق عند الحاجة)
            intraday = tk.history(period="2d", interval="5m", prepost=True, auto_adjust=False)
            if intraday is not None and not intraday.empty:
                intra_lows = [float(x) for x in intraday["Low"].dropna().tolist() if float(x) > 0]
                intra_highs = [float(x) for x in intraday["High"].dropna().tolist() if float(x) > 0]
                intra_closes = [float(x) for x in intraday["Close"].dropna().tolist() if float(x) > 0]
                if intra_lows:
                    context["session_low"] = round(min(intra_lows[-24:]), 2)
                if intra_highs:
                    context["session_high"] = round(max(intra_highs[-24:]), 2)
                if intra_closes:
                    context["live_price"] = round(intra_closes[-1], 2)

            if hist is not None and not hist.empty and len(hist) >= 2:
                closes = [float(x) for x in hist["Close"].dropna().tolist()]
                highs = [float(x) for x in hist["High"].dropna().tolist()]
                lows = [float(x) for x in hist["Low"].dropna().tolist()]
                vols = [float(x) for x in hist["Volume"].dropna().tolist()]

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
                    tr = max(
                        highs[i] - lows[i],
                        abs(highs[i] - closes[i - 1]),
                        abs(lows[i] - closes[i - 1]),
                    )
                    trs.append(tr)
                atr_val = (sum(trs[-14:]) / len(trs[-14:])) if trs else None
                if atr_val is not None:
                    context["atr_14"] = round(atr_val, 4)

                w = max(2, PLAN_SWING_LEN)
                swing_low_val = None
                swing_high_val = None
                for i in range(w, len(lows) - w):
                    if lows[i] == min(lows[i - w : i + w + 1]):
                        swing_low_val = lows[i]
                for i in range(w, len(highs) - w):
                    if highs[i] == max(highs[i - w : i + w + 1]):
                        swing_high_val = highs[i]

                if swing_low_val is not None:
                    context["swing_low"] = round(swing_low_val, 2)
                if swing_high_val is not None:
                    context["swing_high"] = round(swing_high_val, 2)

                ref_price = current_price or context["live_price"] or context["prev_close"]
                candidate_stops = []
                if swing_low_val is not None and swing_low_val < ref_price:
                    candidate_stops.append(swing_low_val * 0.995)
                if context["session_low"] is not None and context["session_low"] < ref_price:
                    candidate_stops.append(context["session_low"] * 0.995)
                if atr_val is not None and ref_price and ref_price > 0:
                    candidate_stops.append(ref_price - atr_val * PLAN_ATR_MULT)

                valid_stops = [s for s in candidate_stops if 0 < s < ref_price]
                if valid_stops:
                    # أقرب وقف منطقي حقيقي أسفل السعر الحالي لتفادي وقف بعيد غير عملي
                    stop_val = max(valid_stops)
                    if ref_price - stop_val > ref_price * 0.12 and atr_val:
                        stop_val = max(stop_val, ref_price - atr_val * PLAN_ATR_MULT)
                    context["final_stop"] = round(stop_val, 2)

                watch_low_val = (
                    context["session_low"]
                    if context["session_low"] is not None
                    else (swing_low_val if swing_low_val is not None else (lows[-2] if len(lows) >= 2 else None))
                )
                if watch_low_val is not None and watch_low_val > 0:
                    watch_high_val = watch_low_val * 1.028
                    context["watch_zone"] = f"{watch_low_val:.2f}-{watch_high_val:.2f}"

                base_p = (
                    current_price
                    if current_price and current_price > 0
                    else (closes[-1] if closes else 0.0)
                )
                if base_p > 0:
                    brk_candidate = max(
                        context["session_high"] or 0.0,
                        swing_high_val or 0.0,
                        (highs[-2] if len(highs) >= 2 else 0.0),
                    )
                    if brk_candidate and 0.92 * base_p <= brk_candidate <= 1.03 * base_p:
                        breakout_lvl = round(brk_candidate, 2)
                    else:
                        breakout_lvl = round(base_p * 0.995, 2)
                    context["breakout_level"] = breakout_lvl

                    base_target = max(breakout_lvl, base_p * 1.008)
                    t1 = round(base_target * 1.04, 2)
                    t2 = round(base_target * 1.09, 2)
                    t3 = round(base_target * 1.16, 2)
                    context["targets"] = [t1, t2, t3]

                    candidates = set()
                    for val in (lows[-10:] + highs[-10:] + closes[-10:]):
                        if val > 0:
                            candidates.add(round(float(val), 2))
                    step = 0.5 if base_p < 10 else (1.0 if base_p < 50 else 2.5)
                    lower_anchor = (int(base_p / step) - 2) * step
                    for k in range(6):
                        lvl = round(lower_anchor + k * step, 2)
                        if lvl > 0:
                            candidates.add(lvl)

                    context["supports"] = sorted([x for x in candidates if x < base_p], reverse=True)[:3]
                    context["resistances"] = sorted([x for x in candidates if x > base_p])[:4]
                    if context["final_stop"] is not None:
                        context["stop_zone"] = f"{context['final_stop']:.2f}"
        except Exception as e:
            print(f"⚠️ تعذر جلب البيانات الفنية لـ {ticker}: {e}")

    _tech_cache[cache_key] = (now, context)
    return context


def fmt_pct_from(base_val, target_val):
    if not base_val or base_val <= 0 or target_val is None:
        return ""
    pct = ((target_val - base_val) / base_val) * 100.0
    sign = "+" if pct > 0 else ""
    return f" ({sign}{pct:.1f}%)"


def compute_live_stop(price, high_p, entry_p, prev_stop, tech):
    candidates = []
    if tech:
        if tech.get("final_stop") and 0 < float(tech["final_stop"]) < price:
            candidates.append(float(tech["final_stop"]))
        if tech.get("session_low") and 0 < float(tech["session_low"]) < price:
            candidates.append(float(tech["session_low"]) * 0.995)
        if tech.get("atr_14") and float(tech["atr_14"]) > 0:
            atr_stop = price - float(tech["atr_14"]) * PLAN_ATR_MULT
            if 0 < atr_stop < price:
                candidates.append(atr_stop)

    # وقف ديناميكي مرتبط بقمة السعر الحالية لتفادي وقف قديم غير واقعي
    if high_p and high_p > price:
        pullback_stop = high_p * 0.955
        if 0 < pullback_stop < price:
            candidates.append(pullback_stop)

    if candidates:
        live_s = max(candidates)
        # لا نسمح بأن يكون الوقف أبعد من 12% عن السعر الحالي إلا إذا لم يتوفر أقرب
        max_allowed_distance = price * 0.88
        if live_s < max_allowed_distance:
            tighter = [c for c in candidates if c >= max_allowed_distance]
            live_s = max(tighter) if tighter else round(price * 0.95, 2)
        if prev_stop and 0 < float(prev_stop) < price:
            # نحدث الوقف للأعلى فقط إذا ارتفع مستوى الحماية، أو نصححه إذا كان غير منطقي/متأخر
            if abs(price - float(prev_stop)) / price > 0.14:
                return round(live_s, 2)
            return round(max(float(prev_stop), live_s), 2)
        return round(live_s, 2)

    if prev_stop and 0 < float(prev_stop) < price and (price - float(prev_stop)) / price <= 0.14:
        return round(float(prev_stop), 2)
    return round(price * 0.95, 2)


def determine_trade_stage(price, prev_entry, tech=None):
    if not prev_entry:
        breakout_lvl = round(price * 0.998, 2)
        stop_lvl = compute_live_stop(price, price, breakout_lvl, None, tech)
        t1 = round(breakout_lvl * 1.05, 2)
        t2 = round(breakout_lvl * 1.11, 2)
        t3 = round(breakout_lvl * 1.18, 2)
        return {
            "stage": "EARLY_PLAN",
            "badge": "🚀 خطة دخول جاهزة",
            "status_line": "🟢 السعر قريب من مستوى الاختراق · متابعة الحجم والتأكيد",
            "entry_price": breakout_lvl,
            "stop_price": stop_lvl,
            "high_since_entry": price,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_hit": False,
            "t2_hit": False,
            "action_note": f"بعد الدخول ضع أمر وقف عند ${stop_lvl:.2f} وخفّف الكمية حسب مسافة الوقف.",
        }

    entry_p = float(prev_entry.get("entry_price") or price)
    high_p = max(float(prev_entry.get("high_since_entry") or price), price)
    stop_p = compute_live_stop(price, high_p, entry_p, prev_entry.get("stop_price"), tech)
    t1 = float(prev_entry.get("t1") or round(entry_p * 1.05, 2))
    t2 = float(prev_entry.get("t2") or round(entry_p * 1.11, 2))
    t3 = float(prev_entry.get("t3") or round(entry_p * 1.18, 2))
    t1_hit = bool(prev_entry.get("t1_hit", False))
    t2_hit = bool(prev_entry.get("t2_hit", False))

    ext_pct = ((price - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0

    if price <= stop_p:
        return {
            "stage": "STOPPED_OUT",
            "badge": "🛑 كسر الوقف / انتهاء الخطة",
            "status_line": f"🔴 نزل السعر تحت الوقف ${stop_p:.2f} · خروج فوري ولا تنتظر",
            "entry_price": entry_p,
            "stop_price": stop_p,
            "high_since_entry": high_p,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_hit": t1_hit,
            "t2_hit": t2_hit,
            "action_note": (
                f"أعلى سعر بعد الدخول كان ${high_p:.2f} "
                f"({fmt_pct_from(entry_p, high_p).strip(' ()')})."
            ),
        }

    if price >= t2 and not t2_hit:
        t2_hit = True
        t1_hit = True
        trail_stop = min(price * 0.99, max(stop_p, round(t1, 2)))
        return {
            "stage": "TARGET_HIT_TRAIL",
            "badge": "🎯 تحقق الهدف 2 · تحديث الوقف",
            "status_line": f"✅ وصل السعر للهدف 2 (${t2:.2f}) · الوقف اللحظي عند ${trail_stop:.2f}",
            "entry_price": entry_p,
            "stop_price": trail_stop,
            "high_since_entry": high_p,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_hit": t1_hit,
            "t2_hit": t2_hit,
            "action_note": f"تأمين الربح عند ${trail_stop:.2f} ومتابعة الهدف 3 (${t3:.2f}).",
        }

    if price >= t1 and not t1_hit:
        t1_hit = True
        trail_stop = min(price * 0.99, max(stop_p, round(entry_p * 1.01, 2)))
        return {
            "stage": "TARGET_HIT_TRAIL",
            "badge": "🎯 تحقق الهدف 1 · حماية الربح",
            "status_line": f"✅ تجاوز السعر الهدف 1 (${t1:.2f}) · الوقف اللحظي عند ${trail_stop:.2f}",
            "entry_price": entry_p,
            "stop_price": trail_stop,
            "high_since_entry": high_p,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_hit": t1_hit,
            "t2_hit": t2_hit,
            "action_note": f"جني جزء من الربح اختياري، والوقف المحدث يحمي الصفقة عند ${trail_stop:.2f}.",
        }

    if price < entry_p:
        return {
            "stage": "RETEST_BELOW",
            "badge": "⚠️ رجوع تحت مستوى الاختراق",
            "status_line": f"🟡 السعر عاد أسفل مستوى الاختراق ${entry_p:.2f} · الوقف اللحظي عند ${stop_p:.2f}",
            "entry_price": entry_p,
            "stop_price": stop_p,
            "high_since_entry": high_p,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_hit": t1_hit,
            "t2_hit": t2_hit,
            "action_note": f"راقب الثبات أو العودة فوق ${entry_p:.2f}، والالتزام بالوقف ${stop_p:.2f}.",
        }

    if ext_pct >= LATE_ENTRY_PCT:
        return {
            "stage": "EXTENDED_LATE",
            "badge": "🟠 السعر ابتعد · دخول متأخر",
            "status_line": f"⛔ لا يُنصح بدخول جديد عند السعر الحالي (+{ext_pct:.1f}% عن نقطة الاختراق)",
            "entry_price": entry_p,
            "stop_price": stop_p,
            "high_since_entry": high_p,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_hit": t1_hit,
            "t2_hit": t2_hit,
            "action_note": (
                f"لمن دخل سابقاً: الوقف المحدث عند ${stop_p:.2f} "
                f"والهدف التالي ${t2 if t1_hit else t1:.2f}."
            ),
        }

    return {
        "stage": "CONFIRMED_BREAKOUT",
        "badge": "✅ اختراق مؤكد",
        "status_line": f"🟢 السعر أعلى من نقطة الاختراق ${entry_p:.2f} (+{ext_pct:.1f}%)",
        "entry_price": entry_p,
        "stop_price": stop_p,
        "high_since_entry": high_p,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "t1_hit": t1_hit,
        "t2_hit": t2_hit,
        "action_note": f"ضع أمر الوقف عند ${stop_p:.2f} وخفّف الكمية حسب مسافة الوقف.",
    }


def enrich_plan_with_technical(plan_info, tech, price=None):
    if not tech:
        return plan_info
    if plan_info["stage"] == "EARLY_PLAN":
        if tech.get("breakout_level"):
            plan_info["entry_price"] = float(tech["breakout_level"])
        ref_p = price or plan_info["entry_price"]
        plan_info["stop_price"] = compute_live_stop(
            ref_p,
            plan_info.get("high_since_entry") or ref_p,
            plan_info["entry_price"],
            plan_info.get("stop_price"),
            tech,
        )
        targets = tech.get("targets") or []
        if len(targets) >= 3:
            plan_info["t1"], plan_info["t2"], plan_info["t3"] = (
                float(targets[0]),
                float(targets[1]),
                float(targets[2]),
            )
        plan_info["action_note"] = (
            f"بعد الدخول ضع أمر وقف عند ${plan_info['stop_price']:.2f} "
            f"وخفّف الكمية حسب مسافة الوقف."
        )
    return plan_info


def build_fallback_technical_note(ticker, price, tech):
    supports = tech.get("supports") or []
    resistances = tech.get("resistances") or []
    lines = ["\n🧭 <b>مستويات مرجعية (S/R):</b>"]
    if supports:
        sup_str = " - ".join(f"{x:.2f}" for x in supports)
        lines.append(f"🟡 دعم: <code>{sup_str}</code>")
    if resistances:
        res_str = " - ".join(f"{x:.2f}" for x in resistances)
        lines.append(f"🟢 مقاومات: <code>{res_str}</code>")
    lines.append("⚠️ <i>قراءة استرشادية وليست توصية استثمارية.</i>")
    return "\n".join(lines)


def generate_ai_technical_note(
    ticker, price, change_str, volume_str, rel_vol, news_text, tech, plan_info
):
    if not ENABLE_AI_ANALYSIS or not GEMINI_API_KEY:
        return build_fallback_technical_note(ticker, price, tech)

    bucket_price = round(price * 2) / 2.0
    cache_key = f"{ticker}:{bucket_price}:{plan_info.get('stage')}"
    now = time.time()
    cached = _ai_cache.get(cache_key)
    if cached and (now - cached[0]) < 1800:
        return cached[1]

    prompt = (
        "أنت محلل فني ومراقب حركة أسهم. اكتب قراءة فنية مختصرة جدًا ومباشرة باللغة العربية "
        "توضح الدعوم والمقاومات وشرط الثبات أو الحذر بناءً على مرحلة الصفقة الحالية.\n\n"
        "قواعد صارمة:\n"
        "1. لا تستخدم لغة توصية قطعية أو وعود ربح، وأضف سطر تنبيه قصير بأنها قراءة فنية للمتابعة وليست توصية.\n"
        "2. التزم بالأرقام التقريبية المعطاة أو القريبة من السعر الحالي فقط.\n"
        "3. اجعل الرد موجزًا (4 إلى 6 أسطر كحد أقصى) وواضحًا.\n\n"
        f"السهم: {ticker}\n"
        f"السعر الحالي: ${price:.2f}\n"
        f"التغير: {change_str}\n"
        f"الحجم: {volume_str} | الحجم النسبي: {rel_vol or '-'}\n"
        f"مرحلة الصفقة: {plan_info.get('badge')} | مستوى الاختراق: ${plan_info.get('entry_price'):.2f} | الوقف: ${plan_info.get('stop_price'):.2f}\n"
        f"الخبر: {news_text}\n"
        f"دعم مقترح: {tech.get('supports')} | مقاومة مقترحة: {tech.get('resistances')} | ATR14: {tech.get('atr_14')}"
    )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.35,
            "maxOutputTokens": 280,
        },
    }

    try:
        res = requests.post(url, json=payload, timeout=18)
        if res.status_code == 200:
            data = res.json()
            candidates = data.get("candidates") or []
            if candidates:
                parts = (candidates[0].get("content") or {}).get("parts") or []
                ai_text = "\n".join(
                    p.get("text", "").strip() for p in parts if p.get("text")
                ).strip()
                if ai_text:
                    formatted = f"\n🤖 <b>تحليل فني بالذكاء الاصطناعي:</b>\n{html.escape(ai_text)}"
                    _ai_cache[cache_key] = (now, formatted)
                    return formatted
        else:
            print(f"⚠️ فشل استدعاء Gemini لـ {ticker} ({res.status_code}): {res.text[:180]}")
    except Exception as e:
        print(f"⚠️ خطأ أثناء تحليل {ticker} بالذكاء الاصطناعي: {e}")

    fallback = build_fallback_technical_note(ticker, price, tech)
    _ai_cache[cache_key] = (now, fallback)
    return fallback


def send_telegram_message(message, parse_mode="HTML"):
    if not BOT_TOKEN or not CHAT_ID:
        print("❌ خطأ: لم يتم العثور على إعدادات BOT_TOKEN أو CHAT_ID.")
        return False

    safe_message = message
    if len(safe_message) > 4000:
        safe_message = safe_message[:3980] + "\n..."

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": safe_message,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    try:
        response = requests.post(url, json=payload, timeout=15)
        if response.status_code != 200:
            print(f"❌ فشل إرسال رسالة التلغرام: {response.text}")
            return False
        return True
    except Exception as e:
        print(f"❌ خطأ أثناء الاتصال بالتلغرام: {e}")
        return False


def to_float(value):
    if value is None:
        return None
    s = str(value).replace(",", "").replace("%", "").replace("x", "").strip()
    if not s or s in {"-", "nan", "None"}:
        return None
    multiplier = 1.0
    suffix = s[-1].upper()
    if suffix == "K":
        multiplier = 1_000.0
        s = s[:-1]
    elif suffix == "M":
        multiplier = 1_000_000.0
        s = s[:-1]
    elif suffix == "B":
        multiplier = 1_000_000_000.0
        s = s[:-1]
    try:
        return float(s) * multiplier
    except (TypeError, ValueError):
        return None


def get_rel_vol_status(rvol_value):
    val = to_float(rvol_value)
    if val is None:
        return ""
    if val > 3.0:
        return "استثنائي"
    elif val >= 1.5:
        return "أعلى"
    elif val >= 0.8:
        return "عادي"
    else:
        return "ضعيف"


SEC_8K_ITEMS = {
    "1.01": "اتفاقية جوهرية", "1.02": "إنهاء اتفاقية جوهرية", "1.03": "إفلاس / حراسة قضائية",
    "2.01": "استحواذ / دمج أو بيع أصول", "2.02": "إعلان نتائج مالية", "2.03": "التزام مالي / دين جديد",
    "2.04": "تسريع التزام مالي", "2.05": "تكاليف إعادة هيكلة", "2.06": "انخفاض جوهري في قيمة أصول",
    "3.01": "إشعار شطب / مخالفة شروط الإدراج", "3.02": "إصدار أسهم غير مسجل", "3.03": "تعديل حقوق المساهمين",
    "4.01": "تغيير المدقق", "4.02": "إعادة صياغة قوائم مالية", "5.01": "تغيّر السيطرة",
    "5.02": "تغييرات الإدارة", "5.03": "حوكمة الشركة", "5.05": "حوكمة الشركة", "5.07": "تصويت المساهمين",
    "5.08": "ترشيحات مجلس الإدارة", "7.01": "إفصاح عادل (Reg FD)", "8.01": "أحداث أخرى", "9.01": "مرفقات مالية",
}

SEC_FORM_NAMES = {
    "10-K": "التقرير السنوي", "10-Q": "التقرير الفصلي", "20-F": "التقرير السنوي (مصدر أجنبي)",
    "6-K": "تقرير مصدر أجنبي", "3": "بيان ملكية مبدئي لمطلع", "4": "تغيّر ملكية لمطلع",
    "5": "بيان ملكية سنوي لمطلع", "144": "إشعار بيع أسهم لمطلع", "S-1": "طرح / تسجيل أوراق مالية",
    "S-3": "طرح / تسجيل أوراق مالية", "F-1": "طرح / تسجيل أوراق مالية", "F-3": "طرح / تسجيل أوراق مالية",
    "S-8": "تسجيل أسهم برامج الموظفين", "DEF 14A": "بيان الجمعية العمومية (حوكمة)", "PRE 14A": "بيان الجمعية العمومية (حوكمة)",
}


def get_sec_description(f_form, f_items=""):
    f_upper = str(f_form).upper().strip()
    is_amend = f_upper.endswith("/A")
    base = f_upper[:-2] if is_amend else f_upper
    prefix = "تعديل: " if is_amend else ""

    if base == "8-K":
        names = []
        for code in str(f_items or "").split(","):
            name = SEC_8K_ITEMS.get(code.strip())
            if name and name not in names:
                names.append(name)
        if len(names) > 1 and "مرفقات مالية" in names:
            names.remove("مرفقات مالية")
        if names:
            return prefix + " / ".join(names[:2])
        return prefix + "إفصاح جوهري"

    if "13D" in base:
        return prefix + "ملكية جوهرية 5%+ (نية نشطة)"
    if "13G" in base:
        return prefix + "ملكية جوهرية 5%+ (استثمار سلبي)"
    if base.startswith("424B"):
        return prefix + "طرح / تسجيل أوراق مالية"
    if base.startswith("NT "):
        return "إشعار تأخر تقديم التقرير"
    if base in SEC_FORM_NAMES:
        return prefix + SEC_FORM_NAMES[base]
    return prefix + "إفصاح رسمي"


def get_sec_cik_map():
    global _cik_cache, _cik_cache_time
    now = time.time()
    if _cik_cache is not None and (now - _cik_cache_time) < 86400:
        return _cik_cache
    try:
        res = sec_session.get("https://www.sec.gov/files/company_tickers.json", timeout=8)
        if res.status_code == 200:
            mapping = {}
            for _, val in res.json().items():
                t = str(val.get("ticker", "")).upper().strip()
                cik_raw = str(val.get("cik_str", "")).strip()
                if t and cik_raw:
                    mapping[t] = cik_raw
            _cik_cache = mapping
            _cik_cache_time = now
            return mapping
    except Exception as e:
        print(f"⚠️ خطأ في تحديث قائمة CIK من SEC: {e}")
    return _cik_cache or {}


def get_sec_cik_only(symbol):
    symbol = symbol.upper().strip()
    now = time.time()
    cached = _sec_cache.get(symbol)
    if cached and (now - cached[0]) < 1800:
        return cached[1]

    cik_str_val = get_sec_cik_map().get(symbol)
    _sec_cache[symbol] = (now, cik_str_val)
    return cik_str_val


def is_excluded_sector(stock):
    sector = str(stock.get("sector", "")).lower()
    industry = str(stock.get("industry", "")).lower()
    exclude_keywords = ["bank", "insurance", "restaurant", "beverage"]
    return any(kw in sector or kw in industry for kw in exclude_keywords)


def get_min_volume(session_name):
    if session_name == "Pre-Market":
        return SESSION_CONFIG["PRE_MARKET"]["min_volume"]
    if session_name == "Main Session":
        return SESSION_CONFIG["REGULAR"]["min_volume"]
    if session_name == "Post-Market":
        return SESSION_CONFIG["AFTER_HOURS"]["min_volume"]
    return 10000


def send_stock_cards(
    session_name,
    stocks,
    signal_label,
    stock_state,
    positive_only=False,
    skip_tickers=None,
    deadline=None,
    on_sent=None,
    ai_budget=None,
):
    sent = 0
    skip_tickers = skip_tickers or set()
    min_volume = get_min_volume(session_name)
    now_ts = time.time()

    for stock in stocks:
        if deadline is not None and time.time() >= deadline:
            print("⏳ تم الوصول لمهلة الأمان للدورة؛ تأجيل بقية البطاقات للدورة القادمة.")
            break

        ticker = str(stock.get("row_key", "")).strip().upper()
        price = to_float(get_stock_field(stock, "price", "last", default=""))
        if not ticker or price is None or price <= 0 or ticker in skip_tickers:
            continue

        vol_raw = get_stock_field(stock, "volume", "vol", default="")
        volume = to_float(vol_raw)
        if volume is None or volume < min_volume:
            continue

        if is_excluded_sector(stock):
            continue

        change_raw = get_stock_field(stock, "change", "chg", default="-")
        change_val = to_float(change_raw)
        if positive_only and (change_val is None or change_val <= 0):
            continue

        key = f"{session_name}:{ticker}"
        last = stock_state.get(key)
        jump_pct = (
            ((price - last["price"]) / last["price"] * 100.0)
            if (last and last.get("price"))
            else 100.0
        )

        tech_ctx = fetch_technical_context(ticker, price, session_name=session_name)
        plan_info = determine_trade_stage(price, last, tech=tech_ctx)
        stage_changed = (not last) or (plan_info["stage"] != last.get("stage"))
        stop_changed = (
            bool(last)
            and last.get("stop_price") is not None
            and abs(float(plan_info["stop_price"]) - float(last["stop_price"])) / max(price, 0.01) >= 0.025
        )
        last_alert_ts = float(last.get("last_alert_ts") or 0.0) if last else 0.0
        cooldown_elapsed = (now_ts - last_alert_ts) >= ALERT_COOLDOWN_SECONDS
        significant_move = (abs(jump_pct) >= AI_MIN_JUMP_PCT or stop_changed) and cooldown_elapsed

        if last and not stage_changed and not significant_move:
            continue

        alert_no = (last["alert_no"] + 1) if last else 1

        stock_news = fetch_stock_news(ticker)
        cik_val = get_sec_cik_only(ticker)

        ai_section = ""
        should_analyze = (alert_no == 1) or (abs(jump_pct) >= AI_MIN_JUMP_PCT)
        rel_vol = get_stock_field(stock, "revol", "rel_volume", "relvolume", default="")
        float_val = get_stock_field(stock, "float", default="")

        if should_analyze:
            plan_info = enrich_plan_with_technical(plan_info, tech_ctx, price=price)
            if ai_budget is None or ai_budget["remaining"] > 0:
                if ai_budget is not None:
                    ai_budget["remaining"] -= 1
                ai_section = generate_ai_technical_note(
                    ticker=ticker,
                    price=price,
                    change_str=change_raw,
                    volume_str=vol_raw or "-",
                    rel_vol=rel_vol,
                    news_text=stock_news,
                    tech=tech_ctx,
                    plan_info=plan_info,
                )

        entry_p = plan_info["entry_price"]
        stop_p = plan_info["stop_price"]
        t1, t2, t3 = plan_info["t1"], plan_info["t2"], plan_info["t3"]

        tv_url = f"https://www.tradingview.com/chart/?symbol={ticker}"
        sec_page_url = (
            f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
            f"&CIK={cik_val or ticker}&type=&dateb=&owner=include&count=40"
        )

        message_lines = [
            f"⚡ <b>{html.escape(plan_info['badge'])}</b> · <b>{html.escape(ticker)}</b> · {html.escape(session_name)} (#{alert_no})",
            f"📡 إشارة: <b>{html.escape(signal_label)}</b>",
            f"{html.escape(plan_info['status_line'])}\n",
            f"💵 السعر الآن: <code>${price:.2f}</code> · 📈 <code>{html.escape(change_raw)}</code>",
            f"📍 مستوى الاختراق/الدخول: <code>${entry_p:.2f}</code>{fmt_pct_from(entry_p, price)}",
            f"🛑 الوقف: <code>${stop_p:.2f}</code>{fmt_pct_from(price, stop_p)}\n",
            f"🎯 الهدف 1: <code>${t1:.2f}</code>{fmt_pct_from(price, t1)}",
            f"2: <code>${t2:.2f}</code>{fmt_pct_from(price, t2)}",
            f"🚀 3: <code>${t3:.2f}</code>{fmt_pct_from(price, t3)}\n",
            f"📊 الحجم: <code>{html.escape(vol_raw or '-')}</code> · 🏭 <code>{html.escape(str(stock.get('sector', '-')))}</code>",
            f"🏷️ الصناعة: <code>{html.escape(str(stock.get('industry', '-')))}</code>",
        ]

        if rel_vol:
            status_text = get_rel_vol_status(rel_vol)
            status_suffix = f" ({status_text})" if status_text else ""
            message_lines.append(f"🔥 الحجم النسبي: <code>{html.escape(rel_vol)}</code>{status_suffix}")

        if float_val:
            message_lines.append(f"🌊 الفلوت: <code>{html.escape(float_val)}</code>")

        message_lines.append(f"📰 أخبار اليوم: {html.escape(stock_news)}")

        if ai_section:
            message_lines.append(ai_section)

        message_lines.append(
            f"\n📈 <a href='{tv_url}'>TradingView</a> · 🏛️ <a href='{html.escape(sec_page_url)}'>SEC</a>"
        )

        message = "\n".join(message_lines)

        if send_telegram_message(message, parse_mode="HTML"):
            stock_state[key] = {
                "price": price,
                "alert_no": alert_no,
                "stage": plan_info["stage"],
                "entry_price": entry_p,
                "stop_price": stop_p,
                "high_since_entry": plan_info["high_since_entry"],
                "t1": t1,
                "t2": t2,
                "t3": t3,
                "t1_hit": plan_info["t1_hit"],
                "t2_hit": plan_info["t2_hit"],
                "last_alert_ts": time.time(),
            }
            sent += 1
            if on_sent:
                on_sent()
            time.sleep(1.0)

    return sent


def get_market_session_and_name():
    ny_tz = pytz.timezone("America/New_York")
    now_ny = datetime.now(ny_tz)

    if now_ny.weekday() >= 5:
        return None, None

    if RADAR_SESSION_ENV == "CLOSED":
        return None, None

    if RADAR_SESSION_ENV in SESSION_CONFIG:
        cfg = SESSION_CONFIG[RADAR_SESSION_ENV]
        return cfg["key"], cfg["title"]

    current_time = now_ny.time()
    pre_start = datetime.strptime("03:55", "%H:%M").time()
    main_start = datetime.strptime("09:30", "%H:%M").time()
    main_end = datetime.strptime("16:00", "%H:%M").time()
    post_end = datetime.strptime("20:05", "%H:%M").time()

    if pre_start <= current_time < main_start:
        return SESSION_CONFIG["PRE_MARKET"]["key"], SESSION_CONFIG["PRE_MARKET"]["title"]
    elif main_start <= current_time < main_end:
        return SESSION_CONFIG["REGULAR"]["key"], SESSION_CONFIG["REGULAR"]["title"]
    elif main_end <= current_time <= post_end:
        return SESSION_CONFIG["AFTER_HOURS"]["key"], SESSION_CONFIG["AFTER_HOURS"]["title"]

    return None, None


def filter_signal_stocks(raw_stocks, session_key, positive_only=False, skip_tickers=None):
    skip_tickers = skip_tickers or set()
    min_volume = get_min_volume(session_key)
    valid = []

    for stock in raw_stocks:
        ticker = str(stock.get("row_key", "")).strip().upper()
        if not ticker or ticker in skip_tickers:
            continue

        price = to_float(get_stock_field(stock, "price", "last", default=""))
        if price is None or price <= 0:
            continue

        volume = to_float(get_stock_field(stock, "volume", "vol", default=""))
        if volume is None or volume < min_volume:
            continue

        if is_excluded_sector(stock):
            continue

        change_raw = get_stock_field(stock, "change", "chg", default="0%")
        change_val = to_float(change_raw)
        if positive_only and (change_val is None or change_val <= 0):
            continue

        change_str = change_raw
        if not change_str.startswith("+") and not change_str.startswith("-") and change_val and change_val > 0:
            change_str = "+" + change_str

        valid.append(
            {
                "ticker": ticker,
                "price": price,
                "change": change_val if change_val is not None else 0.0,
                "change_str": change_str,
            }
        )
    return valid


def fetch_all_signals():
    signals = ["ta_topgainers", "ta_newhigh", "ta_mostactive", "ta_unusualvolume"]
    data = {}
    for sig in signals:
        try:
            data[sig] = fetch_finviz_signal(sig, limit=25)
        except Exception as e:
            print(f"❌ خطأ في جلب إشارة {sig}: {e}")
            data[sig] = []
    return data


def build_summary_report(session_key, session_title, signals_data, state):
    last_summary_set = set(state.get("last_summary_tickers", []))
    seen_tickers = set()

    gainers = filter_signal_stocks(
        signals_data.get("ta_topgainers", []), session_key, positive_only=True
    )
    for s in gainers:
        seen_tickers.add(s["ticker"])

    new_highs = filter_signal_stocks(
        signals_data.get("ta_newhigh", []),
        session_key,
        positive_only=True,
        skip_tickers=seen_tickers,
    )
    for s in new_highs:
        seen_tickers.add(s["ticker"])

    most_active = filter_signal_stocks(
        signals_data.get("ta_mostactive", []),
        session_key,
        positive_only=True,
        skip_tickers=seen_tickers,
    )
    for s in most_active:
        seen_tickers.add(s["ticker"])

    unusual_vol = filter_signal_stocks(
        signals_data.get("ta_unusualvolume", []),
        session_key,
        positive_only=True,
        skip_tickers=seen_tickers,
    )

    all_combined = gainers + new_highs + most_active + unusual_vol

    unique_dict = {}
    for item in all_combined:
        t = item["ticker"]
        if t not in unique_dict or item["change"] > unique_dict[t]["change"]:
            unique_dict[t] = item

    final_list = list(unique_dict.values())
    if not final_list:
        return None, []

    final_list.sort(key=lambda x: x["change"], reverse=True)
    top_20 = final_list[:20]

    sa_tz = pytz.timezone("Asia/Riyadh")
    time_sa = datetime.now(sa_tz).strftime("%I:%M %p")

    current_tickers = [item["ticker"] for item in top_20]

    lines = [f"⏱️ <b>{session_title} · آخر 3 دقائق · {time_sa} بتوقيت السعودية</b>\n"]

    for idx, item in enumerate(top_20, 1):
        t = item["ticker"]
        tv_url = f"https://www.tradingview.com/chart/?symbol={t}"
        ch_str = item["change_str"]

        is_new = t not in last_summary_set
        new_mark = " 🆕" if is_new else ""

        lines.append(
            f"{idx}. <a href='{tv_url}'>{t}</a> {html.escape(ch_str)} · ${item['price']:.2f}{new_mark}"
        )

    return "\n".join(lines), current_tickers


def run_individual_alerts(session_name, signals_data, state, deadline=None):
    stock_state = state.setdefault("stocks", {})
    seen_tickers = set()
    persist_cb = lambda: save_state(state)
    ai_budget = {"remaining": max(0, AI_MAX_ALERTS_PER_CYCLE)}

    stages = [
        ("ta_topgainers", "Top Gainers", False),
        ("ta_newhigh", "New High", False),
        ("ta_mostactive", "Most Active", True),
        ("ta_unusualvolume", "Unusual Volume", True),
    ]

    for sig_key, sig_label, pos_only in stages:
        if deadline is not None and time.time() >= deadline:
            break
        batch = signals_data.get(sig_key, [])
        send_stock_cards(
            session_name,
            batch,
            sig_label,
            stock_state,
            positive_only=pos_only,
            skip_tickers=seen_tickers,
            deadline=deadline,
            on_sent=persist_cb,
            ai_budget=ai_budget,
        )
        for s in batch:
            t = str(s.get("row_key", "")).strip().upper()
            if t:
                seen_tickers.add(t)


def seconds_to_next_session_start():
    ny_tz = pytz.timezone("America/New_York")
    now_ny = datetime.now(ny_tz)
    starts = [(3, 55), (9, 30), (16, 0)]
    for day_offset in range(0, 8):
        day = now_ny + timedelta(days=day_offset)
        if day.weekday() >= 5:
            continue
        for h, m in starts:
            cand = ny_tz.localize(datetime(day.year, day.month, day.day, h, m))
            if cand > now_ny:
                return (cand - now_ny).total_seconds()
    return None


def run_session_batch():
    print(
        f"🚀 تشغيل الرادار (الجلسة: {RADAR_SESSION_ENV or 'AUTO'} | الحد الأقصى: {MAX_RUN_SECONDS} ثانية)..."
    )
    start_time = time.time()
    state = load_state()
    last_session_key = None
    next_tick = start_time

    try:
        while True:
            elapsed = time.time() - start_time
            if elapsed >= MAX_RUN_SECONDS:
                print(
                    "⏱️ تم الوصول للحد الزمني المحدد لهذه الجلسة/الدفعة؛ سيتم إغلاق التشغيل بنظافة."
                )
                break

            session_key, session_title = get_market_session_and_name()

            if session_key:
                if not state.get("was_open"):
                    if send_telegram_message(
                        f"🟢 <b>بدء رادار التداول الحركي لـ {session_title}</b>"
                    ):
                        state["was_open"] = True
                elif last_session_key and session_key != last_session_key:
                    send_telegram_message(
                        f"🟢 <b>بدء رادار التداول الحركي لـ {session_title}</b>"
                    )

                if session_key != last_session_key:
                    next_tick = time.time()
                last_session_key = session_key

                cycle_start = time.time()
                max_end = start_time + MAX_RUN_SECONDS - 2
                alert_deadline = min(
                    cycle_start + max(30, INTERVAL_SECONDS - CYCLE_SAFETY_BUFFER), max_end
                )

                try:
                    signals_data = fetch_all_signals()

                    print(f"⏳ جاري إنشاء وإرسال التقرير المجمع لـ ({session_title})...")
                    report_message, summary_tickers = build_summary_report(
                        session_key, session_title, signals_data, state
                    )
                    if report_message:
                        if send_telegram_message(report_message, parse_mode="HTML"):
                            state["last_summary_tickers"] = summary_tickers
                            print("✅ تم إرسال التقرير المجمع بنجاح.")
                            save_state(state)

                    print(f"⏳ فحص وإرسال التنبيهات الفردية لـ ({session_title})...")
                    run_individual_alerts(
                        session_key, signals_data, state, deadline=alert_deadline
                    )
                    save_state(state)
                except Exception as e:
                    print(f"❌ خطأ في الدورة الحالية (سيستمر الرادار): {e}")

                now = time.time()
                next_tick += INTERVAL_SECONDS
                while next_tick <= now:
                    next_tick += INTERVAL_SECONDS

                wake_at = next_tick
                to_boundary = seconds_to_next_session_start()
                if to_boundary is not None:
                    wake_at = min(next_tick, now + to_boundary + 0.2)

                if wake_at - start_time >= MAX_RUN_SECONDS:
                    print(
                        "⏱️ التحديث القادم يتجاوز الحد الزمني للجلسة الحالية؛ إنهاء الدفعة بنظافة."
                    )
                    break

                sleep_for = max(0.0, wake_at - time.time())
                print(f"💤 التحديث القادم بعد {int(sleep_for)} ثانية...")
                time.sleep(sleep_for)
            else:
                if state.get("was_open"):
                    if send_telegram_message(
                        "🔴 <b>انتهت فترات التداول بالكامل (إغلاق السوق). يتوقف الرادار الآن مؤقتاً لحين الجلسة القادمة.</b>"
                    ):
                        state["was_open"] = False
                        state["last_summary_tickers"] = []
                        save_state(state)

                wait = seconds_to_next_session_start()
                elapsed = time.time() - start_time
                if wait is not None and elapsed + wait < MAX_RUN_SECONDS:
                    print(
                        f"😴 السوق مغلق. الانتظار {int(wait)} ثانية حتى بداية الجلسة القادمة بالضبط."
                    )
                    time.sleep(wait + 0.2)
                    last_session_key = None
                    continue

                print("😴 السوق مغلق حالياً. إنهاء التشغيل بانتظار الجلسة القادمة.")
                break
    except KeyboardInterrupt:
        print("\n🛑 تم إيقاف الرادار يدوياً؛ جاري حفظ الحالة...")
    finally:
        save_state(state)
        print("✅ انتهى التشغيل بنجاح.")


if __name__ == "__main__":
    run_session_batch()

import os
import io
import re
import json
import time
import random
import html
from html.parser import HTMLParser
from datetime import datetime, timedelta
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yfinance as yf
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

try:
    import cloudscraper
    _scraper = cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "desktop": True}
    )
except ImportError:
    _scraper = None

try:
    from deep_translator import GoogleTranslator
    HAS_TRANSLATOR = True
except ImportError:
    GoogleTranslator = None
    HAS_TRANSLATOR = False

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "").strip()
MASSIVE_API_KEY = os.getenv("MASSIVE_API_KEY", "").strip()

if not BOT_TOKEN:
    raise ValueError("يرجى ضبط متغير BOT_TOKEN أولاً.")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

FINVIZ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://finviz.com/",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

SEC_HEADERS = {
    "User-Agent": os.getenv("SEC_USER_AGENT", "StockRadarBot/1.1 (contact@stockradar.com)")
}

SEC_FORM_NAMES = {
    "10-K": "التقرير السنوي",
    "10-Q": "التقرير الفصلي",
    "20-F": "تقرير سنوي أجنبي",
    "6-K": "تقرير مصدر أجنبي",
    "8-K": "إفصاح جوهري",
    "3": "ملكية مبدئية لمطلع",
    "4": "تغيّر ملكية لمطلع",
    "5": "بيان ملكية سنوي",
    "144": "إشعار بيع لمطلع",
    "S-1": "طرح أوراق مالية",
    "S-3": "طرح أوراق مالية",
    "F-1": "طرح أجنبي",
    "F-3": "طرح أجنبي",
    "DEF 14A": "بيان الجمعية العمومية",
}

# --- فواصل الشارت والأزرار الأصلية (لا تتغير) ---
TF_CONFIG = {
    "15m": {"label": "15m", "ar": "15 دقيقة", "period": "5d", "interval": "15m", "resample": None, "bars": 80},
    "2h":  {"label": "2H",  "ar": "ساعتين",   "period": "30d", "interval": "60m", "resample": "2h", "bars": 80},
    "1d":  {"label": "Daily", "ar": "يومي",   "period": "6mo", "interval": "1d", "resample": None, "bars": 85},
    "1wk": {"label": "Weekly", "ar": "أسبوعي", "period": "2y",  "interval": "1wk", "resample": None, "bars": 85},
}


def create_finviz_session():
    s = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=[403, 429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(FINVIZ_HEADERS)
    return s


finviz_session = create_finviz_session()

session = requests.Session()
retry = Retry(total=2, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retry))

_cik_cache = {}
_news_cache = {}
_sec_cache = {}
_signal_cache = {}
_last_stocks_cache = {}
_extra_info_cache = {}


# --- دوال مساعدة ---
def to_float(value):
    if value is None:
        return None
    s = str(value).replace(",", "").replace("%", "").replace("x", "").strip()
    if not s or s in {"-", "nan", "None"}:
        return None
    mult = 1.0
    if s[-1].upper() == "K":
        mult, s = 1_000.0, s[:-1]
    elif s[-1].upper() == "M":
        mult, s = 1_000_000.0, s[:-1]
    elif s[-1].upper() == "B":
        mult, s = 1_000_000_000.0, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None


def get_current_session_key():
    """تحديد الجلسة الحالية بتوقيت نيويورك"""
    now_ny = datetime.now(pytz.timezone("America/New_York"))
    if now_ny.weekday() >= 5:
        return "Main Session"
    t_ny = now_ny.time()
    pre_start = datetime.strptime("03:55", "%H:%M").time()
    main_start = datetime.strptime("09:30", "%H:%M").time()
    main_end = datetime.strptime("16:00", "%H:%M").time()
    post_end = datetime.strptime("20:05", "%H:%M").time()

    if pre_start <= t_ny < main_start:
        return "Pre-Market"
    if main_start <= t_ny < main_end:
        return "Main Session"
    if main_end <= t_ny <= post_end:
        return "Post-Market"
    return "Main Session"


def get_min_volume(session_name):
    if session_name == "Pre-Market":
        return 1000
    if session_name in ("Main Session", "Post-Market"):
        return 10000
    return 10000


def is_excluded_sector(stock):
    sector = str(stock.get("sector", "")).lower()
    industry = str(stock.get("industry", "")).lower()
    return any(kw in sector or kw in industry for kw in ["bank", "insurance", "restaurant", "beverage"])


def translate_ar(text):
    if not text or text == "لا يوجد خبر حديث":
        return "لا يوجد خبر حديث"

    text = text.strip()

    # 1) المحاولة عبر Google Translate API المباشر (الأسرع والأكثر استقراراً)
    try:
        url = "https://translate.googleapis.com/translate_a/single"
        params = {
            "client": "gtx",
            "sl": "auto",
            "tl": "ar",
            "dt": "t",
            "q": text,
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        }
        r = requests.get(url, params=params, headers=headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            translated = "".join(part[0] for part in data[0] if part and part[0]).strip()
            if translated and translated.lower() != text.lower():
                return translated
    except Exception as e:
        print(f"⚠️ Translate GTX Error: {e}", flush=True)

    # 2) المحاولة عبر deep_translator كبديل أول
    if HAS_TRANSLATOR and GoogleTranslator is not None:
        for _ in range(2):
            try:
                t = GoogleTranslator(source="auto", target="ar").translate(text)
                if t and isinstance(t, str) and t.strip() and t.strip().lower() != text.lower():
                    return t.strip()
            except Exception as e:
                print(f"⚠️ deep_translator Error: {e}", flush=True)
                time.sleep(0.3)

    # 3) المحاولة عبر MyMemory API كبديل مجاني أخير
    try:
        mm_url = "https://api.mymemory.translated.net/get"
        r = requests.get(mm_url, params={"q": text, "langpair": "en|ar"}, timeout=10)
        if r.status_code == 200:
            t = r.json().get("responseData", {}).get("translatedText", "").strip()
            if t and t.lower() != text.lower():
                return t
    except Exception as e:
        print(f"⚠️ MyMemory Error: {e}", flush=True)

    return text


def get_sec_desc(form_name):
    f = str(form_name).upper().strip()
    base = f[:-2] if f.endswith("/A") else f
    prefix = "تعديل: " if f.endswith("/A") else ""
    if "13D" in base:
        return prefix + "ملكية 5%+ (نشطة)"
    if "13G" in base:
        return prefix + "ملكية 5%+ (سلبية)"
    if base.startswith("424B"):
        return prefix + "نشرة طرح أوراق مالية"
    return prefix + SEC_FORM_NAMES.get(base, "إفصاح رسمي")


def fetch_short_and_splits(ticker):
    """جلب Short Interest وأيام التغطية + آخر تقسيم وعدد التقسيمات السابقة (yfinance + Finviz + Massive)"""
    now = time.time()
    if ticker in _extra_info_cache and now - _extra_info_cache[ticker][0] < 1800:
        return _extra_info_cache[ticker][1]

    short_shares = None
    short_float = None
    days_to_cover = None
    short_date = None
    last_split_text = "لا يوجد تقسيم مسجل"
    split_count = 0

    # 1) المحاولة الأولى: yfinance
    try:
        tk = yf.Ticker(ticker)
        info = tk.info or {}

        ss = info.get("sharesShort")
        sr = info.get("shortRatio")
        sf = info.get("shortPercentOfFloat")
        sd = info.get("dateShortInterest")
        if ss:
            short_shares = int(ss)
        if sr:
            days_to_cover = round(float(sr), 1)
        if sf:
            short_float = f"{float(sf) * 100:.2f}%"
        if sd:
            short_date = datetime.fromtimestamp(int(sd)).strftime("%Y-%m-%d")

        splits = tk.splits
        if splits is not None and not splits.empty:
            split_count = len(splits)
            last_dt = splits.index[-1]
            ratio = float(splits.iloc[-1])
            dt_str = last_dt.strftime("%Y-%m-%d")
            if 0 < ratio < 1.0:
                factor = round(1.0 / ratio, 2)
                factor_str = str(int(factor)) if factor.is_integer() else str(factor)
                last_split_text = f"تقسيم عكسي ({factor_str}:1) بتاريخ {dt_str}"
            elif ratio > 1.0:
                factor = round(ratio, 2)
                factor_str = str(int(factor)) if factor.is_integer() else str(factor)
                last_split_text = f"تقسيم أسهم ({factor_str}:1) بتاريخ {dt_str}"
    except Exception as e:
        print(f"⚠️ yfinance short/splits error ({ticker}): {e}", flush=True)

    # 2) المحاولة الثانية (الأقوى للشورت): Finviz Quote Page
    if short_shares is None or days_to_cover is None:
        try:
            r_fv = finviz_session.get(f"https://finviz.com/quote.ashx?t={ticker}", timeout=10)
            if r_fv.status_code == 200:
                txt = r_fv.text
                # استخراج Short Float
                m_sf = re.search(r'>Short Float</td>\s*<td[^>]*><b>([^<]+)</b>', txt)
                if m_sf and m_sf.group(1).strip() != "-":
                    short_float = m_sf.group(1).strip()
                # استخراج Short Ratio (Days to Cover)
                m_sr = re.search(r'>Short Ratio</td>\s*<td[^>]*><b>([^<]+)</b>', txt)
                if m_sr and m_sr.group(1).strip() != "-":
                    days_to_cover = float(m_sr.group(1).strip())
                # استخراج Short Interest (عدد الأسهم)
                m_si = re.search(r'>Short Interest</td>\s*<td[^>]*><b>([^<]+)</b>', txt)
                if m_si and m_si.group(1).strip() != "-":
                    val = to_float(m_si.group(1).strip())
                    if val:
                        short_shares = int(val)
        except Exception as e:
            print(f"⚠️ Finviz short error ({ticker}): {e}", flush=True)

    # 3) المحاولة الثالثة للتقسيمات عبر MASSIVE_API_KEY
    if MASSIVE_API_KEY and split_count == 0:
        try:
            r_sp = requests.get(
                "https://api.massive.com/v3/reference/splits",
                params={"ticker": ticker, "limit": 50, "apiKey": MASSIVE_API_KEY},
                timeout=8,
            )
            if r_sp.status_code == 200:
                results = r_sp.json().get("results", [])
                if results:
                    split_count = len(results)
                    latest = results[0]
                    sf_val = float(latest.get("split_from") or 1)
                    st_val = float(latest.get("split_to") or 1)
                    dt_str = str(latest.get("execution_date", ""))
                    if sf_val > st_val:
                        last_split_text = f"تقسيم عكسي ({int(sf_val)}:{int(st_val)}) بتاريخ {dt_str}"
                    else:
                        last_split_text = f"تقسيم أسهم ({int(st_val)}:{int(sf_val)}) بتاريخ {dt_str}"
        except Exception as e:
            print(f"⚠️ Massive splits error ({ticker}): {e}", flush=True)

    # تنسيق النص النهائي للشورت
    parts = []
    if short_shares is not None:
        parts.append(f"<code>{short_shares:,}</code> سهم")
    if short_float:
        parts.append(f"({short_float})")
    if days_to_cover is not None:
        parts.append(f"تغطية: {days_to_cover} يوم")
    if short_date:
        parts.append(f"[{short_date}]")

    if parts:
        short_line = "🩳 <b>Short Interest:</b> " + " | ".join(parts)
    else:
        short_line = "🩳 <b>Short Interest:</b> غير متاح"

    splits_line = (
        f"✂️ <b>آخر تقسيم:</b> {last_split_text}\n"
        f"🔢 <b>عدد التقسيمات السابقة:</b> <code>{split_count}</code> مرة"
    )

    out = {
        "short_line": short_line,
        "splits_line": splits_line,
        "short_plain": short_line.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", ""),
        "splits_plain": splits_line.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", ""),
    }
    _extra_info_cache[ticker] = (now, out)
    return out


# --- جلب السعر اللحظي الفعلي (Pre-Market / After-Hours / Live) ---
def fetch_true_prepost_price(ticker):
    """جلب السعر اللحظي الفعلي بما فيه Pre-Market و After-Hours من Yahoo Finance."""
    try:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
            f"?range=1d&interval=1m&includePrePost=true&_={int(time.time())}"
        )
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if r.status_code == 200:
            res = r.json()["chart"]["result"][0]
            meta = res.get("meta", {})
            ts_list = res.get("timestamp", [])
            closes = res["indicators"]["quote"][0]["close"]
            for t, c in zip(reversed(ts_list), reversed(closes)):
                if c is not None and c > 0:
                    periods = meta.get("currentTradingPeriod", {})
                    pre_p = periods.get("pre", {})
                    post_p = periods.get("post", {})
                    if pre_p.get("start", 0) <= t < pre_p.get("end", 0):
                        tag = "PRE"
                    elif post_p.get("start", 0) <= t < post_p.get("end", 0):
                        tag = "AFTER"
                    else:
                        tag = "LIVE"
                    return float(c), tag
    except Exception as e:
        print(f"⚠️ PrePost Price Error ({ticker}): {e}", flush=True)
    return None, None


# --- دوال Finnhub API (أسعار لحظية + أخبار رسمية) ---
def fetch_finnhub_quote(ticker):
    if not FINNHUB_API_KEY:
        return None
    try:
        url = "https://finnhub.io/api/v1/quote"
        r = requests.get(url, params={"symbol": ticker, "token": FINNHUB_API_KEY}, timeout=6)
        if r.status_code == 200:
            q = r.json()
            price = q.get("c")
            if price and float(price) > 0:
                dp = float(q.get("dp") or 0.0)
                return {
                    "ticker": ticker,
                    "price": float(price),
                    "change": f"{dp:+.2f}%",
                    "high": float(q.get("h") or 0.0),
                    "low": float(q.get("l") or 0.0),
                    "prev_close": float(q.get("pc") or 0.0),
                    "source": "Finnhub ⚡",
                }
    except Exception as e:
        print(f"⚠️ Finnhub Quote Error ({ticker}): {e}", flush=True)
    return None


def fetch_finnhub_news(ticker):
    if not FINNHUB_API_KEY:
        return None
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        url = "https://finnhub.io/api/v1/company-news"
        r = requests.get(
            url,
            params={"symbol": ticker, "from": week_ago, "to": today, "token": FINNHUB_API_KEY},
            timeout=6,
        )
        if r.status_code == 200:
            items = r.json()
            if isinstance(items, list) and items:
                headline = str(items[0].get("headline", "")).strip()
                if headline:
                    if len(headline) > 120:
                        headline = headline[:117] + "..."
                    return translate_ar(headline)
    except Exception as e:
        print(f"⚠️ Finnhub News Error ({ticker}): {e}", flush=True)
    return None


class FinvizRowsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.current_row, self.cell_id, self.cell_depth, self.cell_text = [], None, None, 0, []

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
            self.cell_id, self.cell_depth, self.cell_text = a["data-column-id"], 1, []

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
        self.headlines, self.in_table, self.in_a, self.buf = [], False, False, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table" and a.get("id") == "news-table":
            self.in_table = True
        elif self.in_table and tag == "a":
            self.in_a, self.buf = True, []

    def handle_endtag(self, tag):
        if tag == "table" and self.in_table:
            self.in_table = False
        elif self.in_a and tag == "a":
            self.in_a = False
            h = "".join(self.buf).strip()
            if h and h not in self.headlines:
                self.headlines.append(h)

    def handle_data(self, data):
        if self.in_a:
            self.buf.append(data)


# --- جلب الأسهم المتحركة ---
def fetch_tradingview_fallback(signal, limit=12):
    """بديل سريع من TradingView يدعم الجلسات الثلاث (Pre / Regular / Post) تلقائياً"""
    url = "https://scanner.tradingview.com/america/scan"
    session_name = get_current_session_key()

    if session_name == "Pre-Market":
        chg_col, price_col, vol_col = "premarket_change", "premarket_close", "premarket_volume"
        min_vol = 1000
    elif session_name == "Post-Market":
        chg_col, price_col, vol_col = "postmarket_change", "postmarket_close", "postmarket_volume"
        min_vol = 10000
    else:
        chg_col, price_col, vol_col = "change", "close", "volume"
        min_vol = 10000

    filters = [
        {"left": "type", "operation": "equal", "right": "stock"},
        {"left": "subtype", "operation": "equal", "right": "common"},
        {"left": chg_col, "operation": "nempty"},
        {"left": vol_col, "operation": "greater", "right": min_vol},
    ]

    if signal == "ta_mostactive":
        sort_by = vol_col
    elif signal == "ta_unusualvolume":
        sort_by = "relative_volume_10d_calc"
        filters.append({"left": "relative_volume_10d_calc", "operation": "greater", "right": 1.2})
    elif signal == "ta_newhigh":
        sort_by = chg_col
        filters.append({"left": price_col, "operation": "egreater", "right": "price_52_week_high"})
    else:  # ta_topgainers
        sort_by = chg_col

    payload = {
        "filter": filters,
        "options": {"lang": "en"},
        "markets": ["america"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": [
            "name",
            "close",
            price_col,
            chg_col,
            vol_col,
            "sector",
            "industry",
        ],
        "sort": {"sortBy": sort_by, "sortOrder": "desc"},
        "range": [0, limit * 2],
    }

    stocks = []
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            rows = r.json().get("data", [])
            for row in rows:
                d = row.get("d", [])
                if len(d) < 5:
                    continue
                t = str(d[0]).upper().strip()
                price = d[2] if d[2] is not None else d[1]
                chg = d[3]
                vol = d[4]
                sector_val = str(d[5] or "-") if len(d) > 5 else "-"
                industry_val = str(d[6] or "-") if len(d) > 6 else "-"

                if not t or price is None or chg is None:
                    continue

                item = {
                    "ticker": t,
                    "price": round(float(price), 2),
                    "change": f"{float(chg):+.2f}%",
                    "volume": f"{int(vol):,}" if vol else "-",
                    "sector": sector_val,
                    "industry": industry_val,
                }
                if is_excluded_sector(item):
                    continue

                _last_stocks_cache[t] = item
                stocks.append(item)
                if len(stocks) >= limit:
                    break
    except Exception as e:
        print(f"⚠️ TradingView Fallback Error ({signal}): {e}", flush=True)
    return stocks


def fetch_yahoo_fallback(signal, limit=12):
    yf_map = {
        "ta_topgainers": "day_gainers",
        "ta_newhigh": "aggressive_small_caps",
        "ta_mostactive": "most_actives",
        "ta_unusualvolume": "undervalued_growth_stocks",
    }
    scr_id = yf_map.get(signal, "day_gainers")
    url = f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?formatted=false&scrIds={scr_id}&count={limit}"
    stocks = []
    try:
        r = requests.get(url, headers={"User-Agent": FINVIZ_HEADERS["User-Agent"]}, timeout=10)
        if r.status_code == 200:
            quotes = r.json().get("finance", {}).get("result", [{}])[0].get("quotes", [])
            for q in quotes:
                t = str(q.get("symbol", "")).upper().strip()
                price = q.get("regularMarketPrice")
                if not t or not price:
                    continue
                chg = q.get("regularMarketChangePercent", 0.0)
                vol = q.get("regularMarketVolume", 0)
                item = {
                    "ticker": t,
                    "price": float(price),
                    "change": f"{float(chg):+.2f}%",
                    "volume": f"{int(vol):,}" if vol else "-",
                    "sector": "-",
                    "industry": "-",
                }
                _last_stocks_cache[t] = item
                stocks.append(item)
                if len(stocks) >= limit:
                    break
    except Exception as e:
        print(f"⚠️ Yahoo Fallback Error ({signal}): {e}", flush=True)
    return stocks


def fetch_finviz(signal, limit=12):
    """جلب دقيق من Finviz بجلسة ثابتة وإعادة محاولة + فلترة فوليوم الجلسة + بديل TradingView"""
    now = time.time()
    cached = _signal_cache.get(signal)
    if cached and (now - cached[0]) < 60:
        return cached[1], cached[2]

    url = f"https://finviz.com/screener.ashx?v=111&s={signal}"
    html_text = None
    source_name = "Finviz"
    session_name = get_current_session_key()
    min_vol = get_min_volume(session_name)

    try:
        time.sleep(random.uniform(1.0, 2.0))
        res = finviz_session.get(url, timeout=20)
        if res.status_code == 200:
            html_text = res.text
        else:
            print(f"⚠️ Finviz session status {res.status_code} for {signal}", flush=True)
    except Exception as e:
        print(f"⚠️ Finviz session error ({signal}): {e}", flush=True)

    if not html_text and _scraper is not None:
        try:
            res2 = _scraper.get(url, headers=FINVIZ_HEADERS, timeout=15)
            if res2.status_code == 200:
                html_text = res2.text
        except Exception as e:
            print(f"⚠️ Finviz cloudscraper error ({signal}): {e}", flush=True)

    stocks = []
    if html_text:
        p = FinvizRowsParser()
        p.feed(html_text)
        seen = set()
        for row in p.rows:
            t = str(row.get("row_key", "")).strip().upper()
            if not t or t in seen:
                continue
            seen.add(t)

            price = to_float(row.get("price"))
            if not price or price <= 0:
                continue

            volume_val = to_float(row.get("volume"))
            if volume_val is None or volume_val < min_vol:
                continue

            if is_excluded_sector(row):
                continue

            chg_val = to_float(row.get("change"))
            if signal in ("ta_mostactive", "ta_unusualvolume") and (chg_val is None or chg_val <= 0):
                continue

            chg_str = str(row.get("change", "0%"))
            if chg_val is not None and chg_val > 0 and not chg_str.startswith("+"):
                chg_str = "+" + chg_str

            item = {
                "ticker": t,
                "price": price,
                "change": chg_str,
                "volume": str(row.get("volume", "-")),
                "sector": str(row.get("sector", "-")),
                "industry": str(row.get("industry", "-")),
            }
            _last_stocks_cache[t] = item
            stocks.append(item)
            if len(stocks) >= limit:
                break

    if not stocks:
        stocks = fetch_tradingview_fallback(signal, limit=limit)
        source_name = "TradingView (بديل)"

    if not stocks:
        stocks = fetch_yahoo_fallback(signal, limit=limit)
        source_name = "Yahoo (بديل مؤقت)"

    if stocks:
        _signal_cache[signal] = (now, stocks, source_name)
    elif cached:
        return cached[1], cached[2]
    return stocks, source_name


def get_stock_info_fallback(ticker):
    cached = _last_stocks_cache.get(ticker, {})
    live_p, live_tag = fetch_true_prepost_price(ticker)
    fh = fetch_finnhub_quote(ticker)

    if live_p is not None:
        prev_close = fh["prev_close"] if fh and fh.get("prev_close") else None
        if prev_close and prev_close > 0:
            dp = ((live_p - prev_close) / prev_close) * 100.0
            chg_str = f"{dp:+.2f}%"
        else:
            chg_str = fh["change"] if fh else cached.get("change", "0.00%")
        item = {
            "ticker": ticker,
            "price": live_p,
            "change": chg_str,
            "volume": cached.get("volume", "-"),
            "sector": cached.get("sector", "-"),
            "industry": cached.get("industry", "-"),
            "source": f"Yahoo {live_tag} ⚡",
        }
        _last_stocks_cache[ticker] = item
        return item

    if fh:
        item = {
            "ticker": ticker,
            "price": fh["price"],
            "change": fh["change"],
            "volume": cached.get("volume", "-"),
            "sector": cached.get("sector", "-"),
            "industry": cached.get("industry", "-"),
            "source": fh["source"],
        }
        _last_stocks_cache[ticker] = item
        return item

    if ticker in _last_stocks_cache:
        return _last_stocks_cache[ticker]

    try:
        tk = yf.Ticker(ticker)
        hist = tk.history(period="5d", interval="1d")
        if hist is not None and not hist.empty:
            close = float(hist["Close"].iloc[-1])
            prev = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else close
            chg_pct = ((close - prev) / prev * 100.0) if prev else 0.0
            vol = int(hist["Volume"].iloc[-1]) if "Volume" in hist else 0
            info = tk.info or {}
            item = {
                "ticker": ticker,
                "price": close,
                "change": f"{chg_pct:+.2f}%",
                "volume": f"{vol:,}",
                "sector": str(info.get("sector", "-")),
                "industry": str(info.get("industry", "-")),
                "source": "Yahoo",
            }
            _last_stocks_cache[ticker] = item
            return item
    except Exception as e:
        print(f"⚠️ yfinance info error ({ticker}): {e}", flush=True)
    return None


def fetch_news(ticker):
    now = time.time()
    if ticker in _news_cache and now - _news_cache[ticker][0] < 900:
        return _news_cache[ticker][1]

    fh_news = fetch_finnhub_news(ticker)
    if fh_news:
        if any("\u0600" <= ch <= "\u06FF" for ch in fh_news):
            _news_cache[ticker] = (now, fh_news)
        return fh_news

    news = "لا يوجد خبر حديث"
    try:
        time.sleep(random.uniform(0.4, 0.9))
        res = finviz_session.get(f"https://finviz.com/quote.ashx?t={ticker}", timeout=12)
        if res.status_code == 200:
            p = FinvizNewsParser()
            p.feed(res.text)
            if p.headlines:
                h = p.headlines[0]
                if len(h) > 120:
                    h = h[:117] + "..."
                news = translate_ar(h)
    except Exception:
        pass

    # لا يُحفظ الخبر في الكاش إلا إذا تمت ترجمته فعلياً إلى العربية
    if news and news != "لا يوجد خبر حديث" and any("\u0600" <= ch <= "\u06FF" for ch in news):
        _news_cache[ticker] = (now, news)
    return news


def fetch_sec(ticker):
    global _cik_cache
    now = time.time()
    if ticker in _sec_cache and now - _sec_cache[ticker][0] < 1800:
        return _sec_cache[ticker][1]
    if not _cik_cache:
        try:
            r = session.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS, timeout=8)
            if r.status_code == 200:
                _cik_cache = {str(v["ticker"]).upper(): str(v["cik_str"]) for v in r.json().values()}
        except Exception:
            pass
    cik = _cik_cache.get(ticker)
    lines = []
    if cik:
        try:
            r = session.get(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json", headers=SEC_HEADERS, timeout=8)
            if r.status_code == 200:
                rec = r.json().get("filings", {}).get("recent", {})
                forms = rec.get("form", [])
                dates = rec.get("filingDate", [])
                accs = rec.get("accessionNumber", [])
                docs = rec.get("primaryDocument", [])
                for i in range(min(3, len(forms))):
                    f_form = str(forms[i])
                    f_date = str(dates[i])
                    acc_num = str(accs[i]) if i < len(accs) else ""
                    p_doc = str(docs[i]) if i < len(docs) else ""
                    acc_clean = acc_num.replace("-", "")
                    if p_doc and acc_clean:
                        f_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_clean}/{p_doc}"
                    elif acc_clean:
                        f_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_clean}/{acc_num}-index.htm"
                    else:
                        f_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40"
                    desc = get_sec_desc(f_form)
                    lines.append(
                        f"• <a href='{f_url}'><b>{html.escape(f_form)}</b></a> — <code>{f_date}</code> ({html.escape(desc)})"
                    )
        except Exception:
            pass
    summary = "\n".join(lines) if lines else "• لا توجد إفصاحات حديثة"
    out = (summary, cik or ticker)
    _sec_cache[ticker] = (now, out)
    return out


# --- حساب RSI و ATR(14) و VWAP المطابقة لسكربت Plan Pro v30 ---
def compute_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


def compute_atr(df, period=14):
    high = df["High"]
    low = df["Low"]
    prev_close = df["Close"].shift(1)
    tr = np.maximum(
        high - low,
        np.maximum((high - prev_close).abs(), (low - prev_close).abs())
    )
    return tr.ewm(alpha=1 / period, min_periods=period, adjust=False).mean().fillna(high - low)


def compute_vwap(df):
    tp = (df["High"] + df["Low"] + df["Close"]) / 3.0
    vol = df["Volume"].fillna(0)
    cum_vol = vol.cumsum().replace(0, np.nan)
    return (tp * vol).cumsum() / cum_vol


# --- توليد الشارت المطور (Plan Pro v30 + ارتفاع متوازن للجوال بدون فراغ أسود) ---
def generate_analysis_chart(ticker, tf_key="1d"):
    cfg = TF_CONFIG.get(tf_key, TF_CONFIG["1d"])
    df = yf.Ticker(ticker).history(period=cfg["period"], interval=cfg["interval"])
    if df is None or df.empty:
        return None, None

    if cfg["resample"]:
        df = df.resample(cfg["resample"]).agg({
            "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
        }).dropna()

    # تحديث السعر اللحظي الحقيقي (Pre-Market / After-Hours / Live)
    live_p, live_tag_str = fetch_true_prepost_price(ticker)
    if live_p is None:
        fh_live = fetch_finnhub_quote(ticker)
        if fh_live and fh_live.get("price"):
            live_p = float(fh_live["price"])
            live_tag_str = "LIVE"

    if live_p is not None:
        df.iloc[-1, df.columns.get_loc("Close")] = live_p
        df.iloc[-1, df.columns.get_loc("High")] = max(float(df["High"].iloc[-1]), live_p)
        df.iloc[-1, df.columns.get_loc("Low")] = min(float(df["Low"].iloc[-1]), live_p)

    # حساب مؤشرات Plan Pro v30
    df["RSI"] = compute_rsi(df["Close"], 14)
    df["ATR"] = compute_atr(df, 14)
    df["EMA8"] = df["Close"].ewm(span=8, adjust=False).mean()
    df["EMA21"] = df["Close"].ewm(span=21, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["EMA100"] = df["Close"].ewm(span=100, adjust=False).mean()
    df["EMA200"] = df["Close"].ewm(span=200, adjust=False).mean()
    df["VWAP"] = compute_vwap(df)
    df["VolSMA20"] = df["Volume"].shift(1).rolling(20).mean()

    df = df.tail(cfg["bars"]).copy()
    if len(df) < 15:
        return None, None

    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    volumes = df["Volume"].values
    rsi_vals = df["RSI"].values
    atr_vals = df["ATR"].values
    ema8 = df["EMA8"].values
    ema21 = df["EMA21"].values
    ema50 = df["EMA50"].values
    ema100 = df["EMA100"].values
    ema200 = df["EMA200"].values
    vwap_vals = df["VWAP"].values
    vol_sma20 = df["VolSMA20"].values

    n = len(df)
    xs = np.arange(n)

    last_close = float(closes[-1])
    last_open = float(opens[-1])
    last_high = float(highs[-1])
    last_low = float(lows[-1])
    prev_close = float(closes[-2]) if n >= 2 else last_close
    chg_val = last_close - prev_close
    chg_pct = (chg_val / prev_close * 100.0) if prev_close else 0.0
    last_rsi = float(rsi_vals[-1])
    last_atr = float(atr_vals[-1]) if not np.isnan(atr_vals[-1]) else max((highs - lows).mean(), last_close * 0.02)
    last_vwap = float(vwap_vals[-1]) if not np.isnan(vwap_vals[-1]) else last_close
    last_e50 = float(ema50[-1])
    last_e100 = float(ema100[-1])
    last_e200 = float(ema200[-1])

    price_max = float(highs.max())
    price_min = float(lows.min())
    price_range = max(price_max - price_min, 1e-6)

    # الدعوم والمقاومات المحورية (Swing High / Low)
    raw_supply, raw_demand = [], []
    win = 4
    for i in range(win, n - win):
        if highs[i] == max(highs[i - win:i + win + 1]):
            raw_supply.append(float(highs[i]))
        if lows[i] == min(lows[i - win:i + win + 1]):
            raw_demand.append(float(lows[i]))

    def merge_levels(levels, min_gap, desc=True):
        levels = sorted(levels, reverse=desc)
        merged = []
        for lv in levels:
            if not merged or abs(merged[-1] - lv) >= min_gap:
                merged.append(lv)
        return merged

    min_gap = max(last_atr * 1.1, price_range * 0.07)
    resistances = merge_levels([lv for lv in raw_supply if lv > last_close * 1.004], min_gap, desc=False)[:2]
    supports = merge_levels([lv for lv in raw_demand if lv < last_close * 0.996], min_gap, desc=True)[:2]

    # --- حسابات Plan Pro v30 (الوقف الأساسي + الوقف المتحرك + الأهداف) ---
    swing_low = supports[0] if supports else None
    has_struct = swing_low is not None and swing_low < last_close * 0.985
    final_stop = round(swing_low * 0.995, 2) if has_struct else round(last_close - last_atr * 1.5, 2)
    live_stop = round(float(lows[-6:].min()) - last_atr * 0.25, 2)

    step_mult = 1.4 if tf_key == "1wk" else (0.9 if tf_key == "1d" else 1.5)
    step = last_atr * step_mult
    tp1 = round(last_close + step, 2)
    tp2 = round(last_close + step * 2, 2)
    targets = resistances if resistances else [tp1, tp2]

    # --- شموع السيولة السوداء (Volume > 2x SMA20) ---
    black_candles = set()
    for i in range(n):
        if not np.isnan(vol_sma20[i]) and vol_sma20[i] > 0 and volumes[i] > vol_sma20[i] * 2.0:
            black_candles.add(i)

    # --- كونفلونس الدخول المبسط (Confluence Score) ---
    score = 0
    if last_close >= last_vwap:
        score += 2
    if last_close >= last_e50:
        score += 2
    if last_close >= last_e100:
        score += 1
    if last_close >= last_e200:
        score += 1
    if last_close > final_stop:
        score += 1
    if (n - 1) in black_candles or (n - 2) in black_candles:
        score += 2

    bg_color = "#0b0f19"
    grid_color = "#1c2230"
    text_color = "#d1d5db"
    up_color = "#22c55e"
    down_color = "#ef4444"

    fig, (ax, ax_vol, ax_rsi) = plt.subplots(
        3, 1, figsize=(10.8, 6.2), dpi=150, sharex=True,
        gridspec_kw={"height_ratios": [4.6, 0.75, 1.1], "hspace": 0.05}
    )
    fig.patch.set_facecolor(bg_color)
    for a in (ax, ax_vol, ax_rsi):
        a.set_facecolor(bg_color)
        a.grid(color=grid_color, linestyle="-", linewidth=0.5, alpha=0.6, zorder=0)
        a.tick_params(axis="y", colors=text_color, labelsize=8)
        a.yaxis.tick_right()
        for spine in a.spines.values():
            spine.set_color("#1f2937")
            spine.set_linewidth(0.8)

    # --- سحابة EMA Clouds (8 / 21) ---
    ax.fill_between(xs, ema8, ema21, where=(ema8 >= ema21), color=up_color, alpha=0.12, interpolate=True, zorder=1)
    ax.fill_between(xs, ema8, ema21, where=(ema8 < ema21), color=down_color, alpha=0.12, interpolate=True, zorder=1)

    # --- المتوسطات EMA 50 / 100 / 200 ---
    ax.plot(xs, ema50, color="#3b82f6", linewidth=1.15, alpha=0.9, zorder=2)
    ax.plot(xs, ema100, color="#f59e0b", linewidth=1.15, alpha=0.9, zorder=2)
    ax.plot(xs, ema200, color="#a855f7", linewidth=1.25, alpha=0.9, zorder=2)

    # --- VWAP اللحظي ---
    vwap_col = up_color if last_close >= last_vwap else down_color
    ax.plot(xs, vwap_vals, color=vwap_col, linestyle="--", linewidth=1.35, alpha=0.95, zorder=2)
    ax.text(n + 0.3, last_vwap, f"VWAP {last_vwap:.2f}", color=vwap_col, fontsize=7.2, fontweight="bold", va="center", zorder=7)

    # --- كتابة أسعار المتوسطات على اليمين ---
    ax.text(n + 0.3, last_e50, f"50: {last_e50:.2f}", color="#60a5fa", fontsize=7.0, va="center", zorder=7)
    ax.text(n + 0.3, last_e100, f"100: {last_e100:.2f}", color="#fbbf24", fontsize=7.0, va="center", zorder=7)
    ax.text(n + 0.3, last_e200, f"200: {last_e200:.2f}", color="#c084fc", fontsize=7.0, va="center", zorder=7)

    # --- رسم الشموع اليابانية + شموع السيولة السوداء ---
    for i in xs:
        if i in black_candles:
            ax.plot([i, i], [lows[i], highs[i]], color="#f8fafc", linewidth=1.0, zorder=3)
            b_low = min(opens[i], closes[i])
            b_h = max(abs(closes[i] - opens[i]), price_range * 0.005)
            ax.add_patch(Rectangle((i - 0.32, b_low), 0.64, b_h, facecolor="#020617", edgecolor="#f8fafc", linewidth=0.9, zorder=4))
        else:
            c_col = up_color if closes[i] >= opens[i] else down_color
            ax.plot([i, i], [lows[i], highs[i]], color=c_col, linewidth=1.0, zorder=2)
            b_low = min(opens[i], closes[i])
            b_h = max(abs(closes[i] - opens[i]), price_range * 0.004)
            ax.add_patch(Rectangle((i - 0.3, b_low), 0.6, b_h, facecolor=c_col, edgecolor=c_col, zorder=3))

    # --- خطوط الدعوم والمقاومات (S/R) ---
    for lv in resistances:
        ax.axhline(lv, color=down_color, linestyle="-", linewidth=1.1, alpha=0.8, zorder=1)
        ax.text(n - 1.5, lv, f"R {lv:.2f}", color=down_color, fontsize=7.5, fontweight="bold", ha="right", va="bottom", zorder=6)

    for lv in supports:
        ax.axhline(lv, color=up_color, linestyle="-", linewidth=1.1, alpha=0.8, zorder=1)
        ax.text(n - 1.5, lv, f"S {lv:.2f}", color=up_color, fontsize=7.5, fontweight="bold", ha="right", va="bottom", zorder=6)

    # --- خطوط الوقف الأساسي والوقف المتحرك (Plan Pro v30) ---
    ax.plot([max(0, n - 18), n - 1], [final_stop, final_stop], color="#dc2626", linestyle="-", linewidth=1.8, zorder=5)
    ax.text(max(0, n - 18), final_stop, f"وقف أساسي {final_stop:.2f}", color="#fca5a5", fontsize=7.2, fontweight="bold", va="top", zorder=7)

    ax.plot([max(0, n - 12), n - 1], [live_stop, live_stop], color="#ff6d00", linestyle=":", linewidth=1.9, zorder=5)
    ax.text(max(0, n - 12), live_stop, f"وقف متحرك {live_stop:.2f}", color="#fdba74", fontsize=7.2, fontweight="bold", va="bottom", zorder=7)

    # --- العنوان أعلى اليسار ---
    live_tag = f" [{live_tag_str}]" if live_tag_str else ""
    ax.text(
        0.01, 0.96,
        f"{ticker} · ({cfg['label']}){live_tag}  O{last_open:.2f} H{last_high:.2f} L{last_low:.2f} C{last_close:.2f} ({chg_pct:+.2f}%)",
        transform=ax.transAxes, color="#ffffff", fontsize=8.8, fontweight="bold", va="top", ha="left"
    )

    # --- صندوق خطة Plan Pro v30 أعلى اليمين ---
    conf_txt = f"ENTRY ✅ ({score}/9)" if score >= 5 else f"WAIT ({score}/9)"
    vwap_txt = "Above" if last_close >= last_vwap else "Below"
    box_lines = [
        f"Plan Pro v30 | {conf_txt}",
        f"VWAP: {last_vwap:.2f} ({vwap_txt})",
        f"Live Stop: {live_stop:.2f}",
        f"Final Stop: {final_stop:.2f}",
        f"TP1: {tp1:.2f} | TP2: {tp2:.2f}",
        f"EMA 50/100/200: {last_e50:.1f} / {last_e100:.1f} / {last_e200:.1f}",
    ]
    ax.text(
        0.98, 0.95, "\n".join(box_lines),
        transform=ax.transAxes, color="#f3f4f6", fontsize=7.5, va="top", ha="right",
        linespacing=1.45,
        bbox=dict(boxstyle="round,pad=0.5", facecolor="#111827", edgecolor="#374151", alpha=0.92, linewidth=0.9),
        zorder=8
    )

    # --- تضييق محور السعر (Zoom-in لإلغاء الفراغ الأسود) ---
    visible_vals = [price_min, price_max, final_stop, live_stop]
    y_min = min(visible_vals) - price_range * 0.06
    y_max = max(visible_vals) + price_range * 0.12
    ax.set_xlim(-1, n + 7.5)
    ax.set_ylim(y_min, y_max)

    vol_colors = ["#f8fafc" if i in black_candles else (up_color if closes[i] >= opens[i] else down_color) for i in xs]
    ax_vol.bar(xs, volumes, color=vol_colors, width=0.6, alpha=0.6, zorder=2)
    ax_vol.set_yticks([])

    ax_rsi.plot(xs, rsi_vals, color="#3b82f6", linewidth=1.25, zorder=3)
    ax_rsi.axhline(70, color=down_color, linestyle=":", linewidth=0.7, alpha=0.7)
    ax_rsi.axhline(30, color=up_color, linestyle=":", linewidth=0.7, alpha=0.7)
    ax_rsi.set_ylim(0, 100)
    ax_rsi.set_yticks([30, 50, 70])
    ax_rsi.text(0.01, 0.86, f"RSI (14)  {last_rsi:.1f}", transform=ax_rsi.transAxes, color="#60a5fa", fontsize=7.8, fontweight="bold", va="top", ha="left")

    step_x = max(1, n // 7)
    tick_idx = xs[::step_x]
    fmt = "%m/%d %H:%M" if tf_key in ("15m", "2h") or "1H" in cfg["label"] or "4H" in cfg["label"] else "%d %b"
    ax_rsi.set_xticks(tick_idx)
    ax_rsi.set_xticklabels([df.index[i].strftime(fmt) for i in tick_idx], color=text_color, fontsize=7.5)

    plt.subplots_adjust(left=0.025, right=0.89, top=0.95, bottom=0.06, hspace=0.05)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=bg_color)
    plt.close(fig)
    buf.seek(0)

    status_ar = "إيجابي 🟢" if last_close >= last_e50 else "سلبي 🔴"
    risk = max(last_close - final_stop, 0.01)
    rr_ratio = max(tp2 - last_close, 0.0) / risk
    risk_pct = (risk / last_close) * 100.0

    return buf, {
        "close": last_close, "status_ar": status_ar, "targets": targets,
        "s1": live_stop, "s2": final_stop, "rr_ratio": rr_ratio, "risk_pct": risk_pct,
        "tf_ar": cfg["ar"], "rsi": last_rsi, "breakout": score >= 5,
        "live_tag": live_tag_str or "",
    }


# --- إرسال شارتات AI باللون الأسود (ساعة + 4 ساعات + أسبوعي) بدون أي نص خارج الصورة ---
def send_ai_decision(chat_id, ticker):
    wait_msg = tg_post("sendMessage", {
        "chat_id": chat_id,
        "text": f"⏳ جاري رسم شارتات التحليل لسهم <b>{html.escape(ticker)}</b>...",
        "parse_mode": "HTML",
    })
    wait_id = wait_msg.get("result", {}).get("message_id")

    ai_tfs = [
        {"label": "1H",     "period": "1mo", "interval": "60m", "resample": None, "bars": 85},
        {"label": "4H",     "period": "3mo", "interval": "60m", "resample": "4h", "bars": 85},
        {"label": "Weekly", "period": "2y",  "interval": "1wk", "resample": None, "bars": 85},
    ]

    sent_any = False
    for i, cfg in enumerate(ai_tfs):
        temp_key = f"_ai_{cfg['label']}"
        TF_CONFIG[temp_key] = {
            "label": cfg["label"],
            "ar": cfg["label"],
            "period": cfg["period"],
            "interval": cfg["interval"],
            "resample": cfg["resample"],
            "bars": cfg["bars"],
        }
        buf, _ = generate_analysis_chart(ticker, temp_key)
        TF_CONFIG.pop(temp_key, None)

        if buf:
            sent_any = True
            kb = None
            if i == len(ai_tfs) - 1:
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": "15د", "callback_data": f"cht:{ticker}:15m"},
                            {"text": "ساعتين", "callback_data": f"cht:{ticker}:2h"},
                            {"text": "يومي", "callback_data": f"cht:{ticker}:1d"},
                            {"text": "أسبوعي", "callback_data": f"cht:{ticker}:1wk"},
                        ],
                        [{"text": "🔙 بطاقة السهم", "callback_data": f"stk:{ticker}:ta_topgainers"}],
                    ]
                }
            tg_send_photo(chat_id, buf, caption="", reply_markup=kb)

    if wait_id:
        tg_post("deleteMessage", {"chat_id": chat_id, "message_id": wait_id})

    if not sent_any:
        tg_post("sendMessage", {
            "chat_id": chat_id,
            "text": f"⚠️ تعذر رسم شارتات <b>{html.escape(ticker)}</b> حالياً.",
            "parse_mode": "HTML",
        })


# --- واجهات تلغرام التفاعلية ---
def tg_post(method, payload):
    try:
        resp = requests.post(f"{TG_API}/{method}", json=payload, timeout=15).json()
        if not resp.get("ok"):
            desc = str(resp.get("description", ""))
            if "message is not modified" not in desc:
                print(f"⚠️ TG API Error ({method}): {resp}", flush=True)
        return resp
    except Exception as e:
        print(f"⚠️ TG Connection Error ({method}): {e}", flush=True)
        return {}


def tg_send_photo(chat_id, photo_buf, caption="", reply_markup=None):
    try:
        files = {"photo": ("chart.png", photo_buf, "image/png")}
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption
            data["parse_mode"] = "HTML"
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return requests.post(f"{TG_API}/sendPhoto", data=data, files=files, timeout=25).json()
    except Exception as e:
        print(f"⚠️ TG sendPhoto Error: {e}", flush=True)
        return {}


def main_menu_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "📈 Top Gainers", "callback_data": "sig:ta_topgainers"},
                {"text": "🚀 New High", "callback_data": "sig:ta_newhigh"},
            ],
            [
                {"text": "🔥 Most Active", "callback_data": "sig:ta_mostactive"},
                {"text": "📊 Unusual Volume", "callback_data": "sig:ta_unusualvolume"},
            ],
            [
                {"text": "🔍 بحث عن سهم", "callback_data": "search_hint"},
            ],
        ]
    }


def show_signal_list(chat_id, message_id, sig_code, edit=True):
    titles = {
        "ta_topgainers": "📈 أعلى المرتفعين (Top Gainers)",
        "ta_newhigh": "🚀 قمم جديدة (New High)",
        "ta_mostactive": "🔥 الأكثر نشاطاً (Most Active)",
        "ta_unusualvolume": "📊 حجم غير اعتيادي (Unusual Volume)",
    }
    stocks, source_name = fetch_finviz(sig_code, limit=10)
    sa_time = datetime.now(pytz.timezone("Asia/Riyadh")).strftime("%I:%M %p")

    if not stocks:
        text = f"{titles.get(sig_code, sig_code)}\n\nتعذر جلب الأسهم حالياً، يمكنك البحث عن أي سهم مباشرة بكتابة رمزه (مثل: <code>NVDA</code>)."
        kb = {"inline_keyboard": [[{"text": "🔙 القائمة الرئيسية", "callback_data": "menu"}]]}
    else:
        text = (
            f"<b>{titles.get(sig_code, sig_code)}</b>\n"
            f"📡 المصدر: <code>{source_name}</code> | ⏱️ التحديث: <code>{sa_time}</code>\n\n"
            f"اضغط على أي سهم لعرض التفاصيل والشارت وتحليل AI:"
        )
        buttons, row = [], []
        for s in stocks:
            row.append({"text": f"{s['ticker']} ({s['change']})", "callback_data": f"stk:{s['ticker']}:{sig_code}"})
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append([
            {"text": "🔄 تحديث", "callback_data": f"sig:{sig_code}"},
            {"text": "🔙 القائمة", "callback_data": "menu"},
        ])
        kb = {"inline_keyboard": buttons}

    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_markup": kb}
    if edit and message_id:
        payload["message_id"] = message_id
        tg_post("editMessageText", payload)
    else:
        tg_post("sendMessage", payload)


def show_stock_card(chat_id, message_id, ticker, back_sig="ta_topgainers", edit=True):
    ticker = ticker.upper().strip()
    s = get_stock_info_fallback(ticker)
    news = fetch_news(ticker)
    extra = fetch_short_and_splits(ticker)
    sec_summary, cik = fetch_sec(ticker)
    tv_url = f"https://www.tradingview.com/chart/?symbol={ticker}"
    sec_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40"

    details_lines = [f"🔹 <b>{html.escape(ticker)}</b>"]
    if s:
        src_note = f" ({s['source']})" if s.get("source") else ""
        details_lines.append(f"💵 <code>${s['price']:.2f}</code> · 📈 <code>{html.escape(s['change'])}</code>{src_note}")
        if s.get("volume") and s["volume"] not in {"-", "None", "0"}:
            details_lines.append(f"📊 الحجم: <code>{html.escape(s['volume'])}</code>")
        if s.get("sector") and s["sector"] != "-":
            details_lines.append(f"🏭 {html.escape(s['sector'])} / {html.escape(s['industry'])}")

    text = (
        "\n".join(details_lines) + "\n\n"
        f"📰 <b>آخر خبر:</b>\n{html.escape(news)}\n\n"
        f"{extra['short_line']}\n"
        f"{extra['splits_line']}\n\n"
        f"📄 <b>آخر إفصاحات SEC (قابلة للفتح):</b>\n{sec_summary}\n\n"
        f"📊 <b>اختر فاصل الشارت أو تحليل الذكاء الاصطناعي أدناه:</b>\n"
        f"⚠️ <i>تحليل فني فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🤖 تحليل AI (شارتات فقط)", "callback_data": f"ai:{ticker}"}],
            [
                {"text": "15 دقيقة", "callback_data": f"cht:{ticker}:15m"},
                {"text": "ساعتين", "callback_data": f"cht:{ticker}:2h"},
                {"text": "يومي", "callback_data": f"cht:{ticker}:1d"},
                {"text": "أسبوعي", "callback_data": f"cht:{ticker}:1wk"},
            ],
            [
                {"text": "📈 TradingView", "url": tv_url},
                {"text": "🏛️ صفحة SEC", "url": sec_url},
            ],
            [
                {"text": "🔙 رجوع", "callback_data": f"sig:{back_sig}"},
                {"text": "🏠 الرئيسية", "callback_data": "menu"},
            ],
        ]
    }
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": kb,
    }
    if edit and message_id:
        payload["message_id"] = message_id
        tg_post("editMessageText", payload)
    else:
        tg_post("sendMessage", payload)


def send_chart_reply(chat_id, ticker, tf_key):
    buf, meta = generate_analysis_chart(ticker, tf_key)
    if not buf:
        tg_post("sendMessage", {
            "chat_id": chat_id,
            "text": f"⚠️ تعذر جلب بيانات الشارت للسهم <b>{html.escape(ticker)}</b> على هذا الفاصل حالياً.",
            "parse_mode": "HTML",
        })
        return

    target_lines = [f"🔴 مقاومة {i} (R{i}): <code>${tp:.2f}</code>" for i, tp in enumerate(meta["targets"], start=1)]
    targets_block = "\n".join(target_lines)

    rr = meta.get("rr_ratio", 0.0)
    if rr >= 2.0:
        rr_badge = f"🟢 ممتازة (1:{rr:.1f})"
    elif rr >= 1.2:
        rr_badge = f"🟡 مقبولة (1:{rr:.1f})"
    else:
        rr_badge = f"🔴 غير مجزية (1:{rr:.1f} — يُفضّل الانتظار)"

    bo_txt = "نعم (كونفلونس مكتمل ✅)" if meta.get("breakout") else "لا (انتظار تأكيد)"
    tag_note = f" [{meta['live_tag']}]" if meta.get("live_tag") else ""

    caption = (
        f"📈 <b>{html.escape(ticker)}</b> · الشارت ({meta['tf_ar']}) — Plan Pro v30\n"
        f"الحالة: {meta['status_ar']} | السعر: <code>${meta['close']:.2f}</code>{tag_note}\n"
        f"📐 إشارة الدخول: <b>{bo_txt}</b> | RSI(14): <code>{meta['rsi']:.1f}</code>\n\n"
        f"{targets_block}\n"
        f"🟠 الوقف المتحرك: <code>${meta['s1']:.2f}</code>\n"
        f"🔴 الوقف الأساسي: <code>${meta['s2']:.2f}</code> (<code>-{meta['risk_pct']:.1f}%</code>)\n"
        f"⚖️ العائد/المخاطرة: {rr_badge}\n"
        f"⚠️ <i>تحليل فني آلي فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🤖 تحليل AI (شارتات فقط)", "callback_data": f"ai:{ticker}"}],
            [
                {"text": "15د", "callback_data": f"cht:{ticker}:15m"},
                {"text": "ساعتين", "callback_data": f"cht:{ticker}:2h"},
                {"text": "يومي", "callback_data": f"cht:{ticker}:1d"},
                {"text": "أسبوعي", "callback_data": f"cht:{ticker}:1wk"},
            ],
            [{"text": "📈 TradingView", "url": f"https://www.tradingview.com/chart/?symbol={ticker}"}],
        ]
    }
    tg_send_photo(chat_id, buf, caption, reply_markup=kb)


def run_bot():
    print("🤖 جاري تشغيل بوت رادار الأسهم التفاعلي + Plan Pro v30...", flush=True)
    tg_post("deleteWebhook", {"drop_pending_updates": False})

    if CHAT_ID:
        fh_status = "مفعّل ⚡" if FINNHUB_API_KEY else "غير مضبوط (يستخدم البديل)"
        tg_post("sendMessage", {
            "chat_id": CHAT_ID,
            "text": (
                "🟢 <b>تم تشغيل بوت الرادار التفاعلي + Plan Pro v30 بنجاح!</b>\n"
                f"📡 السعر اللحظي: <code>Yahoo Pre/After + Finnhub ({fh_status})</code>\n"
                "يمكنك اختيار إشارة أو كتابة رمز أي سهم مباشرة."
            ),
            "parse_mode": "HTML",
            "reply_markup": main_menu_keyboard(),
        })

    offset = 0
    while True:
        try:
            res = requests.get(
                f"{TG_API}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35,
            ).json()

            for upd in res.get("result", []):
                offset = upd["update_id"] + 1

                if "message" in upd:
                    msg = upd["message"]
                    chat_id = msg["chat"]["id"]
                    raw_txt = (msg.get("text") or "").strip()
                    txt = raw_txt.lower()
                    print(f"📩 رسالة واردة من {chat_id}: {raw_txt}", flush=True)

                    if txt in {"/start", "/radar", "رادار", "ابدأ"}:
                        tg_post("sendMessage", {
                            "chat_id": chat_id,
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي + Plan Pro v30</b>\n\nاختر إشارة من الأسفل، أو اكتب رمز أي سهم مباشرة (مثل: <code>NVDA</code>):",
                            "parse_mode": "HTML",
                            "reply_markup": main_menu_keyboard(),
                        })
                    elif raw_txt.startswith("/s "):
                        symbol = raw_txt.split(" ", 1)[1].strip().upper()
                        if symbol:
                            show_stock_card(chat_id, None, symbol, edit=False)
                    elif raw_txt.isalpha() and 1 <= len(raw_txt) <= 5:
                        show_stock_card(chat_id, None, raw_txt.upper(), edit=False)

                elif "callback_query" in upd:
                    cq = upd["callback_query"]
                    tg_post("answerCallbackQuery", {"callback_query_id": cq["id"]})
                    data = cq.get("data", "")
                    chat_id = cq["message"]["chat"]["id"]
                    msg_id = cq["message"]["message_id"]
                    print(f"🔘 ضغطة زر من {chat_id}: {data}", flush=True)

                    if data == "menu":
                        tg_post("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي + Plan Pro v30</b>\n\nاختر الإشارة المطلوبة أو اكتب رمز سهم للبحث:",
                            "parse_mode": "HTML",
                            "reply_markup": main_menu_keyboard(),
                        })
                    elif data == "search_hint":
                        tg_post("sendMessage", {
                            "chat_id": chat_id,
                            "text": "🔍 <b>البحث المباشر:</b>\nاكتب رمز أي سهم أمريكي وأرسله هنا مباشرة (مثال: <code>NVDA</code> أو <code>AAPL</code> أو <code>TSLA</code>).",
                            "parse_mode": "HTML",
                        })
                    elif data.startswith("sig:"):
                        sig_code = data.split(":", 1)[1]
                        show_signal_list(chat_id, msg_id, sig_code, edit=True)
                    elif data.startswith("stk:"):
                        _, ticker, back_sig = data.split(":", 2)
                        show_stock_card(chat_id, msg_id, ticker, back_sig, edit=True)
                    elif data.startswith("cht:"):
                        _, ticker, tf_key = data.split(":", 2)
                        send_chart_reply(chat_id, ticker, tf_key)
                    elif data.startswith("ai:"):
                        _, ticker = data.split(":", 1)
                        send_ai_decision(chat_id, ticker)
        except Exception as e:
            print(f"⚠️ خطأ في حلقة البوت: {e}", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    run_bot()

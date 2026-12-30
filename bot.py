import os
import io
import json
import time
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

if not BOT_TOKEN:
    raise ValueError("يرجى ضبط متغير BOT_TOKEN أولاً.")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

FINVIZ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://finviz.com/",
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

session = requests.Session()
retry = Retry(total=2, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retry))

_cik_cache = {}
_news_cache = {}
_sec_cache = {}
_signal_cache = {}
_last_stocks_cache = {}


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


def translate_ar(text):
    if not text or text == "لا يوجد خبر حديث":
        return "لا يوجد خبر حديث"

    if HAS_TRANSLATOR and GoogleTranslator is not None:
        for _ in range(2):
            try:
                t = GoogleTranslator(source="auto", target="ar").translate(text)
                if t and isinstance(t, str) and t.strip() and t.strip() != text.strip():
                    return t.strip()
            except Exception:
                time.sleep(0.3)

    try:
        url = "https://translate.googleapis.com/translate_a/single"
        params = {"client": "gtx", "sl": "auto", "tl": "ar", "dt": "t", "q": text}
        r = requests.get(url, params=params, timeout=10)
        if r.status_code == 200:
            data = r.json()
            translated = "".join(part[0] for part in data[0] if part and part[0])
            if translated.strip():
                return translated.strip()
    except Exception:
        pass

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
    """بديل أساسي سريع من TradingView Scanner API يدعم الإشارات الأربع بشكل مستقل"""
    url = "https://scanner.tradingview.com/america/scan"

    filters = [
        {"left": "type", "operation": "equal", "right": "stock"},
        {"left": "subtype", "operation": "equal", "right": "common"},
        {"left": "close", "operation": "greater", "right": 0.5},
        {"left": "volume", "operation": "greater", "right": 100000},
    ]

    if signal == "ta_mostactive":
        sort_by = "volume"
    elif signal == "ta_unusualvolume":
        sort_by = "relative_volume_10d_calc"
        filters.append({"left": "relative_volume_10d_calc", "operation": "greater", "right": 1.2})
    elif signal == "ta_newhigh":
        sort_by = "change"
        filters.append({"left": "high", "operation": "egreater", "right": "price_52_week_high"})
    else:  # ta_topgainers
        sort_by = "change"

    payload = {
        "filter": filters,
        "options": {"lang": "en"},
        "markets": ["america"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": [
            "name",
            "close",
            "change",
            "volume",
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
                if len(d) < 4:
                    continue
                t = str(d[0]).upper().strip()
                price = d[1]
                chg = d[2]
                vol = d[3]
                sector_val = str(d[4] or "-") if len(d) > 4 else "-"
                industry_val = str(d[5] or "-") if len(d) > 5 else "-"

                if not t or price is None or chg is None:
                    continue

                sec_check = (sector_val + " " + industry_val).lower()
                if any(k in sec_check for k in ["bank", "insurance", "restaurant", "beverage"]):
                    continue

                item = {
                    "ticker": t,
                    "price": round(float(price), 2),
                    "change": f"{float(chg):+.2f}%",
                    "volume": f"{int(vol):,}" if vol else "-",
                    "sector": sector_val,
                    "industry": industry_val,
                }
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
    now = time.time()
    cached = _signal_cache.get(signal)
    if cached and (now - cached[0]) < 60:
        return cached[1], cached[2]

    url = f"https://finviz.com/screener.ashx?v=111&s={signal}"
    html_text = None
    source_name = "Finviz"

    try:
        client = _scraper if _scraper else requests
        res = client.get(url, headers=FINVIZ_HEADERS, timeout=15)
        if res.status_code == 200:
            html_text = res.text
        else:
            print(f"⚠️ Finviz status {res.status_code} for {signal}", flush=True)
    except Exception as e:
        print(f"⚠️ Finviz Error ({signal}): {e}", flush=True)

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
            sector = (str(row.get("sector", "")) + " " + str(row.get("industry", ""))).lower()
            if any(k in sector for k in ["bank", "insurance", "restaurant", "beverage"]):
                continue
            item = {
                "ticker": t,
                "price": price,
                "change": str(row.get("change", "0%")),
                "volume": str(row.get("volume", "-")),
                "sector": str(row.get("sector", "-")),
                "industry": str(row.get("industry", "-")),
            }
            _last_stocks_cache[t] = item
            stocks.append(item)
            if len(stocks) >= limit:
                break

    # البديل الأول: TradingView (قوائم مستقلة ودقيقة)
    if not stocks:
        stocks = fetch_tradingview_fallback(signal, limit=limit)
        source_name = "TradingView (بديل)"

    # البديل الأخير: Yahoo Finance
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
        _news_cache[ticker] = (now, fh_news)
        return fh_news

    news = "لا يوجد خبر حديث"
    try:
        client = _scraper if _scraper else requests
        res = client.get(f"https://finviz.com/quote.ashx?t={ticker}", headers=FINVIZ_HEADERS, timeout=10)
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


# --- حساب RSI بطريقة Wilder المطابقة لـ TradingView ---
def compute_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


# --- توليد الشارت باللون الأسود الفحمي مطابق للصورة المرجعية ---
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

    df["RSI"] = compute_rsi(df["Close"], 14)
    df = df.tail(cfg["bars"]).copy()
    if len(df) < 15:
        return None, None

    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    volumes = df["Volume"].values
    rsi_vals = df["RSI"].values
    n = len(df)
    xs = list(range(n))

    last_close = float(closes[-1])
    last_open = float(opens[-1])
    last_high = float(highs[-1])
    last_low = float(lows[-1])
    prev_close = float(closes[-2]) if n >= 2 else last_close
    chg_val = last_close - prev_close
    chg_pct = (chg_val / prev_close * 100.0) if prev_close else 0.0
    last_rsi = float(rsi_vals[-1])

    price_max = float(highs.max())
    price_min = float(lows.min())
    price_range = max(price_max - price_min, 1e-6)

    raw_supply, raw_demand = [], []
    win = 3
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

    min_gap = price_range * 0.075
    resistances = merge_levels([lv for lv in raw_supply if lv > last_close * 1.005], min_gap, desc=False)[:2]
    supports = merge_levels([lv for lv in raw_demand if lv < last_close * 0.995], min_gap, desc=True)[:3]

    if not resistances:
        step = max(price_range * 0.12, last_close * 0.02)
        resistances = [round(last_close + step, 2), round(last_close + step * 2, 2)]
    elif len(resistances) == 1:
        step = max(price_range * 0.12, last_close * 0.02)
        resistances.append(round(resistances[0] + step, 2))
    if not supports:
        supports = [round(price_min, 2)]

    # خط الاتجاه الهابط الأبيض
    trendline = None
    breakout_pt = None
    idx1 = int(np.argmax(highs))
    p1_val = float(highs[idx1])
    search_end = int(n * 0.88)
    if idx1 + 4 < search_end:
        slopes = [(float(highs[j]) - p1_val) / (j - idx1) for j in range(idx1 + 3, search_end)]
        neg_indices = [k for k, s in enumerate(slopes) if s < 0]
        if neg_indices:
            best_k = max(neg_indices, key=lambda k: slopes[k])
            slope = slopes[best_k]
            end_idx = n - 1
            end_val = p1_val + slope * (end_idx - idx1)
            trendline = (idx1, p1_val, end_idx, end_val)
            for j in range(idx1 + 3, n):
                line_y = p1_val + slope * (j - idx1)
                if closes[j] > line_y and closes[j - 1] <= (p1_val + slope * (j - 1 - idx1)):
                    breakout_pt = (j, float(line_y))
                    break

    # ألوان التصميم الأسود الفحمي المطابق للصورة
    bg_color = "#0b0f19"
    grid_color = "#1c2230"
    text_color = "#d1d5db"
    up_color = "#22c55e"
    down_color = "#ef4444"

    fig, (ax,

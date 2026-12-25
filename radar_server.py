import os
import json
import time
import random
import html
import threading
from html.parser import HTMLParser
from datetime import datetime
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, jsonify, send_from_directory
from flask_cors import CORS

try:
    from deep_translator import GoogleTranslator
    HAS_TRANSLATOR = True
except ImportError:
    GoogleTranslator = None
    HAS_TRANSLATOR = False

app = Flask(__name__, static_folder=".")
CORS(app)

RADAR_SESSION_ENV = (os.getenv("RADAR_SESSION") or "").strip().upper()
INTERVAL_SECONDS = int(os.getenv("RADAR_INTERVAL_SECONDS", "180"))

FINVIZ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://finviz.com/",
}

SEC_HEADERS = {
    "User-Agent": os.getenv("SEC_USER_AGENT", "StockRadarBot/1.1 (contact@stockradar.com)")
}

SESSION_CONFIG = {
    "PRE_MARKET": {"key": "Pre-Market", "title": "ما قبل السوق", "min_volume": 1000},
    "REGULAR": {"key": "Main Session", "title": "الجلسة الرئيسية", "min_volume": 10000},
    "AFTER_HOURS": {"key": "Post-Market", "title": "بعد الإغلاق", "min_volume": 10000},
}

def create_finviz_session():
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1.5, status_forcelist=[403, 429, 500, 502, 503, 504], allowed_methods=["GET"], raise_on_status=False)
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(FINVIZ_HEADERS)
    return session

finviz_session = create_finviz_session()
sec_session = requests.Session()
sec_session.headers.update(SEC_HEADERS)

_cik_cache = None
_cik_cache_time = 0.0
_news_cache = {}
_sec_cache = {}

# ذاكرة مؤقتة للبيانات الحية التي تقرأها صفحة الويب
latest_data = {
    "status": "loading",
    "session": "Main Session",
    "session_title": "جاري التحميل...",
    "updated_at": "",
    "stocks": []
}

def to_float(value):
    if value is None:
        return None
    s = str(value).replace(",", "").replace("%", "").replace("x", "").strip()
    if not s or s in {"-", "nan", "None"}:
        return None
    multiplier = 1.0
    suffix = s[-1].upper()
    if suffix == "K":
        multiplier = 1_000.0; s = s[:-1]
    elif suffix == "M":
        multiplier = 1_000_000.0; s = s[:-1]
    elif suffix == "B":
        multiplier = 1_000_000_000.0; s = s[:-1]
    try:
        return float(s) * multiplier
    except (TypeError, ValueError):
        return None

def get_rel_vol_status(rvol_value):
    val = to_float(rvol_value)
    if val is None: return "غير محدد"
    if val > 3.0: return "استثنائي"
    if val >= 1.5: return "أعلى"
    if val >= 0.8: return "عادي"
    return "ضعيف"

def translate_to_arabic(text):
    if not text or text == "لايوجد": return "لا يوجد خبر حديث"
    if not HAS_TRANSLATOR or GoogleTranslator is None: return text
    try:
        t = GoogleTranslator(source="auto", target="ar").translate(text)
        return t.strip() if t else text
    except Exception:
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
        if tag != "div": return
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
        if tag != "div" or self.cell_id is None: return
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
            h = "".join(self.current_headline).strip()
            if h and h not in self.headlines:
                self.headlines.append(h)

    def handle_data(self, data):
        if self.in_a:
            self.current_headline.append(data)

def fetch_finviz_signal(signal, limit=15):
    url = f"https://finviz.com/screener.ashx?v=111&s={signal}"
    time.sleep(random.uniform(0.8, 1.5))
    res = finviz_session.get(url, timeout=20)
    res.raise_for_status()
    parser = FinvizRowsParser()
    parser.feed(res.text)
    rows, seen = [], set()
    for row in parser.rows:
        key = row.get("row_key")
        if not key or key in seen: continue
        seen.add(key)
        rows.append(row)
    return rows[:limit]

def fetch_stock_news(ticker):
    now = time.time()
    if ticker in _news_cache and (now - _news_cache[ticker][0]) < 900:
        return _news_cache[ticker][1]
    result = "لا يوجد خبر حديث"
    try:
        res = finviz_session.get(f"https://finviz.com/quote.ashx?t={ticker}", timeout=10)
        if res.status_code == 200:
            p = FinvizNewsParser()
            p.feed(res.text)
            if p.headlines:
                hl = p.headlines[0][:90] + ("..." if len(p.headlines[0]) > 90 else "")
                result = translate_to_arabic(hl)
    except Exception:
        pass
    _news_cache[ticker] = (now, result)
    return result

def get_sec_cik_map():
    global _cik_cache, _cik_cache_time
    if _cik_cache and (time.time() - _cik_cache_time) < 86400:
        return _cik_cache
    try:
        res = sec_session.get("https://www.sec.gov/files/company_tickers.json", timeout=8)
        if res.status_code == 200:
            _cik_cache = {str(v.get("ticker", "")).upper(): str(v.get("cik_str", "")) for v in res.json().values()}
            _cik_cache_time = time.time()
    except Exception:
        pass
    return _cik_cache or {}

SEC_FORM_NAMES = {
    "8-K": "إفصاح جوهري", "10-K": "التقرير السنوي", "10-Q": "التقرير الفصلي",
    "4": "تغيّر ملكية لمطلع", "S-1": "طرح أوراق مالية", "S-3": "طرح أوراق مالية",
    "6-K": "تقرير مصدر أجنبي", "20-F": "تقرير سنوي أجنبي"
}

def fetch_sec_filings(symbol):
    now = time.time()
    if symbol in _sec_cache and (now - _sec_cache[symbol][0]) < 1800:
        return _sec_cache[symbol][1]
    filings = []
    cik = get_sec_cik_map().get(symbol)
    if cik:
        try:
            sub = sec_session.get(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json", timeout=8)
            if sub.status_code == 200:
                recent = sub.json().get("filings", {}).get("recent", {})
                forms = recent.get("form", [])
                dates = recent.get("filingDate", [])
                accs = recent.get("accessionNumber", [])
                docs = recent.get("primaryDocument", [])
                for i in range(min(3, len(forms))):
                    f = forms[i]
                    acc_clean = accs[i].replace("-", "")
                    url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_clean}/{docs[i]}" if docs[i] else f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}"
                    filings.append({"form": f, "date": dates[i], "desc": SEC_FORM_NAMES.get(f, "إفصاح رسمي"), "url": url})
        except Exception:
            pass
    _sec_cache[symbol] = (now, (filings, cik))
    return filings, cik

def is_excluded_sector(stock):
    s = (str(stock.get("sector", "")) + " " + str(stock.get("industry", ""))).lower()
    return any(kw in s for kw in ["bank", "insurance", "restaurant", "beverage"])

def detect_session():
    if RADAR_SESSION_ENV in SESSION_CONFIG:
        c = SESSION_CONFIG[RADAR_SESSION_ENV]
        return c["key"], c["title"]
    now_ny = datetime.now(pytz.timezone("America/New_York")).time()
    if datetime.strptime("03:55", "%H:%M").time() <= now_ny < datetime.strptime("09:30", "%H:%M").time():
        return "Pre-Market", "ما قبل السوق"
    if datetime.strptime("09:30", "%H:%M").time() <= now_ny < datetime.strptime("16:00", "%H:%M").time():
        return "Main Session", "الجلسة الرئيسية"
    return "Post-Market", "بعد الإغلاق"

def scan_market():
    global latest_data
    signals = [
        ("ta_topgainers", "Top Gainers"),
        ("ta_newhigh", "New High"),
        ("ta_mostactive", "Most Active"),
        ("ta_unusualvolume", "Unusual Volume"),
    ]
    sess_key, sess_title = detect_session()
    combined = {}

    for sig_code, sig_label in signals:
        try:
            rows = fetch_finviz_signal(sig_code, limit=12)
            for row in rows:
                t = str(row.get("row_key", "")).strip().upper()
                if not t or t in combined or is_excluded_sector(row):
                    continue
                price = to_float(row.get("price"))
                vol = to_float(row.get("volume"))
                if not price or price <= 0 or not vol or vol < 1000:
                    continue
                chg = to_float(row.get("change")) or 0.0
                rvol = str(row.get("revol") or row.get("rel_volume") or "-")
                combined[t] = {
                    "ticker": t,
                    "price": round(price, 2),
                    "change": round(chg, 2),
                    "change_str": str(row.get("change", "0%")),
                    "volume": str(row.get("volume", "-")),
                    "rvol": rvol,
                    "rvol_status": get_rel_vol_status(rvol),
                    "sector": str(row.get("sector", "-")),
                    "industry": str(row.get("industry", "-")),
                    "signal": sig_label,
                    "status": "إيجابي" if chg > 0 else "سلبي",
                }
        except Exception as e:
            print(f"⚠️ خطأ في جلب {sig_code}: {e}")

    stocks_list = sorted(combined.values(), key=lambda x: x["change"], reverse=True)[:25]
    sa_time = datetime.now(pytz.timezone("Asia/Riyadh")).strftime("%I:%M:%S %p")

    latest_data = {
        "status": "ok",
        "session": sess_key,
        "session_title": sess_title,
        "updated_at": sa_time,
        "stocks": stocks_list,
    }
    print(f"✅ تم تحديث {len(stocks_list)} سهم حي الساعة {sa_time}")

def background_loop():
    while True:
        scan_market()
        time.sleep(INTERVAL_SECONDS)

@app.route("/api/radar")
def api_radar():
    return jsonify(latest_data)

@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    scan_market()
    return jsonify(latest_data)

@app.route("/api/details/<ticker>")
def api_details(ticker):
    t = ticker.upper().strip()
    news = fetch_stock_news(t)
    filings, cik = fetch_sec_filings(t)
    return jsonify({
        "ticker": t,
        "news": news,
        "filings": filings,
        "sec_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik or t}&count=40"
    })

@app.route("/")
def serve_index():
    return send_from_directory(".", "index.html")

if __name__ == "__main__":
    print("🚀 تشغيل خادم رادار الأسهم الذهبي على http://127.0.0.1:5000")
    threading.Thread(target=background_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, debug=False)

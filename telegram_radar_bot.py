import os
import io
import jsonimport os
import io
import json
import time
import html
from html.parser import HTMLParser
from datetime import datetime
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yfinance as yf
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

session = requests.Session()
retry = Retry(total=2, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retry))

_cik_cache = {}
_news_cache = {}
_sec_cache = {}
_signal_cache = {}
_last_stocks_cache = {}
_gemini_cached_model = None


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


# --- جلب الأسهم المتحركة (Finviz أولاً عبر cloudscraper + بديل Yahoo) ---
def fetch_yahoo_fallback(signal, limit=12):
    yf_map = {
        "ta_topgainers": "day_gainers",
        "ta_newhigh": "day_gainers",
        "ta_mostactive": "most_actives",
        "ta_unusualvolume": "most_actives",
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
    if cached and (now - cached[0]) < 180:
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

    if not stocks:
        stocks = fetch_yahoo_fallback(signal, limit=limit)
        source_name = "Yahoo (بديل مؤقت)"

    if stocks:
        _signal_cache[signal] = (now, stocks, source_name)
    elif cached:
        return cached[1], cached[2]
    return stocks, source_name


def get_stock_info_fallback(ticker):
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


# --- استخراج هندسة القمم والقيعان للنماذج الفنية ---
def extract_chart_geometry(df):
    """استخراج القمم والقيعان المؤكدة وميول خطوط الاتجاه لمساعدة Gemini على كشف النماذج بدقة"""
    sub = df.tail(60).copy()
    highs = sub["High"].values
    lows = sub["Low"].values
    dates = [idx.strftime("%Y-%m-%d") for idx in sub.index]
    n = len(sub)
    win = 3

    swing_highs = []
    swing_lows = []
    for i in range(win, n - win):
        if highs[i] == max(highs[i - win:i + win + 1]):
            swing_highs.append((dates[i], round(float(highs[i]), 2), i))
        if lows[i] == min(lows[i - win:i + win + 1]):
            swing_lows.append((dates[i], round(float(lows[i]), 2), i))

    # تحليل ميل آخر قمتين وآخر قاعين
    def describe_slope(pts, kind):
        if len(pts) < 2:
            return f"غير كافية ({kind})"
        p1, p2 = pts[-2], pts[-1]
        diff_pct = ((p2[1] - p1[1]) / max(p1[1], 1e-6)) * 100.0
        if abs(diff_pct) <= 1.8:
            trend = "أفقية / متساوية"
        elif diff_pct > 1.8:
            trend = f"صاعدة (+{diff_pct:.1f}%)"
        else:
            trend = f"هابطة ({diff_pct:.1f}%)"
        return f"{trend} [{p1[0]}: {p1[1]} -> {p2[0]}: {p2[1]}]"

    sh_summary = ", ".join(f"{d}:{v}" for d, v, _ in swing_highs[-5:]) or "لا يوجد"
    sl_summary = ", ".join(f"{d}:{v}" for d, v, _ in swing_lows[-5:]) or "لا يوجد"
    high_slope = describe_slope(swing_highs, "قمم")
    low_slope = describe_slope(swing_lows, "قيعان")

    return (
        f"- آخر القمم المؤكدة (Swing Highs): {sh_summary}\n"
        f"- آخر القيعان المؤكدة (Swing Lows): {sl_summary}\n"
        f"- سلوك خط المقاومة العلوي (آخر قمتين): {high_slope}\n"
        f"- سلوك خط الدعم السفلي (آخر قاعين): {low_slope}"
    )


# --- محرك التقييم الرقمي للـ 5 عوامل (0-100) + تحليل Gemini ---
def compute_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return 100 - (100 / (1 + rs))


def compute_5factor_score(ticker):
    tk = yf.Ticker(ticker)
    df_d = tk.history(period="6mo", interval="1d")
    if df_d is None or len(df_d) < 30:
        return None

    df_d["EMA20"] = df_d["Close"].ewm(span=20, adjust=False).mean()
    df_d["EMA50"] = df_d["Close"].ewm(span=50, adjust=False).mean()
    df_d["RSI"] = compute_rsi(df_d["Close"], 14)

    last = df_d.iloc[-1]
    close = float(last["Close"])
    ema20 = float(last["EMA20"])
    ema50 = float(last["EMA50"])
    rsi = float(last["RSI"]) if str(last["RSI"]) != "nan" else 50.0
    vol = float(last["Volume"])
    avg_vol = float(df_d["Volume"].tail(20).mean()) or 1.0
    vol_ratio = vol / avg_vol

    buy_trend = (15 if close > ema20 else 0) + (10 if ema20 > ema50 else 0)
    sell_trend = (15 if close < ema20 else 0) + (10 if ema20 < ema50 else 0)

    if 52 <= rsi <= 72:
        buy_mom, sell_mom = 20, 0
    elif rsi > 72:
        buy_mom, sell_mom = 10, 10
    elif 28 <= rsi <= 48:
        buy_mom, sell_mom = 0, 20
    else:
        buy_mom, sell_mom = 10, 10

    hi20 = float(df_d["High"].tail(20).max())
    lo20 = float(df_d["Low"].tail(20).min())
    rng = max(hi20 - lo20, 1e-6)
    pos = (close - lo20) / rng
    buy_str = int(round(pos * 20))
    sell_str = 20 - buy_str

    is_green = close >= float(last["Open"])
    vol_pts = min(15, int(vol_ratio * 10))
    buy_vol = vol_pts if is_green else 0
    sell_vol = vol_pts if not is_green else 0

    buy_ltf, sell_ltf = 10, 10
    try:
        df_15 = tk.history(period="5d", interval="15m")
        if df_15 is not None and len(df_15) >= 20:
            ema15 = float(df_15["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
            c15 = float(df_15["Close"].iloc[-1])
            if c15 >= ema15:
                buy_ltf, sell_ltf = 20, 0
            else:
                buy_ltf, sell_ltf = 0, 20
    except Exception:
        pass

    buy_score = buy_trend + buy_mom + buy_str + buy_vol + buy_ltf
    sell_score = sell_trend + sell_mom + sell_str + sell_vol + sell_ltf

    tail30 = df_d.tail(30)
    candles_text = []
    for idx, row in tail30.iterrows():
        d_str = idx.strftime("%Y-%m-%d")
        candles_text.append(
            f"{d_str}: O={row['Open']:.2f} H={row['High']:.2f} L={row['Low']:.2f} C={row['Close']:.2f} V={int(row['Volume'])}"
        )

    geometry_text = extract_chart_geometry(df_d)

    # تقييم مصداقية الحجم آلياً
    if vol_ratio >= 1.5:
        vol_badge = f"مرتفع ومؤكد ({vol_ratio:.2f}x) ✅"
    elif vol_ratio >= 1.0:
        vol_badge = f"متوسط / مقبول ({vol_ratio:.2f}x)"
    else:
        vol_badge = f"ضعيف / حذر من اختراق كاذب ({vol_ratio:.2f}x) ⚠️"

    return {
        "ticker": ticker,
        "close": close,
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi,
        "vol_ratio": vol_ratio,
        "vol_badge": vol_badge,
        "support": lo20,
        "resistance": hi20,
        "buy_score": buy_score,
        "sell_score": sell_score,
        "geometry": geometry_text,
        "candles_30": "\n".join(candles_text),
    }


def get_available_gemini_models():
    """جلب قائمة الموديلات المتاحة فعلياً لمفتاح الـ API وتدعم generateContent"""
    global _gemini_cached_model
    if _gemini_cached_model:
        return [_gemini_cached_model]

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    try:
        r = requests.get(url, timeout=10)
        if r.status_code == 200:
            models = r.json().get("models", [])
            valid = []
            for m in models:
                methods = m.get("supportedGenerationMethods", [])
                name = m.get("name", "").replace("models/", "")
                if "generateContent" in methods and name:
                    valid.append(name)
            valid.sort(key=lambda x: (0 if "flash" in x else 1, 0 if "2." in x else 1, x))
            if valid:
                print(f"✅ Available Gemini models: {valid[:5]}", flush=True)
                return valid
    except Exception as e:
        print(f"⚠️ Failed to list Gemini models: {e}", flush=True)

    return [GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]


def ask_gemini_analysis(data):
    global _gemini_cached_model
    if not GEMINI_API_KEY:
        return (
            "⚠️ لم يتم ضبط <code>GEMINI_API_KEY</code> في Secrets بعد.\n"
            f"• <b>القرار المبدئي:</b> {'شراء' if data['buy_score'] >= 70 else ('بيع' if data['sell_score'] >= 70 else 'انتظار')}"
        )

    prompt = f"""أنت محلل فني كمي محترف للسوق الأمريكي. حلل السهم {data['ticker']} بناءً على البيانات الرقمية والهندسية التالية فقط (بدون أي توصية مالية مضمونة):

البيانات الرقمية:
- السعر الحالي: {data['close']:.2f}
- EMA20: {data['ema20']:.2f} | EMA50: {data['ema50']:.2f}
- RSI14: {data['rsi']:.1f}
- نسبة الحجم إلى المتوسط: {data['vol_ratio']:.2f}x ({data['vol_badge']})
- الدعم (20 يوم): {data['support']:.2f} | المقاومة (20 يوم): {data['resistance']:.2f}
- تقييم الشراء (0-100): {data['buy_score']} | تقييم البيع (0-100): {data['sell_score']}

هندسة القمم والقيعان المؤكدة (آخر 60 شمعة يومية):
{data['geometry']}

آخر 30 شمعة يومية:
{data['candles_30']}

مهمتك استخراج النموذج الفني إن وُجد بدقة وبدون تخمين، بالاعتماد على القوائم التالية:
- النماذج الانعكاسية: الرأس والكتفين، الرأس والكتفين المقلوب، القمة المزدوجة، القمة الثلاثية، القاع المزدوج، القاع الثلاثي، الوتد الصاعد، الوتد الهابط.
- النماذج الاستمرارية: العلم الصاعد/الهابط، الراية، المستطيل، المثلث الصاعد، المثلث الهابط.
- النماذج المحايدة: المثلث المتماثل.
(إذا لم يتطابق السعر بوضوح مع أي نموذج، اكتب بصراحة: "لا يوجد نموذج واضح حالياً").

طبّق القواعد الثلاث:
1. لا يُعتمد النموذج إلا بإغلاق خارج حدوده (خط العنق أو الضلع). إذا كان داخل النموذج فاكتب "قيد التكوين" والقرار "انتظار".
2. اربط مصداقية الاختراق/الكسر بنسبة الحجم ({data['vol_ratio']:.2f}x).
3. وضّح إن كان السعر في مرحلة "إعادة اختبار" للخط المخترق أم لا.

أجب باللغة العربية وباختصار شديد ومنظم بالشكل التالي فقط:
النموذج الفني: (الاسم — التصنيف: انعكاسي/استمراري/محايد) أو (لا يوجد نموذج واضح حالياً)
حالة النموذج: (قيد التكوين / اختراق مؤكد بإغلاق / كسر مؤكد بإغلاق / فاشل) مع ذكر مستوى الاختراق أو خط العنق
إعادة الاختبار: (نعم - قيد إعادة الاختبار / لا - لم يعد الاختبار / غير منطبق)
القرار: (شراء / بيع / انتظار)
نقطة الدخول: ...
وقف الخسارة: ...
الأهداف: ...
لماذا قد تفشل هذه الصفقة: (اذكر سببين واضحين من الأرقام)"""

    models_to_try = get_available_gemini_models()
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    last_err = ""

    for model_name in models_to_try[:5]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
        try:
            r = requests.post(url, json=payload, timeout=25)
            if r.status_code == 200:
                _gemini_cached_model = model_name
                res_json = r.json()
                text = res_json["candidates"][0]["content"]["parts"][0]["text"].strip()
                return html.escape(text)
            else:
                last_err = f"{model_name}: {r.status_code}"
                print(f"⚠️ Gemini Error ({last_err}): {r.text[:200]}", flush=True)
        except Exception as e:
            last_err = str(e)
            print(f"⚠️ Gemini Exception ({model_name}): {e}", flush=True)

    return f"⚠️ تعذر الاتصال بـ Gemini ({last_err})."


def send_ai_decision(chat_id, ticker):
    tg_post("sendMessage", {
        "chat_id": chat_id,
        "text": f"⏳ جاري تحليل <b>{html.escape(ticker)}</b> رقمياً (5 عوامل + كشف النماذج الفنية) واستشارة الذكاء الاصطناعي...",
        "parse_mode": "HTML",
    })
    data = compute_5factor_score(ticker)
    if not data:
        tg_post("sendMessage", {
            "chat_id": chat_id,
            "text": f"⚠️ لا توجد بيانات كافية لتحليل <b>{html.escape(ticker)}</b>.",
            "parse_mode": "HTML",
        })
        return

    ai_text = ask_gemini_analysis(data)
    buy_s = data["buy_score"]
    sell_s = data["sell_score"]
    badge = "🟢 إشارة قوية" if buy_s >= 70 else ("🔴 سلبية قوية" if sell_s >= 70 else "🟡 حياد / انتظار")

    msg = (
        f"🤖 <b>التحليل الكمي + النماذج الفنية لسهم {html.escape(ticker)}</b>\n"
        f"الحالة: <b>{badge}</b>\n\n"
        f"📊 <b>التقييم من 100 (5 عوامل):</b>\n"
        f"• الشراء: <code>{buy_s}/100</code> | البيع: <code>{sell_s}/100</code>\n"
        f"• السعر: <code>${data['close']:.2f}</code> | RSI: <code>{data['rsi']:.1f}</code>\n"
        f"• مصداقية الحجم: <b>{html.escape(data['vol_badge'])}</b>\n\n"
        f"{ai_text}\n\n"
        f"⚠️ <i>تحليل آلي رقمي فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 الشارت اليومي", "callback_data": f"cht:{ticker}:1d"},
                {"text": "15 دقيقة", "callback_data": f"cht:{ticker}:15m"},
            ],
            [{"text": "🔙 بطاقة السهم", "callback_data": f"stk:{ticker}:ta_topgainers"}],
        ]
    }
    tg_post("sendMessage", {"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "reply_markup": kb})


# --- توليد الشارت الأبيض النظيف (مناطق العرض والطلب + أهداف مرنة + وقف خسارة منطقي + R/R) ---
TF_CONFIG = {
    "15m": {"label": "15m", "ar": "15 دقيقة", "period": "5d", "interval": "15m", "resample": None, "bars": 70},
    "2h":  {"label": "2H",  "ar": "ساعتين",   "period": "30d", "interval": "60m", "resample": "2h", "bars": 70},
    "1d":  {"label": "Daily", "ar": "يومي",   "period": "6mo", "interval": "1d", "resample": None, "bars": 75},
    "1wk": {"label": "Weekly", "ar": "أسبوعي", "period": "2y",  "interval": "1wk", "resample": None, "bars": 75},
}


def generate_analysis_chart(ticker, tf_key="1d"):
    cfg = TF_CONFIG.get(tf_key, TF_CONFIG["1d"])
    df = yf.Ticker(ticker).history(period=cfg["period"], interval=cfg["interval"])
    if df is None or df.empty:
        return None, None

    if cfg["resample"]:
        df = df.resample(cfg["resample"]).agg({
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum",
        }).dropna()

    df = df.tail(cfg["bars"]).copy()
    if len(df) < 15:
        return None, None

    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    n = len(df)
    xs = list(range(n))

    last_close = float(closes[-1])
    price_max = float(highs.max())
    price_min = float(lows.min())
    price_range = max(price_max - price_min, 1e-6)
    zone_half = price_range * 0.012

    raw_supply = []
    raw_demand = []
    win = 3
    for i in range(win, n - win):
        if highs[i] == max(highs[i - win:i + win + 1]):
            raw_supply.append(float(highs[i]))
        if lows[i] == min(lows[i - win:i + win + 1]):
            raw_demand.append(float(lows[i]))

    def merge_levels(levels, min_gap):
        levels = sorted(levels, reverse=True)
        merged = []
        for lv in levels:
            if not merged or abs(merged[-1] - lv) >= min_gap:
                merged.append(lv)
        return merged

    min_gap = price_range * 0.045
    supply_zones = merge_levels([lv for lv in raw_supply if lv >= last_close * 0.99], min_gap)[:6]
    demand_zones = merge_levels([lv for lv in raw_demand if lv <= last_close * 1.01], min_gap)[:4]

    if not supply_zones:
        supply_zones = [price_max, (price_max + last_close) / 2.0]
    if not demand_zones:
        demand_zones = [price_min]

    # الأهداف المرنة فوق السعر الحالي
    targets = sorted([lv for lv in supply_zones if lv > last_close * 1.002])
    is_extension = False
    if not targets:
        step = max(price_range * 0.25, last_close * 0.015)
        targets = [round(last_close + step, 2)]
        is_extension = True

    # وقف الخسارة المنطقي أسفل أقرب منطقة طلب واضحة
    near_demands = [lv for lv in demand_zones if lv < last_close * 0.97]
    base_demand = max(near_demands) if near_demands else max(demand_zones)
    sl1 = base_demand - price_range * 0.015
    sl2 = base_demand - price_range * 0.032
    sl3 = base_demand - price_range * 0.050

    # حساب نسبة العائد للمخاطرة (Risk / Reward)
    risk = max(last_close - sl1, 0.01)
    reward_max = max(targets[-1] - last_close, 0.0)
    rr_ratio = reward_max / risk
    risk_pct = (risk / last_close) * 100.0

    # إعداد الرسم بالخلفية البيضاء النظيفة
    fig, ax = plt.subplots(figsize=(10.5, 5.6), dpi=150)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#ffffff")

    for idx, lv in enumerate(supply_zones):
        lbl = "Supply" if idx == 0 else None
        ax.axhspan(lv - zone_half, lv + zone_half, color="#f28b82", alpha=0.35, lw=0, zorder=0, label=lbl)
        ax.text(n + 0.6, lv, f"{lv:.2f}", va="center", ha="left", fontsize=7.5, color="#991b1b", fontweight="bold")

    for idx, lv in enumerate(demand_zones):
        lbl = "Demand" if idx == 0 else None
        ax.axhspan(lv - zone_half, lv + zone_half, color="#86efac", alpha=0.38, lw=0, zorder=0, label=lbl)
        ax.text(n + 0.6, lv, f"{lv:.2f}", va="center", ha="left", fontsize=7.5, color="#166534", fontweight="bold")

    ax.axhline(sl1, color="#f59e0b", linestyle="--", linewidth=0.9, zorder=1, label="Stop Loss")
    ax.axhline(sl2, color="#d97706", linestyle="--", linewidth=0.9, zorder=1)
    ax.axhline(sl3, color="#b45309", linestyle="--", linewidth=0.9, zorder=1)
    ax.text(n + 0.6, sl1, f"{sl1:.2f} (SL1)", va="center", ha="left", fontsize=7, color="#d97706", fontweight="bold")
    ax.text(n + 0.6, sl2, f"{sl2:.2f} (SL2)", va="center", ha="left", fontsize=7, color="#b45309", fontweight="bold")
    ax.text(n + 0.6, sl3, f"{sl3:.2f} (SL3)", va="center", ha="left", fontsize=7, color="#92400e", fontweight="bold")

    for i in xs:
        c_color = "#22c55e" if closes[i] >= opens[i] else "#ef4444"
        ax.plot([i, i], [lows[i], highs[i]], color=c_color, linewidth=1.0, zorder=2)
        body_low = min(opens[i], closes[i])
        body_h = max(abs(closes[i] - opens[i]), price_range * 0.004)
        rect = Rectangle((i - 0.3, body_low), 0.6, body_h, facecolor=c_color, edgecolor=c_color, zorder=3)
        ax.add_patch(rect)

    y_low = min(price_min, sl3) - price_range * 0.03
    y_high = max(price_max, targets[-1]) + price_range * 0.04
    ax.set_xlim(-1, n + 10)
    ax.set_ylim(y_low, y_high)

    ax.set_title(f"{ticker} - {cfg['label']} ({cfg['period'].upper()})", color="#111827", fontsize=12, fontweight="bold", pad=10)
    ax.grid(color="#e5e7eb", linestyle="-", linewidth=0.6, alpha=0.9)
    ax.tick_params(axis="y", colors="#374151", labelsize=8.5)
    ax.tick_params(axis="x", colors="#374151", labelsize=8)

    step = max(1, n // 6)
    tick_idx = xs[::step]
    fmt = "%m-%d %H:%M" if tf_key in ("15m", "2h") else "%d %b"
    ax.set_xticks(tick_idx)
    ax.set_xticklabels([df.index[i].strftime(fmt) for i in tick_idx], rotation=0)

    for spine in ax.spines.values():
        spine.set_color("#9ca3af")
        spine.set_linewidth(0.8)

    ax.legend(loc="upper left", facecolor="#ffffff", edgecolor="#e5e7eb", labelcolor="#1f2937", fontsize=8, framealpha=0.95)
    plt.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="#ffffff")
    plt.close(fig)
    buf.seek(0)

    ema20 = float(df["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    status_ar = "إيجابي 🟢" if last_close >= ema20 else "سلبي 🔴"

    meta = {
        "close": last_close,
        "status_ar": status_ar,
        "targets": targets,
        "is_extension": is_extension,
        "s1": max(demand_zones),
        "s2": sl1,
        "rr_ratio": rr_ratio,
        "risk_pct": risk_pct,
        "tf_ar": cfg["ar"],
    }
    return buf, meta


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


def tg_send_photo(chat_id, photo_buf, caption, reply_markup=None):
    try:
        files = {"photo": ("chart.png", photo_buf, "image/png")}
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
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
    sec_summary, cik = fetch_sec(ticker)
    tv_url = f"https://www.tradingview.com/chart/?symbol={ticker}"
    sec_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40"

    details_lines = [f"🔹 <b>{html.escape(ticker)}</b>"]
    if s:
        details_lines.append(f"💵 <code>${s['price']:.2f}</code> · 📈 <code>{html.escape(s['change'])}</code>")
        if s.get("volume") and s["volume"] not in {"-", "None", "0"}:
            details_lines.append(f"📊 الحجم: <code>{html.escape(s['volume'])}</code>")
        if s.get("sector") and s["sector"] != "-":
            details_lines.append(f"🏭 {html.escape(s['sector'])} / {html.escape(s['industry'])}")

    text = (
        "\n".join(details_lines) + "\n\n"
        f"📰 <b>آخر خبر:</b>\n{html.escape(news)}\n\n"
        f"📄 <b>آخر إفصاحات SEC (قابلة للفتح):</b>\n{sec_summary}\n\n"
        f"📊 <b>اختر فاصل الشارت أو تحليل الذكاء الاصطناعي أدناه:</b>\n"
        f"⚠️ <i>تحليل فني فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🤖 تحليل AI + النماذج الفنية", "callback_data": f"ai:{ticker}"}],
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

    target_lines = []
    for i, tp in enumerate(meta["targets"], start=1):
        label = "هدف امتداد (اختراق قمة)" if meta.get("is_extension") else f"الهدف {i} (TP{i})"
        target_lines.append(f"🎯 {label}: <code>${tp:.2f}</code>")
    targets_block = "\n".join(target_lines)

    rr = meta.get("rr_ratio", 0.0)
    if rr >= 2.0:
        rr_badge = f"🟢 ممتازة (1:{rr:.1f})"
    elif rr >= 1.2:
        rr_badge = f"🟡 مقبولة (1:{rr:.1f})"
    else:
        rr_badge = f"🔴 غير مجزية (1:{rr:.1f} — يُفضّل الانتظار)"

    caption = (
        f"📈 <b>{html.escape(ticker)}</b> · الشارت ({meta['tf_ar']}) ومناطق العرض والطلب\n"
        f"الحالة: {meta['status_ar']} | الإغلاق: <code>${meta['close']:.2f}</code>\n\n"
        f"{targets_block}\n"
        f"🟢 أقرب طلب (Demand): <code>${meta['s1']:.2f}</code>\n"
        f"🟠 وقف الخسارة (SL1): <code>${meta['s2']:.2f}</code> (<code>-{meta['risk_pct']:.1f}%</code>)\n"
        f"⚖️ العائد/المخاطرة: {rr_badge}\n"
        f"⚠️ <i>تحليل فني آلي فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🤖 تحليل AI + النماذج الفنية", "callback_data": f"ai:{ticker}"}],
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
    print("🤖 جاري تشغيل بوت رادار الأسهم التفاعلي + AI...", flush=True)
    tg_post("deleteWebhook", {"drop_pending_updates": False})

    if CHAT_ID:
        tg_post("sendMessage", {
            "chat_id": CHAT_ID,
            "text": "🟢 <b>تم تشغيل بوت الرادار التفاعلي + محلل AI والنماذج الفنية بنجاح!</b>\nيمكنك اختيار إشارة أو كتابة رمز أي سهم مباشرة.",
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي + AI</b>\n\nاختر إشارة من الأسفل، أو اكتب رمز أي سهم مباشرة (مثل: <code>NVDA</code>):",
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي + AI</b>\n\nاختر الإشارة المطلوبة أو اكتب رمز سهم للبحث:",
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
import time
import html
from html.parser import HTMLParser
from datetime import datetime
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yfinance as yf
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

session = requests.Session()
retry = Retry(total=2, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retry))

_cik_cache = {}
_news_cache = {}
_sec_cache = {}
_signal_cache = {}
_last_stocks_cache = {}
_gemini_cached_model = None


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


# --- جلب الأسهم المتحركة (Finviz أولاً عبر cloudscraper + بديل Yahoo) ---
def fetch_yahoo_fallback(signal, limit=12):
    yf_map = {
        "ta_topgainers": "day_gainers",
        "ta_newhigh": "day_gainers",
        "ta_mostactive": "most_actives",
        "ta_unusualvolume": "most_actives",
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
    if cached and (now - cached[0]) < 180:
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

    if not stocks:
        stocks = fetch_yahoo_fallback(signal, limit=limit)
        source_name = "Yahoo (بديل مؤقت)"

    if stocks:
        _signal_cache[signal] = (now, stocks, source_name)
    elif cached:
        return cached[1], cached[2]
    return stocks, source_name


def get_stock_info_fallback(ticker):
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


# --- محرك التقييم الرقمي للـ 5 عوامل (0-100) + تحليل Gemini ---
def compute_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return 100 - (100 / (1 + rs))


def compute_5factor_score(ticker):
    tk = yf.Ticker(ticker)
    df_d = tk.history(period="6mo", interval="1d")
    if df_d is None or len(df_d) < 30:
        return None

    df_d["EMA20"] = df_d["Close"].ewm(span=20, adjust=False).mean()
    df_d["EMA50"] = df_d["Close"].ewm(span=50, adjust=False).mean()
    df_d["RSI"] = compute_rsi(df_d["Close"], 14)

    last = df_d.iloc[-1]
    close = float(last["Close"])
    ema20 = float(last["EMA20"])
    ema50 = float(last["EMA50"])
    rsi = float(last["RSI"]) if str(last["RSI"]) != "nan" else 50.0
    vol = float(last["Volume"])
    avg_vol = float(df_d["Volume"].tail(20).mean()) or 1.0
    vol_ratio = vol / avg_vol

    buy_trend = (15 if close > ema20 else 0) + (10 if ema20 > ema50 else 0)
    sell_trend = (15 if close < ema20 else 0) + (10 if ema20 < ema50 else 0)

    if 52 <= rsi <= 72:
        buy_mom, sell_mom = 20, 0
    elif rsi > 72:
        buy_mom, sell_mom = 10, 10
    elif 28 <= rsi <= 48:
        buy_mom, sell_mom = 0, 20
    else:
        buy_mom, sell_mom = 10, 10

    hi20 = float(df_d["High"].tail(20).max())
    lo20 = float(df_d["Low"].tail(20).min())
    rng = max(hi20 - lo20, 1e-6)
    pos = (close - lo20) / rng
    buy_str = int(round(pos * 20))
    sell_str = 20 - buy_str

    is_green = close >= float(last["Open"])
    vol_pts = min(15, int(vol_ratio * 10))
    buy_vol = vol_pts if is_green else 0
    sell_vol = vol_pts if not is_green else 0

    buy_ltf, sell_ltf = 10, 10
    try:
        df_15 = tk.history(period="5d", interval="15m")
        if df_15 is not None and len(df_15) >= 20:
            ema15 = float(df_15["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
            c15 = float(df_15["Close"].iloc[-1])
            if c15 >= ema15:
                buy_ltf, sell_ltf = 20, 0
            else:
                buy_ltf, sell_ltf = 0, 20
    except Exception:
        pass

    buy_score = buy_trend + buy_mom + buy_str + buy_vol + buy_ltf
    sell_score = sell_trend + sell_mom + sell_str + sell_vol + sell_ltf

    tail30 = df_d.tail(30)
    candles_text = []
    for idx, row in tail30.iterrows():
        d_str = idx.strftime("%Y-%m-%d")
        candles_text.append(
            f"{d_str}: O={row['Open']:.2f} H={row['High']:.2f} L={row['Low']:.2f} C={row['Close']:.2f} V={int(row['Volume'])}"
        )

    return {
        "ticker": ticker,
        "close": close,
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi,
        "vol_ratio": vol_ratio,
        "support": lo20,
        "resistance": hi20,
        "buy_score": buy_score,
        "sell_score": sell_score,
        "candles_30": "\n".join(candles_text),
    }


def get_available_gemini_models():
    """جلب قائمة الموديلات المتاحة فعلياً لمفتاح الـ API وتدعم generateContent"""
    global _gemini_cached_model
    if _gemini_cached_model:
        return [_gemini_cached_model]

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    try:
        r = requests.get(url, timeout=10)
        if r.status_code == 200:
            models = r.json().get("models", [])
            valid = []
            for m in models:
                methods = m.get("supportedGenerationMethods", [])
                name = m.get("name", "").replace("models/", "")
                if "generateContent" in methods and name:
                    valid.append(name)
            valid.sort(key=lambda x: (0 if "flash" in x else 1, 0 if "2." in x else 1, x))
            if valid:
                print(f"✅ Available Gemini models: {valid[:5]}", flush=True)
                return valid
    except Exception as e:
        print(f"⚠️ Failed to list Gemini models: {e}", flush=True)

    return [GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]


def ask_gemini_analysis(data):
    global _gemini_cached_model
    if not GEMINI_API_KEY:
        return (
            "⚠️ لم يتم ضبط <code>GEMINI_API_KEY</code> في Secrets بعد.\n"
            f"• <b>القرار المبدئي:</b> {'شراء' if data['buy_score'] >= 70 else ('بيع' if data['sell_score'] >= 70 else 'انتظار')}"
        )

    prompt = f"""أنت محلل فني كمي محترف للسوق الأمريكي. حلل السهم {data['ticker']} بناءً على البيانات الرقمية الخام التالية فقط (بدون أي توصية مالية مضمونة):
- السعر الحالي: {data['close']:.2f}
- EMA20: {data['ema20']:.2f} | EMA50: {data['ema50']:.2f}
- RSI14: {data['rsi']:.1f}
- نسبة الحجم إلى المتوسط: {data['vol_ratio']:.2f}x
- الدعم (20 يوم): {data['support']:.2f} | المقاومة (20 يوم): {data['resistance']:.2f}
- تقييم الشراء (0-100): {data['buy_score']}
- تقييم البيع (0-100): {data['sell_score']}

آخر 30 شمعة يومية:
{data['candles_30']}

أجب باللغة العربية وباختصار شديد ومنظم بالشكل التالي فقط:
القرار: (شراء / بيع / انتظار)
نقطة الدخول: ...
وقف الخسارة: ...
الأهداف: ...
لماذا قد تفشل هذه الصفقة: (اذكر سببين واضحين من الأرقام)"""

    models_to_try = get_available_gemini_models()
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    last_err = ""

    for model_name in models_to_try[:5]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
        try:
            r = requests.post(url, json=payload, timeout=25)
            if r.status_code == 200:
                _gemini_cached_model = model_name
                res_json = r.json()
                text = res_json["candidates"][0]["content"]["parts"][0]["text"].strip()
                return html.escape(text)
            else:
                last_err = f"{model_name}: {r.status_code}"
                print(f"⚠️ Gemini Error ({last_err}): {r.text[:200]}", flush=True)
        except Exception as e:
            last_err = str(e)
            print(f"⚠️ Gemini Exception ({model_name}): {e}", flush=True)

    return f"⚠️ تعذر الاتصال بـ Gemini ({last_err})."


def send_ai_decision(chat_id, ticker):
    tg_post("sendMessage", {
        "chat_id": chat_id,
        "text": f"⏳ جاري تحليل <b>{html.escape(ticker)}</b> رقمياً عبر 5 عوامل + استشارة الذكاء الاصطناعي...",
        "parse_mode": "HTML",
    })
    data = compute_5factor_score(ticker)
    if not data:
        tg_post("sendMessage", {
            "chat_id": chat_id,
            "text": f"⚠️ لا توجد بيانات كافية لتحليل <b>{html.escape(ticker)}</b>.",
            "parse_mode": "HTML",
        })
        return

    ai_text = ask_gemini_analysis(data)
    buy_s = data["buy_score"]
    sell_s = data["sell_score"]
    badge = "🟢 إشارة قوية" if buy_s >= 70 else ("🔴 سلبية قوية" if sell_s >= 70 else "🟡 حياد / انتظار")

    msg = (
        f"🤖 <b>التحليل الكمي + AI لسهم {html.escape(ticker)}</b>\n"
        f"الحالة: <b>{badge}</b>\n\n"
        f"📊 <b>التقييم من 100 (5 عوامل):</b>\n"
        f"• الشراء: <code>{buy_s}/100</code> | البيع: <code>{sell_s}/100</code>\n"
        f"• السعر: <code>${data['close']:.2f}</code> | RSI: <code>{data['rsi']:.1f}</code>\n"
        f"• الحجم/المتوسط: <code>{data['vol_ratio']:.2f}x</code>\n\n"
        f"{ai_text}\n\n"
        f"⚠️ <i>تحليل آلي رقمي فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 الشارت اليومي", "callback_data": f"cht:{ticker}:1d"},
                {"text": "15 دقيقة", "callback_data": f"cht:{ticker}:15m"},
            ],
            [{"text": "🔙 بطاقة السهم", "callback_data": f"stk:{ticker}:ta_topgainers"}],
        ]
    }
    tg_post("sendMessage", {"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "reply_markup": kb})


# --- توليد الشارت الأبيض النظيف (مناطق العرض والطلب + أهداف مرنة + وقف خسارة منطقي) ---
TF_CONFIG = {
    "15m": {"label": "15m", "ar": "15 دقيقة", "period": "5d", "interval": "15m", "resample": None, "bars": 70},
    "2h":  {"label": "2H",  "ar": "ساعتين",   "period": "30d", "interval": "60m", "resample": "2h", "bars": 70},
    "1d":  {"label": "Daily", "ar": "يومي",   "period": "6mo", "interval": "1d", "resample": None, "bars": 75},
    "1wk": {"label": "Weekly", "ar": "أسبوعي", "period": "2y",  "interval": "1wk", "resample": None, "bars": 75},
}


def generate_analysis_chart(ticker, tf_key="1d"):
    cfg = TF_CONFIG.get(tf_key, TF_CONFIG["1d"])
    df = yf.Ticker(ticker).history(period=cfg["period"], interval=cfg["interval"])
    if df is None or df.empty:
        return None, None

    if cfg["resample"]:
        df = df.resample(cfg["resample"]).agg({
            "Open": "first",
            "High": "max",
            "Low": "min",
            "Close": "last",
            "Volume": "sum",
        }).dropna()

    df = df.tail(cfg["bars"]).copy()
    if len(df) < 15:
        return None, None

    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    n = len(df)
    xs = list(range(n))

    last_close = float(closes[-1])
    price_max = float(highs.max())
    price_min = float(lows.min())
    price_range = max(price_max - price_min, 1e-6)
    zone_half = price_range * 0.012

    # استخراج مناطق العرض (قمم) ومناطق الطلب (قيعان) تلقائياً
    raw_supply = []
    raw_demand = []
    win = 3
    for i in range(win, n - win):
        if highs[i] == max(highs[i - win:i + win + 1]):
            raw_supply.append(float(highs[i]))
        if lows[i] == min(lows[i - win:i + win + 1]):
            raw_demand.append(float(lows[i]))

    def merge_levels(levels, min_gap):
        levels = sorted(levels, reverse=True)
        merged = []
        for lv in levels:
            if not merged or abs(merged[-1] - lv) >= min_gap:
                merged.append(lv)
        return merged

    min_gap = price_range * 0.045
    supply_zones = merge_levels([lv for lv in raw_supply if lv >= last_close * 0.99], min_gap)[:6]
    demand_zones = merge_levels([lv for lv in raw_demand if lv <= last_close * 1.01], min_gap)[:4]

    if not supply_zones:
        supply_zones = [price_max, (price_max + last_close) / 2.0]
    if not demand_zones:
        demand_zones = [price_min]

    # 1. استخراج جميع الأهداف الممكنة فوق السعر الحالي (مرنة بدون تقييد بعدد ثابت)
    targets = sorted([lv for lv in supply_zones if lv > last_close * 1.002])
    is_extension = False
    if not targets:
        step = max(price_range * 0.25, last_close * 0.015)
        targets = [round(last_close + step, 2)]
        is_extension = True

    # 2. اختيار أقرب منطقة طلب منطقية أسفل السعر للوقف (بدلاً من أدنى قاع تاريخي)
    near_demands = [lv for lv in demand_zones if lv < last_close * 0.97]
    base_demand = max(near_demands) if near_demands else max(demand_zones)
    sl1 = base_demand - price_range * 0.015
    sl2 = base_demand - price_range * 0.032
    sl3 = base_demand - price_range * 0.050

    # إعداد الرسم بالخلفية البيضاء النظيفة
    fig, ax = plt.subplots(figsize=(10.5, 5.6), dpi=150)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#ffffff")

    # مناطق العرض (Supply - أحمر فاتح)
    for idx, lv in enumerate(supply_zones):
        lbl = "Supply" if idx == 0 else None
        ax.axhspan(lv - zone_half, lv + zone_half, color="#f28b82", alpha=0.35, lw=0, zorder=0, label=lbl)
        ax.text(n + 0.6, lv, f"{lv:.2f}", va="center", ha="left", fontsize=7.5, color="#991b1b", fontweight="bold")

    # مناطق الطلب (Demand - أخضر فاتح)
    for idx, lv in enumerate(demand_zones):
        lbl = "Demand" if idx == 0 else None
        ax.axhspan(lv - zone_half, lv + zone_half, color="#86efac", alpha=0.38, lw=0, zorder=0, label=lbl)
        ax.text(n + 0.6, lv, f"{lv:.2f}", va="center", ha="left", fontsize=7.5, color="#166534", fontweight="bold")

    # خطوط وقف الخسارة (Stop Loss)
    ax.axhline(sl1, color="#f59e0b", linestyle="--", linewidth=0.9, zorder=1, label="Stop Loss")
    ax.axhline(sl2, color="#d97706", linestyle="--", linewidth=0.9, zorder=1)
    ax.axhline(sl3, color="#b45309", linestyle="--", linewidth=0.9, zorder=1)
    ax.text(n + 0.6, sl1, f"{sl1:.2f} (SL1)", va="center", ha="left", fontsize=7, color="#d97706", fontweight="bold")
    ax.text(n + 0.6, sl2, f"{sl2:.2f} (SL2)", va="center", ha="left", fontsize=7, color="#b45309", fontweight="bold")
    ax.text(n + 0.6, sl3, f"{sl3:.2f} (SL3)", va="center", ha="left", fontsize=7, color="#92400e", fontweight="bold")

    # الشموع اليابانية
    for i in xs:
        c_color = "#22c55e" if closes[i] >= opens[i] else "#ef4444"
        ax.plot([i, i], [lows[i], highs[i]], color=c_color, linewidth=1.0, zorder=2)
        body_low = min(opens[i], closes[i])
        body_h = max(abs(closes[i] - opens[i]), price_range * 0.004)
        rect = Rectangle((i - 0.3, body_low), 0.6, body_h, facecolor=c_color, edgecolor=c_color, zorder=3)
        ax.add_patch(rect)

    y_low = min(price_min, sl3) - price_range * 0.03
    y_high = max(price_max, targets[-1]) + price_range * 0.04
    ax.set_xlim(-1, n + 10)
    ax.set_ylim(y_low, y_high)

    ax.set_title(f"{ticker} - {cfg['label']} ({cfg['period'].upper()})", color="#111827", fontsize=12, fontweight="bold", pad=10)
    ax.grid(color="#e5e7eb", linestyle="-", linewidth=0.6, alpha=0.9)
    ax.tick_params(axis="y", colors="#374151", labelsize=8.5)
    ax.tick_params(axis="x", colors="#374151", labelsize=8)

    step = max(1, n // 6)
    tick_idx = xs[::step]
    fmt = "%m-%d %H:%M" if tf_key in ("15m", "2h") else "%d %b"
    ax.set_xticks(tick_idx)
    ax.set_xticklabels([df.index[i].strftime(fmt) for i in tick_idx], rotation=0)

    for spine in ax.spines.values():
        spine.set_color("#9ca3af")
        spine.set_linewidth(0.8)

    ax.legend(loc="upper left", facecolor="#ffffff", edgecolor="#e5e7eb", labelcolor="#1f2937", fontsize=8, framealpha=0.95)
    plt.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="#ffffff")
    plt.close(fig)
    buf.seek(0)

    ema20 = float(df["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    status_ar = "إيجابي 🟢" if last_close >= ema20 else "سلبي 🔴"

    meta = {
        "close": last_close,
        "status_ar": status_ar,
        "targets": targets,
        "is_extension": is_extension,
        "s1": max(demand_zones),
        "s2": sl1,
        "tf_ar": cfg["ar"],
    }
    return buf, meta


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


def tg_send_photo(chat_id, photo_buf, caption, reply_markup=None):
    try:
        files = {"photo": ("chart.png", photo_buf, "image/png")}
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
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
    sec_summary, cik = fetch_sec(ticker)
    tv_url = f"https://www.tradingview.com/chart/?symbol={ticker}"
    sec_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40"

    details_lines = [f"🔹 <b>{html.escape(ticker)}</b>"]
    if s:
        details_lines.append(f"💵 <code>${s['price']:.2f}</code> · 📈 <code>{html.escape(s['change'])}</code>")
        if s.get("volume") and s["volume"] not in {"-", "None", "0"}:
            details_lines.append(f"📊 الحجم: <code>{html.escape(s['volume'])}</code>")
        if s.get("sector") and s["sector"] != "-":
            details_lines.append(f"🏭 {html.escape(s['sector'])} / {html.escape(s['industry'])}")

    text = (
        "\n".join(details_lines) + "\n\n"
        f"📰 <b>آخر خبر:</b>\n{html.escape(news)}\n\n"
        f"📄 <b>آخر إفصاحات SEC (قابلة للفتح):</b>\n{sec_summary}\n\n"
        f"📊 <b>اختر فاصل الشارت أو تحليل الذكاء الاصطناعي أدناه:</b>\n"
        f"⚠️ <i>تحليل فني فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🤖 تحليل AI + تقييم 100", "callback_data": f"ai:{ticker}"}],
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

    target_lines = []
    for i, tp in enumerate(meta["targets"], start=1):
        label = "هدف امتداد (اختراق قمة)" if meta.get("is_extension") else f"الهدف {i} (TP{i})"
        target_lines.append(f"🎯 {label}: <code>${tp:.2f}</code>")
    targets_block = "\n".join(target_lines)

    caption = (
        f"📈 <b>{html.escape(ticker)}</b> · الشارت ({meta['tf_ar']}) ومناطق العرض والطلب\n"
        f"الحالة: {meta['status_ar']} | الإغلاق: <code>${meta['close']:.2f}</code>\n\n"
        f"{targets_block}\n"
        f"🟢 أقرب طلب (Demand): <code>${meta['s1']:.2f}</code>\n"
        f"🟠 وقف الخسارة (SL1): <code>${meta['s2']:.2f}</code>\n"
        f"⚠️ <i>تحليل فني آلي فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🤖 تحليل AI + تقييم 100", "callback_data": f"ai:{ticker}"}],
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
    print("🤖 جاري تشغيل بوت رادار الأسهم التفاعلي + AI...", flush=True)
    tg_post("deleteWebhook", {"drop_pending_updates": False})

    if CHAT_ID:
        tg_post("sendMessage", {
            "chat_id": CHAT_ID,
            "text": "🟢 <b>تم تشغيل بوت الرادار التفاعلي + محلل AI بنجاح!</b>\nيمكنك اختيار إشارة أو كتابة رمز أي سهم مباشرة.",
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي + AI</b>\n\nاختر إشارة من الأسفل، أو اكتب رمز أي سهم مباشرة (مثل: <code>NVDA</code>):",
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي + AI</b>\n\nاختر الإشارة المطلوبة أو اكتب رمز سهم للبحث:",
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

import os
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

    # المحاولة 1: deep-translator
    if HAS_TRANSLATOR and GoogleTranslator is not None:
        for _ in range(2):
            try:
                t = GoogleTranslator(source="auto", target="ar").translate(text)
                if t and isinstance(t, str) and t.strip() and t.strip() != text.strip():
                    return t.strip()
            except Exception:
                time.sleep(0.3)

    # المحاولة 2: ترجمة Google المباشرة كخطة بديلة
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
    if cached and (now - cached[0]) < 180:  # كاش لمدة 3 دقائق
        return cached[1], cached[2]

    url = f"https://finviz.com/screener.ashx?v=111&s={signal}"
    html_text = None
    source_name = "Finviz"

    # المحاولة 1: Finviz عبر cloudscraper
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

    # المحاولة 2 (بديل احتياطي فقط إذا رفض Finviz): Yahoo Finance Screener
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


# --- توليد الشارت التحليلي (شموع + دعم ومقاومة + تلوين خلفية) ---
TF_CONFIG = {
    "15m": {"label": "15m", "ar": "15 دقيقة", "period": "5d", "interval": "15m", "resample": None, "bars": 70},
    "2h":  {"label": "2H",  "ar": "ساعتين",   "period": "30d", "interval": "60m", "resample": "2h", "bars": 70},
    "1d":  {"label": "1D",  "ar": "يومي",     "period": "6mo", "interval": "1d", "resample": None, "bars": 75},
    "1wk": {"label": "1W",  "ar": "أسبوعي",   "period": "2y",  "interval": "1wk", "resample": None, "bars": 75},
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
    if len(df) < 10:
        return None, None

    df["EMA20"] = df["Close"].ewm(span=20, adjust=False).mean()
    is_bullish = df["Close"] >= df["EMA20"]

    recent_high = float(df["High"].max())
    recent_low = float(df["Low"].min())
    last_close = float(df["Close"].iloc[-1])

    mid_window = df.tail(min(25, len(df)))
    support_1 = float(mid_window["Low"].quantile(0.15))
    resist_1 = float(mid_window["High"].quantile(0.85))
    pivot = (recent_high + recent_low + last_close) / 3.0

    fig, ax = plt.subplots(figsize=(10, 5.4), dpi=140)
    fig.patch.set_facecolor("#09090d")
    ax.set_facecolor("#0f0f15")

    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    ema20 = df["EMA20"].values
    bull_arr = is_bullish.values
    xs = list(range(len(df)))

    for i in xs:
        bg_color = "#10b981" if bull_arr[i] else "#ef4444"
        ax.axvspan(i - 0.5, i + 0.5, color=bg_color, alpha=0.11, lw=0, zorder=0)

    for i in xs:
        c_color = "#22c55e" if closes[i] >= opens[i] else "#f43f5e"
        ax.plot([i, i], [lows[i], highs[i]], color=c_color, linewidth=1.0, zorder=2)
        body_low = min(opens[i], closes[i])
        body_h = max(abs(closes[i] - opens[i]), (recent_high - recent_low) * 0.004)
        rect = Rectangle((i - 0.3, body_low), 0.6, body_h, facecolor=c_color, edgecolor=c_color, zorder=3)
        ax.add_patch(rect)

    ax.plot(xs, ema20, color="#eab308", linewidth=1.5, label="EMA 20", zorder=4)
    ax.axhline(recent_high, color="#ef4444", linestyle="--", linewidth=1.1, alpha=0.9, label=f"R2: {recent_high:.2f}")
    ax.axhline(resist_1, color="#f97316", linestyle=":", linewidth=1.0, alpha=0.9, label=f"R1: {resist_1:.2f}")
    ax.axhline(pivot, color="#eab308", linestyle="-.", linewidth=0.9, alpha=0.8, label=f"Pivot: {pivot:.2f}")
    ax.axhline(support_1, color="#22c55e", linestyle=":", linewidth=1.0, alpha=0.9, label=f"S1: {support_1:.2f}")
    ax.axhline(recent_low, color="#10b981", linestyle="--", linewidth=1.1, alpha=0.9, label=f"S2: {recent_low:.2f}")

    status_text = "POSITIVE (BULLISH)" if bool(bull_arr[-1]) else "NEGATIVE (BEARISH)"
    status_color = "#22c55e" if bool(bull_arr[-1]) else "#f43f5e"
    ax.set_title(
        f"{ticker}  |  TF: {cfg['label']}  |  Close: ${last_close:.2f}  |  {status_text}",
        color=status_color, fontsize=12, fontweight="bold", pad=12
    )
    ax.grid(color="#272733", linestyle="-", linewidth=0.5, alpha=0.6)
    ax.tick_params(axis="y", colors="#e5e7eb", labelsize=9)
    ax.tick_params(axis="x", colors="#9ca3af", labelsize=8)
    ax.yaxis.tick_right()

    step = max(1, len(df) // 7)
    tick_idx = xs[::step]
    fmt = "%m-%d %H:%M" if tf_key in ("15m", "2h") else "%Y-%m-%d"
    ax.set_xticks(tick_idx)
    ax.set_xticklabels([df.index[i].strftime(fmt) for i in tick_idx], rotation=0)

    for spine in ax.spines.values():
        spine.set_color("#d4af37")
        spine.set_alpha(0.4)

    ax.legend(loc="upper left", facecolor="#12121a", edgecolor="#d4af37", labelcolor="#f3f4f6", fontsize=8, ncol=2)
    plt.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)

    meta = {
        "close": last_close,
        "status_ar": "إيجابي 🟢" if bool(bull_arr[-1]) else "سلبي 🔴",
        "r2": recent_high,
        "r1": resist_1,
        "pivot": pivot,
        "s1": support_1,
        "s2": recent_low,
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
            f"اضغط على أي سهم لعرض التفاصيل والشارت التحليلي:"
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
        f"📊 <b>اختر فاصل الشارت التحليلي أدناه:</b>\n"
        f"⚠️ <i>تحليل فني فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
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

    caption = (
        f"📊 <b>{html.escape(ticker)}</b> · فاصل <b>{meta['tf_ar']}</b>\n"
        f"الحالة: {meta['status_ar']} | الإغلاق: <code>${meta['close']:.2f}</code>\n\n"
        f"🔴 R2: <code>${meta['r2']:.2f}</code> | R1: <code>${meta['r1']:.2f}</code>\n"
        f"🟡 الارتكاز: <code>${meta['pivot']:.2f}</code>\n"
        f"🟢 S1: <code>${meta['s1']:.2f}</code> | S2: <code>${meta['s2']:.2f}</code>\n"
        f"⚠️ <i>تحليل فني آلي فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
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
    print("🤖 جاري تشغيل بوت رادار الأسهم التفاعلي...", flush=True)
    tg_post("deleteWebhook", {"drop_pending_updates": False})

    if CHAT_ID:
        tg_post("sendMessage", {
            "chat_id": CHAT_ID,
            "text": "🟢 <b>تم تشغيل بوت الرادار التفاعلي المحدّث بنجاح!</b>\nيمكنك اختيار إشارة أو كتابة رمز أي سهم مباشرة للبحث.",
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي</b>\n\nاختر إشارة من الأسفل، أو اكتب رمز أي سهم مباشرة (مثل: <code>NVDA</code>):",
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي</b>\n\nاختر الإشارة المطلوبة أو اكتب رمز سهم للبحث:",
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
        except Exception as e:
            print(f"⚠️ خطأ في حلقة البوت: {e}", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    run_bot()

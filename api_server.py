import os
import re
import time
import urllib.parse
import requests
import pandas as pd
import yfinance as yf
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "").strip()
DEEPL_API_KEY = os.getenv("DEEPL_API_KEY", "").strip()

# قاموس تحويل رموز المؤشرات العالمية والسعودية إلى رموز Yahoo Finance
INDEX_MAP = {
    "TASI": "^TASI.SR",
    "TASI.SR": "^TASI.SR",
    "MT30": "^MT30.SR",
    "NOMU": "^NOMU.SR",
    "SPX": "^GSPC",
    "SP500": "^GSPC",
    "S&P500": "^GSPC",
    "GSPC": "^GSPC",
    "NDX": "^NDX",
    "IXIC": "^IXIC",
    "NASDAQ": "^IXIC",
    "DJI": "^DJI",
    "DOW": "^DJI",
    "RUT": "^RUT",
    "VIX": "^VIX",
    "DXY": "DX-Y.NYB",
    "GOLD": "GC=F",
    "XAUUSD": "GC=F",
    "SILVER": "SI=F",
    "OIL": "CL=F",
    "WTI": "CL=F",
    "BRENT": "BZ=F",
    "BTC": "BTC-USD",
    "BTCUSD": "BTC-USD",
    "ETH": "ETH-USD",
    "ETHUSD": "ETH-USD",
}

# إعدادات الفريمات الزمنية (250 شمعة لضمان ظهور متوسط 200)
TF_CONFIG = {
    "1m":  {"period": "2d",  "interval": "1m",  "bars": 250, "resample": None},
    "5m":  {"period": "5d",  "interval": "5m",  "bars": 250, "resample": None},
    "15m": {"period": "1mo", "interval": "15m", "bars": 250, "resample": None},
    "1h":  {"period": "3mo", "interval": "60m", "bars": 250, "resample": None},
    "2h":  {"period": "3mo", "interval": "60m", "bars": 250, "resample": "2h"},
    "1d":  {"period": "2y",  "interval": "1d",  "bars": 250, "resample": None},
    "1wk": {"period": "5y",  "interval": "1wk", "bars": 250, "resample": None},
    "1mo": {"period": "max", "interval": "1mo", "bars": 250, "resample": None},
}

TF_ALIAS = {
    "1": "1m", "1min": "1m",
    "5": "5m", "5min": "5m",
    "15": "15m", "15min": "15m",
    "60m": "1h", "hour": "1h",
    "120m": "2h",
    "d": "1d", "day": "1d", "daily": "1d",
    "w": "1wk", "wk": "1wk", "week": "1wk", "weekly": "1wk",
    "m": "1mo", "mo": "1mo", "month": "1mo", "monthly": "1mo",
}


def is_saudi_ticker(t: str) -> bool:
    t = str(t or "").strip().upper()
    if t in ("TASI", "TASI.SR", "^TASI.SR", "MT30", "^MT30.SR", "NOMU", "^NOMU.SR"):
        return True
    return bool(re.match(r"^\d{4}(\.SR)?$", t, re.I))


def is_index_ticker(t: str) -> bool:
    t = str(t or "").strip().upper()
    return t.startswith("^") or t in INDEX_MAP or t.endswith("=F") or t.endswith("-USD") or t.endswith(".NYB")


def normalize_ticker(t: str) -> str:
    t = str(t or "").strip().upper()
    if t in INDEX_MAP:
        return INDEX_MAP[t]
    if re.match(r"^\d{4}$", t):
        return f"{t}.SR"
    return t


def _safe_float(val, default=0.0, ndigits=2):
    try:
        if val is None or pd.isna(val):
            return default
        return round(float(val), ndigits)
    except Exception:
        return default


def translate_to_ar(text: str) -> str:
    """ترجمة النص تلقائياً إلى العربية (DeepL API أولاً، ثم Google، ثم MyMemory)."""
    text = str(text or "").strip()
    if not text:
        return text

    # المحاولة 1: DeepL API (مضمون ولا يُحظر على Render)
    if DEEPL_API_KEY:
        try:
            url = (
                "https://api-free.deepl.com/v2/translate"
                if DEEPL_API_KEY.endswith(":fx")
                else "https://api.deepl.com/v2/translate"
            )
            headers = {"Authorization": f"DeepL-Auth-Key {DEEPL_API_KEY}"}
            payload = {"text": [text], "target_lang": "AR"}
            r = requests.post(url, headers=headers, data=payload, timeout=6)
            if r.status_code == 200:
                translations = r.json().get("translations") or []
                if translations and translations[0].get("text"):
                    return translations[0]["text"].strip()
        except Exception:
            pass

    # المحاولة 2: Google Translate
    try:
        q = urllib.parse.quote(text)
        url = (
            "https://translate.googleapis.com/translate_a/single"
            f"?client=gtx&sl=auto&tl=ar&dt=t&q={q}"
        )
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data and isinstance(data[0], list):
                translated = "".join(part[0] for part in data[0] if part and part[0])
                if translated.strip() and translated.strip() != text:
                    return translated.strip()
    except Exception:
        pass

    # المحاولة 3: MyMemory API
    try:
        q = urllib.parse.quote(text[:450])
        url = f"https://api.mymemory.translated.net/get?q={q}&langpair=en|ar"
        r = requests.get(url, timeout=6)
        if r.status_code == 200:
            translated = (r.json().get("responseData") or {}).get("translatedText", "")
            if translated and translated.strip():
                return translated.strip()
    except Exception:
        pass

    return text


def calc_rsi_with_sma(series: pd.Series, period: int = 14, ma_period: int = 14):
    """حساب RSI 14 بطريقة Wilder's RMA المطابقة لـ TradingView و Webull مع متوسطه SMA 14."""
    try:
        closes = pd.Series(series).dropna().astype(float)
        if len(closes) < period + 1:
            return 50.0, 50.0

        delta = closes.diff().dropna().to_numpy()
        gains = [d if d > 0 else 0.0 for d in delta]
        losses = [-d if d < 0 else 0.0 for d in delta]

        # التهيئة الأولى: متوسط بسيط (SMA) لأول 14 تغيراً (مطابق لـ ta.rma في TradingView)
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period

        rsi_values = []
        if avg_loss == 0:
            rsi_values.append(100.0 if avg_gain > 0 else 50.0)
        else:
            rsi_values.append(100.0 - (100.0 / (1.0 + (avg_gain / avg_loss))))

        # التنعيم التدريجي بطريقة وايلدر لباقي الشموع
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            if avg_loss == 0:
                rsi_values.append(100.0 if avg_gain > 0 else 50.0)
            else:
                rsi_values.append(100.0 - (100.0 / (1.0 + (avg_gain / avg_loss))))

        rsi_val = rsi_values[-1]
        rsi_sma = (
            sum(rsi_values[-ma_period:]) / ma_period
            if len(rsi_values) >= ma_period
            else sum(rsi_values) / len(rsi_values)
        )
        return round(float(rsi_val), 2), round(float(rsi_sma), 2)
    except Exception:
        return 50.0, 50.0


def calc_rsi(series: pd.Series, period: int = 14) -> float:
    rsi_val, _ = calc_rsi_with_sma(series, period=period, ma_period=14)
    return rsi_val


def fetch_true_prepost_price(ticker: str):
    """جلب السعر الحقيقي اللحظي من yfinance."""
    try:
        df = yf.download(ticker, period="1d", interval="1m", prepost=True, progress=False)
        if df is not None and not df.empty:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            last_close = float(df["Close"].dropna().iloc[-1])
            return round(last_close, 2), "LIVE"
    except Exception:
        pass
    return None, ""


def _fetch_tv_session_scanner(session: str = "pre_market", limit: int = 40):
    """جلب أول 40 سهماً مرتفعاً فقط من البورصات الرسمية (NASDAQ, NYSE, AMEX) بدون حد أدنى للسعر."""
    url = "https://scanner.tradingview.com/america/scan"

    if session == "pre_market":
        sort_col = "premarket_change"
        price_col = "premarket_close"
        vol_col = "premarket_volume"
        label = "TV Pre-Market"
    elif session == "post_market":
        sort_col = "postmarket_change"
        price_col = "postmarket_close"
        vol_col = "postmarket_volume"
        label = "TV Post-Market"
    else:
        sort_col = "change"
        price_col = "close"
        vol_col = "volume"
        label = "TV Main Market"

    payload = {
        "markets": ["america"],
        "filter": [
            {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
            {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
            {"left": sort_col, "operation": "greater", "right": 0.5},
            {"left": vol_col, "operation": "greater", "right": 10000},
        ],
        "options": {"lang": "en"},
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": ["name", price_col, sort_col, vol_col, "exchange"],
        "sort": {"sortBy": sort_col, "sortOrder": "desc"},
        "range": [0, limit],
    }

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Content-Type": "application/json",
        "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/",
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=12)
        if resp.status_code != 200:
            return [], f"TV HTTP {resp.status_code}"
        rows = resp.json().get("data", [])
        stocks = []
        for row in rows:
            vals = row.get("d", [])
            if len(vals) < 4:
                continue
            ticker = str(vals[0] or "").strip()
            price = vals[1]
            chg = vals[2]
            vol = vals[3]
            if not ticker or price is None or chg is None or float(chg) <= 0:
                continue
            stocks.append({
                "ticker": ticker,
                "price": round(float(price), 2),
                "change": f"{float(chg):+.2f}%",
                "volume": f"{int(vol or 0):,}",
            })
        if stocks:
            return stocks[:40], label
    except Exception as e:
        return [], f"TV Error: {e}"
    return [], "TV Empty"


def _fetch_yahoo_us_scanner(signal: str = "ta_topgainers", limit: int = 40):
    """بديل احتياطي من Yahoo Finance."""
    url = (
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved"
        f"?formatted=false&lang=en-US&region=US&scrIds=day_gainers&count={limit}"
    )
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code == 200:
            quotes = resp.json().get("finance", {}).get("result", [{}])[0].get("quotes", [])
            stocks = []
            for q in quotes:
                sym = str(q.get("symbol") or "").strip()
                price = q.get("regularMarketPrice")
                chg = q.get("regularMarketChangePercent")
                if not sym or price is None or chg is None or float(chg) <= 0:
                    continue
                stocks.append({
                    "ticker": sym,
                    "price": _safe_float(price),
                    "change": f"{float(chg):+.2f}%",
                    "volume": f"{int(q.get('regularMarketVolume') or 0):,}",
                })
            return stocks[:limit], "Yahoo Fallback"
    except Exception:
        pass
    return [], ""


def _fetch_saudi_scanner(signal: str, limit: int = 200):
    """جلب قوائم السوق السعودي عبر sahmk.sa."""
    url = f"https://sahmk.sa/api/scanner?signal={signal}&limit={limit}"
    try:
        resp = requests.get(url, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            return data.get("stocks", []), "sahmk.sa"
    except Exception:
        pass
    return [], "sahmk.sa (unavailable)"


def calc_triple_power(ticker: str):
    """حساب مستويات القوة الثلاثية (شهري / أسبوعي / يومي)."""
    out = {"m": None, "w": None, "d": None}
    try:
        last_df = yf.download(ticker, period="5d", interval="1d", progress=False)
        if last_df is None or last_df.empty:
            return out
        if isinstance(last_df.columns, pd.MultiIndex):
            last_df.columns = last_df.columns.get_level_values(0)
        cur_p = float(last_df["Close"].dropna().iloc[-1])

        for key, per, inv in [("m", "2y", "1mo"), ("w", "1y", "1wk"), ("d", "3mo", "1d")]:
            df = yf.download(ticker, period=per, interval=inv, progress=False)
            if df is None or len(df) < 3:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            ema_val = float(df["Close"].ewm(span=9, adjust=False).mean().iloc[-1])
            out[key] = {"price": round(ema_val, 2), "pos": cur_p >= ema_val}
    except Exception:
        pass
    return out


@app.get("/", response_class=HTMLResponse)
def serve_index():
    try:
        with open("index.html", "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return "<h1>index.html not found</h1>"


@app.get("/api/scanner")
def api_scanner(signal: str = Query("pre_market"), limit: int = Query(40)):
    if signal in ("sa_high", "sa_low"):
        stocks, source = _fetch_saudi_scanner(signal, limit=limit)
        return {"signal": signal, "source": source, "stocks": stocks}

    if signal in ("pre_market", "main_market", "post_market"):
        us_limit = min(int(limit or 40), 40)
        stocks, source = _fetch_tv_session_scanner(session=signal, limit=us_limit)
        if not stocks:
            stocks, source = _fetch_yahoo_us_scanner("ta_topgainers", limit=us_limit)
        return {"signal": signal, "source": source, "stocks": stocks or []}

    stocks, source = _fetch_yahoo_us_scanner(signal, limit=min(int(limit or 40), 40))
    return {"signal": signal, "source": source, "stocks": stocks or []}


@app.get("/api/candles/{ticker}")
def api_candles(ticker: str, tf: str = Query("15m")):
    raw_t = ticker.strip().upper()
    is_saudi = is_saudi_ticker(raw_t)
    is_index = is_index_ticker(raw_t)
    t = normalize_ticker(raw_t)

    tf_key = TF_ALIAS.get(tf.lower().strip(), tf.lower().strip())
    cfg = TF_CONFIG.get(tf_key, TF_CONFIG["15m"])
    # المؤشرات والسوق السعودي لا تدعم prepost=True في yfinance
    use_prepost = (not is_saudi) and (not is_index) and (cfg["interval"] in ("1m", "5m", "15m", "60m"))

    try:
        df = yf.download(
            t,
            period=cfg["period"],
            interval=cfg["interval"],
            prepost=use_prepost,
            progress=False,
        )
        if df is None or df.empty:
            return JSONResponse({"error": "No data"}, status_code=404)

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        df = df.dropna(subset=["Open", "High", "Low", "Close"])

        if cfg["resample"]:
            df = df.resample(cfg["resample"]).agg({
                "Open": "first",
                "High": "max",
                "Low": "min",
                "Close": "last",
                "Volume": "sum",
            }).dropna(subset=["Open", "High", "Low", "Close"])

        # حساب RSI 14 ومتوسطه SMA 14 على كامل البيانات قبل القصّ لرفع الدقة
        rsi_val, rsi_sma_val = calc_rsi_with_sma(df["Close"], period=14, ma_period=14)

        df = df.tail(cfg["bars"])

        live_p, live_tag = None, ("INDEX" if is_index else ("SAHMK" if is_saudi else "LIVE"))
        if not is_saudi and not is_index and use_prepost:
            lp, lt = fetch_true_prepost_price(t)
            if lp is not None:
                live_p, live_tag = lp, lt

        candles = []
        for idx, row in df.iterrows():
            ts = int(idx.timestamp()) if hasattr(idx, "timestamp") else int(time.time())
            candles.append({
                "time": ts,
                "open": round(float(row["Open"]), 2),
                "high": round(float(row["High"]), 2),
                "low": round(float(row["Low"]), 2),
                "close": round(float(row["Close"]), 2),
                "volume": int(row["Volume"]) if pd.notna(row["Volume"]) else 0,
            })

        last_close = candles[-1]["close"]
        if live_p is not None:
            last_close = live_p

        recent_high = float(df["High"].tail(30).max())
        recent_low = float(df["Low"].tail(30).min())
        rng = recent_high - recent_low
        resistances = [round(last_close + rng * 0.25, 2), round(last_close + rng * 0.5, 2)]
        supports = [round(last_close - rng * 0.25, 2), round(last_close - rng * 0.5, 2)]

        return {
            "ticker": raw_t,
            "tf": tf_key,
            "close": last_close,
            "live_tag": live_tag,
            "rsi": rsi_val,
            "rsi_sma": rsi_sma_val,
            "candles": candles,
            "resistances": resistances,
            "supports": supports,
            "triple_power": calc_triple_power(t),
        }
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/stock/{ticker}")
def api_stock_details(ticker: str):
    raw_t = ticker.strip().upper()
    is_saudi = is_saudi_ticker(raw_t)
    is_index = is_index_ticker(raw_t)
    t = normalize_ticker(raw_t)

    news_text = "لا توجد أخبار عاجلة حالياً."
    news_url = ""
    short_line = ""
    splits_line = ""
    sec_summary = "لا توجد إفصاحات حديثة."
    sec_items = []

    # إذا كان الرمز مؤشراً، لا توجد له توصيات محللين أو إفصاحات SEC
    if is_index:
        return {
            "news": f"مؤشر سوق ({t}) - تحليل فني مباشر.",
            "news_url": "",
            "short_line": "",
            "splits_line": "",
            "sec_summary": "المؤشرات لا تتضمن إفصاحات شركات أو شورت.",
            "sec_items": [],
        }

    # 1. جلب البيانات من Finnhub للسوق الأمريكي إذا كان المفتاح موجوداً
    if not is_saudi and FINNHUB_API_KEY:
        try:
            # أ) آخر خبر من Finnhub + رابط + ترجمة تلقائية للعربية
            today = time.strftime("%Y-%m-%d")
            week_ago = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 7 * 86400))
            n_url = (
                f"https://finnhub.io/api/v1/company-news"
                f"?symbol={raw_t}&from={week_ago}&to={today}&token={FINNHUB_API_KEY}"
            )
            nr = requests.get(n_url, timeout=6)
            if nr.status_code == 200:
                items = nr.json() or []
                if items:
                    top = items[0]
                    headline = str(top.get("headline") or "").strip()
                    source = str(top.get("source") or "").strip()
                    news_url = str(top.get("url") or "").strip()
                    if headline:
                        headline_ar = translate_to_ar(headline)
                        news_text = f"{headline_ar} ({source})" if source else headline_ar

            # ب) عدد التقييمات وتوصيات المحللين من Finnhub
            r_url = (
                f"https://finnhub.io/api/v1/stock/recommendation"
                f"?symbol={raw_t}&token={FINNHUB_API_KEY}"
            )
            rr = requests.get(r_url, timeout=6)
            if rr.status_code == 200:
                recs = rr.json() or []
                if recs:
                    latest = recs[0]
                    sb = int(latest.get("strongBuy", 0))
                    b = int(latest.get("buy", 0))
                    h = int(latest.get("hold", 0))
                    s = int(latest.get("sell", 0))
                    ss = int(latest.get("strongSell", 0))
                    total = sb + b + h + s + ss
                    if total > 0:
                        short_line = (
                            f"📊 تقييمات المحللين ({total} تقييم): "
                            f"شراء {sb + b} | احتفاظ {h} | بيع {s + ss}"
                        )

            # ج) إفصاحات SEC من Finnhub مع رابط مباشر مضمون
            f_url = (
                f"https://finnhub.io/api/v1/stock/filings"
                f"?symbol={raw_t}&token={FINNHUB_API_KEY}"
            )
            fr = requests.get(f_url, timeout=6)
            if fr.status_code == 200:
                filings = fr.json() or []
                lines = []
                for f_item in filings[:3]:
                    form = str(f_item.get("form", "")).strip()
                    dt = str(f_item.get("filedDate", ""))[:10]
                    link = str(f_item.get("filingUrl") or f_item.get("reportUrl") or "").strip()
                    if not link and form:
                        link = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={raw_t}&type={urllib.parse.quote(form)}&count=10"
                    if form:
                        label = f"نموذج {form} بتاريخ {dt}"
                        lines.append(f"• {label}")
                        sec_items.append({"label": label, "url": link})
                if lines:
                    sec_summary = "\n".join(lines)
        except Exception:
            pass

    # 2. إكمال بيانات الشورت والتقسيمات (وخبر بديل إذا لم يرجع من Finnhub) عبر yfinance
    try:
        tk = yf.Ticker(t)
        info = tk.info or {}

        if news_text == "لا توجد أخبار عاجلة حالياً.":
            news_list = tk.news or []
            if news_list:
                top = news_list[0]
                content = top.get("content") or {}
                title = top.get("title") or content.get("title") or ""
                publisher = (
                    top.get("publisher")
                    or (content.get("provider") or {}).get("displayName")
                    or ""
                )
                news_url = (
                    top.get("link")
                    or (content.get("canonicalUrl") or {}).get("url")
                    or ""
                )
                if title:
                    title_ar = translate_to_ar(title)
                    news_text = f"{title_ar} ({publisher})" if publisher else title_ar

        if not is_saudi:
            sp = info.get("shortPercentOfFloat")
            sr = info.get("shortRatio")
            if sp is not None:
                s_txt = f"نسبة الشورت: {float(sp) * 100:.2f}%"
                if sr is not None:
                    s_txt += f" | Days to Cover: {float(sr):.1f}"
                short_line = f"{short_line}<br>{s_txt}" if short_line else s_txt

        splits = tk.splits
        if splits is not None and not splits.empty:
            last_date = splits.index[-1].strftime("%Y-%m-%d")
            last_ratio = float(splits.iloc[-1])
            splits_line = f"آخر تقسيم سهم: {last_date} (النسبة: {last_ratio:g}:1)"
    except Exception:
        pass

    return {
        "news": news_text,
        "news_url": news_url,
        "short_line": short_line,
        "splits_line": splits_line,
        "sec_summary": sec_summary,
        "sec_items": sec_items,
    }

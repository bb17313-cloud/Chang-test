import os
import re
import json
import time
import urllib.request
import urllib.error
import numpy as np
import requests
import yfinance as yf
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

# استيراد آمن من bot.py حتى لا يتعطل السيرفر إذا غابت دالة أو متغير
import bot

TF_CONFIG = getattr(bot, "TF_CONFIG", {
    "1m":  {"period": "1d",  "interval": "1m",  "bars": 120, "resample": None},
    "5m":  {"period": "5d",  "interval": "5m",  "bars": 120, "resample": None},
    "15m": {"period": "5d",  "interval": "15m", "bars": 120, "resample": None},
    "1h":  {"period": "1mo", "interval": "1h",  "bars": 120, "resample": None},
    "2h":  {"period": "1mo", "interval": "1h",  "bars": 120, "resample": "2h"},
    "1d":  {"period": "1y",  "interval": "1d",  "bars": 150, "resample": None},
    "1wk": {"period": "5y",  "interval": "1wk", "bars": 150, "resample": None},
})

compute_rsi = getattr(bot, "compute_rsi", None)
if compute_rsi is None:
    def compute_rsi(series, period: int = 14):
        delta = series.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
        rs = gain / loss.replace(0, np.nan)
        return 100 - (100 / (1 + rs))

_bot_fetch_finviz = getattr(bot, "fetch_finviz", None)
load_signal_cache = getattr(bot, "load_signal_cache", lambda *a, **kw: [])
fetch_news = getattr(bot, "fetch_news", lambda *a, **kw: [])
fetch_sec = getattr(bot, "fetch_sec", lambda *a, **kw: ("غير متاح", ""))
fetch_short_and_splits = getattr(bot, "fetch_short_and_splits", lambda *a, **kw: {"short_plain": "-", "splits_plain": "-"})
fetch_true_prepost_price = getattr(bot, "fetch_true_prepost_price", lambda *a, **kw: (None, None))
fetch_finnhub_quote = getattr(bot, "fetch_finnhub_quote", lambda *a, **kw: None)
get_stock_info_fallback = getattr(bot, "get_stock_info_fallback", lambda *a, **kw: None)
fetch_sahmk_quote = getattr(bot, "fetch_sahmk_quote", None)

app = FastAPI(title="منصة الرادار - API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# =========================================================
# قاموس المؤشرات وتوحيد الرموز (الأمريكي + السعودي)
# =========================================================
INDEX_MAP = {
    # المؤشرات الأمريكية والعالمية
    "SPX": "^GSPC",
    "SP500": "^GSPC",
    "NDX": "^NDX",
    "NASDAQ": "^IXIC",
    "IXIC": "^IXIC",
    "DJI": "^DJI",
    "DOW": "^DJI",
    "RUT": "^RUT",
    "VIX": "^VIX",
    "GOLD": "GC=F",
    "OIL": "CL=F",

    # مؤشرات السوق السعودي (تداول)
    "TASI": "^TASI.SR",
    "تاسي": "^TASI.SR",
    "NOMUC": "^NOMUC.SR",
    "نمو": "^NOMUC.SR",
}


def normalize_ticker(ticker: str) -> str:
    """توحيد رمز السهم أو المؤشر للأمريكي والسعودي."""
    t = str(ticker or "").strip()
    t_up = t.upper()
    if t in INDEX_MAP:
        return INDEX_MAP[t]
    if t_up in INDEX_MAP:
        return INDEX_MAP[t_up]
    if t_up.isdigit() and len(t_up) == 4:
        return f"{t_up}.SR"
    return t_up


def _safe_float(val, default=0.0, ndigits=4):
    """حماية القيم من NaN أو inf حتى لا يرجع FastAPI خطأ 500."""
    try:
        f = float(val)
        if np.isnan(f) or np.isinf(f):
            return default
        return round(f, ndigits)
    except Exception:
        return default


# =========================================================
# جلب قوائم السوق السعودي (SA HIGH / SA LOW) من sahmk.sa
# =========================================================
SAHMK_API_BASES = (
    "https://api.sahmk.sa/api/v1",
    "https://app.sahmk.sa/api/v1",
)
SAHMK_CACHE_TTL = 900  # 15 دقيقة
_sahmk_list_cache = {}


def _to_float_sa(val):
    if val is None:
        return None
    try:
        return float(str(val).replace(",", "").replace("%", "").strip())
    except Exception:
        return None


def _filter_sa_high(stocks):
    """فلترة جميع الأسهم السعودية المرتفعة بنسبة 0.5% فأكثر."""
    filtered = []
    for s in stocks:
        pct = _to_float_sa(s.get("change"))
        if pct is not None and pct >= 0.5:
            filtered.append(s)
    return filtered


def _sahmk_get_json(path: str):
    api_key = (os.environ.get("SAHMK_API_KEY") or "").strip()
    if not api_key:
        return None
    headers = {
        "X-API-Key": api_key,
        "User-Agent": "Mozilla/5.0 (compatible; TadawulMonitor/1.0)",
    }
    for base in SAHMK_API_BASES:
        url = f"{base}{path}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            continue
    return None


def _fetch_sahmk_list(signal: str, limit: int = 12):
    """جلب SA HIGH (حتى 45 سهماً مفلترة +0.5% فأكثر) أو SA LOW من sahmk.sa مع كاش 15 دقيقة."""
    now = time.time()
    is_high = signal == "sa_high"
    cached = _sahmk_list_cache.get(signal)
    if cached and (now - cached["ts"]) < SAHMK_CACHE_TTL:
        if is_high:
            return _filter_sa_high(cached["stocks"]), "Sahmk (Cache)"
        return cached["stocks"][:limit], "Sahmk (Cache)"

    req_limit = 45 if is_high else max(limit, 12)
    endpoint = f"/market/gainers/?limit={req_limit}" if is_high else f"/market/losers/?limit={req_limit}"
    pref_key = "gainers" if is_high else "losers"

    data = _sahmk_get_json(endpoint)
    if not data and is_high:
        data = (
            _sahmk_get_json("/market/gainers/?limit=20")
            or _sahmk_get_json("/market/gainers/?limit=12")
        )

    rows = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for k in (pref_key, "results", "data", "stocks", "items"):
            if isinstance(data.get(k), list):
                rows = data[k]
                break

    stocks = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or row.get("ticker") or "").strip()
        if not sym:
            continue
        price = _to_float_sa(row.get("price") or row.get("last_price") or row.get("close")) or 0.0
        pct = _to_float_sa(row.get("change_percent") or row.get("pct_change") or row.get("percent_change") or row.get("change_pct"))
        vol = _to_float_sa(row.get("volume") or row.get("avg_volume") or row.get("total_volume"))
        stocks.append({
            "ticker": sym,
            "price": round(price, 2),
            "change": f"{pct:+.2f}%" if pct is not None else "",
            "volume": f"{int(vol):,}" if vol is not None else "-",
        })

    if stocks:
        stocks.sort(key=lambda x: _to_float_sa(x["change"]) or 0, reverse=is_high)
        _sahmk_list_cache[signal] = {"ts": now, "stocks": stocks}
        if is_high:
            return _filter_sa_high(stocks), "Sahmk.sa"
        return stocks[:limit], "Sahmk.sa"

    if cached:
        if is_high:
            return _filter_sa_high(cached["stocks"]), "Sahmk (Stale Cache)"
        return cached["stocks"][:limit], "Sahmk (Stale Cache)"
    return [], "Sahmk (No Data)"


# =========================================================
# جلب مباشر واحتياطي من Finviz و Yahoo Finance للأسهم الأمريكية
# =========================================================
def _fetch_finviz_direct(signal: str = "ta_topgainers", limit: int = 12):
    """جلب مباشر واحتياطي من Finviz في حال غياب دالة fetch_finviz من bot.py."""
    try:
        url = f"https://finviz.com/screener.ashx?v=111&s={signal}&o=-change"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        }
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return [], ""
        html = resp.text
        tickers = []
        seen = set()
        for m in re.finditer(r'quote\.ashx\?t=([A-Z.\-]{1,6})&', html):
            sym = m.group(1)
            if sym not in seen:
                seen.add(sym)
                tickers.append(sym)
                if len(tickers) >= limit:
                    break
        stocks = []
        for sym in tickers:
            stocks.append({
                "ticker": sym,
                "price": 0,
                "change": "",
                "volume": "-",
            })
        if stocks:
            return stocks, "Finviz (Direct)"
    except Exception:
        pass
    return [], ""


def _fetch_yahoo_us_scanner(signal: str = "ta_topgainers", limit: int = 12):
    """مصدر احتياطي مجاني وموثوق من Yahoo Finance عند حظر Finviz."""
    scr_map = {
        "ta_topgainers": "day_gainers",
        "ta_mostactive": "most_actives",
        "ta_newhigh": "growth_technology_stocks",
    }
    scr_id = scr_map.get(signal, "day_gainers")
    url = f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?formatted=false&lang=en-US&region=US&scrIds={scr_id}&count={limit}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return [], ""
        data = resp.json()
        quotes = (
            data.get("finance", {})
            .get("result", [{}])[0]
            .get("quotes", [])
        )
        stocks = []
        for q in quotes[:limit]:
            sym = str(q.get("symbol") or "").strip()
            if not sym:
                continue
            price = _safe_float(q.get("regularMarketPrice", 0), default=0.0, ndigits=2)
            pct = q.get("regularMarketChangePercent")
            vol = q.get("regularMarketVolume")
            stocks.append({
                "ticker": sym,
                "price": price,
                "change": f"{float(pct):+.2f}%" if pct is not None else "",
                "volume": f"{int(vol):,}" if vol is not None else "-",
            })
        if stocks:
            return stocks, "Yahoo Finance"
    except Exception:
        pass
    return [], ""


# =========================================================
# حساب وقف القوة الثلاثية (Triple Power)
# =========================================================
_tp_cache = {}
TP_CACHE_TTL = 300


def _get_qual_low_from_df(df, current_price: float, body_ratio: float = 0.55):
    if df is None or df.empty:
        return None
    for i in range(len(df) - 1, -1, -1):
        row = df.iloc[i]
        h = float(row["High"])
        l = float(row["Low"])
        o = float(row["Open"])
        c = float(row["Close"])
        r = h - l
        b = abs(c - o)
        price_ok = l > 0 and (l < current_price * 5) and (l > current_price * 0.2)
        if r > 0 and (b / r) >= body_ratio and c > o and price_ok:
            return round(l, 2)
    return None


def compute_triple_power_stops(ticker: str, current_price: float, body_ratio: float = 0.55):
    now = time.time()
    cached = _tp_cache.get(ticker)
    if cached and (now - cached["ts"]) < TP_CACHE_TTL:
        stops = cached["stops"]
    else:
        stops = {"stopM": None, "stopW": None, "stopD": None}
        tk = yf.Ticker(ticker)
        try:
            df_m = tk.history(period="5y", interval="1mo")
            stops["stopM"] = _get_qual_low_from_df(df_m, current_price, body_ratio)
        except Exception:
            pass
        try:
            df_w = tk.history(period="2y", interval="1wk")
            stops["stopW"] = _get_qual_low_from_df(df_w, current_price, body_ratio)
        except Exception:
            pass
        try:
            df_d = tk.history(period="6mo", interval="1d")
            stops["stopD"] = _get_qual_low_from_df(df_d, current_price, body_ratio)
        except Exception:
            pass
        _tp_cache[ticker] = {"ts": now, "stops": stops}

    stop_m = stops["stopM"]
    stop_w = stops["stopW"]
    stop_d = stops["stopD"]

    return {
        "m": {"price": stop_m, "pos": (stop_m is not None and current_price >= stop_m)},
        "w": {"price": stop_w, "pos": (stop_w is not None and current_price >= stop_w)},
        "d": {"price": stop_d, "pos": (stop_d is not None and current_price >= stop_d)},
    }


# =========================================================
# المسارات (Endpoints)
# =========================================================
@app.get("/")
def serve_home():
    return FileResponse("index.html")


@app.get("/api/scanner")
def api_scanner(signal: str = "ta_topgainers", limit: int = 12):
    """جلب الأسهم من sahmk.sa للسوق السعودي، ومن Finviz (مع بديل Yahoo) للسوق الأمريكي"""
    if signal in ("sa_high", "sa_low"):
        stocks, source = _fetch_sahmk_list(signal, limit=limit)
        return {"signal": signal, "source": source, "stocks": stocks or []}

    stocks, source = [], ""
    if _bot_fetch_finviz is not None:
        try:
            stocks, source = _bot_fetch_finviz(signal, limit=limit)
        except Exception:
            stocks, source = [], ""
    if not stocks:
        stocks, source = _fetch_finviz_direct(signal, limit=limit)
    if not stocks:
        stocks, source = _fetch_yahoo_us_scanner(signal, limit=limit)
    if not stocks:
        try:
            stocks = load_signal_cache(signal)[:limit]
            if stocks:
                source = "Finviz (Cache)"
        except Exception:
            stocks = []
    return {"signal": signal, "source": source, "stocks": stocks or []}


@app.get("/api/stock/{ticker}")
def api_stock_details(ticker: str):
    t = normalize_ticker(ticker)
    is_saudi = t.endswith(".SR") and not t.startswith("^")

    info = None
    if is_saudi and fetch_sahmk_quote is not None:
        info = fetch_sahmk_quote(t)

    if not info:
        info = get_stock_info_fallback(t) or {"ticker": t, "price": 0, "change": "0%", "volume": "-"}

    news = fetch_news(t) if not is_saudi else []
    extra = fetch_short_and_splits(t) if not is_saudi else {"short_plain": "-", "splits_plain": "-"}
    sec_summary, cik = fetch_sec(t) if not is_saudi else ("غير متاح للسوق السعودي", "")

    return {
        "info": info,
        "news": news,
        "short_line": extra["short_plain"],
        "splits_line": extra["splits_plain"],
        "sec_summary": sec_summary,
        "sec_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40" if cik else "",
        "tv_url": f"https://www.tradingview.com/chart/?symbol={t.replace('.SR', '')}" if is_saudi else f"https://www.tradingview.com/chart/?symbol={t}",
    }


@app.get("/api/candles/{ticker}")
def api_candles(ticker: str, tf: str = "15m"):
    try:
        t = normalize_ticker(ticker)
        is_saudi = t.endswith(".SR")

        tf_norm = str(tf or "15m").strip().lower()
        tf_alias = {
            "d": "1d",
            "day": "1d",
            "daily": "1d",
            "w": "1wk",
            "1w": "1wk",
            "week": "1wk",
            "weekly": "1wk",
        }
        tf_norm = tf_alias.get(tf_norm, tf_norm)

        if tf_norm == "1m":
            cfg = {"period": "1d", "interval": "1m", "bars": 120, "resample": None}
        else:
            cfg = TF_CONFIG.get(tf_norm, TF_CONFIG.get("15m", {"period": "5d", "interval": "15m", "bars": 120, "resample": None}))

        # تعطيل prepost للأسهم والمؤشرات السعودية حتى لا تعود بيانات فارغة من yfinance
        use_prepost = (not is_saudi) and (tf_norm in ("1m", "15m", "2h"))
        df = yf.Ticker(t).history(
            period=cfg["period"],
            interval=cfg["interval"],
            prepost=use_prepost,
        )
        if df is None or df.empty:
            return {"error": f"لا توجد بيانات للرمز {t}"}

        if cfg.get("resample"):
            df = df.resample(cfg["resample"]).agg({
                "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
            }).dropna()

        df = df.dropna(subset=["Open", "High", "Low", "Close"])
        if df.empty:
            return {"error": f"لا توجد بيانات صالحة للرمز {t}"}

        live_p, live_tag = None, None
        if is_saudi and not t.startswith("^") and fetch_sahmk_quote is not None:
            try:
                sq = fetch_sahmk_quote(t)
                if sq and sq.get("price"):
                    live_p, live_tag = float(sq["price"]), "SAHMK"
            except Exception:
                pass
        elif not is_saudi:
            try:
                live_p, live_tag = fetch_true_prepost_price(t)
                if live_p is None:
                    fh = fetch_finnhub_quote(t)
                    if fh and fh.get("price"):
                        live_p, live_tag = float(fh["price"]), "LIVE"
                if live_p is None:
                    fh_key = (os.environ.get("FINNHUB_API_KEY") or os.environ.get("FINNHUB_TOKEN") or "").strip()
                    if fh_key:
                        r = requests.get(f"https://finnhub.io/api/v1/quote?symbol={t}&token={fh_key}", timeout=8)
                        if r.status_code == 200:
                            q = r.json()
                            if q.get("c") and float(q["c"]) > 0:
                                live_p, live_tag = float(q["c"]), "LIVE"
            except Exception:
                pass

        if live_p is not None and not np.isnan(live_p) and not np.isinf(live_p):
            df.iloc[-1, df.columns.get_loc("Close")] = live_p
            df.iloc[-1, df.columns.get_loc("High")] = max(float(df["High"].iloc[-1]), live_p)
            df.iloc[-1, df.columns.get_loc("Low")] = min(float(df["Low"].iloc[-1]), live_p)

        df["EMA9"] = df["Close"].ewm(span=9, adjust=False).mean()
        df["EMA20"] = df["Close"].ewm(span=20, adjust=False).mean()
        df["RSI"] = compute_rsi(df["Close"], 14)

        df = df.tail(cfg["bars"]).copy()

        highs = df["High"].values
        lows = df["Low"].values
        closes = df["Close"].values
        n = len(df)
        last_close = float(closes[-1])
        price_range = max(float(highs.max()) - float(lows.min()), 1e-6)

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
        supports = merge_levels([lv for lv in raw_demand if lv < last_close * 0.995], min_gap, desc=True)[:2]

        candles, ema9_line, ema20_line = [], [], []
        for idx, row in df.iterrows():
            ts = int(idx.timestamp())
            vol_val = _safe_float(row.get("Volume", 0.0), default=0.0, ndigits=0)
            candles.append({
                "time": ts,
                "open": _safe_float(row["Open"]),
                "high": _safe_float(row["High"]),
                "low": _safe_float(row["Low"]),
                "close": _safe_float(row["Close"]),
                "volume": vol_val,
            })
            ema9_line.append({"time": ts, "value": _safe_float(row["EMA9"])})
            ema20_line.append({"time": ts, "value": _safe_float(row["EMA20"])})

        triple_power = compute_triple_power_stops(t, last_close)
        rsi_val = _safe_float(df["RSI"].iloc[-1], default=50.0, ndigits=1)

        return {
            "ticker": t,
            "tf": tf_norm,
            "live_tag": live_tag or "",
            "close": _safe_float(last_close),
            "rsi": rsi_val,
            "resistances": [_safe_float(r) for r in resistances],
            "supports": [_safe_float(s) for s in supports],
            "candles": candles,
            "ema9": ema9_line,
            "ema20": ema20_line,
            "triple_power": triple_power,
        }
    except Exception as e:
        return {"error": f"خطأ أثناء جلب البيانات: {e}"}

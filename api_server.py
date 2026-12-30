import time
import numpy as np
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

fetch_finviz = getattr(bot, "fetch_finviz", lambda *a, **kw: ([], ""))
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


@app.get("/")
def serve_home():
    return FileResponse("index.html")


@app.get("/api/scanner")
def api_scanner(signal: str = "ta_topgainers", limit: int = 12):
    """جلب الأسهم من Finviz فقط مع الرجوع للكاش المشترك finviz_cache.json عند الحظر"""
    stocks, source = fetch_finviz(signal, limit=limit)
    if not stocks:
        stocks = load_signal_cache(signal)[:limit]
        if stocks:
            source = "Finviz (Cache)"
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
    t = normalize_ticker(ticker)
    is_saudi = t.endswith(".SR")

    if tf == "1m":
        cfg = {"period": "1d", "interval": "1m", "bars": 120, "resample": None}
    else:
        cfg = TF_CONFIG.get(tf, TF_CONFIG["15m"])

    # تعطيل prepost للأسهم والمؤشرات السعودية حتى لا تعود بيانات فارغة من yfinance
    use_prepost = (not is_saudi) and (tf in ("1m", "15m", "2h"))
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

    live_p, live_tag = None, None
    if is_saudi and not t.startswith("^") and fetch_sahmk_quote is not None:
        sq = fetch_sahmk_quote(t)
        if sq and sq.get("price"):
            live_p, live_tag = float(sq["price"]), "SAHMK"
    else:
        live_p, live_tag = fetch_true_prepost_price(t)
        if live_p is None:
            fh = fetch_finnhub_quote(t)
            if fh and fh.get("price"):
                live_p, live_tag = float(fh["price"]), "LIVE"

    if live_p is not None:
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
        vol_val = float(row["Volume"]) if "Volume" in row and not np.isnan(row["Volume"]) else 0.0
        candles.append({
            "time": ts,
            "open": round(float(row["Open"]), 4),
            "high": round(float(row["High"]), 4),
            "low": round(float(row["Low"]), 4),
            "close": round(float(row["Close"]), 4),
            "volume": round(vol_val, 0),
        })
        ema9_line.append({"time": ts, "value": round(float(row["EMA9"]), 4)})
        ema20_line.append({"time": ts, "value": round(float(row["EMA20"]), 4)})

    triple_power = compute_triple_power_stops(t, last_close)

    return {
        "ticker": t,
        "tf": tf,
        "live_tag": live_tag or "",
        "close": round(last_close, 4),
        "rsi": round(float(df["RSI"].iloc[-1]), 1),
        "resistances": [round(r, 4) for r in resistances],
        "supports": [round(s, 4) for s in supports],
        "candles": candles,
        "ema9": ema9_line,
        "ema20": ema20_line,
        "triple_power": triple_power,
    }

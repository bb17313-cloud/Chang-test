import time
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import requests
import yfinance as yf
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

# استيراد الدوال الموجودة في bot.py
from bot import (
    TF_CONFIG,
    compute_rsi,
    fetch_finviz,
    fetch_news,
    fetch_sec,
    fetch_short_and_splits,
    fetch_true_prepost_price,
    fetch_finnhub_quote,
    get_stock_info_fallback,
)

app = FastAPI(title="منصة الرادار - API")

# السماح لواجهة الويب بالاتصال بالسيرفر
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# كاش مؤقت لحسابات Triple Power (شهري / أسبوعي / يومي) لتسريع الاستجابة
_tp_cache = {}
TP_CACHE_TTL = 300  # 5 دقائق


def is_post_market() -> bool:
    """التحقق إذا كان السوق الأمريكي حالياً في جلسة ما بعد السوق (16:00 - 20:00 بتوقيت نيويورك)"""
    now_et = datetime.now(ZoneInfo("America/New_York"))
    if now_et.weekday() >= 5:  # السبت والأحد
        return False
    return 16 <= now_et.hour < 20


def fetch_tv_postmarket(signal: str = "ta_topgainers", limit: int = 12):
    """جلب الأسهم المتحركة بعد السوق من TradingView مع استبعاد OTC وأسهم $0.00"""
    url = "https://scanner.tradingview.com/america/scan"

    filters = [
        {"left": "type", "operation": "equal", "right": "stock"},
        {"left": "subtype", "operation": "equal", "right": "common"},
        {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
        {"left": "close", "operation": "greater", "right": 0.1},
        {"left": "postmarket_change", "operation": "nempty"},
        {"left": "postmarket_volume", "operation": "greater", "right": 10000},
    ]

    if signal == "ta_mostactive":
        sort_by = "postmarket_volume"
    elif signal == "ta_unusualvolume":
        sort_by = "relative_volume_10d_calc"
        filters.append({"left": "relative_volume_10d_calc", "operation": "greater", "right": 1.2})
    elif signal == "ta_newhigh":
        sort_by = "postmarket_change"
        filters.append({"left": "postmarket_close", "operation": "egreater", "right": "price_52_week_high"})
    else:  # ta_topgainers
        sort_by = "postmarket_change"

    payload = {
        "filter": filters,
        "options": {"lang": "en"},
        "markets": ["america"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": [
            "name",
            "close",
            "postmarket_close",
            "postmarket_change",
            "postmarket_volume",
            "relative_volume_10d_calc",
            "price_52_week_high",
        ],
        "sort": {"sortBy": sort_by, "sortOrder": "desc"},
        "range": [0, limit * 2],
    }

    try:
        res = requests.post(url, json=payload, timeout=10)
        res.raise_for_status()
        data = res.json().get("data", [])

        stocks = []
        for row in data:
            d = row.get("d", [])
            if len(d) < 4:
                continue
            ticker = str(d[0])
            price = d[2] if d[2] is not None else d[1]
            chg = d[3]
            if price is None or chg is None:
                continue
            price_f = float(price)
            chg_f = float(chg)
            # تجاهل أسهم $0.00 أو النسب الوهمية
            if price_f < 0.1 or abs(chg_f) > 5000:
                continue
            stocks.append({
                "ticker": ticker,
                "price": round(price_f, 2),
                "change": f"+{chg_f:.2f}%" if chg_f >= 0 else f"{chg_f:.2f}%",
            })
            if len(stocks) >= limit:
                break
        return stocks
    except Exception:
        return []


def _get_qual_low_from_df(df, current_price: float, body_ratio: float = 0.55):
    """إيجاد قاع آخر شمعة صاعدة معتبرة (body / range >= body_ratio) مطابقة للسكربت"""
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
    """حساب مستويات Triple Power Pro (شهري M / أسبوعي W / يومي D) مع كاش ذكي"""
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
    """فتح واجهة المنصة مباشرة عند زيارة الرابط"""
    return FileResponse("index.html")


@app.get("/api/scanner")
def api_scanner(signal: str = "ta_topgainers", limit: int = 12):
    """جلب نفس قائمة الأسهم الدقيقة الموجودة في بوت التلغرام (Finviz أولاً)"""
    stocks, source = fetch_finviz(signal, limit=limit)
    if stocks:
        return {"signal": signal, "source": source, "stocks": stocks}

    if is_post_market():
        stocks = fetch_tv_postmarket(signal, limit=limit)
        if stocks:
            return {"signal": signal, "source": "tradingview_post", "stocks": stocks}

    return {"signal": signal, "source": source, "stocks": []}


@app.get("/api/stock/{ticker}")
def api_stock_details(ticker: str):
    """جلب بطاقة السهم: السعر اللحظي، آخر خبر مترجم، الشورت والتقسيمات، إفصاحات SEC"""
    t = ticker.upper().strip()
    info = get_stock_info_fallback(t) or {"ticker": t, "price": 0, "change": "0%", "volume": "-"}
    news = fetch_news(t)
    extra = fetch_short_and_splits(t)
    sec_summary, cik = fetch_sec(t)
    return {
        "info": info,
        "news": news,
        "short_line": extra["short_plain"],
        "splits_line": extra["splits_plain"],
        "sec_summary": sec_summary,
        "sec_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40",
        "tv_url": f"https://www.tradingview.com/chart/?symbol={t}",
    }


@app.get("/api/candles/{ticker}")
def api_candles(ticker: str, tf: str = "15m"):
    """جلب الشموع (شاملة الفوليوم) + الدعوم والمقاومات + RSI + Triple Power M/W/D"""
    t = ticker.upper().strip()

    # دعم فاصل الدقيقة مباشرة + باقي الفواصل من TF_CONFIG
    if tf == "1m":
        cfg = {"period": "1d", "interval": "1m", "bars": 120, "resample": None}
    else:
        cfg = TF_CONFIG.get(tf, TF_CONFIG["15m"])

    use_prepost = tf in ("1m", "15m", "2h")
    df = yf.Ticker(t).history(
        period=cfg["period"],
        interval=cfg["interval"],
        prepost=use_prepost,
    )
    if df is None or df.empty:
        return {"error": "لا توجد بيانات"}

    if cfg.get("resample"):
        df = df.resample(cfg["resample"]).agg({
            "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
        }).dropna()

    # تحديث السعر اللحظي الحقيقي (Pre/After-Hours)
    live_p, live_tag = fetch_true_prepost_price(t)
    if live_p is None:
        fh = fetch_finnhub_quote(t)
        if fh and fh.get("price"):
            live_p, live_tag = float(fh["price"]), "LIVE"

    if live_p is not None:
        df.iloc[-1, df.columns.get_loc("Close")] = live_p
        df.iloc[-1, df.columns.get_loc("High")] = max(float(df["High"].iloc[-1]), live_p)
        df.iloc[-1, df.columns.get_loc("Low")] = min(float(df["Low"].iloc[-1]), live_p)

    # حساب المؤشرات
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

    # الدعوم والمقاومات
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

    # حساب Triple Power (شهري / أسبوعي / يومي)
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

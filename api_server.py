import time
import numpy as np
import yfinance as yf
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

# استيراد الدوال الموجودة في كودك الحالي (غيّر اسم bot إذا كان ملفك باسم آخر)
from bot import (
    TF_CONFIG,
    compute_rsi,
    fetch_finviz,
    fetch_news,
    fetch_sec,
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


@app.get("/")
def serve_home():
    """فتح واجهة المنصة مباشرة عند زيارة الرابط"""
    return FileResponse("index.html")


@app.get("/api/scanner")
def api_scanner(signal: str = "ta_topgainers", limit: int = 12):
    """جلب قائمة الأسهم المتحركة لجدول المسح"""
    stocks, source = fetch_finviz(signal, limit=limit)
    return {"signal": signal, "source": source, "stocks": stocks}


@app.get("/api/stock/{ticker}")
def api_stock_details(ticker: str):
    """جلب بطاقة السهم: السعر اللحظي، آخر خبر مترجم، إفصاحات SEC"""
    t = ticker.upper().strip()
    info = get_stock_info_fallback(t) or {"ticker": t, "price": 0, "change": "0%", "volume": "-"}
    news = fetch_news(t)
    sec_summary, cik = fetch_sec(t)
    return {
        "info": info,
        "news": news,
        "sec_summary": sec_summary,
        "sec_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40",
        "tv_url": f"https://www.tradingview.com/chart/?symbol={t}",
    }


@app.get("/api/candles/{ticker}")
def api_candles(ticker: str, tf: str = "15m"):
    """جلب الشموع + خطوط الدعم والمقاومة + المؤشرات كـ JSON للشارت التفاعلي"""
    t = ticker.upper().strip()

    # دعم فاصل الدقيقة مباشرة + باقي الفواصل من TF_CONFIG
    if tf == "1m":
        cfg = {"period": "1d", "interval": "1m", "bars": 120, "resample": None}
    else:
        cfg = TF_CONFIG.get(tf, TF_CONFIG["15m"])

    # تفعيل شموع ما قبل وبعد السوق للفواصل اللحظية لمنع مطّ آخر شمعة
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

    # نفس منطق الدعوم والمقاومات من كودك الأصلي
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
        candles.append({
            "time": ts,
            "open": round(float(row["Open"]), 4),
            "high": round(float(row["High"]), 4),
            "low": round(float(row["Low"]), 4),
            "close": round(float(row["Close"]), 4),
        })
        ema9_line.append({"time": ts, "value": round(float(row["EMA9"]), 4)})
        ema20_line.append({"time": ts, "value": round(float(row["EMA20"]), 4)})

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
    }

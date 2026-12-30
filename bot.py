import os
import time
import threading
import requests
import cloudscraper
import yfinance as yf
from flask import Flask

# =========================================================
# الإعدادات ومتغيرات البيئة (Render / GitHub Secrets)
# =========================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SAHMK_API_KEY = os.getenv("SAHMK_API_KEY", "").strip()
FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "").strip()
MASSIVE_API_KEY = os.getenv("MASSIVE_API_KEY", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://chang-test.onrender.com").strip()

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
SAHMK_BASE_URL = "https://api.sahmk.sa/api/v1"
SAHMK_CACHE_TTL = 900  # 15 دقيقة لتوفير رصيد الباقة المجانية (100 طلب/يوم)

_sahmk_cache = {}
app = Flask(__name__)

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


def normalize_ticker(ticker):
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


# =========================================================
# دوال التلغرام الأساسية
# =========================================================
def tg_post(method, payload):
    if not BOT_TOKEN:
        return None
    try:
        r = requests.post(f"{TG_API}/{method}", json=payload, timeout=15)
        return r.json()
    except Exception as e:
        print(f"⚠️ TG {method} error: {e}", flush=True)
        return None


def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg_post("sendMessage", payload)


def edit_message(chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg_post("editMessageText", payload)


def answer_callback(callback_id, text=""):
    tg_post("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


# =========================================================
# دوال السوق السعودي (SAHMK API مع كاش 15 دقيقة)
# =========================================================
def _sahmk_headers():
    return {"X-API-Key": SAHMK_API_KEY}


def fetch_sahmk_quote(symbol):
    """جلب سعر سهم سعودي واحد مع كاش 15 دقيقة."""
    if not SAHMK_API_KEY:
        return None
    clean_sym = str(symbol).replace(".SR", "").upper().strip()
    cache_key = f"quote:{clean_sym}"
    now = time.time()

    if cache_key in _sahmk_cache and (now - _sahmk_cache[cache_key][0]) < SAHMK_CACHE_TTL:
        return _sahmk_cache[cache_key][1]

    try:
        r = requests.get(
            f"{SAHMK_BASE_URL}/quote/{clean_sym}/",
            headers=_sahmk_headers(),
            timeout=8,
        )
        if r.status_code == 200:
            d = r.json()
            price = float(d.get("price") or 0)
            chg_pct = float(d.get("change_percent") or 0)
            vol = int(d.get("volume") or 0)
            if price > 0:
                item = {
                    "ticker": f"{clean_sym}.SR",
                    "name": d.get("name") or d.get("name_en") or clean_sym,
                    "price": round(price, 2),
                    "change": f"{chg_pct:+.2f}%",
                    "volume": f"{vol:,}",
                    "sector": "السوق السعودي (تداول)",
                    "industry": "-",
                    "source": "SAHMK (كاش 15د)",
                }
                _sahmk_cache[cache_key] = (now, item)
                return item
        else:
            print(f"⚠️ SAHMK quote status {r.status_code} for {clean_sym}", flush=True)
    except Exception as e:
        print(f"⚠️ SAHMK quote error ({clean_sym}): {e}", flush=True)
    return None


def fetch_sahmk_scanner(signal="gainers", index="TASI", limit=10):
    """جلب قوائم تاسي/نمو (gainers | losers | volume) مع كاش 15 دقيقة."""
    if not SAHMK_API_KEY:
        return [], "SAHMK (غير مفعّل)"
    endpoint = signal if signal in ("gainers", "losers", "volume") else "gainers"
    cache_key = f"scan:{endpoint}:{index}"
    now = time.time()

    if cache_key in _sahmk_cache and (now - _sahmk_cache[cache_key][0]) < SAHMK_CACHE_TTL:
        return _sahmk_cache[cache_key][1], f"SAHMK ({index} - كاش)"

    try:
        r = requests.get(
            f"{SAHMK_BASE_URL}/market/{endpoint}/",
            params={"limit": limit, "index": index},
            headers=_sahmk_headers(),
            timeout=10,
        )
        if r.status_code == 200:
            raw = r.json()
            items = raw if isinstance(raw, list) else raw.get("results", raw.get("data", []))
            stocks = []
            for d in items[:limit]:
                sym = str(d.get("symbol", "")).strip()
                if not sym:
                    continue
                price = float(d.get("price") or 0)
                chg_pct = float(d.get("change_percent") or 0)
                vol = int(d.get("volume") or 0)
                stocks.append({
                    "ticker": f"{sym}.SR",
                    "name": d.get("name") or sym,
                    "price": round(price, 2),
                    "change": f"{chg_pct:+.2f}%",
                    "volume": f"{vol:,}",
                    "sector": index,
                    "industry": "-",
                })
            if stocks:
                _sahmk_cache[cache_key] = (now, stocks)
                return stocks, f"SAHMK ({index})"
    except Exception as e:
        print(f"⚠️ SAHMK scanner error ({endpoint}): {e}", flush=True)
    return [], "SAHMK"


# =========================================================
# دوال السوق الأمريكي (TradingView Scanner + Finviz Fallback)
# =========================================================
def fetch_tradingview_scanner(signal="gainers", limit=10):
    """جلب الأسهم الأمريكية النشطة/المرتفعة مجاناً من TradingView Scanner API."""
    sort_by = "change" if signal == "gainers" else "volume"
    payload = {
        "filter": [
            {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
            {"left": "close", "operation": "greater", "right": 1},
            {"left": "volume", "operation": "greater", "right": 500000},
        ],
        "options": {"lang": "en"},
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": ["name", "description", "close", "change", "volume", "sector"],
        "sort": {"sortBy": sort_by, "sortOrder": "desc"},
        "range": [0, limit],
    }
    try:
        r = requests.post("https://scanner.tradingview.com/america/scan", json=payload, timeout=10)
        if r.status_code == 200:
            data = r.json().get("data", [])
            stocks = []
            for row in data:
                d = row.get("d", [])
                if len(d) >= 6:
                    stocks.append({
                        "ticker": d[0],
                        "name": d[1] or d[0],
                        "price": round(float(d[2] or 0), 2),
                        "change": f"{float(d[3] or 0):+.2f}%",
                        "volume": f"{int(d[4] or 0):,}",
                        "sector": d[5] or "-",
                    })
            return stocks, "TradingView Scanner"
    except Exception as e:
        print(f"⚠️ TradingView Scanner error: {e}", flush=True)
    return [], "TradingView"


def fetch_yfinance_quote(ticker):
    """جلب سعر سهم أو مؤشر (أمريكي أو سعودي) من yfinance كبديل تلقائي."""
    try:
        t = yf.Ticker(ticker)
        hist = t.history(period="5d")
        if hist.empty or len(hist) == 0:
            return None
        last_close = float(hist["Close"].iloc[-1])
        prev_close = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else last_close
        chg_pct = ((last_close - prev_close) / prev_close * 100) if prev_close else 0.0
        vol = int(hist["Volume"].iloc[-1]) if "Volume" in hist else 0
        return {
            "ticker": ticker,
            "name": ticker,
            "price": round(last_close, 2),
            "change": f"{chg_pct:+.2f}%",
            "volume": f"{vol:,}",
            "sector": "تداول" if ticker.endswith(".SR") else "السوق الأمريكي/العالمي",
            "industry": "-",
            "source": "yfinance",
        }
    except Exception as e:
        print(f"⚠️ yfinance error ({ticker}): {e}", flush=True)
        return None


# =========================================================
# القوائم والواجهات في بوت التلغرام
# =========================================================
def main_menu_markup():
    return {
        "inline_keyboard": [
            [
                {"text": "🇺🇸 أعلى المرتفعين (US)", "callback_data": "us_gainers"},
                {"text": "🔥 الأعلى حجماً (US)", "callback_data": "us_volume"},
            ],
            [
                {"text": "🇸🇦 السوق السعودي (تاسي)", "callback_data": "sa_gainers"},
                {"text": "📊 نشاط تاسي (حجم)", "callback_data": "sa_volume"},
            ],
            [
                {"text": "📈 SPX", "callback_data": "q:SPX"},
                {"text": "📈 TASI", "callback_data": "q:TASI"},
                {"text": "🛢 OIL", "callback_data": "q:OIL"},
            ],
        ]
    }


def show_main_menu(chat_id, msg_id=None, edit=False):
    text = (
        "👋 <b>أهلاً بك في منصة رادار الأسواق</b>\n\n"
        "يمكنك اختيار قائمة من الأزرار أدناه، أو إرسال <b>رمز السهم/المؤشر</b> مباشرة مثل:\n"
        "• أمريكي / مؤشرات: <code>AAPL</code> • <code>NVDA</code> • <code>SPX</code> • <code>GOLD</code>\n"
        "• سعودي (تداول): <code>2222</code> • <code>1120</code> • <code>TASI</code> • <code>تاسي</code>"
    )
    if edit and msg_id:
        edit_message(chat_id, msg_id, text, reply_markup=main_menu_markup())
    else:
        send_message(chat_id, text, reply_markup=main_menu_markup())


def show_stock_card(chat_id, msg_id, ticker, edit=True):
    ticker = normalize_ticker(ticker)
    info = None

    # 1) إذا كان سهماً سعودياً، نجرب SAHMK أولاً (مع كاش 15 دقيقة)
    if ticker.endswith(".SR") and not ticker.startswith("^"):
        info = fetch_sahmk_quote(ticker)

    # 2) إذا لم تتوفر نتيجة (أو مؤشر أو أمريكي)، ننتقل إلى yfinance
    if not info:
        info = fetch_yfinance_quote(ticker)

    if not info:
        txt = f"⚠️ لم أتمكن من جلب بيانات الرمز <code>{ticker}</code> حالياً."
        kb = {"inline_keyboard": [[{"text": "🔙 القائمة الرئيسية", "callback_data": "menu"}]]}
        if edit and msg_id:
            edit_message(chat_id, msg_id, txt, reply_markup=kb)
        else:
            send_message(chat_id, txt, reply_markup=kb)
        return

    currency = "ر.س" if ticker.endswith(".SR") and not ticker.startswith("^") else "$"
    text = (
        f"📌 <b>{info['name']}</b> (<code>{info['ticker']}</code>)\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"💰 <b>السعر:</b> {info['price']} {currency}\n"
        f"📊 <b>التغير:</b> {info['change']}\n"
        f"📦 <b>الحجم:</b> {info['volume']}\n"
        f"🏷 <b>القطاع:</b> {info['sector']}\n"
        f"📡 <b>المصدر:</b> {info['source']}"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🔄 تحديث", "callback_data": f"q:{ticker}"}],
            [{"text": "🔙 القائمة الرئيسية", "callback_data": "menu"}],
        ]
    }
    if edit and msg_id:
        edit_message(chat_id, msg_id, text, reply_markup=kb)
    else:
        send_message(chat_id, text, reply_markup=kb)


def show_scanner_list(chat_id, msg_id, market="us", signal="gainers"):
    if market == "sa":
        stocks, src = fetch_sahmk_scanner(signal=signal, index="TASI", limit=10)
        title = "🇸🇦 الأكثر ارتفاعاً في تاسي" if signal == "gainers" else "🇸🇦 الأعلى حجماً في تاسي"
    else:
        stocks, src = fetch_tradingview_scanner(signal=signal, limit=10)
        title = "🇺🇸 الأكثر ارتفاعاً (US)" if signal == "gainers" else "🇺🇸 الأعلى حجماً (US)"

    if not stocks:
        txt = f"⚠️ لا توجد بيانات متاحة حالياً من {src}."
    else:
        lines = [f"<b>{title}</b>\n<i>المصدر: {src}</i>\n━━━━━━━━━━━━━━━━"]
        for s in stocks:
            lines.append(f"• <code>{s['ticker']}</code> | <b>{s['price']}</b> | {s['change']} | Vol: {s['volume']}")
        txt = "\n".join(lines)

    kb = {"inline_keyboard": [[{"text": "🔙 القائمة الرئيسية", "callback_data": "menu"}]]}
    edit_message(chat_id, msg_id, txt, reply_markup=kb)


# =========================================================
# حلقة استقبال الرسائل (Long Polling)
# =========================================================
def run_bot():
    if not BOT_TOKEN:
        print("❌ BOT_TOKEN is missing!", flush=True)
        return
    print("🤖 Bot polling started...", flush=True)
    offset = 0
    while True:
        try:
            r = requests.get(
                f"{TG_API}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35,
            )
            data = r.json()
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1

                # التعامل مع الأزرار (Callback Queries)
                if "callback_query" in upd:
                    cb = upd["callback_query"]
                    cb_id = cb["id"]
                    cb_data = cb.get("data", "")
                    chat_id = cb["message"]["chat"]["id"]
                    msg_id = cb["message"]["message_id"]
                    answer_callback(cb_id)

                    if cb_data == "menu":
                        show_main_menu(chat_id, msg_id, edit=True)
                    elif cb_data == "us_gainers":
                        show_scanner_list(chat_id, msg_id, market="us", signal="gainers")
                    elif cb_data == "us_volume":
                        show_scanner_list(chat_id, msg_id, market="us", signal="volume")
                    elif cb_data == "sa_gainers":
                        show_scanner_list(chat_id, msg_id, market="sa", signal="gainers")
                    elif cb_data == "sa_volume":
                        show_scanner_list(chat_id, msg_id, market="sa", signal="volume")
                    elif cb_data.startswith("q:"):
                        show_stock_card(chat_id, msg_id, cb_data[2:], edit=True)
                    continue

                # التعامل مع الرسائل النصية
                msg = upd.get("message")
                if not msg or "text" not in msg:
                    continue
                chat_id = msg["chat"]["id"]
                raw_txt = msg["text"].strip()

                if raw_txt in ("/start", "/menu", "القائمة"):
                    show_main_menu(chat_id, edit=False)
                elif raw_txt and (
                    raw_txt in INDEX_MAP
                    or raw_txt.upper() in INDEX_MAP
                    or (raw_txt.isdigit() and len(raw_txt) == 4)
                    or (
                        raw_txt.replace("^", "").replace(".", "").replace("=", "").isalnum()
                        and 1 <= len(raw_txt) <= 10
                    )
                ):
                    show_stock_card(chat_id, None, normalize_ticker(raw_txt), edit=False)
        except Exception as e:
            print(f"⚠️ Polling error: {e}", flush=True)
            time.sleep(3)


# =========================================================
# خادم Flask خفيف لإبقاء الخدمة حيّة على Render
# =========================================================
@app.route("/")
def home():
    return "OK - Bot is running", 200


if __name__ == "__main__":
    t = threading.Thread(target=run_bot, daemon=True)
    t.start()
    port = int(os.getenv("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

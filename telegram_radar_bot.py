import os
import time
import random
import html
from html.parser import HTMLParser
from datetime import datetime
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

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

session = requests.Session()
retry = Retry(total=3, backoff_factor=1, status_forcelist=[403, 429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retry))

_cik_cache = {}
_news_cache = {}
_sec_cache = {}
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
    if not text or text == "لايوجد" or not HAS_TRANSLATOR:
        return text or "لايوجد"
    try:
        return GoogleTranslator(source="auto", target="ar").translate(text).strip()
    except Exception:
        return text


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


def fetch_finviz(signal, limit=12):
    url = f"https://finviz.com/screener.ashx?v=111&s={signal}"
    res = session.get(url, headers=FINVIZ_HEADERS, timeout=15)
    res.raise_for_status()
    p = FinvizRowsParser()
    p.feed(res.text)
    stocks = []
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
            "rvol": str(row.get("revol") or row.get("rel_volume") or "-"),
            "sector": str(row.get("sector", "-")),
            "industry": str(row.get("industry", "-")),
        }
        _last_stocks_cache[t] = item
        stocks.append(item)
        if len(stocks) >= limit:
            break
    return stocks


def fetch_news(ticker):
    now = time.time()
    if ticker in _news_cache and now - _news_cache[ticker][0] < 900:
        return _news_cache[ticker][1]
    news = "لا يوجد خبر حديث"
    try:
        res = session.get(f"https://finviz.com/quote.ashx?t={ticker}", headers=FINVIZ_HEADERS, timeout=10)
        if res.status_code == 200:
            p = FinvizNewsParser()
            p.feed(res.text)
            if p.headlines:
                h = p.headlines[0]
                if len(h) > 95:
                    h = h[:92] + "..."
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
                forms, dates = rec.get("form", []), rec.get("filingDate", [])
                for i in range(min(3, len(forms))):
                    lines.append(f"• <b>{html.escape(forms[i])}</b> — <code>{dates[i]}</code>")
        except Exception:
            pass
    summary = "\n".join(lines) if lines else "• لا توجد إفصاحات حديثة"
    out = (summary, cik or ticker)
    _sec_cache[ticker] = (now, out)
    return out


# --- واجهات تلغرام التفاعلية ---
def tg_post(method, payload):
    try:
        resp = requests.post(f"{TG_API}/{method}", json=payload, timeout=15).json()
        if not resp.get("ok"):
            print(f"⚠️ TG API Error ({method}): {resp}", flush=True)
        return resp
    except Exception as e:
        print(f"⚠️ TG Connection Error ({method}): {e}", flush=True)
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
        ]
    }


def show_signal_list(chat_id, message_id, sig_code, edit=True):
    titles = {
        "ta_topgainers": "📈 أعلى المرتفعين (Top Gainers)",
        "ta_newhigh": "🚀 قمم جديدة (New High)",
        "ta_mostactive": "🔥 الأكثر نشاطاً (Most Active)",
        "ta_unusualvolume": "📊 حجم غير اعتيادي (Unusual Volume)",
    }
    stocks = fetch_finviz(sig_code, limit=10)
    sa_time = datetime.now(pytz.timezone("Asia/Riyadh")).strftime("%I:%M %p")

    if not stocks:
        text = f"{titles.get(sig_code, sig_code)}\n\nلا توجد أسهم مطابقة حالياً."
        kb = {"inline_keyboard": [[{"text": "🔙 القائمة الرئيسية", "callback_data": "menu"}]]}
    else:
        text = (
            f"<b>{titles.get(sig_code, sig_code)}</b>\n"
            f"⏱️ آخر تحديث: <code>{sa_time}</code>\n\n"
            f"اضغط على أي سهم لعرض التفاصيل والإفصاحات:"
        )
        buttons = []
        row = []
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
    if edit:
        payload["message_id"] = message_id
        tg_post("editMessageText", payload)
    else:
        tg_post("sendMessage", payload)


def show_stock_card(chat_id, message_id, ticker, back_sig):
    s = _last_stocks_cache.get(ticker)
    news = fetch_news(ticker)
    sec_summary, cik = fetch_sec(ticker)
    tv_url = f"https://www.tradingview.com/chart/?symbol={ticker}"
    sec_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&count=40"

    price_line = f"💵 <code>${s['price']:.2f}</code> · 📈 <code>{html.escape(s['change'])}</code>" if s else ""
    vol_line = f"📊 الحجم: <code>{html.escape(s['volume'])}</code> · 🔥 النسبي: <code>{html.escape(s['rvol'])}</code>" if s else ""
    sec_line = f"🏭 {html.escape(s['sector'])} / {html.escape(s['industry'])}" if s else ""

    text = (
        f"🔹 <b>{html.escape(ticker)}</b>\n"
        f"{price_line}\n{vol_line}\n{sec_line}\n\n"
        f"📰 <b>آخر خبر:</b>\n{html.escape(news)}\n\n"
        f"📄 <b>آخر إفصاحات SEC:</b>\n{sec_summary}\n\n"
        f"⚠️ <i>تحليل فني فقط، ليست توصية شراء أو بيع.</i>"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📈 شارت TradingView", "url": tv_url},
                {"text": "🏛️ صفحة SEC", "url": sec_url},
            ],
            [
                {"text": "🔙 رجوع للقائمة", "callback_data": f"sig:{back_sig}"},
                {"text": "🏠 الرئيسية", "callback_data": "menu"},
            ],
        ]
    }
    tg_post("editMessageText", {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": kb,
    })


def run_bot():
    print("🤖 جاري تشغيل بوت رادار الأسهم التفاعلي...", flush=True)

    # حذف أي Webhook قديم يمنع getUpdates
    tg_post("deleteWebhook", {"drop_pending_updates": False})

    # إرسال لوحة الأزرار تلقائياً فور التشغيل
    if CHAT_ID:
        print(f"📤 جاري إرسال لوحة التحكم إلى CHAT_ID: {CHAT_ID}", flush=True)
        tg_post("sendMessage", {
            "chat_id": CHAT_ID,
            "text": "🟢 <b>تم تشغيل بوت الرادار التفاعلي بنجاح!</b>\n\nاختر الإشارة المطلوبة لجلب الأسهم الحية الآن:",
            "parse_mode": "HTML",
            "reply_markup": main_menu_keyboard(),
        })
    else:
        print("⚠️ تنبيه: لم يتم العثور على CHAT_ID، سيتم انتظار أمر /start منك.", flush=True)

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

                # أوامر نصية مثل /start
                if "message" in upd:
                    msg = upd["message"]
                    chat_id = msg["chat"]["id"]
                    txt = (msg.get("text") or "").strip().lower()
                    print(f"📩 رسالة واردة من {chat_id}: {txt}", flush=True)
                    if txt in {"/start", "/radar", "رادار", "ابدأ"}:
                        tg_post("sendMessage", {
                            "chat_id": chat_id,
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي</b>\n\nاختر الإشارة المطلوبة لجلب الأسهم الحية الآن:",
                            "parse_mode": "HTML",
                            "reply_markup": main_menu_keyboard(),
                        })

                # ضغطات الأزرار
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
                            "text": "🚀 <b>رادار الأسهم الذهبي التفاعلي</b>\n\nاختر الإشارة المطلوبة:",
                            "parse_mode": "HTML",
                            "reply_markup": main_menu_keyboard(),
                        })
                    elif data.startswith("sig:"):
                        sig_code = data.split(":", 1)[1]
                        show_signal_list(chat_id, msg_id, sig_code, edit=True)
                    elif data.startswith("stk:"):
                        _, ticker, back_sig = data.split(":", 2)
                        show_stock_card(chat_id, msg_id, ticker, back_sig)
        except Exception as e:
            print(f"⚠️ خطأ في حلقة البوت: {e}", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    run_bot()

"""
إضافات رادار الأسهم: فحص سريع للاختراقات + تقرير السهم + حفظ الخطط.
يعمل 24/7 للرد على أوامر التقارير حتى عند إغلاق السوق.
"""
import html
import io
import json
import math
import os
import re
import shutil
import signal
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

FAST_POLL_SECONDS = int(os.getenv("FAST_POLL_SECONDS", "5"))
FAST_NEAR_PCT = float(os.getenv("FAST_NEAR_PCT", "3.0"))
FAST_MAX_TICKERS = int(os.getenv("FAST_MAX_TICKERS", "10"))
FAST_CONFIRM_TICKS = int(os.getenv("FAST_CONFIRM_TICKS", "2"))

bot = None          # وحدة main.py
_state = None       # نفس قاموس الحالة المستخدم في main.py
_last_tick = 0.0
_busy = False
_backoff_until = 0.0
_prices, _armed, _ticks = {}, {}, {}


def _make_session(retry):
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    s.mount("https://", adapter)
    return s


# اتصال دائم (keep-alive). لا نعيد POST بعد الإرسال حتى لا تتكرر الرسائل
net = _make_session(Retry(total=3, connect=3, read=0, status=0, backoff_factor=0.5,
                           raise_on_status=False, respect_retry_after_header=False))
yahoo = _make_session(Retry(total=1, backoff_factor=0.3, status=0,
                            raise_on_status=False, respect_retry_after_header=False))
yahoo.headers.update({"User-Agent": "Mozilla/5.0"})


# ---------------------------------------------------------------------------
# فحص الاختراقات السريع
# ---------------------------------------------------------------------------

def quick_price(ticker):
    """آخر سعر من شموع الدقيقة؛ يتجاهل البيانات الأقدم من 3 دقائق."""
    global _backoff_until
    r = yahoo.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(ticker)}",
        params={"interval": "1m", "range": "1d", "includePrePost": "true"},
        timeout=4,
    )
    if r.status_code == 429:
        _backoff_until = time.time() + 60
        return None
    r.raise_for_status()
    data = r.json()["chart"]["result"][0]
    pairs = zip(data.get("timestamp") or [], data["indicators"]["quote"][0].get("close") or [])
    for stamp, close in reversed(list(pairs)):
        if close:
            return float(close) if time.time() - stamp <= 180 else None
    return None


def check_breakouts():
    session_key, _ = bot.get_market_session_and_name()
    if not session_key or time.time() < _backoff_until:
        return
    stocks = _state.get("stocks", {})
    done = _state.setdefault("fast_alerted", {})
    watch = []
    for key, rec in list(stocks.items()):
        session, _, ticker = key.partition(":")
        entry = float(rec.get("entry_price") or 0)
        if session != session_key or entry <= 0:
            continue
        if rec.get("stage") not in ("EARLY_PLAN", "RETEST_BELOW"):
            continue
        if f"{key}:{entry:.4f}" in done:
            continue
        last = _prices.get(key, float(rec.get("price") or 0))
        distance = abs(last - entry) / entry * 100
        if distance <= FAST_NEAR_PCT:
            watch.append((distance, key, ticker, entry))

    for _, key, ticker, entry in sorted(watch)[:FAST_MAX_TICKERS]:
        try:
            price = quick_price(ticker)
        except Exception as exc:
            print(f"⚠️ فحص سريع {ticker}: {type(exc).__name__}")
            continue
        if price is None:
            continue
        _prices[key] = price
        # إشارة فقط عند العبور من أسفل المستوى إلى أعلاه
        if price < entry:
            _armed[key] = True
            _ticks[key] = 0
            continue
        if not (_armed.get(key) or stocks[key].get("price", entry) < entry):
            continue
        _ticks[key] = _ticks.get(key, 0) + 1
        if _ticks[key] >= FAST_CONFIRM_TICKS:
            send_breakout(key, ticker, price, entry)


def send_breakout(key, ticker, price, entry):
    rec = _state["stocks"][key]
    lines = [
        f"✅ <b>اختراق</b> · <b>{html.escape(ticker)}</b>",
        f"💵 السعر: <code>${price:.2f}</code> · المستوى: <code>${entry:.2f}</code>",
        f"🛑 الوقف: <code>${float(rec['stop_price']):.2f}</code>",
        "🎯 " + " · ".join(f"<code>${float(rec[t]):.2f}</code>" for t in ("t1", "t2", "t3")),
        "<i>فحص سريع، قد تتأخر البيانات. ليست توصية.</i>",
    ]
    if bot.send_telegram_message("\n".join(lines)):
        _state["fast_alerted"][f"{key}:{entry:.4f}"] = time.time()
        rec.update(stage="CONFIRMED_BREAKOUT", price=price, last_alert_ts=time.time(),
                   alert_no=int(rec.get("alert_no", 0)) + 1,
                   high_since_entry=max(price, float(rec.get("high_since_entry") or price)))
        bot.save_state(_state)


# ---------------------------------------------------------------------------
# تقرير السهم
# ---------------------------------------------------------------------------

def _pct(now, then):
    return f"{(now - then) / then * 100:+.1f}%" if then else "غير متاح"


def _zones(daily, price):
    """مناطق من قمم وقيعان يومية محورية، بسماكة ربع ATR."""
    h, l, c = daily["High"], daily["Low"], daily["Close"].shift()
    tr = (h - l).combine((h - c).abs(), max).combine((l - c).abs(), max)
    band = float(tr.tail(14).mean()) * 0.25
    pivots = []
    for i in range(3, len(daily) - 3):
        if l.iloc[i] == l.iloc[i - 3:i + 4].min():
            pivots.append(float(l.iloc[i]))
        if h.iloc[i] == h.iloc[i - 3:i + 4].max():
            pivots.append(float(h.iloc[i]))

    def pick(levels):
        out = []
        for x in levels:
            if all(abs(x - y) > band * 2 for y in out):
                out.append(x)
        return [(max(x - band, 0), x + band) for x in out[:2]]

    demand = pick(sorted((x for x in pivots if x < price), reverse=True))
    supply = pick(sorted(x for x in pivots if x > price))
    return demand, supply


def _news(tk, daily):
    out = []
    for item in (tk.news or [])[:3]:
        content = item.get("content") or item
        title = content.get("title")
        if not title:
            continue
        try:
            if content.get("pubDate"):
                when = datetime.fromisoformat(content["pubDate"].replace("Z", "+00:00"))
            else:
                when = datetime.fromtimestamp(item["providerPublishTime"], timezone.utc)
            when = when.astimezone(bot.NY)
        except Exception:
            when = None
        reaction = ""
        if when:
            after = [i for i, d in enumerate(daily.index)
                     if d.date() > when.date() or (d.date() == when.date() and when.hour < 9)]
            if after and after[0] > 0:
                base = float(daily["Close"].iloc[after[0] - 1])
                reaction = f" · تغير الإغلاق منذ ما قبل الخبر {_pct(float(daily['Close'].iloc[-1]), base)}"
        date_text = when.strftime("%Y-%m-%d") if when else "بدون تاريخ"
        out.append(f"• {html.escape(bot.translate_to_arabic(title[:180]))} "
                   f"({date_text}{reaction})")
    return out


def _chart(ticker, daily, demand, supply):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    data = daily.tail(126)
    fig, ax = plt.subplots(figsize=(10, 6), dpi=130)
    for x, (_, r) in enumerate(data.iterrows()):
        color = "#22c55e" if r["Close"] >= r["Open"] else "#ef4444"
        ax.vlines(x, r["Low"], r["High"], color=color, linewidth=1)
        ax.vlines(x, min(r["Open"], r["Close"]), max(r["Open"], r["Close"]),
                  color=color, linewidth=4)
    for zones, color, label in ((demand, "#22c55e", "Demand"), (supply, "#ef4444", "Supply")):
        for i, (low, high) in enumerate(zones):
            ax.axhspan(low, high, color=color, alpha=0.18, label=label if i == 0 else None)
    step = max(len(data) // 6, 1)
    ax.set_xticks(range(0, len(data), step))
    ax.set_xticklabels([d.strftime("%d %b") for d in data.index[::step]])
    ax.set_title(f"{ticker} - Daily (6M)")
    if demand or supply:
        ax.legend(loc="upper left")
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", bbox_inches="tight")
    plt.close(fig)
    return buffer.getvalue()


def _numbers(text):
    return {float(x) for x in re.findall(r"\d+(?:\.\d+)?", text.replace(",", ""))}


def _ai_reading(facts):
    """يُرفض رد الذكاء الاصطناعي إذا احتوى رقماً غير موجود في البيانات."""
    if not (bot.ENABLE_AI_ANALYSIS and bot.GEMINI_API_KEY):
        return None
    prompt = (
        "اشرح بالعربي وبلغة واضحة في 5 إلى 8 أسطر المخاطر والسيناريوهات لهذا السهم "
        "اعتماداً على البيانات أدناه فقط. لا تحسب ولا تقرّب ولا تخترع أي رقم، "
        "ولا ترقّم الأسطر. اذكر أنها ليست توصية.\n\n" + facts
    )
    config = {"temperature": 0.2, "maxOutputTokens": 900}
    if "2.5-flash" in bot.GEMINI_MODEL:
        config["thinkingConfig"] = {"thinkingBudget": 0}
    try:
        r = net.post(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{bot.GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": bot.GEMINI_API_KEY},
            json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config},
            timeout=25,
        )
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = "\n".join(p.get("text", "") for p in parts).strip()
    except Exception as exc:
        print(f"⚠️ Gemini تقرير: {type(exc).__name__}")
        return None
    allowed = _numbers(facts) | {1.0, 2.0, 3.0, 100.0}
    if not text or not (_numbers(text) <= allowed):
        return None
    return html.escape(text)


def _send_long(lines):
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 3800:
            bot.send_telegram_message(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        bot.send_telegram_message(chunk)


def send_report(ticker):
    bot.send_telegram_message(f"⏳ جاري إعداد تقرير <b>{ticker}</b>…")
    try:
        import yfinance as yf
        tk = yf.Ticker(ticker)
        daily = tk.history(period="1y", interval="1d", auto_adjust=False)
        daily = daily.dropna(subset=["Close"])
        if len(daily) < 2:
            bot.send_telegram_message(f"❌ لا توجد بيانات كافية لـ {ticker}")
            return
        minute = tk.history(period="1d", interval="1m", prepost=True, auto_adjust=False)
        close = daily["Close"]
        price = float(minute["Close"].dropna().iloc[-1]) if len(minute) else float(close.iloc[-1])
        today = datetime.now(bot.NY).date()
        prev = float(close.iloc[-2] if daily.index[-1].date() == today else close.iloc[-1])

        head = [
            f"🤖 <b>تقرير السهم · {ticker}</b>",
            f"💵 السعر: <code>${price:.2f}</code> · الحركة: <code>{_pct(price, prev)}</code>",
            f"📊 حجم آخر جلسة ({daily.index[-1]:%Y-%m-%d}): <code>{int(daily['Volume'].iloc[-1]):,}</code>"
            f" · متوسط 20 يوماً: <code>{int(daily['Volume'].tail(20).mean()):,}</code>",
        ]
        perf = []
        if len(minute):
            older = minute[minute.index <= minute.index[-1] - timedelta(hours=1)]
            if len(older):
                perf.append(f"ساعة {_pct(price, float(older['Close'].iloc[-1]))}")
        for label, bars in (("يوم", 1), ("أسبوع", 5), ("شهر", 21),
                            ("3 أشهر", 63), ("6 أشهر", 126), ("سنة", 250)):
            if label == "يوم":
                perf.append(f"يوم {_pct(price, prev)}")
            elif len(close) > bars:
                perf.append(f"{label} {_pct(price, float(close.iloc[-1 - bars]))}")
        head.append("⏱️ الأداء: " + " · ".join(perf))

        demand, supply = _zones(daily, price)
        fmt = lambda z: " | ".join(f"${a:.2f}-${b:.2f}" for a, b in z) or "لا توجد"
        head += [
            f"🟢 طلب: <code>{fmt(demand)}</code>",
            f"🔴 عرض: <code>{fmt(supply)}</code>",
            f"📌 أعلى/أدنى سنة: <code>${daily['High'].max():.2f}</code> / "
            f"<code>${daily['Low'].min():.2f}</code>",
        ]

        recent_split = bot.fetch_recent_reverse_split(ticker) if hasattr(bot, "fetch_recent_reverse_split") else None
        if recent_split:
            head.extend([
                "\n🔴 <b>تحذير: تقسيم عكسي حديث</b>",
                f"📊 {html.escape(recent_split['ratio_text'])}",
                f"📅 تاريخ التقسيم: <code>{recent_split['date_str']}</code>",
                f"⏳ عدد الأيام منذ التقسيم: <code>{recent_split['days_ago']}</code>",
            ])

        try:
            news = _news(tk, daily)
        except Exception:
            news = []
        head.append("\n📰 <b>آخر الأخبار:</b>")
        head += news or ["لا توجد أخبار متاحة"]

        try:
            info = tk.info or {}
        except Exception:
            info = {}
        f_val = bot.to_float(info.get("floatShares"))
        f_valid = f_val is not None and not math.isnan(f_val) and f_val > 0
        head.append(f"\n🌊 الفلوت: <code>{f'{int(f_val):,}' if f_valid else 'غير متاح'}</code>")
        intel = bot.build_free_intelligence_section(ticker, bot.get_sec_cik_only(ticker))

        facts = re.sub(r"<[^>]+>", "", "\n".join(head + intel))
        reading = _ai_reading(facts)
        tail = ["\n🤖 <b>قراءة بالذكاء الاصطناعي:</b>",
                reading or "غير متاحة حالياً (الأرقام أعلاه من بيانات السوق)."]

        _send_long(head + intel + tail)
        try:
            net.post(
                f"https://api.telegram.org/bot{bot.BOT_TOKEN}/sendPhoto",
                data={"chat_id": bot.CHAT_ID, "caption": f"📈 {ticker}"},
                files={"photo": ("chart.png", _chart(ticker, daily, demand, supply), "image/png")},
                timeout=30,
            ).raise_for_status()
        except Exception as exc:
            print(f"⚠️ شارت {ticker}: {type(exc).__name__}")
    except Exception as exc:
        print(f"⚠️ تقرير {ticker}: {exc}")
        bot.send_telegram_message(f"❌ تعذر إعداد تقرير {ticker}")


def check_commands():
    """يستقبل الرمز من نفس المحادثة المحددة في CHAT_ID فقط (يعمل 24/7 حتى لو السوق مغلق)."""
    if not bot.BOT_TOKEN or not bot.CHAT_ID:
        return
    try:
        r = net.get(
            f"https://api.telegram.org/bot{bot.BOT_TOKEN}/getUpdates",
            params={"offset": _state.get("tg_offset", 0), "timeout": 0}, timeout=8,
        )
        updates = r.json().get("result") or []
    except Exception as exc:
        print(f"⚠️ getUpdates: {type(exc).__name__}")
        return
    for update in updates:
        _state["tg_offset"] = update["update_id"] + 1
        msg = update.get("message") or update.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if bot.CHAT_ID not in (str(chat.get("id")), "@" + str(chat.get("username"))):
            continue
        if time.time() - msg.get("date", 0) > 600:
            continue
        match = re.fullmatch(
            r"(?:/report(?:@\w+)?\s+)?\$?([A-Za-z]{1,5}(?:[.-][A-Za-z])?)",
            (msg.get("text") or "").strip(),
        )
        if match:
            bot.save_state(_state)
            send_report(match.group(1).upper().replace(".", "-"))


# ---------------------------------------------------------------------------
# الربط مع main.py
# ---------------------------------------------------------------------------

def tick():
    global _last_tick, _busy
    if _state is None or _busy or time.time() - _last_tick < FAST_POLL_SECONDS:
        return
    _busy = True
    try:
        check_breakouts()
        check_commands()
    except Exception as exc:
        print(f"⚠️ الإضافات: {exc}")
    finally:
        _last_tick = time.time()
        _busy = False


class _Time:
    """يستغل فترات انتظار main.py (سواء السوق مفتوح أو مغلق) للفحص السريع والرد على الأوامر."""
    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, seconds):
        if seconds < FAST_POLL_SECONDS or _busy:
            return time.sleep(seconds)
        end = time.time() + seconds
        while time.time() < end:
            tick()
            time.sleep(max(0, min(1, end - time.time())))


def install(main_module):
    global bot
    bot = main_module
    load, save = bot.load_state, bot.save_state
    backup = bot.STATE_FILE + ".bak"

    def read_json(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def load_state():
        global _state
        raw = read_json(bot.STATE_FILE)
        if raw is None and read_json(backup) is not None:
            shutil.copy(backup, bot.STATE_FILE)
            raw = read_json(backup)
        _state = load()
        for key in ("fast_alerted", "tg_offset"):
            if raw and key in raw:
                _state[key] = raw[key]
        return _state

    def save_state(state):
        save(state)
        if read_json(bot.STATE_FILE) is not None:
            shutil.copy(bot.STATE_FILE, backup)

    def stop(*_):
        raise KeyboardInterrupt

    bot.load_state, bot.save_state = load_state, save_state
    bot.requests = net
    bot.time = _Time()
    signal.signal(signal.SIGTERM, stop)

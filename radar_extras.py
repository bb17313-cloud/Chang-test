"""
إضافات رادار الأسهم: فحص سريع للاختراقات + تقرير السهم الشامل + حفظ الخطط.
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
_tr_cache = {}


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
# مترجم عربي مدمج (يعمل حتى بدون تثبيت deep-translator)
# ---------------------------------------------------------------------------

def _has_arabic(text):
    return bool(re.search(r"[\u0600-\u06FF]", str(text or "")))


def _translate_ar(text):
    """ترجمة مضمونة إلى العربية باستخدام deep-translator أو Google API العام."""
    text = str(text or "").strip()
    if not text or text in {"لايوجد", "لا يوجد خبر جديد اليوم"} or _has_arabic(text):
        return text or "لا يوجد خبر جديد اليوم"

    if text in _tr_cache:
        return _tr_cache[text]

    # 1. المحاولة عبر دالة main.py إذا كانت deep-translator مثبتة
    if getattr(bot, "HAS_TRANSLATOR", False):
        try:
            res = bot.translate_to_arabic(text)
            if res and _has_arabic(res):
                _tr_cache[text] = res
                return res
        except Exception:
            pass

    # 2. المترجم الاحتياطي المباشر عبر requests (لا يحتاج أي مكتبة إضافية)
    try:
        r = net.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "ar",
                "dt": "t",
                "q": text,
            },
            timeout=10,
        )
        if r.status_code == 200:
            data = r.json()
            translated = "".join(
                seg[0] for seg in (data[0] or []) if seg and seg[0]
            ).strip()
            if translated:
                _tr_cache[text] = translated
                return translated
    except Exception as exc:
        print(f"⚠️ تعذر الترجمة المباشرة: {type(exc).__name__}")

    return text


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
# أدوات التحليل الفني وسلوك السعر والبيانات الأساسية للتقرير
# ---------------------------------------------------------------------------

def _pct(now, then):
    return f"{(now - then) / then * 100:+.1f}%" if then else "غير متاح"


def _fmt_p(val):
    if val is None:
        return "غير متاح"
    return f"${val:.4f}" if val < 1 else f"${val:.2f}"


def _zones(daily, price):
    """مناطق الطلب والعرض المحورية بسماكة ربع ATR."""
    h, l, c = daily["High"], daily["Low"], daily["Close"].shift()
    tr = (h - l).combine((h - c).abs(), max).combine((l - c).abs(), max)
    atr = float(tr.tail(14).mean())
    band = atr * 0.25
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
    return demand, supply, atr


def _build_trade_plan(daily, minute, price, demand, supply, atr):
    """حساب مستويات الدخول، 4 أهداف + امتداد، و3 مستويات وقف خسارة."""
    atr = atr if (atr and atr > 0) else price * 0.04

    if len(demand) >= 2:
        sup_1 = round((demand[0][0] + demand[0][1]) / 2, 2)
        sup_strong = round((demand[1][0] + demand[1][1]) / 2, 2)
    elif len(demand) == 1:
        sup_1 = round((demand[0][0] + demand[0][1]) / 2, 2)
        sup_strong = round(max(sup_1 - atr * 1.2, daily["Low"].tail(30).min()), 2)
    else:
        sup_1 = round(max(price - atr * 0.8, daily["Low"].tail(10).min()), 2)
        sup_strong = round(max(price - atr * 1.8, daily["Low"].tail(30).min()), 2)

    recent_high = float(daily["High"].tail(10).max())
    if len(minute) > 0:
        recent_high = max(recent_high, float(minute["High"].max()))
    if supply:
        breakout = round(supply[0][1], 2)
    else:
        breakout = round(max(recent_high, price * 1.015), 2)

    base = max(price, breakout)
    t1 = round(base + atr * 1.0, 2)
    t2 = round(base + atr * 2.0, 2)
    t3 = round(base + atr * 3.2, 2)
    t4 = round(base + atr * 4.5, 2)
    t_ext = round(base + atr * 6.0, 2)

    stop_1 = round(max(sup_1 * 0.99, price - atr * 1.0), 2)
    stop_2 = round(max(sup_strong * 0.985, price - atr * 1.8), 2)
    stop_3 = round(max(sup_strong * 0.94, price - atr * 2.7), 2)

    if stop_1 >= price:
        stop_1 = round(price * 0.96, 2)
    if stop_2 >= stop_1:
        stop_2 = round(stop_1 * 0.96, 2)
    if stop_3 >= stop_2:
        stop_3 = round(stop_2 * 0.95, 2)

    return {
        "sup_1": sup_1,
        "sup_strong": sup_strong,
        "breakout": breakout,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "t4": t4,
        "t_ext": t_ext,
        "stop_1": stop_1,
        "stop_2": stop_2,
        "stop_3": stop_3,
    }


def _detect_gaps(daily, hourly):
    """فحص الفجوات السعرية (Gaps) على الفريم اليومي وفريم الساعة."""
    gaps = []
    if len(daily) >= 3:
        for i in range(max(1, len(daily) - 15), len(daily)):
            prev_h = float(daily["High"].iloc[i - 1])
            prev_l = float(daily["Low"].iloc[i - 1])
            cur_l = float(daily["Low"].iloc[i])
            cur_h = float(daily["High"].iloc[i])
            dt = daily.index[i].strftime("%Y-%m-%d")
            if cur_l > prev_h * 1.005:
                gaps.append(f"فجوة صاعدة يومية ({dt}): {_fmt_p(prev_h)} - {_fmt_p(cur_l)}")
            elif cur_h < prev_l * 0.995:
                gaps.append(f"فجوة هابطة يومية ({dt}): {_fmt_p(cur_h)} - {_fmt_p(prev_l)}")

    if hourly is not None and len(hourly) >= 3:
        for i in range(max(1, len(hourly) - 20), len(hourly)):
            prev_h = float(hourly["High"].iloc[i - 1])
            prev_l = float(hourly["Low"].iloc[i - 1])
            cur_l = float(hourly["Low"].iloc[i])
            cur_h = float(hourly["High"].iloc[i])
            if cur_l > prev_h * 1.006:
                gaps.append(f"فجوة صاعدة (1H): {_fmt_p(prev_h)} - {_fmt_p(cur_l)}")
                break
            elif cur_h < prev_l * 0.994:
                gaps.append(f"فجوة هابطة (1H): {_fmt_p(cur_h)} - {_fmt_p(prev_l)}")
                break

    return gaps[-3:] if gaps else ["لا توجد فجوات سعرية واضحة على الفريمات المفحوصة"]


def _get_insider_and_sec_details(ticker):
    """جلب أحدث إفصاحات SEC وصفقات المطلعين (Form 4) وإشارات التخفيف/الورنتس."""
    cik = bot.get_sec_cik_only(ticker)
    if not cik:
        return {
            "insiders": ["• غير متاح (لا يوجد رقم CIK مسجل في SEC)"],
            "filings": ["• لا توجد إفصاحات متاحة"],
            "dilution": "غير متاح",
        }
    sec = bot.fetch_sec_filings(ticker, cik=cik, lookback_days=180)
    filings = sec.get("filings") or []
    flags = sec.get("dilution_flags") or []

    insiders = []
    recent_forms = []
    for row in filings:
        form = str(row.get("form", "")).upper()
        dt = row.get("date", "")
        label = row.get("label", "")
        url = row.get("url", "")
        title = f"{form} · {dt} · {label}"
        link = f'<a href="{url}">{html.escape(title)}</a>' if url else html.escape(title)
        if form in {"4", "4/A", "3", "5", "144"}:
            insiders.append(f"• {link}")
        if len(recent_forms) < 4:
            recent_forms.append(f"• {link}")

    if not insiders:
        insiders = ["• لا توجد صفقات مطلعين (Form 4 / 144) مسجلة خلال آخر 6 أشهر"]

    if flags:
        flag_titles = [f"{r['form']} ({r['date']})" for r in flags[:3]]
        dilution = "⚠️ توجد نماذج تسجيل/إصدار أوراق مالية حديثة: " + " ، ".join(flag_titles)
    else:
        dilution = "✅ لم يُعثر على نماذج طرح أو تسجيل أوراق مالية/ورنتس حديثة"

    return {
        "insiders": insiders[:3],
        "filings": recent_forms or ["• لا توجد إفصاحات حديثة"],
        "dilution": dilution,
    }


def _news_arabic(tk, daily, ticker):
    """جلب آخر الأخبار وترجمتها للعربية دائماً."""
    out = []
    seen_titles = set()

    for item in (tk.news or [])[:4]:
        content = item.get("content") or item
        title = (content.get("title") or "").strip()
        if not title or title.lower() in seen_titles:
            continue
        seen_titles.add(title.lower())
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
                reaction = f" · الأثر {_pct(float(daily['Close'].iloc[-1]), base)}"

        ar_title = _translate_ar(title[:220])
        date_text = when.strftime("%Y-%m-%d") if when else "حديث"
        out.append(f"• {html.escape(ar_title)} ({date_text}{reaction})")

    try:
        fv_news = bot.fetch_stock_news(ticker)
        if fv_news and fv_news != "لا يوجد خبر جديد اليوم":
            fv_ar = _translate_ar(fv_news)
            out.insert(0, f"• {html.escape(fv_ar)} (خبر اليوم)")
    except Exception:
        pass

    return out[:4]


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


def _ai_reading_with_search(ticker, facts):
    """قراءة تحليلية بالذكاء الاصطناعي مع تفعيل البحث في جوجل عن المحفزات والأخبار."""
    if not (bot.ENABLE_AI_ANALYSIS and bot.GEMINI_API_KEY):
        return None

    prompt = (
        f"أنت محلل أسهم أمريكية خبير. حلل السهم {ticker} باللغة العربية في 6 إلى 9 أسطر مركزة "
        "اعتماداً على البيانات المرفقة أدناه ونتائج بحث جوجل الحية فقط. "
        "ابحث في جوجل عن أحدث أخبار السهم، المحفزات القادمة (Forward Catalysts / Earnings / Guidance)، "
        "وأي إصدارات أو تمويل أو إدراجات أخرى في البورصات. "
        "لا تخترع أرقاماً سعرية من عندك والتزم بالمستويات المذكورة في البيانات. "
        "اذكر في النهاية أنها قراءة تحليلية وليست توصية استثمارية.\n\n" + facts
    )

    config = {"temperature": 0.2, "maxOutputTokens": 1000}
    if "2.5-flash" in bot.GEMINI_MODEL:
        config["thinkingConfig"] = {"thinkingBudget": 0}

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{bot.GEMINI_MODEL}:generateContent"
    )
    headers = {"x-goog-api-key": bot.GEMINI_API_KEY}

    for use_search in (True, False):
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": config,
        }
        if use_search:
            payload["tools"] = [{"google_search": {}}]
        try:
            r = net.post(url, headers=headers, json=payload, timeout=30)
            if r.status_code != 200:
                continue
            candidates = r.json().get("candidates") or []
            if not candidates:
                continue
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
            if text:
                return html.escape(text)
        except Exception as exc:
            print(f"⚠️ Gemini تقرير ({'search' if use_search else 'base'}): {type(exc).__name__}")

    return None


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
    bot.send_telegram_message(f"⏳ جاري إعداد التقرير الشامل لـ <b>{ticker}</b>…")
    try:
        import yfinance as yf
        tk = yf.Ticker(ticker)
        daily = tk.history(period="1y", interval="1d", auto_adjust=False)
        daily = daily.dropna(subset=["Close"])
        if len(daily) < 2:
            bot.send_telegram_message(f"❌ لا توجد بيانات كافية لـ {ticker}")
            return

        minute = tk.history(period="1d", interval="1m", prepost=True, auto_adjust=False)
        hourly = tk.history(period="1mo", interval="1h", prepost=True, auto_adjust=False)
        close = daily["Close"]
        price = float(minute["Close"].dropna().iloc[-1]) if len(minute) else float(close.iloc[-1])
        today = datetime.now(bot.NY).date()
        prev = float(close.iloc[-2] if daily.index[-1].date() == today else close.iloc[-1])

        try:
            info = tk.info or {}
        except Exception:
            info = {}

        company_name = info.get("shortName") or info.get("longName") or ticker
        country = info.get("country") or "غير متاح"
        exchange = info.get("exchange") or info.get("fullExchangeName") or "غير متاح"
        sector = info.get("sector") or "غير متاح"
        industry = info.get("industry") or "غير متاح"
        beta_raw = info.get("beta")
        beta_str = f"{float(beta_raw):+.2f}" if beta_raw is not None else "غير متاح"

        summary_en = (info.get("longBusinessSummary") or "").strip()
        if summary_en:
            short_en = summary_en[:320].rsplit(" ", 1)[0] + ("..." if len(summary_en) > 320 else "")
            summary_ar = _translate_ar(short_en)
        else:
            summary_ar = "لا يتوفر وصف مفصل لنشاط الشركة."

        f_val = bot.to_float(info.get("floatShares"))
        f_valid = f_val is not None and not math.isnan(f_val) and f_val > 0
        float_str = f"{int(f_val):,}" if f_valid else "غير متاح"

        demand, supply, atr = _zones(daily, price)
        plan = _build_trade_plan(daily, minute, price, demand, supply, atr)
        gaps = _detect_gaps(daily, hourly)
        sec_details = _get_insider_and_sec_details(ticker)
        news_lines = _news_arabic(tk, daily, ticker)
        recent_split = (
            bot.fetch_recent_reverse_split(ticker)
            if hasattr(bot, "fetch_recent_reverse_split") else None
        )

        sections = [
            f"📊 <b>تقرير السهم الشامل · {html.escape(ticker)}</b> ({html.escape(company_name)})",
            f"💵 السعر اللحظي/الممتد: <code>{_fmt_p(price)}</code> · الحركة: <code>{_pct(price, prev)}</code>",
            f"📈 حجم آخر جلسة ({daily.index[-1]:%Y-%m-%d}): <code>{int(daily['Volume'].iloc[-1]):,}</code>"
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
        sections.append("⏱️ الأداء: " + " · ".join(perf))

        sections.extend([
            "\n📋 <b>خطة الدخول والأهداف (حسابية):</b>",
            f"🛡️ الدخول من الدعم: <code>{_fmt_p(plan['sup_1'])}</code> · "
            f"الدعم القوي: <code>{_fmt_p(plan['sup_strong'])}</code>",
            f"📍 أو الاختراق أعلى: <code>{_fmt_p(plan['breakout'])}</code>",
            f"🎯 هدف أول: <code>{_fmt_p(plan['t1'])}</code> · "
            f"هدف ثاني: <code>{_fmt_p(plan['t2'])}</code>",
            f"🎯 هدف ثالث: <code>{_fmt_p(plan['t3'])}</code> · "
            f"هدف رابع: <code>{_fmt_p(plan['t4'])}</code>",
            f"🟢 <b>وقد يصل إلى:</b> <code>{_fmt_p(plan['t_ext'])}</code>",
            f"⛔ <b>وقف الخسارة:</b> أولي <code>{_fmt_p(plan['stop_1'])}</code> · "
            f"ثاني <code>{_fmt_p(plan['stop_2'])}</code> · "
            f"دموي <code>{_fmt_p(plan['stop_3'])}</code>",
        ])

        fmt_z = lambda z: " | ".join(f"{_fmt_p(a)}-{_fmt_p(b)}" for a, b in z) or "لا توجد"
        sections.extend([
            "\n🧭 <b>مناطق السيولة وسلوك السعر:</b>",
            f"🟢 مناطق الطلب: <code>{fmt_z(demand)}</code>",
            f"🔴 مناطق العرض: <code>{fmt_z(supply)}</code>",
            f"📌 أعلى/أدنى سنة: <code>{_fmt_p(daily['High'].max())}</code> / "
            f"<code>{_fmt_p(daily['Low'].min())}</code>",
            "🕳️ <b>فحص الفجوات السعرية (Gaps):</b>",
        ])
        sections.extend(f"• {html.escape(g)}" for g in gaps)

        if recent_split:
            sections.extend([
                "\n🔴 <b>تحذير: تقسيم عكسي حديث</b>",
                f"📊 {html.escape(recent_split['ratio_text'])}",
                f"📅 تاريخ التقسيم: <code>{recent_split['date_str']}</code> · "
                f"منذ <code>{recent_split['days_ago']}</code> يوم",
            ])

        sections.extend([
            "\n🏢 <b>بطاقة الشركة:</b>",
            f"📝 النشاط: {html.escape(summary_ar)}",
            f"🌍 الدولة: <code>{html.escape(str(country))}</code> · "
            f"🏛️ البورصة الرئيسية: <code>{html.escape(str(exchange))}</code>",
            f"🏭 القطاع: <code>{html.escape(str(sector))}</code> · "
            f"🏷️ الصناعة: <code>{html.escape(str(industry))}</code>",
            f"⚡ معامل بيتا (Beta): <code>{beta_str}</code> · "
            f"🌊 الفلوت: <code>{float_str}</code>",
        ])

        sections.extend([
            "\n🏛️ <b>SEC – التخفيف والإصدارات وصفقات المطلعين:</b>",
            html.escape(sec_details["dilution"]),
            "👔 <b>رادار صفقات المطلعين (Insider Trading):</b>",
        ])
        sections.extend(sec_details["insiders"])
        sections.append("📄 <b>أحدث نماذج الإفصاح (SEC Filings):</b>")
        sections.extend(sec_details["filings"])

        sections.append("\n📰 <b>آخر الأخبار (مترجمة للعربية):</b>")
        sections.extend(news_lines or ["• لا توجد أخبار حديثة متاحة"])

        facts = re.sub(r"<[^>]+>", "", "\n".join(sections))
        reading = _ai_reading_with_search(ticker, facts)
        sections.extend([
            "\n🤖 <b>قراءة المحفزات والسيناريوهات (Google Search + AI):</b>",
            reading or "غير متاحة حالياً (الأرقام أعلاه مستخرجة مباشرة من بيانات السوق وSEC).",
            "\n<i>⚠️ ملاحظة: بيانات دفتر الأوامر العميق (Level 2/3 & Dark Pool) تتطلب اشتراكاً مؤسسياً مدفوعاً، لذا يعتمد التقرير على بيانات السعر والحجم وSEC المعتمدة فقط.</i>",
        ])

        _send_long(sections)

        try:
            net.post(
                f"https://api.telegram.org/bot{bot.BOT_TOKEN}/sendPhoto",
                data={"chat_id": bot.CHAT_ID, "caption": f"📈 {ticker} · الشارت اليومي ومناطق العرض والطلب"},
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
    bot.translate_to_arabic = _translate_ar
    bot.requests = net
    bot.time = _Time()
    signal.signal(signal.SIGTERM, stop)

# -*- coding: utf-8 -*-
import os
import time
import random
import asyncio
from threading import Thread
from datetime import datetime, timedelta, timezone

import pandas as pd
from waitress import serve
from pyquotex.stable_api import Quotex

from app import app as web_app
from quotex_manager import (
    copy_manager, guarded_connect, cancel_client_tasks,
    master_session_invalid, note_master_failure, note_master_ok,
)
from database import get_setting, set_setting, get_secret_setting, hours_since
from notify import send_telegram_text, telegram_configured
import strategies

NUM_PAIRS = 15
TRADE_DURATION_MIN = 1
LEAD_TIME_SEC = 60
MIN_PAYOUT = 60
RECONNECT_AFTER_SEC = 6 * 3600     # إعادة الاتصال نادراً؛ نفحص حيوية الاتصال بدلاً من ذلك
SCAN_PAIRS = 8                    # عدد الأزواج التي تفحصها الاستراتيجيات الجديدة
SCAN_HISTORY_SECONDS = 4800       # 80 شمعة كافية لمؤشرات الاستراتيجيات
ASSETS_TTL_SEC = 600              # نخزّن قائمة الأزواج المفتوحة 10 دقائق
BOT_LEAD_SEC = 60                  # تُرسل إشارة تيليجرام قبل وقت الدخول بدقيقة
DISPLAY_TZ_HOURS = int(os.environ.get("DISPLAY_TZ_HOURS", "3"))   # توقيت العرض في رسائل تيليجرام (3 = تركيا)
IDLE_DISCONNECT_SEC = 300         # لا نبقي اتصالاً مفتوحاً إن لم يكن هناك من يحتاجه
STRATEGY_COOLDOWN_SEC = 60        # أقل فاصل بين إشارتين لنفس الاستراتيجية
ASSET_COOLDOWN_SEC = 180          # لا نكرر نفس الزوج لنفس الاستراتيجية قبل 3 دقائق
SCAN_BUDGET_SEC = 40              # حد أقصى لزمن الفحص حتى لا تتأخر الدخولات

PLATFORM_LINK = "https://broker-qx.pro/sign-up/?lid=2384798"
CHANNEL_LINK = 'قناة أوسكار 🔥'

CRYPTO_SYMBOLS = [
    "BTC", "ETH", "XRP", "SOL", "ADA", "DOT", "LTC", "BCH", "ETC",
    "BNB", "TON", "DOGE", "AVA", "AVAX", "ATO", "ATOM", "DAS", "DASH",
    "ZEC", "XLM", "TRX", "LINK", "UNI", "AXS", "MATIC", "SHIB", "TRUMP"
]


# ───────────────────────── أدوات مساعدة آمنة ─────────────────────────
def report(key, value):
    """يكتب حالة البوت ليظهرها المشرف في اللوحة. لا يوقف البوت إذا فشلت الكتابة."""
    try:
        set_setting(key, str(value))
    except Exception as e:
        print(f"[BOT] status write failed: {e}", flush=True)


def set_status(text):
    print(f"[BOT] {text}", flush=True)
    report("bot_status", text)
    report("bot_status_at", datetime.utcnow().isoformat(timespec="seconds"))


def safe_setting(key, default):
    try:
        return get_setting(key, default)
    except Exception as e:
        print(f"[BOT] read setting {key} failed: {e}", flush=True)
        return default


def run_flask():
    port = int(os.environ.get('PORT', 8080))
    serve(web_app, host='0.0.0.0', port=port, threads=16)


def keep_alive():
    t = Thread(target=run_flask)
    t.daemon = True
    t.start()


def is_crypto(asset_name):
    base = asset_name.replace("_otc", "").upper()
    for sym in CRYPTO_SYMBOLS:
        if base.startswith(sym):
            return True
    return False


def load_master_session():
    try:
        master_ssid = get_secret_setting("master_ssid")
        master_cookies = get_secret_setting("master_cookies")
        if not master_ssid:
            return None, None
        if master_ssid.startswith('<') or 'object at 0x' in master_ssid:
            return None, None
        return master_cookies, master_ssid
    except Exception as e:
        print(f"load_master_session error: {e}", flush=True)
        return None, None


# ───────────────────────── التحليل ─────────────────────────
def send_telegram(asset, direction, entry_time, duration_min, entry_date=""):
    if not telegram_configured():
        print("[TG] skipped: missing credentials", flush=True)
        return False
    arrow = "صعود Call \U0001F7E2" if direction == "up" else "هبوط Put \U0001F534"
    date_line = f"\U0001F4C5 التاريخ: {entry_date}\n" if entry_date else ""
    text = (
        "\U0001F680 إشارة قوية مكتشفة!\n"
        f"\u2705 الزوج: {asset}\n"
        f"\u23F3 مدة الصفقة: {duration_min} دقيقة\n"
        f"{date_line}"
        f"\u23F0 وقت الدخول: {entry_time} (بعد دقيقة من الآن)\n"
        f"\u2B05\uFE0F الاتجاه: {arrow}\n\n"
        "\U0001F447 رابط المنصة :\n"
        f"{PLATFORM_LINK}\n\n"
        f"{CHANNEL_LINK}"
    )
    ok, info = send_telegram_text(text)
    print(f"[TG] {'sent' if ok else 'FAILED'}: {asset} {direction} ({info})", flush=True)
    return ok


# ───────────────────────── الاتصال بـ Quotex ─────────────────────────
async def connect_client():
    cookies_str, ssid = load_master_session()
    if not ssid:
        return None, "master_not_linked"

    client = Quotex(email="x@x.com", password="x", lang="en", host="quotex.com")
    client.set_session(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        cookies=cookies_str or "",
        ssid=ssid
    )
    try:
        check, reason = await guarded_connect(client, 60)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"

    if not check:
        try:
            await client.close()
        except Exception:
            pass
        cancel_client_tasks(client)
        return None, f"rejected: {reason}"

    print("✅ signal bot connected successfully", flush=True)
    return client, "OK"


async def close_client(client):
    if client is None:
        return
    try:
        await asyncio.wait_for(client.close(), timeout=8)
    except BaseException:
        pass
    cancel_client_tasks(client)


async def get_top_open_assets(client, n=NUM_PAIRS, min_payout=MIN_PAYOUT):
    try:
        all_assets = client.get_all_asset_name()
    except Exception as e:
        print(f"[ASSETS] get_all_asset_name error: {e}", flush=True)
        return []

    if not all_assets:
        print("[ASSETS] empty list - reconnect needed", flush=True)
        return []

    candidates = []
    checked = 0
    failed = 0
    not_open = 0
    low_payout = 0
    for item in all_assets:
        try:
            name = item[0]
        except Exception:
            continue
        if is_crypto(name):
            continue
        checked += 1
        try:
            result = await asyncio.wait_for(client.check_asset_open(name), timeout=8)
            is_open = result[1][2] if len(result) > 1 else False
            payout = result[0][5] if len(result[0]) > 5 else 0
            if not is_open:
                not_open += 1
                continue
            if payout < min_payout:
                low_payout += 1
                continue
            candidates.append((name, payout))
        except asyncio.TimeoutError:
            failed += 1
            continue
        except Exception:
            failed += 1
            continue

    print(f"[ASSETS] checked={checked} failed={failed} not_open={not_open} low_payout={low_payout} candidates={len(candidates)}", flush=True)
    candidates.sort(key=lambda x: x[1], reverse=True)
    return candidates[:n]


async def fetch_raw(client, asset, seconds, timeout=15):
    try:
        return await asyncio.wait_for(
            client.get_historical_candles(asset, amount_of_seconds=seconds, period=60, max_workers=3),
            timeout=timeout
        )
    except Exception:
        try:
            return await asyncio.wait_for(
                client.get_candles(asset, int(time.time()), seconds, 60),
                timeout=timeout
            )
        except Exception:
            return []


# ذاكرة الشموع: نجلب التاريخ الطويل مرة واحدة لكل زوج ثم نُحدّث بآخر الشموع فقط
# (طلب تاريخ طويل كل دقيقة كان يستغرق وقتاً طويلاً ويرهق الاتصال، فلا تعمل الاستراتيجيات الطويلة)
CANDLE_STORE = {}


async def get_candles_cached(client, name, need):
    now = time.time()
    entry = CANDLE_STORE.setdefault(name, {"rows": {}, "full_at": 0.0, "fail_until": 0.0})
    rows = entry["rows"]
    if len(rows) < need and now < entry["fail_until"]:
        return []
    if len(rows) < need or now - entry["full_at"] > 1800:
        raw = await fetch_raw(client, name, (need + 15) * 60, timeout=60)
        parsed = strategies.parse_ohlc(raw)
        if len(parsed) < min(need, 60):
            entry["fail_until"] = now + 180        # لا نكرر الطلب الثقيل كل دقيقة عند الفشل
        for c in parsed:
            rows[c["t"]] = c
        if parsed:
            entry["full_at"] = now
    else:
        raw = await fetch_raw(client, name, 900, timeout=20)   # آخر 15 شمعة فقط
        for c in strategies.parse_ohlc(raw):
            rows[c["t"]] = c
    if len(rows) > 400:
        for t in sorted(rows)[:-400]:
            rows.pop(t, None)
    return [rows[t] for t in sorted(rows)]


async def scan_strategies(client, assets, scan_ids, last_fire, last_asset_fire, bot_strategy, telegram_on):
    """يفحص الأزواج مرة واحدة ويطلق أقوى إشارة لكل استراتيجية لها مستخدمون (أو يعتمدها البوت)."""
    started = time.time()
    best = {}
    scanned = 0
    strategies.DIAG.clear()
    need = strategies.candles_needed(scan_ids)
    for name, payout in assets[:SCAN_PAIRS]:
        if time.time() - started > SCAN_BUDGET_SEC:
            break
        # الشموع تُخزَّن ونحدّثها بآخر الشموع فقط (الطلب الطويل كل دقيقة كان يفشل ويمنع الاستراتيجيات الطويلة)
        candles = await get_candles_cached(client, name, need)
        strategies.CURRENT_PAIR[0] = name
        scanned += 1
        for sid in scan_ids:
            if time.time() - last_asset_fire.get((sid, name), 0) < ASSET_COOLDOWN_SEC:
                continue
            res = strategies.evaluate(sid, candles)
            if res and (sid not in best or res["score"] > best[sid][1]["score"]):
                best[sid] = (name, res)

    fired = 0
    for sid, (name, res) in best.items():
        if time.time() - last_fire.get(sid, 0) < STRATEGY_COOLDOWN_SEC:
            continue
        last_fire[sid] = time.time()
        last_asset_fire[(sid, name)] = time.time()
        is_bot = (sid == bot_strategy)
        # مستخدمو «صفقات البوت» ينفذون ما تعتمده استراتيجية البوت
        lead = BOT_LEAD_SEC if is_bot else 0       # إشارة البوت: التنفيذ بعد دقيقة، مطابقاً لرسالة تيليجرام
        copy_manager.submit(copy_manager.broadcast_signal(
            name, res["dir"], strategies.EXPIRY_SECONDS, lead, strategy=sid, include_bot=is_bot
        ))
        arrow = "صعود" if res["dir"] == "call" else "هبوط"
        sent = False
        if is_bot and telegram_on:
            entry = datetime.now(timezone(timedelta(hours=DISPLAY_TZ_HOURS))) + timedelta(seconds=BOT_LEAD_SEC)
            sent = send_telegram(
                name, "up" if res["dir"] == "call" else "down",
                entry.strftime("%H:%M:%S"), max(1, strategies.EXPIRY_SECONDS // 60),
                entry.strftime("%Y-%m-%d"),
            )
            report("last_signal", f"{name} — {arrow} — {strategies.name_of(sid)} — {'أُرسلت لتيليجرام' if sent else 'لم تُرسل لتيليجرام'}")
            report("last_signal_at", datetime.utcnow().isoformat(timespec="seconds"))
        report(f"last_signal_{sid}", f"{name} — {arrow} — {res['why']}")
        report(f"last_signal_{sid}_at", datetime.utcnow().isoformat(timespec="seconds"))
        print(f"[SCAN] {sid}: {name} {res['dir']} score={res['score']:.1f} ({res['why']})", flush=True)
        fired += 1
    print(f"[SCAN] scanned={scanned} strategies={scan_ids} fired={fired} in {time.time() - started:.1f}s", flush=True)
    d = strategies.DIAG.get("opportunity")
    if d and "opportunity" in scan_ids:
        print(f"[DIAG] opportunity: أقرب زوج={d['pair']} شراء={d['buy']}/8 بيع={d['sell']}/8 اتجاه={d['trend']} "
              f"محفّز_شراء={d['trigger_long']} محفّز_بيع={d['trigger_short']} شموع={d['candles']}", flush=True)


def backoff_seconds(failures):
    if failures >= 5:
        return 3600
    if failures >= 3:
        return 1800
    if failures >= 2:
        return 900
    return 300


async def main_loop():
    client = None
    consecutive_failures = 0
    connected_at = 0.0
    last_health = 0.0
    idle_since = 0.0
    assets_cache = ([], 0.0)
    last_fire, last_asset_fire = {}, {}
    last_scan_minute = -1

    while True:
        try:
            # وضع الراحة: المشرف أوقف كل اتصالات Quotex
            if safe_setting("quotex_rest", "0") == "1":
                if client is not None:
                    await close_client(client)
                    client = None
                set_status("وضع الراحة — لا اتصال بـ Quotex")
                await asyncio.sleep(30)
                continue

            # إذا كان Quotex حاظراً الاتصال مؤقتاً (429) ننتظر ولا نضغط عليه
            blocked = copy_manager.rate_limit_remaining()
            if blocked > 0 and client is None:
                set_status(f"Quotex حظر الاتصال مؤقتاً (429) — انتظار {blocked // 60 + 1} دقيقة")
                await asyncio.sleep(min(blocked + 5, 600))
                continue

            # ما الذي يحتاجه السيرفر الآن؟
            auto_on = safe_setting("admin_auto_enabled", "1") == "1"
            subs = copy_manager.strategy_subscribers() if auto_on else {}
            telegram_on = safe_setting("admin_bot_enabled", "1") == "1" and telegram_configured()
            bot_strategy = strategies.normalize_scan(safe_setting("bot_strategy", ""))
            bot_needed = (telegram_on or subs.get("bot")) and strategies.is_enabled(bot_strategy)
            scan_ids = [
                sid for sid in strategies.SCAN_IDS
                if strategies.is_enabled(sid) and (subs.get(sid) or (sid == bot_strategy and bot_needed))
            ]

            if not scan_ids:
                # لا أحد يحتاج الفحص: نغلق الاتصال بعد مدة حتى لا نُبقي عبئاً على Quotex
                if client is not None:
                    idle_since = idle_since or time.time()
                    if time.time() - idle_since > IDLE_DISCONNECT_SEC:
                        print("[BOT] idle — closing Quotex connection", flush=True)
                        await close_client(client)
                        client = None
                        idle_since = 0.0
                set_status("يعمل — لا يوجد مستخدمون نشطون ولا إرسال تيليجرام الآن")
                await asyncio.sleep(10)
                continue
            idle_since = 0.0

            # فحص حيوية الاتصال بدل إعادة الاتصال الدورية
            if client is not None and time.time() - last_health > 60:
                last_health = time.time()
                alive = False
                try:
                    alive = bool(await asyncio.wait_for(client.check_connect(), timeout=8))
                except Exception:
                    alive = False
                if not alive or time.time() - connected_at > RECONNECT_AFTER_SEC:
                    print("[BOT] connection lost/old — reconnecting", flush=True)
                    await close_client(client)
                    client = None

            if client is None:
                _ck, _ss = load_master_session()
                if not _ss:
                    set_status("بانتظار ربط حساب المشرف (من تطبيق المدير)")
                    consecutive_failures = 0
                    await asyncio.sleep(120)
                    continue

                if master_session_invalid():
                    # لا نتصل بجلسة منتهية: كل محاولة برمز قديم تزيد الضغط وقد تتسبب في حظر
                    set_status("جلسة حساب المشرف منتهية أو مرفوضة — أعد الربط من تطبيق المدير (تبويب السوق) أو اضغط «إعادة المحاولة» في لوحة المشرف")
                    await asyncio.sleep(30)
                    continue

                set_status("جاري الاتصال بـ Quotex...")
                client, err = await connect_client()
                if client is None:
                    consecutive_failures += 1
                    verdict = note_master_failure(err)
                    if verdict == "invalid":
                        set_status("جلسة حساب المشرف مرفوضة من Quotex — أوقفنا محاولات الاتصال. أعد الربط من تطبيق المدير (تبويب السوق)")
                        consecutive_failures = 0
                        await asyncio.sleep(30)
                        continue
                    if copy_manager.is_rate_limit_error(err) or copy_manager.rate_limit_remaining() > 0:
                        copy_manager.sniffed_429()
                    wait_s = backoff_seconds(consecutive_failures)
                    wait_s = max(wait_s, copy_manager.rate_limit_remaining())
                    wait_s += random.randint(0, 60)
                    age_h = hours_since(safe_setting("master_ssid_at", ""))
                    age_txt = f" — عمر جلسة الماستر {age_h:.0f} ساعة" if age_h else ""
                    set_status(f"فشل الاتصال ({str(err)[:80]}){age_txt} — محاولة بعد {wait_s // 60} دقيقة")
                    await asyncio.sleep(wait_s)
                    continue
                consecutive_failures = 0
                connected_at = time.time()
                last_health = time.time()
                note_master_ok()
                copy_manager.note_connect_ok()

            # قائمة الأزواج المفتوحة (مخزنة 10 دقائق)
            if not assets_cache[0] or time.time() - assets_cache[1] > ASSETS_TTL_SEC:
                set_status("يفحص الأزواج المفتوحة…")
                top_assets = await get_top_open_assets(client)
                if not top_assets:
                    print("[BOT] no candidates - reconnect next cycle", flush=True)
                    await close_client(client)
                    client = None
                    assets_cache = ([], 0.0)
                    await asyncio.sleep(LEAD_TIME_SEC * 2)
                    continue
                assets_cache = (top_assets, time.time())
            top_assets = assets_cache[0]

            # فحص الاستراتيجيات مرة كل شمعة جديدة
            sec = time.time() % 60
            minute = int(time.time() // 60)
            if minute == last_scan_minute or not (2 <= sec <= 28):
                wait = (62 - sec) % 60 if minute == last_scan_minute or sec > 28 else 2 - sec
                set_status(f"يعمل — يراقب {len(scan_ids)} استراتيجية، بانتظار الفرصة")
                await asyncio.sleep(max(1, min(wait, 60)))
            if int(time.time() // 60) != last_scan_minute:
                last_scan_minute = int(time.time() // 60)
                set_status(f"يفحص الاستراتيجيات ({len(scan_ids)}) على {min(len(top_assets), SCAN_PAIRS)} أزواج")
                await scan_strategies(client, top_assets, scan_ids, last_fire, last_asset_fire, bot_strategy, telegram_on)

        except Exception as e:
            consecutive_failures += 1
            wait_s = min(300 * consecutive_failures, 1800)
            set_status(f"خطأ غير متوقع ({str(e)[:80]}) — إعادة المحاولة بعد {wait_s // 60} دقيقة")
            await close_client(client)
            client = None
            assets_cache = ([], 0.0)
            await asyncio.sleep(wait_s)


if __name__ == "__main__":
    copy_manager.start_background_loop()
    keep_alive()
    print("=" * 70, flush=True)
    print("✅ Signal bot started (الإيقاف والتشغيل من لوحة المشرف)", flush=True)
    print("=" * 70, flush=True)
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        print("stopped")

# -*- coding: utf-8 -*-
import os
import sys
import glob
import json
import time
import asyncio
import threading
import logging

def _patch_pyquotex_domain():
    try:
        for module_name in list(sys.modules.keys()):
            if module_name.startswith('pyquotex'):
                mod = sys.modules[module_name]
                for attr_name in dir(mod):
                    try:
                        attr = getattr(mod, attr_name)
                        if isinstance(attr, str) and 'qxbroker.com' in attr:
                            setattr(mod, attr_name, attr.replace('qxbroker.com', 'quotex.com'))
                    except:
                        pass
    except:
        pass

_patch_pyquotex_domain()

os.environ['NO_PROXY'] = '127.0.0.1,localhost'
os.environ['no_proxy'] = '127.0.0.1,localhost'

from pyquotex.stable_api import Quotex
from database import (
    get_db, get_setting, set_setting, get_secret_setting, get_session_plain, now_iso, add_event, hours_since,
)

HOSTS_TO_TRY = ["quotex.com"]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
AUTH_REJECT_LIMIT = 2          # رفضان متتاليان للجلسة نفسها = جلسة منتهية
OLD_SESSION_HOURS = 48         # جلسة أقدم من يومين: محاولة واحدة فقط، فإن رُفضت تُعتبر منتهية
REJECT_WINDOW_SEC = 900        # نافذة تجميع حالات الرفض لكشف أن المشكلة من عنوان السيرفر لا من الجلسات
CONNECT_TIMEOUT = 40
POOL_IDLE = 35           # ثوانٍ: مكتبة pyquotex تُعيد تدوير أي اتصال خامل بعد 60ث، فلا نبقيه أطول
POOL_REUSE_MAX = 35      # لا نعيد استخدام اتصال مرّ على آخر استعمال له أكثر من هذا
SETTLE_GRACE = 20        # ثوانٍ بعد انتهاء الصفقة نعتبرها معلّقة حتى يصل الرصيد
STATS_TTL_OK = 180
STATS_TTL_FAIL = 600


def _read_session_file(email):
    folders = [os.getcwd()]
    try:
        import pyquotex
        folders.append(os.path.dirname(pyquotex.__file__))
    except Exception:
        pass
    for folder in folders:
        for path in glob.glob(os.path.join(folder, "**", "session*.json"), recursive=True):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if email and isinstance(data, dict):
                    entry = data.get(email) or {}
                    if entry.get("token"):
                        return entry.get("cookies"), entry.get("token")
            except Exception:
                continue
    return None, None


def _extract_ssid_string(obj):
    if obj is None:
        return None
    if isinstance(obj, str):
        if obj.startswith('<') and 'object at 0x' in obj:
            return None
        return obj
    if isinstance(obj, (bytes, bytearray)):
        try:
            return obj.decode('utf-8')
        except:
            return None
    for attr in ('value', 'token', 'ssid', 'session', 'string', 'text'):
        try:
            if hasattr(obj, attr):
                val = getattr(obj, attr)
                if isinstance(val, str) and val and not (val.startswith('<') and 'object at 0x' in val):
                    return val
        except:
            pass
    return None


def is_auth_reject(msg):
    """رفض مصادقة (جلسة منتهية/مرفوضة) وليس حظر 429 ولا مهلة ولا وضع راحة."""
    m = str(msg or "").lower()
    if any(w in m for w in ("429", "rate_limited", "rate limit", "too many", "timeout", "rest_mode", "cooldown", "no_session", "not_linked")):
        return False
    return any(w in m for w in ("rejected", "unauthorized", "not authorized", "invalid session", "invalid ssid", "token"))


def master_session_invalid():
    return get_setting("master_session_state", "ok") == "invalid"


def master_session_reset():
    set_setting("master_session_state", "ok")
    set_setting("master_reject_count", "0")


def note_master_ok():
    if get_setting("master_reject_count", "0") != "0":
        set_setting("master_reject_count", "0")


def note_master_failure(err):
    """يسجّل فشل اتصال الماستر. يعيد 'invalid' إن اعتُبرت الجلسة منتهية، و'ip' إن بدت المشكلة من عنوان السيرفر."""
    if not is_auth_reject(err):
        return None
    if copy_manager.record_reject("master"):
        return "ip"
    try:
        n = int(get_setting("master_reject_count", "0") or 0) + 1
    except Exception:
        n = 1
    set_setting("master_reject_count", str(n))
    limit = 1 if hours_since(get_setting("master_ssid_at", "")) > OLD_SESSION_HOURS else AUTH_REJECT_LIMIT
    if n >= limit:
        set_setting("master_session_state", "invalid")
        set_setting("master_invalid_at", now_iso())
        print(f"[SESSION] جلسة الماستر مرفوضة {n} مرات — لن نتصل بها حتى يُعاد الربط", flush=True)
        return "invalid"
    return None


# ───────────────────────── حارس الاتصال بـ Quotex ─────────────────────────
# مكتبة pyquotex تُعيد محاولة المصافحة عشرات المرات داخل استدعاء connect() الواحد، وكل محاولة
# تجدّد حظر 429. لذلك نغلّف الاتصال: عند أول 429 نقطع المحاولة فوراً، ونفصل بين الاتصالات زمنياً.
_ACTIVE_CONNECTS = {}          # task -> loop (لقطعها فور ظهور 429)
_PACE_LOCK = threading.Lock()
_NEXT_OK = [0.0]
MIN_CONNECT_GAP = 2.0          # ثوانٍ بين أي اتصالين جديدين في كل الخادم


def _pace_delay():
    with _PACE_LOCK:
        now = time.time()
        start = max(now, _NEXT_OK[0])
        _NEXT_OK[0] = start + MIN_CONNECT_GAP
        return start - now


def _abort_active_connects():
    for task, loop in list(_ACTIVE_CONNECTS.items()):
        try:
            loop.call_soon_threadsafe(task.cancel)
        except Exception:
            pass


def cancel_client_tasks(client):
    """يلغي مهام pyquotex العالقة (heartbeat/إعادة اتصال) التابعة لهذا العميل فقط."""
    n = 0
    try:
        api = getattr(client, "api", None)
        owners = [client, api]
        for name in ("websocket_client", "wss", "ws", "client", "ws_client"):
            owners.append(getattr(api, name, None))
        ids = {id(o) for o in owners if o is not None}
        me = asyncio.current_task()
        for t in asyncio.all_tasks():
            if t is me or t.done():
                continue
            coro = t.get_coro()
            code = getattr(coro, "cr_code", None)
            if "pyquotex" not in (getattr(code, "co_filename", "") or ""):
                continue
            frame = getattr(coro, "cr_frame", None)
            loc = list(frame.f_locals.values()) if frame is not None else []
            if any(id(v) in ids or (api is not None and getattr(v, "api", None) is api) for v in loc):
                t.cancel()
                n += 1
    except Exception:
        pass
    return n


async def guarded_connect(client, timeout):
    """client.connect() بحماية: وضع الراحة، حظر 429، فاصل زمني، وقطع فوري عند 429."""
    if get_setting("quotex_rest", "0") == "1":
        return False, "rest_mode: السيرفر في وضع الراحة مؤقتاً"
    remaining = copy_manager.rate_limit_remaining()
    if remaining > 0:
        return False, f"rate_limited: Quotex حظر الاتصال مؤقتاً، أعد المحاولة بعد {remaining // 60 + 1} دقيقة"
    delay = _pace_delay()
    if delay > 0:
        await asyncio.sleep(delay)
    loop = asyncio.get_running_loop()
    task = loop.create_task(client.connect())
    _ACTIVE_CONNECTS[task] = loop
    ok = False
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if task in done:
            try:
                res = task.result()
            except asyncio.CancelledError:
                return False, "rate_limited: 429 Refused WebSocket upgrade"
            except Exception as e:
                return False, f"{type(e).__name__}: {e}"
            ok = bool(res and res[0])
            return res
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        return False, "timeout"
    finally:
        _ACTIVE_CONNECTS.pop(task, None)
        if not ok:
            cancel_client_tasks(client)


class QuotexCopyManager:
    def __init__(self):
        self.master_client = None
        self._loop = None
        self._thread = None
        self._ready = threading.Event()
        self._stats_cache = {}
        self._tasks = set()
        self._last_attempt = {}
        self._fail_count = {}
        # حماية عامة من حظر Quotex (خطأ 429): عند حدوثه نوقف كل محاولات الاتصال فترة
        self._block_until = 0.0
        self._block_level = 0
        self._connect_sem = asyncio.Semaphore(2)
        # اتصالات المتابعين تبقى مفتوحة لفترة وتُعاد استخدامها بدل مصافحة جديدة لكل صفقة
        self._pool = {}
        self._user_locks = {}
        # صفقات مفتوحة لم تُحسم نتيجتها بعد (حتى لا يُحسب مبلغها خسارة)
        self._open_trades = {}
        self._trade_seq = 0
        self._auth_rejects = {}      # user_id -> (عدد الرفض, توقيع الجلسة)
        self._reject_log = []        # (وقت, من) لكشف الرفض الجماعي

    # ---------- حماية 429 ----------
    def rate_limit_remaining(self):
        """كم ثانية متبقية على انتهاء إيقاف الاتصال (0 = لا يوجد إيقاف)."""
        return max(0, int(self._block_until - time.time()))

    def note_rate_limit(self):
        """يُستدعى عند ظهور 429: يوقف الاتصال 15 دقيقة، ثم 30، ثم ساعة."""
        self._block_level = min(self._block_level + 1, 5)
        wait = {1: 900, 2: 1800, 3: 3600, 4: 7200, 5: 14400}[self._block_level]
        self._block_until = time.time() + wait
        print(f"[QX] 429 من Quotex — إيقاف كل محاولات الاتصال {wait // 60} دقيقة", flush=True)

    def note_connect_ok(self):
        self._block_level = 0

    def sniffed_429(self):
        """مكتبة pyquotex تكتب خطأ 429 في السجل فقط، فنلتقطه من هناك (مرة كل دقيقتين كحد أقصى)."""
        _abort_active_connects()
        now = time.time()
        if now - getattr(self, "_last_sniff", 0) > 120 and self.rate_limit_remaining() == 0:
            self._last_sniff = now
            self.note_rate_limit()

    @staticmethod
    def is_rate_limit_error(msg):
        m = str(msg).lower()
        return "429" in m or "too many" in m or "rate limit" in m

    def start_background_loop(self):
        if self._thread and self._thread.is_alive():
            return
        def run_loop():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._ready.set()
            self._loop.create_task(self._janitor())
            self._loop.run_forever()
        self._thread = threading.Thread(target=run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10)

    def run_async(self, coro, timeout=300):
        self.start_background_loop()
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except Exception:
            future.cancel()
            raise

    def submit(self, coro):
        self.start_background_loop()
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _track(self, task):
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def get_cached_stats(self, user_id):
        item = self._stats_cache.get(user_id)
        if not item:
            return None
        if time.time() - item["ts"] > item["ttl"]:
            return None
        return item["data"]

    def set_cached_stats(self, user_id, data, ttl):
        self._stats_cache[user_id] = {"data": data, "ts": time.time(), "ttl": ttl}

    def clear_cache(self, user_id):
        self._stats_cache.pop(user_id, None)

    def fetch_stats_sync(self, user):
        cached = self.get_cached_stats(user["id"])
        if cached:
            return cached
        try:
            stats = self.run_async(self.get_user_stats(user), timeout=90)
        except Exception as e:
            stats = {"ok": False, "error": str(e) or "timeout"}
        ttl = STATS_TTL_OK if stats.get("ok") else STATS_TTL_FAIL
        self.set_cached_stats(user["id"], stats, ttl)
        return stats

    def _make_client(self, ssid, cookies, host):
        client = Quotex(email="", password="", lang="en", host=host)
        args = {"user_agent": USER_AGENT}
        if ssid: args["ssid"] = ssid
        if cookies: args["cookies"] = cookies
        client.set_session(**args)
        return client

    async def _connect_any_host(self, ssid, cookies, user_id=None, bypass_cooldown=False):
        # وضع الراحة: المشرف أوقف كل اتصالات Quotex مؤقتاً
        if get_setting("quotex_rest", "0") == "1":
            return None, None, "rest_mode: السيرفر في وضع الراحة مؤقتاً"

        # إيقاف عام بعد خطأ 429
        remaining = self.rate_limit_remaining()
        if remaining > 0:
            return None, None, f"rate_limited: Quotex حظر الاتصال مؤقتاً، أعد المحاولة بعد {remaining // 60 + 1} دقيقة"

        if user_id is not None and not bypass_cooldown:
            now = time.time()
            last = self._last_attempt.get(user_id, 0)
            fails = self._fail_count.get(user_id, 0)
            if fails >= 5:
                cooldown = 3600
            elif fails >= 3:
                cooldown = 1800
            elif fails >= 2:
                cooldown = 900
            elif fails >= 1:
                cooldown = 300
            else:
                cooldown = 0
            if now - last < cooldown:
                wait = int(cooldown - (now - last))
                return None, None, f"cooldown ({wait}s, {fails} prev fails)"
            self._last_attempt[user_id] = now

        last_error = "unknown"
        for host in HOSTS_TO_TRY:
            client = None
            try:
                # لا أكثر من اتصالين في نفس اللحظة + فاصل قصير، حتى لا يعتبرنا Quotex هجوماً
                async with self._connect_sem:
                    client = self._make_client(ssid, cookies, host)
                    check, msg = await guarded_connect(client, CONNECT_TIMEOUT)
                    await asyncio.sleep(0.5)
                if check:
                    extracted = ssid or None
                    if not extracted:
                        try:
                            api = getattr(client, 'api', None)
                            if api and hasattr(api, 'ssid'):
                                extracted = _extract_ssid_string(api.ssid)
                        except:
                            pass
                    if user_id is not None and not bypass_cooldown:
                        self._fail_count[user_id] = 0
                    if isinstance(user_id, int):
                        self._auth_rejects.pop(user_id, None)
                    self.note_connect_ok()
                    return client, extracted, "OK"
                last_error = str(msg)
                await self._safe_close(client)
            except asyncio.TimeoutError:
                last_error = "timeout"
                if client: await self._safe_close(client)
            except Exception as e:
                last_error = f"{type(e).__name__}: {e}"
                if client: await self._safe_close(client)

        if self.is_rate_limit_error(last_error) and self.rate_limit_remaining() == 0:
            self.note_rate_limit()
        if user_id is not None and not bypass_cooldown:
            self._fail_count[user_id] = self._fail_count.get(user_id, 0) + 1
        if isinstance(user_id, int) and is_auth_reject(last_error):
            await self._note_user_reject(user_id, ssid)       # جلسة مرفوضة: لا نعيد المحاولة عليها إلى الأبد
        return None, None, last_error

    async def _safe_close(self, client):
        try:
            await asyncio.wait_for(client.close(), timeout=8)
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
        cancel_client_tasks(client)

    # ---------- جلسات منتهية: لا نتصل بها مراراً ----------
    def record_reject(self, who):
        """يسجّل رفضاً للمصادقة. إن تكرر من 3 جهات مختلفة خلال 15 دقيقة فالمشكلة من عنوان السيرفر لا من الجلسات."""
        now = time.time()
        self._reject_log = [(t, w) for t, w in self._reject_log if now - t < REJECT_WINDOW_SEC] + [(now, str(who))]
        if len({w for _, w in self._reject_log}) >= 3:
            if self.rate_limit_remaining() == 0:
                print("[SESSION] رفض جماعي من Quotex — نعتبره حظراً على عنوان السيرفر وننتظر", flush=True)
                self.note_rate_limit()
            return True
        return False

    async def _note_user_reject(self, user_id, ssid):
        sig = hash(ssid or "")
        cnt, s = self._auth_rejects.get(user_id, (0, sig))
        cnt = (cnt + 1) if s == sig else 1
        self._auth_rejects[user_id] = (cnt, sig)
        if self.record_reject(f"user{user_id}"):
            return
        key = None
        try:
            conn = get_db()
            row = conn.execute("SELECT license_key FROM users WHERE id = ?", (user_id,)).fetchone()
            conn.close()
            key = row["license_key"] if row else None
        except Exception:
            pass
        age = hours_since(get_setting(f"sess_at_{key}", "")) if key else 0.0
        limit = 1 if age > OLD_SESSION_HOURS else AUTH_REJECT_LIMIT
        if cnt >= limit:
            await self._invalidate_user_session(user_id)

    async def _invalidate_user_session(self, user_id):
        msg = "🔌 انتهت جلسة حسابك في Quotex. افتح تبويب «السوق» وسجّل الدخول من جديد لإعادة الربط ثم شغّل التداول."
        try:
            conn = get_db()
            conn.execute(
                "UPDATE users SET quotex_ssid = NULL, quotex_cookies = NULL, is_copying = 0, is_auto_trading = 0, "
                "settings_locked = 0, start_balance = NULL, last_notification = ?, balance_version = balance_version + 1 WHERE id = ?",
                (msg, user_id),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SESSION] invalidate failed: {e}", flush=True)
        self._auth_rejects.pop(user_id, None)
        self.clear_cache(user_id)
        for k in list(self._pool.keys()):
            if k[0] == user_id:
                await self._drop(k)
        print(f"[SESSION] user {user_id}: الجلسة مرفوضة — فُصل الحساب ولن نحاول الاتصال بها", flush=True)

    # ---------- مخزن اتصالات المتابعين ----------
    def _lock_for(self, key):
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    async def _drop(self, key):
        entry = self._pool.pop(key, None)
        if entry:
            await self._safe_close(entry["client"])

    async def drop_all(self):
        for uid in list(self._pool.keys()):
            await self._drop(uid)

    async def _acquire(self, key, ssid, cookies, bypass_cooldown=False):
        """يعيد اتصالاً حياً للمستخدم (من المخزن إن أمكن) أو ينشئ واحداً جديداً."""
        user_id = key[0]
        async with self._lock_for(key):
            sig = hash((ssid or "", cookies or ""))
            entry = self._pool.get(key)
            if entry and entry["sig"] == sig and entry["busy"] <= 0 and time.time() - entry["last"] > POOL_REUSE_MAX:
                await self._drop(key)      # خامل: المكتبة تكون قد أعادت تدويره وفقدت مزامنة الوقت
                entry = None
            if entry and entry["sig"] == sig:
                alive = False
                try:
                    alive = bool(await asyncio.wait_for(entry["client"].check_connect(), timeout=6))
                except Exception:
                    alive = False
                if alive:
                    entry["busy"] += 1
                    entry["last"] = time.time()
                    return entry["client"], "OK"
                await self._drop(key)
            elif entry:
                await self._drop(key)
            client, _, msg = await self._connect_any_host(ssid or "", cookies, user_id=user_id, bypass_cooldown=bypass_cooldown)
            if client is None:
                return None, msg
            await self._wait_ready(client)
            self._pool[key] = {"client": client, "busy": 1, "last": time.time(), "sig": sig}
            return client, "OK"

    async def _wait_ready(self, client):
        """ننتظر وصول وقت الخادم قبل أي صفقة (غيابه يسبب: timedelta seconds NoneType)."""
        await asyncio.sleep(1.0)
        for _ in range(10):
            try:
                ts = getattr(getattr(client.api, "timesync", None), "server_timestamp", 1)
            except Exception:
                return
            if ts:
                return
            await asyncio.sleep(0.4)

    def _release(self, key):
        entry = self._pool.get(key)
        if entry:
            entry["busy"] = max(0, entry["busy"] - 1)
            entry["last"] = time.time()

    async def _janitor(self):
        while True:
            try:
                await asyncio.sleep(60)
                now = time.time()
                for uid, entry in list(self._pool.items()):
                    if entry["busy"] <= 0 and now - entry["last"] > POOL_IDLE:
                        await self._drop(uid)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[POOL] janitor: {e}", flush=True)

    # ---------- الصفقات المفتوحة (لا تُحسب خسارة قبل انتهائها) ----------
    def _add_pending(self, user_id, amount, ends_at):
        self._trade_seq += 1
        item = {"id": self._trade_seq, "amount": float(amount), "opened": time.time(), "ends": ends_at, "resolved": None}
        self._open_trades.setdefault(user_id, []).append(item)
        return item

    def _pending_sum(self, user_id, ref=None):
        """مجموع مبالغ الصفقات التي لم تنتهِ (أو انتهت للتو) وسبق خصمها من الرصيد."""
        now = time.time()
        keep, total = [], 0.0
        for t in self._open_trades.get(user_id, []):
            active = t["resolved"] is None and now < t["ends"] + SETTLE_GRACE
            if active:
                keep.append(t)
                if ref is None or t["opened"] <= ref:
                    total += t["amount"]
        if keep:
            self._open_trades[user_id] = keep
        else:
            self._open_trades.pop(user_id, None)
        return total

    @staticmethod
    def _parse_win(res):
        """يفهم نتيجة check_win مهما كان شكلها: (win|loss|draw|None, الربح أو None)."""
        try:
            if isinstance(res, (tuple, list)) and res:
                r, p = QuotexCopyManager._parse_win(res[0])
                if p is None and len(res) > 1 and isinstance(res[1], (int, float)) and not isinstance(res[1], bool):
                    p = float(res[1])
                return r, p
            if isinstance(res, dict):
                for k in ("win", "result", "status", "profit"):
                    if k in res:
                        r, p = QuotexCopyManager._parse_win(res[k])
                        if r:
                            return r, p
                return None, None
            if isinstance(res, bool):
                return ("win" if res else "loss"), None
            if isinstance(res, (int, float)):
                v = float(res)
                return ("win" if v > 0 else "loss" if v < 0 else "draw"), v
            if isinstance(res, str):
                s = res.lower()
                if "win" in s:
                    return "win", None
                if "loss" in s or "lose" in s:
                    return "loss", None
                if "equal" in s or "draw" in s:
                    return "draw", None
        except Exception:
            pass
        return None, None

    async def _resolve_trade(self, key, client, order_id, item, asset, direction, strategy, source, balance_before):
        """ينتظر انتهاء الصفقة ثم يسجّل نتيجتها (ربح/خسارة) في سجل المستخدم."""
        user_id = key[0]
        amount = item["amount"]
        try:
            await asyncio.sleep(max(0.0, item["ends"] - time.time()) + 3)
            result, profit = None, None
            if order_id and order_id != "N/A":
                try:
                    res = await asyncio.wait_for(client.check_win(order_id), timeout=40)
                    result, profit = self._parse_win(res)
                except Exception:
                    result = None
            if result is None:
                try:
                    await asyncio.sleep(2)
                    bal = await self._get_balance(client)
                    back = bal - (balance_before - amount)       # ما عاد إلى الرصيد من الصفقة
                    if back < 0.01:
                        result, profit = "loss", -amount
                    elif abs(back - amount) < 0.02:
                        result, profit = "draw", 0.0
                    elif back > amount:
                        result, profit = "win", round(back - amount, 2)
                except Exception:
                    pass
            if result == "win" and profit is None:
                # نحسب الربح من فرق الرصيد إذا لم تكن هناك صفقة أخرى مفتوحة تُلبّس النتيجة
                try:
                    await asyncio.sleep(1.5)
                    others = [t for t in self._open_trades.get(user_id, []) if t is not item and t["resolved"] is None]
                    if not others:
                        bal = await self._get_balance(client)
                        back = bal - (balance_before - amount)
                        if back > amount:
                            profit = round(back - amount, 2)
                except Exception:
                    pass
            else:
                await asyncio.sleep(1.5)
            item["resolved"] = time.time()
            if result == "loss":
                profit = -amount
            elif result == "draw":
                profit = 0.0
            final_bal = None
            try:
                final_bal = await self._get_balance(client)
            except Exception:
                pass
            if result:
                add_event(user_id, "trade_" + result, asset, direction, profit if profit is not None else 0.0, strategy or "", source,
                          note=(f"{final_bal:.2f}" if final_bal is not None else ""))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[RESULT] user {user_id}: {e}", flush=True)
        finally:
            self._release(key)

    async def _switch_account(self, client, account_type):
        try:
            target = "PRACTICE" if account_type == "demo" else "REAL"
            if getattr(client, "_oscar_acct", None) == target:
                return True
            await client.change_account(target)
            await asyncio.sleep(1)
            try:
                client._oscar_acct = target
            except Exception:
                pass
            return True
        except:
            return False

    async def _get_balance(self, client):
        try:
            bal = await client.get_balance()
            return float(bal) if bal else 0.0
        except:
            return 0.0

    async def test_session(self, ssid, cookies=None):
        client, _, msg = await self._connect_any_host(ssid or "", cookies, user_id="test_" + (ssid or "ck")[:20])
        if client is None:
            return {"success": False, "error": msg}
        try:
            balance = await self._get_balance(client)
            return {"success": True, "balance": balance, "ssid": ssid}
        finally:
            await self._safe_close(client)

    async def connect_master(self):
        ssid = get_secret_setting("master_ssid")
        cookies = get_secret_setting("master_cookies")
        if ssid and (ssid.startswith('<') or 'object at 0x' in ssid):
            ssid = None
        if not ssid and not cookies:
            return False, "master_not_linked"
        if master_session_invalid():
            return False, "master_session_invalid: جلسة الماستر منتهية، أعد ربطها من تطبيق المدير"
        if self.master_client:
            await self._safe_close(self.master_client)
            self.master_client = None
        client, _, msg = await self._connect_any_host(ssid or "", cookies, user_id="master")
        if client is None:
            note_master_failure(msg)
            return False, msg
        note_master_ok()
        acct = get_setting("master_account_type", "demo")
        await self._switch_account(client, acct)
        self.master_client = client
        return True, "OK"

    async def get_user_stats(self, user):
        ssid, cookies = get_session_plain(user)
        if ssid and (ssid.startswith('<') or 'object at 0x' in ssid):
            ssid = None
        if not ssid and not cookies:
            return {"ok": False, "error": "no_session"}
        user_id = user.get("id")
        key = (user_id, user.get("account_type", "demo"))
        client, msg = await self._acquire(key, ssid, cookies)
        if client is None:
            return {"ok": False, "error": msg}
        try:
            await self._switch_account(client, user.get("account_type", "demo"))
            balance = await self._get_balance(client)
            pending = self._pending_sum(user_id)          # صفقات مفتوحة سبق خصمها من الرصيد
            effective = balance + pending
            start = user.get("start_balance") or effective
            diff = effective - start
            pct = (diff / start * 100) if start else 0.0
            return {
                "ok": True,
                "balance": round(balance, 2),
                "pending": round(pending, 2),
                "start": round(start, 2),
                "diff": round(diff, 2),
                "pct": round(pct, 2),
                "is_copying": bool(user.get("is_copying")),
                "is_auto_trading": bool(user.get("is_auto_trading")),
                "notification": user.get("last_notification"),
            }
        except Exception as e:
            await self._drop(key)
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            self._release(key)

    def _check_limits(self, user, balance, pending=0.0):
        balance = balance + (pending or 0.0)     # لا نحسب مبلغ صفقة لم تنتهِ بعد كخسارة
        start = user.get("start_balance")
        if not start or start <= 0:
            return False, ""
        if not user.get("is_copying") and not user.get("is_auto_trading"):
            return False, ""
        diff = balance - start
        pct = diff / start * 100.0
        max_loss = user.get("max_loss_value") or 0
        max_profit = user.get("max_profit_value") or 0
        if (user.get("trade_mode") or "percent") == "fixed":
            loss_hit = max_loss > 0 and diff <= -abs(max_loss)
            profit_hit = max_profit > 0 and diff >= abs(max_profit)
            loss_txt = f"${abs(diff):.2f}"
            profit_txt = f"+${diff:.2f}"
        else:
            loss_hit = max_loss > 0 and pct <= -abs(max_loss)
            profit_hit = max_profit > 0 and pct >= abs(max_profit)
            loss_txt = f"{pct:.2f}% (${abs(diff):.2f})"
            profit_txt = f"+{pct:.2f}% (${diff:.2f})"
        tail = f"\nرصيد البداية: ${start:.2f} ← الحالي: ${balance:.2f}"
        if loss_hit:
            return True, f"⚠️ تم الوصول لحد الخسارة وإيقاف النسخ تلقائياً.\nخسارة الجلسة: {loss_txt}{tail}"
        if profit_hit:
            return True, f"🎉 تم الوصول لهدف الربح وإيقاف النسخ تلقائياً.\nربح الجلسة: {profit_txt}{tail}"
        return False, ""

    def _stop_trading(self, user_id, notification):
        conn = get_db()
        conn.execute(
            "UPDATE users SET is_copying = 0, is_auto_trading = 0, settings_locked = 0, "
            "last_notification = ?, balance_version = balance_version + 1 WHERE id = ?",
            (notification, user_id),
        )
        conn.commit()
        conn.close()
        kind = "session_loss" if "الخسارة" in (notification or "") else ("session_win" if "الربح" in (notification or "") else "")
        if kind:
            add_event(user_id, kind, note=notification)
        print(f"[STOP_LIMIT] user {user_id} stopped", flush=True)

    async def refresh_and_notify(self, user):
        try:
            stats = await self.get_user_stats(user)
            if not stats.get("ok"):
                return stats
            stop, note = self._check_limits(user, stats["balance"], stats.get("pending", 0.0))
            if stop:
                self._stop_trading(user["id"], note)
                stats["is_copying"] = False
                stats["is_auto_trading"] = False
                stats["notification"] = note
                self.clear_cache(user["id"])
            self.set_cached_stats(user["id"], stats, STATS_TTL_OK)
            return stats
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def _refresh_after_trade(self, delay, license_keys):
        try:
            await asyncio.sleep(delay + 8)
            for key in license_keys:
                try:
                    conn = get_db()
                    row = conn.execute("SELECT * FROM users WHERE license_key = ?", (key,)).fetchone()
                    conn.close()
                    if not row or not row["quotex_ssid"]:
                        continue
                    user_dict = dict(row)
                    await self.refresh_and_notify(user_dict)
                except Exception as e:
                    print(f"[REFRESH] {key} failed: {e}", flush=True)
        except Exception as e:
            print(f"[REFRESH_AFTER] {e}", flush=True)

    async def _buy_once(self, client, asset, direction, amount, expiry, time_mode):
        try:
            return await client.buy(amount=amount, asset=asset, direction=direction, duration=expiry, time_mode=time_mode)
        except TypeError:
            return await client.buy(amount=amount, asset=asset, direction=direction, duration=expiry)

    async def _buy(self, client, asset, direction, amount, expiry, time_mode="TIMER"):
        for attempt in range(2):
            try:
                result = await self._buy_once(client, asset, direction, amount, expiry, time_mode)
                if result[0]:
                    return (True, result[1], asset)
                break
            except Exception as e:
                print(f"Buy error: {e}", flush=True)
                if attempt == 0:
                    await asyncio.sleep(1.5)     # غالباً وقت الخادم لم يصل بعد؛ نعيد مرة واحدة
        if asset.endswith("_otc"):
            alt = asset.replace("_otc", "")
            try:
                result = await self._buy_once(client, alt, direction, amount, expiry, time_mode)
                if result[0]:
                    return (True, result[1], alt)
            except Exception:
                pass
        return (False, "فشلت", asset)

    async def copy_to_follower(self, follower, asset, direction, expiry, time_mode, bypass_cooldown=False, strategy=None):
        ssid, cookies = get_session_plain(follower)
        if ssid and (ssid.startswith('<') or 'object at 0x' in ssid):
            ssid = None
        if not ssid and not cookies:
            return {"success": False, "error": "no_session"}
        user_id = follower["id"]
        account_type = follower.get("account_type", "demo")
        acct_label = "تجريبي" if account_type == "demo" else "حقيقي"

        def save_notification(msg):
            try:
                conn = get_db()
                conn.execute("UPDATE users SET last_notification = ?, balance_version = balance_version + 1 WHERE id = ?", (msg, user_id))
                conn.commit()
                conn.close()
            except:
                pass

        key = (user_id, account_type)
        client, msg = await self._acquire(key, ssid, cookies, bypass_cooldown)
        if client is None:
            print(f"[COPY] user {user_id}: connect failed ({msg})", flush=True)
            return {"success": False, "error": msg}

        handed_off = False
        try:
            await self._switch_account(client, account_type)
            balance = await self._get_balance(client)

            start_balance = follower.get("start_balance")
            if not start_balance or start_balance <= 0:
                start_balance = balance
                conn = get_db()
                conn.execute("UPDATE users SET start_balance = ? WHERE id = ?", (start_balance, user_id))
                conn.commit()
                conn.close()
                follower["start_balance"] = start_balance

            stop, note = self._check_limits(follower, balance, self._pending_sum(user_id))
            if stop:
                self._stop_trading(user_id, note)
                self.clear_cache(user_id)
                return {"success": False, "error": "limit_reached"}

            tv = follower.get("trade_value") or 1.0
            if (follower.get("trade_mode") or "percent") == "fixed":
                amount = tv
            else:
                amount = round(balance * (tv / 100.0), 2)
            if amount < 1: amount = 1.0

            if amount > balance:
                save_notification(f"⚠️ رصيد غير كافٍ في الحساب ({acct_label}).\nالمطلوب: ${amount:.2f}\nالرصيد: ${balance:.2f}")
                print(f"[COPY] user {user_id}: insufficient balance ({balance:.2f} < {amount:.2f})", flush=True)
                return {"success": False, "error": "insufficient_balance"}

            status, info, actual_asset = await self._buy(client, asset, direction, amount, expiry, time_mode)
            if status:
                print(f"[COPY] ✅ user {user_id} ({acct_label}): ${amount:.2f} opened", flush=True)
                source = "auto" if strategy else "copy"
                order_id = info.get("id", "N/A") if isinstance(info, dict) else "N/A"
                add_event(user_id, "trade_open", actual_asset, direction, amount, strategy or "", source,
                          note=f"{balance - amount:.2f}")
                item = self._add_pending(user_id, amount, time.time() + float(expiry))
                self._track(asyncio.create_task(
                    self._resolve_trade(key, client, order_id, item, actual_asset, direction, strategy or "", source, balance)
                ))
                handed_off = True
                return {"success": True, "order_id": order_id, "amount": amount}
            else:
                save_notification(f"⚠️ فشل تنفيذ الصفقة على الحساب ({acct_label}).\nالسبب: {info}")
                print(f"[COPY] ❌ user {user_id} ({acct_label}): buy failed ({info})", flush=True)
                return {"success": False, "error": str(info)}
        except Exception as e:
            print(f"[COPY] user {user_id} exception: {e}", flush=True)
            await self._drop(key)
            return {"success": False, "error": str(e)}
        finally:
            if not handed_off:
                self._release(key)

    def _active_copy_followers(self):
        conn = get_db()
        rows = conn.execute(
            "SELECT u.* FROM users u JOIN licenses l ON l.key = u.license_key "
            "WHERE u.is_copying = 1 AND u.quotex_ssid IS NOT NULL AND u.quotex_ssid != '' "
            "AND l.is_active = 1 AND (l.expires_at IS NULL OR l.expires_at > ?)",
            (now_iso(),),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def _active_auto_traders(self, strategy=None):
        sql = (
            "SELECT u.* FROM users u JOIN licenses l ON l.key = u.license_key "
            "WHERE u.is_auto_trading = 1 AND u.quotex_ssid IS NOT NULL AND u.quotex_ssid != '' "
            "AND l.is_active = 1 AND (l.expires_at IS NULL OR l.expires_at > ?)"
        )
        params = [now_iso()]
        if strategy:
            # المستخدم قد يختار أكثر من استراتيجية (مفصولة بفاصلة)
            sql += " AND (',' || COALESCE(NULLIF(u.strategy, ''), 'bot') || ',') LIKE ?"
            params.append(f"%,{strategy},%")
        conn = get_db()
        rows = conn.execute(sql, tuple(params)).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def strategy_subscribers(self):
        """عدد المستخدمين النشطين لكل استراتيجية (للماسح كي لا يعمل بلا داعٍ)."""
        counts = {}
        try:
            conn = get_db()
            rows = conn.execute(
                "SELECT COALESCE(NULLIF(u.strategy, ''), 'bot') AS s "
                "FROM users u JOIN licenses l ON l.key = u.license_key "
                "WHERE u.is_auto_trading = 1 AND u.quotex_ssid IS NOT NULL AND u.quotex_ssid != '' "
                "AND l.is_active = 1 AND (l.expires_at IS NULL OR l.expires_at > ?)",
                (now_iso(),),
            ).fetchall()
            conn.close()
            for r in rows:
                for sid in str(r["s"]).split(","):
                    sid = sid.strip()
                    if sid:
                        counts[sid] = counts.get(sid, 0) + 1
        except Exception as e:
            print(f"[STRATEGY] subscribers error: {e}", flush=True)
        return counts

    def _log_trade(self, asset, direction, amount, expiry, order_id, count):
        conn = get_db()
        conn.execute(
            "INSERT INTO trade_logs (asset, direction, amount, expiry, master_order_id, follower_count) VALUES (?, ?, ?, ?, ?, ?)",
            (asset, direction, amount, expiry, str(order_id), count),
        )
        conn.commit()
        conn.close()

    async def _copy_all(self, followers, asset, direction, expiry, time_mode, bypass_cooldown=False, strategy=None):
        results = await asyncio.gather(
            *[self.copy_to_follower(f, asset, direction, expiry, time_mode, bypass_cooldown, strategy) for f in followers],
            return_exceptions=True,
        )
        return sum(1 for r in results if isinstance(r, dict) and r.get("success"))

    async def broadcast_trade(self, asset, direction, master_pct, expiry, time_mode="TIMER", skip_master=False):
        if not skip_master:
            ok, msg = await self.connect_master()
            if not ok: return {"success": False, "error": msg}
            balance = await self._get_balance(self.master_client)
            if balance <= 0: return {"success": False, "error": "no_balance"}
            master_amount = max(1.0, round(balance * (master_pct / 100.0), 2))
            master = await self.open_master_trade(asset, direction, master_amount, expiry, time_mode)
            if not master["success"]: return master
            actual_asset = master.get("actual_asset", asset)
            order_id = master["order_id"]
            amount_used = master_amount
        else:
            actual_asset = asset
            order_id = "realtime_browser"
            amount_used = master_pct

        followers = self._active_copy_followers()
        copied = await self._copy_all(followers, actual_asset, direction, expiry, time_mode, bypass_cooldown=True) if followers else 0
        self._log_trade(actual_asset, direction, amount_used, expiry, order_id, copied)
        if followers:
            self._track(asyncio.create_task(self._refresh_after_trade(expiry, [f["license_key"] for f in followers])))
        return {
            "success": True, "master_order_id": order_id,
            "master_amount": amount_used, "actual_asset": actual_asset,
            "copied_count": copied, "total_followers": len(followers),
        }

    async def open_master_trade(self, asset, direction, amount, expiry, time_mode):
        if not self.master_client:
            ok, msg = await self.connect_master()
            if not ok: return {"success": False, "error": msg, "actual_asset": asset}
        balance = await self._get_balance(self.master_client)
        if balance <= 0:
            return {"success": False, "error": "no_balance", "actual_asset": asset}
        status, info, actual_asset = await self._buy(self.master_client, asset, direction, amount, expiry, time_mode)
        if status:
            return {"success": True, "order_id": info.get("id", "N/A") if isinstance(info, dict) else "N/A", "actual_asset": actual_asset}
        return {"success": False, "error": str(info), "actual_asset": asset}

    async def broadcast_signal(self, asset, direction, expiry=60, lead_sec=60, strategy="bot", include_bot=False):
        try:
            if lead_sec:
                await asyncio.sleep(lead_sec)
            # المشرف قد يعطّل التداول أو الاستراتيجية أثناء الانتظار
            if get_setting("admin_auto_enabled", "1") != "1" or get_setting(f"strategy_enabled_{strategy}", "1") != "1":
                print(f"[SIGNAL] {strategy} disabled by admin, skipping", flush=True)
                return
            followers = self._active_auto_traders(strategy)
            if include_bot and get_setting("strategy_enabled_bot", "1") == "1":
                # مستخدمو «صفقات البوت» ينفذون ما تعتمده استراتيجية البوت
                seen = {f["id"] for f in followers}
                followers += [f for f in self._active_auto_traders("bot") if f["id"] not in seen]
            print(f"[SIGNAL] [{strategy}] {asset} {direction} -> {len(followers)} auto-traders", flush=True)
            if not followers:
                return
            copied = await self._copy_all(followers, asset, direction, expiry, "TIMER", bypass_cooldown=True, strategy=strategy)
            print(f"[SIGNAL] [{strategy}] Copied {copied}/{len(followers)}", flush=True)
            self._log_trade(asset, direction, 0, expiry, f"signal:{strategy}", copied)
            self._track(asyncio.create_task(self._refresh_after_trade(expiry, [f["license_key"] for f in followers])))
        except Exception as e:
            print(f"[SIGNAL] FATAL: {e}", flush=True)


copy_manager = QuotexCopyManager()


class _RateLimitSniffer(logging.Handler):
    def emit(self, record):
        try:
            text = record.getMessage()
            if "429" in text and "Refused WebSocket upgrade" in text:
                _abort_active_connects()      # أوقف حلقة إعادة المحاولة فوراً
                copy_manager.sniffed_429()
        except Exception:
            pass


logging.getLogger("pyquotex").addHandler(_RateLimitSniffer())

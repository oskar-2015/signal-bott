# -*- coding: utf-8 -*-
"""
بوت الإحالة (Quotex) — ملف مستقل يُضاف إلى مشروع signal-bott.

- يستقبل رسائل تليجرام عبر Webhook:      /qx/tg/<QX_SECRET>
- يستقبل Postback كيوتكس (reg/ftd/dep):  /qx/postback/<QX_SECRET>
- يستخدم قاعدة Turso نفسها (جداول جديدة تبدأ بـ qx_) ودالة generate_key الموجودة.
- لا يغيّر أي جدول أو ملف قائم.

المتغيرات الجديدة في Render:
  QX_BOT_TOKEN    توكن بوت الإحالة (منفصل عن TELEGRAM_BOT_TOKEN)
  QX_SECRET       كلمة سرية عشوائية (حروف إنجليزية وأرقام فقط)
  QX_VIP_CHAT_ID  رقم قناة VIP (يبدأ عادة بـ -100)
  QX_ADMIN_IDS    رقم حسابك في تليجرام (يمكن أكثر من رقم مفصولة بفاصلة)
"""
import os
import re
import time
import hmac
import html
import threading
from collections import deque
from datetime import datetime, timedelta

import requests
from flask import Blueprint, request, jsonify

from database import get_db, db_info, now_iso
from license_manager import generate_key

# ═══════════════════════════════════════════════════════════════
# الإعدادات (عدّل الروابط والنصوص من هنا فقط)
# ═══════════════════════════════════════════════════════════════
REF_LINK = "https://broker-qx.pro/sign-up/?lid=2385298"
PUBLIC_CHANNEL = "https://t.me/oskar_1123"
LINK_APP_GUIDE = "https://t.me/oskar_1123/3635"
LINK_MOBILE_GUIDE = "https://t.me/oskar_1123/3351"
LINK_PC_GUIDE = "https://t.me/oskar_1123/3349"
LINK_SIGNUP_GUIDE = "https://t.me/oskar_1123/3343"
LINK_DELETE_OLD = "https://t.me/oskar_1123/3344"
LINK_RISK_FREE = "https://t.me/oskar_1123/3348"
LINK_LOSS_REFUND = "https://t.me/oskar_1123/3347"
LINK_VERIFY_GUIDE = "https://t.me/oskar_1123/3345"

TRIAL_HOURS = 24      # المفتاح التجريبي: يوم واحد
VIP_HOURS = 720       # مفتاح المشتركين: 30 يوماً
INVITE_DAYS = 7       # صلاحية رابط دعوة VIP

BTN_TRIAL = "🎁 مفتاح تجريبي"
BTN_VIP = "✅ التسجيل وVIP"
BTN_PUBLIC = "📢 القناة العامة"
BTN_GUIDES = "📚 الشروحات"
BTN_ACCOUNT = "📊 حسابي"
BTN_CONTACT = "💬 التواصل مع الأوسكار"

MENU = {
    "keyboard": [[{"text": BTN_TRIAL}, {"text": BTN_VIP}],
                 [{"text": BTN_ACCOUNT}, {"text": BTN_CONTACT}],
                 [{"text": BTN_PUBLIC}, {"text": BTN_GUIDES}]],
    "resize_keyboard": True,
}

bp = Blueprint("qx", __name__, url_prefix="/qx")


def _env(name):
    return (os.environ.get(name) or "").strip()


def _token():
    return _env("QX_BOT_TOKEN")


def _secret():
    return _env("QX_SECRET")


def _vip_chat():
    return _env("QX_VIP_CHAT_ID")


def _contact_link():
    c = _env("QX_CONTACT")
    if c.startswith("@"):
        c = "https://t.me/" + c[1:]
    return c


def _admin_ids():
    out = set()
    for part in _env("QX_ADMIN_IDS").replace(" ", "").split(","):
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


def _same(a, b):
    try:
        return hmac.compare_digest(str(a).encode(), str(b).encode())
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════
# تليجرام
# ═══════════════════════════════════════════════════════════════
def tg(method, **payload):
    token = _token()
    if not token:
        return {"ok": False, "description": "QX_BOT_TOKEN غير موجود"}
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=15
        )
        return r.json()
    except Exception as e:
        # لا نطبع نص الخطأ لأنه قد يحتوي رابطاً فيه التوكن
        print(f"[QX] telegram {method} failed: {type(e).__name__}", flush=True)
        return {"ok": False, "description": "network error"}


def send(chat_id, text, menu=True, preview=False):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": not preview,
    }
    if menu:
        payload["reply_markup"] = MENU
    return tg("sendMessage", **payload)


def alert_admins(text):
    for admin in _admin_ids():
        send(admin, "🔔 " + text, menu=False)


# ═══════════════════════════════════════════════════════════════
# قاعدة البيانات (جداول جديدة فقط)
# ═══════════════════════════════════════════════════════════════
_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS qx_traders (
        trader_id TEXT PRIMARY KEY,
        registered INTEGER DEFAULT 0,
        deposited INTEGER DEFAULT 0,
        deposit_amount REAL DEFAULT 0,
        ftd_at TEXT,
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS qx_users (
        tg_id INTEGER PRIMARY KEY,
        name TEXT,
        trader_id TEXT,
        trial_key TEXT,
        trial_at TEXT,
        vip_key TEXT,
        vip_sent INTEGER DEFAULT 0,
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS qx_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        eid TEXT UNIQUE,
        trader_id TEXT,
        kind TEXT,
        amount REAL DEFAULT 0,
        created_at TEXT
    )
    """,
]

_tables_ok = False
_tables_lock = threading.Lock()


def ensure_tables():
    global _tables_ok
    if _tables_ok:
        return
    with _tables_lock:
        if _tables_ok:
            return
        conn = get_db()
        try:
            for stmt in _TABLES:
                conn.execute(stmt)
            conn.commit()
        finally:
            conn.close()
        info = db_info()
        # إن كان Turso مضبوطاً لكن الاتصال به مؤقتاً محلي، نعيد المحاولة لاحقاً
        if info["mode"] == "turso" or not info["configured"]:
            _tables_ok = True


def _one(sql, params=()):
    conn = get_db()
    try:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _exec(sql, params=()):
    conn = get_db()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _num(value):
    try:
        return float(str(value).replace(",", ".").strip())
    except Exception:
        return 0.0


def _money(value):
    v = _num(value)
    return str(int(v)) if v == int(v) else f"{v:.2f}"


# ═══════════════════════════════════════════════════════════════
# النصوص
# ═══════════════════════════════════════════════════════════════
def text_welcome(name):
    return (
        f"أهلاً {html.escape(name)} 👋\n\n"
        "أنا مساعد فريقنا. نقدّم تطبيق <b>oskarix</b> للتداول الآلي على منصة Quotex: "
        "خمس استراتيجيات جاهزة، وميزة نسخ صفقات الأوسكار تلقائياً، وقناة VIP لأعضاء الفريق.\n\n"
        "🎁 هل أنت مهتم بتجربة التطبيق؟ أستطيع أن أنشئ لك <b>مفتاحاً تجريبياً لمدة يوم واحد</b>.\n"
        "🤔 غير مقتنع بعد؟ جرّب التطبيق أولاً على <b>حساب تجريبي (Demo)</b> بلا مخاطرة بأموالك، "
        "وإذا أعجبك تواصل معي لتفعيل نسخة كاملة.\n\n"
        "⚠️ التداول ينطوي على مخاطرة، ولا نعد بأرباح مضمونة.\n\n"
        "اختر من الأزرار بالأسفل، أو أرسل لي رقم الـ ID إن كنت مسجلاً معنا."
    )


def text_register():
    return (
        "✅ <b>للانضمام إلى VIP والحصول على مفتاح التطبيق:</b>\n\n"
        f"1️⃣ سجّل حساباً جديداً عبر هذا الرابط فقط:\n{REF_LINK}\n\n"
        "2️⃣ لا توثّق حسابك الآن. أرسل لي رقم حسابك (ID) كما يظهر في المنصة "
        "وسأتأكد من وجوده عندنا.\n\n"
        "3️⃣ بعد تأكيد حسابك قم بالإيداع، وفور وصول الإيداع أرسل لك رابط VIP ومفتاح التطبيق تلقائياً.\n\n"
        f"📘 شرح التسجيل: {LINK_SIGNUP_GUIDE}\n"
        f"🗑 عندك حساب قديم؟ شرح حذفه: {LINK_DELETE_OLD}"
    )


def text_guides():
    return (
        "📚 <b>الشروحات</b>\n\n"
        f"• شرح التطبيق: {LINK_APP_GUIDE}\n"
        f"• المنصة للمبتدئين (الهاتف): {LINK_MOBILE_GUIDE}\n"
        f"• المنصة عبر الكمبيوتر: {LINK_PC_GUIDE}\n"
        f"• إنشاء الحساب والتوثيق: {LINK_SIGNUP_GUIDE}\n"
        f"• حذف الحساب القديم: {LINK_DELETE_OLD}\n"
        f"• أكواد خالية المخاطر: {LINK_RISK_FREE}\n"
        f"• أكواد استرداد الخسارة: {LINK_LOSS_REFUND}\n"
        f"• توثيق الحساب (شرح إضافي): {LINK_VERIFY_GUIDE}"
    )


# ═══════════════════════════════════════════════════════════════
# المستخدمون
# ═══════════════════════════════════════════════════════════════
def touch_user(tg_id, name):
    now = now_iso()
    _exec(
        "INSERT OR IGNORE INTO qx_users (tg_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (tg_id, name, now, now),
    )
    return _one("SELECT * FROM qx_users WHERE tg_id = ?", (tg_id,))


def give_trial(chat_id, u):
    if u.get("trial_key"):
        send(
            chat_id,
            "سبق أن أعطيناك مفتاحاً تجريبياً 🙂\n\n"
            "إن أعجبك التطبيق وتريد الاستمرار، سجّل عبر رابطنا وأرسل لي الـ ID، "
            "وبعد الإيداع تنضم إلى VIP وتحصل على مفتاح التطبيق.\n\n"
            f"{REF_LINK}\n\n"
            f"📘 شرح التسجيل: {LINK_SIGNUP_GUIDE}",
        )
        return
    res = generate_key(TRIAL_HOURS)
    if not res.get("success"):
        send(chat_id, "تعذّر إنشاء المفتاح الآن، حاول بعد قليل 🙏")
        alert_admins("فشل إنشاء مفتاح تجريبي: " + str(res.get("error"))[:200])
        return
    _exec(
        "UPDATE qx_users SET trial_key = ?, trial_at = ?, updated_at = ? WHERE tg_id = ?",
        (res["key"], now_iso(), now_iso(), chat_id),
    )
    send(
        chat_id,
        "🎁 <b>مفتاحك التجريبي</b> (صالح ليوم واحد):\n\n"
        f"<code>{res['key']}</code>\n\n"
        "افتح تطبيق oskarix وأدخله. يرتبط المفتاح بجهاز واحد.\n"
        f"📘 شرح التطبيق: {LINK_APP_GUIDE}\n\n"
        "💡 ننصحك أن تبدأ على حساب تجريبي (Demo). وإذا أعجبك التطبيق أرسل لي كلمة <b>تسجيل</b> "
        "لأشرح لك خطوات الانضمام.",
    )


def _make_invite(tg_id):
    chat = _vip_chat()
    if not chat:
        print("[QX] invite link skipped: QX_VIP_CHAT_ID is empty", flush=True)
        return None
    chat_id = int(chat) if chat.lstrip("-").isdigit() else chat
    r = tg(
        "createChatInviteLink",
        chat_id=chat_id,
        member_limit=1,
        expire_date=int(time.time()) + INVITE_DAYS * 86400,
        name=f"user {tg_id}",
    )
    if r.get("ok"):
        return r["result"]["invite_link"]
    print("[QX] invite link failed:", r.get("description"), flush=True)
    return None


def grant_vip(tg_id, trader_id):
    u = _one("SELECT * FROM qx_users WHERE tg_id = ?", (tg_id,)) or {}
    t = _one("SELECT * FROM qx_traders WHERE trader_id = ?", (trader_id,)) or {}
    key = u.get("vip_key")
    if not key:
        res = generate_key(VIP_HOURS)
        if not res.get("success"):
            send(tg_id, "تم تأكيد إيداعك ✅ لكن تعذّر إنشاء المفتاح الآن، سيصلك خلال دقائق.")
            alert_admins(f"فشل إنشاء مفتاح VIP للمستخدم {tg_id} (ID {trader_id}): {str(res.get('error'))[:200]}")
            return False
        key = res["key"]
        _exec(
            "UPDATE qx_users SET vip_key = ?, updated_at = ? WHERE tg_id = ?",
            (key, now_iso(), tg_id),
        )
    link = _make_invite(tg_id)
    amount = _num(t.get("deposit_amount"))
    amount_line = f"💰 مبلغ إيداعك: <b>{_money(amount)}$</b>\n\n" if amount > 0 else "\n"
    if not link:
        send(
            tg_id,
            "🎉 <b>تم تأكيد إيداعك!</b>\n" + amount_line +
            f"🔑 مفتاح التطبيق:\n<code>{key}</code>\n\n"
            "رابط VIP سيصلك خلال دقائق.",
        )
        alert_admins(f"تعذّر إنشاء رابط VIP للمستخدم {tg_id} (ID {trader_id}). تحقق أن البوت مشرف في القناة وأن QX_VIP_CHAT_ID صحيح.")
        return False
    r = send(
        tg_id,
        "🎉 <b>مبروك! تم تأكيد إيداعك</b>\n" + amount_line +
        f"👑 رابط الانضمام إلى VIP (يعمل لمرة واحدة، لك فقط):\n{link}\n\n"
        f"🔑 مفتاح التطبيق (30 يوماً، ويُجدَّد ما دام حسابك فعّالاً ومسجلاً عبر فريقنا):\n"
        f"<code>{key}</code>\n\n"
        f"📘 شرح التطبيق: {LINK_APP_GUIDE}",
    )
    if r.get("ok"):
        _exec(
            "UPDATE qx_users SET vip_sent = 1, updated_at = ? WHERE tg_id = ?",
            (now_iso(), tg_id),
        )
        return True
    return False


def check_id(chat_id, u, trader_id):
    other = _one(
        "SELECT tg_id FROM qx_users WHERE trader_id = ? AND tg_id <> ?", (trader_id, chat_id)
    )
    if other:
        send(
            chat_id,
            "هذا الـ ID مرتبط بحساب تليجرام آخر. إن كان حسابك فعلاً، تواصل مع المشرف ليساعدك.",
        )
        alert_admins(f"محاولة استخدام ID {trader_id} من مستخدم آخر ({chat_id}).")
        return
    t = _one("SELECT * FROM qx_traders WHERE trader_id = ?", (trader_id,))
    if not t or not t.get("registered"):
        send(
            chat_id,
            "هذا الـ ID غير مسجل عن طريق رابطنا.\n\n"
            f"يرجى التسجيل من الرابط التالي وتزويدنا بالـ ID بعد التسجيل:\n{REF_LINK}\n\n"
            "إن سجّلت للتو فانتظر دقيقتين ثم أعد إرسال الـ ID.\n"
            f"🗑 عندك حساب قديم؟ شرح حذفه: {LINK_DELETE_OLD}",
        )
        return
    _exec(
        "UPDATE qx_users SET trader_id = ?, updated_at = ? WHERE tg_id = ?",
        (trader_id, now_iso(), chat_id),
    )
    if t.get("deposited"):
        if u.get("vip_sent"):
            send(chat_id, "تم إرسال رابط VIP ومفتاحك لك سابقاً 🙂 إن واجهت مشكلة تواصل مع المشرف.")
        else:
            grant_vip(chat_id, trader_id)
        return
    send(
        chat_id,
        "تم التحقق من حسابك وهو مسجل معنا بنجاح! ✅\n\n"
        "الخطوة التالية: أكمل الإيداع في حسابك، وسأرسل لك رابط VIP ومفتاح التطبيق تلقائياً فور وصوله.\n"
        f"📘 يمكنك الآن توثيق حسابك: {LINK_VERIFY_GUIDE}",
    )


# ═══════════════════════════════════════════════════════════════
# معالجة الرسائل
# ═══════════════════════════════════════════════════════════════
def _record_event(eid, trader, kind, amount):
    """يسجل حدث إيداع/سحب. الحدث المكرر (نفس eid) لا يُسجَّل مرتين."""
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO qx_events (eid, trader_id, kind, amount, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (eid, trader, kind, amount, now_iso()),
        )
        conn.commit()
        return cur.rowcount != 0
    finally:
        conn.close()


def trader_money(trader_id):
    """(عدد الإيداعات، مجموعها، عدد السحوبات، مجموعها)"""
    dep = _one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM qx_events "
        "WHERE trader_id = ? AND kind IN ('ftd', 'dep')", (trader_id,)) or {}
    wd = _one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM qx_events "
        "WHERE trader_id = ? AND kind = 'withdrawal'", (trader_id,)) or {}
    n, s = int(dep.get("n") or 0), _num(dep.get("s"))
    if n == 0:
        t = _one("SELECT deposit_amount FROM qx_traders WHERE trader_id = ?", (trader_id,)) or {}
        first = _num(t.get("deposit_amount"))
        if first > 0:
            n, s = 1, first
    return n, s, int(wd.get("n") or 0), _num(wd.get("s"))


def key_expiry_text(key):
    lic = _one("SELECT expires_at, is_active FROM licenses WHERE key = ?", (key,))
    if not lic:
        return None
    if not lic.get("is_active"):
        return "موقوف"
    exp = lic.get("expires_at")
    if not exp:
        return "بلا تاريخ انتهاء"
    try:
        d = datetime.fromisoformat(exp)
    except Exception:
        return str(exp)[:10]
    if d < datetime.utcnow():
        return f"انتهى بتاريخ {exp[:10]}"
    return f"ينتهي في {exp[:10]} (باقي {(d - datetime.utcnow()).days} يوماً)"


def show_account(chat_id, u):
    tid = u.get("trader_id")
    t = _one("SELECT * FROM qx_traders WHERE trader_id = ?", (tid,)) if tid else None
    if not t:
        send(
            chat_id,
            "لم أربط حسابك بعد 🙂 أرسل لي رقم الـ ID الخاص بك في المنصة لأتحقق منه.\n\n"
            "وإن لم تسجل بعد فاضغط زر <b>التسجيل وVIP</b>.",
        )
        return
    n_dep, s_dep, n_wd, s_wd = trader_money(tid)
    lines = [
        "📊 <b>حسابك تحت وكالتنا</b>",
        f"🆔 ID: <code>{tid}</code>",
        "الحالة: " + ("مسجل ✅" if t.get("registered") else "غير مسجل ❌")
        + " | " + ("أودعت ✅" if t.get("deposited") else "لم تودع بعد"),
        f"💰 الإيداعات: {n_dep} بإجمالي {_money(s_dep)}$",
        f"🏧 السحوبات: {n_wd} بإجمالي {_money(s_wd)}$",
    ]
    if u.get("vip_key"):
        exp = key_expiry_text(u["vip_key"])
        if exp:
            lines.append(f"🔑 مفتاح التطبيق: {exp}")
    lines.append("\nℹ️ الأرقام تصلنا من إشعارات المنصة وقد تتأخر دقائق.")
    send(chat_id, "\n".join(lines))


def show_contact(chat_id):
    link = _contact_link()
    if link:
        send(chat_id, f"💬 للتواصل المباشر مع الأوسكار:\n{link}")
    else:
        send(chat_id, f"💬 تواصل معنا عبر قناتنا العامة:\n{PUBLIC_CHANNEL}")


def vip_check(admin_chat):
    """يفحص إعدادات قناة VIP ويرسل لك التقرير في تليجرام."""
    chat = _vip_chat()
    if not chat:
        send(admin_chat, "❌ المتغير QX_VIP_CHAT_ID غير مضبوط في Render.", menu=False)
        return
    cid = int(chat) if chat.lstrip("-").isdigit() else chat
    lines = [f"🔎 فحص قناة VIP (الرقم المحفوظ: {chat})"]
    info = tg("getChat", chat_id=cid)
    if not info.get("ok"):
        lines.append(f"❌ البوت لا يرى هذه القناة: {info.get('description')}")
        lines.append("الأرجح أن الرقم خطأ أو أن البوت ليس مشرفاً فيها.")
        send(admin_chat, "\n".join(lines), menu=False)
        return
    res = info["result"]
    lines.append(f"✅ القناة: {res.get('title')} (النوع: {res.get('type')})")
    me = (tg("getMe").get("result") or {}).get("id")
    mem = (tg("getChatMember", chat_id=cid, user_id=me).get("result") or {})
    lines.append(f"حالة البوت: {mem.get('status')}")
    if mem.get("status") == "administrator":
        lines.append(f"صلاحية دعوة الأعضاء بالرابط: {'✅ مفعّلة' if mem.get('can_invite_users') else '❌ غير مفعّلة'}")
    r = tg("createChatInviteLink", chat_id=cid, member_limit=1,
           expire_date=int(time.time()) + 3600, name="test")
    if r.get("ok"):
        lines.append("✅ إنشاء رابط الدعوة نجح (حذفت رابط الاختبار).")
        tg("revokeChatInviteLink", chat_id=cid, invite_link=r["result"]["invite_link"])
    else:
        lines.append(f"❌ إنشاء رابط الدعوة فشل: {r.get('description')}")
    send(admin_chat, "\n".join(lines), menu=False)


def _c(sql, params=()):
    return int((_one(sql, params) or {}).get("c") or 0)


def admin_stats(chat_id):
    reg = _c("SELECT COUNT(*) AS c FROM qx_traders WHERE registered = 1")
    dep = _c("SELECT COUNT(*) AS c FROM qx_traders WHERE deposited = 1")
    conv = f"{dep * 100 / reg:.0f}%" if reg else "—"
    s24 = (datetime.utcnow() - timedelta(hours=24)).isoformat()
    s7 = (datetime.utcnow() - timedelta(days=7)).isoformat()
    new24 = _c("SELECT COUNT(*) AS c FROM qx_traders WHERE registered = 1 AND created_at > ?", (s24,))
    new7 = _c("SELECT COUNT(*) AS c FROM qx_traders WHERE registered = 1 AND created_at > ?", (s7,))
    d = _one("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM qx_events "
             "WHERE kind IN ('ftd', 'dep')") or {}
    w = _one("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM qx_events "
             "WHERE kind = 'withdrawal'") or {}
    send(
        chat_id,
        "📊 <b>إحصائيات الوكالة</b>\n\n"
        f"👥 المسجلون: {reg}  (آخر 24 ساعة: {new24} | آخر 7 أيام: {new7})\n"
        f"💰 أودعوا: {dep}  (نسبة التحويل {conv})\n"
        f"📥 عدد الإيداعات: {int(d.get('n') or 0)} بإجمالي {_money(d.get('s'))}$\n"
        f"🏧 عدد السحوبات: {int(w.get('n') or 0)} بإجمالي {_money(w.get('s'))}$\n\n"
        f"🤖 مستخدمو البوت: {_c('SELECT COUNT(*) AS c FROM qx_users')}\n"
        f"🎁 أخذوا تجربة: {_c('SELECT COUNT(*) AS c FROM qx_users WHERE trial_key IS NOT NULL')}\n"
        f"👑 أُرسل لهم VIP: {_c('SELECT COUNT(*) AS c FROM qx_users WHERE vip_sent = 1')}\n\n"
        "ℹ️ مبالغ الإيداع والسحب تُحسب من الإشعارات التي وصلت بعد هذا التحديث.",
        menu=False,
    )


def admin_list(chat_id):
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT t.trader_id, t.registered, t.deposited, t.deposit_amount, t.created_at, "
            "(SELECT COUNT(*) FROM qx_users u WHERE u.trader_id = t.trader_id) AS linked "
            "FROM qx_traders t ORDER BY t.created_at DESC LIMIT 15"
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        send(chat_id, "لا يوجد مسجلون بعد.", menu=False)
        return
    out = ["🗂 <b>آخر 15 حساباً</b> (🔗 = ربط حسابه بتليجرام)"]
    for r in rows:
        r = dict(r)
        state = "أودع" if r.get("deposited") else ("مسجل" if r.get("registered") else "—")
        amt = f" {_money(r.get('deposit_amount'))}$" if _num(r.get("deposit_amount")) > 0 else ""
        link = " 🔗" if r.get("linked") else ""
        out.append(f"• <code>{r['trader_id']}</code> — {state}{amt} — {str(r.get('created_at'))[:10]}{link}")
    send(chat_id, "\n".join(out), menu=False)


def admin_user(chat_id, trader_id):
    t = _one("SELECT * FROM qx_traders WHERE trader_id = ?", (trader_id,))
    if not t:
        send(chat_id, "هذا الـ ID غير موجود عندنا.", menu=False)
        return
    u = _one("SELECT * FROM qx_users WHERE trader_id = ?", (trader_id,))
    n_dep, s_dep, n_wd, s_wd = trader_money(trader_id)
    lines = [
        f"👤 ID: <code>{trader_id}</code>",
        "الحالة: " + ("مسجل ✅" if t.get("registered") else "غير مسجل")
        + " | " + ("أودع ✅" if t.get("deposited") else "لم يودع"),
        f"أول إيداع: {_money(t.get('deposit_amount'))}$",
        f"الإيداعات: {n_dep} ({_money(s_dep)}$) | السحوبات: {n_wd} ({_money(s_wd)}$)",
    ]
    if u:
        lines.append(f"تليجرام: {html.escape(u.get('name') or '')} (<code>{u['tg_id']}</code>)")
        lines.append("تجربة: " + ("نعم" if u.get("trial_key") else "لا")
                     + " | VIP: " + ("أُرسل" if u.get("vip_sent") else "لم يُرسل"))
        if u.get("vip_key"):
            lines.append(f"المفتاح: {key_expiry_text(u['vip_key'])}")
    else:
        lines.append("لم يربط حسابه بتليجرام بعد.")
    send(chat_id, "\n".join(lines), menu=False)


def admin_resend(chat_id, trader_id):
    t = _one("SELECT deposited FROM qx_traders WHERE trader_id = ?", (trader_id,))
    u = _one("SELECT * FROM qx_users WHERE trader_id = ?", (trader_id,))
    if not t or not t.get("deposited") or not u:
        send(chat_id, "لا يمكن: الـ ID غير مودع أو لم يربط حسابه بتليجرام.", menu=False)
        return
    link = _make_invite(u["tg_id"])
    if not link:
        send(chat_id, "تعذّر إنشاء الرابط. جرّب /vipcheck", menu=False)
        return
    r = send(u["tg_id"], f"🔁 رابط VIP جديد (لك فقط، يعمل لمرة واحدة):\n{link}")
    send(chat_id, "✅ أُرسل رابط جديد للمستخدم." if r.get("ok") else "❌ تعذّر إرسال الرسالة للمستخدم.", menu=False)


def handle_admin(chat_id, text):
    parts = text.split()
    cmd = parts[0].lower()
    if cmd == "/stats":
        admin_stats(chat_id)
    elif cmd == "/list":
        admin_list(chat_id)
    elif cmd == "/user" and len(parts) == 2:
        admin_user(chat_id, parts[1])
    elif cmd == "/resend" and len(parts) == 2:
        admin_resend(chat_id, parts[1])
    elif cmd == "/vipcheck":
        vip_check(chat_id)
    elif cmd == "/renew" and len(parts) == 2:
        u = _one("SELECT * FROM qx_users WHERE trader_id = ?", (parts[1],))
        if not u or not u.get("vip_key"):
            send(chat_id, "لا يوجد مستخدم VIP بهذا الـ ID.", menu=False)
            return
        lic = _one("SELECT expires_at FROM licenses WHERE key = ?", (u["vip_key"],))
        base = datetime.utcnow()
        if lic and lic.get("expires_at") and lic["expires_at"] > now_iso():
            try:
                base = datetime.fromisoformat(lic["expires_at"])
            except Exception:
                pass
        new_exp = (base + timedelta(hours=VIP_HOURS)).isoformat()
        _exec("UPDATE licenses SET expires_at = ?, is_active = 1 WHERE key = ?", (new_exp, u["vip_key"]))
        send(chat_id, f"✅ تم تجديد المفتاح لمدة 30 يوماً (حتى {new_exp[:10]}).", menu=False)
        send(u["tg_id"], "✅ تم تجديد مفتاح التطبيق الخاص بك لمدة 30 يوماً. بالتوفيق!")
    else:
        send(
            chat_id,
            "أوامر المشرف:\n/stats — الإحصائيات\n/list — آخر الحسابات\n/user رقم_الـID — تفاصيل حساب\n"
            "/renew رقم_الـID — تجديد مفتاح 30 يوماً\n/resend رقم_الـID — رابط VIP جديد\n/vipcheck — فحص القناة",
            menu=False,
        )


def route_text(chat_id, u, name, text):
    t = text.strip()
    digits = re.sub(r"[\s\-]", "", t)
    low = t.lower()
    if re.fullmatch(r"\d{5,12}", digits):
        check_id(chat_id, u, digits)
    elif t == BTN_ACCOUNT or "حسابي" in t:
        show_account(chat_id, u)
    elif t == BTN_CONTACT or "تواصل" in t or "اوسكار" in t or "الأوسكار" in t:
        show_contact(chat_id)
    elif t == BTN_TRIAL or "مفتاح" in t or "تجرب" in t or "trial" in low:
        give_trial(chat_id, u)
    elif t == BTN_VIP or "vip" in low or "تسجيل" in t or "اشتراك" in t or "انضم" in t:
        send(chat_id, text_register())
    elif t == BTN_PUBLIC or "قناة" in t or "القناة" in t:
        send(chat_id, f"📢 قناتنا العامة:\n{PUBLIC_CHANNEL}")
    elif t == BTN_GUIDES or "شرح" in t:
        send(chat_id, text_guides())
    else:
        send(chat_id, text_welcome(name))


def handle_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") != "private":
        return
    sender = msg.get("from", {})
    tg_id = sender.get("id")
    if not tg_id:
        return
    name = (sender.get("first_name") or "صديقي").strip()
    text = (msg.get("text") or "").strip()
    if not text:
        return
    ensure_tables()
    if text.lower().startswith("/myid"):
        send(tg_id, f"رقم حسابك في تليجرام: <code>{tg_id}</code>", menu=False)
        return
    u = touch_user(tg_id, name)
    if text.startswith("/"):
        cmd = text.split()[0].lower()
        if cmd in ("/stats", "/renew", "/vipcheck", "/list", "/user", "/resend", "/admin") and tg_id in _admin_ids():
            handle_admin(tg_id, text)
        else:
            send(tg_id, text_welcome(name))
        return
    route_text(tg_id, u, name, text)


def handle_channel_post(post):
    # للحصول على رقم قناة VIP: اكتب /id داخل القناة (والبوت مشرف فيها)
    if (post.get("text") or "").strip().lower() == "/id":
        cid = post["chat"]["id"]
        tg("sendMessage", chat_id=cid, text=f"رقم هذه القناة: {cid}")


# ═══════════════════════════════════════════════════════════════
# المسارات
# ═══════════════════════════════════════════════════════════════
_seen = deque(maxlen=500)


@bp.route("/ping")
def ping():
    info = db_info()
    sec = _secret()
    return jsonify({
        "ok": True,
        "bot_token_set": bool(_token()),
        "secret_set": bool(sec),
        "secret_format_ok": bool(re.fullmatch(r"[A-Za-z0-9_-]{16,}", sec or "")),
        "vip_chat_set": bool(_vip_chat()),
        "admin_ids_set": bool(_admin_ids()),
        "db_mode": info.get("mode"),
    })


@bp.route("/setup/<secret>")
def setup(secret):
    if not _secret() or not _same(secret, _secret()):
        return "forbidden", 403
    ensure_tables()
    me = tg("getMe")
    url = f"https://{request.host}/qx/tg/{_secret()}"
    r = tg(
        "setWebhook",
        url=url,
        secret_token=_secret(),
        allowed_updates=["message", "channel_post"],
        drop_pending_updates=True,
    )
    return jsonify({
        "bot": (me.get("result") or {}).get("username"),
        "webhook_ok": r.get("ok"),
        "description": r.get("description"),
        "db_mode": db_info().get("mode"),
    })


@bp.route("/tg/<secret>", methods=["POST"])
def telegram_webhook(secret):
    if not _secret() or not _same(secret, _secret()):
        return "forbidden", 403
    if not _same(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), _secret()):
        return "forbidden", 403
    upd = request.get_json(silent=True) or {}
    uid = upd.get("update_id")
    if uid in _seen:
        return "OK"
    _seen.append(uid)
    try:
        if "message" in upd:
            handle_message(upd["message"])
        elif "channel_post" in upd:
            handle_channel_post(upd["channel_post"])
    except Exception as e:
        print("[QX] handler error:", type(e).__name__, str(e)[:200], flush=True)
    return "OK"


def _notify_deposit(trader_id):
    try:
        u = _one("SELECT * FROM qx_users WHERE trader_id = ?", (trader_id,))
        if u and not u.get("vip_sent"):
            grant_vip(u["tg_id"], trader_id)
    except Exception as e:
        print("[QX] notify error:", type(e).__name__, str(e)[:200], flush=True)


@bp.route("/postback/<secret>", methods=["GET", "POST"])
def postback(secret):
    if not _secret() or not _same(secret, _secret()):
        return "forbidden", 403
    data = {}
    data.update(request.args.to_dict())
    data.update(request.form.to_dict())
    status = (data.get("status") or "").strip().lower()
    if not status:
        for s in ("ftd", "dep", "reg", "conf", "withdrawal"):
            if str(data.get(s, "")).lower() == "true":
                status = s
                break
    trader = (data.get("uid") or data.get("trader_id") or "").strip()
    print(f"[QX] postback status={status} trader={trader} sumdep={data.get('sumdep')}", flush=True)
    if not trader or trader == "0":
        return "OK"
    try:
        ensure_tables()
        now = now_iso()
        _exec(
            "INSERT OR IGNORE INTO qx_traders (trader_id, created_at, updated_at) VALUES (?, ?, ?)",
            (trader, now, now),
        )
        prev = _one("SELECT deposited FROM qx_traders WHERE trader_id = ?", (trader,)) or {}
        if status in ("ftd", "dep", "withdrawal"):
            ev_amount = _num(data.get("sumwithdraw") if status == "withdrawal" else data.get("sumdep"))
            _record_event((data.get("eid") or "").strip() or None, trader, status, ev_amount)
        if status in ("reg", "conf"):
            _exec(
                "UPDATE qx_traders SET registered = 1, updated_at = ? WHERE trader_id = ?",
                (now, trader),
            )
        elif status in ("ftd", "dep"):
            amt = _num(data.get("sumdep"))
            _exec(
                "UPDATE qx_traders SET registered = 1, deposited = 1, "
                "deposit_amount = CASE WHEN deposit_amount IS NULL OR deposit_amount = 0 THEN ? ELSE deposit_amount END, "
                "ftd_at = COALESCE(ftd_at, ?), updated_at = ? WHERE trader_id = ?",
                (amt, now, now, trader),
            )
            if not prev.get("deposited"):
                threading.Thread(target=_notify_deposit, args=(trader,), daemon=True).start()
    except Exception as e:
        print("[QX] postback error:", type(e).__name__, str(e)[:200], flush=True)
    return "OK"


def register(app):
    app.register_blueprint(bp)
    print("[QX] referral bot routes registered", flush=True)

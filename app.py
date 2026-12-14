# -*- coding: utf-8 -*-
"""
Telegram File Manager Bot + Admin Web Dashboard
Deploy as a Render Web Service.

Required environment variables:
  BOT_TOKEN       Telegram bot token from @BotFather
  ADMIN_ID        Your numeric Telegram user ID
  ADMIN_PASSWORD  Password for the web admin dashboard
  BOT_USERNAME    Bot username without @ (optional but recommended)
Optional:
  SECRET_KEY      Flask session secret
  PORT            Render supplies this automatically
"""
import os
import re
import time
import json
import html
import uuid
import sqlite3
import logging
import threading
from functools import wraps
from datetime import datetime
from urllib.parse import quote

import requests
from flask import Flask, request, redirect, url_for, session, render_template_string, flash

# ------------------------- Configuration -------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
ADMIN_ID = os.getenv("ADMIN_ID", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
SECRET_KEY = os.getenv("SECRET_KEY", "change-this-secret-before-deploying")
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DB_PATH", "file_manager.db")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
POLL_TIMEOUT = 25

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("file-manager")

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = 48 * 1024 * 1024  # keep below Telegram's Bot API upload limit


# ------------------------- Database -------------------------
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            joined_at TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            is_blocked INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT UNIQUE NOT NULL,
            file_id TEXT NOT NULL,
            file_name TEXT NOT NULL,
            description TEXT DEFAULT '',
            file_size INTEGER DEFAULT 0,
            mime_type TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            downloads INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT UNIQUE NOT NULL,
            title TEXT DEFAULT '',
            invite_url TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS broadcast_chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT DEFAULT '',
            chat_type TEXT DEFAULT 'group',
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS broadcast_chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT DEFAULT '',
            chat_type TEXT DEFAULT 'group',
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            file_token TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('welcome','أهلاً بك! اشترك في القنوات المطلوبة أولاً لتحميل الملف.')")


def now():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


# ------------------------- Telegram API helpers -------------------------
def tg(method, data=None, files=None, timeout=60):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")
    response = requests.post(f"{API}/{method}", data=data or {}, files=files, timeout=timeout)
    try:
        payload = response.json()
    except Exception:
        raise RuntimeError(f"Telegram returned HTTP {response.status_code}")
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram API error"))
    return payload["result"]


def send_message(chat_id, text, keyboard=None, parse_mode="HTML"):
    data = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if keyboard:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return tg("sendMessage", data)


def answer_callback(callback_id, text="", alert=False):
    try:
        tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text, "show_alert": alert})
    except Exception as exc:
        log.warning("callback answer failed: %s", exc)


def edit_message_text(chat_id, message_id, text, keyboard=None):
    data = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True}
    if keyboard:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    else:
        data["reply_markup"] = json.dumps({"inline_keyboard": []})
    return tg("editMessageText", data)


def user_keyboard():
    return {"inline_keyboard": [[
        {"text": "📂 ملفاتي", "callback_data": "myfiles", "style": "primary"},
        {"text": "ℹ️ المساعدة", "callback_data": "help", "style": "primary"}
    ]]}


broadcast_pending = set()


def remember_chat(chat):
    """Remember groups/supergroups/channels that have sent an update to this bot."""
    chat_id = int(chat["id"])
    with db() as con:
        con.execute("""
        INSERT INTO broadcast_chats(chat_id,title,chat_type,first_seen,last_seen)
        VALUES(?,?,?,?,?)
        ON CONFLICT(chat_id) DO UPDATE SET
          title=excluded.title, chat_type=excluded.chat_type, last_seen=excluded.last_seen
        """, (chat_id, chat.get("title") or chat.get("username") or str(chat_id),
              chat.get("type", "group"), now(), now()))


def copy_to_targets(source_chat_id, source_message_id):
    """Copy any Telegram message type (text, photo, document, sticker, video, etc.)."""
    with db() as con:
        targets = {int(r[0]) for r in con.execute("SELECT user_id FROM users WHERE is_blocked=0")}
        targets.update(int(r[0]) for r in con.execute("SELECT chat_id FROM broadcast_chats"))
    sent, failed = 0, 0
    for target in targets:
        try:
            tg("copyMessage", {"chat_id": target, "from_chat_id": source_chat_id,
                                "message_id": source_message_id}, timeout=35)
            sent += 1
            time.sleep(0.035)
        except Exception as exc:
            failed += 1
            log.info("broadcast copy failed to %s: %s", target, exc)
    return sent, failed


broadcast_pending = set()


def remember_chat(chat):
    """Remember groups/supergroups/channels that have sent an update to this bot."""
    chat_id = int(chat["id"])
    with db() as con:
        con.execute("""
        INSERT INTO broadcast_chats(chat_id,title,chat_type,first_seen,last_seen)
        VALUES(?,?,?,?,?)
        ON CONFLICT(chat_id) DO UPDATE SET
          title=excluded.title, chat_type=excluded.chat_type, last_seen=excluded.last_seen
        """, (chat_id, chat.get("title") or chat.get("username") or str(chat_id),
              chat.get("type", "group"), now(), now()))


def copy_to_targets(source_chat_id, source_message_id):
    """Copy any Telegram message type (text, photo, document, sticker, video, etc.)."""
    with db() as con:
        targets = {int(r[0]) for r in con.execute("SELECT user_id FROM users WHERE is_blocked=0")}
        targets.update(int(r[0]) for r in con.execute("SELECT chat_id FROM broadcast_chats"))
    sent, failed = 0, 0
    for target in targets:
        try:
            tg("copyMessage", {"chat_id": target, "from_chat_id": source_chat_id,
                                "message_id": source_message_id}, timeout=35)
            sent += 1
            time.sleep(0.035)
        except Exception as exc:
            failed += 1
            log.info("broadcast copy failed to %s: %s", target, exc)
    return sent, failed


def remember_user(user):
    uid = int(user["id"])
    with db() as con:
        con.execute("""
        INSERT INTO users(user_id,username,first_name,joined_at,last_seen)
        VALUES(?,?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
          username=excluded.username,
          first_name=excluded.first_name,
          last_seen=excluded.last_seen
        """, (uid, user.get("username", ""), user.get("first_name", ""), now(), now()))


def is_admin(user_id):
    return bool(ADMIN_ID) and str(user_id) == ADMIN_ID


def get_file(token):
    with db() as con:
        return con.execute("SELECT * FROM files WHERE token=? AND is_active=1", (token,)).fetchone()


def get_required_channels():
    with db() as con:
        return con.execute("SELECT * FROM channels ORDER BY id").fetchall()


def normalize_channel_input(raw):
    value = (raw or "").strip().replace("https://", "").replace("http://", "").replace("www.", "")
    if value.startswith("t.me/"):
        value = value[5:].split("/", 1)[0].split("?", 1)[0]
    if value.startswith("@"):
        return value
    if value.startswith("-100") and value[1:].isdigit():
        return value
    if value.startswith("-") and value[1:].isdigit():
        return value
    if re.fullmatch(r"[A-Za-z0-9_]{5,}", value):
        return "@" + value
    raise ValueError("أدخل @username أو رابط t.me للقناة العامة، أو رقم -100 للقناة الخاصة.")


def channel_diagnostics(chat_id):
    info = tg("getChat", {"chat_id": chat_id})
    if info.get("type") != "channel":
        raise RuntimeError("المعرّف ليس قناة Telegram.")
    me = tg("getMe")
    bot_member = tg("getChatMember", {"chat_id": info["id"], "user_id": me["id"]})
    if bot_member.get("status") not in ("creator", "administrator"):
        raise RuntimeError("البوت ليس مشرفاً في القناة. ارفعه مشرفاً ثم أعد المحاولة.")
    return info


def check_subscription_details(user_id):
    failed = []
    for channel in get_required_channels():
        try:
            member = tg("getChatMember", {"chat_id": channel["chat_id"], "user_id": int(user_id)})
            status = member.get("status", "unknown")
            joined = status in ("creator", "administrator", "member")
            if status == "restricted":
                joined = bool(member.get("is_member", False))
            if not joined:
                failed.append({"title": channel["title"], "chat_id": channel["chat_id"],
                               "reason": "حالة العضوية: " + status})
        except Exception as exc:
            log.exception("subscription check failed for %s", channel["chat_id"])
            failed.append({"title": channel["title"], "chat_id": channel["chat_id"],
                           "reason": str(exc)})
    return len(failed) == 0, failed


def check_subscription(user_id):
    return check_subscription_details(user_id)[0]


def subscription_error_text(failed):
    lines = ["❌ <b>لم يكتمل التحقق من الاشتراك.</b>"]
    for item in failed:
        lines.append("• <b>{}</b>: {}".format(html.escape(item["title"] or item["chat_id"]),
                                               html.escape(item["reason"][:220])))
    lines.append("\\nتأكد من القناة الصحيحة وصلاحية البوت كمشرف.")
    return "\\n".join(lines)


def subscription_keyboard(token):
    rows = []
    for ch in get_required_channels():
        rows.append([{
            "text": f"🔴 اشترك في {ch['title'] or 'القناة'}",
            "url": ch["invite_url"],
            "style": "danger"
        }])
    rows.append([{
        "text": "🟢 تحقق من الاشتراك",
        "callback_data": f"verify:{token}",
        "style": "success"
    }])
    return {"inline_keyboard": rows}


def deliver_file(chat_id, token, user_id):
    item = get_file(token)
    if not item:
        send_message(chat_id, "❌ الرابط غير صالح أو تم حذف الملف.")
        return
    try:
        tg("sendDocument", {
            "chat_id": chat_id,
            "document": item["file_id"],
            "caption": f"📁 <b>{html.escape(item['file_name'])}</b>\n\n{html.escape(item['description'] or 'لا يوجد وصف.')}",
            "parse_mode": "HTML"
        })
        with db() as con:
            con.execute("UPDATE files SET downloads=downloads+1 WHERE token=?", (token,))
            con.execute("INSERT INTO downloads(user_id,file_token,created_at) VALUES(?,?,?)",
                        (user_id, token, now()))
    except Exception as exc:
        log.exception("send file failed")
        send_message(chat_id, f"تعذر إرسال الملف حالياً: {html.escape(str(exc))}")


def handle_start(message, payload=""):
    user = message.get("from", {})
    uid = int(user.get("id"))
    remember_user(user)
    with db() as con:
        blocked = con.execute("SELECT is_blocked FROM users WHERE user_id=?", (uid,)).fetchone()
    if blocked and blocked["is_blocked"]:
        send_message(uid, "⛔ تم إيقاف وصولك إلى البوت.")
        return

    with db() as con:
        maintenance = con.execute("SELECT value FROM settings WHERE key='maintenance'").fetchone()
    if maintenance and maintenance["value"] == "1" and not is_admin(uid):
        send_message(uid, "🛠 البوت تحت الصيانة حالياً. حاول لاحقاً.")
        return

    if payload.startswith("f_"):
        token = payload[2:]
        item = get_file(token)
        if not item:
            send_message(uid, "❌ هذا الرابط غير صالح أو أن الملف لم يعد متاحاً.")
            return
        ok, failed = check_subscription_details(uid)
        if not ok:
            send_message(uid, "🔒 <b>اشتراك إجباري</b>\n\nاشترك في القنوات ثم اضغط تحقق.\n\n" + subscription_error_text(failed),
                         subscription_keyboard(token))
            return
        deliver_file(uid, token, uid)
        return

    welcome = "👋 <b>مرحباً بك في مدير الملفات</b>\n\nافتح رابط الملف الذي وصلك، واشترك في القنوات المطلوبة إذا ظهرت لك."
    if is_admin(uid):
        welcome += "\n\n🛠 <b>أنت المدير.</b> لوحة الإدارة متاحة من رابط الموقع."
    send_message(uid, welcome, user_keyboard())


def handle_update(update):
    # Channel posts are visible only when the bot is an administrator in that channel.
    if "channel_post" in update:
        post = update["channel_post"]
        remember_chat(post.get("chat", {}))
        return

    if "message" in update:
        msg = update["message"]
        chat = msg.get("chat", {})
        chat_type = chat.get("type", "private")
        user = msg.get("from", {})
        text = msg.get("text", "") or msg.get("caption", "") or ""
        uid = user.get("id")

        if chat_type in ("group", "supergroup"):
            remember_chat(chat)
            # Commands are received even while Telegram privacy mode is enabled.
            if text.startswith("/registergroup"):
                send_message(chat["id"], "✅ تم تسجيل هذه المجموعة ضمن وجهات الإذاعة.")
            return

        if chat_type != "private":
            return

        remember_user(user)
        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            handle_start(msg, parts[1] if len(parts) > 1 else "")
            return

        if is_admin(uid):
            # /broadcast followed by any message copies it as-is to all known users/groups/channels.
            if text.startswith("/cancel"):
                broadcast_pending.discard(int(uid))
                send_message(chat["id"], "تم إلغاء وضع الإذاعة.")
                return
            if text.startswith("/broadcast"):
                if msg.get("reply_to_message"):
                    source = msg["reply_to_message"]
                    sent, failed = copy_to_targets(chat["id"], source["message_id"])
                    send_message(chat["id"], f"📣 انتهت الإذاعة\n✅ نجح: {sent}\n❌ فشل: {failed}")
                else:
                    broadcast_pending.add(int(uid))
                    send_message(chat["id"], "📣 أرسل الآن أي شيء تريد إذاعته: نص، صورة، ملف، فيديو، ملصق، صوت أو غيره.\nللإلغاء أرسل /cancel")
                return
            if int(uid) in broadcast_pending:
                broadcast_pending.discard(int(uid))
                sent, failed = copy_to_targets(chat["id"], msg["message_id"])
                send_message(chat["id"], f"📣 انتهت الإذاعة\n✅ نجح: {sent}\n❌ فشل: {failed}")
                return
            if text.startswith("/addchannel"):
                parts = text.split(maxsplit=2)
                if len(parts) < 3:
                    send_message(chat["id"], "الاستخدام: /addchannel @channel https://t.me/channel\\nللقناة الخاصة استخدم -100... مع رابط الدعوة.")
                    return
                try:
                    requested = normalize_channel_input(parts[1])
                    invite_url = parts[2].strip()
                    if not invite_url.startswith("https://t.me/"):
                        raise ValueError("رابط الانضمام يجب أن يبدأ بـ https://t.me/")
                    info = channel_diagnostics(requested)
                    cid = str(info["id"])
                    title = info.get("title") or info.get("username") or cid
                    with db() as con:
                        con.execute("INSERT INTO channels(chat_id,title,invite_url) VALUES(?,?,?)", (cid, title, invite_url))
                        con.execute("INSERT OR IGNORE INTO broadcast_chats(chat_id,title,chat_type,first_seen,last_seen) VALUES(?,?,?,?,?)",
                                    (int(cid), title, "channel", now(), now()))
                    send_message(chat["id"], f"✅ تمت الإضافة بعد التأكد أن البوت مشرف.\\n<b>{html.escape(title)}</b>\\n<code>{cid}</code>")
                except sqlite3.IntegrityError:
                    send_message(chat["id"], "القناة مضافة مسبقاً.")
                except Exception as exc:
                    send_message(chat["id"], f"❌ لم تتم الإضافة: {html.escape(str(exc))}")
                return
            if text.startswith("/delchannel"):
                parts = text.split(maxsplit=1)
                if len(parts) < 2:
                    send_message(chat["id"], "الاستخدام: /delchannel @channel أو /delchannel -100123456")
                    return
                with db() as con:
                    cur = con.execute("DELETE FROM channels WHERE chat_id=?", (parts[1].strip(),))
                send_message(chat["id"], "✅ تم حذف القناة." if cur.rowcount else "لم أجد هذه القناة.")
                return
            if text.startswith("/channels"):
                channels = get_required_channels()
                body = "\\n".join(f"• {c['title']} — <code>{c['chat_id']}</code>" for c in channels) or "لا توجد قنوات مضافة."
                send_message(chat["id"], "📢 <b>قنوات الاشتراك الإجباري</b>\\n" + body)
                return
            if text.startswith("/stats"):
                stats = get_stats()
                with db() as con:
                    destinations = con.execute("SELECT COUNT(*) FROM broadcast_chats").fetchone()[0]
                send_message(chat["id"], f"📊 <b>إحصائيات البوت</b>\\nالمستخدمون: {stats['users']}\\nالملفات: {stats['files']}\\nالتحميلات: {stats['downloads']}\\nالمجموعات والقنوات المسجلة: {destinations}")
                return
            if text.startswith("/checkchannel"):
                lines = ["🧪 <b>فحص القنوات</b>"]
                for ch in get_required_channels():
                    try:
                        info = channel_diagnostics(ch["chat_id"])
                        lines.append("✅ {} — البوت مشرف".format(html.escape(info.get("title") or ch["chat_id"])))
                    except Exception as exc:
                        lines.append("❌ {} — {}".format(html.escape(ch["title"]), html.escape(str(exc)[:180])))
                send_message(chat["id"], "\\n".join(lines) if len(lines) > 1 else "لا توجد قنوات مضافة.")
                return
            if text.startswith("/ban") or text.startswith("/unban"):
                parts = text.split(maxsplit=1)
                if len(parts) != 2 or not parts[1].isdigit():
                    send_message(chat["id"], "الاستخدام: /ban USER_ID أو /unban USER_ID")
                    return
                with db() as con:
                    row = con.execute("SELECT user_id FROM users WHERE user_id=?", (int(parts[1]),)).fetchone()
                    if not row:
                        send_message(chat["id"], "المستخدم غير موجود في قاعدة البيانات.")
                        return
                    value = 1 if text.startswith("/ban") else 0
                    con.execute("UPDATE users SET is_blocked=? WHERE user_id=?", (value, int(parts[1])))
                send_message(chat["id"], "تم حظر المستخدم." if value else "تم فك الحظر.")
                return
            if text.startswith("/maintenance"):
                parts = text.split(maxsplit=1)
                if len(parts) != 2 or parts[1].lower() not in ("on", "off"):
                    send_message(chat["id"], "الاستخدام: /maintenance on أو /maintenance off")
                    return
                value = "1" if parts[1].lower() == "on" else "0"
                with db() as con:
                    con.execute("INSERT INTO settings(key,value) VALUES('maintenance',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (value,))
                send_message(chat["id"], "تم تفعيل الصيانة." if value == "1" else "تم إيقاف الصيانة.")
                return
            if text.startswith("/admin"):
                send_message(chat["id"], "🛠 <b>أوامر المدير</b>\\n/addchannel @channel https://t.me/channel — إضافة اشتراك\\n/delchannel @channel — حذف اشتراك\\n/channels — عرض القنوات\\n/broadcast — إذاعة أي نوع رسالة\\n/broadcast بالرد على رسالة — إذاعة الرسالة المحددة\\n/cancel — إلغاء الإذاعة\\n/stats — الإحصائيات\\n/checkchannel — فحص القنوات\\n/ban ID و /unban ID\\n/maintenance on|off")
                return

        if text.startswith("/id"):
            send_message(chat["id"], f"🆔 ID: <code>{uid}</code>")
        else:
            send_message(chat["id"], "أرسل رابط الملف لفتحه، أو استخدم /start.")

    elif "callback_query" in update:
        cb = update["callback_query"]
        user_id = int(cb["from"]["id"])
        data = cb.get("data", "")
        chat_id = cb.get("message", {}).get("chat", {}).get("id", user_id)
        answer_callback(cb["id"])
        if data.startswith("verify:"):
            token = data.split(":", 1)[1]
            ok, failed = check_subscription_details(user_id)
            message_id = cb.get("message", {}).get("message_id")
            if ok:
                answer_callback(cb["id"], "تم التحقق بنجاح ✅")
                if message_id:
                    try:
                        edit_message_text(chat_id, message_id, "✅ <b>تم التحقق بنجاح! جاري إرسال الملف...</b>")
                    except Exception:
                        pass
                deliver_file(chat_id, token, user_id)
            else:
                answer_callback(cb["id"], "راجع القنوات التي لم يكتمل الاشتراك فيها.", alert=True)
                failure = subscription_error_text(failed) + "\\n\\nبعد الانضمام اضغط تحقق مرة أخرى."
                if message_id:
                    try:
                        edit_message_text(chat_id, message_id, failure, subscription_keyboard(token))
                    except Exception:
                        send_message(chat_id, failure, subscription_keyboard(token))
                else:
                    send_message(chat_id, failure, subscription_keyboard(token))
        elif data == "help":
            send_message(chat_id, "📌 افتح رابط الملف، أكمل الاشتراك الإجباري إن ظهر، ثم استلم الملف تلقائياً.")
        elif data == "myfiles":
            send_message(chat_id, "📂 روابط الملفات تصلك من صاحب الملف. هذه القائمة لا تعرض ملفات الإدارة الخاصة.")


def polling_loop():
    offset = None
    log.info("Telegram polling thread started")
    while True:
        try:
            params = {"timeout": POLL_TIMEOUT, "allowed_updates": json.dumps(["message", "callback_query", "channel_post"])}
            if offset is not None:
                params["offset"] = offset
            updates = tg("getUpdates", params, timeout=POLL_TIMEOUT + 10)
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception:
                    log.exception("update handler error")
        except Exception as exc:
            log.error("polling error: %s", exc)
            time.sleep(4)


# ------------------------- Statistics / Dashboard -------------------------
def get_stats():
    with db() as con:
        return {
            "users": con.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "files": con.execute("SELECT COUNT(*) FROM files WHERE is_active=1").fetchone()[0],
            "downloads": con.execute("SELECT COUNT(*) FROM downloads").fetchone()[0],
            "channels": con.execute("SELECT COUNT(*) FROM channels").fetchone()[0],
            "destinations": con.execute("SELECT COUNT(*) FROM broadcast_chats").fetchone()[0],
            "blocked": con.execute("SELECT COUNT(*) FROM users WHERE is_blocked=1").fetchone()[0],
        }


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


STYLE = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;500;600;700;800;900&display=swap');
:root{--line:#302326;--red:#a92d43;--red2:#c13a52;--muted:#9a9294}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 85% -10%,#32131b 0,transparent 34%),#080808;color:#f4eff0;font-family:Cairo,Arial;direction:rtl}
.wrap{max-width:1180px;margin:32px auto;padding:0 18px}.top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;padding:18px 20px;background:#100d0e;border:1px solid var(--line);border-radius:20px}
.brand{display:flex;align-items:center;gap:13px}.brand-mark{width:48px;height:48px;border-radius:15px;background:linear-gradient(145deg,#bd4058,#641b2a);display:grid;place-items:center;font-size:23px}
h1{font-size:24px;margin:0;color:#e6b1ba}.muted{color:var(--muted);font-size:13px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:13px;margin:20px 0}
.card,.panel{background:linear-gradient(145deg,#151112,#0f0e0e);border:1px solid var(--line);border-radius:18px;padding:19px;box-shadow:0 10px 34px #0006}
.num{font-size:30px;font-weight:900;color:#c65369}.label{color:#aaa0a2;font-size:13px}.panel{margin:16px 0}.panel h2{font-size:18px;margin:0 0 16px;color:#eee4e6}
input,textarea{width:100%;padding:13px 14px;border-radius:12px;border:1px solid #3b2a2e;background:#090808;color:#fff;font:inherit;margin:7px 0 13px}input:focus,textarea:focus{border-color:#a94358;outline:none}textarea{min-height:88px;resize:vertical}
button,.btn{border:0;border-radius:11px;padding:10px 17px;background:var(--red);color:white;font:inherit;font-weight:800;cursor:pointer;text-decoration:none;display:inline-block;transition:.18s}button:hover,.btn:hover{background:var(--red2)}.btn.green{background:#245b43}.btn.gray{background:#292426}.btn.danger{background:#782538}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:650px}td,th{text-align:right;padding:12px 10px;border-bottom:1px solid #302629;vertical-align:middle}th{color:#d8b4bb}.table-wrap{overflow-x:auto}a{color:#dc8292}.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.copy-btn{padding:7px 12px;font-size:12px;background:#642332;margin-top:7px}.copy-state{display:block;color:#91c9a7;font-size:11px;min-height:17px}.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}.toolbar input{margin:0;max-width:340px}
.flash{padding:11px 14px;background:#211317;border:1px solid #58303a;border-radius:11px;margin:12px 0;color:#f0c5cd}.pill{font-size:11px;color:#aaa}.footer{padding:18px;text-align:center;color:#777;font-size:12px}
@media(max-width:650px){.wrap{margin:16px auto;padding:0 12px}.row{grid-template-columns:1fr}.top{padding:15px}.panel{padding:15px}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.num{font-size:25px}}
</style>
"""

LOGIN_HTML = """<!doctype html><html lang="ar"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>دخول الإدارة</title>""" + STYLE + """
<div class="wrap" style="max-width:430px;margin-top:12vh"><div class="panel">
<h1>NOIR FILES</h1><p class="muted">بوابة دخول الإدارة الآمنة</p><p class="muted">تسجيل دخول المدير</p>
{% with messages=get_flashed_messages() %}{% for m in messages %}<div class="flash">{{m}}</div>{% endfor %}{% endwith %}
<form method="post"><label>كلمة مرور الإدارة</label><input type="password" name="password" required>
<button style="width:100%">دخول</button></form></div></div></html>"""

DASH_HTML = """<!doctype html><html lang="ar"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>NOIR FILES | مركز إدارة الملفات</title>""" + STYLE + """
<div class="wrap">
<div class="top"><div class="brand"><div class="brand-mark">✦</div><div><h1>NOIR FILES</h1><div class="muted">مركز إدارة الملفات • روابطك في مكان واحد</div></div></div>
<a class="btn gray" href="{{url_for('logout')}}">تسجيل الخروج</a></div>
{% with messages=get_flashed_messages() %}{% for m in messages %}<div class="flash">{{m}}</div>{% endfor %}{% endwith %}
<div class="grid">
<div class="card"><div class="num">{{stats.users}}</div><div class="label">إجمالي المستخدمين</div></div>
<div class="card"><div class="num">{{stats.files}}</div><div class="label">الملفات النشطة</div></div>
<div class="card"><div class="num">{{stats.downloads}}</div><div class="label">مرات التحميل</div></div>
<div class="card"><div class="num">{{stats.channels}}</div><div class="label">قنوات الاشتراك</div></div>
<div class="card"><div class="num">{{stats.destinations}}</div><div class="label">وجهات الإذاعة (قروبات/قنوات)</div></div>
<div class="card"><div class="num">{{stats.blocked}}</div><div class="label">المحظورون</div></div>
</div>
<div class="panel"><h2>⬆️ رفع ملف جديد</h2>
<form method="post" action="{{url_for('upload')}}" enctype="multipart/form-data">
<div class="row"><div><label>الملف</label><input type="file" name="file" required></div>
<div><label>اسم العرض (اختياري)</label><input name="title" placeholder="مثلاً: النسخة الأخيرة"></div></div>
<label>وصف الملف</label><textarea name="description" placeholder="اكتب وصفاً يظهر للمستخدم مع الملف..."></textarea>
<button>رفع الملف وإنشاء رابط تيليجرام</button>
</form><p class="muted">يرفع الملف إلى تيليجرام أولاً ثم يحفظ file_id في قاعدة البيانات. حد الرفع مضبوط على 48MB.</p>
</div>
<div class="panel"><h2>📂 مكتبة الملفات</h2>
<div class="toolbar"><input id="fileSearch" type="search" placeholder="ابحث باسم الملف أو الوصف..." oninput="filterFiles()"><span class="muted">انسخ الرابط مباشرة</span></div>
{% if files %}<div class="table-wrap"><table id="filesTable"><tr><th>الاسم</th><th>الوصف</th><th>التحميلات</th><th>الرابط</th><th>إجراء</th></tr>
{% for f in files %}<tr><td>{{f.file_name}}</td><td>{{f.description or '—'}}</td><td>{{f.downloads}}</td>
<td><a href="{{f.link}}" target="_blank" rel="noopener">فتح الرابط</a><br><button type="button" class="copy-btn" data-copy="{{f.link}}" onclick="copyValue(this)">نسخ الرابط</button><span class="copy-state" aria-live="polite"></span><br><span class="pill">{{f.created_at}}</span></td>
<td><form method="post" action="{{url_for('delete_file',fid=f.id)}}" onsubmit="return confirm('حذف الملف؟')"><button class="danger">حذف</button></form></td></tr>{% endfor %}</table>
{% else %}<p class="muted">لا توجد ملفات حتى الآن.</p>{% endif %}</div>
<div class="panel"><h2>📢 قنوات الاشتراك الإجباري</h2>
<form method="post" action="{{url_for('add_channel')}}">
<div class="row"><div><label>معرّف القناة أو @username</label><input name="chat_id" placeholder="@channel أو t.me/channel أو -100123456..." required></div>
<div><label>اسم القناة</label><input name="title" placeholder="قناة الأخبار"></div></div>
<label>رابط الانضمام</label><input name="invite_url" placeholder="https://t.me/channel" required>
<button>إضافة قناة</button></form>
{% if channels %}<table><tr><th>القناة</th><th>المعرّف</th><th>الرابط</th><th>إجراء</th></tr>{% for c in channels %}
<tr><td>{{c.title}}</td><td>{{c.chat_id}}</td><td><a href="{{c.invite_url}}">{{c.invite_url}}</a></td>
<td><form method="post" action="{{url_for('delete_channel',cid=c.id)}}"><button class="danger">حذف</button></form></td></tr>{% endfor %}</table>{% endif %}
<p class="muted">أدخل @username أو رابط t.me للقناة العامة، أو -100... للقناة الخاصة. سيفحص الموقع صلاحية البوت قبل الحفظ.</p></div>
<div class="panel"><h2>📣 إذاعة رسالة للمستخدمين</h2><form method="post" action="{{url_for('broadcast')}}">
<textarea name="message" required placeholder="نص الرسالة..."></textarea><button>إرسال للجميع</button></form></div>
<div class="panel"><h2>👥 آخر المستخدمين</h2>{% if users %}<table><tr><th>ID</th><th>الاسم</th><th>المعرف</th><th>آخر ظهور</th><th>الحالة</th><th>إجراء</th></tr>
{% for u in users %}<tr><td>{{u.user_id}}</td><td>{{u.first_name}}</td><td>{{'@'+u.username if u.username else '—'}}</td><td>{{u.last_seen}}</td>
<td>{{'محظور' if u.is_blocked else 'نشط'}}</td><td><form method="post" action="{{url_for('toggle_user',uid=u.user_id)}}"><button class="{{'green' if u.is_blocked else 'danger'}}">{{'فك الحظر' if u.is_blocked else 'حظر'}}</button></form></td></tr>{% endfor %}</table>{% else %}<p class="muted">لا يوجد مستخدمون.</p>{% endif %}</div>
<div class="footer">NOIR FILES • مساحة إدارة ملفاتك وروابطك<br><span class="muted">الخادم يعمل • قاعدة البيانات: SQLite • {{time}}</span></div>
</div><script>
async function copyValue(b){const v=b.dataset.copy,s=b.nextElementSibling;try{if(navigator.clipboard&&window.isSecureContext)await navigator.clipboard.writeText(v);else{const t=document.createElement("textarea");t.value=v;t.style.position="fixed";document.body.appendChild(t);t.select();if(!document.execCommand("copy"))throw Error();t.remove()}s.textContent="✓ تم نسخ الرابط";b.textContent="تم النسخ";setTimeout(()=>{s.textContent="";b.textContent="نسخ الرابط"},2200)}catch(e){s.textContent="تعذر النسخ؛ اضغط مطولاً على الرابط"}}
function filterFiles(){const q=document.getElementById("fileSearch").value.toLowerCase();document.querySelectorAll("#filesTable tr:not(:first-child)").forEach(r=>r.style.display=r.innerText.toLowerCase().includes(q)?"":"none")}
</script></html>"""


@app.route("/")
def home():
    if session.get("admin"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if ADMIN_PASSWORD and request.form.get("password", "") == ADMIN_PASSWORD:
            session["admin"] = True
            return redirect(url_for("dashboard"))
        flash("كلمة المرور غير صحيحة أو لم يتم ضبط ADMIN_PASSWORD.")
    return render_template_string(LOGIN_HTML)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
@admin_required
def dashboard():
    with db() as con:
        files = [dict(r) for r in con.execute("SELECT * FROM files WHERE is_active=1 ORDER BY id DESC").fetchall()]
        channels = con.execute("SELECT * FROM channels ORDER BY id DESC").fetchall()
        users = con.execute("SELECT * FROM users ORDER BY last_seen DESC LIMIT 100").fetchall()
    botname = BOT_USERNAME
    for f in files:
        f["link"] = f"https://t.me/{botname}?start=f_{f['token']}" if botname else f"اضبط BOT_USERNAME (f_{f['token']})"
    return render_template_string(DASH_HTML, stats=get_stats(), files=files, channels=channels,
                                  users=users, time=now())


@app.route("/upload", methods=["POST"])
@admin_required
def upload():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        flash("اختر ملفاً أولاً.")
        return redirect(url_for("dashboard"))
    if not ADMIN_ID:
        flash("اضبط ADMIN_ID في متغيرات Render أولاً.")
        return redirect(url_for("dashboard"))
    filename = os.path.basename(uploaded.filename)[:200]
    title = (request.form.get("title") or "").strip()
    description = (request.form.get("description") or "").strip()[:1000]
    display_name = title or filename
    try:
        result = tg("sendDocument", {"chat_id": ADMIN_ID, "caption": "📥 ملف جديد محفوظ بواسطة لوحة الإدارة"},
                    files={"document": (filename, uploaded.stream, uploaded.mimetype or "application/octet-stream")},
                    timeout=120)
        doc = result.get("document") or {}
        if not doc.get("file_id"):
            raise RuntimeError("لم يرجع تيليجرام file_id للملف.")
        token = uuid.uuid4().hex[:12]
        with db() as con:
            con.execute("""INSERT INTO files(token,file_id,file_name,description,file_size,mime_type,created_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (token, doc["file_id"], display_name, description, doc.get("file_size", 0),
                         uploaded.mimetype or "", now()))
        flash("تم رفع الملف بنجاح. انسخ رابط تيليجرام من جدول الملفات.")
    except Exception as exc:
        log.exception("upload error")
        flash(f"فشل رفع الملف: {exc}")
    return redirect(url_for("dashboard"))


@app.route("/delete_file/<int:fid>", methods=["POST"])
@admin_required
def delete_file(fid):
    with db() as con:
        con.execute("UPDATE files SET is_active=0 WHERE id=?", (fid,))
    flash("تم إخفاء الملف وإيقاف رابطه.")
    return redirect(url_for("dashboard"))


@app.route("/add_channel", methods=["POST"])
@admin_required
def add_channel():
    raw_id = request.form.get("chat_id", "").strip()
    invite_url = request.form.get("invite_url", "").strip()
    try:
        requested = normalize_channel_input(raw_id)
        if not invite_url.startswith("https://t.me/"):
            raise ValueError("رابط الانضمام يجب أن يبدأ بـ https://t.me/")
        info = channel_diagnostics(requested)
        cid = str(info["id"])
        title = (request.form.get("title") or info.get("title") or info.get("username") or cid).strip()[:100]
        with db() as con:
            con.execute("INSERT INTO channels(chat_id,title,invite_url) VALUES(?,?,?)", (cid, title, invite_url))
            con.execute("INSERT OR IGNORE INTO broadcast_chats(chat_id,title,chat_type,first_seen,last_seen) VALUES(?,?,?,?,?)",
                        (int(cid), title, "channel", now(), now()))
        flash(f"تمت إضافة القناة وفحص صلاحية البوت بنجاح: {title}")
    except sqlite3.IntegrityError:
        flash("هذه القناة مضافة مسبقاً.")
    except Exception as exc:
        flash(f"تعذرت إضافة القناة: {exc}")
    return redirect(url_for("dashboard"))


@app.route("/delete_channel/<int:cid>", methods=["POST"])
@admin_required
def delete_channel(cid):
    with db() as con:
        con.execute("DELETE FROM channels WHERE id=?", (cid,))
    flash("تم حذف القناة من الاشتراك الإجباري.")
    return redirect(url_for("dashboard"))


@app.route("/broadcast", methods=["POST"])
@admin_required
def broadcast():
    message = (request.form.get("message") or "").strip()
    if not message:
        flash("اكتب نص الرسالة.")
        return redirect(url_for("dashboard"))
    with db() as con:
        ids = [r["user_id"] for r in con.execute("SELECT user_id FROM users WHERE is_blocked=0")]
    sent, failed = 0, 0
    for uid in ids:
        try:
            send_message(uid, html.escape(message), parse_mode="HTML")
            sent += 1
            time.sleep(0.04)
        except Exception:
            failed += 1
    flash(f"انتهت الإذاعة: نجح {sent} • فشل {failed}.")
    return redirect(url_for("dashboard"))


@app.route("/toggle_user/<int:uid>", methods=["POST"])
@admin_required
def toggle_user(uid):
    with db() as con:
        row = con.execute("SELECT is_blocked FROM users WHERE user_id=?", (uid,)).fetchone()
        if row:
            con.execute("UPDATE users SET is_blocked=? WHERE user_id=?",
                        (0 if row["is_blocked"] else 1, uid))
    flash("تم تحديث حالة المستخدم.")
    return redirect(url_for("dashboard"))


@app.route("/health")
def health():
    return {"status": "ok", "service": "telegram-file-manager", "time": now()}


# ------------------------- Startup -------------------------
init_db()

if BOT_TOKEN:
    # Avoid starting duplicate polling loops if the module is imported more than once.
    threading.Thread(target=polling_loop, daemon=True, name="telegram-polling").start()
else:
    log.warning("BOT_TOKEN is not configured; web dashboard will run but the bot will not poll updates.")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)

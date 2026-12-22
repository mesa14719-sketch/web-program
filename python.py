# language: Python 3.11+
# 🎯 بوت استضافة بايثون — يثبت المكتبات تلقائياً

import os
import sys
import re
import json
import shutil
import zipfile
import subprocess
import asyncio
import tempfile
import html as html_mod
import threading
import psutil
import psycopg2
from psycopg2.extras import Json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes
)

# ============================================================
# 🔑 الإعدادات
# ============================================================
TOKEN    = os.environ.get("TOKEN", "8749323177:AAFAIUvrYaxulfHueUfPnikTGmF_A-to-SI")
OWNER_ID = int(os.environ.get("OWNER_ID", "7757241009"))

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://neondb_owner:npg_YCJ4kq5wHBWT@ep-aged-moon-bn0k41zd-pooler.c-10.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
)

# ============================================================
# 📚 المكتبات الافتراضية — تُثبت دائماً لكل بوت
# ============================================================
DEFAULT_PACKAGES = [
    "telethon",
    "python-telegram-bot",
    "pyrogram",
    "aiogram",
    "requests",
    "aiohttp",
    "beautifulsoup4",
    "lxml",
    "pillow",
    "psutil",
    "python-dotenv",
    "httpx",
    "pytz",
    "python-dateutil",
]

# ============================================================
# 📁 مجلدات مؤقتة
# ============================================================
RUNTIME_DIR = tempfile.mkdtemp(prefix="bot_host_")
BOTS_DIR = os.path.join(RUNTIME_DIR, "hosted_bots")
LOGS_DIR = os.path.join(RUNTIME_DIR, "logs")
os.makedirs(BOTS_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

# ============================================================
# 🗄️ قاعدة البيانات
# ============================================================
def get_conn():
    return psycopg2.connect(
        DATABASE_URL,
        sslmode='require',
        connect_timeout=10,
        keepalives=1,
        keepalives_idle=30,
    )

@contextmanager
def db():
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()

def init_db():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value JSONB NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_files (
                    id SERIAL PRIMARY KEY,
                    bot_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    content BYTEA NOT NULL,
                    is_dir BOOLEAN DEFAULT FALSE,
                    UNIQUE(bot_id, path)
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_bot_files_bot_id
                ON bot_files(bot_id)
            """)
        conn.commit()

def kv_get(key, default=None):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM kv WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else default

def kv_set(key, value):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO kv (key, value)
                VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (key, Json(value)))
        conn.commit()

def file_save(bot_id, rel_path, content_bytes, is_dir=False):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO bot_files (bot_id, path, content, is_dir)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (bot_id, path) DO UPDATE
                SET content = EXCLUDED.content,
                    is_dir = EXCLUDED.is_dir
            """, (bot_id, rel_path, psycopg2.Binary(content_bytes), is_dir))
        conn.commit()

def file_list(bot_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, is_dir FROM bot_files WHERE bot_id = %s ORDER BY path",
                (bot_id,),
            )
            return cur.fetchall()

def bot_delete_all(bot_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM bot_files WHERE bot_id = %s", (bot_id,))
        conn.commit()

init_db()

# ============================================================
# ⚙️ CONFIG
# ============================================================
DEFAULT_CONFIG = {
    "max_bots": 5,
    "max_size_mb": 50,
    "auto_restart": True,
    "restart_check_interval": 30,
    "allowed_uploaders": [OWNER_ID],
}

def load_config():
    cfg = kv_get("config", None) or dict(DEFAULT_CONFIG)
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    if OWNER_ID not in cfg["allowed_uploaders"]:
        cfg["allowed_uploaders"].insert(0, OWNER_ID)
    return cfg

def save_config(cfg):
    kv_set("config", cfg)

config = load_config()

def load_state():
    return kv_get("state", {"bots": {}})

def save_state(state):
    kv_set("state", state)

state = load_state()

_BOT_LOCK = asyncio.Lock()

# ============================================================
# 🧰 HELPERS
# ============================================================
def bot_dir(bot_id):
    return os.path.join(BOTS_DIR, bot_id)

def bot_log_file(bot_id):
    return os.path.join(LOGS_DIR, f"{bot_id}.log")

def bot_main_file(bot_id):
    d = bot_dir(bot_id)
    if not os.path.isdir(d):
        return None
    for candidate in ["bot.py", "main.py", "app.py", "__main__.py"]:
        p = os.path.join(d, candidate)
        if os.path.exists(p):
            return p
    for f in sorted(os.listdir(d)):
        if f.endswith(".py"):
            return os.path.join(d, f)
    return None

def safe_extract(zip_path, dest):
    real_dest = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path, "r") as z:
        for member in z.namelist():
            target = os.path.realpath(os.path.join(dest, member))
            if not (target == real_dest or target.startswith(real_dest + os.sep)):
                raise ValueError(f"zip slip detected: {member}")
        z.extractall(dest)

def materialize_bot(bot_id):
    """تنزيل ملفات البوت من Neon في استعلام واحد."""
    dest = bot_dir(bot_id)
    os.makedirs(dest, exist_ok=True)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, is_dir, content FROM bot_files WHERE bot_id = %s ORDER BY path",
                (bot_id,),
            )
            rows = cur.fetchall()
    for rel_path, is_dir, content in rows:
        full = os.path.join(dest, rel_path)
        if is_dir:
            os.makedirs(full, exist_ok=True)
        else:
            parent = os.path.dirname(full)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if content:
                with open(full, "wb") as f:
                    f.write(bytes(content))
    return dest

def snapshot_bot_to_db(bot_id, src_dir):
    """رفع كل ملفات مجلد البوت إلى Neon."""
    for root, dirs, files in os.walk(src_dir):
        rel_root = os.path.relpath(root, src_dir)
        if rel_root == ".":
            rel_root = ""
        for d in dirs:
            rel = os.path.join(rel_root, d) if rel_root else d
            file_save(bot_id, rel, b"", is_dir=True)
        for f in files:
            rel = os.path.join(rel_root, f) if rel_root else f
            full = os.path.join(root, f)
            with open(full, "rb") as fp:
                file_save(bot_id, rel, fp.read(), is_dir=False)

def is_running(bot_id):
    info = state["bots"].get(bot_id, {})
    pid = info.get("pid")
    if not pid:
        return False
    try:
        p = psutil.Process(pid)
        if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
            raise psutil.NoSuchProcess(pid)
        if "python" not in p.name().lower():
            raise psutil.NoSuchProcess(pid)
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        if bot_id in state["bots"]:
            state["bots"][bot_id]["pid"] = None
            save_state(state)
        return False

# ============================================================
# 📦 تثبيت المكتبات
# ============================================================
def install_packages(dest, packages):
    """تثبيت قائمة مكتبات في بيئة Python الحالية."""
    if not packages:
        return True, ""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir", *packages],
            cwd=dest, timeout=600,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        return proc.returncode == 0, proc.stdout.decode("utf-8", errors="ignore")[-500:]
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as e:
        return False, str(e)[:200]

def install_bot_requirements(dest):
    """تثبيت مكتبات البوت من requirements.txt إن وجدت."""
    req = os.path.join(dest, "requirements.txt")
    if not os.path.exists(req):
        return False, "no requirements.txt"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", req, "--quiet", "--no-cache-dir"],
            cwd=dest, timeout=600,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        return proc.returncode == 0, proc.stdout.decode("utf-8", errors="ignore")[-500:]
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as e:
        return False, str(e)[:200]

def extract_imports_from_py(file_path):
    """استخراج أسماء المكتبات من استيرادات ملف .py."""
    imports = set()
    try:
        with open(file_path, "r", errors="ignore") as f:
            content = f.read()
        for match in re.finditer(r'^\s*(?:from\s+([a-zA-Z0-9_]+)|import\s+([a-zA-Z0-9_]+))', content, re.MULTILINE):
            mod = match.group(1) or match.group(2)
            if mod and mod not in ("os", "sys", "re", "json", "time", "datetime", "random",
                                   "subprocess", "threading", "asyncio", "logging", "math",
                                   "typing", "pathlib", "shutil", "tempfile", "base64",
                                   "hashlib", "uuid", "collections", "itertools", "functools",
                                   "sqlite3", "csv", "io", "html", "urllib", "http", "socket",
                                   "struct", "pickle", "copy", "glob", "traceback", "warnings",
                                   "contextlib", "queue", "signal", "gc", "inspect", "ast"):
                imports.add(mod)
    except Exception:
        pass
    return imports

def start_bot_process(bot_id):
    dest = materialize_bot(bot_id)
    main_file = bot_main_file(bot_id)
    if not main_file:
        return None, "لا يوجد ملف .py"

    # 1️⃣ تثبيت المكتبات الافتراضية أولاً
    install_packages(dest, DEFAULT_PACKAGES)

    # 2️⃣ تثبيت requirements.txt إذا موجود
    if os.path.exists(os.path.join(dest, "requirements.txt")):
        install_bot_requirements(dest)

    # 3️⃣ فحص استيرادات البوت وتثبيت أي مكتبة ناقصة
    try:
        needed = extract_imports_from_py(main_file)
        # تجاهل المكتبات المثبتة مسبقاً
        already = set(p.lower() for p in DEFAULT_PACKAGES)
        missing = [m for m in needed if m.lower() not in already]
        if missing:
            # map أسماء الاستيراد الشائعة إلى أسماء الحزم
            PACKAGE_MAP = {
                "telebot": "pyTelegramBotAPI",
                "telegram": "python-telegram-bot",
                "PIL": "Pillow",
                "bs4": "beautifulsoup4",
                "yaml": "PyYAML",
                "dotenv": "python-dotenv",
                "sklearn": "scikit-learn",
                "cv2": "opencv-python",
                "Cryptodome": "pycryptodome",
                "Crypto": "pycryptodome",
                "jwt": "PyJWT",
                "dateutil": "python-dateutil",
                "pytz": "pytz",
                "requests": "requests",
                "aiohttp": "aiohttp",
            }
            to_install = [PACKAGE_MAP.get(m, m) for m in missing]
            install_packages(dest, to_install)
    except Exception:
        pass

    try:
        log_path = bot_log_file(bot_id)
        with open(log_path, "ab") as log_fp:
            log_fp.write(f"\n\n===== STARTED {datetime.now().isoformat()} =====\n".encode())
            proc = subprocess.Popen(
                [sys.executable, "-u", main_file],
                cwd=dest,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        return proc.pid, None
    except Exception as e:
        return None, str(e)[:100]

def stop_bot_process(bot_id):
    info = state["bots"].get(bot_id, {})
    pid = info.get("pid")
    if not pid:
        return False, "غير مُشغّل"
    try:
        p = psutil.Process(pid)
        children = p.children(recursive=True)
        p.terminate()
        gone, alive = psutil.wait_procs([p] + children, timeout=3)
        for proc in alive:
            try:
                proc.kill()
            except Exception:
                pass
        return True, None
    except psutil.NoSuchProcess:
        return True, "كان متوقفاً"
    except Exception as e:
        return False, str(e)[:100]

def get_bot_stats(bot_id):
    info = state["bots"].get(bot_id, {})
    pid = info.get("pid")
    stats = {"cpu": 0, "ram": 0, "uptime": 0}
    if not pid:
        return stats
    try:
        p = psutil.Process(pid)
        stats["cpu"] = round(p.cpu_percent(interval=0.1), 1)
        stats["ram"] = round(p.memory_info().rss / 1048576, 1)
        start_time = info.get("started_at")
        if start_time:
            stats["uptime"] = int((datetime.now() - datetime.fromisoformat(start_time)).total_seconds())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return stats

def get_log_tail(bot_id, lines=50):
    path = bot_log_file(bot_id)
    if not os.path.exists(path):
        return "(لا توجد سجلات)"
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > 8192:
                f.seek(-8192, os.SEEK_END)
            data = f.read().decode("utf-8", errors="ignore")
        tail = "\n".join(data.split("\n")[-lines:])
        return tail[-3500:] if len(tail) > 3500 else tail
    except Exception as e:
        return f"(خطأ: {e})"

# ============================================================
# 🔄 AUTO-RESTART WATCHER
# ============================================================
async def auto_restart_watcher():
    while True:
        try:
            if config.get("auto_restart", True):
                async with _BOT_LOCK:
                    for bot_id, info in list(state["bots"].items()):
                        if info.get("should_run") and not is_running(bot_id):
                            pid, err = start_bot_process(bot_id)
                            if pid:
                                state["bots"][bot_id]["pid"] = pid
                                state["bots"][bot_id]["started_at"] = datetime.now().isoformat()
                                state["bots"][bot_id]["restarts"] = info.get("restarts", 0) + 1
                                save_state(state)
        except Exception as e:
            print(f"Watcher error: {e}")
        await asyncio.sleep(config.get("restart_check_interval", 30))

# ============================================================
# 🎛️ KEYBOARDS
# ============================================================
def btn(text, callback=None, url=None, style=None):
    kwargs = {"text": text}
    if callback:
        kwargs["callback_data"] = callback
    if url:
        kwargs["url"] = url
    if style:
        try:
            return InlineKeyboardButton(**kwargs, style=style)
        except TypeError:
            return InlineKeyboardButton(**kwargs)
    return InlineKeyboardButton(**kwargs)

def is_admin_uid(uid):
    return uid == OWNER_ID or uid in config.get("allowed_uploaders", [])

def main_menu_kb(uid):
    rows = []
    if is_admin_uid(uid):
        rows.append([btn("📤 رفع بوت", callback="upload_bot", style="primary")])
    rows.append([
        btn("📋 عرض البوتات", callback="list_bots", style="primary"),
        btn("🗑️ حذف بوت", callback="delete_menu", style="danger"),
    ])
    rows.append([
        btn("▶️ تشغيل بوت", callback="start_menu", style="success"),
        btn("⏹️ إيقاف بوت", callback="stop_menu", style="danger"),
    ])
    if is_admin_uid(uid):
        rows.append([btn("👑 لوحة الأدمن", callback="admin_panel", style="primary")])
    return InlineKeyboardMarkup(rows)

def back_kb():
    return InlineKeyboardMarkup([[btn("🔙 رجوع", callback="home", style="primary")]])

def admin_kb():
    auto = "🟢" if config.get("auto_restart", True) else "🔴"
    return InlineKeyboardMarkup([
        [btn("👥 إدارة الأدمن", callback="admin_manage", style="primary")],
        [btn("⚙️ الإعدادات", callback="admin_settings", style="primary")],
        [btn(f"🔄 إعادة التشغيل التلقائي: {auto}", callback="admin_toggle_auto", style="primary")],
        [btn("📊 إحصائيات السيرفر", callback="admin_server_stats", style="success")],
        [btn("📋 عرض السجلات", callback="admin_logs_menu", style="primary")],
        [btn("🏠 الرئيسية", callback="home", style="primary")],
    ])

def settings_kb():
    return InlineKeyboardMarkup([
        [btn(f"📦 الحد الأقصى للبوتات: {config['max_bots']}", callback="set_max_bots", style="primary")],
        [btn(f"📏 الحد الأقصى للحجم: {config['max_size_mb']} MB", callback="set_max_size", style="primary")],
        [btn(f"⏱️ فترة المراقبة: {config['restart_check_interval']}s", callback="set_interval", style="primary")],
        [btn("🔙 رجوع", callback="admin_panel", style="primary")],
    ])

def admins_kb():
    rows = []
    for aid in config.get("allowed_uploaders", []):
        if aid != OWNER_ID:
            rows.append([btn(f"⭐ {aid}  ❌", callback=f"rm_admin:{aid}", style="danger")])
        else:
            rows.append([btn(f"👑 {aid}", callback="noop", style="primary")])
    rows.append([btn("➕ إضافة أدمن", callback="add_admin", style="success")])
    rows.append([btn("🔙 رجوع", callback="admin_panel", style="primary")])
    return InlineKeyboardMarkup(rows)

# ============================================================
# 📝 TEXTS
# ============================================================
def start_msg(uid):
    total = len(state["bots"])
    running = sum(1 for b in state["bots"] if is_running(b))
    if uid == OWNER_ID:
        role = "👑 المالك"
    elif uid in config.get("allowed_uploaders", []):
        role = "⭐ أدمن"
    else:
        role = "👤 مستخدم"
    return (
        f"🎯 <b>بوت استضافة بايثون</b>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎭 <b>دورك:</b> {role}\n"
        f"📦 <b>إجمالي البوتات:</b> {total}/{config['max_bots']}\n"
        f"🟢 <b>قيد التشغيل:</b> {running}\n"
        f"🔴 <b>متوقفة:</b> {total - running}\n"
        f"━━━━━━━━━━━━━━━━━━━━"
    )

# ============================================================
# 🎯 HANDLERS
# ============================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    context.user_data["state"] = "idle"
    await update.message.reply_html(start_msg(uid), reply_markup=main_menu_kb(uid))

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["state"] = "idle"
    await update.message.reply_text("❌ أُلغي.", reply_markup=main_menu_kb(update.effective_user.id))

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    data = q.data
    admin = is_admin_uid(uid)

    if data == "home":
        context.user_data["state"] = "idle"
        await q.answer()
        await q.edit_message_text(start_msg(uid), parse_mode='HTML', reply_markup=main_menu_kb(uid))
        return

    if data == "noop":
        await q.answer()
        return

    if data == "upload_bot":
        if not admin:
            await q.answer("🚫 غير مصرح", show_alert=True); return
        if len(state["bots"]) >= config["max_bots"]:
            await q.answer(f"❌ وصلت الحد ({config['max_bots']})", show_alert=True); return
        context.user_data["state"] = "waiting_zip"
        await q.answer("📤 جاهز")
        await q.edit_message_text(
            "📤 <b>رفع بوت جديد</b>\n\n"
            f"📦 <b>الحد:</b> {config['max_bots']} بوت\n"
            f"📏 <b>حجم ملف:</b> حتى {config['max_size_mb']} MB\n\n"
            "📎 أرسل <code>.py</code> أو <code>.zip</code>",
            parse_mode='HTML', reply_markup=back_kb())
        return

    if data == "list_bots":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await show_bots_list(q, action=None)
        return

    if data == "delete_menu":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await show_bots_list(q, action="delete")
        return

    if data == "start_menu":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await show_bots_list(q, action="start")
        return

    if data == "stop_menu":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await show_bots_list(q, action="stop")
        return

    if data.startswith("del:"):
        if not admin:
            await q.answer("🚫", show_alert=True); return
        bot_id = data[4:]
        async with _BOT_LOCK:
            if not state["bots"].get(bot_id):
                await q.answer("❌ غير موجود", show_alert=True); return
            if is_running(bot_id):
                stop_bot_process(bot_id)
            try:
                bot_delete_all(bot_id)
                shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
                log = bot_log_file(bot_id)
                if os.path.exists(log):
                    os.remove(log)
                state["bots"].pop(bot_id, None)
                save_state(state)
                await q.answer("✅ تم الحذف")
            except Exception as e:
                await q.answer(f"❌ {str(e)[:40]}", show_alert=True)
                return
        await show_bots_list(q, action="delete")
        return

    if data.startswith("start:"):
        if not admin:
            await q.answer("🚫", show_alert=True); return
        bot_id = data[6:]
        async with _BOT_LOCK:
            info = state["bots"].get(bot_id)
            if not info:
                await q.answer("❌ غير موجود", show_alert=True); return
            if is_running(bot_id):
                await q.answer("⚠️ يعمل", show_alert=True); return
            pid, err = start_bot_process(bot_id)
            if pid:
                state["bots"][bot_id]["pid"] = pid
                state["bots"][bot_id]["started_at"] = datetime.now().isoformat()
                state["bots"][bot_id]["should_run"] = True
                save_state(state)
                await q.answer("✅ يعمل")
            else:
                await q.answer(f"❌ {err}", show_alert=True)
        await show_bots_list(q, action="start")
        return

    if data.startswith("stop:"):
        if not admin:
            await q.answer("🚫", show_alert=True); return
        bot_id = data[5:]
        async with _BOT_LOCK:
            info = state["bots"].get(bot_id)
            if not info:
                await q.answer("❌ غير موجود", show_alert=True); return
            ok, err = stop_bot_process(bot_id)
            if ok:
                state["bots"][bot_id]["pid"] = None
                state["bots"][bot_id]["should_run"] = False
                save_state(state)
                await q.answer("✅ متوقف")
            else:
                await q.answer(f"❌ {err}", show_alert=True)
        await show_bots_list(q, action="stop")
        return

    if data.startswith("info:"):
        if not admin:
            await q.answer("🚫", show_alert=True); return
        bot_id = data[5:]
        info = state["bots"].get(bot_id)
        if not info:
            await q.answer("❌ غير موجود", show_alert=True); return
        await q.answer()
        stats = get_bot_stats(bot_id)
        status = "🟢 يعمل" if is_running(bot_id) else "🔴 متوقف"
        uptime_str = ""
        if stats["uptime"] > 0:
            h, r = divmod(stats["uptime"], 3600)
            m, s = divmod(r, 60)
            uptime_str = f"{h}h {m}m {s}s"
        txt = (
            f"📦 <b>{html_mod.escape(bot_id)}</b>\n\n"
            f"📊 الحالة: {status}\n"
            f"📅 الرَّفع: {info.get('uploaded_at', '?')[:19]}\n"
            f"⏱️ آخر تشغيل: {uptime_str or '—'}\n"
            f"🔄 مرات إعادة التشغيل: {info.get('restarts', 0)}\n"
            f"📏 الحجم: {info.get('size_mb', '?')} MB\n"
            f"💾 الذاكرة: {stats['ram']} MB\n"
            f"🔥 CPU: {stats['cpu']}%\n"
        )
        kb = InlineKeyboardMarkup([
            [btn("▶️ تشغيل", callback=f"start:{bot_id}", style="success"),
             btn("⏹️ إيقاف", callback=f"stop:{bot_id}", style="danger")],
            [btn("📜 السجلات", callback=f"log:{bot_id}", style="primary")],
            [btn("🗑️ حذف", callback=f"del:{bot_id}", style="danger")],
            [btn("🔙 رجوع", callback="home", style="primary")],
        ])
        await q.edit_message_text(txt, parse_mode='HTML', reply_markup=kb)
        return

    if data.startswith("log:"):
        if not admin:
            await q.answer("🚫", show_alert=True); return
        bot_id = data[4:]
        if not state["bots"].get(bot_id):
            await q.answer("❌", show_alert=True); return
        await q.answer()
        log = get_log_tail(bot_id, 40)
        await q.edit_message_text(
            f"📜 <b>سجلات {html_mod.escape(bot_id)}</b>\n\n<pre>{html_mod.escape(log)}</pre>",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([
                [btn("🔄 تحديث", callback=f"log:{bot_id}", style="primary")],
                [btn("🔙 رجوع", callback=f"info:{bot_id}", style="primary")],
            ]))
        return

    if data == "admin_panel":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await q.edit_message_text("👑 <b>لوحة الأدمن</b>\n\nاختر:", parse_mode='HTML', reply_markup=admin_kb())
        return

    if data == "admin_manage":
        if uid != OWNER_ID:
            await q.answer("🚫 للمالك فقط", show_alert=True); return
        await q.answer()
        await q.edit_message_text("👥 <b>إدارة الأدمن</b>\n\nالمصرح لهم:", parse_mode='HTML', reply_markup=admins_kb())
        return

    if data == "add_admin":
        if uid != OWNER_ID:
            await q.answer("🚫", show_alert=True); return
        context.user_data["state"] = "waiting_admin_id"
        await q.answer()
        await q.edit_message_text(
            "➕ <b>إضافة أدمن</b>\n\nأرسل الـ ID الرقمي.\n📌 مثال: <code>123456789</code>",
            parse_mode='HTML', reply_markup=back_kb())
        return

    if data.startswith("rm_admin:"):
        if uid != OWNER_ID:
            await q.answer("🚫", show_alert=True); return
        try:
            aid = int(data.split(":", 1)[1])
        except Exception:
            await q.answer("❌", show_alert=True); return
        if aid in config["allowed_uploaders"] and aid != OWNER_ID:
            config["allowed_uploaders"].remove(aid)
            save_config(config)
            await q.answer("✅ حُذف")
        await q.edit_message_text("👥 <b>إدارة الأدمن</b>", parse_mode='HTML', reply_markup=admins_kb())
        return

    if data == "admin_settings":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await q.edit_message_text(
            "⚙️ <b>الإعدادات</b>\n\n"
            f"📦 <b>الحد الأقصى للبوتات:</b> {config['max_bots']}\n"
            f"📏 <b>الحد الأقصى للحجم:</b> {config['max_size_mb']} MB\n"
            f"⏱️ <b>فترة المراقبة:</b> {config['restart_check_interval']}s",
            parse_mode='HTML', reply_markup=settings_kb())
        return

    if data == "set_max_bots":
        if uid != OWNER_ID:
            await q.answer("🚫", show_alert=True); return
        context.user_data["state"] = "waiting_max_bots"
        await q.answer()
        await q.edit_message_text("📦 أرسل الحد الأقصى للبوتات (1-100):", parse_mode='HTML', reply_markup=back_kb())
        return

    if data == "set_max_size":
        if uid != OWNER_ID:
            await q.answer("🚫", show_alert=True); return
        context.user_data["state"] = "waiting_max_size"
        await q.answer()
        await q.edit_message_text("📏 أرسل الحد الأقصى للحجم (MB، 1-500):", parse_mode='HTML', reply_markup=back_kb())
        return

    if data == "set_interval":
        if uid != OWNER_ID:
            await q.answer("🚫", show_alert=True); return
        context.user_data["state"] = "waiting_interval"
        await q.answer()
        await q.edit_message_text("⏱️ أرسل فترة المراقبة بالثواني (10-600):", parse_mode='HTML', reply_markup=back_kb())
        return

    if data == "admin_toggle_auto":
        if uid != OWNER_ID:
            await q.answer("🚫", show_alert=True); return
        config["auto_restart"] = not config.get("auto_restart", True)
        save_config(config)
        await q.answer("✅ تبدّل")
        await q.edit_message_text("👑 <b>لوحة الأدمن</b>", parse_mode='HTML', reply_markup=admin_kb())
        return

    if data == "admin_server_stats":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        cpu = psutil.cpu_percent(interval=0.2)
        ram = psutil.virtual_memory()
        disk = psutil.disk_usage(RUNTIME_DIR)
        total = len(state["bots"])
        running = sum(1 for b in state["bots"] if is_running(b))
        txt = (
            f"📊 <b>إحصائيات السيرفر</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🖥️ <b>CPU:</b> {cpu}%\n"
            f"💾 <b>RAM:</b> {ram.percent}% ({ram.used//1048576}/{ram.total//1048576} MB)\n"
            f"💿 <b>Disk:</b> {disk.percent}% ({disk.used//1073741824}/{disk.total//1073741824} GB)\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📦 <b>بوتات:</b> {total}/{config['max_bots']}\n"
            f"🟢 <b>يعمل:</b> {running}\n"
            f"🔴 <b>متوقف:</b> {total - running}\n"
        )
        await q.edit_message_text(txt, parse_mode='HTML', reply_markup=back_kb())
        return

    if data == "admin_logs_menu":
        if not admin:
            await q.answer("🚫", show_alert=True); return
        await q.answer()
        await show_bots_list(q, action="logs")
        return

async def show_bots_list(q, action=None):
    bots = state["bots"]
    if not bots:
        try:
            await q.edit_message_text("📭 <b>لا توجد بوتات</b>", parse_mode='HTML', reply_markup=back_kb())
        except Exception:
            pass
        return

    prefix = {
        "delete": "🗑️ <b>اختر بوتاً للحذف:</b>\n\n",
        "start":  "▶️ <b>اختر بوتاً للتشغيل:</b>\n\n",
        "stop":   "⏹️ <b>اختر بوتاً للإيقاف:</b>\n\n",
        "logs":   "📜 <b>اختر بوتاً للسجلات:</b>\n\n",
    }.get(action, "📋 <b>البوتات:</b>\n\n")

    rows = []
    for bot_id in list(bots.keys())[:30]:
        status = "🟢" if is_running(bot_id) else "🔴"
        if action == "delete":
            rows.append([btn(f"🗑️ {bot_id[:30]}", callback=f"del:{bot_id}", style="danger")])
        elif action == "start":
            rows.append([btn(f"▶️ {bot_id[:30]}", callback=f"start:{bot_id}", style="success")])
        elif action == "stop":
            rows.append([btn(f"⏹️ {bot_id[:30]}", callback=f"stop:{bot_id}", style="danger")])
        elif action == "logs":
            rows.append([btn(f"📜 {bot_id[:30]}", callback=f"log:{bot_id}", style="primary")])
        else:
            rows.append([btn(f"{status} {bot_id[:30]}", callback=f"info:{bot_id}", style="primary")])
    rows.append([btn("🔙 رجوع", callback="home", style="primary")])
    try:
        await q.edit_message_text(prefix + f"<b>المجموع:</b> {len(bots)}", parse_mode='HTML',
                                  reply_markup=InlineKeyboardMarkup(rows))
    except Exception:
        pass

# ============================================================
# ✍️ TEXT HANDLER
# ============================================================
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    st = context.user_data.get("state")
    if not st or st == "idle":
        return
    text = update.message.text.strip()

    if st == "waiting_admin_id":
        if uid != OWNER_ID: return
        try:
            aid = int(text)
        except Exception:
            await update.message.reply_text("❌ رقم غير صالح")
            return
        if aid in config["allowed_uploaders"]:
            await update.message.reply_text("⚠️ موجود مسبقاً")
            context.user_data["state"] = "idle"
            return
        config["allowed_uploaders"].append(aid)
        save_config(config)
        context.user_data["state"] = "idle"
        await update.message.reply_text(
            f"✅ أُضيف الأدمن: <code>{aid}</code>",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([[btn("🔙 لوحة الأدمن", callback="admin_panel", style="primary")]]))
        return

    if st == "waiting_max_bots":
        if uid != OWNER_ID: return
        try:
            n = int(text); assert 1 <= n <= 100
        except Exception:
            await update.message.reply_text("❌ رقم بين 1 و 100")
            return
        config["max_bots"] = n
        save_config(config)
        context.user_data["state"] = "idle"
        await update.message.reply_text(f"✅ الحد الأقصى: {n}")
        return

    if st == "waiting_max_size":
        if uid != OWNER_ID: return
        try:
            n = int(text); assert 1 <= n <= 500
        except Exception:
            await update.message.reply_text("❌ رقم بين 1 و 500")
            return
        config["max_size_mb"] = n
        save_config(config)
        context.user_data["state"] = "idle"
        await update.message.reply_text(f"✅ الحد: {n} MB")
        return

    if st == "waiting_interval":
        if uid != OWNER_ID: return
        try:
            n = int(text); assert 10 <= n <= 600
        except Exception:
            await update.message.reply_text("❌ رقم بين 10 و 600")
            return
        config["restart_check_interval"] = n
        save_config(config)
        context.user_data["state"] = "idle"
        await update.message.reply_text(f"✅ الفترة: {n}s")
        return

# ============================================================
# 📤 FILE UPLOAD
# ============================================================
async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin_uid(uid):
        return
    if context.user_data.get("state") != "waiting_zip":
        return

    doc = update.message.document
    fname = doc.file_name.lower()

    if not (fname.endswith(".zip") or fname.endswith(".py")):
        await update.message.reply_text("❌ أرسل .py أو .zip فقط.")
        return

    if doc.file_size and doc.file_size > config["max_size_mb"] * 1048576:
        await update.message.reply_text(f"❌ الحجم أكبر من {config['max_size_mb']} MB")
        return

    if len(state["bots"]) >= config["max_bots"]:
        await update.message.reply_text(f"❌ وصلت الحد ({config['max_bots']})")
        return

    status = await update.message.reply_text("📥 جاري التحميل...")

    try:
        file = await context.bot.get_file(doc.file_id)

        base = re.sub(r'\.(zip|py)$', '', doc.file_name, flags=re.IGNORECASE)
        base = re.sub(r'[^a-zA-Z0-9_\-]', '_', base)[:40] or "bot"
        bot_id = base
        i = 1
        while os.path.exists(bot_dir(bot_id)):
            bot_id = f"{base}_{i}"
            i += 1

        dest = bot_dir(bot_id)
        os.makedirs(dest, exist_ok=True)

        if fname.endswith(".zip"):
            with tempfile.TemporaryDirectory() as td:
                zp = os.path.join(td, doc.file_name)
                await file.download_to_drive(zp)
                await status.edit_text("📂 جاري فك الضغط...")
                safe_extract(zp, dest)
                entries = os.listdir(dest)
                if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
                    inner = os.path.join(dest, entries[0])
                    for item in os.listdir(inner):
                        shutil.move(os.path.join(inner, item), os.path.join(dest, item))
                    os.rmdir(inner)
        else:
            await status.edit_text("📄 جاري الحفظ...")
            await file.download_to_drive(os.path.join(dest, doc.file_name))

        main_file = bot_main_file(bot_id)
        if not main_file:
            await status.edit_text("❌ لا يوجد ملف Python.")
            shutil.rmtree(dest, ignore_errors=True)
            return

        size_mb = round(sum(
            os.path.getsize(os.path.join(r, f))
            for r, _, fs in os.walk(dest) for f in fs
        ) / 1048576, 2)

        await status.edit_text("☁️ جاري الرفع إلى قاعدة البيانات...")
        snapshot_bot_to_db(bot_id, dest)

        state["bots"][bot_id] = {
            "uploaded_at": datetime.now().isoformat(),
            "started_at": None,
            "pid": None,
            "size_mb": size_mb,
            "main_file": os.path.basename(main_file),
            "type": "zip" if fname.endswith(".zip") else "py",
            "should_run": False,
            "restarts": 0,
        }
        save_state(state)
        context.user_data["state"] = "idle"

        await status.edit_text(
            f"✅ <b>تم الرفع!</b>\n\n"
            f"🆔 <code>{bot_id}</code>\n"
            f"📏 {size_mb} MB\n"
            f"📄 {os.path.basename(main_file)}\n"
            f"☁️ محفوظ في قاعدة البيانات",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [btn("▶️ تشغيل", callback=f"start:{bot_id}", style="success")],
                [btn("🔙 الرئيسية", callback="home", style="primary")],
            ]))

    except Exception as e:
        await status.edit_text(f"❌ خطأ: {html_mod.escape(str(e)[:100])}")

# ============================================================
# 🏥 HEALTH CHECK
# ============================================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"✅ Health check on :{port}")
    except Exception as e:
        print(f"⚠️ Health server failed: {e}")

# ============================================================
# 🚀 MAIN
# ============================================================
async def post_init(app):
    try:
        await app.bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        print(f"delete_webhook: {e}")
    asyncio.create_task(auto_restart_watcher())

def main():
    print("=" * 50)
    print("  🎯 Python Bot Hosting (Neon + Auto-Install)")
    print("=" * 50)
    print(f"  Owner: {OWNER_ID}")
    print(f"  Bots:  {len(state['bots'])}")
    print(f"  Admins: {config.get('allowed_uploaders', [])}")
    print("=" * 50)

    start_health_server()

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    print("🚀 Running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()

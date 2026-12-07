# language: Python 3.11+, file: server.py
# Bot Hosting Platform — Python Only, No Auth, No Webhook

import os
import re
import json
import uuid
import sqlite3
import asyncio
import subprocess
import shutil
import zipfile
import sys
import urllib.request
from pathlib import Path
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request, status
from fastapi.responses import HTMLResponse, StreamingResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ============================================================
# CONFIG
# ============================================================
BASE_DIR     = Path(__file__).parent.resolve()
DATA_DIR     = BASE_DIR / "data"
BOTS_DIR     = DATA_DIR / "bots"
UPLOADS_DIR  = DATA_DIR / "uploads"
DB_PATH      = DATA_DIR / "app.db"
HTML_FILE    = BASE_DIR / "index.html"

DATA_DIR.mkdir(exist_ok=True)
BOTS_DIR.mkdir(exist_ok=True)
UPLOADS_DIR.mkdir(exist_ok=True)

MAX_UPLOAD_MB = 50


# ============================================================
# DATABASE
# ============================================================
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS bots (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            entry_file TEXT NOT NULL,
            status TEXT DEFAULT 'stopped',
            created_at TEXT NOT NULL,
            last_start TEXT,
            pid INTEGER
        );
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT NOT NULL,
            line TEXT NOT NULL,
            type TEXT NOT NULL,
            ts TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_logs_bot ON logs(bot_id, id DESC);
        """)


init_db()


# ============================================================
# APP
# ============================================================
app = FastAPI(title="Bot Hosting Platform — Python Only")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

PROCS: dict = {}


# ============================================================
# MODELS
# ============================================================
class RenamePayload(BaseModel):
    name: str


class FileSave(BaseModel):
    path: str
    content: str


class FileCreate(BaseModel):
    path: str
    is_dir: bool = False


# ============================================================
# BOT HELPERS
# ============================================================
def detect_bot_type(entry_file: str) -> Optional[str]:
    if entry_file.lower().endswith(".py"):
        return "python"
    return None


def bot_log(bot_id: str, type_: str, line: str):
    with db() as conn:
        conn.execute(
            "INSERT INTO logs (bot_id, line, type, ts) VALUES (?, ?, ?, ?)",
            (bot_id, line[:2000], type_, datetime.utcnow().isoformat()),
        )
        conn.execute("""
            DELETE FROM logs WHERE bot_id = ? AND id NOT IN (
                SELECT id FROM logs WHERE bot_id = ? ORDER BY id DESC LIMIT 500
            )
        """, (bot_id, bot_id))


def find_entry_file(bot_dir: Path) -> Optional[str]:
    priority = ["bot.py", "main.py", "app.py", "index.py"]
    all_files = []
    for f in bot_dir.rglob("*"):
        if f.is_file():
            rel = f.relative_to(bot_dir).as_posix()
            if "__MACOSX" in rel or rel.startswith("."):
                continue
            all_files.append(rel)

    for name in priority:
        for f in all_files:
            if f == name or f.endswith("/" + name):
                return f

    py = [f for f in all_files if f.lower().endswith(".py")]
    if py:
        return py[0]
    return None


def install_requirements(bot_dir: Path, bot_id: str):
    req = None
    for candidate in bot_dir.rglob("requirements.txt"):
        req = candidate
        break
    if not req:
        return True

    bot_log(bot_id, "sys", "[pip] جارٍ التثبيت...")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir",
             "--disable-pip-version-check", "-r", str(req)],
            cwd=str(req.parent), capture_output=True, text=True, timeout=600,
        )
        if result.returncode == 0:
            bot_log(bot_id, "sys", "[pip] ✅ تم التثبيت")
            return True
        for line in (result.stderr or "").splitlines()[-15:]:
            bot_log(bot_id, "err", "[pip] " + line)
        return False
    except Exception as e:
        bot_log(bot_id, "err", f"[pip] {e}")
        return False


def extract_zip_safe(zip_path: Path, dest_dir: Path):
    with zipfile.ZipFile(zip_path, "r") as z:
        files = [n for n in z.namelist()
                 if not n.endswith("/") and "__MACOSX" not in n and not n.startswith(".")]
        prefixes = set(n.split("/")[0] for n in files if "/" in n)
        single = None
        if len(prefixes) == 1:
            p = list(prefixes)[0]
            if all(n.startswith(p + "/") for n in files):
                single = p + "/"

        for n in files:
            src = z.open(n)
            rel = n[len(single):] if (single and n.startswith(single)) else n
            out = dest_dir / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("wb") as f:
                shutil.copyfileobj(src, f)


# ============================================================
# BOTS ROUTES
# ============================================================
@app.get("/api/bots")
def list_bots():
    with db() as conn:
        rows = conn.execute(
            "SELECT id, name, entry_file, status, created_at, last_start FROM bots ORDER BY created_at DESC"
        ).fetchall()
    return {"ok": True, "bots": [dict(r) for r in rows]}


@app.post("/api/bots/upload-files")
async def upload_files(
    name: str = Form(...),
    main_file: UploadFile = File(...),
    requirements: Optional[UploadFile] = File(None),
    extras: list[UploadFile] = File(default=[]),
):
    name = name.strip()[:60]
    if not name:
        raise HTTPException(400, "الاسم مطلوب")

    bot_id = uuid.uuid4().hex[:12]
    bot_dir = BOTS_DIR / bot_id
    bot_dir.mkdir(parents=True, exist_ok=True)

    try:
        main_name = Path(main_file.filename).name
        main_content = await main_file.read()
        if len(main_content) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(400, "الملف كبير جداً")
        (bot_dir / main_name).write_bytes(main_content)

        if requirements and requirements.filename:
            req_content = await requirements.read()
            (bot_dir / "requirements.txt").write_bytes(req_content)

        for ex in (extras or []):
            if not ex.filename:
                continue
            safe_name = Path(ex.filename).name
            content = await ex.read()
            (bot_dir / safe_name).write_bytes(content)

        if main_name.lower().endswith(".zip"):
            try:
                extract_zip_safe(bot_dir / main_name, bot_dir)
                (bot_dir / main_name).unlink(missing_ok=True)
            except Exception as e:
                raise HTTPException(400, f"فشل فك ZIP: {e}")

        entry = find_entry_file(bot_dir)
        if not entry:
            raise HTTPException(400, "لم يُعثر على ملف .py")
        bot_type = detect_bot_type(entry)
        if not bot_type:
            raise HTTPException(400, "نوع غير مدعوم — Python فقط")

    except HTTPException:
        shutil.rmtree(bot_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(bot_dir, ignore_errors=True)
        raise HTTPException(400, f"فشل: {e}")

    with db() as conn:
        conn.execute(
            "INSERT INTO bots (id, name, entry_file, status, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (bot_id, name, entry, "stopped", datetime.utcnow().isoformat())
        )

    await asyncio.to_thread(install_requirements, bot_dir, bot_id)
    return {"ok": True, "id": bot_id, "entry_file": entry}


@app.post("/api/bots/{bot_id}/rename")
def rename_bot(bot_id: str, p: RenamePayload):
    name = p.name.strip()[:60]
    if not name:
        raise HTTPException(400, "الاسم مطلوب")
    with db() as conn:
        if not conn.execute("SELECT id FROM bots WHERE id = ?", (bot_id,)).fetchone():
            raise HTTPException(404, "غير موجود")
        conn.execute("UPDATE bots SET name = ? WHERE id = ?", (name, bot_id))
    return {"ok": True}


@app.delete("/api/bots/{bot_id}")
def delete_bot(bot_id: str):
    with db() as conn:
        row = conn.execute("SELECT id FROM bots WHERE id = ?", (bot_id,)).fetchone()
        if not row:
            raise HTTPException(404, "غير موجود")
        conn.execute("DELETE FROM bots WHERE id = ?", (bot_id,))
        conn.execute("DELETE FROM logs WHERE bot_id = ?", (bot_id,))
    proc = PROCS.pop(bot_id, None)
    if proc and proc.poll() is None:
        try: proc.terminate()
        except Exception: pass
    shutil.rmtree(BOTS_DIR / bot_id, ignore_errors=True)
    return {"ok": True}


# ============================================================
# START / STOP
# ============================================================
@app.post("/api/bots/{bot_id}/start")
def start_bot(bot_id: str):
    with db() as conn:
        row = conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone()
    if not row:
        raise HTTPException(404, "غير موجود")

    existing = PROCS.get(bot_id)
    if existing and existing.poll() is None:
        return {"ok": True, "pid": existing.pid}

    bot_dir = BOTS_DIR / bot_id
    entry = bot_dir / row["entry_file"]
    if not entry.exists():
        raise HTTPException(400, f"ملف الدخول مفقود: {row['entry_file']}")

    cmd = [sys.executable, "-u", str(entry)]

    try:
        proc = subprocess.Popen(cmd, cwd=str(bot_dir),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, bufsize=1)
    except FileNotFoundError as e:
        raise HTTPException(500, f"المشغّل غير متوفر: {e}")

    PROCS[bot_id] = proc
    with db() as conn:
        conn.execute("UPDATE bots SET status='running', pid=?, last_start=? WHERE id=?",
                     (proc.pid, datetime.utcnow().isoformat(), bot_id))

    bot_log(bot_id, "sys", f"[started] pid={proc.pid}")
    asyncio.create_task(_stream_output(bot_id, proc))
    return {"ok": True, "pid": proc.pid}


async def _stream_output(bot_id: str, proc: subprocess.Popen):
    def reader(stream, t):
        try:
            for line in iter(stream.readline, ""):
                if line:
                    bot_log(bot_id, t, line.rstrip("\n"))
        except Exception:
            pass
        finally:
            try: stream.close()
            except Exception: pass

    await asyncio.gather(
        asyncio.to_thread(reader, proc.stdout, "out"),
        asyncio.to_thread(reader, proc.stderr, "err"),
    )
    code = await asyncio.to_thread(proc.wait)
    bot_log(bot_id, "sys", f"[exit] code={code}")
    PROCS.pop(bot_id, None)
    with db() as conn:
        conn.execute("UPDATE bots SET status='stopped', pid=NULL WHERE id=?", (bot_id,))


@app.post("/api/bots/{bot_id}/stop")
def stop_bot(bot_id: str):
    with db() as conn:
        if not conn.execute("SELECT id FROM bots WHERE id = ?", (bot_id,)).fetchone():
            raise HTTPException(404, "غير موجود")
    proc = PROCS.get(bot_id)
    if proc and proc.poll() is None:
        try: proc.terminate()
        except Exception: pass
        try: proc.wait(timeout=5)
        except Exception:
            try: proc.kill()
            except Exception: pass
    PROCS.pop(bot_id, None)
    with db() as conn:
        conn.execute("UPDATE bots SET status='stopped', pid=NULL WHERE id=?", (bot_id,))
    bot_log(bot_id, "sys", "[stopped by user]")
    return {"ok": True}


@app.post("/api/bots/{bot_id}/restart")
def restart_bot(bot_id: str):
    stop_bot(bot_id)
    import time as _t
    _t.sleep(0.5)
    return start_bot(bot_id)


# ============================================================
# LOGS
# ============================================================
@app.get("/api/bots/{bot_id}/logs")
def get_logs(bot_id: str, since: int = 0):
    with db() as conn:
        if not conn.execute("SELECT id FROM bots WHERE id = ?", (bot_id,)).fetchone():
            raise HTTPException(404, "غير موجود")
        rows = conn.execute(
            "SELECT id, line, type, ts FROM logs WHERE bot_id = ? AND id > ? ORDER BY id ASC LIMIT 500",
            (bot_id, since)
        ).fetchall()
    return {"ok": True, "logs": [dict(r) for r in rows]}


@app.get("/api/bots/{bot_id}/stream")
async def stream_logs(bot_id: str, request: Request):
    with db() as conn:
        if not conn.execute("SELECT id FROM bots WHERE id = ?", (bot_id,)).fetchone():
            raise HTTPException(404, "غير موجود")

    async def gen():
        last_id = 0
        while True:
            if await request.is_disconnected():
                break
            with db() as conn:
                rows = conn.execute(
                    "SELECT id, line, type, ts FROM logs WHERE bot_id = ? AND id > ? ORDER BY id ASC LIMIT 100",
                    (bot_id, last_id)
                ).fetchall()
            for r in rows:
                last_id = r["id"]
                yield f"data: {json.dumps({'id': r['id'], 'line': r['line'], 'type': r['type'], 'ts': r['ts']})}\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream")


# ============================================================
# FILE EDITOR
# ============================================================
def _safe_path(base: Path, rel: str) -> Path:
    base = base.resolve()
    p = (base / rel).resolve()
    if not str(p).startswith(str(base)):
        raise HTTPException(400, "مسار غير مسموح")
    return p


def _check_bot_exists(bot_id: str) -> dict:
    with db() as conn:
        row = conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone()
    if not row:
        raise HTTPException(404, "غير موجود")
    return dict(row)


@app.get("/api/bots/{bot_id}/files")
def list_files(bot_id: str):
    _check_bot_exists(bot_id)
    bot_dir = BOTS_DIR / bot_id
    if not bot_dir.exists():
        return {"ok": True, "files": []}

    files = []
    for p in sorted(bot_dir.rglob("*")):
        rel = p.relative_to(bot_dir).as_posix()
        if "__MACOSX" in rel:
            continue
        if p.is_dir():
            files.append({"path": rel + "/", "type": "dir", "size": 0})
        else:
            try:
                size = p.stat().st_size
            except Exception:
                size = 0
            files.append({"path": rel, "type": "file", "size": size})

    return {"ok": True, "files": files}


@app.get("/api/bots/{bot_id}/file")
def read_file(bot_id: str, path: str):
    _check_bot_exists(bot_id)
    fp = _safe_path(BOTS_DIR / bot_id, path)
    if not fp.exists() or not fp.is_file():
        raise HTTPException(404, "الملف غير موجود")
    if fp.stat().st_size > 2 * 1024 * 1024:
        raise HTTPException(400, "الملف كبير جداً")
    try:
        content = fp.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(400, f"فشل القراءة: {e}")
    return {"ok": True, "path": path, "content": content}


@app.put("/api/bots/{bot_id}/file")
def write_file(bot_id: str, p: FileSave):
    _check_bot_exists(bot_id)
    fp = _safe_path(BOTS_DIR / bot_id, p.path)
    if not fp.parent.exists():
        raise HTTPException(400, "المجلد غير موجود")
    try:
        fp.write_text(p.content, encoding="utf-8")
    except Exception as e:
        raise HTTPException(400, f"فشل الحفظ: {e}")
    bot_log(bot_id, "sys", f"[edit] {p.path}")
    return {"ok": True}


@app.post("/api/bots/{bot_id}/file/create")
def create_file(bot_id: str, p: FileCreate):
    _check_bot_exists(bot_id)
    fp = _safe_path(BOTS_DIR / bot_id, p.path)
    if fp.exists():
        raise HTTPException(400, "الموجود مسبقاً")
    if p.is_dir:
        fp.mkdir(parents=True, exist_ok=True)
    else:
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("", encoding="utf-8")
    return {"ok": True}


@app.delete("/api/bots/{bot_id}/file")
def delete_file(bot_id: str, path: str):
    _check_bot_exists(bot_id)
    fp = _safe_path(BOTS_DIR / bot_id, path)
    if not fp.exists():
        raise HTTPException(404, "غير موجود")
    try:
        if fp.is_dir():
            shutil.rmtree(fp)
        else:
            fp.unlink()
    except Exception as e:
        raise HTTPException(400, f"فشل الحذف: {e}")
    return {"ok": True}


# ============================================================
# PWA
# ============================================================
@app.get("/manifest.json")
def manifest():
    return Response(content=json.dumps({
        "name": "منصة استضافة البوتات",
        "short_name": "Bot Hoster",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#080b14",
        "theme_color": "#a855f7",
        "orientation": "portrait-primary",
        "dir": "rtl",
        "lang": "ar",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "maskable"}
        ]
    }, ensure_ascii=False), media_type="application/manifest+json")


@app.get("/icon.svg")
def icon():
    svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs><linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#a855f7"/><stop offset="100%" stop-color="#06b6d4"/></linearGradient></defs><rect width="512" height="512" rx="112" fill="url(#g)"/><text x="256" y="330" font-size="256" text-anchor="middle" font-family="sans-serif">🤖</text></svg>'''
    return Response(content=svg, media_type="image/svg+xml")


# ============================================================
# ROOT
# ============================================================
@app.get("/", response_class=HTMLResponse)
def root():
    if not HTML_FILE.exists():
        return HTMLResponse("<h1>index.html مفقود</h1>", status_code=500)
    return HTMLResponse(HTML_FILE.read_text(encoding="utf-8"))


@app.get("/health")
def health():
    return {"ok": True, "running": len([p for p in PROCS.values() if p.poll() is None])}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)

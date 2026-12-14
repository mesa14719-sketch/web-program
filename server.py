"""
Bot Hoster - FastAPI Server
Fixed version: async start_bot + proper log streaming
"""
import os
import sys
import json
import uuid
import shutil
import asyncio
import zipfile
import subprocess
import threading
from pathlib import Path
from typing import Optional, Dict, List
from datetime import datetime

from fastapi import FastAPI, UploadFile, File, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

# ========== الإعدادات ==========
BASE_DIR = Path("/app")
BOTS_DIR = BASE_DIR / "bots"
BOTS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Bot Hoster")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ========== الحالة العامة ==========
# PROCS: bot_id -> subprocess.Popen
PROCS: Dict[str, subprocess.Popen] = {}
# LOGS: bot_id -> list of log lines
LOGS: Dict[str, List[str]] = {}
# LOG_SUBSCRIBERS: bot_id -> set of asyncio.Queue
LOG_SUBSCRIBERS: Dict[str, List[asyncio.Queue]] = {}
# LOCK لحماية الـ dicts من التعديل المتزامن
STATE_LOCK = threading.Lock()


# ========== دوال مساعدة ==========
def bot_dir(bot_id: str) -> Path:
    return BOTS_DIR / bot_id


def bot_info(bot_id: str) -> Optional[dict]:
    d = bot_dir(bot_id)
    if not d.exists():
        return None
    proc = PROCS.get(bot_id)
    running = proc is not None and proc.poll() is None
    return {
        "id": bot_id,
        "running": running,
        "files": [str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()],
        "started_at": getattr(proc, "_started_at", None) if proc else None,
    }


def append_log(bot_id: str, line: str):
    """يضيف سطر للسجل ويرسله للمشتركين"""
    with STATE_LOCK:
        LOGS.setdefault(bot_id, []).append(line)
        # حد أقصى 5000 سطر
        if len(LOGS[bot_id]) > 5000:
            LOGS[bot_id] = LOGS[bot_id][-5000:]
        subscribers = list(LOG_SUBSCRIBERS.get(bot_id, []))
    # إرسال للمشتركين (SSE)
    for q in subscribers:
        try:
            q.put_nowait(line)
        except Exception:
            pass


async def _stream_output_async(bot_id: str, proc: subprocess.Popen):
    """
    يقرأ stdout/stderr من subprocess ويرسلها للسجل (async).
    """
    loop = asyncio.get_event_loop()

    def reader(stream, prefix=""):
        try:
            for raw in iter(stream.readline, b""):
                if not raw:
                    break
                try:
                    text = raw.decode("utf-8", errors="replace").rstrip("\n")
                except Exception:
                    text = str(raw)
                line = f"{prefix}{text}"
                # إرسال للسجل
                with STATE_LOCK:
                    LOGS.setdefault(bot_id, []).append(line)
                    if len(LOGS[bot_id]) > 5000:
                        LOGS[bot_id] = LOGS[bot_id][-5000:]
                    subs = list(LOG_SUBSCRIBERS.get(bot_id, []))
                for q in subs:
                    try:
                        loop.call_soon_threadsafe(q.put_nowait, line)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    # تشغيل القارئين في threads
    t_out = threading.Thread(target=reader, args=(proc.stdout, ""), daemon=True)
    t_err = threading.Thread(target=reader, args=(proc.stderr, "[stderr] "), daemon=True)
    t_out.start()
    t_err.start()

    # انتظار انتهاء العملية
    await loop.run_in_executor(None, proc.wait)
    append_log(bot_id, f"[system] العملية توقفت (exit code: {proc.returncode})")

    with STATE_LOCK:
        if PROCS.get(bot_id) is proc:
            PROCS.pop(bot_id, None)


def _stream_output_sync(bot_id: str, proc: subprocess.Popen):
    """
    نسخة sync تعمل في thread مستقل (للاستخدام من دوال sync).
    """
    def reader(stream, prefix=""):
        try:
            for raw in iter(stream.readline, b""):
                if not raw:
                    break
                try:
                    text = raw.decode("utf-8", errors="replace").rstrip("\n")
                except Exception:
                    text = str(raw)
                append_log(bot_id, f"{prefix}{text}")
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=reader, args=(proc.stdout, ""), daemon=True)
    t_err = threading.Thread(target=reader, args=(proc.stderr, "[stderr] "), daemon=True)
    t_out.start()
    t_err.start()

    proc.wait()
    append_log(bot_id, f"[system] العملية توقفت (exit code: {proc.returncode})")

    with STATE_LOCK:
        if PROCS.get(bot_id) is proc:
            PROCS.pop(bot_id, None)


# ========== API ==========

@app.get("/", response_class=HTMLResponse)
async def index():
    index_file = BASE_DIR / "index.html"
    if index_file.exists():
        return HTMLResponse(index_file.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Bot Hoster</h1><p>index.html not found</p>")


@app.get("/api/bots")
async def list_bots():
    bots = []
    for d in BOTS_DIR.iterdir():
        if d.is_dir():
            info = bot_info(d.name)
            if info:
                bots.append(info)
    return {"bots": bots}


@app.post("/api/bots/create")
async def create_bot():
    bot_id = uuid.uuid4().hex[:12]
    bot_dir(bot_id).mkdir(parents=True, exist_ok=True)
    return {"id": bot_id, "message": "تم إنشاء البوت"}


@app.post("/api/bots/upload-files")
async def upload_files(files: List[UploadFile] = File(...), bot_id: Optional[str] = None):
    """
    يرفع ملفات (أو ملف zip) لبوت محدد.
    """
    if not bot_id:
        raise HTTPException(400, "bot_id مطلوب")

    d = bot_dir(bot_id)
    d.mkdir(parents=True, exist_ok=True)

    saved = []
    for f in files:
        # تأمين اسم الملف
        safe_name = os.path.basename(f.filename or "file")
        dest = d / safe_name
        # لو zip، فك الضغط
        content = await f.read()
        if safe_name.lower().endswith(".zip"):
            try:
                zip_path = d / safe_name
                zip_path.write_bytes(content)
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(d)
                zip_path.unlink(missing_ok=True)
                saved.append(f"{safe_name} (extracted)")
            except Exception as e:
                raise HTTPException(400, f"فشل فك الضغط: {e}")
        else:
            dest.write_bytes(content)
            saved.append(safe_name)

    return {"saved": saved, "bot_id": bot_id}


@app.post("/api/bots/{bot_id}/start")
async def start_bot(bot_id: str):
    """
    يشغّل البوت. async def → event loop شغال → asyncio.create_task يعمل.
    """
    d = bot_dir(bot_id)
    if not d.exists():
        raise HTTPException(404, "البوت غير موجود")

    # إذا شغال مسبقاً
    with STATE_LOCK:
        existing = PROCS.get(bot_id)
        if existing and existing.poll() is None:
            return {"status": "already_running", "pid": existing.pid}

    main_py = d / "main.py"
    if not main_py.exists():
        raise HTTPException(400, "main.py غير موجود في مجلد البوت")

    # اختيار الأمر
    if (d / "requirements.txt").exists():
        # يمكن تثبيت المتطلبات (اختياري)
        pass

    try:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            [sys.executable, "-u", str(main_py)],
            cwd=str(d),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        proc._started_at = datetime.utcnow().isoformat()

        with STATE_LOCK:
            PROCS[bot_id] = proc
            LOGS.setdefault(bot_id, [])
            LOG_SUBSCRIBERS.setdefault(bot_id, [])

        # تشغيل قارئ السجل كـ task (الآن في event loop شغال ✅)
        asyncio.create_task(_stream_output_async(bot_id, proc))

        append_log(bot_id, f"[system] تم تشغيل البوت (PID: {proc.pid})")
        return {"status": "started", "pid": proc.pid}

    except Exception as e:
        append_log(bot_id, f"[error] فشل التشغيل: {e}")
        raise HTTPException(500, f"فشل تشغيل البوت: {e}")


@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(bot_id: str):
    with STATE_LOCK:
        proc = PROCS.get(bot_id)
    if not proc or proc.poll() is not None:
        return {"status": "not_running"}
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        append_log(bot_id, "[system] تم إيقاف البوت")
        return {"status": "stopped"}
    except Exception as e:
        raise HTTPException(500, f"فشل الإيقاف: {e}")


@app.post("/api/bots/{bot_id}/restart")
async def restart_bot(bot_id: str):
    await stop_bot(bot_id)
    await asyncio.sleep(1)
    return await start_bot(bot_id)


@app.delete("/api/bots/{bot_id}")
async def delete_bot(bot_id: str):
    await stop_bot(bot_id)
    d = bot_dir(bot_id)
    if d.exists():
        shutil.rmtree(d)
    with STATE_LOCK:
        LOGS.pop(bot_id, None)
        LOG_SUBSCRIBERS.pop(bot_id, None)
    return {"status": "deleted"}


@app.get("/api/bots/{bot_id}/files")
async def list_files(bot_id: str):
    d = bot_dir(bot_id)
    if not d.exists():
        raise HTTPException(404, "البوت غير موجود")
    files = []
    for p in d.rglob("*"):
        if p.is_file():
            files.append({
                "path": str(p.relative_to(d)),
                "size": p.stat().st_size,
            })
    return {"files": files}


@app.get("/api/bots/{bot_id}/file")
async def read_file(bot_id: str, path: str):
    d = bot_dir(bot_id)
    target = (d / path).resolve()
    # تأمين من path traversal
    if not str(target).startswith(str(d.resolve())):
        raise HTTPException(400, "مسار غير صالح")
    if not target.exists():
        raise HTTPException(404, "الملف غير موجود")
    return {"content": target.read_text(encoding="utf-8", errors="replace")}


@app.post("/api/bots/{bot_id}/file")
async def write_file(bot_id: str, request: Request):
    body = await request.json()
    path = body.get("path")
    content = body.get("content", "")
    if not path:
        raise HTTPException(400, "path مطلوب")
    d = bot_dir(bot_id)
    target = (d / path).resolve()
    if not str(target).startswith(str(d.resolve())):
        raise HTTPException(400, "مسار غير صالح")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {"status": "saved"}


@app.get("/api/bots/{bot_id}/logs")
async def get_logs(bot_id: str, tail: int = 200):
    with STATE_LOCK:
        lines = LOGS.get(bot_id, [])[-tail:]
    return {"logs": lines}


@app.get("/api/bots/{bot_id}/logs/stream")
async def stream_logs(bot_id: str, request: Request):
    """
    SSE: بث السجلات مباشرة.
    """
    queue: asyncio.Queue = asyncio.Queue()

    with STATE_LOCK:
        LOG_SUBSCRIBERS.setdefault(bot_id, []).append(queue)
        # إرسال آخر 200 سطر
        history = LOGS.get(bot_id, [])[-200:]

    async def event_gen():
        # إرسال التاريخ أولاً
        for line in history:
            yield f"data: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    line = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with STATE_LOCK:
                try:
                    LOG_SUBSCRIBERS.get(bot_id, []).remove(queue)
                except ValueError:
                    pass

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ========== التشغيل ==========
if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    uvicorn.run(app, host="0.0.0.0", port=port)

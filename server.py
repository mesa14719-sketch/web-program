"""
Bot Hoster - FastAPI Server
- No Auth (يفتح مباشرة)
- IP Whitelist (اختياري عبر ALLOWED_IPS)
"""
import os, sys, json, uuid, shutil, asyncio, zipfile, subprocess, threading, urllib.request, time
from pathlib import Path
from typing import Optional, Dict, List
from datetime import datetime, timezone
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

# ========== الإعدادات ==========
BASE_DIR = Path("/app")
BOTS_DIR = BASE_DIR / "bots"
BOTS_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = BOTS_DIR / "metadata.json"

# 🛡️ IP Whitelist — اتركها فارغة لتعطيلها
# مثال: ALLOWED_IPS=1.2.3.4,5.6.7.8
# أو ضع IP مباشرة: ALLOWED_IPS = ["41.201.116.125"]
ALLOWED_IPS = [ip.strip() for ip in os.environ.get("ALLOWED_IPS", "").split(",") if ip.strip()]

LOCK = threading.Lock()

app = FastAPI(title="Bot Hoster")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


# ========== IP Whitelist Middleware ==========
@app.middleware("http")
async def restrict_ip(request: Request, call_next):
    if ALLOWED_IPS:
        client_ip = request.client.host if request.client else "unknown"
        # دعم X-Forwarded-For خلف reverse proxy (Render/Cloudflare)
        xff = request.headers.get("x-forwarded-for")
        if xff:
            client_ip = xff.split(",")[0].strip()
        if client_ip not in ALLOWED_IPS:
            return JSONResponse(
                status_code=403,
                content={"detail": f"ممنوع — IP: {client_ip}"}
            )
    return await call_next(request)


# ========== State ==========
PROCS: Dict[str, subprocess.Popen] = {}
LOGS: Dict[str, List[dict]] = {}
LOG_SUBS: Dict[str, List[asyncio.Queue]] = {}
META: Dict[str, dict] = {}


# ========== Helpers ==========
def load_meta():
    global META
    with LOCK:
        try:
            META = json.loads(META_FILE.read_text(encoding="utf-8")) if META_FILE.exists() else {}
        except Exception:
            META = {}


def save_meta():
    with LOCK:
        try:
            META_FILE.write_text(json.dumps(META, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_meta(bot_id: str) -> dict:
    d = BOTS_DIR / bot_id
    m = META.get(bot_id, {})
    entry = m.get("entry_file")
    if not entry or not (d / entry).exists():
        if (d / "main.py").exists():
            entry = "main.py"
        elif (d / "python.py").exists():
            entry = "python.py"
        else:
            pys = sorted(d.glob("*.py")) if d.exists() else []
            entry = pys[0].name if pys else "main.py"
    proc = PROCS.get(bot_id)
    return {
        "id": bot_id,
        "name": m.get("name", bot_id),
        "created_at": m.get("created_at", now_iso()),
        "entry_file": entry,
        "status": "running" if (proc and proc.poll() is None) else "stopped",
    }


def add_log(bot_id: str, line: str, type_: str = "out"):
    entry = {"ts": now_iso(), "line": line, "type": type_}
    with LOCK:
        LOGS.setdefault(bot_id, []).append(entry)
        if len(LOGS[bot_id]) > 5000:
            LOGS[bot_id] = LOGS[bot_id][-5000:]
        subs = list(LOG_SUBS.get(bot_id, []))
    try:
        loop = asyncio.get_running_loop()
        for q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, entry)
            except Exception:
                pass
    except RuntimeError:
        for q in subs:
            try:
                q.put_nowait(entry)
            except Exception:
                pass


async def stream_output(bot_id: str, proc: subprocess.Popen):
    loop = asyncio.get_event_loop()

    def reader(stream, type_="out"):
        try:
            for raw in iter(stream.readline, b""):
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip("\n")
                entry = {"ts": now_iso(), "line": text, "type": type_}
                with LOCK:
                    LOGS.setdefault(bot_id, []).append(entry)
                    if len(LOGS[bot_id]) > 5000:
                        LOGS[bot_id] = LOGS[bot_id][-5000:]
                    subs = list(LOG_SUBS.get(bot_id, []))
                for q in subs:
                    try:
                        loop.call_soon_threadsafe(q.put_nowait, entry)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    threading.Thread(target=reader, args=(proc.stdout, "out"), daemon=True).start()
    threading.Thread(target=reader, args=(proc.stderr, "err"), daemon=True).start()
    await loop.run_in_executor(None, proc.wait)
    add_log(bot_id, f"العملية توقفت (exit code: {proc.returncode})", "sys")
    with LOCK:
        if PROCS.get(bot_id) is proc:
            PROCS.pop(bot_id, None)


def bot_dir(bot_id: str) -> Path:
    return BOTS_DIR / bot_id


def safe_name(filename: str) -> str:
    return os.path.basename(filename or "file").strip() or "file"


async def save_upload(d: Path, file: UploadFile) -> List[str]:
    name = safe_name(file.filename)
    content = await file.read()
    if not content:
        return []
    dest = d / name
    if name.lower().endswith(".zip"):
        dest.write_bytes(content)
        try:
            with zipfile.ZipFile(dest, "r") as zf:
                for member in zf.namelist():
                    if ".." in member or member.startswith("/"):
                        continue
                    zf.extract(member, d)
            dest.unlink(missing_ok=True)
            return [f"{name} (zip)"]
        except Exception as e:
            raise HTTPException(400, f"فشل فك ضغط {name}: {e}")
    else:
        dest.write_bytes(content)
        return [name]


def ensure_entry_file(d: Path, preferred: Optional[str] = None) -> Optional[str]:
    if preferred and (d / preferred).exists():
        return preferred
    if (d / "main.py").exists():
        return "main.py"
    if (d / "python.py").exists():
        shutil.copy2(d / "python.py", d / "main.py")
        return "main.py"
    pys = sorted(d.glob("*.py"))
    if pys:
        if pys[0].name != "main.py":
            shutil.copy2(pys[0], d / "main.py")
        return "main.py"
    return None


def is_safe_path(d: Path, target: Path) -> bool:
    try:
        return target.resolve().is_relative_to(d.resolve())
    except Exception:
        return False


# ========== Pages ==========
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    f = BASE_DIR / "index.html"
    try:
        return HTMLResponse(f.read_text(encoding="utf-8")) if f.exists() else HTMLResponse("<h1>Bot Hoster</h1>")
    except Exception:
        return HTMLResponse("<h1>Bot Hoster</h1>")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/me")
async def me():
    return {"email": "owner@local"}


# ========== API ==========
@app.get("/api/bots")
async def list_bots():
    load_meta()
    bots = []
    if BOTS_DIR.exists():
        for d in BOTS_DIR.iterdir():
            if d.is_dir():
                bots.append(get_meta(d.name))
    bots.sort(key=lambda b: b.get("created_at", ""), reverse=True)
    return {"bots": bots}


@app.post("/api/bots/upload-files")
async def upload_files(
    name: str = Form(...),
    main_file: UploadFile = File(...),
    requirements: Optional[UploadFile] = File(None),
    extras: List[UploadFile] = File(default=[]),
):
    bot_id = uuid.uuid4().hex[:12]
    d = bot_dir(bot_id)
    d.mkdir(parents=True, exist_ok=True)
    saved = []
    saved += await save_upload(d, main_file)
    if requirements and requirements.filename:
        saved += await save_upload(d, requirements)
    for ex in (extras or []):
        if ex and ex.filename:
            saved += await save_upload(d, ex)
    entry = ensure_entry_file(d)
    if not entry:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, "لا يوجد ملف .py داخل المرفقات")
    load_meta()
    META[bot_id] = {"name": name, "created_at": now_iso(), "entry_file": entry}
    save_meta()
    return {"id": bot_id, "bot_id": bot_id, "name": name, "entry_file": entry, "files": saved}


@app.post("/api/bots/import-github")
async def import_github(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "JSON غير صالح")
    name = (body.get("name") or "").strip()
    url = (body.get("url") or "").strip()
    branch = (body.get("branch") or "main").strip()
    if not name or not url:
        raise HTTPException(400, "name و url مطلوبان")
    if not url.startswith("https://github.com/"):
        raise HTTPException(400, "الرابط يجب أن يكون https://github.com/...")
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    zip_url = f"{url}/archive/refs/heads/{branch}.zip"
    bot_id = uuid.uuid4().hex[:12]
    d = bot_dir(bot_id)
    d.mkdir(parents=True, exist_ok=True)
    try:
        tmp_zip = d / "_repo.zip"
        await asyncio.to_thread(urllib.request.urlretrieve, zip_url, tmp_zip)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            for member in zf.namelist():
                if ".." in member or member.startswith("/"):
                    continue
                zf.extract(member, d)
        tmp_zip.unlink(missing_ok=True)
        subdirs = [p for p in d.iterdir() if p.is_dir()]
        if len(subdirs) == 1:
            inner = subdirs[0]
            for item in inner.iterdir():
                shutil.move(str(item), str(d / item.name))
            inner.rmdir()
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, f"فشل الاستيراد: {e}")
    entry = ensure_entry_file(d)
    if not entry:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, "لا يوجد ملف .py في المستودع")
    load_meta()
    META[bot_id] = {"name": name, "created_at": now_iso(), "entry_file": entry}
    save_meta()
    return {"id": bot_id, "name": name, "entry_file": entry}


@app.post("/api/bots/{bot_id}/start")
async def start_bot(bot_id: str):
    d = bot_dir(bot_id)
    if not d.exists():
        raise HTTPException(404, "البوت غير موجود")
    with LOCK:
        p = PROCS.get(bot_id)
        if p and p.poll() is None:
            return {"status": "already_running", "pid": p.pid}
    meta = get_meta(bot_id)
    entry = meta["entry_file"]
    entry_path = d / entry
    if not entry_path.exists():
        raise HTTPException(400, f"ملف الدخول {entry} غير موجود")
    req = d / "requirements.txt"
    if req.exists():
        add_log(bot_id, "تثبيت المتطلبات...", "sys")
        try:
            await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "pip", "install", "-q", "-r", str(req)],
                cwd=str(d), timeout=180, check=False,
            )
        except Exception as e:
            add_log(bot_id, f"pip install فشل: {e}", "err")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(entry_path)],
            cwd=str(d), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    except Exception as e:
        raise HTTPException(500, f"فشل التشغيل: {e}")
    with LOCK:
        PROCS[bot_id] = proc
        LOGS.setdefault(bot_id, [])
        LOG_SUBS.setdefault(bot_id, [])
    add_log(bot_id, f"تم التشغيل (PID: {proc.pid})", "sys")
    asyncio.create_task(stream_output(bot_id, proc))
    return {"status": "started", "pid": proc.pid}


@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(bot_id: str):
    with LOCK:
        proc = PROCS.get(bot_id)
    if not proc or proc.poll() is not None:
        return {"status": "not_running"}
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    add_log(bot_id, "تم الإيقاف", "sys")
    return {"status": "stopped"}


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
    with LOCK:
        LOGS.pop(bot_id, None)
        LOG_SUBS.pop(bot_id, None)
    load_meta()
    META.pop(bot_id, None)
    save_meta()
    return {"status": "deleted"}


@app.get("/api/bots/{bot_id}/logs")
async def get_logs(bot_id: str, tail: int = 200):
    with LOCK:
        lines = LOGS.get(bot_id, [])[-tail:]
    return {"logs": lines}


@app.get("/api/bots/{bot_id}/stream")
async def stream_logs(bot_id: str, request: Request):
    q: asyncio.Queue = asyncio.Queue()
    with LOCK:
        LOG_SUBS.setdefault(bot_id, []).append(q)
        history = LOGS.get(bot_id, [])[-200:]

    async def gen():
        for entry in history:
            yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    entry = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with LOCK:
                try:
                    LOG_SUBS.get(bot_id, []).remove(q)
                except Exception:
                    pass

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/bots/{bot_id}/files")
async def list_files(bot_id: str):
    d = bot_dir(bot_id)
    if not d.exists():
        raise HTTPException(404, "البوت غير موجود")
    items = []
    for p in sorted(d.rglob("*")):
        if p.is_symlink():
            continue
        rel = p.relative_to(d)
        if p.is_dir():
            items.append({"path": str(rel) + "/", "type": "dir"})
        else:
            items.append({"path": str(rel), "type": "file"})
    return {"files": items}


@app.get("/api/bots/{bot_id}/file")
async def read_file(bot_id: str, path: str):
    d = bot_dir(bot_id)
    target = d / path
    if not is_safe_path(d, target):
        raise HTTPException(400, "مسار غير صالح")
    if not target.exists() or target.is_dir():
        raise HTTPException(404, "الملف غير موجود")
    return {"content": target.read_text(encoding="utf-8", errors="replace")}


@app.put("/api/bots/{bot_id}/file")
async def write_file(bot_id: str, request: Request):
    body = await request.json()
    path = body.get("path")
    content = body.get("content", "")
    if not path:
        raise HTTPException(400, "path مطلوب")
    d = bot_dir(bot_id)
    target = d / path
    if not is_safe_path(d, target):
        raise HTTPException(400, "مسار غير صالح")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {"status": "saved"}


@app.post("/api/bots/{bot_id}/file/create")
async def create_file(bot_id: str, request: Request):
    body = await request.json()
    path = body.get("path")
    is_dir = body.get("is_dir", False)
    if not path:
        raise HTTPException(400, "path مطلوب")
    d = bot_dir(bot_id)
    target = d / path
    if not is_safe_path(d, target):
        raise HTTPException(400, "مسار غير صالح")
    if is_dir:
        target.mkdir(parents=True, exist_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch(exist_ok=True)
    return {"status": "created", "path": path}


@app.delete("/api/bots/{bot_id}/file")
async def delete_file(bot_id: str, path: str):
    d = bot_dir(bot_id)
    target = d / path
    if not is_safe_path(d, target):
        raise HTTPException(400, "مسار غير صالح")
    if not target.exists():
        raise HTTPException(404, "الملف غير موجود")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"status": "deleted"}


if __name__ == "__main__":
    load_meta()
    port = int(os.environ.get("PORT", "10000"))
    print(f"🚀 Bot Hoster — port {port}")
    if ALLOWED_IPS:
        print(f"🛡️  IP Whitelist: {', '.join(ALLOWED_IPS)}")
    else:
        print("⚠️  لا توجد حماية IP — الموقع مفتوح للجميع")
    uvicorn.run(app, host="0.0.0.0", port=port)

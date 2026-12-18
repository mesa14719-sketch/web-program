"""
Bot Hoster - FastAPI Server (Fixed + Auth)
- كل الثغرات مُصلحة
- تسجيل دخول مطلوب (admin/123)
- Rate limit للـ login
- Session token via cookie
"""
import os, sys, json, uuid, shutil, asyncio, zipfile, subprocess, threading, urllib.request, hmac, hashlib, time, secrets
from pathlib import Path
from typing import Optional, Dict, List
from datetime import datetime, timezone, timedelta
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

# ========== الإعدادات ==========
BASE_DIR = Path("/app")
BOTS_DIR = BASE_DIR / "bots"
BOTS_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = BOTS_DIR / "metadata.json"

# 🔐 بيانات الدخول (غيّرها!)
ADMIN_EMAIL = "Arrwarr234@gmail.com"
ADMIN_PASS_HASH = hashlib.sha256(b"123").hexdigest()  # 123
SESSION_SECRET = secrets.token_hex(32)  # يتغير كل restart
SESSION_TTL = 3600 * 24 * 7  # 7 أيام

SESSIONS: Dict[str, dict] = {}  # token -> {email, expires}
LOGIN_ATTEMPTS: Dict[str, List[float]] = {}  # ip -> list of timestamps
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW = 300  # 5 دقائق
LOCK = threading.Lock()

app = FastAPI(title="Bot Hoster")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ========== State ==========
PROCS: Dict[str, subprocess.Popen] = {}
LOGS: Dict[str, List[dict]] = {}
LOG_SUBS: Dict[str, List[asyncio.Queue]] = {}
META: Dict[str, dict] = {}


# ========== Auth ==========
def make_token() -> str:
    return secrets.token_urlsafe(32)


def check_login_rate(ip: str) -> bool:
    now = time.time()
    with LOCK:
        attempts = LOGIN_ATTEMPTS.get(ip, [])
        attempts = [t for t in attempts if now - t < LOGIN_WINDOW]
        LOGIN_ATTEMPTS[ip] = attempts
        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            return False
        attempts.append(now)
        return True


def verify_session(request: Request) -> Optional[dict]:
    token = request.cookies.get("session_token")
    if not token:
        return None
    with LOCK:
        s = SESSIONS.get(token)
        if not s:
            return None
        if s["expires"] < time.time():
            SESSIONS.pop(token, None)
            return None
        return s


def require_auth(request: Request):
    if not verify_session(request):
        raise HTTPException(401, "يجب تسجيل الدخول أولاً")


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
        entry = "main.py" if (d / "main.py").exists() else ("python.py" if (d / "python.py").exists() else "main.py")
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
    """async — بدون حجب event loop"""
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
                    # منع path traversal داخل zip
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
    """منع path traversal — يتحقق إن target داخل d"""
    try:
        d_resolved = d.resolve()
        t_resolved = target.resolve()
        return t_resolved.is_relative_to(d_resolved)
    except Exception:
        return False


# ========== Auth Routes ==========
@app.post("/api/login")
async def login(request: Request, response: Response):
    """تسجيل الدخول — admin@ibrahim.local / 123"""
    client_ip = request.client.host if request.client else "unknown"

    if not check_login_rate(client_ip):
        raise HTTPException(429, "محاولات كثيرة — انتظر 5 دقائق")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "JSON غير صالح")

    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""

    if email != ADMIN_EMAIL or hashlib.sha256(password.encode()).hexdigest() != ADMIN_PASS_HASH:
        raise HTTPException(401, "بيانات الدخول غير صحيحة")

    token = make_token()
    with LOCK:
        SESSIONS[token] = {
            "email": email,
            "expires": time.time() + SESSION_TTL,
        }

    response.set_cookie(
        key="session_token",
        value=token,
        max_age=SESSION_TTL,
        httponly=True,
        secure=False,  # على Render: True
        samesite="lax",
    )
    return {"ok": True, "email": email}


@app.post("/api/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get("session_token")
    if token:
        with LOCK:
            SESSIONS.pop(token, None)
    response.delete_cookie("session_token")
    return {"ok": True}


@app.get("/api/me")
async def me(request: Request):
    s = verify_session(request)
    if not s:
        raise HTTPException(401, "غير مسجل")
    return {"email": s["email"]}


# ========== Pages ==========
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    # إذا مش مسجل → صفحة login
    if not verify_session(request):
        return HTMLResponse(LOGIN_HTML)
    f = BASE_DIR / "index.html"
    try:
        return HTMLResponse(f.read_text(encoding="utf-8")) if f.exists() else HTMLResponse("<h1>Bot Hoster</h1>")
    except Exception:
        return HTMLResponse("<h1>Bot Hoster</h1>")


# ========== API — محمي بـ auth ==========
@app.get("/api/bots")
async def list_bots(request: Request):
    require_auth(request)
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
    request: Request,
    name: str = Form(...),
    main_file: UploadFile = File(...),
    requirements: Optional[UploadFile] = File(None),
    extras: List[UploadFile] = File(default=[]),
):
    require_auth(request)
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
    require_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "JSON غير صالح")
    name = (body.get("name") or "").strip()
    url = (body.get("url") or "").strip()
    branch = (body.get("branch") or "main").strip()
    if not name or not url:
        raise HTTPException(400, "name و url مطلوبان")
    # SSRF protection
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
async def start_bot(bot_id: str, request: Request):
    require_auth(request)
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
async def stop_bot(bot_id: str, request: Request):
    require_auth(request)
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
async def restart_bot(bot_id: str, request: Request):
    require_auth(request)
    await stop_bot(bot_id, request)
    await asyncio.sleep(1)
    return await start_bot(bot_id, request)


@app.delete("/api/bots/{bot_id}")
async def delete_bot(bot_id: str, request: Request):
    require_auth(request)
    await stop_bot(bot_id, request)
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
async def get_logs(bot_id: str, request: Request, tail: int = 200):
    require_auth(request)
    with LOCK:
        lines = LOGS.get(bot_id, [])[-tail:]
    return {"logs": lines}


@app.get("/api/bots/{bot_id}/stream")
async def stream_logs(bot_id: str, request: Request):
    require_auth(request)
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
async def list_files(bot_id: str, request: Request):
    require_auth(request)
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
async def read_file(bot_id: str, request: Request, path: str):
    require_auth(request)
    d = bot_dir(bot_id)
    target = d / path
    if not is_safe_path(d, target):
        raise HTTPException(400, "مسار غير صالح")
    if not target.exists() or target.is_dir():
        raise HTTPException(404, "الملف غير موجود")
    return {"content": target.read_text(encoding="utf-8", errors="replace")}


@app.put("/api/bots/{bot_id}/file")
async def write_file(bot_id: str, request: Request):
    require_auth(request)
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
    require_auth(request)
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
async def delete_file(bot_id: str, request: Request, path: str):
    require_auth(request)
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


# ========== Login Page HTML ==========
LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>تسجيل الدخول</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
  font-family: 'Segoe UI', Tahoma, sans-serif;
  background: linear-gradient(135deg, #1a1d24 0%, #0a4d9c 100%);
  min-height: 100vh; display: flex; align-items: center; justify-content: center;
  padding: 20px; color: #e8ecf3;
}
.card {
  background: #1c1f2b; border-radius: 16px; padding: 36px;
  width: 100%; max-width: 420px;
  box-shadow: 0 20px 60px rgba(0,0,0,.4);
}
h1 { text-align: center; font-size: 20px; margin-bottom: 24px; color: #8b9dc3; }
.field { margin-bottom: 16px; }
label { display: block; font-size: 13px; color: #9ba4b5; margin-bottom: 6px; font-weight: 600; }
input {
  width: 100%; padding: 14px 16px; background: #2a2f3a;
  border: 1px solid rgba(255,255,255,.1); border-radius: 10px;
  color: #e8ecf3; font-size: 15px; outline: none; transition: .2s;
}
input:focus { border-color: #8b9dc3; background: #2d3340; }
button {
  width: 100%; padding: 14px; background: #8b9dc3; color: white;
  border: none; border-radius: 10px; font-size: 15px; font-weight: 700;
  cursor: pointer; transition: .2s; margin-top: 8px;
}
button:hover { background: #a8b8d8; }
button:disabled { opacity: .5; cursor: not-allowed; }
.error {
  margin-top: 16px; padding: 12px; border-radius: 10px;
  background: rgba(217,119,119,.15); border: 1px solid rgba(217,119,119,.4);
  color: #e8a4a4; font-size: 14px; text-align: center;
  display: none;
}
.error.show { display: block; }
</style>
</head>
<body>
<div class="card">
  <h1>🔐 تسجيل الدخول</h1>
  <div class="field">
    <label>البريد الإلكتروني</label>
    <input type="email" id="email" placeholder="admin@ibrahim.local" autocomplete="username">
  </div>
  <div class="field">
    <label>كلمة المرور</label>
    <input type="password" id="password" placeholder="••••••••" autocomplete="current-password">
  </div>
  <button id="loginBtn">دخول</button>
  <div class="error" id="error"></div>
</div>
<script>
const $ = id => document.getElementById(id);
$('loginBtn').onclick = async () => {
  const email = $('email').value.trim();
  const password = $('password').value;
  if (!email || !password) {
    $('error').textContent = 'املأ الحقول';
    $('error').className = 'error show';
    return;
  }
  $('loginBtn').disabled = true;
  $('loginBtn').textContent = 'جارٍ...';
  try {
    const r = await fetch('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, password })
    });
    const data = await r.json();
    if (!r.ok) {
      $('error').textContent = data.detail || 'فشل الدخول';
      $('error').className = 'error show';
      $('loginBtn').disabled = false;
      $('loginBtn').textContent = 'دخول';
      return;
    }
    location.reload();
  } catch(e) {
    $('error').textContent = 'خطأ: ' + e.message;
    $('error').className = 'error show';
    $('loginBtn').disabled = false;
    $('loginBtn').textContent = 'دخول';
  }
};
$('password').onkeydown = e => { if (e.key === 'Enter') $('loginBtn').click(); };
</script>
</body>
</html>"""


if __name__ == "__main__":
    load_meta()
    port = int(os.environ.get("PORT", "10000"))
    print(f"🔐 Login: {ADMIN_EMAIL} / 123")
    print(f"🌐 http://0.0.0.0:{port}")
    uvicorn.run(app, host="0.0.0.0", port=port)

import os
import re
import shutil
import tempfile
import logging
import secrets
from pathlib import Path
from urllib.parse import urlparse
from threading import Lock

import yt_dlp
from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, HttpUrl, Field
from starlette.background import BackgroundTask

# ==========================================
# R.A.A REELS - NEXUS API
# ==========================================
app = FastAPI(title="R.A.A Reels NEXUS", version="2.2.1")
logger = logging.getLogger("uvicorn.error")
security = HTTPBasic(auto_error=False)
BASE_DIR = Path(__file__).resolve().parent

# In-memory counters (reset when the Render service restarts).
stats = {"total_requests": 0, "download_requests": 0, "failed_requests": 0}
stats_lock = Lock()

# Same-origin requests do not need CORS. Add extra origins in Render's
# ALLOWED_ORIGINS environment variable only if another website needs the API.
origins = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "").split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.middleware("http")
async def security_monitor(request: Request, call_next):
    with stats_lock:
        stats["total_requests"] += 1
        if request.url.path.startswith("/api/"):
            stats["download_requests"] += 1

    response = await call_next(request)
    if response.status_code >= 400:
        with stats_lock:
            stats["failed_requests"] += 1

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# ==========================================
# ADMIN AUTHENTICATION
# ==========================================
def verify_admin(credentials: HTTPBasicCredentials = Depends(security)):
    username = os.getenv("ADMIN_USERNAME", "")
    password = os.getenv("ADMIN_PASSWORD", "")
    if not username or not password:
        raise HTTPException(status_code=503, detail="Admin credentials are not configured.")
    if credentials is None:
        raise HTTPException(status_code=401, detail="Admin login required.", headers={"WWW-Authenticate": "Basic"})
    valid_username = secrets.compare_digest(credentials.username, username)
    valid_password = secrets.compare_digest(credentials.password, password)
    if not (valid_username and valid_password):
        raise HTTPException(status_code=401, detail="Invalid admin credentials.", headers={"WWW-Authenticate": "Basic"})
    return True


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(authenticated: bool = Depends(verify_admin)):
    html = r'''<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="theme-color" content="#080b08"><title>R.A.A NEXUS Admin</title><style>
*{box-sizing:border-box}body{margin:0;padding:20px;background:#080b08;color:#fff;font-family:Arial,sans-serif}.container{max-width:900px;margin:auto}header{padding:22px;background:#111a12;border:1px solid #263b29;border-radius:16px;margin-bottom:20px}h1{margin:0 0 8px;color:#67f58a}.subtitle{color:#aab7aa;font-size:13px}.status{display:inline-block;margin-top:15px;padding:7px 12px;border-radius:20px;background:#14351e;color:#67f58a;font-size:12px}.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:14px}.card,.section{padding:20px;background:#111a12;border:1px solid #263b29;border-radius:14px}.card p{margin:0 0 12px;color:#aab7aa;font-size:13px}.number{font-size:32px;font-weight:bold}.green{color:#67f58a}.red{color:#ff7777}.section{margin-top:18px}button{margin-top:14px;padding:12px 18px;border:0;border-radius:8px;background:#67f58a;color:#061008;font-weight:bold;cursor:pointer}.small{color:#aab7aa;font-size:12px;margin-top:15px}@media(max-width:500px){body{padding:12px}.grid{grid-template-columns:1fr 1fr;gap:9px}.card{padding:14px}.number{font-size:25px}}
</style></head><body><div class="container"><header><h1>R.A.A NEXUS</h1><div class="subtitle">Private Administration Dashboard</div><div class="status" id="status">● CONNECTING...</div></header><div class="grid"><div class="card"><p>Total Requests</p><div class="number green" id="total">0</div></div><div class="card"><p>API Requests</p><div class="number" id="downloads">0</div></div><div class="card"><p>Failed Requests</p><div class="number red" id="failed">0</div></div><div class="card"><p>Service Status</p><div class="number green" id="service">ONLINE</div></div></div><div class="section"><h3>Security Monitor</h3><p id="auth">Admin authentication: Checking...</p><p id="headers">Security headers: Checking...</p><p class="small" id="updated">Waiting for data...</p><button onclick="loadStats()">Refresh Statistics</button></div><div class="small">R.A.A Reels NEXUS | Private Admin Panel</div></div><script>
async function loadStats(){const status=document.getElementById('status');try{const response=await fetch('/admin/stats',{cache:'no-store'});if(!response.ok)throw Error('Authentication or server error');const data=await response.json(),m=data.metrics;document.getElementById('total').textContent=m.total_requests;document.getElementById('downloads').textContent=m.download_requests;document.getElementById('failed').textContent=m.failed_requests;document.getElementById('service').textContent=data.status.toUpperCase();document.getElementById('auth').textContent='Admin authentication: '+data.security.admin_authentication;document.getElementById('headers').textContent='Security headers: '+data.security.security_headers;document.getElementById('updated').textContent='Last updated: '+new Date().toLocaleTimeString();status.textContent='● SYSTEM ONLINE'}catch(e){status.textContent='● CONNECTION ERROR'}}loadStats();setInterval(loadStats,10000);
</script></body></html>'''
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})


# ==========================================
# WEBSITE / PWA ROUTES
# ==========================================
def serve_file(filename: str, media_type: str, cache_control: str = "no-cache"):
    path = BASE_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"Required app file is missing: {filename}")
    return FileResponse(str(path), media_type=media_type, headers={"Cache-Control": cache_control})


@app.get("/")
def home():
    return serve_file("index.html", "text/html", "no-cache")


@app.get("/share")
def share_page():
    # Browser/PWA receives ?url=...&text=...&title=... and the page reads it.
    return serve_file("index.html", "text/html", "no-store")


# Google Search Console HTML-file verification.
# The verification file must exist beside server.py in the repository root.
@app.get("/google7d127fb98c7d043a.html")
def google_site_verification():
    return serve_file("google7d127fb98c7d043a.html", "text/html", "no-store")


# Google Search Console sitemap endpoint.
# Keep sitemap.xml in the same repository root as server.py.
@app.get("/sitemap.xml")
def get_sitemap():
    return serve_file("sitemap.xml", "application/xml", "no-cache")


# Robots.txt endpoint for search-engine crawling.
# Keep robots.txt in the same repository root as server.py.
@app.get("/robots.txt")
def get_robots():
    return serve_file("robots.txt", "text/plain", "no-cache")


@app.get("/logo.png")
def get_logo():
    return serve_file("logo.png", "image/png", "public, max-age=86400")


@app.get("/manifest.json")
def get_manifest():
    return serve_file("manifest.json", "application/manifest+json", "no-cache")


@app.get("/sw.js")
def get_service_worker():
    response = serve_file("sw.js", "application/javascript", "no-cache")
    response.headers["Service-Worker-Allowed"] = "/"
    return response


# ==========================================
# DOWNLOAD REQUEST VALIDATION
# ==========================================
class DownloadRequest(BaseModel):
    url: HttpUrl
    media_type: str = Field(default="video", pattern="^(video|audio)$")
    quality: int = 1080
    audio_bitrate: int = 192


ALLOWED_HEIGHTS = {144, 240, 360, 480, 720, 1080, 1440, 2160, 4320}
ALLOWED_BITRATES = {64, 96, 128, 160, 192, 256, 320}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
INSTAGRAM_PATH = re.compile(r"^/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?$", re.IGNORECASE)


def validate_instagram_url(raw: str) -> str:
    parsed = urlparse(raw.strip())
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() != "https" or hostname not in INSTAGRAM_HOSTS:
        raise HTTPException(status_code=400, detail="Use a valid HTTPS Instagram Reel or post link.")
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise HTTPException(status_code=400, detail="The Instagram link format is not supported.")
    if not INSTAGRAM_PATH.fullmatch(parsed.path):
        raise HTTPException(status_code=400, detail="Paste a valid Instagram Reel or post URL.")
    return f"https://www.instagram.com{parsed.path.rstrip('/')}/"


def ffmpeg_available() -> bool:
    configured = os.getenv("FFMPEG_LOCATION", "").strip()
    if configured and Path(configured).exists():
        return True
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def explain_download_error(exc: Exception, media_type: str) -> str:
    message = str(exc).lower()
    if "ffmpeg" in message or "postprocessing" in type(exc).__name__.lower():
        return "Audio/video conversion needs FFmpeg on the server. Add FFmpeg to the Render environment and redeploy."
    if any(term in message for term in ("login", "sign in", "authentication", "cookies", "checkpoint", "consent")):
        return "Instagram requires access that this server does not have. Try a public post you are allowed to save, or use Instagram's official download/export options."
    if any(term in message for term in ("private", "not available", "unavailable", "does not exist", "404")):
        return "This Instagram post is private, unavailable, deleted, or not accessible to the server."
    if any(term in message for term in ("429", "too many requests", "rate limit")):
        return "Instagram is temporarily limiting requests. Wait a while and try again."
    if any(term in message for term in ("timed out", "timeout", "connection reset", "network is unreachable")):
        return "The server connection timed out. Try again when the connection is stable."
    if media_type == "audio" and not ffmpeg_available():
        return "Audio conversion is not configured because FFmpeg is missing on the server."
    return "Instagram could not provide this media to the server. Check that the post is public and accessible, then try again."


# ==========================================
# MEDIA PROCESSING
# ==========================================
def make_download(url: str, media_type: str, quality: int, audio_bitrate: int, prefix: str):
    if media_type not in {"video", "audio"}:
        raise HTTPException(status_code=400, detail="Choose video or audio.")
    if quality not in ALLOWED_HEIGHTS:
        raise HTTPException(status_code=400, detail="Unsupported video quality.")
    if audio_bitrate not in ALLOWED_BITRATES:
        raise HTTPException(status_code=400, detail="Unsupported audio bitrate.")

    has_ffmpeg = ffmpeg_available()
    if media_type == "audio" and not has_ffmpeg:
        raise HTTPException(status_code=503, detail="Audio conversion needs FFmpeg. It is not installed/configured on the server yet.")

    temp_dir = tempfile.mkdtemp(prefix=prefix)
    output_template = str(Path(temp_dir) / "raa-media.%(ext)s")
    options = {
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 35,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "file_access_retries": 2,
        "overwrites": True,
        "continuedl": True,
        "cachedir": False,
        "logger": logger,
    }

    configured_ffmpeg = os.getenv("FFMPEG_LOCATION", "").strip()
    if configured_ffmpeg:
        options["ffmpeg_location"] = configured_ffmpeg

    if media_type == "audio":
        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(audio_bitrate),
            }],
        })
    elif has_ffmpeg:
        options.update({
            "format": f"bestvideo[height<={quality}]+bestaudio/best[height<={quality}]",
            "merge_output_format": "mp4",
        })
    else:
        options.update({"format": f"best[height<={quality}]/best", "logger": logger})

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("Extractor returned no media information")

        allowed_exts = {".mp3"} if media_type == "audio" else {".mp4", ".mkv", ".webm", ".mov"}
        output_files = [
            item for item in Path(temp_dir).iterdir()
            if item.is_file() and item.suffix.lower() in allowed_exts and item.stat().st_size > 0
        ]
        if not output_files:
            raise RuntimeError("No supported output file was created")
        media_file = max(output_files, key=lambda item: item.stat().st_size)

        filename = "raa-instagram-audio.mp3" if media_type == "audio" else f"raa-instagram-reel{media_file.suffix.lower()}"
        content_type = "audio/mpeg" if media_type == "audio" else ("video/mp4" if media_file.suffix.lower() == ".mp4" else "application/octet-stream")

        return FileResponse(
            path=str(media_file),
            media_type=content_type,
            filename=filename,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True),
        )

    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        logger.exception("Instagram processing failed (%s): %s", type(exc).__name__, exc)
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=explain_download_error(exc, media_type)) from exc


@app.post("/api/download")
def download_instagram(payload: DownloadRequest):
    safe_url = validate_instagram_url(str(payload.url))
    return make_download(safe_url, payload.media_type, payload.quality, payload.audio_bitrate, "raa-ig-")


# YouTube intentionally remains disabled, as requested earlier.
@app.post("/api/youtube/download")
def download_youtube(payload: DownloadRequest):
    raise HTTPException(status_code=403, detail="YouTube downloading is disabled. Use official download options or authorized media sources.")


# ==========================================
# HEALTH / ADMIN APIs
# ==========================================
@app.get("/health")
def health():
    return {"ok": True, "service": "R.A.A Reels NEXUS", "status": "online", "ffmpeg": ffmpeg_available()}


@app.get("/admin/stats")
def admin_stats(authenticated: bool = Depends(verify_admin)):
    with stats_lock:
        metrics = dict(stats)
    return {
        "service": "R.A.A Reels NEXUS",
        "status": "online",
        "security": {"admin_authentication": "enabled", "security_headers": "enabled"},
        "metrics": metrics,
    }


@app.get("/api/status")
def api_status():
    return {"service": "R.A.A Reels", "status": "operational", "ffmpeg": ffmpeg_available()}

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

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Depends
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, HttpUrl
from starlette.background import BackgroundTask


# ==========================================
# R.A.A REELS - NEXUS API
# ==========================================

app = FastAPI(
    title="R.A.A Reels NEXUS",
    version="2.1.0"
)

logger = logging.getLogger("uvicorn.error")
security = HTTPBasic(auto_error=False)


# ==========================================
# ADMIN STATISTICS
# ==========================================

stats = {
    "total_requests": 0,
    "download_requests": 0,
    "failed_requests": 0
}

stats_lock = Lock()


# ==========================================
# CORS CONFIGURATION
# ==========================================

origins = [
    x.strip()
    for x in os.getenv("ALLOWED_ORIGINS", "").split(",")
    if x.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


# ==========================================
# SECURITY MIDDLEWARE
# ==========================================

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
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=()"
    )
    response.headers["Strict-Transport-Security"] = (
        "max-age=31536000; includeSubDomains"
    )

    return response


# ==========================================
# ADMIN AUTHENTICATION
# ==========================================

def verify_admin(
    credentials: HTTPBasicCredentials = Depends(security)
):

    username = os.getenv("ADMIN_USERNAME", "")
    password = os.getenv("ADMIN_PASSWORD", "")

    if not username or not password:
        raise HTTPException(
            status_code=503,
            detail="Admin credentials are not configured."
        )

    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Admin login required.",
            headers={"WWW-Authenticate": "Basic"}
        )

    valid_username = secrets.compare_digest(
        credentials.username,
        username
    )

    valid_password = secrets.compare_digest(
        credentials.password,
        password
    )

    if not (valid_username and valid_password):
        raise HTTPException(
            status_code=401,
            detail="Invalid admin credentials.",
            headers={"WWW-Authenticate": "Basic"}
        )

    return True


# ==========================================
# PRIVATE ADMIN DASHBOARD PAGE
# ==========================================

@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(
    authenticated: bool = Depends(verify_admin)
):

    html = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#080b08">
<title>R.A.A NEXUS Admin</title>

<style>
* { box-sizing: border-box; }

body {
    margin: 0;
    padding: 20px;
    background: #080b08;
    color: #ffffff;
    font-family: Arial, sans-serif;
}

.container {
    max-width: 900px;
    margin: auto;
}

header {
    padding: 22px;
    background: #111a12;
    border: 1px solid #263b29;
    border-radius: 16px;
    margin-bottom: 20px;
}

h1 {
    margin: 0 0 8px;
    color: #67f58a;
}

.subtitle {
    color: #aab7aa;
    font-size: 13px;
}

.status {
    display: inline-block;
    margin-top: 15px;
    padding: 7px 12px;
    border-radius: 20px;
    background: #14351e;
    color: #67f58a;
    font-size: 12px;
}

.grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 14px;
}

.card {
    padding: 20px;
    background: #111a12;
    border: 1px solid #263b29;
    border-radius: 14px;
}

.card p {
    margin: 0 0 12px;
    color: #aab7aa;
    font-size: 13px;
}

.number {
    font-size: 32px;
    font-weight: bold;
}

.green { color: #67f58a; }
.red { color: #ff7777; }

.section {
    margin-top: 18px;
    padding: 20px;
    background: #111a12;
    border: 1px solid #263b29;
    border-radius: 14px;
}

button {
    margin-top: 14px;
    padding: 12px 18px;
    border: 0;
    border-radius: 8px;
    background: #67f58a;
    color: #061008;
    font-weight: bold;
    cursor: pointer;
}

.small {
    color: #aab7aa;
    font-size: 12px;
    margin-top: 15px;
}

@media(max-width:500px) {
    body { padding: 12px; }
    .grid {
        grid-template-columns: 1fr 1fr;
        gap: 9px;
    }
    .card { padding: 14px; }
    .number { font-size: 25px; }
}
</style>
</head>

<body>
<div class="container">

<header>
    <h1>R.A.A NEXUS</h1>
    <div class="subtitle">Private Administration Dashboard</div>
    <div class="status" id="status">● CONNECTING...</div>
</header>

<div class="grid">

    <div class="card">
        <p>Total Requests</p>
        <div class="number green" id="total">0</div>
    </div>

    <div class="card">
        <p>API Requests</p>
        <div class="number" id="downloads">0</div>
    </div>

    <div class="card">
        <p>Failed Requests</p>
        <div class="number red" id="failed">0</div>
    </div>

    <div class="card">
        <p>Service Status</p>
        <div class="number green" id="service">ONLINE</div>
    </div>

</div>

<div class="section">
    <h3>Security Monitor</h3>
    <p id="auth">Admin authentication: Checking...</p>
    <p id="headers">Security headers: Checking...</p>
    <p class="small" id="updated">Waiting for data...</p>

    <button onclick="loadStats()">Refresh Statistics</button>
</div>

<div class="small">
    R.A.A Reels NEXUS | Private Admin Panel
</div>

</div>

<script>
async function loadStats() {
    const status = document.getElementById("status");

    try {
        const response = await fetch("/admin/stats", {
            cache: "no-store"
        });

        if (!response.ok) {
            throw new Error("Authentication or server error");
        }

        const data = await response.json();
        const metrics = data.metrics;

        document.getElementById("total").textContent =
            metrics.total_requests;

        document.getElementById("downloads").textContent =
            metrics.download_requests;

        document.getElementById("failed").textContent =
            metrics.failed_requests;

        document.getElementById("service").textContent =
            data.status.toUpperCase();

        document.getElementById("auth").textContent =
            "Admin authentication: " +
            data.security.admin_authentication;

        document.getElementById("headers").textContent =
            "Security headers: " +
            data.security.security_headers;

        document.getElementById("updated").textContent =
            "Last updated: " + new Date().toLocaleTimeString();

        status.textContent = "● SYSTEM ONLINE";

    } catch (error) {
        status.textContent = "● CONNECTION ERROR";
    }
}

loadStats();
setInterval(loadStats, 10000);
</script>

</body>
</html>
"""

    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store"}
    )


# ==========================================
# WEBSITE ROUTES
# ==========================================

@app.get("/")
def home():

    return FileResponse(
        str(Path(__file__).with_name("index.html")),
        media_type="text/html"
    )


# Instagram / Android PWA Share Target route.
# The shared URL query parameters are preserved in the browser address.
@app.get("/share")
def share_page():

    return FileResponse(
        str(Path(__file__).with_name("index.html")),
        media_type="text/html",
        headers={"Cache-Control": "no-store"}
    )


@app.get("/logo.png")
def get_logo():

    return FileResponse(
        str(Path(__file__).with_name("logo.png")),
        media_type="image/png"
    )


# ==========================================
# PWA MANIFEST ROUTE
# ==========================================

@app.get("/manifest.json")
def get_manifest():

    return FileResponse(
        str(Path(__file__).with_name("manifest.json")),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"}
    )


# ==========================================
# PWA SERVICE WORKER ROUTE
# ==========================================

@app.get("/sw.js")
def get_service_worker():

    return FileResponse(
        str(Path(__file__).with_name("sw.js")),
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/"
        }
    )


# ==========================================
# REQUEST MODEL
# ==========================================

class DownloadRequest(BaseModel):

    url: HttpUrl
    media_type: str = "video"
    quality: int = 1080
    audio_bitrate: int = 192


ALLOWED_HEIGHTS = {
    144, 240, 360, 480,
    720, 1080, 1440, 2160, 4320
}

ALLOWED_BITRATES = {
    64, 128, 192, 256, 320
}


# ==========================================
# INSTAGRAM URL VALIDATION
# ==========================================

def validate_instagram_url(raw: str) -> str:

    parsed = urlparse(raw)

    if parsed.scheme != "https" or parsed.hostname not in {
        "instagram.com",
        "www.instagram.com"
    }:

        raise HTTPException(
            status_code=400,
            detail="Only HTTPS Instagram URLs are accepted."
        )

    if not re.match(
        r"^/(reel|reels|p)/[A-Za-z0-9_-]+/?$",
        parsed.path
    ):

        raise HTTPException(
            status_code=400,
            detail="Paste a valid Instagram Reel or post URL."
        )

    return raw


# ==========================================
# MEDIA PROCESSING
# ==========================================

def make_download(
    url: str,
    media_type: str,
    quality: int,
    audio_bitrate: int,
    prefix: str
):

    if media_type not in {"video", "audio"}:

        raise HTTPException(
            status_code=400,
            detail="Choose video or audio."
        )

    if quality not in ALLOWED_HEIGHTS:

        raise HTTPException(
            status_code=400,
            detail="Unsupported video quality."
        )

    if audio_bitrate not in ALLOWED_BITRATES:

        raise HTTPException(
            status_code=400,
            detail="Unsupported audio bitrate."
        )

    temp_dir = tempfile.mkdtemp(prefix=prefix)

    output_template = str(
        Path(temp_dir) / "raa-media.%(ext)s"
    )

    options = {
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 25,
        "retries": 1,
        "extractor_retries": 1,
        "overwrites": True
    }

    if media_type == "audio":

        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(audio_bitrate)
            }]
        })

    else:

        options.update({
            "format": (
                f"bestvideo[height<={quality}]"
                f"+bestaudio/best[height<={quality}]"
            ),
            "merge_output_format": "mp4"
        })

    try:

        with yt_dlp.YoutubeDL(options) as ydl:

            info = ydl.extract_info(
                url,
                download=True
            )

            if not info:
                raise RuntimeError(
                    "No media information returned."
                )

        wanted_exts = (
            {".mp3"}
            if media_type == "audio"
            else {".mp4", ".mkv", ".webm", ".mov"}
        )

        files = [
            p for p in Path(temp_dir).glob("*")
            if p.is_file()
            and p.suffix.lower() in wanted_exts
            and p.stat().st_size > 0
        ]

        if not files:

            raise RuntimeError(
                "No output media file was created."
            )

        media_file = max(
            files,
            key=lambda p: p.stat().st_size
        )

        filename = (
            "raa-instagram-audio.mp3"
            if media_type == "audio"
            else "raa-instagram-reel" + media_file.suffix.lower()
        )

        response_type = (
            "audio/mpeg"
            if media_type == "audio"
            else (
                "video/mp4"
                if media_file.suffix.lower() == ".mp4"
                else "application/octet-stream"
            )
        )

        return FileResponse(
            str(media_file),
            media_type=response_type,
            filename=filename,
            background=BackgroundTask(
                lambda: shutil.rmtree(
                    temp_dir,
                    ignore_errors=True
                )
            )
        )

    except HTTPException:

        shutil.rmtree(
            temp_dir,
            ignore_errors=True
        )

        raise

    except Exception as exc:

        logger.exception(
            "Instagram media processing failed: %s",
            type(exc).__name__
        )

        shutil.rmtree(
            temp_dir,
            ignore_errors=True
        )

        raise HTTPException(
            status_code=422,
            detail=(
                "Could not process this media. "
                "Use content you own or have permission to download."
            )
        ) from exc


# ==========================================
# INSTAGRAM DOWNLOAD API
# ==========================================

@app.post("/api/download")
def download_instagram(payload: DownloadRequest):

    url = validate_instagram_url(
        str(payload.url)
    )

    return make_download(
        url,
        payload.media_type,
        payload.quality,
        payload.audio_bitrate,
        "raa-ig-"
    )


# ==========================================
# YOUTUBE ENDPOINT
# ==========================================

@app.post("/api/youtube/download")
def download_youtube(payload: DownloadRequest):

    raise HTTPException(
        status_code=403,
        detail=(
            "YouTube downloading is temporarily unavailable. "
            "Use official download options or authorized media sources."
        )
    )


# ==========================================
# HEALTH MONITORING
# ==========================================

@app.get("/health")
def health():

    return {
        "ok": True,
        "service": "R.A.A Reels NEXUS",
        "status": "online"
    }


# ==========================================
# PRIVATE ADMIN DASHBOARD API
# ==========================================

@app.get("/admin/stats")
def admin_stats(
    authenticated: bool = Depends(verify_admin)
):

    with stats_lock:
        metrics = dict(stats)

    return {
        "service": "R.A.A Reels NEXUS",
        "status": "online",
        "security": {
            "admin_authentication": "enabled",
            "security_headers": "enabled"
        },
        "metrics": metrics
    }


# ==========================================
# ROOT STATUS
# ==========================================

@app.get("/api/status")
def api_status():

    return {
        "service": "R.A.A Reels",
        "status": "operational"
    }

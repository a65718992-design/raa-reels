
import os
import re
import time
import shutil
import zipfile
import tempfile
import logging
import secrets
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse
from collections import deque
from contextlib import asynccontextmanager

import yt_dlp

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Depends,
    status,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
)
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field, HttpUrl
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.background import BackgroundTask


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

APP_NAME = "R.A.A Smart Media Hub"
APP_VERSION = "3.0.0"

BASE_DIR = Path(__file__).resolve().parent

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("raa-reels")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

ALLOWED_ORIGINS = [
    item.strip()
    for item in os.getenv(
        "ALLOWED_ORIGINS",
        "https://raa-reels.onrender.com"
    ).split(",")
    if item.strip()
]

MAX_CONCURRENT_DOWNLOADS = max(
    1,
    int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
)

DOWNLOAD_TIMEOUT = 180

download_semaphore = __import__("asyncio").Semaphore(
    MAX_CONCURRENT_DOWNLOADS
)

stats_lock = Lock()

stats = {
    "requests": 0,
    "downloads": 0,
    "failed": 0,
    "started_at": time.time(),
    "recent_requests": deque(maxlen=30),
}


# --------------------------------------------------
# APP LIFECYCLE
# --------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("%s started", APP_NAME)
    yield
    logger.info("%s stopped", APP_NAME)


app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


# --------------------------------------------------
# CORS
# --------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


# --------------------------------------------------
# SECURITY HEADERS + REQUEST STATS
# --------------------------------------------------

class SecurityMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request: Request, call_next):

        with stats_lock:
            stats["requests"] += 1
            stats["recent_requests"].append({
                "path": request.url.path,
                "method": request.method,
                "time": time.time(),
            })

        response = await call_next(request)

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"

        return response


app.add_middleware(SecurityMiddleware)


# --------------------------------------------------
# FILE HELPERS
# --------------------------------------------------

def serve_file(
    filename: str,
    media_type: str = "application/octet-stream",
    cache_control: str = "public, max-age=3600",
):
    path = BASE_DIR / filename

    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": cache_control},
    )


# --------------------------------------------------
# STATIC / PWA / SEO ROUTES
# --------------------------------------------------

@app.get("/", include_in_schema=False)
async def homepage():
    return serve_file("index.html", "text/html; charset=utf-8", "no-cache")


@app.get("/share", include_in_schema=False)
async def share_page():
    return serve_file("index.html", "text/html; charset=utf-8", "no-cache")


@app.get(
    "/google7d127fb98c7d043a.html",
    include_in_schema=False,
)
async def google_verification():
    return serve_file(
        "google7d127fb98c7d043a.html",
        "text/html",
        "no-cache",
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap():
    return serve_file(
        "sitemap.xml",
        "application/xml",
        "no-cache",
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots():
    return serve_file(
        "robots.txt",
        "text/plain",
        "no-cache",
    )


@app.get("/logo.png", include_in_schema=False)
async def logo():
    return serve_file("logo.png", "image/png")


@app.get("/manifest.json", include_in_schema=False)
async def manifest():
    return serve_file(
        "manifest.json",
        "application/manifest+json",
        "no-cache",
    )


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    return serve_file(
        "sw.js",
        "application/javascript",
        "no-cache",
    )


# --------------------------------------------------
# REQUEST MODEL
# --------------------------------------------------

class DownloadRequest(BaseModel):

    url: HttpUrl

    media_type: str = Field(
        default="video",
        pattern="^(video|audio|photo)$",
    )

    quality: int = Field(default=1080, ge=144, le=4320)

    audio_bitrate: int = Field(
        default=192,
        ge=64,
        le=320,
    )


ALLOWED_QUALITIES = {
    144, 240, 360, 480, 720,
    1080, 1440, 2160, 4320,
}

ALLOWED_BITRATES = {
    64, 96, 128, 160, 192, 256, 320,
}


# --------------------------------------------------
# INSTAGRAM URL VALIDATION
# --------------------------------------------------

INSTAGRAM_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

INSTAGRAM_PATH = re.compile(
    r"^/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?$",
    re.IGNORECASE,
)


def validate_instagram_url(raw_url: str) -> str:

    parsed = urlparse(raw_url.strip())

    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(
            status_code=400,
            detail="Only valid Instagram links are supported.",
        )

    if parsed.hostname not in INSTAGRAM_HOSTS:
        raise HTTPException(
            status_code=400,
            detail="Please enter an Instagram link.",
        )

    if parsed.port not in (None, 80, 443):
        raise HTTPException(
            status_code=400,
            detail="Invalid Instagram link.",
        )

    if parsed.username or parsed.password:
        raise HTTPException(
            status_code=400,
            detail="Invalid Instagram link.",
        )

    if not INSTAGRAM_PATH.fullmatch(parsed.path):
        raise HTTPException(
            status_code=400,
            detail="Unsupported Instagram link format.",
        )

    return "https://www.instagram.com" + parsed.path


# --------------------------------------------------
# FFMPEG CHECK
# --------------------------------------------------

def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


# --------------------------------------------------
# DOWNLOAD ERROR HANDLING
# --------------------------------------------------

def explain_download_error(error: Exception) -> str:

    message = str(error).lower()

    if "private" in message or "login" in message:
        return (
            "This content may be private or require Instagram login. "
            "Only accessible public content is supported."
        )

    if "429" in message or "rate" in message:
        return (
            "Instagram temporarily limited requests. "
            "Please wait and try again later."
        )

    if "unsupported url" in message:
        return "This Instagram link is not supported."

    if "ffmpeg" in message:
        return "Media processing requires FFmpeg on the server."

    return (
        "Download failed. The Instagram content may be unavailable "
        "or temporarily inaccessible."
    )


# --------------------------------------------------
# OUTPUT FILE HELPERS
# --------------------------------------------------

def get_media_files(folder: Path):

    excluded_extensions = {
        ".json",
        ".description",
        ".part",
        ".ytdl",
        ".temp",
    }

    files = []

    for path in folder.iterdir():

        if not path.is_file():
            continue

        if path.suffix.lower() in excluded_extensions:
            continue

        if path.name.endswith(".part"):
            continue

        files.append(path)

    return sorted(files)


def create_carousel_zip(files, folder: Path):

    zip_path = folder / "raa-instagram-media.zip"

    with zipfile.ZipFile(
        zip_path,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=3,
    ) as archive:

        for index, file in enumerate(files, start=1):

            safe_name = re.sub(
                r"[^A-Za-z0-9._-]",
                "_",
                file.name,
            )

            archive.write(
                file,
                arcname=f"media_{index}_{safe_name}",
            )

    return zip_path


# --------------------------------------------------
# YT-DLP DOWNLOAD ENGINE
# --------------------------------------------------

def make_download(data: DownloadRequest):

    temp_dir = Path(
        tempfile.mkdtemp(prefix="raa_download_")
    )

    try:

        url = validate_instagram_url(str(data.url))

        if data.quality not in ALLOWED_QUALITIES:
            raise HTTPException(
                status_code=400,
                detail="Unsupported video quality.",
            )

        if data.audio_bitrate not in ALLOWED_BITRATES:
            raise HTTPException(
                status_code=400,
                detail="Unsupported audio bitrate.",
            )

        if data.media_type == "audio" and not ffmpeg_available():
            raise HTTPException(
                status_code=503,
                detail="Audio conversion is temporarily unavailable.",
            )

        options = {
            "outtmpl": str(temp_dir / "%(title).80s_%(id)s.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": False,
            "ignoreerrors": False,
            "restrictfilenames": True,
            "windowsfilenames": True,
            "socket_timeout": 25,
            "retries": 2,
            "fragment_retries": 2,
            "extractor_retries": 1,
            "cachedir": False,
            "overwrites": True,
        }

        if data.media_type == "video":

            options.update({
                "format": (
                    f"bestvideo[height<={data.quality}]"
                    "+bestaudio/"
                    f"best[height<={data.quality}]"
                    "/best"
                ),
                "merge_output_format": "mp4",
            })

        elif data.media_type == "audio":

            options.update({
                "format": "bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": str(data.audio_bitrate),
                }],
            })

        elif data.media_type == "photo":

            options.update({
                "format": "best",
                "writethumbnail": False,
            })

        with yt_dlp.YoutubeDL(options) as downloader:

            downloader.download([url])

        files = get_media_files(temp_dir)

        if not files:
            raise RuntimeError("No downloadable media was returned.")

        if data.media_type == "photo":

            image_extensions = {
                ".jpg", ".jpeg", ".png", ".webp",
            }

            files = [
                file for file in files
                if file.suffix.lower() in image_extensions
            ]

            if not files:
                raise RuntimeError("No photo files were found.")

        if len(files) > 1:

            output_file = create_carousel_zip(files, temp_dir)

            download_name = "RAA_Instagram_Carousel.zip"
            content_type = "application/zip"

        else:

            output_file = files[0]

            download_name = output_file.name

            extension = output_file.suffix.lower()

            content_types = {
                ".mp4": "video/mp4",
                ".m4v": "video/mp4",
                ".mp3": "audio/mpeg",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
            }

            content_type = content_types.get(
                extension,
                "application/octet-stream",
            )

        with stats_lock:
            stats["downloads"] += 1

        return FileResponse(
            path=output_file,
            media_type=content_type,
            filename=download_name,
            background=BackgroundTask(
                shutil.rmtree,
                temp_dir,
                ignore_errors=True,
            ),
        )

    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    except Exception as error:

        logger.exception("Download failed")

        shutil.rmtree(temp_dir, ignore_errors=True)

        with stats_lock:
            stats["failed"] += 1

        raise HTTPException(
            status_code=502,
            detail=explain_download_error(error),
        )


# --------------------------------------------------
# DOWNLOAD API
# --------------------------------------------------

@app.post("/api/download")
async def download_media(data: DownloadRequest):

    async with download_semaphore:

        return await run_in_threadpool(
            make_download,
            data,
        )


# --------------------------------------------------
# YOUTUBE DISABLED
# --------------------------------------------------

@app.post("/api/youtube")
async def youtube_disabled():

    raise HTTPException(
        status_code=403,
        detail="YouTube downloading is not supported.",
    )


# --------------------------------------------------
# HEALTH / STATUS
# --------------------------------------------------

@app.get("/health")
async def health():

    return {
        "status": "ok",
        "app": APP_NAME,
        "version": APP_VERSION,
    }


@app.get("/api/status")
async def api_status():

    return {
        "status": "online",
        "version": APP_VERSION,
        "features": {
            "instagram_video": True,
            "instagram_audio": True,
            "instagram_photo": True,
            "instagram_carousel": True,
            "youtube": False,
        },
        "ffmpeg": ffmpeg_available(),
    }


# --------------------------------------------------
# ADMIN AUTHENTICATION
# --------------------------------------------------

security = HTTPBasic()


def verify_admin(
    credentials: HTTPBasicCredentials = Depends(security),
):

    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        raise HTTPException(
            status_code=503,
            detail="Admin credentials are not configured.",
        )

    valid_username = secrets.compare_digest(
        credentials.username,
        ADMIN_USERNAME,
    )

    valid_password = secrets.compare_digest(
        credentials.password,
        ADMIN_PASSWORD,
    )

    if not (valid_username and valid_password):

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials.",
            headers={"WWW-Authenticate": "Basic"},
        )

    return credentials.username


# --------------------------------------------------
# ADMIN DASHBOARD
# --------------------------------------------------

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
    username: str = Depends(verify_admin),
):

    return HTMLResponse("""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>R.A.A Admin</title>
<style>
*{box-sizing:border-box}
body{margin:0;padding:24px;background:#09070e;color:#fff;
font-family:Arial,sans-serif}
main{max-width:850px;margin:auto}
h1{color:#d6b46a}
.grid{display:grid;grid-template-columns:repeat(2,1fr);
gap:14px;margin-top:24px}
.card{padding:22px;border:1px solid #33263f;
border-radius:16px;background:#15101d}
.value{font-size:30px;font-weight:bold;margin-top:12px}
small{color:#b8a9c6}
button{background:#6e3ca0;color:white;border:0;
padding:12px 18px;border-radius:9px;margin-top:20px}
@media(min-width:650px){.grid{grid-template-columns:repeat(4,1fr)}}
</style>
</head>
<body>
<main>
<h1>R.A.A Reels — Admin</h1>
<small>Private server dashboard</small>
<div class="grid">
<div class="card">Requests<div class="value" id="requests">—</div></div>
<div class="card">Downloads<div class="value" id="downloads">—</div></div>
<div class="card">Failed<div class="value" id="failed">—</div></div>
<div class="card">Uptime<div class="value" id="uptime">—</div></div>
</div>
<button onclick="loadStats()">Refresh stats</button>
</main>
<script>
async function loadStats(){
try{
const response=await fetch('/admin/stats',{cache:'no-store'});
if(!response.ok)throw new Error('Unable to load stats');
const data=await response.json();
document.getElementById('requests').textContent=data.requests;
document.getElementById('downloads').textContent=data.downloads;
document.getElementById('failed').textContent=data.failed;
document.getElementById('uptime').textContent=data.uptime+'s';
}catch(error){
document.getElementById('uptime').textContent='Error';
}
}
loadStats();
</script>
</body>
</html>
""")


@app.get("/admin/stats")
async def admin_stats(
    username: str = Depends(verify_admin),
):

    with stats_lock:

        uptime = int(time.time() - stats["started_at"])

        return {
            "requests": stats["requests"],
            "downloads": stats["downloads"],
            "failed": stats["failed"],
            "uptime": uptime,
            "recent_requests": list(stats["recent_requests"]),
        }


# --------------------------------------------------
# END
# --------------------------------------------------

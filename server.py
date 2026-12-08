
from __future__ import annotations

import os
import re
import time
import shutil
import secrets
import logging
import tempfile
import zipfile
import threading

from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Literal

import yt_dlp

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Depends,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    JSONResponse,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field


# ============================================================
# R.A.A SMART MEDIA HUB — NEXUS BACKEND
# A1 EXPRESS
# ============================================================

APP_NAME = "R.A.A Smart Media Hub"
APP_VERSION = "3.0.0"

BASE_DIR = Path(__file__).resolve().parent

MAX_FILE_SIZE = 250 * 1024 * 1024
MAX_PLAYLIST_ITEMS = 30
MAX_CONCURRENT_DOWNLOADS = 2
DOWNLOAD_TIMEOUT = 240

ALLOWED_QUALITIES = {
    144, 240, 360, 480, 720, 1080, 1440, 2160
}

ALLOWED_BITRATES = {
    64, 96, 128, 160, 192, 256, 320
}

ALLOWED_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v"
}

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".avif"
}

AUDIO_EXTENSIONS = {
    ".mp3"
}


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | RAA | %(levelname)s | %(message)s",
)

logger = logging.getLogger("raa")


# ============================================================
# RUNTIME STATE
# ============================================================

download_semaphore = __import__("asyncio").Semaphore(
    MAX_CONCURRENT_DOWNLOADS
)

stats_lock = threading.Lock()

STATS = {
    "requests": 0,
    "downloads_started": 0,
    "downloads_completed": 0,
    "downloads_failed": 0,
    "active_downloads": 0,
    "started_at": time.time(),
}


def update_stats(key: str, amount: int = 1) -> None:
    with stats_lock:
        STATS[key] = STATS.get(key, 0) + amount


def stats_snapshot() -> dict:
    with stats_lock:
        result = dict(STATS)

    result["uptime_seconds"] = int(
        time.time() - STATS["started_at"]
    )

    return result


# ============================================================
# FASTAPI APP
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "%s v%s starting",
        APP_NAME,
        APP_VERSION,
    )

    yield

    logger.info("%s shutting down", APP_NAME)


app = FastAPI(
    title="R.A.A Reels NEXUS",
    description="Lightweight Instagram media processing backend.",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


# ============================================================
# CORS
# ============================================================

allowed_origins = [
    origin.strip()
    for origin in os.getenv(
        "ALLOWED_ORIGINS",
        "https://raa-reels.onrender.com",
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


# ============================================================
# SECURITY HEADERS + REQUEST COUNTER
# ============================================================

@app.middleware("http")
async def security_middleware(request: Request, call_next):
    update_stats("requests")

    response = await call_next(request)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=()"
    )

    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"

    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"

    return response


# ============================================================
# STATIC FILE HELPER
# ============================================================

def serve_file(
    filename: str,
    media_type: str | None = None,
    cache_control: str = "public, max-age=3600",
):
    path = BASE_DIR / filename

    if not path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Requested file not found.",
        )

    return FileResponse(
        path=str(path),
        media_type=media_type,
        headers={
            "Cache-Control": cache_control
        },
    )


# ============================================================
# BASIC APP ROUTES
# ============================================================

@app.get("/", include_in_schema=False)
async def homepage():
    return serve_file(
        "index.html",
        "text/html",
        "no-cache",
    )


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


@app.get("/logo.png", include_in_schema=False)
async def logo():
    return serve_file("logo.png", "image/png")


@app.get("/logo-192.png", include_in_schema=False)
async def logo_192():
    return serve_file("logo-192.png", "image/png")


@app.get("/logo-512.png", include_in_schema=False)
async def logo_512():
    return serve_file("logo-512.png", "image/png")


@app.get("/logo-maskable-512.png", include_in_schema=False)
async def logo_maskable():
    return serve_file("logo-maskable-512.png", "image/png")


@app.get("/google7d127fb98c7d043a.html", include_in_schema=False)
async def google_verification():
    return serve_file(
        "google7d127fb98c7d043a.html",
        "text/html",
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots():
    path = BASE_DIR / "robots.txt"

    if path.is_file():
        return serve_file("robots.txt", "text/plain")

    return PlainTextResponse(
        "User-agent: *\n"
        "Allow: /\n\n"
        "Sitemap: https://raa-reels.onrender.com/sitemap.xml\n"
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap():
    path = BASE_DIR / "sitemap.xml"

    if path.is_file():
        return serve_file(
            "sitemap.xml",
            "application/xml",
        )

    return PlainTextResponse(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://raa-reels.onrender.com/</loc></url>'
        '</urlset>',
        media_type="application/xml",
    )


# ============================================================
# ANDROID / PWA SHARE TARGET
# ============================================================

@app.get("/share", include_in_schema=False)
async def receive_share(request: Request):
    query = request.url.query

    destination = "/"

    if query:
        destination += "?" + query

    return RedirectResponse(
        url=destination,
        status_code=303,
    )


# ============================================================
# REQUEST MODEL
# ============================================================

class DownloadRequest(BaseModel):
    url: str = Field(
        min_length=10,
        max_length=2048,
    )

    media_type: Literal[
        "video",
        "photo",
        "audio",
    ] = "video"

    quality: int = Field(
        default=1080,
        ge=144,
        le=2160,
    )

    audio_bitrate: int = Field(
        default=192,
        ge=64,
        le=320,
    )


# ============================================================
# INSTAGRAM URL VALIDATION
# ============================================================

INSTAGRAM_PATH = re.compile(
    r"^/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?$",
    re.IGNORECASE,
)


def validate_instagram_url(raw_url: str) -> str:
    try:
        parsed = urlsplit(raw_url.strip())

        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError("Invalid URL scheme")

        if parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError("Unsupported website")

        if parsed.username or parsed.password:
            raise ValueError("URL credentials are not allowed")

        if parsed.port not in (None, 80, 443):
            raise ValueError("Unsupported port")

        if not INSTAGRAM_PATH.fullmatch(parsed.path):
            raise ValueError("Unsupported Instagram link")

        # Remove tracking parameters and normalize HTTPS.
        clean_url = urlunsplit((
            "https",
            "www.instagram.com",
            parsed.path.rstrip("/") + "/",
            "",
            "",
        ))

        return clean_url

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail="Enter a valid public Instagram post or Reel URL.",
        )


# ============================================================
# FFMPEG DETECTION
# ============================================================

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")


def ffmpeg_available() -> bool:
    return bool(FFMPEG_PATH)


# ============================================================
# TEMP FILE MANAGEMENT
# ============================================================

def cleanup_directory(directory: str) -> None:
    try:
        shutil.rmtree(
            directory,
            ignore_errors=True,
        )
    except Exception:
        logger.exception("Temporary directory cleanup failed")


def safe_filename(value: str, fallback: str) -> str:
    value = Path(value).name

    value = re.sub(
        r"[^A-Za-z0-9._-]+",
        "_",
        value,
    )

    value = value.strip("._-")

    return value[:120] or fallback


def find_media_files(
    directory: str,
    media_type: str,
) -> list[Path]:

    if media_type == "video":
        allowed = VIDEO_EXTENSIONS

    elif media_type == "photo":
        allowed = IMAGE_EXTENSIONS

    else:
        allowed = AUDIO_EXTENSIONS

    root = Path(directory)

    files = []

    for path in root.rglob("*"):
        if not path.is_file():
            continue

        if path.suffix.lower() not in allowed:
            continue

        if path.stat().st_size <= 0:
            continue

        if path.stat().st_size > MAX_FILE_SIZE:
            continue

        files.append(path)

    return sorted(files)


# ============================================================
# YT-DLP CONFIGURATION
# ============================================================

def build_ytdlp_options(
    output_directory: str,
    payload: DownloadRequest,
) -> dict:

    output_template = str(
        Path(output_directory) /
        "%(title).80B_%(id)s.%(ext)s"
    )

    options = {
        "outtmpl": output_template,

        "quiet": True,
        "no_warnings": True,
        "noprogress": True,

        "noplaylist": False,
        "playlistend": MAX_PLAYLIST_ITEMS,

        "ignoreerrors": True,

        "cachedir": False,

        "restrictfilenames": True,

        "socket_timeout": 20,

        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 2,

        "concurrent_fragment_downloads": 2,

        "max_filesize": MAX_FILE_SIZE,

        "writethumbnail": False,
        "writeinfojson": False,
        "writesubtitles": False,
        "writeautomaticsub": False,

        "overwrites": True,
        "continuedl": False,
    }

    if FFMPEG_PATH:
        options["ffmpeg_location"] = FFMPEG_PATH

    if payload.media_type == "video":

        if ffmpeg_available():
            options["format"] = (
                f"bv*[height<={payload.quality}]+ba/"
                f"b[height<={payload.quality}]/best"
            )

            options["merge_output_format"] = "mp4"

        else:
            options["format"] = (
                f"best[height<={payload.quality}]/best"
            )

    elif payload.media_type == "photo":

        options["format"] = (
            "best[ext=jpg]/"
            "best[ext=webp]/"
            "best[ext=png]/"
            "best"
        )

    elif payload.media_type == "audio":

        if not ffmpeg_available():
            raise HTTPException(
                status_code=503,
                detail="Audio conversion requires FFmpeg on the server.",
            )

        options["format"] = "bestaudio/best"

        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(payload.audio_bitrate),
            }
        ]

    return options


# ============================================================
# DOWNLOAD ENGINE
# ============================================================

def create_download(
    payload: DownloadRequest,
) -> tuple[str, str, str, str]:

    temp_directory = tempfile.mkdtemp(
        prefix="raa_nexus_"
    )

    try:
        url = validate_instagram_url(payload.url)

        if payload.quality not in ALLOWED_QUALITIES:
            raise HTTPException(
                status_code=400,
                detail="Unsupported video quality.",
            )

        if payload.audio_bitrate not in ALLOWED_BITRATES:
            raise HTTPException(
                status_code=400,
                detail="Unsupported audio bitrate.",
            )

        options = build_ytdlp_options(
            temp_directory,
            payload,
        )

        logger.info(
            "Starting %s extraction",
            payload.media_type,
        )

        with yt_dlp.YoutubeDL(options) as downloader:
            downloader.download([url])

        files = find_media_files(
            temp_directory,
            payload.media_type,
        )

        if not files:
            raise RuntimeError(
                "No supported media files were produced."
            )

        # One file: send directly.
        if len(files) == 1:
            selected = files[0]

            download_name = safe_filename(
                selected.name,
                "RAA_Download" + selected.suffix,
            )

            return (
                str(selected),
                temp_directory,
                download_name,
                payload.media_type,
            )

        # Multiple photos/videos/audio files:
        # package them into one ZIP.
        zip_path = Path(temp_directory) / "RAA_Media.zip"

        with zipfile.ZipFile(
            zip_path,
            mode="w",
            compression=zipfile.ZIP_STORED,
            allowZip64=True,
        ) as archive:

            for index, file_path in enumerate(files, start=1):
                archive_name = (
                    f"{index:02d}_"
                    f"{safe_filename(file_path.name, 'media')}"
                )

                archive.write(
                    file_path,
                    arcname=archive_name,
                )

        if zip_path.stat().st_size > MAX_FILE_SIZE:
            raise RuntimeError(
                "Combined download exceeds the server limit."
            )

        return (
            str(zip_path),
            temp_directory,
            "RAA_Media.zip",
            "zip",
        )

    except HTTPException:
        cleanup_directory(temp_directory)
        raise

    except Exception as error:
        logger.warning(
            "Media extraction failed: %s",
            type(error).__name__,
        )

        cleanup_directory(temp_directory)

        raise HTTPException(
            status_code=502,
            detail=(
                "Instagram could not provide this media. "
                "The post may be private, unavailable, "
                "unsupported, or temporarily rate-limited."
            ),
        )


# ============================================================
# DOWNLOAD API
# ============================================================

@app.post("/api/download")
async def download_media(
    payload: DownloadRequest,
):

    update_stats("downloads_started")
    update_stats("active_downloads")

    acquired = False

    try:
        try:
            await __import__("asyncio").wait_for(
                download_semaphore.acquire(),
                timeout=10,
            )
            acquired = True

        except TimeoutError:
            raise HTTPException(
                status_code=429,
                detail="Download server is busy. Please try again shortly.",
            )

        result = await run_in_threadpool(
            create_download,
            payload,
        )

        file_path, temp_directory, filename, media_type = result

        if media_type == "zip":
            response_type = "application/zip"

        elif media_type == "audio":
            response_type = "audio/mpeg"

        elif media_type == "photo":
            extension = Path(file_path).suffix.lower()

            response_type = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
                ".avif": "image/avif",
            }.get(extension, "application/octet-stream")

        else:
            response_type = "video/mp4"

        update_stats("downloads_completed")

        return FileResponse(
            path=file_path,
            media_type=response_type,
            filename=filename,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
            background=BackgroundTask(
                cleanup_directory,
                temp_directory,
            ),
        )

    except HTTPException:
        update_stats("downloads_failed")
        raise

    except Exception:
        update_stats("downloads_failed")

        logger.exception("Unexpected download API error")

        raise HTTPException(
            status_code=500,
            detail="An unexpected server error occurred.",
        )

    finally:
        if acquired:
            download_semaphore.release()

        update_stats("active_downloads", -1)


# ============================================================
# HEALTH AND STATUS
# ============================================================

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "application": APP_NAME,
        "version": APP_VERSION,
    }


@app.get("/api/status")
async def api_status():
    return {
        "application": APP_NAME,
        "version": APP_VERSION,
        "status": "online",
        "ffmpeg_available": ffmpeg_available(),
        "ffprobe_available": bool(FFPROBE_PATH),
        "supported_media": [
            "video",
            "photo",
            "audio",
            "carousel_zip",
        ],
        "maximum_file_size_mb": MAX_FILE_SIZE // (1024 * 1024),
        "maximum_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
    }


# ============================================================
# ADMIN AUTHENTICATION
# ============================================================

admin_security = HTTPBasic(auto_error=False)

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")


def require_admin(
    credentials: HTTPBasicCredentials | None = Depends(admin_security),
):
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        raise HTTPException(
            status_code=404,
            detail="Not found.",
        )

    if credentials is None:
        raise HTTPException(
            status_code=401,
            headers={"WWW-Authenticate": "Basic"},
            detail="Authentication required.",
        )

    valid_user = secrets.compare_digest(
        credentials.username.encode(),
        ADMIN_USERNAME.encode(),
    )

    valid_password = secrets.compare_digest(
        credentials.password.encode(),
        ADMIN_PASSWORD.encode(),
    )

    if not (valid_user and valid_password):
        raise HTTPException(
            status_code=401,
            headers={"WWW-Authenticate": "Basic"},
            detail="Invalid credentials.",
        )

    return True


# ============================================================
# ADMIN DASHBOARD
# ============================================================

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
    _: bool = Depends(require_admin),
):

    return HTMLResponse(
        """
        <!DOCTYPE html>
        <html lang="en">
        <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <meta name="theme-color" content="#09070e">
        <title>R.A.A Admin</title>
        <style>
        *{box-sizing:border-box}
        body{
          margin:0;padding:25px;
          background:#09070e;color:#fff;
          font-family:system-ui,sans-serif
        }
        main{max-width:650px;margin:auto}
        h1{color:#e8c77e}
        .grid{
          display:grid;
          grid-template-columns:repeat(2,1fr);
          gap:12px
        }
        .card{
          background:#191321;border:1px solid #392b48;
          border-radius:15px;padding:18px
        }
        .value{font-size:25px;font-weight:900}
        .label{color:#b6a9c1;font-size:12px}
        button{
          background:#7138a9;color:white;border:0;
          border-radius:10px;padding:12px 18px;
          margin:15px 0
        }
        pre{
          white-space:pre-wrap;overflow-wrap:anywhere;
          background:#191321;padding:15px;border-radius:12px
        }
        </style>
        </head>
        <body>
        <main>
          <h1>R.A.A NEXUS ADMIN</h1>
          <p>Private server dashboard</p>
          <button onclick="loadStats()">Refresh statistics</button>
          <div class="grid" id="stats"></div>
          <h3>Server information</h3>
          <pre id="info">Loading...</pre>
        </main>
        <script>
        async function loadStats(){
          try{
            const [a,b]=await Promise.all([
              fetch('/admin/stats',{cache:'no-store'}),
              fetch('/api/status',{cache:'no-store'})
            ]);
            if(!a.ok||!b.ok)throw new Error('Request failed');
            const stats=await a.json();
            const status=await b.json();

            const items=[
              ['Requests',stats.requests],
              ['Downloads started',stats.downloads_started],
              ['Completed',stats.downloads_completed],
              ['Failed',stats.downloads_failed],
              ['Active downloads',stats.active_downloads],
              ['Uptime seconds',stats.uptime_seconds]
            ];

            const grid=document.getElementById('stats');
            grid.replaceChildren();

            for(const [label,value] of items){
              const card=document.createElement('div');
              card.className='card';

              const number=document.createElement('div');
              number.className='value';
              number.textContent=String(value);

              const caption=document.createElement('div');
              caption.className='label';
              caption.textContent=label;

              card.append(number,caption);
              grid.append(card);
            }

            document.getElementById('info').textContent=
              JSON.stringify(status,null,2);

          }catch(error){
            document.getElementById('info').textContent=
              'Unable to load dashboard information.';
          }
        }
        loadStats();
        </script>
        </body>
        </html>
        """
    )


@app.get("/admin/stats")
async def admin_stats(
    _: bool = Depends(require_admin),
):
    return stats_snapshot()


# ============================================================
# END
# ============================================================

logger.info(
    "R.A.A NEXUS backend module loaded: %s",
    APP_VERSION,
)

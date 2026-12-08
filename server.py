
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
import asyncio
import json
import subprocess
import mimetypes

from pathlib import Path
from urllib.parse import urlsplit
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
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field


# ============================================================
# R.A.A SMART MEDIA HUB — NEXUS V10.2
# A1 EXPRESS
# ============================================================

APP_NAME = "R.A.A Smart Media Hub"
APP_VERSION = "10.2.0"

BASE_DIR = Path(__file__).resolve().parent

MAX_FILE_SIZE = 250 * 1024 * 1024
MAX_PLAYLIST_ITEMS = 30
MAX_CONCURRENT_DOWNLOADS = 2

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

download_semaphore = asyncio.Semaphore(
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
        time.time() - result["started_at"]
    )

    return result


# ============================================================
# FASTAPI LIFESPAN
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "%s v%s starting",
        APP_NAME,
        APP_VERSION,
    )

    logger.info("FFmpeg: %s", shutil.which("ffmpeg"))
    logger.info("FFprobe: %s", shutil.which("ffprobe"))

    yield

    logger.info("%s shutting down", APP_NAME)


app = FastAPI(
    title="R.A.A Reels NEXUS",
    description="R.A.A Smart Media Hub backend.",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


# ============================================================
# CORS
# ============================================================

allowed_origins = [
    origin.strip().rstrip("/")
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

    response.headers["Referrer-Policy"] = (
        "strict-origin-when-cross-origin"
    )

    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=()"
    )

    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"

    path = request.url.path

    if path.startswith("/api/") or path == "/share":
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"

    if path == "/sw.js":
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"

    if path == "/manifest.json":
        response.headers["Cache-Control"] = "no-cache"

    return response


# ============================================================
# STATIC FILE HELPERS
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
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )


def serve_icon(filename: str):
    path = BASE_DIR / filename

    if not path.is_file():
        path = BASE_DIR / "logo.png"

    if not path.is_file():
        raise HTTPException(
            status_code=404,
            detail="App icon is unavailable.",
        )

    return FileResponse(
        path=str(path),
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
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


@app.get("/index.html", include_in_schema=False)
async def index_page():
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
    return serve_icon("logo.png")


@app.get("/logo-192.png", include_in_schema=False)
async def logo_192():
    return serve_icon("logo-192.png")


@app.get("/logo-512.png", include_in_schema=False)
async def logo_512():
    return serve_icon("logo-512.png")


@app.get("/logo-maskable-512.png", include_in_schema=False)
async def logo_maskable():
    return serve_icon("logo-maskable-512.png")


@app.get(
    "/google7d127fb98c7d043a.html",
    include_in_schema=False,
)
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
    return serve_file(
        "index.html",
        "text/html",
        "no-store",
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

        hostname = (parsed.hostname or "").lower()

        if hostname not in ALLOWED_HOSTS:
            raise ValueError("Unsupported website")

        if parsed.username or parsed.password:
            raise ValueError("URL credentials are not allowed")

        if parsed.port not in (None, 80, 443):
            raise ValueError("Unsupported port")

        if not INSTAGRAM_PATH.fullmatch(parsed.path):
            raise ValueError("Unsupported Instagram link")

        return (
            "https://www.instagram.com"
            + parsed.path.rstrip("/")
            + "/"
        )

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail=(
                "Enter a valid public Instagram post "
                "or Reel URL."
            ),
        )


# ============================================================
# FFMPEG + FFPROBE
# ============================================================

FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")


def ffmpeg_available() -> bool:
    return bool(FFMPEG_PATH)


def ffprobe_available() -> bool:
    return bool(FFPROBE_PATH)


def get_media_streams(file_path: str) -> list[str]:
    if not FFPROBE_PATH:
        raise RuntimeError(
            "FFprobe is unavailable on the server."
        )

    result = subprocess.run(
        [
            FFPROBE_PATH,
            "-v", "error",
            "-show_entries", "stream=codec_type",
            "-of", "json",
            file_path,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    data = json.loads(result.stdout)

    return [
        stream.get("codec_type")
        for stream in data.get("streams", [])
    ]


def verify_video_has_audio(file_path: str) -> bool:
    streams = get_media_streams(file_path)

    return (
        "video" in streams
        and "audio" in streams
    )


def verify_audio_file(file_path: str) -> bool:
    streams = get_media_streams(file_path)

    return (
        "audio" in streams
        and "video" not in streams
    )


def check_media_dependencies(media_type: str) -> None:
    if media_type not in {"video", "audio"}:
        return

    if not ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="FFmpeg is not installed on the server.",
        )

    if not ffprobe_available():
        raise HTTPException(
            status_code=503,
            detail="FFprobe is not installed on the server.",
        )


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
        logger.exception(
            "Temporary directory cleanup failed"
        )


async def finish_download(directory: str) -> None:
    try:
        await run_in_threadpool(
            cleanup_directory,
            directory,
        )

    finally:
        update_stats("downloads_completed")
        update_stats("active_downloads", -1)
        download_semaphore.release()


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

        try:
            size = path.stat().st_size
        except OSError:
            continue

        if path.suffix.lower() not in allowed:
            continue

        if size <= 0 or size > MAX_FILE_SIZE:
            continue

        files.append(path)

        if len(files) >= MAX_PLAYLIST_ITEMS:
            break

    return sorted(files)


# ============================================================
# YT-DLP CONFIGURATION — VIDEO + AUDIO
# ============================================================

def build_ytdlp_options(
    output_directory: str,
    payload: DownloadRequest,
) -> dict:

    output_template = str(
        Path(output_directory)
        / "%(title).80B_%(id)s.%(ext)s"
    )

    options = {
        "outtmpl": output_template,

        "quiet": True,
        "no_warnings": False,
        "noprogress": True,

        "noplaylist": False,
        "playlistend": MAX_PLAYLIST_ITEMS,

        "ignoreerrors": False,

        "cachedir": False,
        "restrictfilenames": True,

        "socket_timeout": 25,

        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 3,

        "concurrent_fragment_downloads": 2,

        "max_filesize": MAX_FILE_SIZE,

        "writethumbnail": False,
        "writeinfojson": False,
        "writesubtitles": False,
        "writeautomaticsub": False,

        "overwrites": True,
        "continuedl": False,
    }

    options["ffmpeg_location"] = FFMPEG_PATH

    if payload.media_type == "video":

        # Prefer separate video and audio streams.
        # Fall back to a combined format when available.
        options["format"] = (
            f"bestvideo[height<={payload.quality}]"
            "+bestaudio/"
            f"best[height<={payload.quality}]/best"
        )

        options["merge_output_format"] = "mp4"

    elif payload.media_type == "photo":

        options["format"] = (
            "best[ext=jpg]/"
            "best[ext=webp]/"
            "best[ext=png]/"
            "best"
        )

    elif payload.media_type == "audio":

        options["format"] = "bestaudio/best"

        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(
                    payload.audio_bitrate
                ),
            }
        ]

    return options


# ============================================================
# DOWNLOAD ENGINE — V10.2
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

        check_media_dependencies(payload.media_type)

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

        # Verify every video contains both video and audio.
        if payload.media_type == "video":
            for file_path in files:
                try:
                    valid = verify_video_has_audio(
                        str(file_path)
                    )
                except Exception:
                    logger.exception(
                        "Could not verify video streams: %s",
                        file_path.name,
                    )
                    valid = False

                if not valid:
                    raise RuntimeError(
                        "Downloaded video is missing a valid audio stream. "
                        "The server rejected the silent video."
                    )

        # Verify every audio output is a valid audio-only file.
        if payload.media_type == "audio":
            for file_path in files:
                try:
                    valid = verify_audio_file(
                        str(file_path)
                    )
                except Exception:
                    logger.exception(
                        "Could not verify audio file: %s",
                        file_path.name,
                    )
                    valid = False

                if not valid:
                    raise RuntimeError(
                        "MP3 conversion failed or produced an invalid file."
                    )

        # Single file: return directly.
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

        # Multiple files: package into ZIP.
        total_size = sum(
            file_path.stat().st_size
            for file_path in files
        )

        if total_size > MAX_FILE_SIZE:
            raise RuntimeError(
                "Combined media exceeds the 250 MB limit."
            )

        zip_path = (
            Path(temp_directory) / "RAA_Media.zip"
        )

        with zipfile.ZipFile(
            zip_path,
            mode="w",
            compression=zipfile.ZIP_STORED,
            allowZip64=True,
        ) as archive:

            for index, file_path in enumerate(
                files,
                start=1,
            ):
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

    except Exception:
        logger.exception(
            "Media extraction or verification failed"
        )

        cleanup_directory(temp_directory)

        raise HTTPException(
            status_code=502,
            detail=(
                "Media processing failed. The Instagram source "
                "may be unavailable, restricted, missing audio, "
                "or temporarily rate-limited. Please try another "
                "public post or try again later."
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

    acquired = False
    active_counted = False
    handed_to_response = False
    temp_directory = None

    try:
        try:
            await asyncio.wait_for(
                download_semaphore.acquire(),
                timeout=10,
            )

            acquired = True

        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=429,
                detail=(
                    "Download server is busy. "
                    "Please try again shortly."
                ),
            )

        update_stats("active_downloads")
        active_counted = True

        result = await run_in_threadpool(
            create_download,
            payload,
        )

        (
            file_path,
            temp_directory,
            filename,
            media_type,
        ) = result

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
            }.get(
                extension,
                "application/octet-stream",
            )

        else:
            response_type = (
                mimetypes.guess_type(file_path)[0]
                or "application/octet-stream"
            )

        response = FileResponse(
            path=file_path,
            media_type=response_type,
            filename=filename,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
            background=BackgroundTask(
                finish_download,
                temp_directory,
            ),
        )

        handed_to_response = True

        return response

    except HTTPException:
        update_stats("downloads_failed")
        raise

    except Exception:
        update_stats("downloads_failed")

        logger.exception(
            "Unexpected download API error"
        )

        raise HTTPException(
            status_code=500,
            detail="An unexpected server error occurred.",
        )

    finally:
        if not handed_to_response:
            if temp_directory:
                await run_in_threadpool(
                    cleanup_directory,
                    temp_directory,
                )

            if active_counted:
                update_stats("active_downloads", -1)

            if acquired:
                download_semaphore.release()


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
        "ffprobe_available": ffprobe_available(),

        "supported_media": [
            "video",
            "photo",
            "audio",
            "carousel_zip",
        ],

        "maximum_file_size_mb": (
            MAX_FILE_SIZE // (1024 * 1024)
        ),

        "maximum_concurrent_downloads": (
            MAX_CONCURRENT_DOWNLOADS
        ),

        "share_target_enabled": True,
    }


# ============================================================
# ADMIN AUTHENTICATION
# ============================================================

admin_security = HTTPBasic(auto_error=False)

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")


def require_admin(
    credentials: HTTPBasicCredentials | None = Depends(
        admin_security
    ),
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

@app.get(
    "/admin",
    response_class=HTMLResponse,
)
async def admin_dashboard(
    _: bool = Depends(require_admin),
):

    return HTMLResponse(
        """
        <!DOCTYPE html>
        <html lang="en">
        <head>
        <meta charset="UTF-8">
        <meta name="viewport"
              content="width=device-width,initial-scale=1">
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
          background:#191321;
          border:1px solid #392b48;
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
          white-space:pre-wrap;
          overflow-wrap:anywhere;
          background:#191321;
          padding:15px;border-radius:12px
        }
        </style>
        </head>
        <body>
        <main>
          <h1>R.A.A NEXUS ADMIN</h1>
          <p>Private server dashboard</p>
          <button onclick="loadStats()">
            Refresh statistics
          </button>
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

            if(!a.ok||!b.ok){
              throw new Error('Request failed');
            }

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
    "R.A.A NEXUS backend loaded: %s",
    APP_VERSION,
)

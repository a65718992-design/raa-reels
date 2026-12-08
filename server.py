
"""R.A.A Smart Media Hub — V11.0.0 backend
A1 Express | Instagram media preview and downloader
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yt_dlp

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask


# =========================================================
# CONFIGURATION
# =========================================================

APP_NAME = "R.A.A Smart Media Hub"
APP_VERSION = "11.0.0"

MAX_FILE_SIZE = (
    int(os.getenv("MAX_FILE_SIZE_MB", "250")) * 1024 * 1024
)

MAX_CONCURRENT = max(
    1,
    int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
)

EXTRACTION_TIMEOUT = int(
    os.getenv("EXTRACTION_TIMEOUT_SECONDS", "90")
)

DOWNLOAD_TIMEOUT = int(
    os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "240")
)

BASE_DIR = Path(__file__).resolve().parent

logger = logging.getLogger("raa")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO")
)

ALLOWED_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

POST_PATH = re.compile(
    r"^/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?$"
)

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp"
}

VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".webm"
}

AUDIO_EXTENSIONS = {
    ".mp3", ".m4a", ".aac", ".wav", ".opus", ".ogg"
}

MEDIA_EXTENSIONS = (
    IMAGE_EXTENSIONS |
    VIDEO_EXTENSIONS |
    AUDIO_EXTENSIONS
)

semaphore = asyncio.Semaphore(MAX_CONCURRENT)


# =========================================================
# URL VALIDATION
# =========================================================

def clean_instagram_url(value: str) -> str:
    value = value.strip()
    parsed = urlparse(value)

    hostname = (parsed.hostname or "").lower()

    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Only HTTP or HTTPS Instagram links are supported.")

    if hostname not in ALLOWED_HOSTS:
        raise ValueError("Only Instagram links are supported.")

    if parsed.username or parsed.password:
        raise ValueError("Invalid Instagram URL.")

    if parsed.port not in (None, 80, 443):
        raise ValueError("Invalid Instagram URL.")

    if not POST_PATH.fullmatch(parsed.path):
        raise ValueError(
            "Paste a valid Instagram post, Reel, or TV link."
        )

    return "https://www.instagram.com" + parsed.path


# =========================================================
# REQUEST MODELS
# =========================================================

class LinkRequest(BaseModel):
    url: str = Field(
        min_length=12,
        max_length=2048
    )

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return clean_instagram_url(value)


class DownloadRequest(LinkRequest):
    media_type: Literal[
        "video",
        "photo",
        "audio"
    ] = "video"

    item_index: int | None = Field(
        default=None,
        ge=0,
        le=29
    )

    quality: int = Field(
        default=1080,
        ge=144,
        le=2160
    )

    audio_bitrate: int = Field(
        default=192,
        ge=64,
        le=320
    )


# =========================================================
# YT-DLP LOGGER
# =========================================================

class YTDLPLogger:

    def debug(self, message):
        if message and "[debug]" not in message:
            logger.debug("yt-dlp: %s", message)

    def warning(self, message):
        logger.warning("yt-dlp: %s", message)

    def error(self, message):
        logger.error("yt-dlp: %s", message)


def ydl_base_options() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "ignoreerrors": False,
        "socket_timeout": 25,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 2,
        "nocheckcertificate": False,
        "restrictfilenames": True,
        "logger": YTDLPLogger(),
    }


# =========================================================
# MEDIA EXTRACTION
# =========================================================

def _get_entries(info: dict) -> tuple[list, bool]:
    raw_entries = info.get("entries")

    if raw_entries is None:
        return [info], False

    entries = list(raw_entries)

    return entries, True


def _inspect_media(url: str) -> dict:
    options = ydl_base_options()
    options.update({
        "skip_download": True,
        "extract_flat": False,
    })

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(
            url,
            download=False
        )

    if not info:
        raise RuntimeError(
            "Instagram did not return media information."
        )

    entries, is_playlist = _get_entries(info)

    items = []

    for original_index, entry in enumerate(entries):
        if not entry:
            continue

        formats = entry.get("formats") or []

        has_video = (
            entry.get("vcodec") not in (None, "none")
            or any(
                fmt.get("vcodec") not in (None, "none")
                for fmt in formats
            )
        )

        items.append({
            "index": original_index,
            "type": "video" if has_video else "photo",
            "title": str(
                entry.get("title")
                or entry.get("id")
                or f"Item {original_index + 1}"
            )[:120],
            "thumbnail": entry.get("thumbnail"),
            "duration": entry.get("duration"),
        })

    return {
        "info": info,
        "entries": entries,
        "is_playlist": is_playlist,
        "items": items,
    }


def extract_preview(url: str) -> dict:
    result = _inspect_media(url)
    info = result["info"]
    items = result["items"]

    return {
        "ok": True,
        "title": str(
            info.get("title") or "Instagram media"
        )[:160],
        "uploader": str(
            info.get("uploader")
            or info.get("channel")
            or ""
        )[:80],
        "thumbnail": info.get("thumbnail"),
        "item_count": len(items),
        "items": items,
        "available_types": sorted({
            item["type"] for item in items
        }),
    }


# =========================================================
# CAROUSEL ITEM SELECTION
# =========================================================

def _select_item(
    entries: list,
    is_playlist: bool,
    requested_index: int | None
) -> int | None:

    valid_indexes = [
        index
        for index, entry in enumerate(entries)
        if entry
    ]

    if not valid_indexes:
        raise RuntimeError(
            "No downloadable media items were found."
        )

    if requested_index is not None:
        if requested_index not in valid_indexes:
            raise RuntimeError(
                "Selected carousel item does not exist."
            )

        return requested_index

    if len(valid_indexes) > 1:
        raise RuntimeError(
            "This post contains multiple items. "
            "Preview the post and select an individual item."
        )

    return valid_indexes[0] if is_playlist else None


# =========================================================
# FILE MANAGEMENT
# =========================================================

def _find_output(directory: Path) -> list[Path]:
    results = []

    for path in directory.rglob("*"):
        if not path.is_file():
            continue

        if path.suffix.lower() in MEDIA_EXTENSIONS:
            results.append(path)

    return sorted(results)


def _remove_directory(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


async def _cleanup_and_release(path: str) -> None:
    try:
        await asyncio.to_thread(
            _remove_directory,
            path
        )
    finally:
        semaphore.release()


# =========================================================
# MEDIA VALIDATION
# =========================================================

def _verify_media(path: Path, media_type: str) -> None:

    extension = path.suffix.lower()

    if media_type == "photo":
        if extension not in IMAGE_EXTENSIONS:
            raise RuntimeError(
                "Selected item is not an image."
            )
        return

    if media_type == "audio":
        if extension != ".mp3":
            raise RuntimeError(
                "MP3 conversion did not produce an MP3 file."
            )

    if media_type == "video":
        if extension not in VIDEO_EXTENSIONS:
            raise RuntimeError(
                "Video download did not produce a supported video file."
            )

    ffprobe = shutil.which("ffprobe")

    if not ffprobe:
        return

    result = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-show_entries", "stream=codec_type",
            "-of", "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Downloaded media could not be verified."
        )

    try:
        data = json.loads(result.stdout)
        stream_types = {
            stream.get("codec_type")
            for stream in data.get("streams", [])
        }
    except (ValueError, TypeError):
        raise RuntimeError(
            "Media verification failed."
        )

    if media_type == "video" and "video" not in stream_types:
        raise RuntimeError(
            "Downloaded file does not contain a video stream."
        )

    if media_type == "audio" and "audio" not in stream_types:
        raise RuntimeError(
            "Downloaded file does not contain an audio stream."
        )


# =========================================================
# DOWNLOAD ENGINE
# =========================================================

def _download_sync(
    req: DownloadRequest,
    workdir: Path
) -> Path:

    # Inspect first so carousel posts are never downloaded
    # as an unwanted ZIP archive.

    inspection = _inspect_media(req.url)

    selected_index = _select_item(
        inspection["entries"],
        inspection["is_playlist"],
        req.item_index,
    )

    ffmpeg = shutil.which("ffmpeg")

    if req.media_type == "audio" and not ffmpeg:
        raise RuntimeError(
            "FFmpeg is not installed. Audio conversion is unavailable."
        )

    if req.media_type == "video":

        if ffmpeg:
            fmt = (
                f"bestvideo[height<={req.quality}]"
                "+bestaudio/"
                f"best[height<={req.quality}]/best"
            )
        else:
            fmt = (
                f"best[height<={req.quality}]/best"
            )

        options = {
            "format": fmt,
            "merge_output_format": "mp4",
        }

    elif req.media_type == "photo":

        options = {
            "format": "best",
        }

    else:

        options = {
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(
                    req.audio_bitrate
                ),
            }],
        }

    options.update(ydl_base_options())

    options.update({
        "outtmpl": str(
            workdir / "%(title).80B-%(id)s.%(ext)s"
        ),
        "noplaylist": False,
        "max_filesize": MAX_FILE_SIZE,
        "overwrites": True,
    })

    # Preserve the original playlist index. yt-dlp uses
    # one-based playlist indexes.

    if (
        inspection["is_playlist"]
        and selected_index is not None
    ):
        options["playlist_items"] = str(
            selected_index + 1
        )

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(
            req.url,
            download=True
        )

    if not info:
        raise RuntimeError(
            "Instagram did not provide downloadable media."
        )

    files = _find_output(workdir)

    if not files:
        raise RuntimeError(
            "Download finished without producing a media file."
        )

    oversized = [
        path for path in files
        if path.stat().st_size > MAX_FILE_SIZE
    ]

    if oversized:
        raise RuntimeError(
            "Media exceeds the configured file size limit."
        )

    # Never package carousel items into ZIP.
    # A selected item must produce exactly one file.

    if len(files) != 1:
        raise RuntimeError(
            "More than one media file was returned. "
            "Please select one carousel item and retry."
        )

    output = files[0]

    _verify_media(
        output,
        req.media_type
    )

    return output


# =========================================================
# LIFESPAN
# =========================================================

@asynccontextmanager
async def lifespan(app: FastAPI):

    logger.info(
        "%s v%s starting | ffmpeg=%s | ffprobe=%s",
        APP_NAME,
        APP_VERSION,
        bool(shutil.which("ffmpeg")),
        bool(shutil.which("ffprobe")),
    )

    yield

    logger.info("%s stopped", APP_NAME)


# =========================================================
# FASTAPI APPLICATION
# =========================================================

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        item.strip()
        for item in os.getenv(
            "CORS_ORIGINS",
            "https://raa-reels.onrender.com"
        ).split(",")
        if item.strip()
    ],
    allow_credentials=False,
    allow_methods=[
        "GET",
        "POST",
        "OPTIONS"
    ],
    allow_headers=[
        "Content-Type"
    ],
)


# =========================================================
# REQUEST LOGGING & SECURITY HEADERS
# =========================================================

@app.middleware("http")
async def request_logging(
    request: Request,
    call_next
):

    request_id = uuid.uuid4().hex[:10]

    try:
        response = await call_next(request)

        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = (
            "strict-origin-when-cross-origin"
        )

        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"

        logger.info(
            "%s %s %s %s",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
        )

        return response

    except Exception:
        logger.exception(
            "%s request failed: %s %s",
            request_id,
            request.method,
            request.url.path,
        )
        raise


# =========================================================
# FRONTEND & STATIC ROUTES
# =========================================================

@app.get("/")
@app.get("/index.html")
async def home():

    path = BASE_DIR / "index.html"

    if not path.is_file():
        raise HTTPException(
            404,
            "App frontend not found."
        )

    return FileResponse(
        path,
        media_type="text/html"
    )


@app.get("/manifest.json")
async def manifest():

    path = BASE_DIR / "manifest.json"

    if not path.is_file():
        raise HTTPException(
            404,
            "Manifest not found."
        )

    return FileResponse(
        path,
        media_type="application/manifest+json"
    )


@app.get("/sw.js")
async def service_worker():

    path = BASE_DIR / "sw.js"

    if not path.is_file():
        raise HTTPException(
            404,
            "Service worker not found."
        )

    return FileResponse(
        path,
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache",
        },
    )


@app.get("/logo.png")
@app.get("/logo-192.png")
@app.get("/logo-512.png")
@app.get("/logo-maskable-512.png")
async def logo(request: Request):

    path = BASE_DIR / request.url.path.lstrip("/")

    if not path.is_file():
        raise HTTPException(
            404,
            "Logo not found."
        )

    return FileResponse(
        path,
        media_type="image/png"
    )


@app.get("/share")
async def share():
    return await home()


# =========================================================
# HEALTH & STATUS
# =========================================================

@app.get("/health")
async def health():

    return {
        "status": "ok",
        "application": APP_NAME,
        "version": APP_VERSION,
    }


@app.get("/api/status")
async def status():

    return {
        "application": APP_NAME,
        "version": APP_VERSION,
        "status": "online",
        "ffmpeg_available": bool(
            shutil.which("ffmpeg")
        ),
        "ffprobe_available": bool(
            shutil.which("ffprobe")
        ),
        "supported_media": [
            "video",
            "photo",
            "audio",
            "carousel_individual_items",
        ],
        "maximum_file_size_mb": (
            MAX_FILE_SIZE // (1024 * 1024)
        ),
        "maximum_concurrent_downloads": MAX_CONCURRENT,
        "preview_enabled": True,
    }


# =========================================================
# PREVIEW API
# =========================================================

@app.post("/api/preview")
async def preview(req: LinkRequest):

    await semaphore.acquire()

    task = asyncio.create_task(
        asyncio.to_thread(
            extract_preview,
            req.url
        )
    )

    deferred_release = False

    try:

        try:
            result = await asyncio.wait_for(
                asyncio.shield(task),
                timeout=EXTRACTION_TIMEOUT,
            )

            return result

        except asyncio.TimeoutError:

            deferred_release = True

            task.add_done_callback(
                lambda _: semaphore.release()
            )

            raise HTTPException(
                504,
                "Instagram preview timed out. Try again later."
            )

        except Exception as exc:

            logger.exception(
                "Preview extraction failed"
            )

            raise HTTPException(
                502,
                "Could not read this Instagram link. "
                "It may be private, unavailable, or temporarily rate-limited."
            ) from exc

    finally:

        if not deferred_release:
            semaphore.release()


# =========================================================
# DOWNLOAD API
# =========================================================

@app.post("/api/download")
async def download(req: DownloadRequest):

    if (
        req.media_type == "audio"
        and not shutil.which("ffmpeg")
    ):
        raise HTTPException(
            503,
            "Audio conversion is unavailable because FFmpeg is missing."
        )

    await semaphore.acquire()

    workdir = Path(
        tempfile.mkdtemp(prefix="raa-v11-")
    )

    task = asyncio.create_task(
        asyncio.to_thread(
            _download_sync,
            req,
            workdir,
        )
    )

    deferred_cleanup = False
    response_handed_off = False

    try:

        try:

            output = await asyncio.wait_for(
                asyncio.shield(task),
                timeout=DOWNLOAD_TIMEOUT,
            )

        except asyncio.TimeoutError:

            # The worker thread cannot be force-cancelled.
            # Keep its directory and semaphore slot until
            # the worker actually finishes.

            deferred_cleanup = True

            def finish_timed_out_job(_):
                asyncio.create_task(
                    _cleanup_and_release(
                        str(workdir)
                    )
                )

            task.add_done_callback(
                finish_timed_out_job
            )

            raise HTTPException(
                504,
                "Download timed out. Please try again."
            )

        except Exception as exc:

            logger.exception(
                "Download failed"
            )

            message = str(exc).lower()

            if (
                "max-filesize" in message
                or "file size" in message
                or "exceeds" in message
            ):
                raise HTTPException(
                    413,
                    "The selected media exceeds the configured file size limit."
                ) from exc

            if (
                "multiple items" in message
                or "select one carousel" in message
                or "selected carousel item" in message
            ):
                raise HTTPException(
                    400,
                    str(exc)
                ) from exc

            raise HTTPException(
                502,
                "Instagram could not provide this media. "
                "Check the link or try again later."
            ) from exc

        media_type = None

        if output.suffix.lower() == ".mp3":
            media_type = "audio/mpeg"

        elif output.suffix.lower() in IMAGE_EXTENSIONS:
            media_type = "image/" + (
                "jpeg"
                if output.suffix.lower() in {".jpg", ".jpeg"}
                else output.suffix.lower().lstrip(".")
            )

        elif output.suffix.lower() == ".mp4":
            media_type = "video/mp4"

        response = FileResponse(
            output,
            filename=output.name,
            media_type=media_type,
            background=BackgroundTask(
                _cleanup_and_release,
                str(workdir),
            ),
        )

        response_handed_off = True

        return response

    finally:

        if (
            not deferred_cleanup
            and not response_handed_off
        ):
            await _cleanup_and_release(
                str(workdir)
            )


# =========================================================
# ERROR HANDLER
# =========================================================

@app.exception_handler(HTTPException)
async def http_error_handler(
    request: Request,
    exc: HTTPException
):

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail
        },
        headers=exc.headers,
    )

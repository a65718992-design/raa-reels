"""R.A.A Smart Media Hub — V11.0.0 backend (A1 Express)."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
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

APP_NAME = "R.A.A Smart Media Hub"
APP_VERSION = "11.0.0"
MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE_MB", "250")) * 1024 * 1024
MAX_CONCURRENT = max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2")))
EXTRACTION_TIMEOUT = int(os.getenv("EXTRACTION_TIMEOUT_SECONDS", "90"))
DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "240"))
BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger("raa")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

ALLOWED_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
POST_PATH = re.compile(r"^/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?$")
semaphore = asyncio.Semaphore(MAX_CONCURRENT)


def clean_instagram_url(value: str) -> str:
    value = value.strip()
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise ValueError("Only public Instagram post, Reel, or TV links are supported.")
    if not POST_PATH.match(parsed.path):
        raise ValueError("Paste a valid Instagram post, Reel, or TV link.")
    return f"https://www.instagram.com{parsed.path}"


class LinkRequest(BaseModel):
    url: str = Field(min_length=12, max_length=2048)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return clean_instagram_url(value)


class DownloadRequest(LinkRequest):
    media_type: Literal["video", "photo", "audio"] = "video"
    item_index: int | None = Field(default=None, ge=0, le=29)
    quality: int = Field(default=1080, ge=144, le=2160)
    audio_bitrate: int = Field(default=192, ge=64, le=320)


def ydl_base_options() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "ignoreerrors": False,
        "socket_timeout": 25,
        "retries": 2,
        "fragment_retries": 2,
        "nocheckcertificate": False,
        "restrictfilenames": True,
        "extractor_retries": 2,
        "logger": YTDLPLogger(),
    }


class YTDLPLogger:
    def debug(self, message):
        if message and "[debug]" not in message:
            logger.debug("yt-dlp: %s", message)

    def warning(self, message):
        logger.warning("yt-dlp: %s", message)

    def error(self, message):
        logger.error("yt-dlp: %s", message)


def extract_preview(url: str) -> dict:
    opts = ydl_base_options()
    opts.update({"skip_download": True, "extract_flat": False})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("Instagram did not return media information.")
    raw_entries = info.get("entries")
    entries = list(raw_entries) if raw_entries else [info]
    items = []
    for index, entry in enumerate(entries[:30]):
        if not entry:
            continue
        formats = entry.get("formats") or []
        has_video = bool(entry.get("vcodec") not in (None, "none")) or any(
            f.get("vcodec") not in (None, "none") for f in formats
        )
        has_audio = bool(entry.get("acodec") not in (None, "none")) or any(
            f.get("acodec") not in (None, "none") for f in formats
        )
        items.append({
            "index": index,
            "type": "video" if has_video else "photo",
            "title": str(entry.get("title") or entry.get("id") or f"Item {index + 1}")[:120],
            "thumbnail": entry.get("thumbnail"),
            "duration": entry.get("duration"),
        })
    return {
        "ok": True,
        "title": str(info.get("title") or "Instagram media")[:160],
        "uploader": str(info.get("uploader") or info.get("channel") or "")[:80],
        "thumbnail": info.get("thumbnail"),
        "item_count": len(items),
        "items": items,
        "available_types": sorted({item["type"] for item in items}),
    }


def _find_output(directory: Path) -> list[Path]:
    excluded = {".part", ".ytdl", ".temp"}
    return sorted(
        p for p in directory.rglob("*")
        if p.is_file() and p.suffix.lower() not in excluded
        and not p.name.endswith((".part", ".ytdl"))
    )


def _download_sync(req: DownloadRequest, workdir: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if req.media_type == "audio" and not ffmpeg:
        raise RuntimeError("FFmpeg is not installed on the server; audio conversion is unavailable.")

    if req.media_type == "video":
        fmt = f"bestvideo[height<={req.quality}]+bestaudio/best[height<={req.quality}]/best"
        opts = {"format": fmt, "merge_output_format": "mp4"}
    elif req.media_type == "photo":
        opts = {"format": "best", "skip_download": False}
    else:
        opts = {
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(req.audio_bitrate),
            }],
        }

    opts.update(ydl_base_options())
    opts.update({
        "outtmpl": str(workdir / "%(title).80B-%(id)s.%(ext)s"),
        "noplaylist": False,
        "max_filesize": MAX_FILE_SIZE,
        "overwrites": True,
    })
    if req.item_index is not None:
        # yt-dlp playlist indexes are one-based.
        opts["playlist_items"] = str(req.item_index + 1)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(req.url, download=True)
        if not info:
            raise RuntimeError("No downloadable media was returned by Instagram.")

    files = _find_output(workdir)
    if not files:
        raise RuntimeError("Download finished without producing a media file.")

    # A selected carousel item must result in one file. For a single request,
    # return a ZIP only when yt-dlp genuinely returns multiple media files.
    oversized = [p for p in files if p.stat().st_size > MAX_FILE_SIZE]
    if oversized:
        raise RuntimeError(f"Media exceeds the {MAX_FILE_SIZE // (1024 * 1024)} MB limit.")

    if len(files) == 1:
        return files[0]

    import zipfile
    archive = workdir / "raa-instagram-carousel.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, path.name)
    if archive.stat().st_size > MAX_FILE_SIZE:
        raise RuntimeError("Combined download exceeds the 250 MB limit.")
    return archive


def _remove_directory(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("%s v%s starting; ffmpeg=%s ffprobe=%s", APP_NAME, APP_VERSION,
                bool(shutil.which("ffmpeg")), bool(shutil.which("ffprobe")))
    yield
    logger.info("%s stopped", APP_NAME)


app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in os.getenv("CORS_ORIGINS", "https://raa-reels.onrender.com").split(",") if x.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def request_logging(request: Request, call_next):
    request_id = uuid.uuid4().hex[:10]
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        logger.info("%s %s %s %s", request_id, request.method, request.url.path, response.status_code)
        return response
    except Exception:
        logger.exception("%s request failed: %s %s", request_id, request.method, request.url.path)
        raise


@app.get("/")
@app.get("/index.html")
async def home():
    path = BASE_DIR / "index.html"
    if not path.is_file():
        raise HTTPException(404, "App frontend not found.")
    return FileResponse(path, media_type="text/html")


@app.get("/manifest.json")
async def manifest():
    path = BASE_DIR / "manifest.json"
    if not path.is_file():
        raise HTTPException(404, "Manifest not found.")
    return FileResponse(path, media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():
    path = BASE_DIR / "sw.js"
    if not path.is_file():
        raise HTTPException(404, "Service worker not found.")
    return FileResponse(path, media_type="application/javascript", headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/logo.png")
@app.get("/logo-192.png")
@app.get("/logo-512.png")
@app.get("/logo-maskable-512.png")
async def logo(request: Request):
    path = BASE_DIR / request.url.path.lstrip("/")
    if not path.is_file():
        raise HTTPException(404, "Logo not found.")
    return FileResponse(path, media_type="image/png")


@app.get("/share")
async def share():
    return await home()


@app.get("/health")
async def health():
    return {"status": "ok", "application": APP_NAME, "version": APP_VERSION}


@app.get("/api/status")
async def status():
    return {
        "application": APP_NAME,
        "version": APP_VERSION,
        "status": "online",
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "ffprobe_available": bool(shutil.which("ffprobe")),
        "supported_media": ["video", "photo", "audio", "carousel_individual_items"],
        "maximum_file_size_mb": MAX_FILE_SIZE // (1024 * 1024),
        "maximum_concurrent_downloads": MAX_CONCURRENT,
        "preview_enabled": True,
    }


@app.post("/api/preview")
async def preview(req: LinkRequest):
    try:
        return await asyncio.wait_for(asyncio.to_thread(extract_preview, req.url), timeout=EXTRACTION_TIMEOUT)
    except asyncio.TimeoutError:
        raise HTTPException(504, "Instagram preview timed out. Try again later.")
    except Exception as exc:
        logger.exception("Preview extraction failed")
        raise HTTPException(502, "Could not read this Instagram link. It may be private, unavailable, or temporarily rate-limited.") from exc


@app.post("/api/download")
async def download(req: DownloadRequest):
    if req.media_type == "audio" and not shutil.which("ffmpeg"):
        raise HTTPException(503, "Audio conversion is temporarily unavailable because FFmpeg is missing.")
    await semaphore.acquire()
    workdir = Path(tempfile.mkdtemp(prefix="raa-v11-"))
    try:
        try:
            output = await asyncio.wait_for(
                asyncio.to_thread(_download_sync, req, workdir),
                timeout=DOWNLOAD_TIMEOUT,
            )
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, "Download timed out. Please try again.") from exc
        except Exception as exc:
            logger.exception("Download failed")
            message = str(exc)
            if "max-filesize" in message.lower() or "file size" in message.lower():
                raise HTTPException(413, "The selected media exceeds the 250 MB limit.") from exc
            raise HTTPException(502, "Instagram could not provide this media. Check the link or try again later.") from exc

        media_type = "application/zip" if output.suffix.lower() == ".zip" else None
        return FileResponse(
            output,
            filename=output.name,
            media_type=media_type,
            background=BackgroundTask(_remove_directory, str(workdir)),
        )
    except Exception:
        _remove_directory(str(workdir))
        raise
    finally:
        semaphore.release()


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)

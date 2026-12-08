
"""R.A.A Smart Media Hub — V20 Process-Isolated Hybrid Backend
A1 Express | Existing API contract preserved
"""

from __future__ import annotations

import asyncio
import json
import logging
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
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

from engine_orchestrator import orchestrator


APP_NAME = "R.A.A Smart Media Hub"
APP_VERSION = "11.1.0-hybrid"

MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE_MB", "250")) * 1024 * 1024
MAX_CONCURRENT = max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2")))
EXTRACTION_TIMEOUT = max(10, int(os.getenv("EXTRACTION_TIMEOUT_SECONDS", "90")))
DOWNLOAD_TIMEOUT = max(30, int(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "240")))

BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger("raa")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

ALLOWED_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

POST_PATH = re.compile(r"^/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?$")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".mkv", ".webm"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".wav", ".opus", ".ogg"}

MEDIA_EXTENSIONS = (
    IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
)

semaphore = asyncio.Semaphore(MAX_CONCURRENT)


# ---------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------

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

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid Instagram URL.") from exc

    if port not in (None, 80, 443):
        raise ValueError("Invalid Instagram URL.")

    if not POST_PATH.fullmatch(parsed.path):
        raise ValueError("Paste a valid Instagram post, Reel, or TV link.")

    return "https://www.instagram.com" + parsed.path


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


# ---------------------------------------------------------------------
# yt-dlp configuration
# ---------------------------------------------------------------------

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


# ---------------------------------------------------------------------
# Media inspection and preview
# ---------------------------------------------------------------------

def _get_entries(info: dict) -> tuple[list, bool]:
    raw_entries = info.get("entries")

    if raw_entries is None:
        return [info], False

    return list(raw_entries), True


def _inspect_media(url: str) -> dict:
    info = orchestrator.inspect_sync(url, ydl_base_options())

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
        "title": str(info.get("title") or "Instagram media")[:160],
        "uploader": str(
            info.get("uploader") or info.get("channel") or ""
        )[:80],
        "thumbnail": info.get("thumbnail"),
        "item_count": len(items),
        "items": items,
        "available_types": sorted({
            item["type"] for item in items
        }),
    }


# ---------------------------------------------------------------------
# Media selection and validation
# ---------------------------------------------------------------------

def _select_item(
    entries: list,
    is_playlist: bool,
    requested_index: int | None,
) -> int | None:

    valid_indexes = [
        index
        for index, entry in enumerate(entries)
        if entry
    ]

    if not valid_indexes:
        raise RuntimeError("No downloadable media items were found.")

    if requested_index is not None:
        if requested_index not in valid_indexes:
            raise RuntimeError("Selected carousel item does not exist.")

        return requested_index

    if len(valid_indexes) > 1:
        raise RuntimeError(
            "This post contains multiple items. "
            "Preview the post and select an individual item."
        )

    return valid_indexes[0] if is_playlist else None


def _find_output(directory: Path) -> list[Path]:
    return sorted(
        path
        for path in directory.rglob("*")
        if path.is_file()
        and path.suffix.lower() in MEDIA_EXTENSIONS
    )


def _verify_media(path: Path, media_type: str) -> None:
    extension = path.suffix.lower()

    if not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeError("Downloaded media file is empty or missing.")

    if media_type == "photo":
        if extension not in IMAGE_EXTENSIONS:
            raise RuntimeError("Selected item is not an image.")
        return

    if media_type == "audio" and extension != ".mp3":
        raise RuntimeError("MP3 conversion did not produce an MP3 file.")

    if media_type == "video" and extension not in VIDEO_EXTENSIONS:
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
        raise RuntimeError("Downloaded media could not be verified.")

    try:
        stream_types = {
            stream.get("codec_type")
            for stream in json.loads(result.stdout).get("streams", [])
        }
    except (ValueError, TypeError):
        raise RuntimeError("Media verification failed.")

    if media_type == "video" and "video" not in stream_types:
        raise RuntimeError(
            "Downloaded file does not contain a video stream."
        )

    if media_type == "audio" and "audio" not in stream_types:
        raise RuntimeError(
            "Downloaded file does not contain an audio stream."
        )


# ---------------------------------------------------------------------
# Download operation
# ---------------------------------------------------------------------

def _download_sync(req: DownloadRequest, workdir: Path) -> Path:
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
                f"+bestaudio/best[height<={req.quality}]/best"
            )
        else:
            fmt = f"best[height<={req.quality}]/best"

        options = {
            "format": fmt,
            "merge_output_format": "mp4",
        }

    elif req.media_type == "photo":
        options = {"format": "best"}

    else:
        options = {
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(req.audio_bitrate),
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

    if inspection["is_playlist"] and selected_index is not None:
        options["playlist_items"] = str(selected_index + 1)

    # gallery-dl fallback is restricted to a single-photo request.
    allow_photo_fallback = (
        req.media_type == "photo"
        and not inspection["is_playlist"]
        and selected_index is None
        and len([
            entry
            for entry in inspection["entries"]
            if entry
        ]) == 1
    )

    orchestrator.download_sync(
        req.url,
        workdir,
        options,
        req.media_type,
        allow_photo_fallback=allow_photo_fallback,
    )

    files = _find_output(workdir)

    if not files:
        raise RuntimeError(
            "Download finished without producing a media file."
        )

    if any(
        path.stat().st_size > MAX_FILE_SIZE
        for path in files
    ):
        raise RuntimeError(
            "Media exceeds the configured file size limit."
        )

    if len(files) != 1:
        raise RuntimeError(
            "More than one media file was returned. "
            "Please select one carousel item and retry."
        )

    output = files[0]
    _verify_media(output, req.media_type)

    return output


# ---------------------------------------------------------------------
# Process-isolated workers
# ---------------------------------------------------------------------

def _isolated_worker(
    mode: str,
    payload: dict,
    workdir: str | None,
    sender,
) -> None:
    """
    Runs extraction in a separate process group.

    On Render/Linux, the parent can terminate the complete process
    group, including child processes started by FFmpeg or gallery-dl.
    """

    try:
        # A dedicated process group is required for safe group cleanup.
        os.setsid()

        if mode == "preview":
            result = extract_preview(payload["url"])

        elif mode == "download":
            request = DownloadRequest.model_validate(payload)

            if not workdir:
                raise RuntimeError("Download work directory is missing.")

            result = str(
                _download_sync(request, Path(workdir))
            )

        else:
            raise RuntimeError("Unknown worker operation.")

        sender.send({
            "ok": True,
            "result": result,
            "engine_status": orchestrator.status(),
        })

    except BaseException as exc:
        try:
            sender.send({
                "ok": False,
                "error": str(exc)[:1500],
                "engine_status": orchestrator.status(),
            })
        except Exception:
            pass

    finally:
        try:
            sender.close()
        except Exception:
            pass


def _terminate_process_group(process) -> None:
    """
    Stop the worker and its subprocesses.

    SIGTERM is attempted first. SIGKILL is used if the process
    group does not exit within the grace period.
    """

    if process.pid is None:
        return

    if process.is_alive():
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                process.terminate()
            except Exception:
                pass

        process.join(timeout=3)

    if process.is_alive():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                process.kill()
            except Exception:
                pass

        process.join(timeout=3)


def _merge_engine_status(snapshot: dict | None) -> None:
    """
    Copy worker engine-health counters into the parent process.

    This keeps /api/status useful even though extraction runs
    in separate processes.
    """

    if not isinstance(snapshot, dict):
        return

    lock = getattr(orchestrator, "_lock", None)
    health = getattr(orchestrator, "health", {})

    if lock is None:
        return

    try:
        with lock:
            for name, values in snapshot.items():
                state = health.get(name)

                if state is None or not isinstance(values, dict):
                    continue

                state.successes = int(values.get("successes", 0))
                state.failures = int(values.get("failures", 0))
                state.consecutive_failures = int(
                    values.get("consecutive_failures", 0)
                )
                state.last_error = values.get("last_error")

                if values.get("available", True):
                    state.cooldown_until = 0.0
                else:
                    state.cooldown_until = (
                        time.monotonic()
                        + max(
                            1,
                            int(getattr(orchestrator, "cooldown_seconds", 60)),
                        )
                    )

    except Exception:
        logger.exception("Could not synchronize engine health status")


async def _run_isolated(
    mode: str,
    payload: dict,
    timeout: int,
    workdir: Path | None = None,
):
    """
    Run an extraction worker with a hard process timeout.

    Unlike asyncio.to_thread(), terminating this worker stops
    the extraction process instead of leaving it running.
    """

    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)

    process = context.Process(
        target=_isolated_worker,
        args=(
            mode,
            payload,
            str(workdir) if workdir else None,
            sender,
        ),
        name=f"raa-{mode}-worker",
        daemon=False,
    )

    started = False

    try:
        process.start()
        started = True
        sender.close()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        while True:
            if receiver.poll():
                message = receiver.recv()

                await asyncio.to_thread(process.join, 5)

                if process.is_alive():
                    await asyncio.to_thread(
                        _terminate_process_group,
                        process,
                    )

                _merge_engine_status(
                    message.get("engine_status")
                )

                if not message.get("ok"):
                    raise RuntimeError(
                        message.get("error")
                        or "Extraction worker failed."
                    )

                return message.get("result")

            if not process.is_alive():
                # Give the pipe a final chance to deliver its result.
                if receiver.poll(0.2):
                    continue

                raise RuntimeError(
                    "Extraction worker stopped unexpectedly."
                )

            if loop.time() >= deadline:
                await asyncio.to_thread(
                    _terminate_process_group,
                    process,
                )

                raise asyncio.TimeoutError

            await asyncio.sleep(0.1)

    finally:
        try:
            sender.close()
        except Exception:
            pass

        try:
            receiver.close()
        except Exception:
            pass

        if started:
            if process.is_alive():
                await asyncio.to_thread(
                    _terminate_process_group,
                    process,
                )

            try:
                process.close()
            except Exception:
                pass


# ---------------------------------------------------------------------
# Temporary-file cleanup
# ---------------------------------------------------------------------

def _remove_directory(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


async def _cleanup_and_release(path: str) -> None:
    try:
        await asyncio.to_thread(_remove_directory, path)
    finally:
        semaphore.release()


# ---------------------------------------------------------------------
# Application lifecycle
# ---------------------------------------------------------------------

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
            "https://raa-reels.onrender.com",
        ).split(",")
        if item.strip()
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)


# ---------------------------------------------------------------------
# Request logging and security headers
# ---------------------------------------------------------------------

@app.middleware("http")
async def request_logging(request: Request, call_next):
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


# ---------------------------------------------------------------------
# Frontend and PWA routes
# ---------------------------------------------------------------------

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

    return FileResponse(
        path,
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
async def service_worker():
    path = BASE_DIR / "sw.js"

    if not path.is_file():
        raise HTTPException(404, "Service worker not found.")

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
        raise HTTPException(404, "Logo not found.")

    return FileResponse(path, media_type="image/png")


@app.get("/share")
async def share():
    return await home()


# ---------------------------------------------------------------------
# Health and status
# ---------------------------------------------------------------------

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
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "ffprobe_available": bool(shutil.which("ffprobe")),
        "supported_media": [
            "video",
            "photo",
            "audio",
            "carousel_individual_items",
        ],
        "maximum_file_size_mb": MAX_FILE_SIZE // (1024 * 1024),
        "maximum_concurrent_downloads": MAX_CONCURRENT,
        "preview_enabled": True,
        "process_isolation": True,
        "extraction_engines": orchestrator.status(),
    }


# ---------------------------------------------------------------------
# Preview API
# ---------------------------------------------------------------------

@app.post("/api/preview")
async def preview(req: LinkRequest):
    await semaphore.acquire()

    try:
        try:
            return await _run_isolated(
                mode="preview",
                payload={"url": req.url},
                timeout=EXTRACTION_TIMEOUT,
            )

        except asyncio.TimeoutError as exc:
            raise HTTPException(
                504,
                "Instagram preview timed out. Try again later.",
            ) from exc

        except HTTPException:
            raise

        except Exception as exc:
            logger.exception("Preview extraction failed")

            raise HTTPException(
                502,
                "Could not read this Instagram link. "
                "It may be private, unavailable, or temporarily rate-limited.",
            ) from exc

    finally:
        semaphore.release()


# ---------------------------------------------------------------------
# Download API
# ---------------------------------------------------------------------

@app.post("/api/download")
async def download(req: DownloadRequest):
    if req.media_type == "audio" and not shutil.which("ffmpeg"):
        raise HTTPException(
            503,
            "Audio conversion is unavailable because FFmpeg is missing.",
        )

    await semaphore.acquire()

    workdir = Path(tempfile.mkdtemp(prefix="raa-v20-"))
    response_handed_off = False

    try:
        try:
            output_value = await _run_isolated(
                mode="download",
                payload=req.model_dump(),
                timeout=DOWNLOAD_TIMEOUT,
                workdir=workdir,
            )

            output = Path(output_value)

            # Ensure the returned path belongs to this request directory.
            if output.resolve().parent != workdir.resolve():
                raise RuntimeError(
                    "Worker returned an invalid output path."
                )

            if not output.is_file():
                raise RuntimeError(
                    "Downloaded media file is missing."
                )

        except asyncio.TimeoutError as exc:
            raise HTTPException(
                504,
                "Download timed out. Please try again.",
            ) from exc

        except HTTPException:
            raise

        except Exception as exc:
            logger.exception("Download failed")

            message = str(exc).lower()

            if any(
                term in message
                for term in (
                    "max-filesize",
                    "file size",
                    "exceeds",
                )
            ):
                raise HTTPException(
                    413,
                    "The selected media exceeds the configured file size limit.",
                ) from exc

            if any(
                term in message
                for term in (
                    "multiple items",
                    "select one carousel",
                    "selected carousel item",
                )
            ):
                raise HTTPException(400, str(exc)) from exc

            raise HTTPException(
                502,
                "Instagram could not provide this media. "
                "Check the link or try again later.",
            ) from exc

        extension = output.suffix.lower()

        if extension == ".mp3":
            response_media_type = "audio/mpeg"

        elif extension in IMAGE_EXTENSIONS:
            response_media_type = (
                "image/jpeg"
                if extension in {".jpg", ".jpeg"}
                else f"image/{extension.lstrip('.')}"
            )

        elif extension == ".mp4":
            response_media_type = "video/mp4"

        else:
            response_media_type = "application/octet-stream"

        response = FileResponse(
            output,
            filename=output.name,
            media_type=response_media_type,
            background=BackgroundTask(
                _cleanup_and_release,
                str(workdir),
            ),
        )

        response_handed_off = True
        return response

    finally:
        if not response_handed_off:
            await _cleanup_and_release(str(workdir))


# ---------------------------------------------------------------------
# HTTP error response compatibility
# ---------------------------------------------------------------------

@app.exception_handler(HTTPException)
async def http_error_handler(
    request: Request,
    exc: HTTPException,
):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )

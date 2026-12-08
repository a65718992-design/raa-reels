
"""R.A.A ETERYNX — Adaptive Hybrid Media Extraction Orchestrator
A1 Express | V20 Backend Engine
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yt_dlp


logger = logging.getLogger("raa.engine")


@dataclass
class EngineHealth:
    name: str
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_error: str | None = None

    @property
    def available(self) -> bool:
        return time.monotonic() >= self.cooldown_until


@dataclass
class EngineResult:
    engine: str
    files: list[Path] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)


class ExtractionError(Exception):
    """Raised when all compatible extraction engines fail."""


class YtDlpEngine:
    name = "yt-dlp"

    @staticmethod
    def extract_info(url: str) -> dict[str, Any]:
        options = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": False,
            "ignoreerrors": False,
            "socket_timeout": 25,
            "retries": 2,
            "fragment_retries": 2,
            "extractor_retries": 2,
            "skip_download": True,
            "nocheckcertificate": False,
        }

        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)

        if not isinstance(info, dict):
            raise ExtractionError("Extractor returned invalid metadata")

        return info

    @staticmethod
    def download(
        url: str,
        output_dir: Path,
        media_type: str,
        quality: int,
    ) -> list[Path]:

        output_dir.mkdir(parents=True, exist_ok=True)

        if media_type == "audio":
            format_selector = "bestaudio/best"
        elif media_type == "photo":
            format_selector = "best"
        else:
            format_selector = (
                f"best[height<={quality}]/best"
            )

        options = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "ignoreerrors": False,
            "socket_timeout": 25,
            "retries": 2,
            "fragment_retries": 2,
            "extractor_retries": 2,
            "format": format_selector,
            "outtmpl": str(output_dir / "%(title).100B_%(id)s.%(ext)s"),
            "restrictfilenames": True,
            "windowsfilenames": True,
            "continuedl": True,
            "overwrites": False,
            "nocheckcertificate": False,
        }

        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])

        return [
            path for path in output_dir.iterdir()
            if path.is_file() and not path.name.endswith(".part")
        ]


class GalleryDlEngine:
    """Photo fallback. Only accepts a single resulting file."""

    name = "gallery-dl"

    @staticmethod
    def available() -> bool:
        return shutil.which("gallery-dl") is not None

    @staticmethod
    def download(url: str, output_dir: Path) -> list[Path]:
        executable = shutil.which("gallery-dl")

        if not executable:
            raise ExtractionError("gallery-dl is not installed")

        output_dir.mkdir(parents=True, exist_ok=True)

        command = [
            executable,
            "--directory", str(output_dir),
            "--no-mtime",
            url,
        ]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

        if result.returncode != 0:
            message = (result.stderr or result.stdout or "")[-1000:]
            raise ExtractionError(
                f"gallery-dl failed: {message}"
            )

        files = [
            path for path in output_dir.iterdir()
            if path.is_file()
            and not path.name.endswith((".part", ".tmp"))
        ]

        # Never silently return an entire carousel when one file is expected.
        if len(files) != 1:
            raise ExtractionError(
                f"Expected one photo, received {len(files)} files"
            )

        return files


class AdaptiveHybridOrchestrator:

    def __init__(
        self,
        engine_timeout: int = 240,
        cooldown_seconds: int = 60,
    ) -> None:

        self.engine_timeout = engine_timeout
        self.cooldown_seconds = cooldown_seconds

        self.health = {
            "yt-dlp": EngineHealth("yt-dlp"),
            "gallery-dl": EngineHealth("gallery-dl"),
        }

        self.primary = YtDlpEngine()
        self.photo_fallback = GalleryDlEngine()

    def _record_success(self, engine_name: str) -> None:
        state = self.health[engine_name]
        state.successes += 1
        state.consecutive_failures = 0
        state.cooldown_until = 0
        state.last_error = None

    def _record_failure(
        self,
        engine_name: str,
        error: Exception,
    ) -> None:

        state = self.health[engine_name]
        state.failures += 1
        state.consecutive_failures += 1
        state.last_error = str(error)[:500]

        if state.consecutive_failures >= 3:
            state.cooldown_until = (
                time.monotonic() + self.cooldown_seconds
            )

        logger.warning(
            "Engine %s failed: %s",
            engine_name,
            state.last_error,
        )

    async def inspect(self, url: str) -> dict[str, Any]:
        try:
            info = await asyncio.wait_for(
                asyncio.to_thread(
                    self.primary.extract_info,
                    url,
                ),
                timeout=min(self.engine_timeout, 90),
            )

            self._record_success("yt-dlp")
            return info

        except Exception as exc:
            self._record_failure("yt-dlp", exc)
            raise ExtractionError(
                f"Media inspection failed: {exc}"
            ) from exc

    async def download(
        self,
        url: str,
        output_dir: Path,
        media_type: str,
        quality: int = 1080,
        allow_photo_fallback: bool = True,
    ) -> EngineResult:

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        try:
            files = await asyncio.wait_for(
                asyncio.to_thread(
                    self.primary.download,
                    url,
                    output_dir,
                    media_type,
                    quality,
                ),
                timeout=self.engine_timeout,
            )

            if not files:
                raise ExtractionError(
                    "Primary engine produced no files"
                )

            self._record_success("yt-dlp")

            return EngineResult(
                engine="yt-dlp",
                files=files,
            )

        except Exception as primary_error:
            self._record_failure("yt-dlp", primary_error)

            logger.warning(
                "Primary extraction failed; checking fallback"
            )

            # Fallback is deliberately restricted to photo requests.
            if (
                media_type == "photo"
                and allow_photo_fallback
                and self.photo_fallback.available()
            ):
                fallback_state = self.health["gallery-dl"]

                if fallback_state.available:
                    try:
                        fallback_dir = output_dir / "fallback"
                        fallback_dir.mkdir(
                            parents=True,
                            exist_ok=True,
                        )

                        files = await asyncio.wait_for(
                            asyncio.to_thread(
                                self.photo_fallback.download,
                                url,
                                fallback_dir,
                            ),
                            timeout=120,
                        )

                        self._record_success("gallery-dl")

                        return EngineResult(
                            engine="gallery-dl",
                            files=files,
                        )

                    except Exception as fallback_error:
                        self._record_failure(
                            "gallery-dl",
                            fallback_error,
                        )

                        raise ExtractionError(
                            "All compatible photo engines failed"
                        ) from fallback_error

            raise ExtractionError(
                f"Primary engine failed: {primary_error}"
            ) from primary_error

    def status(self) -> dict[str, Any]:
        return {
            name: {
                "successes": state.successes,
                "failures": state.failures,
                "consecutive_failures": (
                    state.consecutive_failures
                ),
                "available": state.available,
                "last_error": state.last_error,
            }
            for name, state in self.health.items()
        }


# Shared orchestrator instance for the backend.
orchestrator = AdaptiveHybridOrchestrator()

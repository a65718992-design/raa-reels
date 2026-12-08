
"""R.A.A ETERYNX V20
Adaptive Hybrid Media Extraction Orchestrator
A1 Express
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp


logger = logging.getLogger("raa.engine")

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
}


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


class ExtractionError(RuntimeError):
    pass


class AdaptiveHybridOrchestrator:
    """
    Primary engine: yt-dlp
    Fallback engine: gallery-dl

    gallery-dl is permitted only for explicitly authorized
    single-photo requests.

    The caller is responsible for:
    - Carousel item selection
    - Output validation
    - File-size validation
    - Overall request timeout handling
    """

    def __init__(
        self,
        cooldown_seconds: int = 60,
        gallery_timeout: int = 120,
    ):
        self.cooldown_seconds = max(1, cooldown_seconds)
        self.gallery_timeout = max(1, gallery_timeout)

        self.health = {
            "yt-dlp": EngineHealth("yt-dlp"),
            "gallery-dl": EngineHealth("gallery-dl"),
        }

        self._lock = threading.Lock()

    def _success(self, name: str) -> None:
        with self._lock:
            state = self.health[name]
            state.successes += 1
            state.consecutive_failures = 0
            state.cooldown_until = 0.0
            state.last_error = None

    def _failure(
        self,
        name: str,
        error: Exception,
    ) -> None:
        with self._lock:
            state = self.health[name]
            state.failures += 1
            state.consecutive_failures += 1
            state.last_error = str(error)[:500]

            if state.consecutive_failures >= 3:
                state.cooldown_until = (
                    time.monotonic() + self.cooldown_seconds
                )

            error_message = state.last_error

        logger.warning(
            "%s extraction failed: %s",
            name,
            error_message,
        )

    @staticmethod
    def _clear_workdir(workdir: Path) -> None:
        """
        Remove files created by a failed primary extraction.

        The supplied directory is expected to be a dedicated,
        temporary directory for one download request.
        The directory itself is preserved.
        """

        workdir = Path(workdir)

        if not workdir.exists():
            return

        for child in workdir.iterdir():
            try:
                if child.is_symlink() or child.is_file():
                    child.unlink()
                elif child.is_dir():
                    shutil.rmtree(child)
            except OSError:
                logger.warning(
                    "Could not remove temporary extraction item: %s",
                    child,
                    exc_info=True,
                )

    def inspect_sync(
        self,
        url: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        """Inspect media metadata using yt-dlp."""

        try:
            inspect_options = dict(options)

            inspect_options.update({
                "skip_download": True,
                "extract_flat": False,
            })

            with yt_dlp.YoutubeDL(inspect_options) as ydl:
                info = ydl.extract_info(
                    url,
                    download=False,
                )

            if not isinstance(info, dict):
                raise ExtractionError(
                    "Extractor returned invalid media metadata."
                )

            self._success("yt-dlp")
            return info

        except Exception as exc:
            self._failure("yt-dlp", exc)

            raise ExtractionError(
                f"Media inspection failed: {exc}"
            ) from exc

    def _download_primary(
        self,
        url: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute the primary yt-dlp extraction."""

        with yt_dlp.YoutubeDL(dict(options)) as ydl:
            info = ydl.extract_info(
                url,
                download=True,
            )

        if not isinstance(info, dict):
            raise ExtractionError(
                "Primary engine returned invalid media information."
            )

        return {
            "engine": "yt-dlp",
            "info": info,
        }

    def _download_photo_fallback(
        self,
        url: str,
        workdir: Path,
    ) -> dict[str, Any]:
        """Execute gallery-dl for an eligible single-photo request."""

        gallery = shutil.which("gallery-dl")

        if not gallery:
            raise ExtractionError(
                "gallery-dl is not installed."
            )

        with self._lock:
            available = self.health["gallery-dl"].available

        if not available:
            raise ExtractionError(
                "Photo fallback is temporarily cooling down."
            )

        fallback_dir = workdir / "gallery-fallback"
        fallback_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        command = [
            gallery,
            "--directory",
            str(fallback_dir),
            "--no-mtime",
            url,
        ]

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.gallery_timeout,
                check=False,
            )

        except subprocess.TimeoutExpired as exc:
            raise ExtractionError(
                "gallery-dl photo fallback timed out."
            ) from exc

        if result.returncode != 0:
            detail = (
                result.stderr
                or result.stdout
                or "gallery-dl returned an error."
            )

            raise ExtractionError(detail[-1000:])

        files = sorted(
            path
            for path in fallback_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in IMAGE_EXTENSIONS
        )

        if len(files) != 1:
            raise ExtractionError(
                "Photo fallback did not produce exactly one image."
            )

        self._success("gallery-dl")

        return {
            "engine": "gallery-dl",
            "info": {},
            "files": files,
        }

    def download_sync(
        self,
        url: str,
        workdir: Path,
        options: dict[str, Any],
        media_type: str,
        allow_photo_fallback: bool = False,
    ) -> dict[str, Any]:
        """
        Run primary extraction and, when explicitly permitted,
        a restricted single-photo fallback.
        """

        workdir = Path(workdir)
        workdir.mkdir(
            parents=True,
            exist_ok=True,
        )

        try:
            result = self._download_primary(
                url,
                options,
            )

            self._success("yt-dlp")
            return result

        except Exception as primary_error:
            self._failure(
                "yt-dlp",
                primary_error,
            )

            # Clean partial files before considering fallback.
            self._clear_workdir(workdir)

            if (
                media_type != "photo"
                or not allow_photo_fallback
            ):
                raise ExtractionError(
                    f"Primary extraction failed: {primary_error}"
                ) from primary_error

            try:
                return self._download_photo_fallback(
                    url,
                    workdir,
                )

            except Exception as fallback_error:
                self._failure(
                    "gallery-dl",
                    fallback_error,
                )

                raise ExtractionError(
                    "Both compatible extraction methods failed."
                ) from fallback_error

    def status(self) -> dict[str, dict[str, Any]]:
        """Return a thread-safe snapshot of engine health."""

        with self._lock:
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


# Shared backend instance
orchestrator = AdaptiveHybridOrchestrator()

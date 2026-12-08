
"""R.A.A ETERYNX V20 — Backend Tests
A1 Express
Run: python -m unittest test_backend.py -v
"""

import asyncio
import multiprocessing
import unittest
from unittest.mock import patch

import server


class BackendSmokeTests(unittest.TestCase):

    def test_health_route_exists(self):
        paths = {route.path for route in server.app.routes}
        self.assertIn("/health", paths)

    def test_preview_route_exists(self):
        paths = {route.path for route in server.app.routes}
        self.assertIn("/api/preview", paths)

    def test_download_route_exists(self):
        paths = {route.path for route in server.app.routes}
        self.assertIn("/api/download", paths)

    def test_status_route_exists(self):
        paths = {route.path for route in server.app.routes}
        self.assertIn("/api/status", paths)

    def test_valid_instagram_url(self):
        url = "https://www.instagram.com/reel/ABC123/"
        self.assertEqual(server.clean_instagram_url(url), url)

    def test_invalid_domain_rejected(self):
        with self.assertRaises(ValueError):
            server.clean_instagram_url(
                "https://example.com/reel/ABC123/"
            )

    def test_invalid_path_rejected(self):
        with self.assertRaises(ValueError):
            server.clean_instagram_url(
                "https://www.instagram.com/accounts/login/"
            )

    def test_carousel_selection_required(self):
        entries = [{"id": "item1"}, {"id": "item2"}]

        with self.assertRaises(RuntimeError):
            server._select_item(entries, True, None)

    def test_carousel_specific_item_selection(self):
        entries = [{"id": "item1"}, {"id": "item2"}]

        selected = server._select_item(entries, True, 1)
        self.assertEqual(selected, 1)

    def test_engine_status_available(self):
        engine = getattr(server, "orchestrator", None)
        self.assertIsNotNone(engine)

        status = engine.status()
        self.assertIn("yt-dlp", status)
        self.assertIn("gallery-dl", status)

    def test_api_status(self):
        result = asyncio.run(server.status())

        self.assertEqual(result["status"], "online")
        self.assertIn("supported_media", result)
        self.assertIn("process_isolation", result)
        self.assertTrue(result["process_isolation"])


class ProcessIsolationTests(unittest.TestCase):

    def test_spawn_context_available(self):
        context = multiprocessing.get_context("spawn")
        self.assertEqual(context.get_start_method(), "spawn")

    def test_worker_function_exists(self):
        self.assertTrue(callable(server._isolated_worker))

    def test_process_termination_function_exists(self):
        self.assertTrue(
            callable(server._terminate_process_group)
        )

    def test_engine_status_merge_handles_empty_input(self):
        server._merge_engine_status(None)
        server._merge_engine_status({})

    def test_download_request_payload_is_serializable(self):
        request = server.DownloadRequest(
            url="https://www.instagram.com/reel/ABC123/",
            media_type="video",
            quality=1080,
        )

        payload = request.model_dump()

        self.assertEqual(payload["media_type"], "video")
        self.assertEqual(payload["quality"], 1080)

    def test_media_extensions_are_configured(self):
        self.assertIn(".jpg", server.MEDIA_EXTENSIONS)
        self.assertIn(".mp4", server.MEDIA_EXTENSIONS)
        self.assertIn(".mp3", server.MEDIA_EXTENSIONS)


if __name__ == "__main__":
    unittest.main(verbosity=2)

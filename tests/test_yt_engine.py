import asyncio
import subprocess
import sys
import unittest

import yt_engine


class EngineTests(unittest.TestCase):
    def test_playlist_url_validation(self):
        url = "https://www.youtube.com/playlist?list=PL123"
        self.assertEqual(yt_engine.validate_youtube_url(url), url)
        self.assertTrue(yt_engine.is_playlist_url(url))
        self.assertTrue(yt_engine.is_playlist_url("https://www.youtube.com/watch?v=abc&list=PL123"))
        with self.assertRaises(ValueError):
            yt_engine.validate_youtube_url("https://youtu.be/abc")
        with self.assertRaises(ValueError):
            yt_engine.validate_youtube_url("https://example.com/playlist?list=PL123")

    def test_playlist_ranges(self):
        self.assertEqual(yt_engine.parse_playlist_range("", 40), (1, 40))
        self.assertEqual(yt_engine.parse_playlist_range("4-31", 40), (4, 31))
        self.assertEqual(yt_engine.parse_playlist_range("31-", 40), (31, 40))
        self.assertEqual(yt_engine.parse_playlist_range("-8", 40), (1, 8))
        self.assertEqual(yt_engine.parse_playlist_range("7", 40), (7, 7))
        with self.assertRaises(ValueError):
            yt_engine.parse_playlist_range("31-4", 40)

    def test_quality_selector(self):
        self.assertIn("height<=480", yt_engine.format_selector("480p"))
        self.assertIn("height<=720", yt_engine.format_selector("best"))

    def test_captions(self):
        caption = yt_engine.build_youtube_caption(
            {"title": "Lesson 1", "uploader": "Channel", "webpage_url": "https://youtube.com/watch?v=x"},
            4,
            31,
        )
        self.assertIn("[4/31] Lesson 1", caption)
        self.assertIn("Channel: Channel", caption)
        self.assertLessEqual(len(caption), 1024)

    def test_error_classification(self):
        self.assertEqual(yt_engine.classify_error("HTTP Error 403: Forbidden"), "forbidden")
        self.assertEqual(yt_engine.classify_error("HTTP Error 429: Too Many Requests"), "rate_limited")
        self.assertEqual(yt_engine.classify_error("Sign in to confirm you're not a bot"), "verification_required")

    def test_playlist_scan_output_is_drained_while_process_runs(self):
        # More than a typical OS pipe buffer: catches the old wait-before-read deadlock.
        proc = subprocess.Popen(
            [sys.executable, "-c", "print('x' * 200000)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        output, error = yt_engine._communicate_cancellable(proc, 10, asyncio.Event())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(error, "")
        self.assertGreater(len(output), 190000)

    def test_progress_bar(self):
        self.assertEqual(yt_engine.render_progress_bar(0), "░░░░░░░░░░ 0%")
        self.assertEqual(yt_engine.render_progress_bar(50), "█████░░░░░ 50%")
        self.assertEqual(yt_engine.render_progress_bar(120), "██████████ 100%")


if __name__ == "__main__":
    unittest.main()

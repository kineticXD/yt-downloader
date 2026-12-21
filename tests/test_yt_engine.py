import unittest

import yt_engine


class TestYTEngine(unittest.TestCase):
    def test_validate_youtube_url(self):
        self.assertEqual(
            yt_engine.validate_youtube_url("https://youtu.be/dQw4w9WgXcQ"),
            "https://youtu.be/dQw4w9WgXcQ",
        )
        self.assertEqual(
            yt_engine.validate_youtube_url("youtube.com/playlist?list=PL123"),
            "https://youtube.com/playlist?list=PL123",
        )
        with self.assertRaises(ValueError):
            yt_engine.validate_youtube_url("https://example.com/video")

    def test_is_playlist_url(self):
        self.assertTrue(yt_engine.is_playlist_url("https://www.youtube.com/playlist?list=PLabc"))
        self.assertFalse(yt_engine.is_playlist_url("https://www.youtube.com/watch?v=123&list=PLabc"))
        self.assertFalse(yt_engine.is_playlist_url("https://youtu.be/123"))

    def test_parse_playlist_range(self):
        self.assertEqual(yt_engine.parse_playlist_range("", 10), (1, 10))
        self.assertEqual(yt_engine.parse_playlist_range("2-6", 10), (2, 6))
        self.assertEqual(yt_engine.parse_playlist_range("5-", 10), (5, 10))
        self.assertEqual(yt_engine.parse_playlist_range("-4", 10), (1, 4))
        self.assertEqual(yt_engine.parse_playlist_range("3", 10), (3, 3))
        with self.assertRaises(ValueError):
            yt_engine.parse_playlist_range("8-2", 10)

    def test_build_youtube_caption(self):
        cap = yt_engine.build_youtube_caption(
            {
                "title": "Lecture 1",
                "uploader": "Channel Name",
                "description": "Line 1\n\n\nLine 2",
                "webpage_url": "https://www.youtube.com/watch?v=abc",
            },
            index=1,
            total=10,
        )
        self.assertTrue(cap.startswith("[1/10] Lecture 1"))
        self.assertIn("Channel: Channel Name", cap)
        self.assertIn("Line 1", cap)
        self.assertIn("https://www.youtube.com/watch?v=abc", cap)
        self.assertLessEqual(len(cap), 1024)

    def test_srt_to_plain_text(self):
        srt = (
            "1\n00:00:00,000 --> 00:00:02,000\n<c>Hello</c> world\n\n"
            "2\n00:00:02,000 --> 00:00:04,000\nHello world\n\n"
            "3\n00:00:04,000 --> 00:00:06,000\nNext line\n"
        )
        self.assertEqual(yt_engine.srt_to_plain_text(srt), "Hello world\nNext line")

    def test_is_netscape_cookies(self):
        valid = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t9999999999\tPREF\ttz=UTC\n"
        self.assertTrue(yt_engine.is_netscape_cookies(valid))
        self.assertFalse(yt_engine.is_netscape_cookies(b'{"cookies": []}'))


    def test_render_progress_bar(self):
        self.assertEqual(yt_engine.render_progress_bar(0), "░░░░░░░░░░ 0%")
        self.assertEqual(yt_engine.render_progress_bar(50), "█████░░░░░ 50%")
        self.assertEqual(yt_engine.render_progress_bar(100), "██████████ 100%")
        self.assertEqual(yt_engine.render_progress_bar(120), "██████████ 100%")


if __name__ == "__main__":
    unittest.main()

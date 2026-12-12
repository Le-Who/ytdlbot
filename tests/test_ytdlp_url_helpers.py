import unittest

from app.services.ytdlp.builders import _is_youtube_url
from app.services.ytdlp.parsers import (
    _is_pinterest,
    _is_tiktok,
    _is_vk,
)


class TestUrlHelpers(unittest.TestCase):
    def test_only_the_host_selects_a_platform(self):
        for check, domain in (
            (_is_tiktok, "tiktok.com"),
            (_is_pinterest, "pinterest.com"),
            (_is_pinterest, "pin.it"),
            (_is_vk, "vk.com"),
            (_is_youtube_url, "youtube.com"),
            (_is_youtube_url, "youtu.be"),
        ):
            with self.subTest(domain=domain):
                self.assertTrue(check(f"https://m.{domain.upper()}:443/item"))
                self.assertTrue(check(f"{domain}/item"))
                self.assertFalse(check(f"https://{domain}@example.org/item"))
                self.assertFalse(check(f"https://example.org/{domain}?via={domain}"))
                self.assertFalse(check(f"https://not{domain}/item"))
                self.assertFalse(check(f"https://{domain}.example.org/item"))
                self.assertFalse(check(f"https://[{domain}"))

    def test_is_tiktok(self):
        self.assertTrue(_is_tiktok("https://www.tiktok.com/@user/video/123"))
        self.assertTrue(_is_tiktok("http://tiktok.com/"))
        self.assertTrue(_is_tiktok("tiktok.com"))

        self.assertTrue(_is_tiktok("TiKtOk.CoM"))

        self.assertFalse(_is_tiktok("https://youtube.com"))
        self.assertFalse(_is_tiktok("example.com"))
        self.assertFalse(_is_tiktok(""))

    def test_is_pinterest(self):
        self.assertTrue(_is_pinterest("https://www.pinterest.com/pin/123"))
        self.assertTrue(_is_pinterest("https://pin.it/123"))

        self.assertTrue(_is_pinterest("PiNtErEsT.cOm"))
        self.assertTrue(_is_pinterest("PiN.iT"))

        self.assertFalse(_is_pinterest("pinterest.co.uk"))
        self.assertFalse(_is_pinterest("google.com"))
        self.assertFalse(_is_pinterest(""))


if __name__ == "__main__":
    unittest.main()

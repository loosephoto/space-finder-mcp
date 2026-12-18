"""外部実画像取得（sky_imagery.py）のオフライン回帰テスト。"""
import os
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, "src")


class _FakeBinResp:
    def __init__(self, data: bytes, ctype="image/jpeg", url="https://example.org/img.jpg", status=200):
        self.status_code = status
        self.content = data
        self.url = url
        self.headers = {"Content-Type": ctype}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)  # type: ignore[arg-type]


class SkyImageryTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import sky_imagery
        self.S = sky_imagery
        sky_imagery.sky_image_fetch.cache_clear()

    def test_hips2fits_saves_and_orders_link_before_image(self):
        fake_jpg = b"\xff\xd8\xff" + b"0" * 400
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeBinResp(fake_jpg, "image/jpeg")):
            r = self.S.sky_image_fetch(source="hips2fits", ra=10.6847, dec=41.2687, fov_deg=1.5, size=256)
        self.assertEqual(len(r.content), 2)
        self.assertEqual(r.content[0].type, "text")
        self.assertEqual(r.content[1].type, "image")
        self.assertIn("🖼️ [生成した画像を開く:", r.content[0].text)
        p = r.structuredContent["image_path"]
        self.assertTrue(p and os.path.isfile(p))

    def test_helioviewer_png(self):
        fake_png = b"\x89PNG\r\n\x1a\n" + b"1" * 400
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeBinResp(fake_png, "image/png", "https://api.helioviewer.org/v2/takeScreenshot/")):
            r = self.S.sky_image_fetch(source="helioviewer", layer="aia171", date="2026-12-18", size=256)
        self.assertEqual(r.content[1].mimeType, "image/png")
        self.assertEqual(r.structuredContent["source_id"], 10)

    def test_errors(self):
        self.assertEqual(self.S.sky_image_fetch(source="nope").structuredContent["error"], "unknown source")
        self.assertEqual(self.S.sky_image_fetch(source="hips2fits").structuredContent["error"], "missing coordinates")
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r = self.S.sky_image_fetch(source="helioviewer")
        self.assertIn("error", r.structuredContent)


if __name__ == "__main__":
    unittest.main()

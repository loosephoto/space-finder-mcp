"""NASA EONET v3 / EPIC（nasa_earth.py）のオフライン回帰テスト。"""
import json
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, "src")


class _FakeResp:
    def __init__(self, obj, status=200):
        self.status_code = status
        self._obj = obj
        self.text = json.dumps(obj, ensure_ascii=False)
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._obj

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)  # type: ignore[arg-type]


class NasaEarthTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import nasa_earth
        self.E = nasa_earth
        nasa_earth.earth_events.cache_clear()

    def test_eonet_events(self):
        payload = {"events": [{
            "id": "EONET_1", "title": "Test Volcano",
            "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
            "geometry": [{"date": "2026-12-15T00:00:00Z", "coordinates": [139.0, 35.0]}],
        }]}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.E.earth_events(kind="events", category="volcanoes", limit=5)
        self.assertEqual(r.structuredContent["shown"], 1)
        self.assertIn("Test Volcano", r.content[0].text)

    def test_epic_emits_media_link(self):
        payload = [{
            "identifier": "20261215003634",
            "date": "2026-12-15 00:31:45",
            "image": "epic_1b_20261215003634",
            "centroid_coordinates": {"lat": -27.9, "lon": 170.8},
            "caption": "EPIC",
        }]
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.E.earth_events(kind="epic", limit=1)
        self.assertEqual(r.structuredContent["shown"], 1)
        self.assertIn("🖼️ [画像を開く:", r.content[0].text)
        self.assertIn("https://epic.gsfc.nasa.gov/archive/natural/2026/12/15/png/epic_1b_20261215003634.png", r.content[0].text)

    def test_network_error(self):
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r = self.E.earth_events(kind="events")
        self.assertIn("error", r.structuredContent)


if __name__ == "__main__":
    unittest.main()

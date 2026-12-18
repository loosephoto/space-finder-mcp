"""SatNOGS DB 送信機ツール（satnogs_db.py）のオフライン回帰テスト。"""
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


class SatnogsDbTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import satnogs_db
        self.S = satnogs_db
        satnogs_db.satellite_transmitters.cache_clear()

    def test_resolves_sat_id_then_fetches_transmitters(self):
        calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append((url, dict(params or {})))
            if "/satellites/" in url:
                return _FakeResp([{"sat_id": "XSKZ-1", "name": "ISS"}])
            return _FakeResp([
                {"uuid": "u1", "description": "VHF", "alive": True, "downlink_low": 145800000, "uplink_low": None, "mode": "FM", "baud": None},
                {"uuid": "u2", "description": "Old", "alive": False, "downlink_low": 145990000, "uplink_low": None, "mode": "FM", "baud": None},
            ])

        with mock.patch.object(requests, "get", fake_get):
            r = self.S.satellite_transmitters(norad_cat_id=25544, active_only=True)
        self.assertEqual(calls[1][1]["sat_id"], "XSKZ-1")
        self.assertEqual(r.structuredContent["total"], 1)
        self.assertIn("145.800 MHz", r.content[0].text)

    def test_missing_id_and_network_error(self):
        r = self.S.satellite_transmitters()
        self.assertEqual(r.structuredContent["error"], "missing identifier")
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r2 = self.S.satellite_transmitters(norad_cat_id=25544)
        self.assertIn("error", r2.structuredContent)


if __name__ == "__main__":
    unittest.main()

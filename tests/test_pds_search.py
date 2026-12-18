"""惑星アーカイブ横断（pds_search.py）のオフライン回帰テスト。"""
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


class PdsSearchTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import pds_search
        self.P = pds_search
        pds_search.planetary_archive.cache_clear()

    def test_pds_uses_valid_target_query(self):
        seen = {}

        def fake_get(url, params=None, headers=None, timeout=None):
            seen["params"] = dict(params or {})
            return _FakeResp({"summary": {"hits": 12}, "data": [{"id": "urn:nasa:pds:test", "title": "Mars Bundle"}]})

        with mock.patch.object(requests, "get", fake_get):
            r = self.P.planetary_archive(source="pds", target="Mars", limit=3)
        self.assertIn('pds:Target_Identification.pds:name eq "Mars"', seen["params"]["q"])
        self.assertEqual(r.structuredContent["total"], 12)

    def test_usgs_collections_and_search(self):
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp({"collections": [
            {"id": "kaguya_tc", "title": "Kaguya TC"}, {"id": "lola", "title": "LOLA"}
        ]})):
            r = self.P.planetary_archive(source="usgs", query="kaguya")
        self.assertEqual(r.structuredContent["total"], 1)

        with mock.patch.object(requests, "post", lambda *a, **k: _FakeResp({
            "numberMatched": 288,
            "features": [{"id": "f1", "properties": {"datetime": "2020-01-01T00:00:00Z"},
                          "assets": {"data": {"href": "https://example/a.copc.laz"}}}],
        })):
            r2 = self.P.planetary_archive(source="usgs", collection="lola", limit=2)
        self.assertEqual(r2.structuredContent["total"], 288)

    def test_ssodnet_and_errors(self):
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp({
            "id": "Ryugu", "title": "(162173) Ryugu", "number": 162173, "type": "Asteroid", "class": "NEA>Apollo"
        })):
            r = self.P.planetary_archive(source="ssodnet", target="Ryugu")
        self.assertEqual(r.structuredContent["card"]["class"], "NEA>Apollo")

        r_bad = self.P.planetary_archive(source="unknown")
        self.assertEqual(r_bad.structuredContent["error"], "unknown source")


if __name__ == "__main__":
    unittest.main()

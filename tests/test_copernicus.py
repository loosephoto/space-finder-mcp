"""ESA Copernicus（新 OpenSearch STAC v1）のオフライン回帰テスト。"""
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
        self.content = self.text.encode("utf-8")
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._obj

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}", response=self)  # type: ignore[arg-type]
            raise err


class CopernicusOpenSearchTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import copernicus
        self.C = copernicus
        copernicus.copernicus_collections.cache_clear()
        copernicus.copernicus_search.cache_clear()

    def test_uses_new_opensearch_endpoint(self):
        self.assertEqual(
            self.C.STAC,
            "https://stac.opensearch.dataspace.copernicus.eu/v1",
        )

    def test_collections_query_and_number_matched(self):
        seen = {}

        def fake_get(url, headers=None, params=None, timeout=None):
            seen["url"] = url
            seen["params"] = dict(params or {})
            return _FakeResp({
                "numberMatched": 784,
                "collections": [
                    {"id": "sentinel-2-l2a", "title": "Sentinel-2 Level-2A", "description": "BOA"},
                    {"id": "sentinel-5p-l2-aer-ai", "title": "S5P AER AI", "description": "Aerosol"},
                ],
            })

        with mock.patch.object(requests, "get", fake_get):
            res = self.C.copernicus_collections(limit=10, query="sentinel")
        self.assertEqual(seen["url"], f"{self.C.STAC}/collections")
        self.assertEqual(seen["params"], {"limit": 10, "q": "sentinel"})
        sc = res.structuredContent
        self.assertEqual(sc["total"], 784)
        self.assertEqual(sc["shown"], 2)
        self.assertEqual(sc["source"], "stac.opensearch.dataspace.copernicus.eu")
        self.assertIn("全 784 件中", res.content[0].text)
        self.assertIn("★ Sentinel-2", res.content[0].text)

    def test_search_sends_filter_and_expands_date_only(self):
        seen = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            seen["url"] = url
            seen["body"] = dict(json or {})
            return _FakeResp({
                "features": [{
                    "id": "S2B_MSIL2A_20261202",
                    "bbox": [138.7, 35.1, 140.0, 36.1],
                    "properties": {"datetime": "2026-12-02T01:30:29Z", "eo:cloud_cover": 19.32},
                    "assets": {"thumbnail": {"href": "https://example/thumb.jpg"}},
                }]
            })

        with mock.patch.object(requests, "post", fake_post):
            res = self.C.copernicus_search(
                collection="sentinel-2-l2a",
                bbox="139.6,35.5,139.9,35.8",
                datetime="2026-12-02",
                max_cloud_cover=30,
                limit=3,
            )
        self.assertEqual(seen["url"], f"{self.C.STAC}/search")
        self.assertEqual(seen["body"]["datetime"], "2026-12-02T00:00:00Z/2026-12-02T23:59:59Z")
        self.assertEqual(seen["body"]["filter"], {"op": "<=", "args": [{"property": "eo:cloud_cover"}, 30.0]})
        sc = res.structuredContent
        self.assertEqual(sc["shown"], 1)
        self.assertEqual(sc["source"], "stac.opensearch.dataspace.copernicus.eu")
        self.assertEqual(sc["results"][0]["thumbnail"], "https://example/thumb.jpg")

    def test_search_403_adds_hint(self):
        def fake_post(url, headers=None, json=None, timeout=None):
            return _FakeResp({"detail": "Access denied"}, status=403)

        with mock.patch.object(requests, "post", fake_post):
            res = self.C.copernicus_search(collection="sentinel-5p")
        self.assertIn("error", res.structuredContent)
        self.assertIn("copernicus_collections", res.content[0].text)

    def test_non_dict_json_does_not_raise(self):
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp([])):
            res = self.C.copernicus_collections(limit=5)
        self.assertEqual(res.structuredContent["total"], 0)
        self.assertEqual(res.structuredContent["shown"], 0)


if __name__ == "__main__":
    unittest.main()

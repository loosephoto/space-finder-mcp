"""STAC 雲量上限の境界値テスト（ネットワーク不要）。

`max_cloud_cover` は「上限」なので上限ちょうどの雲量を含むこと。
以前は Earth Search が `lt`、Copernicus / INPE が `<` を送っていたため、
上限 0% を指定すると雲量 0% の画像まで除外されていた（DLR のローカル判定は `<=`）。
未指定のときは雲量条件を付けないことも確認する。
"""
import sys
import unittest

sys.path.insert(0, "src")

import requests


class _Resp:
    """requests.Response の最小の代役（status_code / json / raise_for_status）。"""

    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("HTTP {}: error".format(self.status_code))


def _capture(module, func, **kwargs):
    """module.requests.post を差し替えて送信 JSON を捕まえる。"""
    calls = []
    original = module.requests.post

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        return _Resp({"type": "FeatureCollection", "numberMatched": 0,
                      "context": {"matched": 0}, "features": []})

    module.requests.post = fake_post
    try:
        func(**kwargs)
    finally:
        module.requests.post = original
    assert len(calls) == 1
    return calls[0]


class CloudCoverBoundaryTests(unittest.TestCase):
    def test_earth_search_uses_lte(self):
        from space_finder_mcp import stac_search
        for limit in (0, 20, 100):
            with self.subTest(limit=limit):
                body = _capture(stac_search, stac_search.stac_search,
                                max_cloud_cover=limit)
                self.assertEqual(body["query"],
                                 {"eo:cloud_cover": {"lte": float(limit)}})

    def test_earth_search_omits_query_when_unset(self):
        from space_finder_mcp import stac_search
        body = _capture(stac_search, stac_search.stac_search)
        self.assertNotIn("query", body)

    def test_copernicus_uses_lte_operator(self):
        from space_finder_mcp import copernicus
        for limit in (0, 20, 100):
            with self.subTest(limit=limit):
                body = _capture(copernicus, copernicus.copernicus_search,
                                max_cloud_cover=limit)
                self.assertEqual(
                    body["filter"],
                    {"op": "<=",
                     "args": [{"property": "eo:cloud_cover"}, float(limit)]})

    def test_copernicus_omits_filter_when_unset(self):
        from space_finder_mcp import copernicus
        body = _capture(copernicus, copernicus.copernicus_search)
        self.assertNotIn("filter", body)

    def test_inpe_uses_lte_operator(self):
        from space_finder_mcp import inpe
        for limit in (0, 20, 100):
            with self.subTest(limit=limit):
                body = _capture(inpe, inpe.inpe_search,
                                max_cloud_cover=limit)
                self.assertEqual(
                    body["filter"],
                    {"op": "<=",
                     "args": [{"property": "eo:cloud_cover"}, float(limit)]})

    def test_inpe_omits_filter_when_unset(self):
        from space_finder_mcp import inpe
        body = _capture(inpe, inpe.inpe_search)
        self.assertNotIn("filter", body)


if __name__ == "__main__":
    unittest.main()

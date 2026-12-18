"""HAPI 統一クライアント（hapi_client.py）のオフライン回帰テスト。"""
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


class HapiClientTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import hapi_client
        self.H = hapi_client
        hapi_client._fetch_catalog.cache_clear()
        hapi_client.heliophysics_timeseries.cache_clear()

    def test_catalog_filter(self):
        payload = {"HAPI": "3.3.1", "catalog": [
            {"id": "hour_dst", "title": "Dst Index"},
            {"id": "hour3h_kp", "title": "Kp Index"},
        ]}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.H.heliophysics_timeseries(server="wdc_kyoto", query="dst")
        self.assertEqual(r.structuredContent["total"], 1)
        self.assertEqual(r.structuredContent["datasets"][0]["id"], "hour_dst")

    def test_v3_vs_v2_data_params(self):
        seen = []

        def fake_get(url, params=None, headers=None, timeout=None):
            seen.append((url, dict(params or {})))
            return _FakeResp({
                "HAPI": "3.3.1",
                "parameters": [{"name": "Time"}, {"name": "dstValue"}],
                "data": [["2026-12-01T00:00:00Z", -12], ["2026-12-01T01:00:00Z", -10]],
            })

        with mock.patch.object(requests, "get", fake_get):
            r3 = self.H.heliophysics_timeseries(
                server="wdc_kyoto", dataset="hour_dst", start="2026-12-01", stop="2026-12-02", limit=1
            )
            r2 = self.H.heliophysics_timeseries(
                server="nasa_cdas", dataset="A1_K0_MPA", start="2005-01-01", stop="2005-01-02", limit=2
            )
        # HAPI 3.x
        self.assertEqual(seen[0][1]["dataset"], "hour_dst")
        self.assertEqual(seen[0][1]["start"], "2026-12-01T00:00:00Z")
        self.assertTrue(r3.structuredContent["truncated"])
        # HAPI 2.x
        self.assertEqual(seen[1][1]["id"], "A1_K0_MPA")
        self.assertEqual(seen[1][1]["time.min"], "2005-01-01T00:00:00Z")
        self.assertEqual(r2.structuredContent["total_rows"], 2)

    def test_unknown_server_and_network_error(self):
        r = self.H.heliophysics_timeseries(server="no_such_server")
        self.assertEqual(r.structuredContent["error"], "unknown server")
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r2 = self.H.heliophysics_timeseries(server="wdc_kyoto")
        self.assertIn("error", r2.structuredContent)

    def test_non_dict_json_does_not_raise(self):
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp([])):
            r = self.H.heliophysics_timeseries(server="wdc_kyoto")
        self.assertEqual(r.structuredContent["total"], 0)


if __name__ == "__main__":
    unittest.main()

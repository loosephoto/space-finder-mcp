"""GWOSC API v2（gwosc.py）のオフライン回帰テスト。"""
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


class GwoscTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import gwosc
        self.G = gwosc
        gwosc.gw_events.cache_clear()

    def test_list_catalogs(self):
        payload = {"results": [{"name": "GWTC-6.0", "description": "Cumulative catalog"}]}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.G.gw_events(catalog="list")
        self.assertEqual(r.structuredContent["total"], 1)
        self.assertIn("GWTC-6.0", r.content[0].text)

    def test_event_detail_and_gcn(self):
        def fake_get(url, params=None, headers=None, timeout=None):
            if url.endswith("/events/GW150914"):
                return _FakeResp({
                    "name": "GW150914",
                    "grace_id": "G184098",
                    "run": "O1",
                    "gcn_notice": "https://gcn.gsfc.nasa.gov/notices_l/G184098.lvc",
                    "gcn_circular": "https://gcn.nasa.gov/circulars?query=G184098",
                    "aliases": [],
                    "versions": [{"version": 3, "catalog": "GWTC-1-confident",
                                  "detail_url": "https://gwosc.org/api/v2/event-versions/GW150914-v3"}],
                })
            return _FakeResp({
                "gps": 1126259462.4,
                "catalog": "GWTC-1-confident",
                "detectors": ["H1", "L1"],
                "doi": "10.7935/test",
                "parameters_url": "https://gwosc.org/api/v2/event-versions/GW150914-v3/parameters",
                "strain_files_url": "https://gwosc.org/api/v2/event-versions/GW150914-v3/strain-files",
            })

        with mock.patch.object(requests, "get", fake_get):
            r = self.G.gw_events(event_name="GW150914")
        ev = r.structuredContent["event"]
        self.assertEqual(ev["grace_id"], "G184098")
        self.assertEqual(ev["detectors"], ["H1", "L1"])
        self.assertIn("GCN Circulars", r.content[0].text)

    def test_catalog_events_detector_filter(self):
        payload = {
            "results_count": 2,
            "results": [
                {"name": "GW1", "catalog": "GWTC-6.0", "gps": 1.0, "detectors": ["H1", "L1"],
                 "default_parameters": [{"name": "chirp_mass_source", "best": 29.3, "unit": "M_sun"}]},
                {"name": "GW2", "catalog": "GWTC-6.0", "gps": 2.0, "detectors": ["H1", "V1"],
                 "default_parameters": []},
            ],
        }
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.G.gw_events(catalog="GWTC-6.0", detector="V1", limit=5)
        self.assertEqual(r.structuredContent["shown"], 1)
        self.assertEqual(r.structuredContent["events"][0]["name"], "GW2")

    def test_detector_filter_scans_all_pages(self):
        """検出器フィルタは後ページ（G1 は 10 ページ目）まで探して誤答しない（実測 2026-12-22）。"""
        def ev(name, dets):
            return {"name": name, "catalog": "GWTC", "gps": 1.0,
                    "detectors": dets, "default_parameters": []}
        pages = {
            1: {"results_count": 3, "next": "https://gwosc.org/api/v2/catalogs/GWTC/events?page=2",
                "results": [ev("GW1", ["H1"]), ev("GW2", ["L1"])]},
            2: {"results_count": 3, "next": None, "results": [ev("GW170817", ["G1", "H1"])]},
        }

        def fake_get(url, params=None, headers=None, timeout=None):
            return _FakeResp(pages.get((params or {}).get("page", 1), pages[1]))

        with mock.patch.object(requests, "get", fake_get):
            r = self.G.gw_events(catalog="GWTC", detector="G1", limit=10)
        self.assertEqual(r.structuredContent["shown"], 1)
        self.assertEqual(r.structuredContent["events"][0]["name"], "GW170817")

    def test_network_error_returns_error_result(self):
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r = self.G.gw_events(catalog="GWTC")
        self.assertIn("error", r.structuredContent)

    def test_event_not_found(self):
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp({}, status=404)):
            r = self.G.gw_events(event_name="GW999999")
        self.assertEqual(r.structuredContent["error"], "not found")


if __name__ == "__main__":
    unittest.main()

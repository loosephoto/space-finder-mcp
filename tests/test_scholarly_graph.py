"""学術補助・研究グラフ（scholarly_graph.py）のオフライン回帰テスト。"""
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


class ScholarlyGraphTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import scholarly_graph
        self.S = scholarly_graph
        scholarly_graph.scholarly_graph.cache_clear()

    def test_citations(self):
        def fake_get(url, params=None, headers=None, timeout=None):
            if "citation-count" in url:
                return _FakeResp([{"count": "1806"}])
            return _FakeResp([{"title": "Sample Paper", "author": "Doe, Jane", "venue": "Nature", "pub_date": "2013"}])

        with mock.patch.object(requests, "get", fake_get):
            r = self.S.scholarly_graph(source="citations", query="10.1038/nature12373")
        self.assertEqual(r.structuredContent["citation_count"], 1806)
        self.assertIn("Sample Paper", r.content[0].text)

    def test_ror_orcid_osdr_dryad_hal(self):
        routes = {
            "ror.org": {"number_of_results": 1, "items": [{"id": "https://ror.org/059yhyy33", "names": [{"value": "JAXA"}], "locations": [{"geonames_details": {"country_name": "Japan"}}], "links": [{"type": "website", "value": "https://www.jaxa.jp"}]}]},
            "orcid.org": {"num-found": 1, "result": [{"orcid-identifier": {"path": "0000-0001-2345-6789", "uri": "https://orcid.org/0000-0001-2345-6789"}}]},
            "osdr.nasa.gov": {"hits": {"total": 1, "hits": [{"_source": {"Accession": "OSD-1", "Study Title": "Mars Bio", "Organism": "Mouse", "Experiment Platform": "ISS"}}]}},
            "datadryad.org": {"total": 1, "_embedded": {"stash:datasets": [{"identifier": "doi:10.5061/dryad.1", "title": "Mars Data", "publicationDate": "2026-01-01", "sharingLink": "https://example"}]}},
            "archives-ouvertes.fr": {"response": {"numFound": 1, "docs": [{"docid": "1", "title_s": ["Exoplanet HAL"], "authFullName_s": ["Alice"], "publicationDateY_i": 2026, "uri_s": "https://hal.science/1"}]}},
        }

        def fake_get(url, params=None, headers=None, timeout=None):
            for k, v in routes.items():
                if k in url:
                    return _FakeResp(v)
            raise AssertionError("unexpected url: " + url)

        with mock.patch.object(requests, "get", fake_get):
            for src in ("ror", "orcid", "osdr", "dryad", "hal"):
                r = self.S.scholarly_graph(source=src, query="mars", limit=3)
                self.assertEqual(r.structuredContent["shown"], 1, src)

    def test_ascl_filter_with_mocked_catalog(self):
        fake_cat = {
            "1": {"ascl_id": "1201.001", "title": "OrbitSim", "abstract": "planetary orbit code", "credit": "A. Author"},
            "2": {"ascl_id": "1201.002", "title": "Other", "abstract": "unrelated", "credit": "B. Author"},
        }
        with mock.patch.object(self.S, "_load_ascl_catalog", return_value=fake_cat):
            r = self.S.scholarly_graph(source="ascl", query="orbit")
        self.assertEqual(r.structuredContent["total"], 1)
        self.assertEqual(r.structuredContent["items"][0]["ascl_id"], "1201.001")

    def test_missing_query_and_unknown_source(self):
        self.assertEqual(self.S.scholarly_graph(source="ror").structuredContent["error"], "missing query")
        self.assertEqual(self.S.scholarly_graph(source="nope", query="x").structuredContent["error"], "unknown source")


if __name__ == "__main__":
    unittest.main()

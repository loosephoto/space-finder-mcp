"""IVOA TAP 共通クライアント（vo_tap.py）のオフライン回帰テスト。"""
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, "src")


class _FakeResp:
    def __init__(self, text, ctype="text/csv", status=200):
        self.status_code = status
        self.text = text
        self.headers = {"Content-Type": ctype}

    def json(self):
        import json
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)  # type: ignore[arg-type]


class VoTapTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import vo_tap
        self.V = vo_tap
        vo_tap._list_tables.cache_clear()
        vo_tap.archive_search.cache_clear()

    def test_parses_csv_json_and_votable(self):
        c1, r1 = self.V._parse_tap_response(_FakeResp("a,b\n1,2\n3,4\n", "text/csv"))
        self.assertEqual((c1, r1), (["a", "b"], [["1", "2"], ["3", "4"]]))

        c2, r2 = self.V._parse_tap_response(
            _FakeResp('{"metadata":[{"name":"id"}],"data":[[42]]}', "application/json")
        )
        self.assertEqual((c2, r2), (["id"], [[42]]))

        vot = '<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3"><RESOURCE><TABLE><FIELD name="name"/><DATA><TABLEDATA><TR><TD>XMM1</TD></TR></TABLEDATA></DATA></TABLE></RESOURCE></VOTABLE>'
        c3, r3 = self.V._parse_tap_response(_FakeResp(vot, "text/xml"))
        self.assertEqual((c3, r3), (["name"], [["XMM1"]]))

        c4, r4 = self.V._parse_tap_response(_FakeResp("name | obsid\nM31N | 07640\n", "text/plain"))
        self.assertEqual((c4, r4), (["name", "obsid"], [["M31N", "07640"]]))

    def test_adql_safety_guard(self):
        r = self.V.archive_search(archive="gaia", adql="DROP TABLE gaiadr3.gaia_source")
        self.assertEqual(r.structuredContent["error"], "invalid adql")
        r2 = self.V.archive_search(archive="gaia", adql="SELECT 1; SELECT 2")
        self.assertEqual(r2.structuredContent["error"], "invalid adql")

    def test_cone_search_and_unknown_archive(self):
        r_bad = self.V.archive_search(archive="nope")
        self.assertEqual(r_bad.structuredContent["error"], "unknown archive")

        with mock.patch.object(
            requests, "get", lambda *a, **k: _FakeResp("source_id,ra,dec\n100,10.68,41.27\n")
        ):
            r = self.V.archive_search(archive="gaia", ra=10.68, dec=41.27, radius_deg=0.05, limit=5)
        self.assertEqual(r.structuredContent["shown"], 1)
        self.assertEqual(r.structuredContent["columns"], ["source_id", "ra", "dec"])

    def test_votable_query_status_error_raises(self):
        err_vot = '<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3"><RESOURCE><INFO name="QUERY_STATUS" value="ERROR">Unsupported format: csv</INFO></RESOURCE></VOTABLE>'
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(err_vot, "text/xml")):
            r = self.V.archive_search(archive="heasarc", ra=10.68, dec=41.27)
        self.assertIn("Unsupported format", r.structuredContent["error"])

    def test_votable_binary_is_explicit_error(self):
        """VOTable BINARY は 0 件と誤認させず明示エラーにする（実測 2026-12-22）。"""
        vot = ('<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3"><RESOURCE><TABLE>'
               '<FIELD name="ra"/><DATA><BINARY><STREAM encoding="base64">AAAA</STREAM></BINARY></DATA>'
               '</TABLE></RESOURCE></VOTABLE>')
        with self.assertRaises(ValueError):
            self.V._parse_votable(vot)

    def test_network_error(self):
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r = self.V.archive_search(archive="gaia", ra=10.0, dec=20.0)
        self.assertIn("error", r.structuredContent)


if __name__ == "__main__":
    unittest.main()

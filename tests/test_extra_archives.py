"""補助アーカイブ（extra_archives.py）のオフライン回帰テスト。"""
import json
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, "src")


class _FakeResp:
    def __init__(self, payload, ctype="application/json", status=200):
        self.status_code = status
        self._payload = payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.headers = {"Content-Type": ctype}

    def json(self):
        return self._payload if not isinstance(self._payload, str) else json.loads(self._payload)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)  # type: ignore[arg-type]


class ExtraArchivesTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import extra_archives
        self.E = extra_archives
        extra_archives.extra_archives.cache_clear()

    def test_gfz_kp(self):
        payload = {"datetime": ["2026-12-01T00:00:00Z", "2026-12-01T03:00:00Z"], "Kp": [0.333, 1.0]}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.E.extra_archives(source="gfz_kp", index="Kp", limit=2)
        self.assertEqual(r.structuredContent["total"], 2)
        self.assertIn("0.333", r.content[0].text)

    def test_gfz_default_window_is_recent(self):
        """既定窓が固定日でなく直近 2 日になること（実測 2026-12-22: 2026-12-01 固定だった）。"""
        import datetime as _dt
        now = _dt.datetime.now(_dt.timezone.utc)
        st, en = self.E._gfz_default_window()
        self.assertEqual(en[:10], now.strftime("%Y-%m-%d"))
        self.assertEqual(st[:10], (now - _dt.timedelta(days=2)).strftime("%Y-%m-%d"))
        payload = {"datetime": [en], "Kp": [1.5]}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.E.extra_archives(source="gfz_kp", limit=1)
        self.assertEqual(r.structuredContent["total"], 1)

    def test_gfz_unknown_index_is_error_not_silent_kp(self):
        """未知の指数は黙って Kp にせずエラー結果にする（大小文字は正規名へ寄せる）。"""
        with mock.patch.object(requests, "get") as m:
            r = self.E.extra_archives(source="gfz_kp", index="XYZ", limit=2)
        self.assertEqual(r.structuredContent["error"], "unknown index")
        self.assertEqual(m.call_count, 0)
        payload = {"datetime": ["2026-12-24T00:00:00Z"], "Hp30": [1.0]}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r2 = self.E.extra_archives(source="gfz_kp", index="hp30", limit=1)
        self.assertEqual(r2.structuredContent["index"], "Hp30")

    def test_sdss_and_sql_guard(self):
        bad = self.E.extra_archives(source="sdss", query="DROP TABLE PhotoObj")
        self.assertEqual(bad.structuredContent["error"], "invalid sql")
        payload = [{"TableName": "Table1", "Rows": [{"objid": 123, "ra": 10.0, "dec": 0.0}]}]
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.E.extra_archives(source="sdss", limit=1)
        self.assertEqual(r.structuredContent["shown"], 1)

    def test_psa_and_vespa_csv(self):
        csv_text = "table_name\nsoir.epn_core\nnomad.epn_core\n"
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(csv_text, ctype="text/csv")):
            r1 = self.E.extra_archives(source="vespa", limit=2)
            r2 = self.E.extra_archives(source="psa", query="mars", limit=2)
        self.assertEqual(r1.structuredContent["shown"], 2)
        self.assertEqual(r2.structuredContent["shown"], 2)


if __name__ == "__main__":
    unittest.main()

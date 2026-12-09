"""JAXA 施設公開ページの 403 耐性（UA 変更・ブラウザ風ヘッダ 1 回再試行・WAF 警告）と launch.py 小修正の回帰テスト。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

SAMPLE_FANFUN = """<ul><li><div>
  <span data-icn-color="03">増田</span>
  <time datetime="2026-12-19">2026年12月19日（土）</time>
  <a href="https://track.sfo.jaxa.jp/info/2026/masuda_1219.html">増田宇宙通信所 施設一般公開・星空観望会2026</a>
</div></li></ul>"""


class _Resp:
    def __init__(self, status_code=200, text="", json_data=None, headers=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data
        self.headers = headers or {}
        self.encoding = "utf-8"

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code} Client Error")
            err.response = self  # type: ignore[assignment]
            raise err


class Jaxa403AndLaunchFixesTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import calendar_store, space_calendar
        self.store = calendar_store
        self.sc = space_calendar
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_store = calendar_store.STORE_PATH
        calendar_store.STORE_PATH = os.path.join(self._tmp.name, "cal.json")

    def tearDown(self):
        self.store.STORE_PATH = self._orig_store
        self._tmp.cleanup()

    def test_default_ua_does_not_claim_curl(self):
        """既定 UA は curl/ を名乗らない。"""
        self.assertNotIn("curl/", self.sc.UA["User-Agent"].lower())

    def test_get_html_retries_once_with_browser_headers_on_403(self):
        """初回 403 のときだけブラウザ風ヘッダで 1 回再試行して復旧できる。"""
        seen_headers = []

        def fake_get(url, headers=None, **kw):
            seen_headers.append(dict(headers or {}))
            if len(seen_headers) == 1:
                return _Resp(403, text="Forbidden")
            return _Resp(200, text=SAMPLE_FANFUN)

        with mock.patch.object(requests, "get", fake_get):
            recs = self.sc._jaxa_fanfun_visit()
        self.assertEqual(len(seen_headers), 2)
        self.assertIn("space-finder-mcp", seen_headers[0]["User-Agent"])
        self.assertIn("Mozilla/5.0", seen_headers[1]["User-Agent"])
        self.assertIn("Accept-Language", seen_headers[1])
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["venue"], "増田")

    def test_jaxa_persistent_403_reports_waf_hint(self):
        """再試行しても 403 のときは WAF/IP 制限の可能性を短い警告文で返す。"""
        with mock.patch.object(requests, "get", lambda url, **kw: _Resp(403, text="Forbidden")):
            warn = self.sc._jaxa_public_events(9.0)
        self.assertIsNotNone(warn)
        self.assertIn("HTTP 403", warn or "")
        self.assertIn("WAF", warn or "")
        meta = self.store.source_meta("jaxa_public:v1")
        self.assertFalse(meta["complete"])

    def test_ll2_headers_accepts_api_key_alias(self):
        """LL2_API_TOKEN だけでなく LL2_API_KEY も認証トークンとして受け付ける。"""
        from space_finder_mcp import launch
        with mock.patch.dict(os.environ, {"LL2_API_KEY": "alias-token"}, clear=False):
            os.environ.pop("LL2_API_TOKEN", None)
            os.environ.pop("THESPACEDEVS_API_TOKEN", None)
            hdrs = launch.ll2_headers()
        self.assertEqual(hdrs.get("Authorization"), "Token alias-token")

    def test_non_string_status_does_not_raise_in_country_launches(self):
        """china_launches / russia_launches に非文字列 status を渡しても例外を外へ漏らさない。"""
        from space_finder_mcp import launch
        launch.china_launches.cache_clear()
        launch.russia_launches.cache_clear()
        fake_rows = [{"name": "Test", "window_start": "2026-12-10T00:00:00Z",
                      "status": {"name": "Go for Launch"},
                      "pad": {"location": {"name": "Jiuquan", "country_code": "CHN"}},
                      "launch_service_provider": {"name": "CASC"}}]
        fake_res = {"source": "ll2", "rows": fake_rows, "notice": ""}
        with mock.patch.object(launch, "_fetch_upcoming_pool", return_value=fake_res):
            r1 = launch.china_launches(limit=5, status=99999)  # type: ignore[arg-type]
            r2 = launch.russia_launches(limit=5, status=True)  # type: ignore[arg-type]
        self.assertIsNotNone(r1.structuredContent)
        self.assertIsNotNone(r2.structuredContent)


if __name__ == "__main__":
    unittest.main()

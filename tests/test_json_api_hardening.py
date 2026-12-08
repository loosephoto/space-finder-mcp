"""JSON 処理の堅牢化と API 呼び出し障壁解消の回帰テスト。"""
from __future__ import annotations

import datetime
import email.utils
import time
import unittest
from unittest import mock

import requests

from space_finder_mcp import (
    calendar_store,
    csa,
    exoplanet,
    input_utils,
    jaxa,
    jsonio,
    nasa,
    nasa_budget,
    oscar,
    swpc,
)


class _BomResp:
    def __init__(self, text: str, status_code: int = 200, headers: dict | None = None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        import json
        return json.loads(self.text)


class JsonioSurrogateTest(unittest.TestCase):
    def test_lone_surrogate_is_replaced_in_values_and_keys(self):
        raw = {"k\ud800": "abc\ud83dxyz", "ok": "日本語🚀"}
        clean = jsonio.to_json(raw)
        self.assertEqual(clean, {"k\ufffd": "abc\ufffdxyz", "ok": "日本語🚀"})
        self.assertTrue(jsonio.is_json_native(clean))
        self.assertFalse(jsonio.is_json_native({"a": "x\ud800y"}))
        self.assertFalse(jsonio.is_json_native({"k\ud800": 1}))


class BomAndJsonDefenseTest(unittest.TestCase):
    def test_json_object_and_array_rescue_utf8_bom(self):
        resp_obj = _BomResp('\ufeff{"ok": true, "n": 1}')
        resp_arr = _BomResp('\ufeff[1, 2, 3]')
        self.assertEqual(input_utils.json_object(resp_obj), {"ok": True, "n": 1})
        self.assertEqual(input_utils.json_array(resp_arr), [1, 2, 3])
        self.assertEqual(input_utils.json_object(_BomResp("<html>502</html>")), {})
        self.assertEqual(input_utils.json_array(_BomResp("<html>502</html>")), [])

    def test_csa_and_jaxa_and_oscar_and_swpc_convert_bad_json_to_request_exception(self):
        html_resp = _BomResp("<html><body>maintenance</body></html>", status_code=200)
        with mock.patch.object(csa._session, "get", return_value=html_resp):
            res = csa.csa_dataset_search.__wrapped__("radarsat", 5)
        self.assertIn("error", res.structuredContent)

        with mock.patch("requests.get", return_value=html_resp):
            with self.assertRaises(requests.RequestException):
                jaxa._get_json("https://example.invalid/catalog.json")
            with self.assertRaises(requests.RequestException):
                oscar._fetch_page(1)
            with self.assertRaises(requests.RequestException):
                swpc._get_json("/products/noaa-scales.json")

        with mock.patch("requests.get", return_value=_BomResp('\ufeff[{"pl_name":"Kepler-22 b"}]')):
            data, err = exoplanet._tap("SELECT 1")
        self.assertIsNone(err)
        self.assertEqual(data, [{"pl_name": "Kepler-22 b"}])


class NasaApiAndBudgetTest(unittest.TestCase):
    def test_nasa_get_sends_user_agent_and_tuple_timeout_and_rescues_bom(self):
        captured = {}

        def fake_get(url, params=None, headers=None, timeout=None):
            captured["headers"] = headers
            captured["timeout"] = timeout
            return _BomResp('\ufeff{"title": "M31"}', headers={"X-RateLimit-Remaining": "25"})

        with mock.patch("requests.get", side_effect=fake_get), \
                mock.patch.object(nasa_budget, "check", return_value=(True, 0.0, 0)), \
                mock.patch.object(nasa_budget, "record"):
            data = nasa._get("planetary/apod", "TEST_KEY")
        self.assertEqual(data, {"title": "M31"})
        self.assertIsInstance(captured["timeout"], tuple)
        self.assertIn("User-Agent", captured["headers"])

    def test_nasa_budget_parses_http_date_retry_after_and_case_insensitive_headers(self):
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=120)
        http_date = email.utils.format_datetime(future, usegmt=True)
        key = f"test-http-date-{time.time()}"
        wait = nasa_budget.note_429(key, http_date)
        self.assertGreater(wait, 90.0)
        self.assertLessEqual(wait, 130.0)

        key2 = f"test-lower-hdr-{time.time()}"
        nasa_budget.note_response_headers(key2, {"x-ratelimit-remaining": "0", "retry-after": "45"})
        ok, rem_wait, _used = nasa_budget.check(key2)
        self.assertFalse(ok)
        self.assertGreater(rem_wait, 30.0)

    def test_nasa_budget_redact_masks_api_key_and_bearer(self):
        s = "GET https://api.nasa.gov/x?api_key=SECRET123 Authorization: Bearer abcdefgh123456"
        out = nasa_budget.redact(s)
        self.assertNotIn("SECRET123", out)
        self.assertNotIn("abcdefgh123456", out)
        self.assertIn("api_key=***", out)
        self.assertIn("Bearer ***", out)

    def test_calendar_store_reads_bom_file(self):
        import os
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp(prefix="sf-cal-bom-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        path = os.path.join(tmp, "calendar.json")
        with open(path, "wb") as fh:
            fh.write(b'\xef\xbb\xbf{"version": 1, "sources": {}, "events": {}, "kv": {}}')
        with mock.patch.object(calendar_store, "STORE_PATH", path):
            data = calendar_store.load()
        self.assertEqual(data["version"], calendar_store.STORE_VERSION)


if __name__ == "__main__":
    unittest.main()

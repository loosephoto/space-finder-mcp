"""Launch Library 2 の429対策（共通フェッチ・永続キャッシュ・RLLフォールバック・認証ヘッダ）のテスト。"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import requests

from space_finder_mcp import launch


class _FakeResp:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


_SAMPLE_LL2 = {
    "results": [
        {
            "name": "Falcon 9 Block 5 | Starlink",
            "window_start": "2026-12-10T12:00:00Z",
            "status": {"name": "Go for Launch"},
            "pad": {"location": {"name": "Cape Canaveral, USA"}, "country": {"alpha_2_code": "US", "name": "USA"}},
            "rocket": {"configuration": {"name": "Falcon 9 Block 5"}},
            "launch_service_provider": {"name": "SpaceX"},
            "mission": {"description": "Starlink batch."},
        },
        {
            "name": "Long March 12 | SatNet",
            "window_start": "2026-12-11T05:00:00Z",
            "status": {"name": "Go for Launch"},
            "pad": {"location": {"name": "Wenchang, China"}, "country": {"alpha_2_code": "CN", "name": "China"}},
            "rocket": {"configuration": {"name": "Long March 12"}},
            "launch_service_provider": {"name": "CASC"},
            "mission": {"description": "Chinese LEO constellation."},
        },
        {
            "name": "Soyuz 2.1b | Progress MS-36",
            "window_start": "2026-12-12T08:00:00Z",
            "status": {"name": "To Be Determined"},
            "pad": {"location": {"name": "Baikonur Cosmodrome, Kazakhstan"}, "country": {"alpha_2_code": "KZ"}},
            "rocket": {"configuration": {"name": "Soyuz 2.1b"}},
            "launch_service_provider": {"name": "Roscosmos"},
            "mission": {"description": "ISS cargo resupply."},
        },
    ]
}

_SAMPLE_RLL = {
    "result": [
        {
            "name": "SatNet LEO",
            "t0": "2026-12-14T07:25Z",
            "vehicle": {"name": "Long March 12"},
            "provider": {"name": "CASC"},
            "pad": {"name": "LC-2", "location": {"name": "Wenchang", "country": "China"}},
            "launch_description": "Chinese satellite launch.",
        },
        {
            "name": "NROL-53",
            "t0": "2026-12-15T14:00Z",
            "vehicle": {"name": "Falcon 9"},
            "provider": {"name": "SpaceX"},
            "pad": {"name": "SLC-40", "location": {"name": "Cape Canaveral", "country": "United States"}},
            "launch_description": "US national security mission.",
        },
    ]
}


class Ll2ResilienceTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_cache_root = launch.CACHE_ROOT
        launch.CACHE_ROOT = self._tmpdir.name
        launch._STATE_LOADED = False
        launch.reset_blocked()
        launch.clear_ll2_cache(include_disk=True)
        launch.upcoming_launches.cache_clear()
        launch.china_launches.cache_clear()
        launch.russia_launches.cache_clear()

    def tearDown(self):
        launch.reset_blocked()
        launch.clear_ll2_cache(include_disk=True)
        launch.CACHE_ROOT = self._orig_cache_root
        launch._STATE_LOADED = False
        self._tmpdir.cleanup()

    def test_shared_pool_serves_all_three_tools_with_single_http_call(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            return _FakeResp(200, _SAMPLE_LL2)

        with mock.patch("requests.get", side_effect=fake_get):
            r_all = launch.upcoming_launches(limit=5)
            r_cn = launch.china_launches(limit=5)
            r_ru = launch.russia_launches(limit=5)

        self.assertEqual(len(calls), 1)
        self.assertIn("User-Agent", calls[0][1]["headers"])
        self.assertEqual(r_all.structuredContent["shown"], 3)
        self.assertEqual(r_cn.structuredContent["shown"], 1)
        self.assertIn("Long March 12", r_cn.structuredContent["results"][0]["name"])
        self.assertEqual(r_ru.structuredContent["shown"], 1)
        self.assertIn("Soyuz 2.1b", r_ru.structuredContent["results"][0]["name"])

    def test_disk_cache_and_stale_if_error_on_429(self):
        with mock.patch("requests.get", return_value=_FakeResp(200, _SAMPLE_LL2)) as m_get:
            r1 = launch.upcoming_launches(limit=5)
            self.assertEqual(r1.structuredContent["shown"], 3)
            self.assertEqual(m_get.call_count, 1)

        # メモリキャッシュを消してもディスクキャッシュから HTTP 0 回で返る
        launch.upcoming_launches.cache_clear()
        with mock.patch("requests.get", side_effect=AssertionError("should use disk cache")):
            r2 = launch.upcoming_launches(limit=5)
            self.assertEqual(r2.structuredContent["shown"], 3)

        # ディスクキャッシュを期限切れにし、LL2 が 429 を返したら stale キャッシュを返す
        cache_path = launch._upcoming_cache_path()
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["ts"] = time.time() - (launch.LL2_CACHE_TTL + 60)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        launch.upcoming_launches.cache_clear()

        with mock.patch("requests.get", return_value=_FakeResp(429, {"detail": "throttled"}, {"Retry-After": "120"})):
            r3 = launch.upcoming_launches(limit=5)
        self.assertTrue(r3.structuredContent.get("stale_cache"))
        self.assertEqual(r3.structuredContent["shown"], 3)
        self.assertGreater(launch.blocked_left(), 0)

    def test_rll_fallback_when_ll2_429_and_no_cache(self):
        launch.note_429("120")
        seen_urls = []

        def fake_get(url, **kwargs):
            seen_urls.append(url)
            if "rocketlaunch.live" in url:
                return _FakeResp(200, _SAMPLE_RLL)
            raise AssertionError(f"LL2 must not be called while blocked: {url}")

        with mock.patch("requests.get", side_effect=fake_get):
            r_all = launch.upcoming_launches(limit=5)
            r_cn = launch.china_launches(limit=5)

        self.assertEqual(len(seen_urls), 1)  # RLL もメモリキャッシュで共有される
        self.assertIn("rocketlaunch.live", seen_urls[0])
        self.assertTrue(r_all.structuredContent.get("fallback"))
        self.assertEqual(r_all.structuredContent["source"], "rocketlaunch.live")
        self.assertEqual(r_all.structuredContent["shown"], 2)
        self.assertIn("Data by RocketLaunch.Live", r_all.content[0].text)
        self.assertEqual(r_cn.structuredContent["shown"], 1)
        self.assertIn("Long March 12", r_cn.structuredContent["results"][0]["name"])

    def test_rll_fallback_failure_returns_ll2_retry_after_error(self):
        launch.note_429("104")
        with mock.patch("requests.get", side_effect=requests.ConnectionError("offline")):
            r = launch.upcoming_launches(limit=5)
        self.assertIn("error", r.structuredContent)
        self.assertIn("Retry-After", r.structuredContent["error"])

    def test_ll2_headers_token_and_http_date_retry_after(self):
        with mock.patch.dict(os.environ, {"LL2_API_TOKEN": "secret-token-123"}, clear=False):
            hdrs = launch.ll2_headers()
        self.assertEqual(hdrs.get("Authorization"), "Token secret-token-123")
        self.assertIn("space-finder-mcp", hdrs.get("User-Agent", ""))

        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=90)
        http_date = email.utils.format_datetime(future)
        launch.note_429(http_date)
        left = launch.blocked_left()
        self.assertGreater(left, 60.0)
        self.assertLessEqual(left, 95.0)
        self.assertTrue(os.path.exists(launch._state_path()))

    def test_space_calendar_falls_back_to_rll_on_ll2_429_and_replaces_on_recovery(self):
        from space_finder_mcp import calendar_store as store
        from space_finder_mcp import space_calendar as cal

        old_store_path = store.STORE_PATH
        store.STORE_PATH = os.path.join(self._tmpdir.name, "calendar.json")
        try:
            # 1) LL2 が 429 遮断中でも RLL から 2026-12 の打ち上げを仮補完する
            launch.note_429("120")

            def fake_get_blocked(url, **kwargs):
                if "rocketlaunch.live" in url:
                    return _FakeResp(200, _SAMPLE_RLL)
                if "thespacedevs.com" in url:
                    raise AssertionError("LL2 must not be called while blocked")
                raise requests.ConnectionError("offline other source")

            with mock.patch("requests.get", side_effect=fake_get_blocked):
                warnings = cal._ensure_coverage(2026, 12, 9.0)

            launches = store.records(kinds=["launch"])
            self.assertEqual(len(launches), 2)
            self.assertTrue(all(r["key"].startswith("rll:") for r in launches))
            self.assertTrue(all(r["solid"] for r in launches))
            self.assertEqual(launches[0]["start_utc"], "2026-12-14T07:25:00Z")
            self.assertFalse(store.source_is_fresh("ll2:2026-12", store.TTL_LAUNCH_CURRENT, window="ll2:2026-12"))
            self.assertTrue(any("RocketLaunch.Live" in w for w in warnings))

            # 2) LL2 復旧後は rll: 仮レコードが掃除され LL2 正式データに置き換わる
            launch.reset_blocked()

            def fake_get_recovered(url, **kwargs):
                if "thespacedevs.com" in url:
                    return _FakeResp(200, {
                        "results": [
                            {
                                "id": "ll2-dec-1",
                                "name": "Falcon 9 | Official LL2 Mission",
                                "window_start": "2026-12-20T10:00:00Z",
                                "net_precision": {"name": "Minute"},
                                "status": {"name": "Go for Launch"},
                                "pad": {"location": {"name": "Cape Canaveral"}},
                                "rocket": {"configuration": {"name": "Falcon 9"}},
                            }
                        ]
                    })
                raise requests.ConnectionError("offline other source")

            with mock.patch("requests.get", side_effect=fake_get_recovered):
                cal._ensure_coverage(2026, 12, 9.0)

            launches_after = store.records(kinds=["launch"])
            self.assertEqual(len(launches_after), 1)
            self.assertEqual(launches_after[0]["key"], "ll2:ll2-dec-1")
            self.assertTrue(store.source_is_fresh("ll2:2026-12", store.TTL_LAUNCH_CURRENT, window="ll2:2026-12"))
        finally:
            store.STORE_PATH = old_store_path


if __name__ == "__main__":
    unittest.main()

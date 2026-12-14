"""外部 API の非 dict / 非配列 / 非 JSON 応答防御と error_brief の回帰テスト。"""
from __future__ import annotations

import unittest
from unittest import mock

import requests

from space_finder_mcp import (
    copernicus,
    dlr,
    inpe,
    input_utils,
    launch,
    media,
    planetary_rover,
    qzss,
    ssd,
    stac_search,
    swpc,
    uk_datahub,
    wikidata_lookup,
)


class _DummyResp:
    """HTTP 200 でも壊れた JSON や非 dict/非 list を返すモック応答。"""

    def __init__(self, payload=None, *, raise_json=False, status_code=200):
        self._payload = payload
        self._raise_json = raise_json
        self.status_code = status_code
        self.headers = {}

    def raise_for_status(self):
        return None

    def json(self):
        if self._raise_json:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


class JsonArrayTests(unittest.TestCase):
    def test_json_array_handles_list_nonlist_and_invalid_json(self):
        self.assertEqual(input_utils.json_array(_DummyResp([1, 2])), [1, 2])
        self.assertEqual(input_utils.json_array(_DummyResp({"a": 1})), [])
        self.assertEqual(input_utils.json_array(_DummyResp(None)), [])
        self.assertEqual(input_utils.json_array(_DummyResp(raise_json=True)), [])
        self.assertEqual(
            input_utils.json_array(_DummyResp({"a": 1}), default=["fallback"]),
            ["fallback"],
        )


class DefensiveJsonParsingTests(unittest.TestCase):
    def test_launch_handles_html_or_null_results_without_raising(self):
        # ディスクキャッシュ（ll2_upcoming.json・TTL 30 分）が温かいと requests.get を
        # 差し替えても実データが返り、「壊れた応答を防御している」ことを検証できない
        # （他のゲートや実利用の直後は 30 分間この状態になる）。置き場を一時領域へ。
        import tempfile
        saved_root = launch.CACHE_ROOT
        tmp = tempfile.TemporaryDirectory()
        launch.CACHE_ROOT = tmp.name
        try:
            self._launch_bad_responses()
        finally:
            launch.CACHE_ROOT = saved_root
            tmp.cleanup()

    def _launch_bad_responses(self):
        launch.upcoming_launches.cache_clear()
        launch.china_launches.cache_clear()
        launch.russia_launches.cache_clear()
        launch.clear_ll2_cache(include_disk=False)          # メモリ側の共有キャッシュも捨てる
        for resp in (_DummyResp(raise_json=True), _DummyResp(None), _DummyResp({"results": None})):
            with mock.patch("requests.get", return_value=resp):
                r1 = launch.upcoming_launches(limit=5)
                self.assertEqual(r1.structuredContent["total"], 0)
                launch.upcoming_launches.cache_clear()
                r2 = launch.china_launches(limit=5)
                self.assertEqual(r2.structuredContent["total"], 0)
                launch.china_launches.cache_clear()
                r3 = launch.russia_launches(limit=5)
                self.assertEqual(r3.structuredContent["total"], 0)
                launch.russia_launches.cache_clear()

    def test_stac_collections_handle_non_dict_json(self):
        for mod, fn in (
            (inpe, inpe.inpe_collections),
            (stac_search, stac_search.stac_collections),
            (uk_datahub, uk_datahub.uk_stac_collections),
            (dlr, dlr.dlr_collections),
            (copernicus, copernicus.copernicus_collections),
        ):
            if hasattr(fn, "cache_clear"):
                fn.cache_clear()
            for resp in (_DummyResp(raise_json=True), _DummyResp({"collections": None}), _DummyResp([])):
                with mock.patch("requests.get", return_value=resp):
                    res = fn()
                    self.assertIsInstance(res.structuredContent, dict)
                    if hasattr(fn, "cache_clear"):
                        fn.cache_clear()

    def test_wikidata_and_mmgis_and_media_handle_malformed_json(self):
        with mock.patch("requests.get", return_value=_DummyResp(raise_json=True)):
            r_wd = wikidata_lookup.reverse_lookup(category="spacecraft", limit=3)
            self.assertEqual(r_wd.structuredContent["total"], 0)
            self.assertIsNone(wikidata_lookup._resolve_country("Japan"))
            self.assertIsNone(planetary_rover._mmgis_waypoint("msl"))
            self.assertEqual(planetary_rover._mmgis_route("msl"), [])
            media._asset_hrefs.cache_clear()
            self.assertEqual(media._asset_hrefs("PIA00001"), [])

        with mock.patch("requests.get", return_value=_DummyResp({"features": []})):
            self.assertIsNone(planetary_rover._mmgis_waypoint("msl"))


class ContentErrorBriefTests(unittest.TestCase):
    def test_no_urllib3_pool_repr_in_content_errors(self):
        noisy = requests.ConnectionError(
            "HTTPSConnectionPool(host='example.nasa.gov', port=443): "
            "Max retries exceeded with url: /api (Caused by NewConnectionError)"
        )
        with mock.patch("requests.get", side_effect=noisy):
            _, qerr = qzss._fetch("test")
            self.assertNotIn("HTTPSConnectionPool", qerr)

        with mock.patch.object(ssd, "_get_json", side_effect=noisy):
            r_fb = ssd.fireball_reports(limit=5)
            self.assertNotIn("HTTPSConnectionPool", r_fb.content[0].text)
            r_cad = ssd.neo_close_approach(days=7, limit=5)
            self.assertNotIn("HTTPSConnectionPool", r_cad.content[0].text)
            r_sen = ssd.impact_risk(limit=5)
            self.assertNotIn("HTTPSConnectionPool", r_sen.content[0].text)

        with mock.patch.object(swpc, "fetch_all", side_effect=noisy):
            r_sw = swpc.space_weather_now()
            self.assertNotIn("HTTPSConnectionPool", r_sw.content[0].text)
        with mock.patch.object(swpc, "fetch_forecast", side_effect=noisy):
            r_fc = swpc.space_weather_forecast()
            self.assertNotIn("HTTPSConnectionPool", r_fc.content[0].text)


if __name__ == "__main__":
    unittest.main()

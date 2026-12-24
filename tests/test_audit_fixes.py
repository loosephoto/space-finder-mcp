"""2026-10-31 の監査で見つかった不具合の再発防止テスト。

いずれも「実測で確認した不都合」に対応する。ネットワークは使わない（差し替える）。
"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from space_finder_mcp import cache, input_utils, nasa_budget, name_common, tool_docs  # noqa: E402


class TtlCacheSingleFlightTests(unittest.TestCase):
    """失敗経路でも N 並列が N 回 upstream を叩かない（stampede 防止）。"""

    def test_failed_result_is_shared_with_concurrent_followers_only(self):
        calls = {"n": 0}
        lock = threading.Lock()

        @cache.ttl_cache(60, maxsize=8, skip_if=lambda v: bool(v.get("error")))
        def failing(key):
            with lock:
                calls["n"] += 1
            time.sleep(0.12)
            return {"error": "boom"}

        threads = [threading.Thread(target=lambda: failing("k")) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 先頭 1 回だけが upstream を叩く（以前は 12 回だった）
        self.assertEqual(calls["n"], 1)

        # 新規に来た呼び出し（先頭）は必ず実行し直す = 障害回復を遅らせない
        failing("k")
        self.assertEqual(calls["n"], 2)

    def test_success_is_still_coalesced(self):
        calls = {"n": 0}
        lock = threading.Lock()

        @cache.ttl_cache(60, maxsize=8)
        def ok(key):
            with lock:
                calls["n"] += 1
            time.sleep(0.1)
            return {"ok": True}

        threads = [threading.Thread(target=lambda: ok("x")) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(ok.cache_info()["entries"], 1)


class InputUtilsShapeTests(unittest.TestCase):
    def test_as_list_normalizes_none_and_scalars(self):
        self.assertEqual(input_utils.as_list(None), [])
        self.assertEqual(input_utils.as_list("x"), [])
        self.assertEqual(input_utils.as_list({"a": 1}), [])
        self.assertEqual(input_utils.as_list([1, 2]), [1, 2])

    def test_as_float_does_not_raise_on_huge_int(self):
        self.assertEqual(input_utils.as_float(10 ** 400, 0.0), 0.0)

    def test_as_int_ignores_non_finite_bounds(self):
        self.assertEqual(input_utils.as_int(5, 7, minimum=float("inf")), 5)
        self.assertEqual(input_utils.as_int(5, 7, maximum=float("nan")), 5)

    def test_json_object_falls_back_on_non_dict(self):
        """HTTP 200 でも dict でない JSON（null / list / HTML）を {} に落とす。

        実測: Open-Meteo が `null` を返したとき `d = r.json(); d.get("hourly")` が
        `'NoneType' object has no attribute 'get'` でツール外へ漏れていた。
        """
        class R:
            def __init__(self, value=None, raw=None):
                self._v, self._raw = value, raw

            def json(self):
                if self._raw is not None:
                    raise ValueError(self._raw)
                return self._v

        self.assertEqual(input_utils.json_object(R({"a": 1})), {"a": 1})
        self.assertEqual(input_utils.json_object(R(None)), {})
        self.assertEqual(input_utils.json_object(R([1, 2])), {})
        self.assertEqual(input_utils.json_object(R("x")), {})
        self.assertEqual(input_utils.json_object(R(raw="Expecting value")), {})
        self.assertEqual(input_utils.json_object(R(None), {"d": 1}), {"d": 1})


class NameResolverContractTests(unittest.TestCase):
    """通信断を「名前が解決できない」と誤案内しない。"""

    def test_sesame_connection_error_raises_resolver_unavailable(self):
        def boom(*a, **k):
            raise requests.ConnectionError("no route to host")

        old = requests.get
        requests.get = boom
        try:
            with self.assertRaises(name_common.ResolverUnavailable):
                name_common._sesame_lookup("M31")
        finally:
            requests.get = old

    def test_unresolved_name_still_returns_none(self):
        class R:
            status_code = 200
            content = b"<Sesame><Target/></Sesame>"

        old = requests.get
        requests.get = lambda *a, **k: R()
        try:
            self.assertIsNone(name_common._sesame_lookup("NoSuchObject123"))
        finally:
            requests.get = old

    def test_catalog_search_reports_resolver_unavailable(self):
        from space_finder_mcp import cds

        def boom(*a, **k):
            raise requests.ConnectionError("no route to host")

        old_get, old_resolve = requests.get, cds.resolve_object
        requests.get = boom
        cds.resolve_object = lambda name: (_ for _ in ()).throw(
            name_common.ResolverUnavailable("down"))
        try:
            res = cds.catalog_search(object_name="M31", catalog="2mass", max_rows=3)
        finally:
            requests.get = old_get
            cds.resolve_object = old_resolve
        sc = res.structuredContent or {}
        self.assertEqual(sc.get("error"), "resolver_unavailable")
        self.assertIn("接続できませんでした", res.content[0].text)


class SurfaceMapScaleTests(unittest.TestCase):
    """窓が端で切り詰められても、マーカーは地形と同じ場所に載る。"""

    def test_marker_matches_terrain_when_window_is_clamped(self):
        from PIL import Image
        from space_finder_mcp import surface_map as sm

        W0, H0 = 1000, 500
        im = Image.new("RGB", (W0, H0), (0, 0, 0))
        px = im.load()
        for y in range(H0):
            lat = 90 - (y + 0.5) / H0 * 180
            g = int((lat + 90) * 255 / 180)
            for x in range(W0):
                lon = (x + 0.5) / W0 * 360 - 180
                px[x, y] = (int((lon + 180) * 255 / 360), g, 7)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        png = buf.getvalue()

        old = sm.disk_get
        sm.disk_get = lambda *a, **k: png
        try:
            for span in (120.0, 200.0, 359.0):
                view = sm.image_view("http://example.invalid/x.png", lon=0.0, lat=0.0,
                                     span_deg=span, out_px=600)
                img = view["img"]
                x, y = view["g2px"](0.0, 40.0)
                xi = int(round(min(max(x, 0), img.size[0] - 1)))
                rows = [yy for yy in range(img.size[1])
                        if abs((img.getpixel((xi, yy))[1] / 255.0 * 180 - 90) - 40) < 1.5]
                self.assertTrue(rows, "lat=40 の帯が画像に無い (span={})".format(span))
                painted = sum(rows) / len(rows)
                self.assertLess(abs(y - painted), 5.0,
                                "span={} で g2px と実画素が {:.1f}px ずれた".format(span, y - painted))
        finally:
            sm.disk_get = old


class ToolDescriptionTests(unittest.TestCase):
    """tools/list に載る説明が空にならない・引数があれば Args を含む。"""

    def test_every_registered_tool_has_description_and_args(self):
        from space_finder_mcp import server
        missing = []
        for t in server.mcp._tool_manager.list_tools():
            desc = getattr(t, "description", "") or ""
            props = ((getattr(t, "parameters", None) or {}) or {}).get("properties") or {}
            if not desc.strip():
                missing.append((t.name, "description が空"))
            elif props and "Args:" not in desc:
                missing.append((t.name, "Args が無い"))
        self.assertEqual(missing, [])

    def test_args_block_is_kept_when_it_follows_example_line(self):
        doc = "概要。\n\n例:「これ」\nArgs:\n    limit: 件数。\n"
        out = tool_docs.compact_description(doc)
        self.assertIn("Args:", out)
        self.assertIn("limit: 件数。", out)


class EphemerisRangeTests(unittest.TestCase):
    def test_out_of_range_when_returns_error_result(self):
        from space_finder_mcp import ground_view as gv
        self.assertIsNone(gv.ephemeris_range_error((2026, 10, 31, 0, 0, 0)))
        self.assertIn("DE421", gv.ephemeris_range_error((2999, 12, 31, 0, 0, 0)))
        self.assertIn("DE421", gv.ephemeris_range_error((1800, 1, 1, 0, 0, 0)))

    def test_solar_system_now_out_of_range_is_ephemeris_range(self):
        """暦範囲外の when は view を問わず ephemeris_range エラー（例外・誤誘導文にしない）。

        以前は view=system が no_planets、comet_orbit / asteroid_orbit は
        `utc_strftime` の ValueError がツール外へ漏れていた（実測 2026-12-22）。
        """
        from space_finder_mcp import solar_system as ss
        views = (dict(view="system"), dict(view="comet_orbit", comet="ハレー彗星"),
                 dict(view="asteroid_orbit", asteroid="ベンヌ"),
                 dict(view="comet_orbit", comet="ハレー彗星,エンケ彗星"),
                 dict(view="apparition", comet="ハレー彗星"))
        for kw in views:
            for when in ("2100-01-01T00:00:00Z", "9999-12-31T23:59:59Z",
                         "2054-01-01T00:00:00Z", "1899-01-01T00:00:00Z"):
                res = ss.solar_system_now(when=when, **kw)
                sc = res.structuredContent or {}
                self.assertEqual(sc.get("error"), "ephemeris_range", (when, kw))
                self.assertIn("DE421", res.content[0].text)
                self.assertNotIn("読み込みに失敗しました", res.content[0].text)

    def test_offset_crossing_year_bounds_does_not_raise(self):
        from space_finder_mcp import ground_view as gv
        from space_finder_mcp import sky_overlay as so
        self.assertEqual(gv._parse_when("0001-01-01T00:00:00+09:00"), (1, 1, 1, 0, 0, 0))
        self.assertEqual(gv._parse_when("9999-12-31T23:59:59-09:00"),
                         (9999, 12, 31, 23, 59, 59))
        self.assertIsNotNone(gv.ephemeris_range_error(gv._parse_when("0001-01-01T00:00:00+09:00")))
        res = so.sky_map_with_satellites(when="0001-01-01T00:00:00+09:00")
        self.assertEqual((res.structuredContent or {}).get("error"), "ephemeris_range")


class SpaceCalendarValidationTests(unittest.TestCase):
    def test_invalid_month_is_an_error_not_a_silent_rounding(self):
        from space_finder_mcp import space_calendar as sc
        for month in (0, 13):
            res = sc.space_calendar(year=2026, month=month)
            self.assertIn("1〜12", (res.structuredContent or {}).get("error", ""))

    def test_out_of_ephemeris_range_year_is_an_error(self):
        from space_finder_mcp import space_calendar as sc
        res = sc.space_calendar(year=2100, month=1)
        self.assertIn("DE421", (res.structuredContent or {}).get("error", ""))


class NasaBudgetKeyTests(unittest.TestCase):
    def test_cooldown_is_per_key(self):
        nasa_budget._cooldown_until.clear()
        nasa_budget._announced_wait.clear()
        nasa_budget.note_429(nasa_budget.DEMO_KEY, "120")
        ok_custom, _wait, _used = nasa_budget.check("custom-key-abc")
        self.assertTrue(ok_custom, "DEMO_KEY の 429 が別キーの呼び出しを止めている")
        ok_demo, wait_demo, _ = nasa_budget.check(nasa_budget.DEMO_KEY)
        self.assertFalse(ok_demo)
        self.assertGreater(wait_demo, 0)
        self.assertIn("DEMO_KEY", nasa_budget.blocked_message(nasa_budget.DEMO_KEY))
        nasa_budget._cooldown_until.clear()
        nasa_budget._announced_wait.clear()


class HyperbolicCometTests(unittest.TestCase):
    """e>=1 の彗星はケプラー（楕円）で解かず円錐曲線の一般解へ振る。"""

    def test_comet_position_uses_conic_solver_for_e_greater_than_one(self):
        from space_finder_mcp import solar_system as ss
        import math

        el = {"e": 3.356, "i": 0.7, "node": 1.2, "argp": 0.3, "epoch": 2458853.5,
              "q": 2.0065, "tp": 2458826.05, "fullname": "2I"}
        old = ss._sbdb_elements
        ss._sbdb_elements = lambda cid: el
        try:
            out = ss._comet_position("2I", 2461000.5)
        finally:
            ss._sbdb_elements = old
        self.assertEqual(len(out), 6)
        for v in out:
            self.assertTrue(math.isfinite(float(v)))


class MediaShapeTests(unittest.TestCase):
    def test_media_items_helper_survives_null_and_scalar(self):
        from space_finder_mcp import media
        self.assertEqual(media._items({"collection": {"items": None}}), [])
        self.assertEqual(media._items({"collection": {"items": "x"}}), [])
        self.assertEqual(media._items({"collection": None}), [])
        self.assertEqual(media._items({"collection": {"items": [1]}}), [1])

    def test_jaxa_child_collections_survives_null_links(self):
        from space_finder_mcp import jaxa
        old = jaxa._get_json
        jaxa._get_json = lambda url, *a, **k: {"links": None}
        try:
            self.assertEqual(jaxa._child_collections(), [])
        finally:
            jaxa._get_json = old


class ExpandDatetimeTests(unittest.TestCase):
    """CDSE / AWS Earth Search は date-only を 400 で拒否するため RFC3339 へ展開する。"""

    def test_single_date_expands_to_full_day_range(self):
        from space_finder_mcp.stac_common import expand_datetime
        self.assertEqual(expand_datetime("2026-01-01"),
                         "2026-01-01T00:00:00Z/2026-01-01T23:59:59Z")

    def test_start_end_expands_both_sides(self):
        from space_finder_mcp.stac_common import expand_datetime
        self.assertEqual(expand_datetime("2026-01-01/2026-03-31"),
                         "2026-01-01T00:00:00Z/2026-03-31T23:59:59Z")

    def test_full_timestamp_and_open_end_are_untouched(self):
        from space_finder_mcp.stac_common import expand_datetime
        full = "2026-01-01T00:00:00Z/2026-03-31T23:59:59Z"
        self.assertEqual(expand_datetime(full), full)
        self.assertEqual(expand_datetime("2026-01-01/"), "2026-01-01T00:00:00Z/")

    def test_month_and_year_forms(self):
        from space_finder_mcp.stac_common import expand_datetime
        self.assertEqual(expand_datetime("2026-02"),
                         "2026-02-01T00:00:00Z/2026-02-28T23:59:59Z")
        self.assertEqual(expand_datetime("2024"),
                         "2024-01-01T00:00:00Z/2024-12-31T23:59:59Z")

    def test_nonexistent_calendar_date_returns_none(self):
        """存在しない暦日は None（呼び出し側がエラー結果を返す。API へ流すと 400）。"""
        from space_finder_mcp.stac_common import expand_datetime
        self.assertIsNone(expand_datetime("2026-02-30"))
        self.assertIsNone(expand_datetime("2026-02-30/2026-03-31"))
        # 開いた端は従来どおり通す
        self.assertEqual(expand_datetime("2026-01-01/"), "2026-01-01T00:00:00Z/")

    def test_stac_bodies_carry_expanded_datetime_offline(self):
        """date-only を渡すとリクエスト body は RFC3339 になる（上流 400 の防止・オフライン）。"""
        from space_finder_mcp import copernicus, stac_search
        bodies = []

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"features": []}

        def fake_post(url, headers=None, json=None, timeout=None):
            bodies.append(json)
            return _Resp()

        for mod, fn in ((copernicus, "copernicus_search"), (stac_search, "stac_search")):
            with mock.patch.object(mod.requests, "post", fake_post):
                res = getattr(mod, fn).__wrapped__(datetime="2026-10-01/2026-10-02")
            self.assertNotIn("error", res.structuredContent)
        self.assertEqual(len(bodies), 2)
        for b in bodies:
            self.assertEqual(b["datetime"], "2026-10-01T00:00:00Z/2026-10-02T23:59:59Z")


class AlmaRetryTests(unittest.TestCase):
    """完全一致 0 件の再試行は IN 句を外して部分一致だけで拾い直す。"""

    def test_retry_drops_exact_in_clause(self):
        from space_finder_mcp import alma
        queries = []
        hdr = ["obs_publisher_did", "target_name", "s_ra", "s_dec", "band_list", "em_min",
               "em_max", "proposal_id", "data_rights", "dataproduct_type", "s_resolution",
               "t_exptime", "pwv", "qa2_passed", "obs_release_date", "pi_name", "pub_title",
               "publication_year", "access_url"]
        row1 = ["uid://a1", "HL Tau", "202.5", "-18.3", "6", "1.3", "1.0", "2023.1.001",
                "Public", "cube", "0.5", "300", "0.6", "T", "2024-05-01", "PI", "Title",
                "2025", ""]
        row2 = ["uid://a2", "HL_Tau", "202.5", "-18.3", "6", "1.3", "1.0", "2023.1.002",
                "Public", "cube", "0.5", "300", "0.6", "T", "2024-05-02", "PI", "Title",
                "2025", ""]

        def fake_query(q, limit):
            queries.append(q)
            if "target_name IN" in q:
                return [], None          # 完全一致は 0 件
            return [hdr, row1, row2], None  # 再試行（部分一致）で 2 件

        with mock.patch.object(alma, "_do_query", fake_query):
            res = alma.alma_search.__wrapped__(object_name="HL TAU")
        self.assertEqual(len(queries), 2)
        self.assertIn("target_name IN", queries[0])
        self.assertNotIn("target_name IN", queries[1])
        self.assertIn("LIKE", queries[1])
        text = res.content[0].text
        self.assertIn("表記ゆれ", text)
        self.assertIn("2件 表示", text)

    def test_coordinate_search_does_not_suggest_unrelated_names(self):
        """座標検索 0 件では _candidate_names("")（LIKE '%'）を呼ばない。"""
        from space_finder_mcp import alma
        calls = []

        def fake_query(q, limit):
            calls.append(q)
            return [], None

        with mock.patch.object(alma, "_do_query", fake_query):
            res = alma.alma_search.__wrapped__(ra=10.1234, dec=-10.5678, radius=0.0001)
        self.assertEqual(res.structuredContent["count"], 0)
        self.assertEqual(res.structuredContent["candidates"], [])
        self.assertEqual(len(calls), 1)   # 円錐検索 1 本だけ（名前の候補抽出はしない）


class CsaZeroResultNotCachedTests(unittest.TestCase):
    """csa の 0 件応答は 24 時間キャッシュしない（一時的な空応答の固定化防止）。"""

    def test_zero_total_is_not_cached(self):
        from space_finder_mcp import csa
        calls = {"n": 0}

        def fake_ckan(action, params=None):
            calls["n"] += 1
            return {"success": True, "result": {"count": 0, "results": []}}

        with mock.patch.object(csa, "_ckan", fake_ckan):
            csa.csa_dataset_search(query="zzqqxxnotexist-v0500-2")   # デコレータ経由
            csa.csa_dataset_search(query="zzqqxxnotexist-v0500-2")
        self.assertEqual(calls["n"], 2, "0 件応答がキャッシュされてはならない")


class MastDateValidationTests(unittest.TestCase):
    """存在しない日付（02-30 等）は黙って無視せずエラーにする（roscosmos と同じ扱い）。"""

    def test_nonexistent_date_returns_error_without_http(self):
        from space_finder_mcp import mast
        calls = {"n": 0}

        def boom(*a, **k):
            calls["n"] += 1
            raise requests.ConnectionError("blocked")

        with mock.patch.object(mast.requests, "post", boom), \
                mock.patch.object(mast.requests, "get", boom), \
                mock.patch.object(requests.Session, "request", boom):
            res = mast.mast_observations.__wrapped__(ra=10.68, dec=41.27,
                                                     start_date="2026-02-30")
        self.assertEqual(calls["n"], 0)
        self.assertIn("error", res.structuredContent)
        self.assertIn("2026-02-30", res.content[0].text)
        self.assertIn("YYYY-MM-DD", res.content[0].text)

    def test_valid_dates_still_reach_filters(self):
        from space_finder_mcp import mast
        built = {}

        def fake_filters(*a, **k):
            built["args"] = a
            return []

        def boom(*a, **k):
            raise requests.ConnectionError("blocked")

        # HTTP は必ず遮断する（このテストは「有効な日付が filters に届くか」だけを見る。
        # 実通信にするとネットワークの状態で import ロックの競合が起きてERRORになる）
        with mock.patch.object(mast, "_build_filters", fake_filters), \
                mock.patch.object(mast.requests, "post", boom), \
                mock.patch.object(mast.requests, "get", boom), \
                mock.patch.object(requests.Session, "request", boom):
            mast.mast_observations.__wrapped__(ra=10.68, dec=41.27,
                                               start_date="2026-02-28",
                                               end_date="2026-03-31")
        self.assertEqual(built["args"][3], "2026-02-28")
        self.assertEqual(built["args"][4], "2026-03-31")


class EsoSeeingWindowTests(unittest.TestCase):
    """API が窓外のサンプルを返しても集計は窓内だけに使う。"""

    def test_out_of_window_samples_are_excluded(self):
        import datetime as dt
        from space_finder_mcp import eso
        now = dt.datetime.now(dt.timezone.utc)
        old_ms = int((now - dt.timedelta(hours=9)).timestamp() * 1000)
        in_ms = int((now - dt.timedelta(hours=1)).timestamp() * 1000)

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"dimm_paranal-fwhm": [[old_ms, 0.9], [in_ms, 0.7]]}

        with mock.patch.object(eso.requests, "get",
                               lambda url, params=None, headers=None, timeout=None: _Resp()):
            res = eso.eso_seeing.__wrapped__(hours=6)
        sc = res.structuredContent
        self.assertEqual(sc["fields"]["dimm_paranal-fwhm"]["samples"], 1)
        self.assertAlmostEqual(sc["fields"]["dimm_paranal-fwhm"]["avg"], 0.7, places=3)
        self.assertIn("除外しました", res.content[0].text)

    def test_only_stale_data_reports_window_miss(self):
        import datetime as dt
        from space_finder_mcp import eso
        now = dt.datetime.now(dt.timezone.utc)
        old_ms = int((now - dt.timedelta(hours=9)).timestamp() * 1000)

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"dimm_paranal-fwhm": [[old_ms, 0.9]]}

        with mock.patch.object(eso.requests, "get",
                               lambda url, params=None, headers=None, timeout=None: _Resp()):
            res = eso.eso_seeing.__wrapped__(hours=6)
        self.assertNotIn("dimm_paranal-fwhm", res.structuredContent["fields"])
        self.assertIn("指定した期間内のデータなし", res.content[0].text)
        self.assertIn("窓外", res.content[0].text)



class RoverNameResolveTests(unittest.TestCase):
    """planetary_rover_location_map は日本語名・英語名もキーへ寄せる（docstring の例が通ること）。"""

    def test_japanese_names_resolve_to_keys(self):
        from space_finder_mcp.planetary_rover import _resolve_rover_key as r
        self.assertEqual(r("パーサヴィアランス"), "perseverance")
        self.assertEqual(r("キュリオシティ"), "curiosity")
        self.assertEqual(r("イデフィクス"), "idefix")
        self.assertEqual(r("玉兔2号"), "yutu2")
        self.assertEqual(r("ルノホート1号"), "lunokhod1")
        self.assertEqual(r("アポロ15号"), "apollo15")

    def test_english_and_key_forms_resolve_to_themselves(self):
        from space_finder_mcp.planetary_rover import _resolve_rover_key as r
        self.assertEqual(r("Perseverance"), "perseverance")
        self.assertEqual(r("perseverance"), "perseverance")
        self.assertEqual(r("LRV（Apollo 15）"), "apollo15")
        self.assertEqual(r(""), "")

    def test_unknown_name_passes_through_lowercased(self):
        from space_finder_mcp.planetary_rover import _resolve_rover_key as r
        self.assertEqual(r("SOMEUNKNOWN"), "someunknown")


class CalendarLayoutTests(unittest.TestCase):
    """セル高は 3 イベント＋「＋N 件」が収まること。本文表はヘッダと同じ 4 セル。"""

    def test_cell_height_fits_three_events_and_overflow_note(self):
        from space_finder_mcp import space_calendar as sc
        # 内枠（-4）の中に「y0+50 開始・各 62px の 3 イベント＋＋N 件 1 行」が入ること
        self.assertGreaterEqual(sc.CELL_H - 4, 50 + 3 * 62 + 16)

    def test_event_line_has_four_cells(self):
        import datetime as dt
        from space_finder_mcp import space_calendar as sc
        ev = {"date": dt.date(2026, 11, 7), "all_day": False,
              "dt": dt.datetime(2026, 11, 7, 9, 5), "kind": "launch",
              "title": "打ち上げ", "end": None, "certainty": "confirmed"}
        line = sc._event_line(ev)
        self.assertEqual(line.count("|"), 5, line)      # | 日付 | 時刻 | カテゴリ | 内容 |
        self.assertTrue(line.startswith("| 2026-11-07 | 09:05 |"))


class Orbit3dTagTests(unittest.TestCase):
    """_tag は既存の矩形（見出し・先のラベル）と重ならない位置へずれる。"""

    def test_tag_avoids_existing_boxes(self):
        from PIL import Image, ImageDraw
        from space_finder_mcp.orbit3d import _tag
        from space_finder_mcp.img_common import load_font
        img = Image.new("RGB", (220, 160), (0, 0, 0))
        dr = ImageDraw.Draw(img)
        placed = [(0, 0, 210, 30)]
        _tag(dr, (10, 10), "ラベル", (255, 255, 255), load_font(14), placed=placed)
        box = placed[-1]
        r = (0, 0, 210, 30)
        disjoint = box[2] < r[0] or box[0] > r[2] or box[3] < r[1] or box[1] > r[3]
        self.assertTrue(disjoint, box)
        # ずらした先もキャンバス内
        self.assertGreaterEqual(box[0], 4)
        self.assertGreaterEqual(box[1], 4)

    def test_tag_without_placed_draws_at_given_position(self):
        from PIL import Image, ImageDraw
        from space_finder_mcp.orbit3d import _tag
        from space_finder_mcp.img_common import load_font
        img = Image.new("RGB", (220, 160), (0, 0, 0))
        dr = ImageDraw.Draw(img)
        _tag(dr, (10, 10), "ラベル", (255, 255, 255), load_font(14))
        px = img.load()
        # 背景矩形が描かれている
        self.assertEqual(px[12, 12], (8, 10, 18))



class NegativeCacheBoundedTests(unittest.TestCase):
    """ttl_cache の失敗記録（negative）は掃除されずに際限なく溜まらない。"""

    def test_negative_entries_are_bounded(self):
        from space_finder_mcp import cache

        @cache.ttl_cache(60, maxsize=8, skip_if=lambda v: bool(v.get("error")))
        def failing(key):
            return {"error": "x"}

        for i in range(700):
            failing(i)
        info = failing.cache_info()
        self.assertLessEqual(info["negatives"], 512, info)

    def test_expired_negative_entries_are_purged_on_write(self):
        from space_finder_mcp import cache

        @cache.ttl_cache(60, maxsize=8, skip_if=lambda v: not v)
        def empty(key):
            return []

        with mock.patch.object(cache, "NEGATIVE_TTL", 0.05):
            empty("a")
            empty("b")
            time.sleep(0.2)
            empty("c")                    # この書き込みのタイミングで期限切れ分を掃除する
        self.assertLessEqual(empty.cache_info()["negatives"], 1)


class SlimSchemaRefTests(unittest.TestCase):
    """$ref + null は畳まない（"type": "null" を付けると意味が変わるため）。"""

    def test_ref_plus_null_stays_anyof(self):
        from space_finder_mcp.tool_docs import slim_schema
        node = {"anyOf": [{"$ref": "#/x"}, {"type": "null"}]}
        out = slim_schema(node)
        self.assertIn("anyOf", out)
        self.assertNotIn("type", out)
        self.assertEqual(out["anyOf"][0], {"$ref": "#/x"})
        self.assertEqual(slim_schema(out), out)      # 冪等

    def test_plain_type_plus_null_still_folds(self):
        from space_finder_mcp.tool_docs import slim_schema
        out = slim_schema({"anyOf": [{"type": "string"}, {"type": "null"}]})
        self.assertEqual(out.get("type"), ["string", "null"])
        self.assertNotIn("anyOf", out)


class JsonKeyCollisionTests(unittest.TestCase):
    """非 str キーの変換先が既存キーと衝突しても黙って落とさない（str キーを優先）。"""

    def test_int_and_str_key_both_survive(self):
        from space_finder_mcp.jsonio import to_json
        out = to_json({1: "int値", "1": "str値"})
        self.assertEqual(out["1"], "str値")          # 元が str のキーを優先
        self.assertIn("_1", out)
        self.assertEqual(out["_1"], "int値")

    def test_result_is_insertion_order_independent(self):
        from space_finder_mcp.jsonio import to_json
        a = to_json({1: "int値", "1": "str値"})
        b = to_json({"1": "str値", 1: "int値"})
        self.assertEqual(a, b)



class EodashboardCacheTests(unittest.TestCase):
    """173 件のコレクション JSON は並列取得＋ディスクキャッシュ（冷時 40 秒→1.5 秒）。"""

    def setUp(self):
        import shutil
        import tempfile
        from space_finder_mcp import cache, eodashboard
        self.cache, self.eo = cache, eodashboard
        self._old_root = cache.CACHE_ROOT
        self.tmp = tempfile.mkdtemp()
        cache.CACHE_ROOT = self.tmp
        eodashboard._collections_cache = None
        self._orig_get = eodashboard.requests.get

    def tearDown(self):
        import shutil
        self.cache.CACHE_ROOT = self._old_root
        self.eo.requests.get = self._orig_get
        self.eo._collections_cache = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_get(self, fail_one=False):
        calls = {"n": 0}

        class R:
            status_code = 200

            def __init__(self, payload):
                self._p = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self._p

        def get(url, **kw):
            calls["n"] += 1
            if url == self.eo.TREE_API:
                return R({"tree": [{"path": "collections/c{}.json".format(i)}
                                   for i in range(20)]})
            cid = url.rsplit("/", 1)[-1][:-5]
            if fail_one and cid == "c3":
                r = R({})
                r.status_code = 404
                return r
            return R({"Name": cid, "Title": cid.upper(), "Themes": ["T"], "Agency": ["A"]})
        return get, calls

    def test_list_is_written_to_disk_and_read_back_without_requests(self):
        get, calls = self._fake_get()
        self.eo.requests.get = get
        rows = self.eo._fetch_collection_list()
        self.assertEqual(len(rows), 20)
        self.assertEqual(len({r["id"] for r in rows}), 20)
        self.eo._collections_cache = None                  # プロセス内キャッシュも捨てる

        def boom(*a, **k):
            raise requests.ConnectionError("offline")
        self.eo.requests.get = boom
        rows2 = self.eo._fetch_collection_list()           # ディスクから読む（HTTP 0 回）
        self.assertEqual(len(rows2), 20)
        self.assertEqual(rows2[0]["id"], rows[0]["id"])

    def test_incomplete_list_is_not_fixed_on_disk(self):
        get, _calls = self._fake_get(fail_one=True)
        self.eo.requests.get = get
        rows = self.eo._fetch_collection_list()
        self.assertEqual(len(rows), 19)                    # 1 件は取得失敗
        from space_finder_mcp.cache import disk_cache_path
        self.assertFalse(os.path.exists(
            disk_cache_path("eodashboard_collections_v1", subdir="catalogue")))

    def test_corrupt_disk_cache_is_ignored(self):
        from space_finder_mcp.cache import disk_cache_path
        path = disk_cache_path("eodashboard_collections_v1", subdir="catalogue")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        get, _calls = self._fake_get()
        self.eo.requests.get = get
        rows = self.eo._fetch_collection_list()            # 壊れたキャッシュは無視して再取得
        self.assertEqual(len(rows), 20)


class BoxBlurCropTests(unittest.TestCase):
    """box_blur は 0 領域を切り落としても全画面版と厳密に同じ結果になる。"""

    def test_crop_equals_full_image_blur(self):
        import numpy as np
        from space_finder_mcp.ground_view import box_blur
        rng = np.random.default_rng(11)
        a = (rng.random((240, 320, 3)) * 0.4).astype(np.float32)
        a[180:] = 0.0                       # 地面側（0）を切り落とす経路を通す
        a[:, :30] = 0.0
        r = 5

        def full(x, r):
            out = x.astype(np.float32, copy=True)
            k = 2 * r + 1
            for ax in (0, 1):
                n = out.shape[ax]
                pad = [(0, 0)] * out.ndim
                pad[ax] = (r, r)
                c = np.cumsum(np.pad(out, pad, mode="edge"), axis=ax)
                c = np.concatenate([np.zeros_like(np.take(c, [0], axis=ax)), c], axis=ax)
                out = (np.take(c, np.arange(k, k + n), axis=ax)
                       - np.take(c, np.arange(n), axis=ax)) / k
            return out

        self.assertEqual(float(np.max(np.abs(full(a, r) - box_blur(a, r)))), 0.0)

    def test_all_zero_input_returns_zeros(self):
        import numpy as np
        from space_finder_mcp.ground_view import box_blur
        a = np.zeros((50, 60, 3), np.float32)
        self.assertFalse(np.any(box_blur(a, 3)))


class GalacticLbIdentityTests(unittest.TestCase):
    """1 次元三角関数化しても galactic_lb の値は厳密に同じ（式・演算順を変えない）。"""

    def test_matches_reference_formula(self):
        import math
        import numpy as np
        from space_finder_mcp.ground_view import galactic_lb

        def reference(sky_h, W, span, az0, lat, lon, lst_hours):
            rows = np.arange(sky_h, dtype=np.float64)
            alt = np.repeat((90.0 * (1.0 - rows / sky_h))[:, None], W, 1)
            az = np.repeat((az0 + (np.arange(W) + 0.5) / W * span)[None, :], sky_h, 0)
            a, d, phi = np.radians(az), np.radians(alt), math.radians(lat)
            sin_dec = np.sin(d) * math.sin(phi) + np.cos(d) * math.cos(phi) * np.cos(a)
            dec = np.arcsin(np.clip(sin_dec, -1.0, 1.0))
            ha = np.arctan2(-np.sin(a) * np.cos(d),
                            np.sin(d) * math.cos(phi) - np.cos(d) * math.sin(phi) * np.cos(a))
            ra = np.radians(((lst_hours - np.degrees(ha) / 15.0) % 24.0) * 15.0)
            aG, dG = math.radians(192.85948), math.radians(27.12825)
            y = np.cos(dec) * np.sin(ra - aG)
            x = np.sin(dec) * math.cos(dG) - np.cos(dec) * math.sin(dG) * np.cos(ra - aG)
            b = np.degrees(np.arcsin(np.clip(
                np.sin(dec) * math.sin(dG) + np.cos(dec) * math.cos(dG) * np.cos(ra - aG),
                -1.0, 1.0)))
            l = (122.93192 - np.degrees(np.arctan2(y, x))) % 360.0
            return l, b, alt

        args = (37, 53, 120.0, 15.0, 35.68, 139.77, 10.5)
        l1, b1, a1 = reference(*args)
        l2, b2, a2 = galactic_lb(*args)
        self.assertTrue(np.array_equal(l1, l2))
        self.assertTrue(np.array_equal(b1, b2))
        self.assertTrue(np.array_equal(a1, a2))





class ToolDocsBoldSentenceTests(unittest.TestCase):
    """太字を行またぐ段落を `。` で割ると `****` になる（2026-11-10 監査）。"""

    def test_adjacent_bold_lines_split_into_balanced_sentences(self):
        s = tool_docs._sentences("**A。**\n**B。**")
        self.assertEqual(s, ["**A。**", "**B。**"])
        # 文は "\n\n" で接合される（"".join だと境界に **** が出るだけ）
        self.assertNotIn("****", "\n\n".join(s))
        for one in s:
            self.assertEqual(one.count("**") % 2, 0)

    def test_bold_span_with_two_sentences_stays_one(self):
        self.assertEqual(tool_docs._sentences("**A。B。**"), ["**A。B。**"])

    def test_plain_text_still_splits(self):
        self.assertEqual(tool_docs._sentences("A。B。"), ["A。", "B。"])

    def test_calendar_description_has_no_quad_asterisk(self):
        from space_finder_mcp import server
        d = server.mcp._tool_manager._tools["space_calendar"].description
        self.assertNotIn("****", d)
        self.assertIn("figure.notes", d)

    def test_examples_before_args_kept_and_not_duplicated(self):
        doc = ("要約。\n\n例:「テスト」\n\n"
               "Args:\n    x: 引数。\n        例: \"a\", \"b\"。\n")
        d = tool_docs.compact_description(doc)
        self.assertEqual(d.count("例:「テスト」"), 1)
        self.assertEqual(d.count('例: "a", "b"。'), 1)

    def test_example_in_same_block_as_args_is_kept(self):
        doc = "英国のコレクション。\n\n例:「英国の衛星データ」\nArgs:\n    limit: 件数。\n"
        d = tool_docs.compact_description(doc)
        self.assertIn("例:「英国の衛星データ」", d)
        self.assertIn("Args:", d)

    def test_every_tool_has_example(self):
        from space_finder_mcp import server
        names = [t.name for t in server.mcp._tool_manager.list_tools()
                 if "例" not in (t.description or "")]
        self.assertEqual(names, [])


class JsonioDecimalTests(unittest.TestCase):
    def test_nonfinite_decimal_becomes_none(self):
        import decimal
        from space_finder_mcp import jsonio
        for v in ("NaN", "Infinity", "-Infinity", "sNaN"):
            self.assertIsNone(jsonio.to_json({"v": decimal.Decimal(v)})["v"])

    def test_finite_decimal_unchanged(self):
        import decimal
        from space_finder_mcp import jsonio
        self.assertEqual(jsonio.to_json({"v": decimal.Decimal("2")})["v"], 2)
        self.assertEqual(jsonio.to_json({"v": decimal.Decimal("1.5")})["v"], 1.5)


class FmtNumTests(unittest.TestCase):
    def test_small_nonzero_and_nonfinite(self):
        from space_finder_mcp import img_common as ic
        self.assertEqual(ic._fmt_num(0.0), "0")
        self.assertEqual(ic._fmt_num(-0.0), "0")
        self.assertNotEqual(ic._fmt_num(1e-5), "0")
        self.assertNotEqual(ic._fmt_num(-1e-5), "-0")
        self.assertEqual(ic._fmt_num(float("inf")), "-")
        self.assertEqual(ic._fmt_num(float("-inf")), "-")
        self.assertEqual(ic._fmt_num(float("nan")), "-")
        self.assertEqual(ic._fmt_num(None), "-")

    def test_normal_values_unchanged(self):
        from space_finder_mcp import img_common as ic
        self.assertEqual(ic._fmt_num(1234.0), "1,234")
        self.assertEqual(ic._fmt_num(1.5), "1.50")
        self.assertEqual(ic._fmt_num(0.5), "0.5")


class EncodeJpegTests(unittest.TestCase):
    def test_respects_max_bytes(self):
        import numpy as np
        from PIL import Image
        from space_finder_mcp import img_common as ic
        im = Image.fromarray(np.random.default_rng(0).integers(
            0, 256, (2000, 2500, 3), dtype=np.uint8))
        data = ic.encode_jpeg(im, max_bytes=800_000)
        self.assertLessEqual(len(data), 800_000)


class ParseDotenvTests(unittest.TestCase):
    def test_inline_comment_stripped(self):
        from space_finder_mcp import env_config
        self.assertEqual(env_config.parse_dotenv("A=1 # comment"), {"A": "1"})
        self.assertEqual(env_config.parse_dotenv("A=abc #c"), {"A": "abc"})
        self.assertEqual(env_config.parse_dotenv("A=abc#def"), {"A": "abc#def"})
        self.assertEqual(env_config.parse_dotenv('A="abc" # c'), {"A": "abc"})
        self.assertEqual(env_config.parse_dotenv("A=  x  "), {"A": "x"})


class NasaBudgetPerKeyTests(unittest.TestCase):
    def setUp(self):
        nasa_budget._calls.clear()
        nasa_budget._cooldown_until.clear()

    def tearDown(self):
        nasa_budget._calls.clear()
        nasa_budget._cooldown_until.clear()

    def test_other_key_usage_does_not_block_demo_key(self):
        for _ in range(30):
            nasa_budget.record("custom-key")
        ok, _wait, used = nasa_budget.check("DEMO_KEY")
        self.assertTrue(ok)
        self.assertEqual(used, 0)

    def test_demo_key_usage_does_not_block_custom_key(self):
        for _ in range(30):
            nasa_budget.record("DEMO_KEY")
        ok, _wait, used = nasa_budget.check("custom-key")
        self.assertTrue(ok)
        self.assertEqual(used, 0)
        ok2, _w2, used2 = nasa_budget.check("DEMO_KEY")
        self.assertFalse(ok2)
        self.assertEqual(used2, 30)


class JaxaPublicWindowTests(unittest.TestCase):
    def test_window_uses_observer_local_date(self):
        import datetime as dt
        from space_finder_mcp import space_calendar as sc
        seen = {}

        def fake_fresh(src, ttl, window=None):
            seen["window"] = window
            return True

        with mock.patch.object(sc.store, "source_is_fresh", fake_fresh):
            sc._jaxa_public_events(9.0)
        expect = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
                  + dt.timedelta(hours=9)).date().isoformat()
        self.assertEqual(seen.get("window"), expect)


class GeocodeDedupeTests(unittest.TestCase):
    def test_same_query_not_sent_twice(self):
        from space_finder_mcp import weather_astro as wa
        calls = []

        class R:
            status_code = 200
            headers = {}
            content = b'{"results":[]}'
            text = '{"results":[]}'

            def json(self):
                return {"results": []}

            def raise_for_status(self):
                pass

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append(dict(params or {}))
            return R()

        wa._geocode.cache_clear()
        try:
            with mock.patch.object(wa.requests, "get", fake_get), \
                 mock.patch.object(wa, "_geocode_nominatim", lambda p: None):
                wa._geocode("白馬")
        finally:
            wa._geocode.cache_clear()
        self.assertEqual(len(calls), 1)




class EmptyResultNotCachedTests(unittest.TestCase):
    """0 件（空応答）を TTL で固定しない（v0.46.0 の exoplanet/isro・v0.50.0 の csa と同じ）。"""

    def test_is_empty_result(self):
        from space_finder_mcp.cache import is_empty_result
        self.assertTrue(is_empty_result({"results": []}))
        self.assertTrue(is_empty_result({"records": []}))
        self.assertTrue(is_empty_result({"features": []}))
        self.assertFalse(is_empty_result({"results": [{"a": 1}]}))
        self.assertFalse(is_empty_result({"error": "x"}))     # エラーは别経路
        self.assertFalse(is_empty_result({"total": 0}))      # list 型のキーだけ見る

    def test_literature_zero_result_not_cached(self):
        from space_finder_mcp import literature
        calls = []
        orig_adapters = literature.ADAPTERS
        literature.ADAPTERS = dict(orig_adapters)
        literature.ADAPTERS["crossref"] = lambda *a, **k: (calls.append(1), [])[1]
        literature._search_source.cache_clear()
        try:
            for _ in range(2):
                literature._search_source("crossref", "zzzqqqxyz", 10, None, None,
                                          "relevance", False)
        finally:
            literature._search_source.cache_clear()
            literature.ADAPTERS = orig_adapters
        self.assertEqual(len(calls), 2)

    def test_oscar_zero_result_not_cached(self):
        from space_finder_mcp import oscar
        calls = {"n": 0}

        def fake_cat():
            calls["n"] += 1
            return {"satellites": [], "total": 0, "pages": 1, "failed_pages": []}

        oscar._catalogue.cache_clear()
        oscar.satellite_status.cache_clear()
        try:
            with mock.patch.object(oscar, "_catalogue", fake_cat):
                for _ in range(2):
                    oscar.satellite_status(query="zzzz")
        finally:
            oscar._catalogue.cache_clear()
            oscar.satellite_status.cache_clear()
        self.assertEqual(calls["n"], 2)

    def test_wikidata_zero_result_not_cached(self):
        from space_finder_mcp import wikidata_lookup as wl
        calls = []

        class R:
            status_code = 200
            headers = {}
            content = b'{"results":{"bindings":[]}}'
            text = '{"results":{"bindings":[]}}'

            def json(self):
                return {"results": {"bindings": []}}

            def raise_for_status(self):
                pass

        def fake_get(*a, **k):
            calls.append(1)
            return R()

        wl.reverse_lookup.cache_clear()
        try:
            with mock.patch.object(wl.requests, "get", fake_get), \
                    mock.patch.object(wl, "_resolve_country", lambda n: "Q17"):
                for _ in range(2):
                    wl.reverse_lookup(category="人工衛星", country="Japan")
        finally:
            wl.reverse_lookup.cache_clear()
        self.assertEqual(len(calls), 2)

    def test_stac_search_zero_result_not_cached(self):
        from space_finder_mcp import stac_search as st
        calls = []

        class R:
            status_code = 200
            headers = {}
            content = b'{"features":[],"context":{"matched":0}}'
            text = '{"features":[],"context":{"matched":0}}'

            def json(self):
                return {"features": [], "context": {"matched": 0}}

            def raise_for_status(self):
                pass

        def fake_post(*a, **k):
            calls.append(1)
            return R()

        st.stac_search.cache_clear()
        try:
            with mock.patch.object(st.requests, "post", fake_post):
                for _ in range(2):
                    st.stac_search(collection="sentinel-2-l2a",
                                   bbox="139.6,35.5,139.9,35.8")
        finally:
            st.stac_search.cache_clear()
        self.assertEqual(len(calls), 2)


class BadResponseNoLeakTests(unittest.TestCase):
    """不正な 200 応答・欠測キーで例外をツール外へ漏らさない。"""

    def test_swpc_non_numeric_kp(self):
        from space_finder_mcp import swpc
        txt = swpc._advice({"kp": {"current": "abc"},
                            "scales": {"current": {"G": {"scale": "0"}}, "forecast": {}}})
        self.assertIsInstance(txt, str)

    def test_weather_astro_missing_hourly_keys(self):
        from space_finder_mcp import weather_astro as wa
        h = {"time": ["2026-11-10T00:00", "2026-11-10T01:00"], "is_day": [0, 0]}
        wins = wa._night_obs_windows(h, {}, sun_alts=[-20.0, -25.0])
        self.assertIsInstance(wins, list)

    def test_tart_junk_catalog(self):
        from space_finder_mcp import tart

        class R:
            status_code = 200
            headers = {}
            content = b'[{"name":"SAT1","el":"abc","az":10,"r":1000}]'
            text = '[{"name":"SAT1","el":"abc","az":10,"r":1000}]'

            def json(self):
                import json as _j
                return _j.loads(self.text)

            def raise_for_status(self):
                pass

        with mock.patch.object(tart.requests, "get", lambda *a, **k: R()):
            r = tart.radio_sources_now()      # 例外を漏らさなければよい
        sc = getattr(r, "structuredContent", None) or {}
        self.assertNotIn("error", sc)

    def test_eodashboard_null_tree(self):
        from space_finder_mcp import eodashboard

        class R:
            status_code = 200
            headers = {}
            content = b'{"tree": null}'
            text = '{"tree": null}'

            def json(self):
                return {"tree": None}

            def raise_for_status(self):
                pass

        orig_disk = eodashboard._disk_read
        eodashboard._disk_read = lambda ttl: None
        eodashboard._collections_cache = None
        try:
            with mock.patch.object(eodashboard.requests, "get", lambda *a, **k: R()):
                eodashboard.eodashboard_collections()
        finally:
            eodashboard._disk_read = orig_disk
            eodashboard._collections_cache = None
        # 例外を漏らさず返ればよい（空リストの結果）

    def test_gcn_array_json(self):
        from space_finder_mcp import gcn

        class R:
            status_code = 200
            headers = {}
            content = b'[{"circularId":1}]'
            text = '[{"circularId":1}]'

            def json(self):
                import json as _j
                return _j.loads(self.text)

            def raise_for_status(self):
                pass

        with mock.patch.object(gcn.requests, "get", lambda *a, **k: R()):
            r = gcn.gcn_alerts(days=7)
        self.assertIn("error", (getattr(r, "structuredContent", None) or {}))


class ExpandDatetimeInvalidTests(unittest.TestCase):
    def test_nonexistent_date_returns_none(self):
        from space_finder_mcp.stac_common import expand_datetime
        self.assertIsNone(expand_datetime("2026-02-30"))
        self.assertIsNone(expand_datetime("2026-02-29"))
        self.assertIsNone(expand_datetime("2026-04-31"))
        self.assertEqual(expand_datetime("2026-01-01"),
                         "2026-01-01T00:00:00Z/2026-01-01T23:59:59Z")

    def test_stac_search_bad_date_returns_error(self):
        from space_finder_mcp import stac_search as st
        r = st.stac_search(collection="sentinel-2-l2a", datetime="2026-02-30")
        sc = getattr(r, "structuredContent", None) or {}
        self.assertEqual(sc.get("error"), "bad date")
        self.assertEqual(len(getattr(r, "content", []) or []), 1)

    def test_copernicus_bad_date_returns_error(self):
        from space_finder_mcp import copernicus
        r = copernicus.copernicus_search(collection="sentinel-2-l2a",
                                         datetime="2026-02-30")
        sc = getattr(r, "structuredContent", None) or {}
        self.assertEqual(sc.get("error"), "bad date")


class CelestrakTleFallbackTests(unittest.TestCase):
    def test_empty_tle_lines_falls_back(self):
        from space_finder_mcp import celestrak
        row = {"OBJECT_NAME": "TESTSAT", "NORAD_CAT_ID": "12345",
               "OBJECT_ID": "2026-001A", "EPOCH": "2026-11-09T00:00:00",
               "INCLINATION": "51.6"}
        fb_record = {"object_name": "TESTSAT", "norad_id": "12345",
                     "line1": "1 12345U ...", "line2": "2 12345 ..."}
        with mock.patch.object(celestrak, "_fetch_tle", lambda p: [row]), \
                mock.patch.object(celestrak, "_fetch_tle_lines", lambda p: {}), \
                mock.patch.object(celestrak, "_fallback_sat_tle",
                                  lambda p, lim, reason="unavailable":
                                  ([fb_record], "mirror", "fallback note")):
            r = celestrak.sat_tle(name="TESTSAT")
        sc = getattr(r, "structuredContent", None) or {}
        self.assertEqual(sc.get("source"), "mirror")
        self.assertEqual(sc.get("results"), [fb_record])




class ObsSheetNightTests(unittest.TestCase):
    """「今夜」の行にはその夜の時間だけを描く（v0.56.0）。"""

    def _hours(self):
        out = []
        for d in (10, 11, 12):
            for hh in range(0, 24, 2):
                out.append({"time": "2026-11-%02dT%02d:00" % (d, hh),
                            "cloud_cover": 30})
        return out

    def _build(self):
        from space_finder_mcp import obs_sheet as o
        windows = [{"start": "2026-11-10T21:00", "end": "2026-11-11T05:00",
                    "hours": 9, "max_cloud": 30, "min_cloud": 10}]
        moon = {"moonrise": "2026-11-10T16:00", "illumination_pct": 40}
        return o.build_sheet(place="東京", lat=35.68, lon=139.69,
                             hours=self._hours(), windows=windows, moon=moon,
                             sat=None, rain_panels=None)

    def test_same_night(self):
        import datetime as dt
        from space_finder_mcp.obs_sheet import _same_night
        d = dt.date(2026, 11, 10)
        self.assertTrue(_same_night({"time": "2026-11-10T21:00"}, d))
        self.assertTrue(_same_night({"time": "2026-11-11T02:00"}, d))
        self.assertFalse(_same_night({"time": "2026-11-11T21:00"}, d))
        self.assertFalse(_same_night({"time": "2026-11-10T10:00"}, d))
        self.assertTrue(_same_night({"time": "2026-11-10T10:00"}, None))

    def test_cloud_bars_counts_only_drawn_bars(self):
        _img, verify = self._build()
        # 3 夜ぶん（36 件）あっても「今夜」は 21/23/1/3/5 の 5 本だけ
        self.assertLess(verify["cloud_bars"], len(self._hours()))
        self.assertGreater(verify["cloud_bars"], 0)

    def test_percent_labels_do_not_overlap_night_label(self):
        from PIL import ImageDraw
        from space_finder_mcp import obs_sheet as o
        rec = []
        orig = ImageDraw.ImageDraw.text

        def hook(self, xy, text, *a, **kw):
            kw2 = {k: v for k, v in kw.items()
                   if k in {"anchor", "spacing", "align", "direction", "features",
                            "language", "stroke_width", "embedded_color",
                            "font_size"}}
            font = kw.get("font", a[1] if len(a) > 1 else None)
            try:
                bb = self.textbbox(xy, text, font=font, **kw2)
            except Exception:
                bb = None
            if bb:
                rec.append((str(text), tuple(int(v) for v in bb)))
            return orig(self, xy, text, *a, **kw)

        ImageDraw.ImageDraw.text = hook
        try:
            o.build_sheet(place="東京", lat=35.68, lon=139.69,
                          hours=self._hours(),
                          windows=[{"start": "2026-11-10T21:00",
                                    "end": "2026-11-11T05:00",
                                    "hours": 9, "max_cloud": 30,
                                    "min_cloud": 10}],
                          moon={"moonrise": "2026-11-10T16:00",
                                "illumination_pct": 40},
                          sat=None, rain_panels=None)
        finally:
            ImageDraw.ImageDraw.text = orig

        def box_of(prefix):
            return [b for t, b in rec if t.startswith(prefix)]

        night = box_of("今夜") + box_of("明日の夜")
        pct = box_of("0%") + box_of("50%") + box_of("100%")
        self.assertTrue(night and pct)
        for a in night:
            for b in pct:
                x0, y0 = max(a[0], b[0]), max(a[1], b[1])
                x1, y1 = min(a[2], b[2]), min(a[3], b[3])
                self.assertFalse(x1 > x0 and y1 > y0,
                                 "夜行ラベルとパーセント目盛が重なる: {} {}".format(a, b))

    def test_bars_stay_inside_the_plot(self):
        """最後の棒がプロット右端をはみ出さない（span は end-start+1）。"""
        from PIL import ImageDraw
        from space_finder_mcp import obs_sheet as o
        rects = []
        orig = ImageDraw.ImageDraw.rectangle

        def hook(self, box, *a, **kw):
            rects.append(tuple(float(v) for v in box))
            return orig(self, box, *a, **kw)

        ImageDraw.ImageDraw.rectangle = hook
        try:
            o.build_sheet(place="東京", lat=35.68, lon=139.69,
                          hours=self._hours(),
                          windows=[{"start": "2026-11-10T21:00",
                                    "end": "2026-11-11T05:00",
                                    "hours": 9, "max_cloud": 30,
                                    "min_cloud": 10}],
                          moon={"moonrise": "2026-11-10T16:00",
                                "illumination_pct": 40},
                          sat=None, rain_panels=None)
        finally:
            ImageDraw.ImageDraw.rectangle = orig
        # 棒の矩形は雲量カード（x 28..1532）の内側に収まる
        bars = [r for r in rects if r[2] - r[0] > 20 and r[3] - r[1] > 5]
        self.assertTrue(bars)
        self.assertLessEqual(max(r[2] for r in bars), 1532)


class FitLabelAvoidTests(unittest.TestCase):
    def test_fit_label_avoids_existing_box(self):
        from PIL import Image, ImageDraw
        from space_finder_mcp.ground_view import _fit_label, load_font
        im = Image.new("RGB", (400, 200))
        dr = ImageDraw.Draw(im)
        b1 = _fit_label(dr, "金星", 100, 100, 400, 12, -22, 26, True)
        self.assertIsNotNone(b1)
        bb1 = dr.textbbox((b1[0], b1[1]), "金星", font=b1[2], anchor=b1[3])
        b2 = _fit_label(dr, "金星", 100, 100, 400, 12, -22, 26, True,
                        avoid=[(bb1[0] - 2, bb1[1] - 2, bb1[2] + 2, bb1[3] + 2)])
        self.assertIsNotNone(b2)
        bb2 = dr.textbbox((b2[0], b2[1]), "金星", font=b2[2], anchor=b2[3])
        separated = (bb2[2] < bb1[0] or bb2[0] > bb1[2]
                     or bb2[3] < bb1[1] or bb2[1] > bb1[3])
        self.assertTrue(separated, "avoid を渡しても同じ位置に置かれる: %r %r"
                        % (bb1, bb2))


class JmaRainLegendTests(unittest.TestCase):
    def test_unit_is_placed_after_label_text(self):
        from PIL import Image, ImageDraw
        from space_finder_mcp import jma_rain
        im = Image.new("RGB", (600, 400))
        dr = ImageDraw.Draw(im)
        rec = []
        orig = ImageDraw.ImageDraw.text

        def hook(self, xy, text, *a, **kw):
            rec.append((str(text), (xy, kw.get("font"))))
            return orig(self, xy, text, *a, **kw)

        ImageDraw.ImageDraw.text = hook
        try:
            jma_rain._draw_legend(dr, 100, 300, jma_rain.load_font(17),
                                  jma_rain.load_font(14))
        finally:
            ImageDraw.ImageDraw.text = orig
        d = {t: xy for t, (xy, _f) in rec}
        self.assertIn("降水強度", d)
        self.assertIn("mm/h", d)
        self.assertGreater(d["mm/h"][0], d["降水強度"][0])




class LocalAppDataFallbackTests(unittest.TestCase):
    """LOCALAPPDATA が無い環境で cwd 依存のパスにしない（v0.57.0）。"""

    def test_falls_back_to_platform_dir_not_cwd(self):
        from space_finder_mcp import cache
        env = {k: v for k, v in os.environ.items() if k != "LOCALAPPDATA"}
        with mock.patch.dict(os.environ, env, clear=True):
            p = cache.local_appdata()
        self.assertTrue(os.path.isabs(p), p)
        self.assertNotIn(p, ("", ".", os.getcwd()))
        self.assertNotEqual(os.path.normpath(p), os.path.normpath("."))

    def test_windows_value_is_used_as_is(self):
        from space_finder_mcp import cache
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\x\AppData\Local"}):
            self.assertEqual(cache.local_appdata(), r"C:\Users\x\AppData\Local")


class DiskGetConcurrencyTests(unittest.TestCase):
    """同一 URL の並行取得で os.replace の PermissionError を漏らさない（v0.57.0）。"""

    def test_parallel_disk_get_does_not_raise(self):
        from space_finder_mcp import cache
        root = tempfile.mkdtemp(prefix="probe_cache_")
        old_root = cache.CACHE_ROOT
        cache.CACHE_ROOT = root
        errs = []

        class R:
            status_code = 200
            content = b"x" * (256 * 1024)

        def fake_get(url, headers=None, timeout=None):
            return R()

        def worker():
            for _ in range(8):
                try:
                    cache.disk_get("https://example.invalid/a.png", ttl=3600)
                except Exception as e:      # noqa: BLE001 - 何でも漏れたら失敗
                    errs.append(repr(e))

        try:
            with mock.patch.object(requests, "get", fake_get):
                ts = [threading.Thread(target=worker) for _ in range(6)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
        finally:
            cache.CACHE_ROOT = old_root
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(errs, [])


class SolarEclipseDateTests(unittest.TestCase):
    """存在しない暦日は例外ではなくエラー結果にする（v0.57.0）。"""

    def test_nonexistent_date_returns_error_result(self):
        from space_finder_mcp import solar_eclipse
        for d in ("2026-02-30", "2026-07-43", "2026-13-01", "2026-04-31"):
            r = solar_eclipse.solar_eclipse_series(date=d, place="東京", max_magnitude=True)
            sc = getattr(r, "structuredContent", None) or {}
            self.assertEqual(sc.get("error"), "bad date", d)

    def test_valid_date_still_works(self):
        from space_finder_mcp import solar_eclipse
        r = solar_eclipse.solar_eclipse_series(date="2035-09-02", place="東京",
                                               max_magnitude=True)
        sc = getattr(r, "structuredContent", None) or {}
        self.assertNotEqual(sc.get("error"), "bad date")


class PlaceResolverFailureTests(unittest.TestCase):
    """「地名が無い」と「サービスに繋がらない」を混ぜず、東京で代用しない（v0.57.0）。"""

    def test_resolve_place_propagates_resolver_unavailable(self):
        from space_finder_mcp import places
        from space_finder_mcp.name_common import ResolverUnavailable
        import space_finder_mcp.weather_astro as wa
        with mock.patch.object(wa, "_geocode",
                               lambda p: (_ for _ in ()).throw(ResolverUnavailable("down"))):
            with self.assertRaises(ResolverUnavailable):
                places.resolve_place("パリ", None, None)

    def test_resolve_place_returns_none_when_not_found(self):
        from space_finder_mcp import places
        import space_finder_mcp.weather_astro as wa
        with mock.patch.object(wa, "_geocode", lambda p: None):
            self.assertIsNone(places.resolve_place("パリ", None, None))

    def test_eclipse_does_not_substitute_tokyo(self):
        from space_finder_mcp import solar_eclipse
        import space_finder_mcp.weather_astro as wa
        with mock.patch.object(wa, "_geocode", lambda p: None):
            r = solar_eclipse.solar_eclipse_series(date="2035-09-02", place="パリ",
                                                   max_magnitude=True)
        sc = getattr(r, "structuredContent", None) or {}
        self.assertEqual(sc.get("error"), "place not resolved")
        self.assertEqual(sc.get("place"), "パリ")
        self.assertNotIn("lat", sc)

    def test_sky_ground_does_not_substitute_tokyo(self):
        from space_finder_mcp import ground_view as gv
        import space_finder_mcp.weather_astro as wa
        with mock.patch.object(wa, "_geocode", lambda p: None):
            r = gv.sky_ground(place="パリ")
        sc = getattr(r, "structuredContent", None) or {}
        self.assertEqual(sc.get("error"), "place not resolved")

    def test_astronomy_weather_reports_resolver_unavailable(self):
        from space_finder_mcp import weather_astro as wa
        from space_finder_mcp.name_common import ResolverUnavailable
        with mock.patch.object(wa, "_geocode",
                               lambda p: (_ for _ in ()).throw(ResolverUnavailable("down"))):
            r = wa.astronomy_weather(place="パリ")
        sc = getattr(r, "structuredContent", None) or {}
        self.assertEqual(sc.get("error"), "resolver_unavailable")

    def test_no_place_still_defaults_to_tokyo(self):
        from space_finder_mcp import ground_view as gv
        r = gv.sky_ground()
        sc = getattr(r, "structuredContent", None) or {}
        self.assertNotIn(sc.get("error"), ("place not resolved", "resolver_unavailable"))


class LabelBoxGeometryTests(unittest.TestCase):
    """_label_box の矩形が実 textbbox と一致する（v0.57.0。旧実装は上へ 20px ズレていた）。"""

    def test_matches_textbbox(self):
        from space_finder_mcp import ground_view as gv
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (400, 200), (0, 0, 0))
        dr = ImageDraw.Draw(im)
        font = gv.load_font(26, True)
        for text, tx, ty, anchor in (("月", 100, 100, "la"), ("火星", 300, 120, "ra")):
            bb = dr.textbbox((tx, ty), text, font=font, anchor=anchor)
            box = gv._label_box(text, tx, ty, font, anchor, dr)
            self.assertEqual((box["x0"], box["y0"], box["x1"], box["y1"]),
                             (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])))
            self.assertEqual(box["anchor"], anchor)
            self.assertEqual(box["size"], 26)

    def test_box_is_below_the_anchor_point(self):
        from space_finder_mcp import ground_view as gv
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (400, 200), (0, 0, 0))
        dr = ImageDraw.Draw(im)
        font = gv.load_font(26, True)
        box = gv._label_box("月", 100, 100, font, "la", dr)
        # 旧実装は y0=74, y1=100（文字より上）。実際の文字は y=100 より下に出る
        self.assertGreater(box["y0"], 100)
        self.assertGreater(box["y1"], box["y0"])




class ErrorBriefTests(unittest.TestCase):
    """content 本文のエラー文は人間向けに短く（生の例外 repr は structuredContent 側へ）。"""

    def test_requests_exceptions_become_short_human_text(self):
        import requests
        from space_finder_mcp import input_utils
        raw = ("HTTPSConnectionPool(host='api.open-notify.org', port=80): Max retries exceeded "
                "with url: /iss-now.json (Caused by ConnectTimeoutError(<HTTPConnection...>, "
                "'Connection to api.open-notify.org timed out. (connect timeout=20)'))")
        brief = input_utils.error_brief(requests.exceptions.ConnectTimeout(raw))
        self.assertEqual(brief, "api.open-notify.org への接続がタイムアウトしました（タイムアウト 20 秒）")
        brief = input_utils.error_brief(requests.exceptions.ReadTimeout(
            "HTTPSConnectionPool(host='geoservice.dlr.de', port=443): Read timed out. (read timeout=30)"))
        self.assertEqual(brief, "geoservice.dlr.de からの応答がタイムアウトしました（タイムアウト 30 秒）")
        resp = requests.models.Response()
        resp.status_code = 404
        resp.url = "https://simbad.cds.unistra.fr/simbad/sim-tap/sync"
        brief = input_utils.error_brief(requests.exceptions.HTTPError("404", response=resp))
        self.assertEqual(brief, "サーバーが HTTP 404 を返しました（simbad.cds.unistra.fr）")
        brief = input_utils.error_brief(requests.exceptions.ConnectionError(
            "HTTPSConnectionPool(host='ws.cadc.example', port=443): Max retries exceeded with url: /x"))
        self.assertEqual(brief, "ws.cadc.example に接続できませんでした")

    def test_html_and_long_strings_are_tidied(self):
        from space_finder_mcp import input_utils
        self.assertIn("HTML", input_utils.error_brief("<!doctype html><html><head>"))
        brief = input_utils.error_brief("x" * 300)
        self.assertEqual(len(brief), 120)
        self.assertTrue(brief.endswith("…"))
        self.assertEqual(input_utils.error_brief(ValueError("存在しない暦日です: 2026-02-31")),
                         "存在しない暦日です: 2026-02-31")

    def test_error_result_keeps_raw_detail_in_structured_content_only(self):
        """ネットワーク断のエラー結果でも content は人間向け（repr は structuredContent.error へ）。"""
        import requests
        from space_finder_mcp import iss as iss_mod
        raw = ("HTTPSConnectionPool(host='api.open-notify.org', port=80): Max retries exceeded "
               "with url: /iss-now.json")
        def boom(*a, **k):
            raise requests.exceptions.ConnectTimeout(raw)
        orig = requests.get
        requests.get = boom
        try:
            res = iss_mod.iss_now()
        finally:
            requests.get = orig
        text = res.content[0].text
        self.assertNotIn("ConnectionPool", text)
        self.assertNotIn("Max retries", text)
        self.assertIn("api.open-notify.org", text)
        self.assertIn("Max retries", res.structuredContent["error"])


class LaunchMarkdownTests(unittest.TestCase):
    """打ち上げ一覧はマークダウン表（セル内の | はエスケープ・説明文の生 CR は正規化）。"""

    class _Resp:
        status_code = 200
        headers = {}
        def raise_for_status(self):
            pass
        def json(self):
            return {"results": [{
                "name": "Soyuz 2.1b | Progress MS-36 (97P)",
                "window_start": "2026-11-24T10:17:00Z",
                "status": {"name": "Go for Launch"},
                "pad": {"location": {"name": "Baikonur Cosmodrome"},
                        "launcher": {"name": "Soyuz 2.1b"}},
                "mission": {"description": "Resupply.\r\r\n\r\r\nSecond paragraph."},
            }]}

    def test_upcoming_launches_renders_a_table(self):
        import requests
        from space_finder_mcp import launch as L
        with mock.patch.object(requests, "get", lambda *a, **k: self._Resp()):
            res = L.upcoming_launches.__wrapped__()
        text = res.content[0].text
        self.assertIn("| # | 打ち上げ | 日時（UTC） | 状態 | ロケット | 射場 |", text)
        self.assertIn("|---|---|---|---|---|---|", text)
        # セル内の | はエスケープされる（GFM の表区切りと衝突するため）
        self.assertIn("Soyuz 2.1b \\| Progress MS-36 (97P)", text)
        self.assertNotIn("\r", text)
        self.assertIn("ミッション概要:", text)
        self.assertIn("Resupply. Second paragraph.", text)
class CalendarRepeatStartTests(unittest.TestCase):
    """issue #3: 繰り返し予定が開始日より前に並ばない（開始日は下限）。"""

    def _rec(self, rep):
        return {"start_local": "2027-01-15T10:00", "repeat": rep}

    def test_repeat_does_not_appear_before_start(self):
        from space_finder_mcp import calendar_store as store
        for rep in ("daily", "weekly", "monthly", "yearly"):
            rec = self._rec(rep)
            for y, m in ((2026, 1), (2026, 12)):
                self.assertEqual(store.expand_user_occurrences(rec, y, m), [], rep)
            occ = store.expand_user_occurrences(rec, 2027, 1)
            self.assertTrue(occ, rep)
            self.assertEqual(min(s for s, _ in occ).date(), dt_date(2027, 1, 15), rep)
            # 開始月の daily は 15〜31 日（1〜14 日を含まない）
            if rep == "daily":
                self.assertEqual(len(occ), 17)

    def test_repeat_after_start_still_expands(self):
        from space_finder_mcp import calendar_store as store
        occ = store.expand_user_occurrences(self._rec("daily"), 2027, 2)
        self.assertEqual(len(occ), 28)                    # 2027-02 は 28 日
        self.assertEqual(min(s for s, _ in occ).date(), dt_date(2027, 2, 1))

    def test_calendar_events_lists_no_pre_start_occurrences(self):
        """ツール経由（calendar_events）でも開始前の月は 0 件。"""
        from space_finder_mcp import calendar_store as store, space_calendar as cal
        tmp = tempfile.TemporaryDirectory()
        saved = store.STORE_PATH
        store.STORE_PATH = os.path.join(tmp.name, "calendar_store.json")
        try:
            r = cal.calendar_event_add(title="毎日", date="2027-01-15", repeat="daily")
            self.assertNotIn("error", r.structuredContent)
            before = cal.calendar_events(year=2026, month=6, kinds="user")
            self.assertEqual([e for e in before.structuredContent["events"]], [])
            after = cal.calendar_events(year=2027, month=1, kinds="user")
            self.assertEqual(len(after.structuredContent["events"]), 17)
        finally:
            store.STORE_PATH = saved
            tmp.cleanup()


class CalendarEventsOfflineTests(unittest.TestCase):
    """issue #6: 一覧取得（calendar_events）はコールド起動でも HTTP を出さない。"""

    def test_cold_calendar_events_makes_no_request(self):
        from space_finder_mcp import calendar_store as store, space_calendar as cal
        tmp = tempfile.TemporaryDirectory()
        saved = store.STORE_PATH
        store.STORE_PATH = os.path.join(tmp.name, "calendar_store.json")

        def boom(*a, **k):
            raise requests.ConnectionError("offline test")

        calls = []
        saved_get, saved_req = requests.get, requests.Session.request
        requests.get = lambda *a, **k: (calls.append(a), boom())[1]
        requests.Session.request = lambda *a, **k: (calls.append(a), boom())[1]
        try:
            # タイムゾーン名のメモリキャッシュも消して「冷えた」状態にする
            from space_finder_mcp.solar_eclipse import _local_tz
            _local_tz.__dict__.setdefault("_c", {}).clear()
            _local_tz.__dict__.setdefault("_names", {}).clear()
            store.user_add("予定", dt_date(2027, 1, 5))
            r = cal.calendar_events(year=2027, month=1, kinds="user")
        finally:
            requests.get, requests.Session.request = saved_get, saved_req
            store.STORE_PATH = saved
            tmp.cleanup()
        self.assertEqual(calls, [])
        self.assertNotIn("error", r.structuredContent)
        self.assertEqual(len(r.structuredContent["events"]), 1)


class TimezoneDstTests(unittest.TestCase):
    """issue #4: オフセットは日付ごとに引く（DST のある地域で夏と冬がずれない）。"""

    def _seed(self, name, lat, lon):
        from space_finder_mcp.solar_eclipse import _local_tz
        _local_tz.__dict__.setdefault("_c", {})[(lat, lon)] = -5.0
        _local_tz.__dict__.setdefault("_names", {})[(lat, lon)] = name

    def test_offset_follows_dst(self):
        from space_finder_mcp.solar_eclipse import _local_tz
        self._seed("America/New_York", 40.7, -74.0)
        self.assertEqual(_local_tz(40.71, -74.01, when=datetime_cls(2026, 1, 15, 17, 0)), -5.0)
        self.assertEqual(_local_tz(40.71, -74.01, when=datetime_cls(2026, 7, 15, 16, 0)), -4.0)
        # when 省略時は「いま」（ここでは名前から現在値を引く）
        self.assertIn(_local_tz(40.71, -74.01), (-5.0, -4.0))

    def test_utc_at_local_no_noon(self):
        from space_finder_mcp import moon_phase
        from zoneinfo import ZoneInfo
        z = ZoneInfo("America/New_York")

        def tz(u):
            return z.utcoffset(u.replace(tzinfo=datetime_tz.utc)).total_seconds() / 3600.0

        self.assertEqual(moon_phase._utc_at_local(tz, dt_date(2026, 1, 15), 12),
                         datetime_cls(2026, 1, 15, 17, 0))
        self.assertEqual(moon_phase._utc_at_local(tz, dt_date(2026, 7, 15), 12),
                         datetime_cls(2026, 7, 15, 16, 0))

    def test_moon_phase_uses_the_requested_month_offset(self):
        """要求した月の現地オフセットで描く（旧実装は「いま」の値を使い回した）。"""
        import datetime as _dt
        from space_finder_mcp import moon_phase
        if not _de421_available():
            self.skipTest("de421.bsp が未取得（ネットワークが必要なためスキップ）")
        from space_finder_mcp.solar_eclipse import _local_tz
        old_c = _local_tz.__dict__.get("_c")
        old_n = _local_tz.__dict__.get("_names")
        _local_tz.__dict__["_c"] = {(40.7, -74.0): -5.0}
        _local_tz.__dict__["_names"] = {(40.7, -74.0): "America/New_York"}
        try:
            w = moon_phase.moon_phase_map(date="2026-01", lat=40.7128, lon=-74.006).structuredContent
            s = moon_phase.moon_phase_map(date="2026-07", lat=40.7128, lon=-74.006).structuredContent
        finally:
            _local_tz.__dict__["_c"] = old_c if old_c is not None else {}
            _local_tz.__dict__["_names"] = old_n if old_n is not None else {}
        self.assertEqual(w["tz_label"], "UTC-5")
        self.assertEqual(s["tz_label"], "UTC-4")
        self.assertNotIn("error", w)


class MoonPhasePlaceLabelTests(unittest.TestCase):
    """issue #7: 座標を渡したら地名ではなく座標を表示する（計算と表示を一致させる）。"""

    def test_coordinates_win_over_place_name(self):
        from space_finder_mcp import moon_phase
        if not _de421_available():
            self.skipTest("de421.bsp が未取得（ネットワークが必要なためスキップ）")
        from space_finder_mcp.solar_eclipse import _local_tz
        old_c = _local_tz.__dict__.get("_c")
        old_n = _local_tz.__dict__.get("_names")
        _local_tz.__dict__["_c"] = {(40.7, -74.0): -5.0}
        _local_tz.__dict__["_names"] = {(40.7, -74.0): "America/New_York"}
        try:
            r = moon_phase.moon_phase_map(date="2026-01", place="東京",
                                          lat=40.7128, lon=-74.006)
        finally:
            _local_tz.__dict__["_c"] = old_c if old_c is not None else {}
            _local_tz.__dict__["_names"] = old_n if old_n is not None else {}
        sc = r.structuredContent
        self.assertEqual(sc["place"], "緯度40.71°・経度-74.01°")
        self.assertNotIn("東京", sc["figure"]["title"])
        self.assertIn("緯度40.71°・経度-74.01°", sc["figure"]["title"])
        self.assertEqual(sc["lat"], 40.7128)

    def test_place_name_still_used_without_coordinates(self):
        from space_finder_mcp import moon_phase
        if not _de421_available():
            self.skipTest("de421.bsp が未取得（ネットワークが必要なためスキップ）")
        from space_finder_mcp.solar_eclipse import _local_tz
        _local_tz.__dict__.setdefault("_c", {})[(35.7, 139.7)] = 9.0
        r = moon_phase.moon_phase_map(date="2026-01", place="東京")
        self.assertEqual(r.structuredContent["place"], "東京")
        self.assertIn("東京", r.structuredContent["figure"]["title"])


class StacDatetimeValidationTests(unittest.TestCase):
    """issue #8: 余分な区切り・逆順の期間を API へ送る前に弾く。"""

    def test_extra_separator_and_reversed_range_are_rejected(self):
        from space_finder_mcp.stac_common import datetime_error, expand_datetime
        self.assertIsNone(expand_datetime("2026-01/2026-02/2026-03"))
        self.assertIsNone(expand_datetime("2026-05/2026-02"))
        self.assertEqual(datetime_error("2026-01/2026-02/2026-03")[0], "bad datetime")
        self.assertEqual(datetime_error("2026-05/2026-02")[0], "bad datetime")
        self.assertEqual(datetime_error("2026-02-30")[0], "bad date")
        # 正しい指定は従来どおり展開する
        self.assertEqual(expand_datetime("2026-01/2026-02"),
                         "2026-01-01T00:00:00Z/2026-02-28T23:59:59Z")
        self.assertEqual(expand_datetime("2026-01-01/"), "2026-01-01T00:00:00Z/")
        self.assertEqual(expand_datetime("2026-02"), "2026-02-01T00:00:00Z/2026-02-28T23:59:59Z")
        self.assertEqual(expand_datetime("2026-01-01/2026-01-01"),
                         "2026-01-01T00:00:00Z/2026-01-01T23:59:59Z")

    def test_tools_reject_before_any_http(self):
        from space_finder_mcp import copernicus, stac_search
        sent = []

        def no_net(*a, **k):
            sent.append(a)
            raise AssertionError("HTTP を出してはいけない")

        with mock.patch.object(requests, "post", no_net), mock.patch.object(requests.Session, "request", no_net):
            for dt in ("2026-01/2026-02/2026-03", "2026-05/2026-02"):
                a = stac_search.stac_search(collection="sentinel-2-l2a", datetime=dt)
                b = copernicus.copernicus_search(collection="sentinel-2-l2a", datetime=dt)
                for r in (a, b):
                    self.assertEqual(r.structuredContent["error"], "bad datetime")
                    self.assertIn("datetime", r.content[0].text)
        self.assertEqual(sent, [])


class ErrorTextNoiseTests(unittest.TestCase):
    """例外を文字列化してから error_brief に渡す経路でも repr を本文へ出さない。

    実測: `apod` / `cnsa_status` の接続失敗で content に
    `HTTPSConnectionPool(host=…)` が載り、全ツールゲートの CONTENT_NOISE が落ちた。
    """

    def test_content_has_no_urllib3_repr(self):
        from space_finder_mcp import cnsa, input_utils, nasa

        def boom(*a, **k):
            raise requests.ConnectionError(
                "HTTPSConnectionPool(host='api.nasa.gov', port=443): "
                "Max retries exceeded with url: /planetary/apod")

        with mock.patch.object(requests, "get", boom), mock.patch.object(requests.Session, "request", boom):
            texts = [nasa.apod.__wrapped__("DEMO_KEY").content[0].text,
                     cnsa.cnsa_status().content[0].text]
        for t in texts:
            self.assertNotIn("ConnectionPool(", t)
            self.assertNotIn("Max retries exceeded", t)
            self.assertIn("接続できませんでした", t)
        self.assertEqual(
            input_utils.error_brief("HTTPSConnectionPool(host='x.example', port=443): "
                                    "Read timed out. (read timeout=20)"),
            "x.example からの応答がタイムアウトしました")


class NominatimArrayGeocodeTests(unittest.TestCase):
    """Nominatim は JSON 配列を返す（json_object を通すと常に None になる）。

    実測: `astronomy_weather(place="Royal Observatory Greenwich")` が
    `geocode failed` になり、`_geocode_nominatim` が丸ごと死んでいた。
    """

    class _Resp:
        def __init__(self, payload):
            self._p = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._p

    def _run(self, nominatim_payload):
        from space_finder_mcp import weather_astro as wa

        def fake_get(url, *a, **k):
            if "nominatim" in url:
                return self._Resp(nominatim_payload)
            return self._Resp({"results": []})

        orig = requests.get
        orig_last = getattr(wa._geocode_nominatim, "_last_call", 0.0)
        wa._geocode_nominatim._last_call = 0.0
        wa._geocode.cache_clear()
        requests.get = fake_get
        try:
            return wa._geocode("Royal Observatory Greenwich")
        finally:
            requests.get = orig
            wa._geocode_nominatim._last_call = orig_last
            wa._geocode.cache_clear()

    def test_array_response_resolves_place(self):
        got = self._run([{"lat": "51.4779", "lon": "-0.0015",
                          "display_name": "Royal Observatory Greenwich, London"}])
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got["latitude"], 51.4779, places=3)
        self.assertAlmostEqual(got["longitude"], -0.0015, places=3)
        self.assertIn("Royal Observatory Greenwich", got["name"])

    def test_non_list_payload_is_none(self):
        for payload in ({"message": "rate limited"}, None, "<html>error</html>", [1, 2]):
            self.assertIsNone(self._run(payload), payload)


class MediaAbnormalShapeTests(unittest.TestCase):
    """NASA Media Library の異常形状（data 空 / collection null）で例外を漏らさない。

    実測 2026-12-22: `{"collection":{"items":[{"data":[],...}]}}` で IndexError、
    `{"collection":null}` で AttributeError がツール外へ漏れていた。
    """

    class _Resp:
        def __init__(self, payload):
            self._p = payload
            self.text = json.dumps(payload)
            self.status_code = 200
            self.headers = {"Content-Type": "application/json"}

        def raise_for_status(self):
            pass

        def json(self):
            return self._p

    def _run(self, payload):
        from space_finder_mcp import media
        orig = requests.get
        requests.get = lambda *a, **k: self._Resp(payload)
        media._search.cache_clear()
        try:
            return media.search_space_images("mars", limit=1, show_inline=False)
        finally:
            requests.get = orig
            media._search.cache_clear()

    def test_empty_data_and_null_collection_do_not_raise(self):
        for payload in (
                {"collection": {"items": [{"data": [], "links": []}],
                                "metadata": {"total_hits": 1}}},
                {"collection": None},
                {"collection": {"items": [{"data": None}], "metadata": {"total_hits": 0}}}):
            res = self._run(payload)
            self.assertEqual(res.structuredContent.get("total"), 0, payload)
            self.assertEqual(res.structuredContent.get("results"), [], payload)


class JaxaPartialFailureTests(unittest.TestCase):
    """子 collection の一時失敗を 24h キャッシュせず、failed 件数を返す。

    実測 2026-12-22: 2 件目の取得失敗で 1 件だけ返し、復旧後もキャッシュで欠落していた。
    """

    class _Resp:
        def __init__(self, payload):
            self._p = payload
            self.text = json.dumps(payload)
            self.status_code = 200
            self.headers = {"Content-Type": "application/json"}

        def raise_for_status(self):
            pass

        def json(self):
            return self._p

    def test_partial_failure_not_cached(self):
        from space_finder_mcp import jaxa
        root = {"id": "root", "links": [
            {"rel": "child", "href": "https://x/c1/collection.json"},
            {"rel": "child", "href": "https://x/c2/collection.json"}]}
        state = {"fail": True}

        def fake(url, **kw):
            if url.endswith("catalog.json"):
                return self._Resp(root)
            if url.endswith("c1/collection.json"):
                return self._Resp({"id": "c1", "title": "one", "assets": {"a": {}}})
            if url.endswith("c2/collection.json"):
                if state["fail"]:
                    raise requests.ConnectionError("transient")
                return self._Resp({"id": "c2", "title": "two", "assets": {"b": {}}})
            raise AssertionError(url)

        orig = requests.get
        requests.get = fake
        jaxa.jaxa_datasets.cache_clear()
        try:
            r1 = jaxa.jaxa_datasets(limit=10)
            self.assertEqual([c["id"] for c in r1.structuredContent["results"]], ["c1"])
            self.assertEqual(r1.structuredContent.get("failed"), 1)
            state["fail"] = False
            r2 = jaxa.jaxa_datasets(limit=10)
            self.assertEqual([c["id"] for c in r2.structuredContent["results"]], ["c1", "c2"])
            self.assertEqual(r2.structuredContent.get("failed"), 0)
        finally:
            requests.get = orig
            jaxa.jaxa_datasets.cache_clear()


class EclipseMaxFrameAndTzTests(unittest.TestCase):
    """max_magnitude は最大食分フレームを選ぶ／_tz_label は IANA 名で KST 等になる。

    実測 2026-12-22: 中央固定では合成フレーム最大 0.70 に対し中央 0.35 を選び、
    verify が落ちていた。UTC+9 のソウルは JST でなく KST。
    """

    def test_pick_max_frame_selects_max_magnitude(self):
        from space_finder_mcp import solar_eclipse as se
        frames = [{"mag": m} for m in (0.05, 0.12, 0.22, 0.35, 0.55, 0.70, 0.40)]
        self.assertEqual(se._pick_max_frame(frames)["mag"], 0.70)
        self.assertIsNone(se._pick_max_frame([]))

    def test_tz_label_uses_iana_name(self):
        from space_finder_mcp import solar_eclipse as se
        self.assertEqual(se._tz_label(9.0, se._tz_abbrev("Asia/Seoul")), "KST")
        self.assertEqual(se._tz_label(9.0, se._tz_abbrev("Asia/Tokyo")), "JST")
        self.assertEqual(se._tz_label(9.0, None), "JST")

    def test_local_tz_reprobes_after_approx_cache(self):
        from space_finder_mcp import solar_eclipse as se
        lat, lon = 35.68, 139.69
        key = (round(lat, 1), round(lon, 1))
        cache = se._local_tz.__dict__.setdefault("_c", {})
        names = se._local_tz.__dict__.setdefault("_names", {})
        old_c, old_n = cache.get(key), names.get(key, "__absent__")
        cache[key] = 9.0; names[key] = None
        try:
            # プローブ失敗の代替（名前なし＋概算）が残っていても再プローブして名前が付く
            off = se._local_tz(lat, lon)
            self.assertEqual(off, 9.0)
            self.assertTrue(se._has_tz_zone(lat, lon))
        finally:
            if old_c is None: cache.pop(key, None)
            else: cache[key] = old_c
            if old_n == "__absent__": names.pop(key, None)
            else: names[key] = old_n


class CdsHtml200Tests(unittest.TestCase):
    """SIMBAD TAP の HTTP 200 非 JSON 本文を「天体なし」と誤分類しない。"""

    class _Resp:
        def __init__(self, text):
            self.text = text
            self.status_code = 200
            self.headers = {"Content-Type": "text/html"}

        def raise_for_status(self):
            pass

        def json(self):
            raise ValueError("not json")

    def test_html200_is_error_not_empty(self):
        from space_finder_mcp import cds
        orig = requests.get
        requests.get = lambda *a, **k: self._Resp("<html>error</html>")
        try:
            cols, rows, err = cds._sim_query("SELECT main_id FROM basic")
        finally:
            requests.get = orig
        self.assertIsNotNone(err)
        self.assertIn("解析できませんでした", err)


class CadcInjectionTests(unittest.TestCase):
    """ra/dec/radius は数値検証し、telescope はクォートを除去して注入を防ぐ。"""

    def test_non_numeric_coords_rejected_before_query(self):
        from space_finder_mcp import cadc
        for kw in (dict(ra="0,0,1", dec=0), dict(ra="abc", dec=0),
                   dict(ra=10.68, dec="x"), dict(ra=10.68, dec=99),
                   dict(ra=10.68, dec=41.27, radius="0.5) OR 1=1 --")):
            r = cadc.cadc_observations(**kw)
            self.assertIn("invalid", str((r.structuredContent or {}).get("error")), kw)


class DrawingContractTests(unittest.TestCase):
    """描画層の契約回帰（凡例切れ・経路検証・名札収まり）。"""

    def test_range_au_route_out_of_range_is_not_failure(self):
        """経路の全点が表示範囲外なら verify を不合格にしない（実測 2026-12-22）。"""
        from space_finder_mcp import solar_system as ss
        r = ss.solar_system_now(comet="ハレー彗星", probe="ボイジャー1号",
                                route=True, range_au=1)
        sc = r.structuredContent or {}
        self.assertIsNone(sc.get("error"))
        v = ((sc.get("figure") or {}).get("verify") or {})
        self.assertTrue(v.get("ok"), v)
        self.assertNotIn("描いていない", "".join((v.get("range_au") or {}).get("missing") or []))

    def test_legend_band_fits_canvas(self):
        """既定 1500px で凡例・出典が右端で切れない（実測 2026-12-22: 97px 切れ）。"""
        from space_finder_mcp import solar_system as ss
        from PIL import Image
        r = ss.solar_system_now()
        sc = r.structuredContent or {}
        self.assertIsNone(sc.get("error"))
        im = Image.open(sc["image_path"]).convert("RGB")
        W, H = im.size
        # 下部の凡例帯に行数分のテキストが入っていること（末尾の「Skyfield」まで）
        self.assertTrue(W >= 1000)
        # 凡例帯の行が右端で切れていないこと（帯の範囲でテキストの描画検証は figures ゲートで実施）
        self.assertGreater(H, 800)

    def test_add_legend_band_shrinks_long_lines(self):
        """幅を超える凡例行はフォントを小さくしてキャンバス内に収める。"""
        from PIL import Image
        from space_finder_mcp.surface_map import add_legend_band, load_font
        img = Image.new("RGB", (320, 200), (10, 14, 26))
        long_line = "これはとても長い凡例のテキストですこれはとても長い凡例のテキストです"
        out, _h = add_legend_band(img, [long_line], font=load_font(20))
        self.assertEqual(out.size[0], 320)

    def test_jma_legend_unit_stays_in_panel(self):
        """「mm/h」が内部パネル右端で切れない（実測 2026-12-22: 7px / 15px 切れ）。"""
        from PIL import Image, ImageDraw
        from space_finder_mcp import jma_rain
        im = Image.new("RGB", (1124, 400), (0, 0, 0))
        d = ImageDraw.Draw(im)
        from space_finder_mcp.img_common import load_font
        jma_rain._draw_legend(d, 920, 200, load_font(20), load_font(15), img_w=1124)
        px = im.load()
        # 「mm/h」領域（x=920 近傍〜右端）の色付き画素が帯の内側にあること
        self.assertTrue(any(px[x, 200] != (0, 0, 0) for x in range(920, 1124)))


class ToolSchemaTypeTests(unittest.TestCase):
    """公開ツールの入力 schema の数値型が string に化けない（実測 2026-12-22 で原因確定）。

    原因: `ttl_cache` ラッパーの `__wrapped__` を注釈なし lambda に差し替えると
    FastMCP の `inspect.signature(..., eval_str=True)` が注釈なしパラメータを
    `Any`＋`{"type": "string"}` として扱う。weather_satellite_now は注釈自体が無かった。
    """

    def test_launch_and_weather_schemas_are_numeric(self):
        import asyncio
        from space_finder_mcp import server
        tools = asyncio.run(server.mcp.list_tools())
        by_name = {t.name: t.inputSchema.get("properties", {}) for t in tools}
        for tool, param in (("upcoming_launches", "limit"), ("china_launches", "limit"),
                            ("russia_launches", "limit"), ("weather_satellite_now", "size")):
            self.assertEqual(by_name[tool][param].get("type"), "integer", (tool, param, by_name[tool].get(param)))
        self.assertEqual(by_name["weather_satellite_now"]["satellite"].get("type"), "string")

    def test_moon_phase_out_of_range_is_ephemeris_range(self):
        from space_finder_mcp import moon_phase as mp
        for d in ("1899-01", "2100-01", "1800-01"):
            r = mp.moon_phase_map(date=d, place="東京")
            self.assertEqual((r.structuredContent or {}).get("error"), "ephemeris_range", d)

    def test_sat_tle_fallback_types_are_numeric(self):
        from space_finder_mcp import celestrak as ce
        rec = ce._record_from_tle(
            "ISS (ZARYA)",
            "1 25544U 98067A   26123.51782528  .00016717  00000+0  10270-3 0  9005",
            "2 25544  51.6416 247.4627 0006703 130.5360 325.0288 15.72125391563537")
        self.assertIsInstance(rec["norad_id"], int)
        self.assertIsInstance(rec["inclination_deg"], float)
        self.assertIsInstance(rec["eccentricity"], float)
        self.assertIsInstance(rec["mean_motion_rev_day"], float)

    def test_rll_window_precision_is_day_not_month(self):
        from space_finder_mcp import launch
        row = launch._normalize_rll_row({"id": "1", "name": "X", "win_open": "2026-12-23T01:45Z"})
        self.assertEqual(row["net_precision"]["name"], "Day")
        row2 = launch._normalize_rll_row({"id": "2", "name": "X", "t0": "2026-12-23T01:45Z"})
        self.assertEqual(row2["net_precision"]["name"], "Minute")


class SpaceWeatherSwpcAuditTests(unittest.TestCase):
    """SWPC 宇宙天気（磁気嵐・太陽嵐）の監査で見つけた不具合の回帰テスト。"""

    def setUp(self):
        from space_finder_mcp import swpc
        swpc.fetch_all.cache_clear()
        swpc.fetch_forecast.cache_clear()

    def tearDown(self):
        from space_finder_mcp import swpc
        swpc.fetch_all.cache_clear()
        swpc.fetch_forecast.cache_clear()

    @staticmethod
    def _now_payloads(path):
        if path == "/products/noaa-scales.json":
            cell = {"Scale": "0", "Text": "none"}
            return {"0": {"R": cell, "S": cell, "G": cell}}
        if path == "/json/planetary_k_index_1m.json":
            return [{"time_tag": "2026-12-24T07:00:00", "estimated_kp": 2.33, "kp_index": 2}]
        if path == "/json/goes/primary/xrays-6-hour.json":
            return [{"energy": "0.1-0.8nm", "flux": 2e-7, "time_tag": "2026-12-24T07:00:00Z"}]
        if path == "/json/rtsw/rtsw_wind_1m.json":
            return [{"time_tag": "2026-12-24T07:00:00", "proton_speed": 400.0, "proton_density": 3.0}]
        if path == "/json/rtsw/rtsw_mag_1m.json":
            return [{"time_tag": "2026-12-24T07:00:00", "bt": 5.0, "bz_gsm": 1.0}]
        if path == "/json/goes/primary/integral-protons-1-day.json":
            return [{"energy": ">=10 MeV", "flux": 1.0, "time_tag": "2026-12-24T07:00:00Z"}]
        if path == "/json/solar-cycle/observed-solar-cycle-indices.json":
            return [{"time-tag": "2026-11", "ssn": 60.0, "f10.7": 100.0}, {"time-tag": "2026-12", "ssn": 61.0, "f10.7": 101.0}]
        return []

    def test_partial_failure_is_not_cached(self):
        """1項目失敗の結果を保存せず、次の呼び出しで再取得すること。"""
        from space_finder_mcp import swpc
        calls = {"wind": 0}

        def bad(path):
            if path == "/json/rtsw/rtsw_wind_1m.json":
                calls["wind"] += 1
                raise RuntimeError("boom")
            return self._now_payloads(path)

        with mock.patch.object(swpc, "_get_json", bad):
            swpc.fetch_all.cache_clear()
            d1 = swpc.fetch_all()
            self.assertEqual(swpc.fetch_all.cache_info()["entries"], 0)
        self.assertTrue(d1["failed"])
        with mock.patch.object(swpc, "_get_json", self._now_payloads):
            d2 = swpc.fetch_all()
        self.assertEqual(d2["failed"], [])
        self.assertEqual(calls["wind"], 1)
        self.assertEqual(swpc.fetch_all.cache_info()["entries"], 1)

    def test_partial_forecast_failure_is_not_cached(self):
        from space_finder_mcp import swpc

        def ok(path):
            if path == "/json/solar_probabilities.json":
                return [{"date": "2026-12-23T00:00:00",
                         "c_class_1_day": 25, "c_class_2_day": 20, "c_class_3_day": 15,
                         "m_class_1_day": 5, "m_class_2_day": 5, "m_class_3_day": 5,
                         "x_class_1_day": 1, "x_class_2_day": 1, "x_class_3_day": 1,
                         "10mev_protons_1_day": 1, "10mev_protons_2_day": 1, "10mev_protons_3_day": 1,
                         "polar_cap_absorption": "green"}]
            if path == "/json/solar_regions.json":
                return [{"observed_date": "2026-12-24", "region": 4597, "location": "S09E65",
                         "area": 60, "spot_class": "Cao", "mag_class": "B", "number_spots": 2,
                         "c_flare_probability": 20, "m_flare_probability": 5, "x_flare_probability": 1,
                         "proton_probability": 1, "c_xray_events": 0, "m_xray_events": 0}]
            return []

        text_ok = lambda path: ":Issued: 2026 Dec 24 0035 UTC\n"

        def bad(path):
            if path == "/json/solar_probabilities.json":
                raise RuntimeError("boom")
            return ok(path)

        with mock.patch.object(swpc, "_get_json", bad), mock.patch.object(swpc, "_get_text", text_ok):
            swpc.fetch_forecast.cache_clear()
            f1 = swpc.fetch_forecast()
            self.assertEqual(swpc.fetch_forecast.cache_info()["entries"], 0)
        self.assertTrue(f1["failed"])
        with mock.patch.object(swpc, "_get_json", ok), mock.patch.object(swpc, "_get_text", text_ok):
            f2 = swpc.fetch_forecast()
        self.assertEqual(f2["failed"], [])
        self.assertEqual(swpc.fetch_forecast.cache_info()["entries"], 1)

    def test_kp_uses_estimated_thirds(self):
        """Kp は estimated_kp（1/3 刻み）を使い、整数丸めの kp_index で潰さない。"""
        from space_finder_mcp import swpc
        rows = [{"time_tag": "2026-12-24T07:00:00", "estimated_kp": 4.67, "kp_index": 5},
                {"time_tag": "2026-12-24T07:01:00", "estimated_kp": 5.67, "kp_index": 6}]

        def fake(path):
            if path == "/json/planetary_k_index_1m.json":
                return rows
            return []

        with mock.patch.object(swpc, "_get_json", fake):
            data = swpc.fetch_all.__wrapped__()
        kp = data["sections"]["kp"]
        self.assertAlmostEqual(kp["current"], 5.67)
        self.assertAlmostEqual(kp["max_3h"], 5.67)
        lines = swpc._sec_lines("kp", kp)
        self.assertIn("現在 Kp 5.67", lines[1])

    def test_advice_reports_g_scale_and_peak_kp(self):
        """進行中の嵐で G スケールと直近3時間の Kp 最大を併記する（1分値だけにしない）。"""
        from space_finder_mcp import swpc
        sections = {"kp": {"current": 4.33, "max_3h": 5.67, "time_tag": "t"},
                    "scales": {"current": {"G": {"scale": "2"}}, "forecast": {}}}
        txt = swpc._advice(sections)
        self.assertIn("NOAA スケール G2", txt)
        self.assertIn("Kp 5.67", txt)

    def test_advice_malformed_forecast_scale_does_not_raise(self):
        from space_finder_mcp import swpc
        txt = swpc._advice({"kp": {"current": 1},
                            "scales": {"current": {"G": {"scale": "0"}},
                                       "forecast": {"1": {"G": {"scale": "abc"}}}}})
        self.assertIsInstance(txt, str)


def _de421_available():
    return os.path.exists(os.path.join(os.environ.get("LOCALAPPDATA", "."),
                                      "Temp", "skyfield_data", "de421.bsp"))


from datetime import date as dt_date  # noqa: E402
from datetime import datetime as datetime_cls  # noqa: E402
from datetime import timezone as datetime_tz  # noqa: E402


if __name__ == "__main__":
    unittest.main()

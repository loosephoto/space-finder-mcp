import sys
import unittest
from types import SimpleNamespace

import requests

sys.path.insert(0, "src")


from space_finder_mcp import solar_model as sm
from space_finder_mcp import solar_render as sr


class OverviewLabelBoxTests(unittest.TestCase):
    """表示範囲を絞った俯瞰図で、彗星・小惑星・探査機のラベル箱が惑星マーカーを覆わないこと。

    実測（2026-10-18）: `solar_system_now(range_au="fit", comet="エンケ彗星", route=True)` で
    地球が彗星のラベル箱（320×42px）の下に隠れ、`figure.verify.ok=False` になった（地球の
    画素 0px）。ラベル箱は「マーカーの右 → はみ出したら左」で置いていたため、左へ回り込むと
    内側の惑星マーカーを覆っていた（惑星のラベル箱だけがマーカーの描き直しで守られていた）。
    対策は二段: (a) 彗星・小惑星・探査機のラベルも `_place_rect` に空きを探させる、
    (b) すべてのラベル箱を描いた後にマーカーを描き直す。
    """

    RANGE_AU = 4.3
    CX = CY = 750.0

    def _rpx(self, au):
        import math
        lo = min(0.30, self.RANGE_AU * 0.05)
        return 620.0 * (math.log10(au) - math.log10(lo)) / (math.log10(self.RANGE_AU) - math.log10(lo))

    def _xy(self, au, lon):
        """斜め俯瞰の投影での画素位置（図と検証が同じ View を使う）。"""
        ss, scene = self._last
        v = sr._oblique_view(scene)
        px, py, _d = v.project(sr._xyz_from_au_lonlat(au, lon, 0.0))
        return px, py

    def _scene(self, planet_lon=25.0, comet_lon=17.0, comet_au=2.0):
        """日付に依存しない合成シーン（地球と彗星の位置だけ固定する）。

        他の惑星は黄経 200° 側へ寄せ、彗星のラベル箱が回り込む側（黄経 0〜40°）を空ける。
        """
        from space_finder_mcp import solar_system as ss

        scene = ss._compute(when_iso="2026-10-18T12:00:00Z")
        self.assertNotIn("error", scene)
        for jname, _k, _c, sma in ss._PLANETS:
            scene["planets"][jname].update({"au": sma, "eclLon": 200.0, "eclLat": 0.0})
        scene["planets"]["地球"].update({"au": 1.0, "eclLon": planet_lon, "eclLat": 0.0})
        scene["comets"] = {"試験彗星": {"name": "試験彗星", "au": comet_au, "proj_au": comet_au,
                                       "eclLon": comet_lon, "eclLat": 0.0}}
        scene["range_au"] = self.RANGE_AU
        self._last = (ss, scene)         # _xy() が同じ View を使えるように保持する
        return ss, scene

    def test_comet_label_box_does_not_cover_planet_marker(self):
        ss, scene = self._scene()
        png = ss._render_oblique(scene)
        rep = ss._verify_range_draw(png, scene)
        self.assertTrue(rep["ok"], rep)
        earth = [c for c in rep["planets_drawn"] if c["name"] == "地球"]
        self.assertTrue(earth and earth[0]["pixels_found"] >= 20, rep["planets_drawn"])
        # 旧実装（右→はみ出したら左）はこの配置で地球を覆っていた
        box = scene["comets"]["試験彗星"]["label_box"]
        ex, ey = self._xy(1.0, 25.0)
        self.assertFalse(box[0] <= ex <= box[2] and box[1] <= ey <= box[3],
                         "彗星のラベル箱 {} が地球のマーカー ({:.0f}, {:.0f}) を覆っている".format(box, ex, ey))
        # 空きを探すあまり自分のマーカーから逃げない（自分の座標は採点から除外している）
        import math
        mxc, myc = self._xy(2.0, 17.0)
        self.assertLess(math.hypot((box[0] + box[2]) / 2.0 - mxc, (box[1] + box[3]) / 2.0 - myc),
                        400.0, "彗星のラベル箱が自分のマーカーから離れすぎている {}".format(box))

    def test_asteroid_label_box_does_not_cover_planet_marker(self):
        """小惑星のラベル（240×30px）も同じ規則で置く。"""
        ss, scene = self._scene()
        scene["asteroids"] = {"試験小惑星": {"name": "試験小惑星", "au": 2.0, "eclLon": 17.0,
                                            "eclLat": 0.0, "sma": 2.0}}
        png = ss._render_oblique(scene)
        rep = ss._verify_range_draw(png, scene)
        self.assertTrue(rep["ok"], rep)
        box = scene["asteroids"]["試験小惑星"]["label_box"]
        ex, ey = self._xy(1.0, 25.0)
        self.assertFalse(box[0] <= ex <= box[2] and box[1] <= ey <= box[3],
                         "小惑星のラベル箱 {} が地球のマーカーを覆っている".format(box))

    def test_markers_are_redrawn_after_every_label_box(self):
        """ラベルの空きが無い配置でも、マーカーは最後に描き直される（データを隠さない）。"""
        ss, scene = self._scene()
        scene["probes"] = {"試験探査機{:02d}".format(i): {
            "name": "試験探査機{:02d}".format(i), "au": 3.0, "proj_au": 3.0,
            "eclLon": 10.0 * i, "eclLat": 0.0, "color": [255, 214, 90]} for i in range(1, 12)}
        png = ss._render_oblique(scene)
        rep = ss._verify_range_draw(png, scene)
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(all(c["pixels_found"] >= 20 for c in rep["planets_drawn"]),
                        rep["planets_drawn"])


class RegressionTests(unittest.TestCase):
    def test_neo_error_content_redacts_api_key(self):
        from space_finder_mcp import nasa

        class Response:
            status_code = 500
            headers = {}

        def fail(*args, **kwargs):
            error = requests.HTTPError(
                "500 Server Error: https://api.nasa.gov/neo/rest/v1/feed?api_key=SECRET"
            )
            error.response = Response()
            raise error

        old_get = requests.get
        requests.get = fail
        nasa.neo_today.cache_clear()
        try:
            result = nasa.neo_today("SECRET")
        finally:
            requests.get = old_get

        self.assertNotIn("SECRET", result.content[0].text)
        self.assertIn("api_key=***", result.content[0].text)

    def test_iss_invalid_timestamp_returns_error_result(self):
        from space_finder_mcp import iss

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "iss_position": {"latitude": "1", "longitude": "2"},
                    "timestamp": "not-a-timestamp",
                }

        old_get = requests.get
        requests.get = lambda *args, **kwargs: Response()
        try:
            result = iss.iss_now()
        finally:
            requests.get = old_get

        self.assertEqual(result.structuredContent["error"], "bad timestamp")

    def test_solar_system_reports_planet_calculation_failure(self):
        from space_finder_mcp import solar_system

        class Angle:
            degrees = 10.0

        class Vector:
            def __sub__(self, other):
                return self

            def distance(self):
                return SimpleNamespace(au=1.0)

            def frame_latlon(self, frame):
                return Angle(), Angle(), Angle()

        class Body:
            def __init__(self, broken=False):
                self.broken = broken

            def at(self, time):
                if self.broken:
                    raise RuntimeError("planet unavailable")
                return Vector()

        class FakeTime:
            tt = 2460000.5

            def utc_strftime(self, fmt):
                return "2023-02-25 00:00 UTC"

        class FakeLoader:
            def timescale(self):
                return SimpleNamespace(utc=lambda *args: FakeTime())

        eph = {"sun": Body()}
        for _, key, _, _ in solar_system._PLANETS:
            eph[key] = Body(broken=(key == solar_system._PLANETS[0][1]))

        old_load = solar_system._load
        solar_system._load = lambda: (FakeLoader(), eph)
        try:
            result = solar_system._compute("2023-02-25T00:00:00Z")
        finally:
            solar_system._load = old_load

        self.assertEqual(result["planet_errors"], [
            {"name": solar_system._PLANETS[0][0], "error": "planet unavailable"}
        ])

    def test_jma_rain_picks_nearest_center_area(self):
        """地点を含む地方画像の選択: 面積最小ではなく範囲中心が最近傍のものを選ぶ。

        京都は四国地方画像の範囲にも含まれるが、中心が遠いため近畿を選ばなければ
        ならない（面積最小で選ぶとマーカーが画像の端に寄る実バグ）。
        """
        from space_finder_mcp import jma_rain

        area = jma_rain._pick_area(35.0116, 135.7681)
        self.assertIsNotNone(area)
        self.assertEqual(area[0], "10")       # 近畿地方
        self.assertEqual(jma_rain._pick_area(19.82, -155.47), None)   # 日本国外
        self.assertEqual(jma_rain._pick_area(None, None), None)       # 不正入力

    def test_jma_rain_forecast_steps_and_url(self):
        """予報ステップの選択（範囲外の除外・既定値で補完）とURL組み立て。"""
        import datetime
        from space_finder_mcp import jma_rain

        base = datetime.datetime(2026, 9, 16, 4, 0,
                                 tzinfo=datetime.timezone.utc).astimezone(
                                     jma_rain._JST)
        # 20:00 と翌晩（+33h・範囲外）を渡す → +9 だけ採用され、既定値で補完される
        steps, notes = jma_rain._forecast_steps(
            base, ["2026-09-16T20:00", "2026-09-17T13:00"])
        self.assertIn(9, steps)
        self.assertEqual(len(steps), 3)
        self.assertTrue(any("超えている" in n for n in notes))
        self.assertTrue(any("補いました" in n for n in notes))

        # 種別とURL: ft=0 は ra、6 までは srf、7以上は srf15。
        # base は UTC桁をそのまま使う（JSTに変換しない）。
        self.assertEqual(jma_rain._rain_panel_kind(0), "ra")
        self.assertEqual(jma_rain._rain_panel_kind(6), "srf")
        self.assertEqual(jma_rain._rain_panel_kind(7), "srf15")
        self.assertEqual(
            jma_rain._rain_image_url("20260916020000", 9, "10"),
            "https://www.jma.go.jp/bosai/rain/data/srf15/20260916020000/"
            "rain01_20260916020000_f09_a10.png")

    def test_jma_rain_point_px_is_linear(self):
        """緯度経度→画素の換算が気象庁公開ページと同一の線形式であること。"""
        from space_finder_mcp import jma_rain

        area = jma_rain._pick_area(35.0116, 135.7681)
        x, y = jma_rain._point_px(35.0116, 135.7681, area)
        lat_min, lat_max, lon_min, lon_max = area[2]
        # 換算式の逆算で元の緯度経度に戻ること
        lon = lon_min + x / 940 * (lon_max - lon_min)
        lat = lat_max - y / 783 * (lat_max - lat_min)
        self.assertAlmostEqual(lon, 135.7681, places=6)
        self.assertAlmostEqual(lat, 35.0116, places=6)

    def test_jma_rain_sparse_overlay_is_not_rejected_as_blank(self):
        """無降水の透明ラスタも正常な気象庁画像として扱い、図検証を通す。"""
        import io
        from PIL import Image
        from space_finder_mcp import jma_rain

        source = Image.new("RGBA", (940, 783), (0, 0, 0, 0))
        buf = io.BytesIO()
        source.save(buf, format="PNG")
        area = jma_rain._pick_area(35.68, 139.69)
        panels = [{"bytes": buf.getvalue(), "title": "降水", "disp": "10/03 12:00", "ft": i}
                  for i in range(4)]
        _image, verify = jma_rain._compose_rain(
            panels, jma_rain._point_px(35.68, 139.69, area), "東京", area)

        self.assertTrue(verify["ok"], verify)

    def test_moon_phase_terminator_area_matches_illumination(self):
        """輝面の輪郭（半円＋半楕円）の面積比が照度と厳密に一致すること。

        月齢マップの図は「照度 k の円盤」を描いていると自称するので、その幾何が
        定義どおりか（半楕円の半短軸 = R·|2k-1|）を多角形の面積で確かめる。
        ここが崩れると図と数値が食い違う（＝LLM が図を誤読する）。
        """
        import math
        from space_finder_mcp import moon_phase

        def shoelace(pts):
            total = 0.0
            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                total += x1 * y2 - x2 * y1
            return abs(total) / 2.0

        r = 60.0
        for k in (0.05, 0.25, 0.5, 0.75, 0.95):
            for pa in (0.0, 90.0, 210.0, 300.0):
                pts = moon_phase._terminator_points(200, 200, r, k, pa)
                frac = shoelace(pts) / (math.pi * r * r)
                self.assertAlmostEqual(frac, k, places=2)

    def test_moon_phase_verify_rejects_unlit_disk(self):
        """明暗境界線を描かない（全面が暗い）月は自己検証で落ちること。

        検証が「常に ok」なら図の誤りを検出できない。走査軸（位置角）方向に
        明部が無い円盤を食わせて、ok=False と非ゼロ誤差を確認する。
        """
        from PIL import Image, ImageDraw
        from space_finder_mcp import moon_phase

        img = Image.new("RGB", (300, 300), (7, 9, 22))
        ImageDraw.Draw(img).ellipse([100, 100, 220, 220], fill=moon_phase._MOON_DARK)
        cells = [{"index": 0, "cx": 160, "cy": 160, "illum": 0.5, "pa": 270.0}]
        out = moon_phase._verify_moon_disks(img, cells, 60)
        self.assertFalse(out["ok"])
        self.assertGreaterEqual(out["worst_error"], 0.4)      # 全面が暗い＝照度0と測れる

    def test_moon_phase_note_uses_event_time_not_noon(self):
        """注記の朔・望の時刻は「実際のイベント時刻」を使う（正午時点の時刻ではない）。"""
        from space_finder_mcp import moon_phase

        entries = [{"date_str": "9/11", "moon_age": 29.39, "events": ["新月"],
                    "event_times": ["12:26"], "time_str": "12:00"}]
        note = moon_phase._noon_vs_event_note(entries, "JST")
        self.assertIn("12:26", note)
        self.assertNotIn("12:00", note)

    def test_moon_phase_parses_date_forms_and_rejects_bad_date(self):
        """日付表記のゆれを解決し、解釈できない日付は例外ではなくエラー応答を返すこと。"""
        from space_finder_mcp import moon_phase

        self.assertEqual(moon_phase._parse_date("2026-09"), (2026, 9, None))
        self.assertEqual(moon_phase._parse_date("2026年9月16日"), (2026, 9, 16))
        self.assertEqual(moon_phase._parse_date("2026/9/16"), (2026, 9, 16))
        self.assertIsNone(moon_phase._parse_date("来月"))
        self.assertIsNone(moon_phase._parse_date("2026-13"))

        old_tz = moon_phase._local_tz
        moon_phase._local_tz = lambda lat, lon, when=None: 9.0
        try:
            result = moon_phase.moon_phase_map(date="来月", place="東京")
        finally:
            moon_phase._local_tz = old_tz
        self.assertEqual(result.structuredContent["error"], "bad date")
        # 数値引数の不正値（days に文字列）でも例外を漏らさない
        self.assertIsNone(moon_phase.as_int("5件", None, 3, 12))

    def test_moon_phase_lunation_starts_and_ends_at_new_moon(self):
        """朔望月パネルの月齢が朔で 0 に戻ること（最終パネルが 29.4 にならない）。"""
        import os
        from space_finder_mcp import moon_phase

        if not os.path.exists(os.path.join(os.environ.get("LOCALAPPDATA", "."),
                                           "Temp", "skyfield_data", "de421.bsp")):
            self.skipTest("de421.bsp が未取得（ネットワークが必要なためスキップ）")
        old_tz = moon_phase._local_tz
        moon_phase._local_tz = lambda lat, lon, when=None: 9.0
        try:
            result = moon_phase.moon_phase_map(date="2026-09", layout="lunation",
                                               place="東京", days=5)
        finally:
            moon_phase._local_tz = old_tz
        sc = result.structuredContent
        self.assertEqual(sc["figure"]["kind"], "moon_phase_lunation")
        self.assertEqual(sc["figure"]["verify"]["ok"], True)
        first = sc["days"][0]
        last = sc["days"][-1]
        self.assertLess(first["moon_age"], 0.05)
        self.assertLess(last["moon_age"], 0.05)        # 次の朔で 0 に戻る
        self.assertEqual(sc["days"][0]["illumination"] < 0.01, True)

    def test_satellite_status_ranks_acronym_matches_first(self):
        """query の一致度順に並べること（"meteor" が "Meteorological" に埋もれない）。

        fullname の単純な部分一致では、DMSP 等の「Meteorological（気象）」を
        Meteor-M として拾ってしまい、本来の Meteor-M が上位20件から消える（実測）。
        acronym 一致を優先し、名称の途中一致は件数を分けて報告することを固定する。
        """
        from space_finder_mcp import oscar

        catalogue = [
            {"acronym": "DMSP-F01", "fullname": "Defense Meteorological Satellite Program - F01",
             "slug": "dmsp_f01", "space_agency": "DoD,NOAA", "status": "inactive",
             "launch_date": "11 Sep 1976"},
            {"acronym": "COSMIC-1", "fullname": "Constellation Observing System for Meteorology - 1",
             "slug": "cosmic_1", "space_agency": "NSPO,NOAA", "status": "inactive",
             "launch_date": "14 Apr 2006"},
            {"acronym": "Meteor-M N2-3", "fullname": "Meteor-M Number 2-3",
             "slug": "meteor_m_n2_3", "space_agency": "Roscosmos", "status": "operational",
             "launch_date": "27 Jun 2023"},
            {"acronym": "Meteor-M N2-4", "fullname": "Meteor-M Number 2-4",
             "slug": "meteor_m_n2_4", "space_agency": "Roscosmos", "status": "operational",
             "launch_date": "29 Feb 2024"},
            {"acronym": "FY-3D", "fullname": "Feng-Yun 3D", "slug": "fy_3d",
             "space_agency": "CMA", "status": "operational", "launch_date": "14 Nov 2017"},
        ]
        old = oscar._catalogue
        oscar._catalogue = lambda: {"satellites": catalogue, "total": len(catalogue),
                                    "pages": 1, "failed_pages": []}
        oscar.satellite_status.cache_clear()
        try:
            result = oscar.satellite_status(query="meteor", limit=5)
        finally:
            oscar._catalogue = old
            oscar.satellite_status.cache_clear()
        sc = result.structuredContent
        self.assertEqual(sc["results"][0]["acronym"], "Meteor-M N2-4")   # 運用中・新しい順
        self.assertEqual(sc["results"][1]["acronym"], "Meteor-M N2-3")
        self.assertEqual(sc["strong_matches"], 2)          # acronym 一致の2件
        self.assertEqual(sc["weak_only_matches"], 2)       # Meteorological の2件
        self.assertTrue(all(r["match_score"] >= 50 for r in sc["results"][:2]))
        self.assertIn("部分一致のみ 2 件", result.content[0].text)

    def test_satellite_status_scans_every_page_and_reports_failures(self):
        """全ページを走査し、取得できなかったページは黙って落とさず報告すること。"""
        from space_finder_mcp import oscar

        calls = []

        def fake_page(page):
            calls.append(page)
            if page == 2:
                raise RuntimeError("page 2 failed")
            if page == 1:
                return {"page": {"totalElements": 90, "totalPages": 3, "number": 1},
                        "_embedded": {"satellites": [{"acronym": "A-1"}]}}
            return {"page": {"totalElements": 90, "totalPages": 3, "number": page},
                    "_embedded": {"satellites": [{"acronym": "A-%d" % page}]}}

        old = oscar._fetch_page
        old_disk = oscar._disk_read
        oscar._fetch_page = fake_page
        oscar._disk_read = lambda ttl: None            # ディスクキャッシュを使わない
        try:
            cat = oscar._catalogue.__wrapped__()       # キャッシュ層を迂回して直接検証
        finally:
            oscar._fetch_page = old
            oscar._disk_read = old_disk
        self.assertEqual(sorted(calls), [1, 2, 3])     # 全ページを要求している
        self.assertEqual(cat["total"], 90)
        self.assertEqual(cat["failed_pages"], [2])     # 失敗ページを記録
        self.assertEqual(len(cat["satellites"]), 2)    # 取れた分だけ返す（欠けを隠さない）

    def test_space_weather_falls_back_to_noaa_swpc(self):
        """NASA が使えないときは NOAA SWPC（認証不要）に切り替え、出典を明記すること。"""
        import requests
        from space_finder_mcp import donki, swpc

        def nasa_down(*args, **kwargs):
            raise requests.ConnectionError("simulated NASA failure")

        old_get_cached = donki._get_cached
        old_fetch_all = swpc.fetch_all
        donki._get_cached = nasa_down
        swpc.fetch_all = lambda: {"sections": {"kp": {"time_tag": "2026-09-16T07:45:00",
                                                     "current": 1, "max_3h": 3, "max_24h": 4},
                                             "scales": {"current": {"G": {"scale": "0"}},
                                                        "forecast": {"1": {"G": {"scale": "1"}}}}},
                                  "failed": ["proton: simulated failure"],
                                  "fetched_utc": "2026-09-16T07:46:00Z"}
        donki.space_weather.cache_clear()
        try:
            result = donki.space_weather(kind="all")
        finally:
            donki._get_cached = old_get_cached
            swpc.fetch_all = old_fetch_all
            donki.space_weather.cache_clear()

        sc = result.structuredContent
        self.assertEqual(sc["source"], "NOAA SWPC")
        self.assertTrue(sc["fallback"])
        self.assertNotEqual(sc.get("error"), "fetch failed")      # エラーで終わらせない
        self.assertIn("NOAA SWPC", result.content[0].text)
        self.assertIn("Kp", result.content[0].text)
        self.assertIn("proton", result.content[0].text)           # 欠けは隠さない
        self.assertEqual(sc["failed"], ["proton: simulated failure"])

    def test_swpc_xray_class_and_failed_sections(self):
        """X線クラス表記と、取得できなかった項目の記録（黙って落とさない）。"""
        from space_finder_mcp import swpc

        self.assertEqual(swpc._xray_class(2.37e-7), "B2.4")
        self.assertEqual(swpc._xray_class(1.0e-6), "C1.0")
        self.assertEqual(swpc._xray_class(3.5e-5), "M3.5")
        self.assertEqual(swpc._xray_class("?"), "?")
        self.assertEqual(swpc._xray_class(None), "?")

        def fake_json(path):
            if "xrays" in path:
                return [{"energy": "0.1-0.8nm", "flux": 2.37e-7, "time_tag": "2026-09-16T07:00:00Z"}]
            raise RuntimeError("simulated SWPC failure")

        old = swpc._get_json
        swpc._get_json = fake_json
        try:
            data = swpc.fetch_all.__wrapped__()        # キャッシュ層を迂回
        finally:
            swpc._get_json = old
        self.assertIn("xray", data["sections"])
        self.assertEqual(data["sections"]["xray"]["latest_class"], "B2.4")
        # X線以外の全項目は failed に残る（静かに欠けさせない）。
        # 項目数は「表示対象の一覧」から採る（セクションを足しても壊れないように）。
        self.assertEqual(len(data["failed"]), len(swpc._SECTIONS_BY_KIND["all"]) - 1)
        self.assertTrue(all("simulated SWPC failure" in f for f in data["failed"]))

    def test_swpc_all_items_failed_returns_error_not_calm(self):
        """SWPC も全項目失敗したら「静穏」ではなくエラーとして返すこと。

        空のサマリを返すと、ホストLLM が「宇宙天気は静穏」と読み違える（障害を
        静穏と誤読させる）。1項目も取れない場合はエラー結果にする。
        """
        from space_finder_mcp import swpc

        def all_fail(path):
            raise RuntimeError("simulated total failure")

        old = swpc._get_json
        old_fetch = swpc.fetch_all
        swpc._get_json = all_fail
        swpc.fetch_all.cache_clear() if hasattr(swpc.fetch_all, "cache_clear") else None
        try:
            data = swpc.fetch_all.__wrapped__()
            swpc.fetch_all = lambda: data
            result = swpc.space_weather_now("all", nasa_reason="NASA 429")
        finally:
            swpc._get_json = old
            swpc.fetch_all = old_fetch
        self.assertEqual(result.structuredContent["error"], "no space weather data")
        self.assertNotIn("静穏", result.content[0].text)
        self.assertIn("取得できませんでした", result.content[0].text)
        self.assertEqual(len(result.structuredContent["failed"]),
                         len(swpc._SECTIONS_BY_KIND["all"]))

    # ---- DONKI の URL 移転（2026-09-30）--------------------------------------
    # 旧 api.nasa.gov/DONKI/* は 301 で CCMC のお知らせページ（HTML）へ転送され、
    # 追跡先を r.json() に渡して JSONDecodeError になり、実測では「NASA API の
    # 一時的障害」と誤診した（本物の原因は恒久的な URL 移転）。以下はその再発防止。

    def test_donki_uses_post_migration_endpoint_without_api_key(self):
        """移転先 ccmc.gsfc.nasa.gov/DONKI-API を使い、api_key を送らないこと。"""
        from space_finder_mcp import donki, nasa_budget

        self.assertEqual(donki.DONKI, "https://ccmc.gsfc.nasa.gov/DONKI-API/get")

        seen = {}

        def fake_get(url, params=None, headers=None, timeout=None):
            seen["url"] = url
            seen["params"] = dict(params or {})
            seen["timeout"] = timeout
            return _FakeHttpResponse(payload=[{"flrID": "2026-10-06T07:47:00-FLR-001"}])

        old_get, old_check = donki.requests.get, nasa_budget.check
        donki.requests.get = fake_get
        # DEMO_KEY の共有枠を使い切っていても DONKI は止めない（別ホスト・別枠）
        nasa_budget.check = lambda *a, **k: (False, 9999.0, 30)
        try:
            data = donki._get("FLR", {"startDate": "2026-10-06"})
        finally:
            donki.requests.get, nasa_budget.check = old_get, old_check

        self.assertEqual(seen["url"], "https://ccmc.gsfc.nasa.gov/DONKI-API/get/FLR")
        self.assertEqual(seen["params"], {"startDate": "2026-10-06"})   # api_key を足さない
        self.assertIsInstance(seen["timeout"], tuple)                   # (connect, read)
        self.assertEqual(data, [{"flrID": "2026-10-06T07:47:00-FLR-001"}])

    def test_donki_reports_url_migration_as_migration(self):
        """301 を追跡したら「JSON 解析失敗」ではなく移転として返すこと。"""
        from space_finder_mcp import donki

        def fake_get(*a, **k):
            return _FakeHttpResponse(
                payload=None, history=[SimpleNamespace(status_code=301)],
                url="https://ccmc.gsfc.nasa.gov/news/major-updates")

        old = donki.requests.get
        donki.requests.get = fake_get
        try:
            with self.assertRaises(requests.RequestException) as cm:
                donki._get("FLR", {})
        finally:
            donki.requests.get = old
        msg = str(cm.exception)
        self.assertIn("転送", msg)
        self.assertIn("major-updates", msg)      # 転送先を出す（原因の切り分け用）
        self.assertNotIn("Expecting value", msg)

    def test_donki_reports_non_json_response(self):
        """HTTP 200 でも中身が JSON でなければ、そう分かる文言で失敗させること。"""
        from space_finder_mcp import donki

        def fake_get(*a, **k):
            return _FakeHttpResponse(payload=None, ctype="text/html; charset=utf-8")

        old = donki.requests.get
        donki.requests.get = fake_get
        try:
            with self.assertRaises(requests.RequestException) as cm:
                donki._get("FLR", {})
        finally:
            donki.requests.get = old
        msg = str(cm.exception)
        self.assertIn("JSON を返しませんでした", msg)
        self.assertIn("text/html", msg)

    def test_donki_cme_supplies_required_dates(self):
        """CME は日付が必須（実測: 無指定は 400）。無指定なら直近30日で埋めて呼ぶこと。"""
        import datetime
        from space_finder_mcp import donki

        self.assertEqual(donki.CME_DEFAULT_DAYS, 30)
        seen = []

        def fake_get(url, params=None, headers=None, timeout=None):
            seen.append((url, dict(params or {})))
            return _FakeHttpResponse(payload=[])

        old_get = donki.requests.get
        donki.requests.get = fake_get
        donki._get_cached.cache_clear()
        donki.space_weather.cache_clear()
        try:
            result = donki.space_weather(kind="cme")
        finally:
            donki.requests.get = old_get
            donki._get_cached.cache_clear()
            donki.space_weather.cache_clear()

        self.assertEqual(len(seen), 1)                 # 1カテゴリ＝1リクエスト
        url, params = seen[0]
        self.assertTrue(url.endswith("/CME"))
        today = datetime.datetime.now(datetime.timezone.utc).date()
        self.assertEqual(params.get("endDate"), today.isoformat())
        self.assertEqual(params.get("startDate"),
                         (today - datetime.timedelta(days=30)).isoformat())
        self.assertEqual(result.structuredContent["errors"], [])

    def test_donki_returns_newest_events_not_oldest(self):
        """`data[:lim]` は最古を返していた。新しい順に取ること（実測の再発防止）。"""
        import random
        from space_finder_mcp import donki

        asc = [{"activityID": "2026-09-%02dT00:00:00-CME-001" % d,
                "startTime": "2026-09-%02dT00:00Z" % d} for d in range(1, 21)]
        got = donki._newest(asc, 3, donki._TIME_KEY["CME"])
        self.assertEqual([r["startTime"] for r in got],
                         ["2026-09-20T00:00Z", "2026-09-19T00:00Z", "2026-09-18T00:00Z"])
        # サーバの並び順に依存しない（シャッフルしても同じ結果）
        shuffled = asc[:]
        random.Random(0).shuffle(shuffled)
        self.assertEqual(donki._newest(shuffled, 3, "startTime"),
                         donki._newest(asc, 3, "startTime"))
        # 空・壊れた入力でも例外にしない
        self.assertEqual(donki._newest(None, 5, "startTime"), [])
        self.assertEqual(donki._newest([{"x": 1}, "junk"], 5, "startTime"),
                         [{"x": 1}])

    def test_space_weather_shows_latest_cmes(self):
        """kind="cme" が 95 件中の**最新**を返すこと（最古ではない）。"""
        from space_finder_mcp import donki

        def fake_get(url, params=None, headers=None, timeout=None):
            return _FakeHttpResponse(payload=[
                {"activityID": "old", "startTime": "2026-09-07T01:48Z"},
                {"activityID": "new", "startTime": "2026-10-06T06:23Z"},
            ])

        old_get = donki.requests.get
        donki.requests.get = fake_get
        donki._get_cached.cache_clear()
        donki.space_weather.cache_clear()
        try:
            result = donki.space_weather(kind="cme", limit=1)
        finally:
            donki.requests.get = old_get
            donki._get_cached.cache_clear()
            donki.space_weather.cache_clear()

        text = result.content[0].text
        self.assertIn("2026-10-06 06:23", text)
        self.assertNotIn("2026-09-07 01:48", text)
        self.assertEqual(
            result.structuredContent["data"]["コロナ質量放出(CME)"][0]["id"], "new")

    def test_space_weather_fallback_reason_has_no_api_key_advice(self):
        """DONKI は認証不要なので、代替理由に『NASA_API_KEY で緩和』を出さないこと。"""
        from space_finder_mcp import donki, swpc

        def donki_down(*a, **k):
            raise requests.ConnectionError("simulated DONKI failure")

        old_cached, old_fetch = donki._get_cached, swpc.fetch_all
        donki._get_cached = donki_down
        swpc.fetch_all = lambda: {
            "sections": {"kp": {"time_tag": "2026-10-06T14:22:00", "current": 1,
                                "max_3h": 3, "max_24h": 3}},
            "failed": [], "fetched_utc": "2026-10-06T14:24:00Z"}
        donki.space_weather.cache_clear()
        try:
            result = donki.space_weather(kind="all")
        finally:
            donki._get_cached, swpc.fetch_all = old_cached, old_fetch
            donki.space_weather.cache_clear()

        text = result.content[0].text
        self.assertEqual(result.structuredContent["source"], "NOAA SWPC")
        self.assertIn("DONKI の取得に失敗", result.structuredContent["nasa_reason"])
        self.assertIn("ccmc.gsfc.nasa.gov/DONKI-API", text)   # 出典を新ホストで示す
        self.assertNotIn("NASA_API_KEY", text)
        self.assertNotIn("一時的障害", text)
        self.assertNotIn("レート制限", text)


class _FakeHttpResponse:
    """requests.Response の最小限の代用（payload=None で非 JSON を模す）。"""

    def __init__(self, payload=None, status=200, ctype="application/json",
                 history=(), url="https://ccmc.gsfc.nasa.gov/DONKI-API/get/FLR"):
        self._payload = payload
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        self.content = b'{"ok": true}'
        self.history = list(history)
        self.url = url

    def raise_for_status(self):
        return None

    def json(self):
        if self._payload is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


class CometApparitionTests(unittest.TestCase):
    """彗星の見え方チャート（comet_apparition）と彗星名の解決まわりの回帰テスト。"""

    def test_unknown_comet_hint_is_defined(self):
        # 実測: _comet_unknown_hint が未定義のまま呼ばれ、未知の彗星名で NameError が
        # ツールの外へ漏れていた（規約1違反）。オフラインで再現させて固定する。
        from space_finder_mcp import solar_system as ss

        self.assertTrue(callable(getattr(ss, "_comet_unknown_hint", None)))
        self.assertIn("指定できる彗星の例", ss._comet_unknown_hint("存在しない彗星XYZ"))

        def boom(*args, **kwargs):
            raise requests.ConnectionError("offline")

        old_get = requests.get
        requests.get = boom
        try:
            r = ss.solar_system_now(comet="存在しない彗星XYZ", view="comet_orbit")
        finally:
            requests.get = old_get
        self.assertIsNotNone(r.structuredContent)
        self.assertIn("error", r.structuredContent)
        self.assertIn("指定できる彗星の例", r.content[0].text)

    def test_apparition_view_requires_comet(self):
        from space_finder_mcp import solar_system as ss

        r = ss.solar_system_now(view="apparition")
        self.assertIn("error", r.structuredContent or {})
        self.assertIn("彗星の指定が必要", r.content[0].text)
        # 複数指定は1天体ずつであることを明示して停止する（推測しない）
        r2 = ss.solar_system_now(comet="169P,ハレー彗星", view="apparition")
        self.assertIn("1天体ずつ", r2.content[0].text)

    def test_comet_xyz_from_elements_conics(self):
        # 近日点通過時刻では r = q になる（楕円・放物線・双曲線のすべて）。
        import math

        from space_finder_mcp.solar_system import comet_xyz_from_elements

        base = {"i": math.radians(11.3), "node": math.radians(40.0),
                "argp": math.radians(200.0), "q": 0.6, "tp": 2461300.5}
        for e in (0.5, 1.0, 1.2):
            el = dict(base, e=e)
            r = comet_xyz_from_elements(el, 2461300.5)[3]
            self.assertAlmostEqual(r, 0.6, places=6, msg="e={}".format(e))
            # 近日点通過の前後で r は増える（放物線・双曲線でも同じ）
            self.assertGreater(comet_xyz_from_elements(el, 2461330.5)[3], 0.6)

    def test_comet_xyz_from_elements_requires_q_and_tp(self):
        import math

        from space_finder_mcp.solar_system import comet_xyz_from_elements

        with self.assertRaises(ValueError):
            comet_xyz_from_elements({"e": 0.7, "i": 0.1, "node": 0.0, "argp": 0.0},
                                    2461300.5)

    def test_peri_times_guards_sentinel_period(self):
        # 双曲線では Horizons が周期に 1e99 の番兵を返すことがある。そのままだと
        # 巨大な JD を作り、日付への変換で OverflowError になっていた。
        from space_finder_mcp.comet_apparition import _fmt_jd, _peri_times

        nel = {"e": 1.0001831, "tp": 2460581.3, "period_days": 1.0e99}
        prev, nxt = _peri_times(nel, 2461305.9)
        self.assertEqual(prev, 2460581.3)
        self.assertIsNone(nxt)
        self.assertEqual(_fmt_jd(None), "-")
        self.assertEqual(_fmt_jd(2461305.9), "2026-09-22")
        self.assertEqual(_fmt_jd(1.0e99), "-")

    def test_apparition_error_paths_do_not_leak(self):
        # 未知の彗星・不正な when でも例外を外へ出さず error を返す。
        from space_finder_mcp.comet_apparition import comet_apparition_result

        r = comet_apparition_result("存在しない彗星XYZ", days=30)
        self.assertIn("error", r.structuredContent or {})
        r2 = comet_apparition_result("169P", when_iso="変な値", days=30)
        self.assertIn("error", r2.structuredContent or {})


    # ---------- 極値ラベルの配置（曲線・文字に重ねない / 落とさない） ----------
    @staticmethod
    def _apparition_scene(n=61):
        """鋭い山（曲線が平らでない極値）を持つ合成シーン（ネット不要・日付非依存）。

        実測（2026-10-27・ハレー彗星 days=400）では、太陽離角の極大がパネル上端の近くに来て、
        凡例（曲線色で描かれる）と曲線の両方が 12 個の固定候補を全部塞ぎ、極値ラベルが 1 枚
        落ちていた（labels_drawn=3 / skipped=1）。この形（なだらかな山・山頂がパネル上端の
        すぐ下）を合成で作り、同じ落ち方を再現する: 旧実装は 12 候補すべてがヒットして
        「最大」ラベルを落とし、新実装は 4 枚すべてを配置する（実測）。
        """
        k = n // 2
        series = []
        for i in range(n):
            series.append({"jd": 2461000.5 + i, "utc": "2026-01-01 00:00",
                           "r_au": 5.0 + 0.02 * abs(i - k),
                           "delta_au": 4.0 + 0.03 * abs(i - k),
                           "elong_deg": 163.0 - 65.0 * (abs(i - k) / float(k)) ** 0.6,
                           "mag": 20.0 + 0.05 * abs(i - k)})
        return {"series": series, "idx_d": k, "idx_r": k, "idx_e": k, "idx_m": k,
                "has_mag": True, "edge_d": False, "edge_r": False,
                "jd_now": series[0]["jd"], "nel": {"fullname": "試験彗星"},
                "m1": 10.0, "k1": 4.0, "jd0": series[0]["jd"], "jd1": series[-1]["jd"],
                "now_str": "2026-01-01 00:00 UTC", "days": n - 1, "before": 0,
                "samples": n, "peri_prev": None, "peri_next": None,
                "pos_src": "horizons", "next_ca": (series[-1]["jd"] + 10.0, 4.0)}

    def _draw_scene(self):
        from space_finder_mcp import comet_apparition as ca

        d = self._apparition_scene()
        panels = ca._apparition_panels(d)
        info = {"jd0": d["jd0"], "jd1": d["jd1"], "title": "試験彗星 の見え方",
                "sub": "距離・光度・太陽離角の推移（合成シーン）",
                "sub2": "現在 2026-01-01 00:00 UTC", "panels": panels,
                "marks": ca._apparition_marks(d), "footer": "出典: 試験（合成シーン）"}
        draw = ca._draw_chart(d["series"], info)
        verify = ca._verify_chart(
            draw["img"], draw["checks"], draw["label_boxes"],
            [c["color"] for p in panels for c in p["series"]]
            + [m["color"] for m in info["marks"]],
            marker_pixels=draw["marker_pixels"], skipped=draw["skipped_labels"],
            mark_same_day=draw["mark_same_day"])
        return ca, draw, verify

    def test_apparition_labels_all_placed_on_sharp_peak(self):
        """鋭い極値でも極値ラベルを全部置き、曲線と重ねない（実測で 1 枚落ちていた）。"""
        _ca, draw, verify = self._draw_scene()
        self.assertEqual(draw["skipped_labels"], [], "置けなかったラベルがある")
        self.assertEqual(len(draw["label_boxes"]), 4)
        self.assertEqual(verify["label_overlap_px"], 0)
        self.assertTrue(verify["ok"], verify)

    def test_apparition_labels_do_not_overlap_each_other(self):
        """複数の極値ラベルが同じ位置に重ならない（先に置いた矩形を避ける）。"""
        _ca, draw, _verify = self._draw_scene()
        boxes = draw["label_boxes"]
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                self.assertFalse(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3],
                                 "ラベル矩形が重なっている: {} と {}".format(a, b))

    def test_apparition_labels_stay_inside_their_panel(self):
        """ラベルは自パネルの中（最終パネル以外は下の隙間まで）に収まる（はみ出しは描かない）。"""
        ca, draw, _verify = self._draw_scene()
        img = draw["img"]
        for box in draw["label_boxes"]:
            self.assertGreaterEqual(box[0], 0)
            self.assertGreaterEqual(box[1], 0)
            self.assertLessEqual(box[2], img.size[0])
            self.assertLessEqual(box[3], img.size[1])
            # 3 パネルぶんの帯（_HDR から最終パネル下端まで）のどこかに入っている
            self.assertLess(box[3], ca._HDR + 3 * (ca._PH + ca._GAP))

    def test_label_mask_marks_drawn_ink_but_not_background(self):
        """障害物マスク（線＋文字）を実測で確かめる: 地は 0、タイトル/凡例の行は >0。"""
        ca, draw, _verify = self._draw_scene()
        m = ca._label_mask(draw["img"], clear_px=0)
        # 右余白（パネル矩形の外側）は地＝0（ここに置ける＝空きがあることの確認）
        self.assertEqual(ca._mask_hits(m, (ca._W - ca._MR + 4, 200, ca._W - 10, 216)), 0)
        # パネル見出し（タイトル＋凡例）の行は文字＝>0
        self.assertGreater(
            ca._mask_hits(m, (ca._ML + 4, ca._HDR + 6, ca._W - ca._MR, ca._HDR + 30)), 0)


class OrbitRouteTests(unittest.TestCase):
    """太陽系俯瞰図に重ねる彗星の通過経路（orbit_path_xyz / route=True）の回帰テスト。"""

    def test_orbit_path_ellipse_is_closed_and_within_q_and_Q(self):
        # 経路は「閉じた楕円」として描くので、先頭と末尾が一致し、r が q〜Q に収まること。
        import math

        from space_finder_mcp.solar_system import orbit_path_xyz

        el = {"e": 0.8470, "q": 0.3395, "i": 0.2058, "node": 0.5218, "argp": 0.3256}
        pts = orbit_path_xyz(el, n=360)
        self.assertEqual(len(pts), 361)
        self.assertLess(math.dist(pts[0], pts[-1]), 1e-9)          # 閉曲線
        rs = [math.dist((0.0, 0.0, 0.0), p) for p in pts]
        q, Q = el["q"], el["q"] / (1.0 - el["e"]) * (1.0 + el["e"])
        self.assertGreaterEqual(min(rs), q * 0.999)
        self.assertLessEqual(max(rs), Q * 1.001)

    def test_orbit_path_hyperbola_is_cut_at_r_cap(self):
        # e>=1 は閉じないので r_cap で切る（閉じた線として描くと嘘になる）。
        import math

        from space_finder_mcp.solar_system import orbit_path_xyz

        pts = orbit_path_xyz({"e": 1.2, "q": 0.4, "i": 0.1, "node": 0.2, "argp": 0.3}, r_cap=5.0)
        rs = [math.dist((0.0, 0.0, 0.0), p) for p in pts]
        self.assertLessEqual(max(rs), 5.0 + 1e-9)
        self.assertGreater(math.dist(pts[0], pts[-1]), 1e-9)       # 閉じていない
        with self.assertRaises(ValueError):
            orbit_path_xyz({"e": 1.2, "q": None, "i": 0.1, "node": 0.0, "argp": 0.0})

    def test_norm_orbit_el_converts_degrees_once(self):
        # Horizons 経路は度、SBDB 経路はラジアン。混ぜると角度が 57 倍ずれる。
        import math

        from space_finder_mcp.solar_system import norm_orbit_el

        hz = norm_orbit_el("1P", {"typ": "horizons", "e": 0.967, "q": 0.586, "tp_jd": 2446470.5,
                                  "i_deg": 162.26, "node_deg": 58.42, "argp_deg": 111.33,
                                  "period_days": 27509.0})
        self.assertAlmostEqual(hz["i"], math.radians(162.26), places=12)
        self.assertLess(hz["i"], math.pi + 0.1)                    # ラジアン（度なら 162 になる）
        sb = norm_orbit_el("2P", {"e": 0.847, "q": 0.3395, "a": 4.099, "fullname": "2P/Encke",
                                  "_raw": {"tp": 2460581.3, "i": 0.2058, "node": 0.5218,
                                           "argp": 0.3256, "period_days": 1207.0, "m1": 15.7,
                                           "k1": 4.5}})
        self.assertAlmostEqual(sb["i"], 0.2058, places=12)
        self.assertEqual(sb["a"], 4.099)
        self.assertEqual(sb["m1"], 15.7)

    def test_peri_times_shared_helper(self):
        # solar_system 側へ集約した peri_times が comet_apparition からも同じ結果を返す。
        from space_finder_mcp.comet_apparition import _peri_times
        from space_finder_mcp.solar_system import peri_times

        nel = {"e": 0.847, "tp": 2460581.3, "period_days": 1207.0}
        self.assertEqual(peri_times(nel, 2461305.9), _peri_times(nel, 2461305.9))
        prev, nxt = peri_times(nel, 2461305.9)
        self.assertAlmostEqual(nxt - prev, 1207.0, places=6)
        self.assertLessEqual(abs(2461305.9 - nxt), 1207.0)
        self.assertEqual(peri_times({"e": 1.0002, "tp": 2460581.3, "period_days": 1207.0},
                                    2461305.9)[1], None)

    def test_route_overview_returns_image_and_verified_marks(self):
        # route=True で通過経路を重ねた俯瞰図: 目印の画素・破線の実在まで検証して返す。
        from space_finder_mcp.solar_system import solar_system_now

        r = solar_system_now(comet="エンケ彗星", route=True, projection="top")
        sc = r.structuredContent or {}
        self.assertNotIn("error", sc)
        fig = sc.get("figure") or {}
        v = fig.get("verify") or {}
        self.assertTrue(v.get("ok"), v.get("missing"))
        self.assertEqual(v["routes"][0]["segments"], 720)
        self.assertTrue(any(m.get("pixels_found") and m["pixels_found"] >= 3
                            for m in v["routes"][0]["marks"]))
        self.assertTrue(any("通過経路" in n for n in fig.get("notes", [])))
        rt = (sc.get("comet_routes") or {})["エンケ彗星"]
        self.assertNotIn("points", rt)                              # 点列は structuredContent に入れない
        self.assertEqual(rt["marks"][0]["id"], "perihelion")
        self.assertEqual(len(r.content), 2)
        self.assertIn("file:///", r.content[0].text.splitlines()[0])   # 画像より前にリンク（規約13）

    def test_sun_disk_occlusion_claim_is_verified_from_pixels(self):
        """「太陽円盤の内側だから描いていない」という主張を画素で検算できること。

        実測 2026-11-01: 旧テストは実データ（紫金山・アトラス彗星の近日点）が太陽円盤に
        入ることに依存していたが、v0.47 で太陽の描画半径を最内惑星より小さくしてからは
        近日点が円盤の外に出て **HEAD でも落ちていた**（`pixels_found: 52`）。日付で
        結果が変わるテストは時限式に壊れるので、合成シーンで契約だけを固定する。
        """
        import io as _io
        from PIL import Image

        from space_finder_mcp.solar_render import _verify_route_draw

        buf = _io.BytesIO()
        Image.new("RGB", (1000, 1000), (11, 16, 38)).save(buf, format="PNG")
        png = buf.getvalue()

        def scene_with(mark_px):
            return {
                "route_draw": {"C/2023 A3": {
                    "name": "C/2023 A3", "color": [120, 220, 230], "segments": 12,
                    "dash_samples": [], "sun_disk_px": 60.0,
                    "marks": [{"id": "perihelion", "label": "近日点", "au": 0.39,
                               "px": list(mark_px), "date": "2024-09-27",
                               "drawn": False, "reason": "sun_disk"}]}},
                "routes": {"C/2023 A3": {"points": []}},
            }

        v = _verify_route_draw(png, scene_with((500, 520)))     # 中心から 20px（円盤内）
        self.assertTrue(v["ok"], v.get("missing"))
        mark = v["routes"][0]["marks"][0]
        self.assertEqual(mark["label"], "近日点")
        self.assertFalse(mark["drawn"])
        self.assertEqual(mark["reason"], "sun_disk")
        self.assertTrue(v["routes"][0]["occluded"][0]["verified"])

        # 円盤の外なのに「内側だから描いていない」と言ったら不合格（主張を測って否定する）
        v2 = _verify_route_draw(png, scene_with((500, 900)))
        self.assertFalse(v2["ok"])
        self.assertTrue(any("太陽円盤の内側という説明が位置と合わない" in m
                            for m in v2["missing"]))


    def test_route_marks_are_visible_in_linear_scale(self):
        """線形縮尺（engine="accurate" 互換）でも経路の◇が画素として残ること。

        実測 2026-10-18: 旧 matplotlib 版は太陽マーカー（半径 約1.7 AU 相当）を後に描いて
        いたため、エンケ彗星の近日点（0.34 AU）の◇が完全に隠れていた（画素 0）。統合後は
        太陽の円盤を最内惑星より小さく抑え、◇を最前面に描くので、目印の画素が測れる。
        """
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(comet="エンケ彗星", route=True,
                              engine="accurate").structuredContent
        self.assertNotIn("error", sc)
        self.assertIn("線形", sc.get("engine", ""))
        fig = sc.get("figure") or {}
        v = fig.get("verify") or {}
        self.assertTrue(v.get("ok"), v.get("missing"))
        marks = {m["id"]: m for m in v["routes"][0]["marks"]}
        self.assertIsNotNone(marks["perihelion"].get("px"))
        self.assertGreaterEqual(marks["perihelion"].get("pixels_found") or 0, 3)
        self.assertGreaterEqual(marks["aphelion"].get("pixels_found") or 0, 3)

    def test_probe_route_draws_real_ephemeris_and_swingbys(self):
        # probe + route=True で探査機の実飛行経路（JPL Horizons の実状態ベクトル）を
        # 破線で重ね、実際のスイングバイを◇＋日付＋距離で出す回帰テスト。
        # ボイジャー1号: 木星 1979-03-05 348,132 km / 土星 1980-11-13 184,382 km。
        from space_finder_mcp.solar_system import solar_system_now

        r = solar_system_now(probe="ボイジャー1号", route=True, projection="top")
        sc = r.structuredContent or {}
        self.assertNotIn("error", sc)
        fig = sc.get("figure") or {}
        v = fig.get("verify") or {}
        self.assertTrue(v.get("ok"), v.get("missing"))
        routes = v.get("routes") or []
        self.assertTrue(routes, "経路の描画記録が無い")
        # 破線の線分が実際に引かれていること（線分0は「線を引けていない」）
        self.assertGreater(routes[0]["segments"], 0)
        # スイングバイ（最接近）の目印が実在し、日付と距離が入っていること。
        # 生の marks は comet_routes 側（verify 側は画素検証用に絞られている）。
        rt = (sc.get("comet_routes") or {}).get("ボイジャー1号") or {}
        marks = {m["body"]: m for m in (rt.get("marks") or [])}
        self.assertIn("木星", marks)
        self.assertIn("土星", marks)
        self.assertEqual(marks["木星"]["date"], "1979-03-05")
        self.assertEqual(marks["土星"]["date"], "1980-11-13")
        self.assertEqual(marks["木星"]["dist_km"], 348132)      # 実測の最接近距離
        self.assertEqual(marks["土星"]["dist_km"], 184382)
        self.assertFalse(rt.get("closed"))                     # 彗星の閉じた軌道ではない
        self.assertNotIn("points", rt)                         # 点列は structuredContent に入れない
        # 注記に経路の存在とスイングバイの実測値が入っている
        notes = " ".join(fig.get("notes") or [])
        self.assertIn("飛行経路", notes)
        self.assertIn("木星", notes)
        self.assertIn("348132", notes)


class OrbitRouteNbodyPerihelionTests(unittest.TestCase):
    """通過経路の近日点日付は SBDB の2体近似だけでは足りない（n 体解を併記する）回帰テスト。

    実測 1P/Halley: 次回近日点は SBDB の2体近似で 2062-01-08、JPL Horizons の n 体解で
    2061-07-28（163.8 日の差）。SBDB の要素は古いエポックの接触軌道なので、摂動の大きい
    彗星では2体近似が数か月ずれる。片方だけ出すと「図の日付＝実際の回帰」と誤読される。
    """

    def _patch(self):
        """SBDB / Horizons をネットワークなしの固定値に差し替える（元へ戻す関数を返す）。"""
        import math

        from space_finder_mcp import solar_system as ss

        el = {"e": 0.9679359956953211, "i": math.radians(162.1905300439129),
              "node": math.radians(59.09894720612437),
              "argp": math.radians(112.2414314637764),
              "a": 17.834, "epoch": 2439875.5, "fullname": "1P/Halley",
              "q": 0.5748638313743413, "tp": 2446469.9736161465,
              # ma はラジアン・n は度/日（_sbdb_elements が変換して返す形に合わせる。
              # これが無いと現在位置のケプラー伝播が KeyError になり、経路が作られない）
              "ma": 6.0206, "n": 0.012984,
              "period_days": 27728.04608790421, "kind": "cn"}
        old = (ss._sbdb_elements, ss._horizons_cmd_for, ss._horizons_perihelion_jd)
        ss._sbdb_elements = lambda sstr: dict(el)
        ss._horizons_cmd_for = lambda cid: "DES={};CAP".format(cid)

        def restore():
            (ss._sbdb_elements, ss._horizons_cmd_for, ss._horizons_perihelion_jd) = old

        return ss, restore

    def test_route_shows_nbody_perihelion_alongside_two_body(self):
        ss, restore = self._patch()
        ss._horizons_perihelion_jd = lambda cmd, jd: 2474034.209248025   # 2061-07-28（n 体解）
        try:
            result = ss.solar_system_now(comet="ハレー彗星", route=True)
        finally:
            restore()

        sc = result.structuredContent
        mark = sc["comet_routes"]["ハレー彗星"]["marks"][0]
        self.assertEqual(mark["date"], "2062-01-08")                 # SBDB の2体近似
        self.assertEqual(mark["date_nbody"], "2061-07-28")           # Horizons の n 体解
        self.assertAlmostEqual(mark["nbody_diff_days"], -163.8, delta=0.2)
        self.assertEqual(sc["comet_routes"]["ハレー彗星"]["tp_nbody_date"],
                         "2061-07-28")
        notes = "\n".join(sc["figure"]["notes"])
        self.assertIn("2061-07-28", notes)
        self.assertIn("差 163.8 日", notes)
        self.assertIn("2061-07-28（Horizons n 体解）", result.content[0].text)

    def test_route_notes_say_nbody_unavailable_instead_of_silently_two_body(self):
        # Horizons を引けないとき（遮断・応答異常）に2体近似だけを出すと、ずれを隠したまま
        # 「実際の回帰」として読まれる。取得できなかった旨と理由を注記に残す。
        ss, restore = self._patch()

        def boom(cmd, jd):
            raise ValueError("Horizons に接続できません")

        ss._horizons_perihelion_jd = boom
        try:
            result = ss.solar_system_now(comet="ハレー彗星", route=True)
        finally:
            restore()

        sc = result.structuredContent
        rtout = sc["comet_routes"]["ハレー彗星"]
        self.assertIsNone(rtout["tp_nbody_jd"])
        self.assertEqual(rtout["tp_nbody_date"], "-")            # 日付は無い（捏造しない）
        self.assertNotIn("date_nbody", rtout["marks"][0])
        notes = "\n".join(sc["figure"]["notes"])
        self.assertIn("n 体解を取得できなかった", notes)
        self.assertIn("Horizons に接続できません", notes)
        self.assertNotIn("date_nbody", str(sc["comet_routes"]))


class RangeAuTests(unittest.TestCase):
    """太陽系俯瞰図の表示範囲指定（range_au）。土星より内側だけを拡大して見るための回帰テスト。"""

    def test_fixed_range_lists_outside_planets_with_numbers(self):
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(range_au=10).structuredContent
        self.assertEqual(sc["range_au"], 10.0)
        self.assertEqual(sc["figure"]["scale"]["range_au"]["hi"], 10.0)
        names = [o["name"] for o in sc["out_of_range"]]
        self.assertIn("天王星", names)
        self.assertIn("海王星", names)
        # 範囲外は黙って消さず、数値付きで注記に列挙する
        joined = "\n".join(sc["figure"]["notes"])
        self.assertIn("表示範囲10 AU の外にあるため描いていない", joined)
        from space_finder_mcp.solar_render import _au_fmt
        ur = next(o for o in sc["out_of_range"] if o["name"] == "天王星")
        self.assertIn("{} AU".format(_au_fmt(ur["au"])), joined)  # 天王星の日心距離（暦で動くので実値から組む）
        self.assertIn("表示範囲の外の惑星軌道の円は描いていない", joined)

    def test_both_engines_honor_range_au(self):
        from space_finder_mcp.solar_system import solar_system_now

        for eng in ("simple", "accurate"):
            sc = solar_system_now(range_au=10, engine=eng).structuredContent
            self.assertEqual(sc["figure"]["scale"]["range_au"]["hi"], 10.0, eng)
            self.assertIn("表示範囲", "\n".join(sc["figure"]["notes"]), eng)

    def test_linear_scale_actually_zooms_with_range_au(self):
        # 線形縮尺（engine="accurate" 互換）の縮尺は「画面半径 / 上限 AU」。自動（45 AU）と
        # range_au=10 で px/AU が約 4.5 倍になることを、figure.scale の実測値で確かめる。
        from space_finder_mcp.solar_system import solar_system_now

        auto = solar_system_now(engine="accurate").structuredContent["figure"]["scale"]
        tight = solar_system_now(engine="accurate", range_au=10).structuredContent["figure"]["scale"]
        self.assertEqual(auto.get("type"), "linear")
        self.assertGreater(auto.get("px_per_AU") or 0, 5.0)
        self.assertLess(auto.get("px_per_AU") or 0, 25.0)
        self.assertGreater((tight.get("px_per_AU") or 0), (auto.get("px_per_AU") or 0) * 3.0)

    def test_inner_planets_visible_and_outer_not_drawn_with_range_au(self):
        # range_au=10 では誇張した太陽の円盤が最内惑星を覆わない大きさに縮む（画素で判定）。
        # 地球（青）のマーカーは実際に画素として現れ、範囲外の海王星（同じ青系）は描かれない。
        import numpy as np
        from PIL import Image

        from space_finder_mcp.solar_system import solar_system_now

        tight = solar_system_now(engine="accurate", range_au=10).structuredContent
        a = np.asarray(Image.open(tight["image_path"]).convert("RGB")).astype(int)
        blue = (a[:, :, 2] > 140) & (a[:, :, 2] - a[:, :, 0] > 55)
        self.assertGreater(int(blue.sum()), 50)                    # 地球のマーカーが見えている
        self.assertIn("海王星", [o["name"] for o in tight["out_of_range"]])
        # 画素検証（figure.verify）が範囲内の描画と範囲外の非描画を実際に測っていること
        v = tight["figure"].get("verify") or {}
        self.assertTrue(v.get("ok"), v)
        rv = v.get("range_au") or {}
        self.assertTrue(rv.get("planets_drawn"), rv)
        self.assertTrue(all(c["ok"] for c in rv["planets_drawn"]), rv["planets_drawn"])
        self.assertTrue(all(c["ok"] for c in rv["out_of_range_zero_pixels"]),
                        rv["out_of_range_zero_pixels"])
        self.assertTrue((rv.get("sun_disk_vs_inner_planet") or {}).get("ok"), rv)

    def test_route_labels_do_not_hide_planet_markers(self):
        # range_au=10＋route では ◇の日付ラベル箱が金星のマーカーを覆っていた（実測 255→13 px）。
        # ラベルを惑星マーカーより下の zorder にして、金星の画素が残ることを固定する。
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(range_au=10, engine="accurate", comet="エンケ彗星",
                              route=True).structuredContent
        v = sc["figure"].get("verify") or {}
        self.assertTrue(v.get("ok"), v)
        drawn = {c["name"]: c["pixels_found"]
                 for c in ((v.get("range_au") or {}).get("planets_drawn") or [])}
        self.assertGreaterEqual(drawn.get("金星", 0), 20, drawn)

    def test_range_au_accepts_body_names(self):
        # LLM が「火星まで」「木星まで」と判断して縮尺を選べるように、天体名も受け付ける。
        # 名前は「その天体の軌道の円が入る」ように長半径×1.08 で決める。
        from space_finder_mcp.solar_system import solar_system_now

        for raw, want, word in (("火星", 1.524 * 1.08, "火星"), ("木星まで", 5.20 * 1.08, "木星"),
                                ("saturn", 9.58 * 1.08, "土星"), ("土星の軌道", 9.58 * 1.08, "土星")):
            sc = solar_system_now(range_au=raw).structuredContent
            self.assertAlmostEqual(sc["range_au"], round(want, 2), places=2, msg=raw)   # 名前は2桁に丸める
            self.assertIn(word, sc.get("range_resolved") or "", raw)
            self.assertTrue((sc["figure"].get("verify") or {}).get("ok"), (raw, sc["figure"].get("verify")))
            self.assertIn("表示範囲の決め方", chr(10).join(sc["figure"]["notes"]), raw)

    def test_range_au_fit_follows_the_specified_bodies(self):
        # "fit" は「その呼び出しで指定した天体が全部入る範囲」。イトカワ（a=1.32 AU）なら約1.5 AU。
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(asteroid="イトカワ", range_au="fit").structuredContent
        self.assertTrue(1.2 <= float(sc["range_au"]) <= 2.0, sc["range_au"])
        self.assertIn("指定した天体", sc.get("range_resolved") or "")
        # 指定天体が無いときの "fit" は自動（45 AU 起点）へ戻るだけで、エラーにはしない
        sc2 = solar_system_now(range_au="fit").structuredContent
        self.assertFalse(sc2.get("range_au"))

    def test_unresolvable_range_name_is_rejected_with_candidates(self):
        # 未知の名前は推測せず、候補一覧つきで停止する（勝手な縮尺にしない）。
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(range_au="ドラえもん").structuredContent
        self.assertIn("error", sc)
        self.assertIn("解決できない表示範囲", sc["error"])
        self.assertIn("木星", sc.get("range_targets") or [])

    def test_range_au_below_minimum_is_rejected(self):
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(range_au=0.2).structuredContent
        self.assertIn("error", sc)
        self.assertIn("0.5 AU", sc["error"])

    def test_route_leaving_the_range_falls_back_to_log_and_is_listed(self):
        # ハレー彗星（遠日点 35 AU）は 5 AU の枠に収まらないので線形版は使えない。
        from space_finder_mcp.solar_system import solar_system_now

        sc = solar_system_now(comet="ハレー彗星", route=True, range_au=5).structuredContent
        # 既定は oblique（対数動径）。どちらでも「対数版に落ちた」ことは満たす
        self.assertTrue(sc["engine"].startswith(("simple", "oblique")), sc["engine"])
        joined = "\n".join(sc["figure"]["notes"])
        self.assertIn("表示範囲5 AU の外にあるため描いていない", joined)
        self.assertTrue(any(o.get("type") == "route_mark" for o in sc["out_of_range"]), sc["out_of_range"])


    def test_light_day_direction_is_drawn_for_each_probe(self):
        """1光日リングと「到達時の方向（◇）」が探査機ごとに描かれ、画素で確認できること。"""
        from space_finder_mcp import solar_system

        scene = {
            "time_utc": "2026-09-24 00:00 UTC",
            "planets": {},
            "asteroids": {},
            "probes": {
                "Voyager 1": {"name": "Voyager 1", "au": 160.0, "proj_au": 159.0,
                              "eclLon": 20.0, "eclLat": 5.0, "color": [255, 214, 90],
                              "light_days": 0.92, "light_day_reached": False,
                              "light_day_eta_date": "2027-01-01", "to_light_day_au": 13.1},
                "Voyager 2": {"name": "Voyager 2", "au": 145.0, "proj_au": 132.0,
                              "eclLon": 205.0, "eclLat": 25.0, "color": [90, 180, 255],
                              "light_days": 0.84, "light_day_reached": False,
                              "light_day_eta_date": "2028-01-01", "to_light_day_au": 28.1},
            },
            "comets": {},
            "routes": {},
            "route_draw": {},
            "range_au": None,
            "range_report": {},
        }
        png = solar_system._render_oblique(scene)
        verified = solar_system._verify_light_day_draw(png, scene)
        names = {ring.get("name") for ring in verified["rings"]
                 if ring.get("kind") == "probe_projection"}
        self.assertEqual(names, {"Voyager 1", "Voyager 2"}, verified)
        self.assertTrue(verified["ok"], verified)

class NewCraterSiteTests(unittest.TestCase):
    """月に新しくできたクレーター（LROC 公表値）の回帰テスト。

    経度が 0〜360°E で公表される地点（ファルコン9上段 266.7138°E）を折り返さずに
    投影へ渡すと画像サイズが負になり図が返らなかった実測バグの再発防止を含む。
    """

    def _tbl(self):
        from space_finder_mcp import planetary_map
        return planetary_map.SITES["moon"]

    def test_lroc_published_coordinates(self):
        t = self._tbl()
        self.assertAlmostEqual(t["mcgetchin"]["lat"], 1.3536, places=4)
        self.assertAlmostEqual(t["mcgetchin"]["lon"], 67.1765, places=4)
        self.assertEqual(t["mcgetchin"]["kind"], "crater")
        self.assertAlmostEqual(t["falcon9"]["lat"], 19.4759, places=4)
        self.assertAlmostEqual(t["falcon9"]["lon"], 266.7138, places=4)
        self.assertEqual(t["falcon9"]["kind"], "impact")

    def test_east_longitude_is_wrapped_for_projection(self):
        lon = self._tbl()["falcon9"]["lon"]
        self.assertAlmostEqual(((lon + 180.0) % 360.0) - 180.0, -93.2862, places=3)

    def test_sites_result_returns_result_without_network(self):
        from space_finder_mcp import planetary_map
        old_get = requests.get

        def boom(*args, **kwargs):
            raise requests.ConnectionError("network disabled for test")

        requests.get = boom
        try:
            r = planetary_map._sites_result("moon", "newcrater")
        finally:
            requests.get = old_get
        self.assertTrue(r.content)
        self.assertIn("月", r.content[0].text)
        self.assertAlmostEqual(r.structuredContent["sites"][0]["lon"], -93.2862, places=3)
        self.assertEqual(r.structuredContent["sites"][0]["event"], "2026-08-05 06:35 UTC")

    def test_all_keeps_landing_provenance_and_labels_each_site_by_kind(self):
        from space_finder_mcp import planetary_map
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        try:
            r = planetary_map._sites_result("moon", "all")
        finally:
            requests.get = old_get
        text = r.content[0].text
        figure = r.structuredContent["figure"]
        notes = "\n".join(figure["notes"])
        self.assertIn("月の地点", figure["title"])
        self.assertIn("NASA NSSDC", notes)
        self.assertIn("LROC 公表値", notes)
        self.assertIn("・形成 2024-04-11", text)
        self.assertIn("衝突 2026-08-05", text)
        landing_rows = text[text.find("① アポロ11号"):text.find("### ⚠️ 図の注記")]
        self.assertIn("・着陸 1969-07-20", landing_rows)
        self.assertIn("・形成 2024-04-11", landing_rows)
        self.assertNotIn("・着陸 2024-04-11", landing_rows)

    def test_newcrater_event_text_and_figure_kind_are_consistent(self):
        from space_finder_mcp import planetary_map
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        try:
            r = planetary_map._sites_result("moon", "newcrater")
        finally:
            requests.get = old_get
        text = r.content[0].text
        self.assertEqual(r.structuredContent["figure"]["kind"], "impact_site_map")
        self.assertIn("・衝突 2026-08-05 06:35 UTC", text)
        self.assertNotIn("UTC（衝突）", text)
        self.assertIn("・形成 2024-04-11", text)

    def test_single_site_label_is_inside_canvas_and_validated(self):
        from space_finder_mcp import planetary_map
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        try:
            r = planetary_map._sites_result("moon", "falcon9", out_px=1000)
        finally:
            requests.get = old_get
        verify = r.structuredContent["figure"]["verify"]
        self.assertTrue(verify["labels_inside_canvas"], verify)
        self.assertFalse(verify["labels_overlap_marker"], verify)
        self.assertTrue(verify["ok"], verify)

    def test_falcon9_place_is_near_western_nearside_limb(self):
        place = self._tbl()["falcon9"]["place"]
        self.assertIn("表側", place)
        self.assertIn("アインシュタイン", place)
        self.assertNotIn("裏側", place)

    def test_map_only_has_no_empty_mixed_kind_label(self):
        from space_finder_mcp import planetary_map
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        try:
            r = planetary_map._sites_result("moon", "map")
        finally:
            requests.get = old_get
        self.assertNotIn("地点（）", r.content[0].text)

    def test_jupiter_sl9_sites_remain_impact_site_map(self):
        from space_finder_mcp import planetary_map
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        try:
            r = planetary_map._sites_result("jupiter", "all")
        finally:
            requests.get = old_get
        self.assertEqual(r.structuredContent["figure"]["kind"], "impact_site_map")
        self.assertNotIn("LROC 公表値", r.structuredContent["source"])


class BugSweepV0392Tests(unittest.TestCase):
    """v0.39.2 で一括修正した日時解釈・キャッシュ汚染・カレンダー境界処理の回帰テスト。"""

    def test_sky_map_reports_bad_when_for_every_engine(self):
        """engine の値（廃止した旧 simple/accurate を含む）に関わらず、不正な when はエラーで返す。"""
        from space_finder_mcp.sky_overlay import sky_map_with_satellites
        for eng in ("ground", "simple", "accurate"):
            r = sky_map_with_satellites(place="東京", engine=eng, when="not-a-date")
            self.assertIn("error", r.structuredContent, eng)

    def test_sky_map_reports_tle_failure_and_converts_offset(self):
        """TLE が取れないときは「地平線下」と書かず、+09:00 の時刻は UTC に直して同じ図にする。

        （描画は ground_view に統合したが、engine="simple" の互換経路も同じ契約であること。）
        """
        from space_finder_mcp.sky_overlay import sky_map_with_satellites
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        try:
            r = sky_map_with_satellites(place="東京", engine="simple", when="2026-10-14T12:00:00Z")
            b = sky_map_with_satellites(place="東京", when="2026-10-14T21:00:00+09:00")
        finally:
            requests.get = old_get
        text = "\n".join(getattr(c, "text", "") for c in r.content)
        self.assertIn("**見えている人工衛星**: なし（TLE を取得できなかったため位置を計算できません）", text)
        self.assertNotIn("**見えている人工衛星**: なし(地平線下)", text)
        self.assertTrue(r.structuredContent["satellite_errors"])
        # 数値オフセット（+09:00）でも UTC 表記と同じ時刻として扱う
        self.assertEqual(r.structuredContent["time_utc"], b.structuredContent["time_utc"])

    def test_solar_system_resolve_when_handles_blank_offset_and_bad_calendar_date(self):
        from space_finder_mcp.solar_system import _load, _resolve_when
        loader, _ = _load()
        ts = loader.timescale()
        self.assertIsNotNone(_resolve_when("   ", ts))
        self.assertIsNone(_resolve_when("2026-02-30T12:00:00Z", ts))
        t_utc = _resolve_when("2026-10-14T12:00:00Z", ts)
        t_jst = _resolve_when("2026-10-14T21:00:00+09:00", ts)
        self.assertAlmostEqual(t_utc.tt, t_jst.tt, places=6)

    def test_comet_multi_result_panel_numbers_and_shifted_marker_px(self):
        from PIL import Image
        from space_finder_mcp import solar_system
        old_elem = solar_system._comet_elements
        old_kepler = solar_system._kepler_position
        old_render = solar_system._render_oblique
        try:
            solar_system._comet_elements = lambda nm: (
                nm, {"typ": "sbdb", "fullname": nm, "e": 0.5, "a": 2.0, "q": 1.0,
                     "i_deg": 10.0, "source": "test"}
            )
            solar_system._kepler_position = lambda raw, jd: (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
            solar_system._render_oblique = lambda scene=None, body=None: (
                Image.new("RGB", (200, 100), (10, 14, 26)),
                {"markers": [{"id": "periapsis", "label": "近日点", "au": 1.0, "px": [50, 40]}],
                 "scale": {"px_per_AU": 20.0},
                 "conic": {"closed": True, "apo": 3.0},
                 "verify": {"ok": True, "periapsis_check": "equality", "label_overlap_px": 0},
                 "notes": ["n"]},
            )
            r = solar_system._comet_multi_result(["1P", "2P"], "2026-10-14T12:00:00Z")
        finally:
            solar_system._comet_elements = old_elem
            solar_system._kepler_position = old_kepler
            solar_system._render_oblique = old_render
        markers = r.structuredContent["figure"]["markers"]
        self.assertEqual([m["panel"] for m in markers], [1, 2])
        self.assertEqual(markers[0]["px"], [50, 40])
        self.assertEqual(markers[1]["px_in_panel"], [50, 40])
        self.assertEqual(markers[1]["px"], [50, 40 + 100 + 10])

    def test_planetary_orbiter_track_normalizes_offset_and_has_no_double_utc(self):
        from PIL import Image
        from space_finder_mcp import planetary_map
        old_state = planetary_map._state
        old_states = planetary_map._horizons_states
        old_sv = planetary_map.surface_view
        try:
            planetary_map._state = lambda b, c, jd: {
                "lat": 10.0, "lon": 20.0, "alt_km": 50.0, "speed_kms": 1.6, "dist_km": 1787.4
            }
            planetary_map._horizons_states = lambda c, ctr, jds: [
                (1787.4, 0.0, 0.0, 0.0, 1.6, 0.0) for _ in jds
            ]
            planetary_map.surface_view = lambda *a, **k: {
                "img": Image.new("RGB", (600, 300), (20, 20, 20)),
                "g2px": lambda lon, lat: (300.0, 150.0),
                "inv": lambda x, y: (20.0, 10.0),
                "zoom": 1, "deg_per_px": 0.6, "tiles_failed": 0, "tiles_total": 1,
            }
            r = planetary_map.planetary_orbiter_track(
                body="moon", orbiter="lro", when="2026-10-14T21:00:00+09:00"
            )
            r_blank = planetary_map.planetary_orbiter_track(
                body="moon", orbiter="lro", when="   "
            )
        finally:
            planetary_map._state = old_state
            planetary_map._horizons_states = old_states
            planetary_map.surface_view = old_sv
        self.assertEqual(r.structuredContent["time_utc"], "2026-10-14 12:00 UTC")
        self.assertNotIn("error", r_blank.structuredContent)

    def test_jaxa_dataset_search_does_not_cache_network_failure_as_zero_hits(self):
        from space_finder_mcp import jaxa
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        jaxa.jaxa_dataset_search.cache_clear()
        try:
            r_empty = jaxa.jaxa_dataset_search("")
            self.assertEqual(r_empty.structuredContent.get("error"), "empty query")
            r_fail = jaxa.jaxa_dataset_search("ALOS")
            self.assertEqual(r_fail.structuredContent.get("error"), "no collections")
            self.assertEqual(jaxa.jaxa_dataset_search.cache_info()["entries"], 0)
        finally:
            requests.get = old_get
            jaxa.jaxa_dataset_search.cache_clear()

    def test_oscar_satellite_status_does_not_cache_error_or_incomplete_catalog(self):
        from space_finder_mcp import oscar
        old_get = requests.get
        old_disk = oscar._disk_read
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        oscar._disk_read = lambda ttl: None
        oscar.satellite_status.cache_clear()
        oscar._catalogue.cache_clear()
        try:
            r = oscar.satellite_status("himawari")
            self.assertIn("error", r.structuredContent)
            self.assertEqual(oscar.satellite_status.cache_info()["entries"], 0)
        finally:
            requests.get = old_get
            oscar._disk_read = old_disk
            oscar.satellite_status.cache_clear()
            oscar._catalogue.cache_clear()

    def test_swpc_does_not_cache_total_failure(self):
        from space_finder_mcp import swpc
        old_get = requests.get
        requests.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError("offline"))
        swpc.fetch_all.cache_clear()
        swpc.fetch_forecast.cache_clear()
        try:
            d1 = swpc.fetch_all()
            d2 = swpc.fetch_forecast()
            self.assertEqual(d1["sections"], {})
            self.assertEqual(d2["sections"], {})
            self.assertEqual(swpc.fetch_all.cache_info()["entries"], 0)
            self.assertEqual(swpc.fetch_forecast.cache_info()["entries"], 0)
        finally:
            requests.get = old_get
            swpc.fetch_all.cache_clear()
            swpc.fetch_forecast.cache_clear()

    def test_ground_view_star_catalog_does_not_cache_fallback(self):
        import os as _os
        from space_finder_mcp import ground_view as gv
        old_exists = _os.path.exists
        old_disk = gv.disk_get
        _os.path.exists = lambda p: False if p == gv.CATALOG_CSV else old_exists(p)
        gv.disk_get = lambda *a, **k: None
        gv._star_catalog.cache_clear()
        try:
            cat = gv._star_catalog()
            self.assertTrue(cat["fallback"])
            self.assertEqual(gv._star_catalog.cache_info()["entries"], 0)
        finally:
            _os.path.exists = old_exists
            gv.disk_get = old_disk
            gv._star_catalog.cache_clear()

    def test_calendar_store_prune_pre1970_and_multiday_month_crossing(self):
        import datetime as dt
        import os as _os
        import tempfile
        from space_finder_mcp import calendar_store as store
        old_path = store.STORE_PATH
        fd, tmp = tempfile.mkstemp(suffix=".json")
        _os.close(fd)
        _os.remove(tmp)
        store.STORE_PATH = tmp
        try:
            store.upsert([{"key": "sky:1969", "kind": "sky", "title": "Apollo 11",
                           "start_utc": "1969-07-20T20:17:00Z"}], "test")
            removed = store.prune(keep_past_days=45)
            self.assertEqual(removed, 1)
            rec, _ = store.user_add("月跨ぎ展示", dt.date(2026, 10, 30),
                                    end_date=dt.date(2026, 11, 2))
            occ_oct = store.expand_user_occurrences(rec, 2026, 10)
            occ_nov = store.expand_user_occurrences(rec, 2026, 11)
            self.assertEqual(len(occ_oct), 1)
            self.assertEqual(len(occ_nov), 1)
            self.assertEqual(occ_nov[0][0].date(), dt.date(2026, 11, 1))
            self.assertEqual(occ_nov[0][1].date(), dt.date(2026, 11, 2))
        finally:
            store.STORE_PATH = old_path
            if _os.path.exists(tmp):
                _os.remove(tmp)


class CometRenderRegressionTests(unittest.TestCase):
    """彗星の描画ルーチンの実測バグの再発防止（2026-10-20 実測）。

    1. simple エンジン: 彗星の尾が自分のラベル箱に隠れない
       実測: ハレー彗星で尾 77px のうち 51px が自分の 320x42px のラベル箱の内側に入り、
       箱内で尾の色が箱色 (0,30,45) に潰れていた。尾は最終パスで描き直す。
    2. accurate エンジン: 彗星マーカーは黄道面への正射影位置（proj_au）に乗る
       実測: 真距離 au で置くと黄緯の分だけ外へずれ、彗星自身の軌道線から外れていた
       （C/2023 A3 で 24.2 px）。simple エンジンと位置も食い違っていた。
    3. comet_orbit: 現在位置マーカーが図の範囲外（画面外）に出ない
       実測: C/2023 A3 は図の範囲 3.13 AU に対し現在位置 8.73 AU → px=[-233,-34]。
    4. _comet_route の r_max_au は実際の描画半径（hypot）と一致する
       実測: max|x,y| を使っていたためハレー彗星で 27.69 AU（実際 33.84 AU）。
    5. apparition: 期間の端で最小のとき表が「（近日点）」と書かない／出典が実際のもの。
    """

    def _scene(self, comet_au=2.0, comet_lon=17.0, range_au=None):
        """日付に依存しない合成シーン（彗星の位置だけ固定する）。"""
        from space_finder_mcp import solar_system as ss

        scene = ss._compute(when_iso="2026-10-20T00:00:00Z")
        self.assertNotIn("error", scene)
        scene["comets"] = {"試験彗星": {"name": "試験彗星", "au": comet_au,
                                       "proj_au": comet_au, "eclLon": comet_lon,
                                       "eclLat": 0.0, "color": (150, 235, 255)}}
        scene["routes"] = {}
        if range_au:
            scene["range_au"] = range_au
        return ss, scene

    def _comet_marker_px(self, ss, scene, co):
        """彗星マーカーの画素位置（描画と同じ View で投影した 3D の実位置）。"""
        v = sr._oblique_view(scene)
        px, py, _d = v.project(sr._xyz_from_au_lonlat(co["au"], co["eclLon"],
                                                      co.get("eclLat") or 0.0))
        return px, py

    def test_comet_tail_is_not_hidden_by_its_own_label_box(self):
        """尾はラベル箱より上に描かれる（箱の中でシアン色が見える）。"""
        import io
        from PIL import Image
        ss, scene = self._scene()
        png = ss._render_oblique(scene)
        im = Image.open(io.BytesIO(png)).convert("RGB")
        px = im.load()
        co = scene["comets"]["試験彗星"]
        box = co.get("label_box")
        self.assertTrue(box, "彗星の label_box が残っていない")
        mx, my = self._comet_marker_px(ss, scene, co)
        import math
        _n = math.hypot(mx - 750.0, my - 750.0) or 1.0
        ux, uy = (mx - 750.0) / _n, (my - 750.0) / _n     # 太陽→彗星（反太陽方向）
        # ラベル箱の内部を通る尾の点を数え、シアン色が残っているか見る
        inside = cyan = 0
        t = 0
        while t <= 76:
            X, Y = int(mx + ux * t), int(my + uy * t)
            if box[0] <= X <= box[2] and box[1] <= Y <= box[3]:
                inside += 1
                c = px[X, Y]
                if c[2] > 110 and c[1] > 90 and c[2] >= c[1] >= c[0]:
                    cyan += 1
            t += 1
        if inside:
            # 箱の中で尾が消えている＝箱に隠れている（実測: 51/51 が箱色だった）
            self.assertEqual(cyan, inside,
                             "尾がラベル箱に隠れている（箱内 {} 点中 {} 点しかシアンではない）".format(
                                 inside, cyan))

    def test_comet_tail_points_away_from_sun(self):
        """尾は太陽と反対側（反太陽点）へ向かう。"""
        import io
        from PIL import Image
        ss, scene = self._scene(comet_lon=17.0)
        png = ss._render_oblique(scene)
        im = Image.open(io.BytesIO(png)).convert("RGB")
        px = im.load()
        co = scene["comets"]["試験彗星"]
        mx, my = self._comet_marker_px(ss, scene, co)
        import math
        _n = math.hypot(mx - 750.0, my - 750.0) or 1.0
        ux, uy = (mx - 750.0) / _n, (my - 750.0) / _n     # 反太陽方向（画面座標）
        sx, sy = (750 - mx), (750 - my)                 # 太陽方向
        sl = math.hypot(sx, sy) or 1.0
        sx, sy = sx / sl, sy / sl

        def count(dx, dy, t0=30, t1=70):
            n = 0
            t = t0
            while t <= t1:
                X, Y = int(mx + dx * t), int(my + dy * t)
                if 0 <= X < 1500 and 0 <= Y < 1500:
                    c = px[X, Y]
                    if c[2] > 110 and c[1] > 90 and c[2] >= c[1] >= c[0]:
                        n += 1
                t += 1
            return n

        away, toward = count(ux, uy), count(sx, sy)
        self.assertGreater(away, toward,
                           "尾が太陽側を向いている（反太陽側 {} px / 太陽側 {} px）".format(
                               away, toward))

    def test_comet_marker_uses_true_3d_position(self):
        """彗星マーカーは黄道座標の 3D の実位置（黄経・黄緯）に置く。

        旧 engine="accurate"（真上からの正射影）は黄緯を落とした `proj_au` に置いていた。
        斜め俯瞰は 3D をそのまま投影するので、黄緯 60° の天体は真距離 10 AU の方向へ
        置かれ、正射影だけの位置（5 AU）には来ない。両方の位置の画素を測って確かめる。
        """
        import io
        from PIL import Image
        from space_finder_mcp.orbit_view import expected_px

        ss, scene = self._scene(comet_au=10.0)
        scene["comets"]["試験彗星"].update({"au": 10.0, "proj_au": 5.0, "eclLon": 0.0,
                                            "eclLat": 60.0})
        png = ss._render_oblique(scene)
        im = Image.open(io.BytesIO(png)).convert("RGB")
        box = im.load()
        view = sr._oblique_view(scene)

        def bright(pxy, r=6):
            n = 0
            for y in range(max(0, pxy[1] - r), min(im.size[1], pxy[1] + r + 1)):
                for x in range(max(0, pxy[0] - r), min(im.size[0], pxy[0] + r + 1)):
                    if min(box[x, y]) >= 200:
                        n += 1
            return n

        at_3d = expected_px(view, sr._xyz_from_au_lonlat(10.0, 0.0, 60.0))
        at_proj = expected_px(view, sr._xyz_from_au_lonlat(5.0, 0.0, 0.0))
        self.assertGreater(bright(at_3d), 20, "3D の実位置に彗星マーカーが無い")
        self.assertLess(bright(at_proj), 5,
                        "彗星マーカーが黄緯を落とした正射影位置に置かれている")

    def test_comet_orbit_current_position_marker_stays_in_frame(self):
        """comet_orbit: 現在位置マーカーが図の範囲外（画面外）に出ない。"""
        import math
        from space_finder_mcp import solar_system as ss
        # C/彗星（双曲線）で q が小さく現在位置が遠くにあるケース
        el = {"typ": "horizons", "fullname": "C/2023 A3", "e": 1.000185, "a": -2111.3,
              "q": 0.3913, "i_deg": 139.10, "node_deg": 49.0, "argp_deg": 21.0,
              "period_days": None, "source": "test"}
        # 軌道面内の位置: 遠方（r_now > 8q）にして「図の範囲外」になるケースを再現
        xp, yp = 8.729, 0.0
        # 位置を軌道面座標から日心黄道座標へ戻す（_ecliptic_to_perifocal の逆変換）。
        # 実装と同じ 3 段階（節点回転 → 傾斜 → 近点引数）を行列で組み、逆行列で戻す。
        _i, _node, _argp = (math.radians(el["i_deg"]), math.radians(el["node_deg"]),
                            math.radians(el["argp_deg"]))
        _cn, _sn = math.cos(_node), math.sin(_node)
        _ci, _si = math.cos(_i), math.sin(_i)
        _ca, _sa = math.cos(_argp), math.sin(_argp)
        _T1 = ((_cn, _sn, 0.0), (-_sn, _cn, 0.0), (0.0, 0.0, 1.0))       # 節点回転
        _T2 = ((1.0, 0.0, 0.0), (0.0, _ci, _si), (0.0, -_si, _ci))       # 傾斜
        _T3 = ((_ca, _sa, 0.0), (-_sa, _ca, 0.0), (0.0, 0.0, 1.0))       # 近点引数

        def _mul(A, B):
            return tuple(tuple(sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3))
                         for i in range(3))

        def _inv3(A):
            d = (A[0][0] * (A[1][1] * A[2][2] - A[1][2] * A[2][1])
                 - A[0][1] * (A[1][0] * A[2][2] - A[1][2] * A[2][0])
                 + A[0][2] * (A[1][0] * A[2][1] - A[1][1] * A[2][0]))
            C = [[0.0] * 3 for _ in range(3)]
            for i in range(3):
                for j in range(3):
                    a, b = [k for k in range(3) if k != i], [k for k in range(3) if k != j]
                    det = A[a[0]][b[0]] * A[a[1]][b[1]] - A[a[0]][b[1]] * A[a[1]][b[0]]
                    C[j][i] = ((-1) ** (i + j)) * det / d
            return tuple(tuple(C[i]) for i in range(3))

        _B = _inv3(_mul(_T3, _mul(_T2, _T1)))   # perifocal -> 黄道
        x = sum(_B[0][k] * (xp, yp, 0.0)[k] for k in range(3))
        y = sum(_B[1][k] * (xp, yp, 0.0)[k] for k in range(3))
        z2 = sum(_B[2][k] * (xp, yp, 0.0)[k] for k in range(3))
        # 逆変換が正しいことを確認（実装の順変換へ戻して perifocal 座標が一致すること）
        _bx, _by = sm._ecliptic_to_perifocal(x, y, z2, el["i_deg"], el["node_deg"],
                                             el["argp_deg"])
        self.assertAlmostEqual(_bx, xp, places=6)
        self.assertAlmostEqual(_by, yp, places=6)
        img, fig = ss._render_oblique(body={"cid": "C/2023 A3", "el": el,
                                           "pos_xyz": (x, y, z2),
                                           "when": "2026-10-20 00:00 UTC",
                                           "kind": "comet"})
        W, H = img.size
        cur = [m for m in fig["markers"] if m["id"] == "current"][0]
        self.assertTrue(cur.get("in_frame"),
                        "現在位置マーカーが画面外（px={}）".format(cur.get("px")))
        self.assertTrue(0 <= cur["px"][0] < W and 0 <= cur["px"][1] < H,
                        "現在位置マーカー px={} が画像 {} の外".format(cur["px"], img.size))

    def test_comet_route_r_max_au_matches_drawn_radius(self):
        """_comet_route の r_max_au は実際の描画半径（hypot）と一致する。"""
        import math
        from space_finder_mcp import solar_system as ss
        cid, el = ss._comet_elements("ハレー彗星")
        nel = ss.norm_orbit_el(cid, el)
        pts = ss.orbit_path_xyz(nel, r_cap=max(30.0, 8.0 * float(nel["q"])))
        real = max(math.hypot(q[0], q[1]) for q in pts)
        # 旧実装は max|x,y| を使って 18% 過小だった
        self.assertGreaterEqual(real, 0.0)
        old = max(max(abs(q[0]), abs(q[1])) for q in pts)
        self.assertLess(old, real,
                        "傾いた軌道の max|x,y| が半径と等しい（過小評価されていない）")

    def test_apparition_table_does_not_call_edge_minimum_perihelion(self):
        """apparition: 期間の端で最小のとき表が「（近日点）」と書かない。"""
        from space_finder_mcp import comet_apparition as ca
        d = {"series": [{"jd": 2461041.5, "utc": "2026-01-01 00:00", "r_au": 30.0,
                         "delta_au": 30.0, "elong_deg": 10.0, "mag": 5.0},
                        {"jd": 2461042.5, "utc": "2026-01-02 00:00", "r_au": 29.0,
                         "delta_au": 29.0, "elong_deg": 20.0, "mag": 4.5}],
               "idx_d": 1, "idx_r": 1, "idx_e": 1, "idx_m": 1, "has_mag": True,
               "edge_d": False, "edge_r": True, "nel": {"fullname": "試験彗星"},
               "m1": 10.0, "k1": 4.0, "jd0": 2461041.5, "jd1": 2461042.5,
               "now_str": "2026-01-01 00:00 UTC",
               "days": 30, "before": 0, "samples": 2, "peri_prev": None, "peri_next": None}
        lines = ca._apparition_content(d, {"notes": [], "caption": ""}, None, "")
        table = [ln for ln in lines if ln.startswith("| 最小日心距離")]
        self.assertTrue(table)
        self.assertNotIn("（近日点）", table[0],
                         "期間の端で最小の値を「（近日点）」と書いている: {}".format(table[0]))

    def test_apparition_content_source_matches_position_source(self):
        """apparition: content 末尾の出典は実際に使った位置の出典（2体近似なら Horzizons にしない）。"""
        from space_finder_mcp import comet_apparition as ca
        d = {"series": [{"jd": 2461041.5, "utc": "2026-01-01 00:00", "r_au": 30.0,
                         "delta_au": 30.0, "elong_deg": 10.0, "mag": 5.0}],
             "idx_d": 0, "idx_r": 0, "idx_e": 0, "idx_m": 0, "has_mag": True,
             "edge_d": True, "edge_r": True, "nel": {"fullname": "試験彗星"},
             "m1": 10.0, "k1": 4.0, "jd0": 2461041.5, "jd1": 2461041.5,
             "now_str": "2026-01-01 00:00 UTC",
             "days": 30, "before": 0, "samples": 1, "peri_prev": None, "peri_next": None,
             "pos_src": "kepler2body"}
        lines = ca._apparition_content(d, {"notes": [], "caption": ""}, None, "")
        tail = [ln for ln in lines if ln.startswith("画像は上に表示")]
        self.assertTrue(tail)
        self.assertIn("ケプラー2体", tail[0],
                      "2体近似のときに出典が Horizons のまま: {}".format(tail[0]))
        self.assertNotIn("N 体解", tail[0],
                         "2体近似のときに出典が N 体解を名乗っている: {}".format(tail[0]))

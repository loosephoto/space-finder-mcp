"""Issues #9〜#31 の回帰テスト（オフライン・隔離ストア・決定論）。"""

import builtins
import datetime as dt
import json
import multiprocessing as mp
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw
import requests

from space_finder_mcp import (
    calendar_store as store,
    celestrak,
    copernicus,
    exoplanet,
    inpe,
    obs_sheet,
    skyfield_pos,
    solar_eclipse as se,
    space_calendar as sc,
    ssd,
    stac_search,
    weather_astro as wa,
    weather_sat as wsat,
)


def _mp_add_worker(store_path: str, title: str, barrier) -> None:
    store.STORE_PATH = store_path
    barrier.wait(timeout=15)
    r = sc.calendar_event_add(title=title, date="2027-02-04")
    if "error" in r.structuredContent:
        raise RuntimeError(str(r.structuredContent))


def _mp_remove_worker(store_path: str, key: str, barrier) -> None:
    store.STORE_PATH = store_path
    barrier.wait(timeout=15)
    r = sc.calendar_event_remove(id=key)
    if r.structuredContent.get("removed") is not True:
        raise RuntimeError(str(r.structuredContent))


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class GroupADataApiTests(unittest.TestCase):
    """#25, #26, #27, #21, #22, #28 の回帰テスト。"""

    def test_issue_25_impact_risk_converts_mt_to_kt(self):
        obj = {
            "summary": {
                "fullname": "(2000 SG344)", "des": "2000 SG344",
                "ip": "0.00274", "n_imp": "300", "diameter": "0.037",
                "darc": "507.40 days", "first_obs": "1999-05-15", "last_obs": "2000-10-03",
                "method": "IOBS", "ps_cum": "-2.76", "ps_max": "-3.10",
                "energy": "1.047e+00",
            },
            "fields": ["date", "ip", "ps", "energy"],
            "data": [
                ["2122-08-04.72", "1.06e-06", "-6.42", "1.047e+00"],
                ["2123-01-01.00", "1.00e-07", "-7.00", None],
            ],
        }
        r = ssd._sentry_object_result("2000 SG344", obj)
        txt = r.content[0].text
        self.assertIn("1.05 Mt", txt)
        self.assertIn("1,047 kt", txt)
        self.assertIn("69.8 倍", txt)
        self.assertIn("エネルギー 不明", txt)
        self.assertEqual(r.structuredContent["energy_unit"], "Mt")
        self.assertAlmostEqual(r.structuredContent["impact_energy_mt"], 1.047, places=6)
        self.assertAlmostEqual(r.structuredContent["impact_energy_kt"], 1047.0, places=6)
        self.assertAlmostEqual(r.structuredContent["results"][0]["energy_kt"], 1047.0, places=6)
        self.assertIsNone(r.structuredContent["results"][1]["energy_kt"])

    def test_issue_26_sat_tle_keeps_json_array_and_falls_back_on_error_payload(self):
        celestrak._fetch_tle_cached.cache_clear()
        with mock.patch.object(celestrak, "_get") as m_get, \
             mock.patch.object(celestrak, "_fetch_tle_lines",
                               return_value={12345: ("1 12345U ...", "2 12345 ...")}) as m_raw:
            m_get.return_value.json.return_value = [{"OBJECT_NAME": "TESTSAT", "NORAD_CAT_ID": "12345"}]
            r = celestrak.sat_tle(name="TESTSAT")
            self.assertEqual(len(r.structuredContent["results"]), 1)
            self.assertEqual(m_raw.call_count, 1)
            self.assertIn("1 12345U", r.structuredContent["results"][0]["tle"])

        # エラー辞書や非 JSON 応答では代替源フォールバックへ進む
        for setup in (
            lambda g: setattr(g.return_value.json, "return_value", {"Error": "bad"}),
            lambda g: setattr(g.return_value.json, "side_effect", ValueError("html")),
        ):
            celestrak._fetch_tle_cached.cache_clear()
            with mock.patch.object(celestrak, "_get") as m_get, \
                 mock.patch.object(celestrak, "_fallback_sat_tle",
                                   return_value=([{"object_name": "FB"}], "mirror", "note")) as m_fb:
                setup(m_get)
                r = celestrak.sat_tle(name="TESTSAT_FB")
                self.assertEqual(r.structuredContent["source"], "mirror")
                self.assertEqual(m_fb.call_count, 1)

        # 正常な空配列は 0 件として返る
        celestrak._fetch_tle_cached.cache_clear()
        with mock.patch.object(celestrak, "_get") as m_get:
            m_get.return_value.json.return_value = []
            r = celestrak.sat_tle(name="TESTSAT_EMPTY")
            self.assertEqual(r.structuredContent["total"], 0)
            self.assertNotIn("error", r.structuredContent)

    def test_issue_27_exoplanet_like_keeps_wildcards_while_lit_stays_strict(self):
        self.assertEqual(exoplanet._lit("a'b%c"), "'abc'")
        w_obj, _, _ = exoplanet._where("TRAPPIST", None, None, None, False)
        self.assertIn("LIKE '%trappist%'", w_obj)
        w_m, _, _ = exoplanet._where(None, "transit", None, None, False)
        self.assertIn("LIKE '%transit%'", w_m)
        w_inj, _, _ = exoplanet._where("a'b%c", None, None, None, False)
        self.assertIn("LIKE '%abc%'", w_inj)
        with mock.patch.object(exoplanet, "_tap", return_value=([], None)) as m_tap:
            exoplanet._candidates("TRAPPIST")
            self.assertIn("LIKE 'trappist%'", m_tap.call_args[0][0])

    def test_issue_21_stac_max_cloud_cover_is_inclusive(self):
        captured = []

        def fake_post(url, **kw):
            captured.append((url, kw.get("json")))
            raise requests.ConnectionError("offline capture")

        with mock.patch.object(requests, "post", fake_post):
            stac_search.stac_search.cache_clear()
            copernicus.copernicus_search.cache_clear()
            inpe.inpe_search.cache_clear()
            stac_search.stac_search(collection="sentinel-2-l2a", max_cloud_cover=0)
            copernicus.copernicus_search(collection="sentinel-2-l2a", max_cloud_cover=0)
            inpe.inpe_search(collection="CB4-WFI-L4-SR-1", max_cloud_cover=0)
        self.assertEqual(captured[0][1]["query"], {"eo:cloud_cover": {"lte": 0.0}})
        self.assertEqual(captured[1][1]["filter"]["op"], "<=")
        self.assertEqual(captured[2][1]["filter"]["op"], "<=")

    def test_issue_22_neo_close_approach_converts_tdb_to_utc(self):
        with tempfile.TemporaryDirectory() as td:
            old = store.STORE_PATH
            store.STORE_PATH = os.path.join(td, "cal.json")
            try:
                # 旧 TDB レコードが存在しても同一 key で二重登録せず UTC へ上書きされる
                store.upsert([{
                    "key": "neo:test:20270101T1500", "kind": "neo", "title": "test 接近",
                    "start_utc": "2027-01-01T15:00:00Z", "solid": True,
                }], "cneos-neo")
                recs = ssd._neo_calendar_records(
                    [{"designation": "test", "close_approach": "2027-Jan-01 15:00"}],
                    days=14, dist=0.05,
                )
                self.assertEqual(recs[0]["start_utc"], "2027-01-01T14:58:51Z")
                self.assertEqual(recs[0]["key"], "neo:test:20270101T1500")
                store.upsert(recs, "cneos-neo")
                all_neo = store.records(kinds={"neo"})
                self.assertEqual(len(all_neo), 1)
                self.assertEqual(all_neo[0]["start_utc"], "2027-01-01T14:58:51Z")
                drawn, _ = sc._assemble(2027, 1, 9.0, {"neo"}, {})
                self.assertEqual(drawn[0]["date"], dt.date(2027, 1, 1))
                self.assertEqual(drawn[0]["dt"].strftime("%H:%M"), "23:58")
                # jd があるときは秒精度の jd を優先して換算する
                recs_jd = ssd._neo_calendar_records(
                    [{"designation": "2026 XE5", "close_approach": "2026-Dec-18 01:07",
                      "close_approach_jd": 2461392.546296705}],
                    days=14, dist=0.05,
                )
                self.assertEqual(recs_jd[0]["start_utc"], "2026-12-18T01:05:31Z")
            finally:
                store.STORE_PATH = old

    def test_issue_28_constellation_now_prefers_place_over_coordinates(self):
        a = skyfield_pos.constellation_now(
            place="東京", time_utc="2026-10-31T12:00:00Z").structuredContent
        b = skyfield_pos.constellation_now(
            place="東京", latitude="51.51", longitude="-0.13",
            time_utc="2026-10-31T12:00:00Z").structuredContent
        c = skyfield_pos.constellation_now(
            latitude="51.51", longitude="-0.13",
            time_utc="2026-10-31T12:00:00Z").structuredContent
        self.assertEqual(a["lat"], 35.68)
        self.assertEqual(b["lat"], 35.68)
        self.assertEqual(a["bodies"], b["bodies"])
        self.assertEqual(c["lat"], 51.51)
        self.assertGreater(c["bodies"][0]["altitude_deg"], 20.0)


class GroupBWeatherAndObsSheetTests(unittest.TestCase):
    """#17, #29, #30, #31, #18, #19 の回帰テスト。"""

    def setUp(self):
        wa.astronomy_weather.cache_clear()

    def tearDown(self):
        wa.astronomy_weather.cache_clear()

    def test_issue_17_astronomy_weather_prefers_place_over_coordinates(self):
        sent = []
        payload = {
            "latitude": 35.36, "longitude": 138.73, "utc_offset_seconds": 32400, "timezone": "Asia/Tokyo",
            "hourly": {
                "time": ["2026-12-19T02:00", "2026-12-19T03:00", "2026-12-19T04:00", "2026-12-19T05:00"],
                "cloud_cover": [10, 10, 10, 10], "visibility": [30000]*4,
                "wind_speed_10m": [3.0]*4, "precipitation_probability": [0]*4,
                "weather_code": [0]*4, "is_day": [0]*4,
            },
            "daily": {"time": ["2026-12-19"], "moon_phase": [0.5], "moonrise": ["2026-12-19T19:08"],
                      "moonset": ["2026-12-20T05:00"], "sunrise": ["2026-12-19T06:45"], "sunset": ["2026-12-19T16:30"]},
        }

        def fake_get(url, params=None, **kw):
            sent.append((params["latitude"], params["longitude"]))
            return _FakeResp(payload)

        with mock.patch.object(requests, "get", fake_get), \
             mock.patch.object(wa, "_local_now_from_payload", return_value=dt.datetime(2026, 12, 18, 12, 0)):
            r1 = wa.astronomy_weather(place="富士山頂", latitude=35.68, longitude=139.69, days=3, include_rain=False)
            r2 = wa.astronomy_weather(latitude=35.68, longitude=139.69, days=3, include_rain=False)
        self.assertEqual(sent[0], (35.3606, 138.7274))
        self.assertEqual(r1.structuredContent["lat"], 35.3606)
        self.assertIn("富士山頂", r1.structuredContent["place"])
        self.assertEqual(sent[1], (35.68, 139.69))
        self.assertEqual(r2.structuredContent["place"], "(35.68,139.69)")

    def test_issue_29_past_windows_excluded_and_reevaluated_on_cached_forecast(self):
        amman = {
            "latitude": 31.96, "longitude": 35.89, "utc_offset_seconds": 10800, "timezone": "Asia/Amman",
            "hourly": {
                "time": [f"2026-12-18T{h:02d}:00" for h in range(24)] + [f"2026-12-19T{h:02d}:00" for h in range(7)],
                "cloud_cover": [10]*31, "visibility": [30000]*31, "wind_speed_10m": [4.0]*31,
                "precipitation_probability": [0]*31, "weather_code": [0]*31,
                "is_day": [0 if (h < 6 or h >= 18) else 1 for h in range(24)] + [0]*7,
            },
            "daily": {"time": ["2026-12-18", "2026-12-19"], "moon_phase": [0.5, 0.53],
                      "moonrise": ["2026-12-18T19:00", "2026-12-19T20:10"],
                      "moonset": ["2026-12-18T05:00", "2026-12-19T06:00"],
                      "sunrise": ["2026-12-18T06:30", "2026-12-19T06:30"], "sunset": ["2026-12-18T16:35", "2026-12-19T16:35"]},
        }
        calls = [0]

        def fake_get(url, params=None, **kw):
            calls[0] += 1
            return _FakeResp(amman)

        with mock.patch.object(requests, "get", fake_get):
            with mock.patch.object(wa, "_local_now_from_payload", return_value=dt.datetime(2026, 12, 18, 2, 30)):
                r_ongoing = wa.astronomy_weather(latitude=31.96, longitude=35.89, days=3, include_rain=False)
            with mock.patch.object(wa, "_local_now_from_payload", return_value=dt.datetime(2026, 12, 18, 8, 1)):
                r_after = wa.astronomy_weather(latitude=31.96, longitude=35.89, days=3, include_rain=False)
        self.assertEqual(calls[0], 1)
        w0 = r_ongoing.structuredContent["windows"][0]
        self.assertEqual(w0["start"], "2026-12-18T02:30")
        self.assertEqual(w0["end"], "2026-12-18T07:00")
        self.assertEqual(w0["hours"], 4.5)
        self.assertIn("現在進行中", r_ongoing.content[0].text)
        w_after = r_after.structuredContent["windows"]
        self.assertEqual(w_after[0]["start"], "2026-12-18T19:00")
        self.assertTrue(all(w["end"] > "2026-12-18T08:01" for w in w_after))

    def test_issue_30_window_end_matches_hours_and_splits_on_time_gap(self):
        h = {
            "time": ["2026-12-19T02:00", "2026-12-19T03:00"],
            "cloud_cover": [31, 37], "visibility": [15760, 44020],
            "wind_speed_10m": [4.9, 4.4], "precipitation_probability": [1, 2],
        }
        w = wa._night_obs_windows(h, {}, sun_alts=[-57.0, -44.9])[0]
        self.assertEqual(w["start"], "2026-12-19T02:00")
        self.assertEqual(w["end"], "2026-12-19T04:00")
        self.assertEqual(w["duration_hours"], 2)
        h_gap = {
            "time": ["2026-12-19T02:00", "2026-12-19T04:00", "2026-12-19T05:00"],
            "cloud_cover": [10, 10, 10], "visibility": [30000, 30000, 30000],
            "wind_speed_10m": [4.0, 4.0, 4.0], "precipitation_probability": [0, 0, 0],
        }
        ws = wa._night_obs_windows(h_gap, {}, sun_alts=[-50.0, -30.0, -20.0])
        self.assertEqual(len(ws), 1)
        self.assertEqual((ws[0]["start"], ws[0]["end"], ws[0]["duration_hours"]),
                         ("2026-12-19T04:00", "2026-12-19T06:00", 2))

    def test_issue_31_partial_nulls_missing_keys_and_short_lists_never_crash(self):
        h = {
            "time": ["2026-12-19T02:00", "2026-12-19T03:00", "2026-12-19T04:00", "2026-12-19T05:00"],
            "cloud_cover": [31, 37, 26, 22], "visibility": [15760, 44020, 43960, 43960],
            "wind_speed_10m": [None, 4.4, 4.5, 4.0], "precipitation_probability": [1, 2, 2, 3],
        }
        ws = wa._night_obs_windows(h, {}, sun_alts=[-57.0, -44.9, -32.8, -20.8])
        self.assertEqual(len(ws), 1)
        self.assertEqual(ws[0]["start"], "2026-12-19T03:00")
        self.assertEqual(ws[0]["duration_hours"], 3)

        h_no_wind = dict(h)
        del h_no_wind["wind_speed_10m"]
        self.assertEqual(wa._night_obs_windows(h_no_wind, {}, sun_alts=[-57.0, -44.9, -32.8, -20.8]), [])

        h_short = {
            "time": h["time"], "cloud_cover": [10, 10], "visibility": [30000]*4,
            "wind_speed_10m": [2.0, 2.0], "precipitation_probability": [0, 0, 0], "weather_code": [1],
        }
        payload = {"latitude": 35.68, "longitude": 139.69, "utc_offset_seconds": 32400, "hourly": h_short, "daily": {}}
        with mock.patch.object(requests, "get", return_value=_FakeResp(payload)), \
             mock.patch.object(wa, "_local_now_from_payload", return_value=dt.datetime(2026, 12, 18, 12, 0)):
            r = wa.astronomy_weather(latitude=35.68, longitude=139.69, include_rain=False)
        self.assertEqual(len(r.structuredContent["windows"]), 1)
        self.assertIsNone(r.structuredContent["hourly"][1]["weather_code"])

    def test_issue_18_and_19_obs_sheet_band_caption_and_per_night_moonrise(self):
        texts = []
        orig_text = ImageDraw.ImageDraw.text

        def hook(self_draw, xy, txt, *a, **kw):
            texts.append((xy, str(txt)))
            return orig_text(self_draw, xy, txt, *a, **kw)

        hrs = [{"time": (dt.datetime(2027, 1, 24, 18, 0) + dt.timedelta(hours=k)).strftime("%Y-%m-%dT%H:%M"),
                "cloud_cover": 10} for k in range(36)]
        sat_im = Image.new("RGB", (601, 601), (10, 10, 10))
        with mock.patch.object(ImageDraw.ImageDraw, "text", hook):
            obs_sheet.build_sheet(
                place="東京", lat=35.68, lon=139.69, hours=hrs, windows=[],
                moon={"moonrise": "2027-01-24T19:08", "moonrises": ["2027-01-24T19:08", "2027-01-25T20:19"]},
                sat=sat_im, sat_obs="2026-12-18T04:40:00Z",
                sat_band=wsat._HIMAWARI_BANDS["water_vapor"],
            )
        drawn = [t for _, t in texts]
        self.assertTrue(any("水蒸気（B08）" in t for t in drawn))
        self.assertFalse(any("赤外（B13）" in t for t in drawn))
        self.assertFalse(any("雲頂が高い" in t for t in drawn))
        mr_y = [xy[1] for xy, t in texts if t.startswith("月の出 ")]
        self.assertEqual(len(mr_y), 2)
        # 見出し帯（_HDR_H の実測分）を避けて描画されること（旧固定値 214/344 は
        # 見出し帯に重なる配置だったため v0.71.7 で y0+_hdr_h+10 基準へ変更）
        for y in mr_y:
            self.assertGreaterEqual(y, 238)

        # 当日未明の月の出は今夜・明晩のどちらにも描かない
        texts.clear()
        with mock.patch.object(ImageDraw.ImageDraw, "text", hook):
            obs_sheet.build_sheet(
                place="東京", lat=35.68, lon=139.69, hours=hrs, windows=[],
                moon={"moonrise": "2027-01-24T03:15"},
            )
        self.assertEqual([t for _, t in texts if t.startswith("月の出 ")], [])


class GroupCCalendarStoreTests(unittest.TestCase):
    """#9, #23, #24, #10, #11, #12 の回帰テスト。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = store.STORE_PATH
        store.STORE_PATH = str(Path(self._tmp.name) / "calendar.json")

    def tearDown(self):
        store.STORE_PATH = self._old_path
        self._tmp.cleanup()

    def test_issue_09_save_failure_returns_error(self):
        with mock.patch("os.replace", side_effect=PermissionError("disk full")):
            r_add = sc.calendar_event_add(title="点検", date="2027-01-15")
        self.assertIn("error", r_add.structuredContent)
        self.assertNotIn("event", r_add.structuredContent)
        self.assertEqual(sc.calendar_events(year=2027, month=1, kinds="user").structuredContent["counts"]["user"], 0)

        ok = sc.calendar_event_add(title="点検", date="2027-01-15")
        key = ok.structuredContent["event"]["key"]
        with mock.patch("os.replace", side_effect=PermissionError("disk full")):
            r_rm = sc.calendar_event_remove(id=key)
        self.assertIn("error", r_rm.structuredContent)
        self.assertIs(r_rm.structuredContent["removed"], False)
        self.assertEqual(sc.calendar_events(year=2027, month=1, kinds="user").structuredContent["counts"]["user"], 1)

    def test_issue_23_read_failure_corrupt_and_unknown_version_preserve_store(self):
        for mode in ("perm", "corrupt", "version"):
            p = Path(self._tmp.name) / f"store_{mode}.json"
            store.STORE_PATH = str(p)
            sc.calendar_event_add(title="A", date="2027-02-04")
            sc.calendar_event_add(title="B", date="2027-02-04")
            before = p.read_bytes()
            if mode == "corrupt":
                p.write_bytes(before[:-1])
                snap = p.read_bytes()
                r = sc.calendar_event_add(title="C", date="2027-02-04")
                self.assertIn("error", r.structuredContent)
                self.assertEqual(p.read_bytes(), snap)
            elif mode == "version":
                doc = json.loads(before)
                doc["version"] = store.STORE_VERSION + 1
                p.write_text(json.dumps(doc), encoding="utf-8")
                snap = p.read_bytes()
                r = sc.calendar_event_add(title="C", date="2027-02-04")
                self.assertIn("error", r.structuredContent)
                self.assertEqual(p.read_bytes(), snap)
            else:
                faults = [1]

                def fail_once(name, m="r", *a, **kw):
                    if name == store.STORE_PATH and m == "r" and faults:
                        faults.pop()
                        raise PermissionError("locked")
                    return builtins.open(name, m, *a, **kw)

                with mock.patch.object(store, "open", fail_once, create=True):
                    r = sc.calendar_event_add(title="C", date="2027-02-04")
                self.assertIn("error", r.structuredContent)
                self.assertEqual(p.read_bytes(), before)
                self.assertEqual(sorted(e["title"] for e in store.records(kinds={"user"})), ["A", "B"])

    def test_issue_24_multiprocess_concurrent_writes_keep_all_events(self):
        ctx = mp.get_context("spawn")
        p = str(Path(self._tmp.name) / "mp_store.json")
        store.STORE_PATH = p
        ka = sc.calendar_event_add(title="DEL", date="2027-02-04").structuredContent["event"]["key"]
        sc.calendar_event_add(title="KEEP", date="2027-02-04")
        b = ctx.Barrier(4)
        procs = [
            ctx.Process(target=_mp_add_worker, args=(p, "B", b)),
            ctx.Process(target=_mp_add_worker, args=(p, "C", b)),
            ctx.Process(target=_mp_add_worker, args=(p, "D", b)),
            ctx.Process(target=_mp_remove_worker, args=(p, ka, b)),
        ]
        for pr in procs:
            pr.start()
        for pr in procs:
            pr.join(timeout=30)
            self.assertEqual(pr.exitcode, 0)
        self.assertEqual(sorted(e["title"] for e in store.records(kinds={"user"})), ["B", "C", "D", "KEEP"])

    def test_issue_10_remove_rejects_partial_or_invalid_dates(self):
        sc.calendar_event_add(title="点検", date="2027-01-15")
        sc.calendar_event_add(title="点検", date="2027-02-15")
        for bad in ("2027-01", "2027-01-1", "2027-01-15x", "2027-02-29", "2027-13-01"):
            r = sc.calendar_event_remove(title="点検", date=bad)
            self.assertIn("error", r.structuredContent, bad)
            self.assertIs(r.structuredContent["removed"], False, bad)
        self.assertEqual(len(store.records(kinds={"user"})), 2)
        self.assertIs(sc.calendar_event_remove(title="点検", date="2027-01-15").structuredContent["removed"], True)
        self.assertEqual(sc.calendar_events(year=2027, month=1, kinds="user").structuredContent["counts"]["user"], 0)
        self.assertEqual(sc.calendar_events(year=2027, month=2, kinds="user").structuredContent["counts"]["user"], 1)

    def test_issue_11_multiday_repeat_crosses_month_and_year(self):
        for rep in ("none", "weekly", "monthly", "yearly"):
            store.STORE_PATH = str(Path(self._tmp.name) / f"span_{rep}.json")
            sc.calendar_event_add(title="観望会", date="2027-01-31", date_end="2027-02-02", repeat=rep)
            dec = sc.calendar_events(year=2026, month=12, kinds="user").structuredContent["events"]
            feb = sc.calendar_events(year=2027, month=2, kinds="user").structuredContent["events"]
            self.assertEqual(dec, [], rep)
            self.assertIn(("2027-02-01", "2027-02-02"), [(e["date"], e["end"]) for e in feb], rep)

        store.STORE_PATH = str(Path(self._tmp.name) / "span_year.json")
        sc.calendar_event_add(title="年越し観測", date="2026-12-31", date_end="2027-01-02", repeat="yearly")
        jan = sc.calendar_events(year=2027, month=1, kinds="user").structuredContent["events"]
        self.assertEqual([(e["date"], e["end"]) for e in jan], [("2027-01-01", "2027-01-02")])

    def test_issue_12_event_line_preserves_end_date_and_four_columns(self):
        sc.calendar_event_add(title="観測合宿", date="2027-01-10", date_end="2027-01-15")
        sc.calendar_event_add(title="単日会", date="2027-01-20")
        sc.calendar_event_add(title="観望会", date="2027-01-31", date_end="2027-02-02", repeat="weekly")
        txt = sc.calendar_events(year=2027, month=1, kinds="user").content[0].text
        rows = [ln for ln in txt.splitlines() if ln.startswith("| 2027-")]
        self.assertEqual(len(rows), 3)
        for ln in rows:
            self.assertEqual(ln.count("|"), 5, ln)
            self.assertTrue(ln.endswith("|"), ln)
        self.assertIn("〜01/15", rows[0])
        self.assertNotIn("〜", rows[1])
        self.assertIn("〜02/02", rows[2])
        self.assertIn("毎週", rows[2])


class GroupDCalendarAstronomyTests(unittest.TestCase):
    """#13, #14, #15, #16, #20 の回帰テスト。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = store.STORE_PATH
        store.STORE_PATH = str(Path(self._tmp.name) / "cal_astro.json")

    def tearDown(self):
        store.STORE_PATH = self._old_path
        self._tmp.cleanup()

    def test_issue_13_past_and_boundary_months_survive_prune_on_repeat_calls(self):
        with mock.patch.object(sc, "_ensure_coverage", return_value=[]):
            r1 = sc.space_calendar(year=2024, month=4, place="東京", kinds="sky,holiday")
            r2 = sc.space_calendar(year=2024, month=4, place="東京", kinds="sky,holiday")
        self.assertEqual(len(r1.structuredContent["events"]), 9)
        self.assertEqual(len(r2.structuredContent["events"]), 9)
        self.assertFalse(store.source_is_fresh("computed:2024-04", None, window=sc.COMPUTED_WINDOW))

    def test_issue_14_and_15_coordinate_place_name_and_dst_conversion(self):
        ny = ZoneInfo("America/New_York")
        self.assertEqual(se._zone_offset(ny, dt.datetime(2027, 3, 14, 6, 30)), -5.0)
        self.assertEqual(se._zone_offset(ny, dt.datetime(2027, 3, 14, 7, 30)), -4.0)
        self.assertEqual(se._zone_offset(ny, dt.datetime(2027, 11, 7, 5, 30)), -4.0)
        self.assertEqual(se._zone_offset(ny, dt.datetime(2027, 11, 7, 6, 30)), -5.0)

        se._local_tz.__dict__.setdefault("_names", {})[(40.7, -74.0)] = "America/New_York"
        with mock.patch.object(sc, "_ensure_coverage", return_value=[]):
            r = sc.space_calendar(year=2027, month=3, lat=40.7128, lon=-74.006, kinds="sky,holiday")
        txt = r.content[0].text
        alt = r.content[1].altText
        cap = r.structuredContent["figure"]["caption"]
        notes = " ".join(r.structuredContent["figure"]["notes"])
        for s in (txt, alt, cap, notes):
            self.assertNotIn("東京", s)
        self.assertEqual(r.structuredContent["tz_label"], "UTC-5〜UTC-4")
        self.assertIs(r.structuredContent["tz_is_estimate"], False)
        by_t = {e["title"]: e for e in r.structuredContent["events"]}
        self.assertTrue(by_t["新月"]["dt"].startswith("2027-03-08T04:29"))
        self.assertTrue(by_t["上弦"]["dt"].startswith("2027-03-15T12:25"))
        ev = sc.calendar_events(year=2027, month=3, place="New York", kinds="sky,holiday")
        ev_t = {e["title"]: e for e in ev.structuredContent["events"]}
        self.assertEqual(ev_t["新月"]["dt"], by_t["新月"]["dt"])
        self.assertEqual(ev_t["上弦"]["dt"], by_t["上弦"]["dt"])

    def test_issue_16_outer_planet_conjunction_and_opposition_and_v1_upgrade(self):
        with mock.patch.object(sc, "_ensure_coverage", return_value=[]):
            r_feb = sc.space_calendar(year=2027, month=2, place="東京", kinds="sky")
            r_mar = sc.space_calendar(year=2027, month=3, place="東京", kinds="sky")
            r_sep = sc.space_calendar(year=2027, month=9, place="東京", kinds="sky")
        feb = {e["title"]: e["date"] for e in r_feb.structuredContent["events"]}
        mar = {e["title"]: e["date"] for e in r_mar.structuredContent["events"]}
        sep = {e["title"]: e["date"] for e in r_sep.structuredContent["events"]}
        self.assertEqual(feb.get("木星が衝（観測好機）"), "2027-02-11")
        self.assertEqual(feb.get("火星が衝（観測好機）"), "2027-02-20")
        self.assertEqual(feb.get("水星が内合（太陽の手前・観測不向き）"), "2027-02-19")
        self.assertIn("海王星が合（太陽と同方向・観測不向き）", mar)
        self.assertNotIn("海王星が衝（観測好機）", mar)
        self.assertEqual(sep.get("海王星が衝（観測好機）"), "2027-09-28")

        # 旧 v1 誤レコードが自動的に v2 へ更新されること
        store.STORE_PATH = str(Path(self._tmp.name) / "v1_planet.json")
        store.upsert([{
            "key": "computed:planet:20270324T231240", "kind": "sky",
            "title": "海王星が衝（観測好機）", "start_utc": "2027-03-24T23:12:40Z", "solid": True,
        }], "computed:2027-03", window="v1", complete=True, ttl=store.TTL_NEVER)
        upg = sc.calendar_events(year=2027, month=3, place="東京", kinds="sky")
        titles = [e["title"] for e in upg.structuredContent["events"]]
        self.assertIn("海王星が合（太陽と同方向・観測不向き）", titles)
        self.assertNotIn("海王星が衝（観測好機）", titles)

    def test_issue_20_lunar_eclipses_use_eclipselib_and_drop_false_2031_nov_eclipse(self):
        with mock.patch.object(sc, "_ensure_coverage", return_value=[]):
            r_may = sc.space_calendar(year=2031, month=5, place="東京", kinds="sky")
            r_nov = sc.space_calendar(year=2031, month=11, place="東京", kinds="sky")
        may_ecl = [e for e in r_may.structuredContent["events"] if "月食" in e["title"]]
        nov_ecl = [e for e in r_nov.structuredContent["events"] if "月食" in e["title"]]
        nov_fm = [e for e in r_nov.structuredContent["events"] if e["title"] == "満月"]
        self.assertEqual(len(may_ecl), 1)
        self.assertIn("半影", may_ecl[0]["title"])
        self.assertEqual(nov_ecl, [])
        self.assertEqual(len(nov_fm), 1)


if __name__ == "__main__":
    unittest.main()

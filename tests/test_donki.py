"""donki の既定期間（_default_window）と並列取得・接続再利用の回帰テスト。

DONKI の startDate/endDate は UTC の日付境界。既定窓をホストのローカル日付
（date.today()）で組むと UTC 以外の環境で窓が 1 日ずれる（東京では未明 9 時間）。
また `kind="all"` は 4 カテゴリを並列取得しつつ表示順を固定し、通常時は共有 Session を
使って TCP/TLS 接続を再利用する。
"""
import datetime
import time
import unittest
from unittest import mock

import requests


class _FixedUTC:
    """donki.datetime の代用品。now() は常に 2026-11-07 20:00 UTC（= JST 11/8 05:00）。"""

    timezone = datetime.timezone
    timedelta = datetime.timedelta

    class datetime:
        @staticmethod
        def now(tz=None):
            fixed = datetime.datetime(2026, 11, 7, 20, 0, tzinfo=datetime.timezone.utc)
            return fixed.astimezone(tz) if tz else fixed


class DefaultWindowTests(unittest.TestCase):
    def test_default_window_uses_utc_date(self):
        """endDate は UTC の日付（ローカル JST なら 1 日進んだ日付にならない）。"""
        from space_finder_mcp import donki
        with mock.patch.object(donki, "datetime", _FixedUTC):
            w = donki._default_window(7)
        self.assertEqual(w["endDate"], "2026-11-07")   # UTC 基準。date.today() なら JST で 2026-11-08
        self.assertEqual(w["startDate"], "2026-10-31")


class ParallelFetchAndSessionTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import donki
        donki._get_cached.cache_clear()
        donki.space_weather.cache_clear()

    def tearDown(self):
        from space_finder_mcp import donki
        donki._get_cached.cache_clear()
        donki.space_weather.cache_clear()

    def test_space_weather_all_fetches_in_parallel_and_preserves_order(self):
        """kind='all' が 4 カテゴリを並列取得し、完了順に関わらず表示順を維持すること。"""
        from space_finder_mcp import donki

        # わざと FLR を最も遅く、SEP を最も速く返す
        delays = {"FLR": 0.20, "CME": 0.16, "GST": 0.12, "SEP": 0.08}

        def fake_get_cached(endpoint, start_date=None, end_date=None):
            time.sleep(delays[endpoint])
            return []

        t0 = time.perf_counter()
        with mock.patch.object(donki, "_get_cached", side_effect=fake_get_cached):
            res = donki.space_weather(kind="all")
        elapsed = time.perf_counter() - t0

        # 直列なら 0.56s 以上かかる。並列なら最長 0.20s + オーバーヘッド程度
        self.assertLess(elapsed, 0.45, f"並列実行されていない可能性: {elapsed:.3f}s")
        self.assertEqual(res.structuredContent["errors"], [])
        self.assertEqual(
            list(res.structuredContent["data"].keys()),
            ["太陽フレア", "コロナ質量放出(CME)", "地磁気嵐", "太陽粒子現象"],
        )

    def test_space_weather_all_partial_failure_does_not_block_others(self):
        """並列取得で SEP のみタイムアウトしても他 3 カテゴリを返し、失敗を errors に残すこと。"""
        from space_finder_mcp import donki

        def fake_get_cached(endpoint, start_date=None, end_date=None):
            if endpoint == "SEP":
                raise requests.ReadTimeout("simulated SEP timeout")
            return []

        with mock.patch.object(donki, "_get_cached", side_effect=fake_get_cached):
            res = donki.space_weather(kind="all")

        sc = res.structuredContent
        self.assertEqual(
            list(sc["data"].keys()),
            ["太陽フレア", "コロナ質量放出(CME)", "地磁気嵐"],
        )
        self.assertEqual(len(sc["errors"]), 1)
        self.assertIn("太陽粒子現象", sc["errors"][0])

    def test_get_uses_shared_session_when_unpatched(self):
        """requests.get が差し替えられていない通常時は共有 _session.get を使うこと。"""
        from space_finder_mcp import donki

        fake_resp = mock.MagicMock()
        fake_resp.history = []
        fake_resp.json.return_value = []
        fake_resp.raise_for_status.return_value = None

        with mock.patch.object(donki._session, "get", return_value=fake_resp) as m_get:
            got = donki._get("SEP", {})

        self.assertEqual(got, [])
        self.assertEqual(m_get.call_count, 1)
        self.assertTrue(m_get.call_args.args[0].endswith("/SEP"))

    def test_non_list_payload_is_error_not_empty_success(self):
        """HTTP 200 でも dict（メッセージ等）は「記録なし」成功にしない（実測 2026-12-22）。"""
        from space_finder_mcp import donki
        import requests as _rq

        class _R:
            def __init__(self, payload):
                self._p = payload; self.status_code = 200; self.history = []
                self.headers = {"Content-Type": "application/json"}
                self.content = b"{}"
            def raise_for_status(self): pass
            def json(self): return self._p

        with mock.patch.object(requests, "get", return_value=_R({"message": "rate limited"})):
            with self.assertRaises(_rq.RequestException):
                donki._get("FLR", {})

    def test_bad_row_types_do_not_leak(self):
        """classType が数値・beginTime が None の行でも例外を漏らさない（実測 2026-12-22）。"""
        from space_finder_mcp import donki
        orig = donki._get_cached
        donki._get_cached = lambda *a, **k: [
            {"flrID": "x", "classType": 5, "beginTime": None, "peakTime": None}]
        donki.space_weather.cache_clear()
        try:
            res = donki.space_weather(kind="flare", limit=3)
        finally:
            donki._get_cached = orig
            donki.space_weather.cache_clear()
        self.assertIn("5", res.content[0].text)


if __name__ == "__main__":
    unittest.main()

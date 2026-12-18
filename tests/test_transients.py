"""過渡天体ブローカー（transients.py）のオフライン回帰テスト。"""
import json
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, "src")


class _FakeResp:
    def __init__(self, obj, status=200):
        self.status_code = status
        self._obj = obj
        self.text = json.dumps(obj, ensure_ascii=False)
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._obj

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)  # type: ignore[arg-type]


class TransientsTests(unittest.TestCase):
    def setUp(self):
        from space_finder_mcp import transients
        self.T = transients
        transients.transient_alerts.cache_clear()

    def test_alerce_list_and_class(self):
        seen = {}

        def fake_get(url, params=None, headers=None, timeout=None):
            seen["params"] = dict(params or {})
            return _FakeResp({"items": [
                {"oid": "ZTF26ackmrgn", "meanra": 204.23, "meandec": 2.48, "ndet": 6,
                 "lastmjd": 61392.5, "class": "SNIa", "probability": 0.42, "classifier": "lc_classifier"}
            ]})

        with mock.patch.object(requests, "get", fake_get):
            r = self.T.transient_alerts(broker="alerce", obj_class="SNIa", limit=5)
        self.assertEqual(seen["params"]["class"], "SNIa")
        self.assertEqual(r.structuredContent["shown"], 1)
        self.assertIn("ZTF26ackmrgn", r.content[0].text)

    def test_antares_detail(self):
        payload = {"data": {
            "id": "ANT2021y65ce",
            "attributes": {
                "ra": 37.28, "dec": 9.25, "tags": ["high_pm"], "catalogs": [],
                "lightcurve": "time,mag\n1,19.4\n2,19.3\n",
                "properties": {"ztf_object_id": "ZTF21abxxjrh", "newest_alert_magnitude": 19.3},
            },
        }}
        with mock.patch.object(requests, "get", lambda *a, **k: _FakeResp(payload)):
            r = self.T.transient_alerts(broker="antares", object_id="ANT2021y65ce")
        self.assertEqual(r.structuredContent["detail"]["lightcurve_rows"], 2)
        self.assertEqual(r.structuredContent["detail"]["ztf_id"], "ZTF21abxxjrh")

    def test_unknown_broker_and_error(self):
        r = self.T.transient_alerts(broker="nope")
        self.assertEqual(r.structuredContent["error"], "unknown broker")
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")):
            r2 = self.T.transient_alerts(broker="alerce")
        self.assertIn("error", r2.structuredContent)


if __name__ == "__main__":
    unittest.main()

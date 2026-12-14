"""STAC 系ツール共通の入力検証ヘルパー（ツール定義は持たない）。

bbox と雲量上限(%)のパースを1箇所に集約する。従来は各ツールが float() を
無防備に呼んでいたため、数値でない入力で ValueError が MCP 呼び出しごと
外へ漏れ、また要素数や範囲の検証が無いままAPIへ送って 500 を誘発していた。

戻り値は (値, エラーメッセージ) のタプル。エラー時は値が None になる。
"""
from __future__ import annotations

import calendar
import datetime as _dt
import re
from typing import Optional


def parse_bbox(bbox) -> tuple[Optional[list], Optional[str]]:
    """'lon_min,lat_min,lon_max,lat_max' を [float, float, float, float] に変換する。

    戻り: (bbox, エラーメッセージ)。エラー時は (None, 理由)。
    """
    if bbox is None or str(bbox).strip() == "":
        return None, None
    try:
        vals = [float(x) for x in str(bbox).replace(",", " ").split()]
    except (TypeError, ValueError):
        return None, "bbox は 'lon_min,lat_min,lon_max,lat_max'（数値4つ）で指定してください。"
    if len(vals) != 4:
        return None, ("bbox は数値4つ（lon_min,lat_min,lon_max,lat_max）で指定してください"
                      "（指定された数: " + str(len(vals)) + "）。")
    lon_min, lat_min, lon_max, lat_max = vals
    if not (-180.0 <= lon_min <= 180.0 and -180.0 <= lon_max <= 180.0):
        return None, "bbox の経度は -180〜180 の範囲で指定してください。"
    if not (-90.0 <= lat_min <= 90.0 and -90.0 <= lat_max <= 90.0):
        return None, "bbox の緯度は -90〜90 の範囲で指定してください。"
    if lon_min > lon_max or lat_min > lat_max:
        return None, "bbox は min <= max の順（lon_min,lat_min,lon_max,lat_max）で指定してください。"
    return vals, None


def parse_cloud_cover(value) -> tuple[Optional[float], Optional[str]]:
    """雲量上限(%)を float に変換する。戻り: (値, エラーメッセージ)。"""
    if value is None:
        return None, None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None, "max_cloud_cover は数値(%)で指定してください。"
    if not (0.0 <= v <= 100.0):
        return None, "max_cloud_cover は 0〜100(%)の範囲で指定してください。"
    return v, None


def expand_datetime(value) -> str:
    """日付のみの指定（YYYY-MM-DD / YYYY-MM / YYYY、"/" 区切りの start/end）を
    RFC3339 の full timestamp へ展開する。余分な区切り・開始 > 終了は None。

    CDSE（Copernicus）と AWS Earth Search は date-only を 400 で拒否する（実測:
    "invalid datetime separator, expected `T`" / "does not match RFC3339 format"）。
    INPE / DLR / UK は date-only も受理するが full timestamp も受理するため、
    どの STAC 系ツールで通してもよい。既に "T" を含む値は書き換えない。
    """
    v = str(value or "").strip()
    if not v:
        return v
    # 既に full timestamp（"T" を含む）は書き換えない（v0.50.0 の契約）
    if "T" in v:
        return v
    parts = [p.strip() for p in v.split("/")]
    # 3 つ以上（"2026-01/2026-02/2026-03"）は誤入力。旧実装は 3 つ目以降を
    # 黙って捨て、範囲の終わりが 2026-02 になるまま送っていた。
    if len(parts) > 2:
        return None

    _bounds = _date_bounds

    if len(parts) == 1:
        b = _bounds(parts[0])
        # 展開できない（存在しない暦日・形式外）ときは None。呼び出し側がエラー結果を返す
        # （v0.50.0 で date-only を展開するようにしたものの、02-30 等はそのまま API へ
        # 流れて CDSE / AWS が 400 を返していた。実測 2026-11-10）
        return f"{b[0]}/{b[1]}" if b else None
    b1, b2 = _bounds(parts[0]), _bounds(parts[1])
    # 片側が空（"2026-01-01/" のような開いた範囲）はそのまま残す。空でない側が
    # 解析できないときだけ None（存在しない暦日を API へ流さない）
    if parts[0] and not b1:
        return None
    if parts[1] and not b2:
        return None
    a = b1[0] if b1 else parts[0]
    b = b2[1] if b2 else parts[1]
    # 開始 > 終了（"2026-05/2026-02"）は 0 件になるだけで理由が分からないので弾く
    if b1 and b2 and a > b:
        return None
    return f"{a}/{b}"


def _date_bounds(part: str):
    """日付のみの指定（YYYY-MM-DD / YYYY-MM / YYYY）→ (開始, 終了) の RFC3339。"""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", part)
    if m:
        try:
            _dt.date(*(int(x) for x in m.groups()))
        except ValueError:
            return None
        return part + "T00:00:00Z", part + "T23:59:59Z"
    m = re.match(r"^(\d{4})-(\d{2})$", part)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        try:
            last = calendar.monthrange(y, mo)[1]
        except ValueError:
            return None
        return f"{part}-01T00:00:00Z", f"{part}-{last:02d}T23:59:59Z"
    m = re.match(r"^(\d{4})$", part)
    if m:
        return part + "-01-01T00:00:00Z", part + "-12-31T23:59:59Z"
    return None


def datetime_error(value) -> tuple:
    """`expand_datetime` が None を返した理由を (エラーコード, 文面) にする。

    区切りの余分・開始 > 終了は "bad datetime"（形式の誤り）、存在しない暦日は
    従来どおり "bad date"（既存のエラー契約を変えない）。
    """
    v = str(value or "").strip()
    parts = [p.strip() for p in v.split("/")]
    if len(parts) > 2:
        return "bad datetime", ("datetime は '開始/終了' の 2 つまでで指定してください"
                               "（受け取った値: {}）".format(v[:80]))
    if len(parts) == 2 and parts[0] and parts[1]:
        b1, b2 = _date_bounds(parts[0]), _date_bounds(parts[1])
        if b1 and b2:
            return "bad datetime", ("datetime の開始が終了より後になっています（{} > {}）"
                                    .format(b1[0], b2[1]))
    return "bad date", "datetime の日付が存在しません（受け取った値: {}）".format(v[:80])

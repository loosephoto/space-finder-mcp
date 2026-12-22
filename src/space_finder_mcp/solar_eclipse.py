"""日食の時系列パネル合成（太陽を月が欠く過程を画像化, 認証不要）。

指定した観測地・日付で、太陽と月の見かけの重なり（日食）を JPL DE421 + Skyfield で
実測計算し、食の始まり〜最大〜終わりを数枚のパネルに合成して返す。サンプル画像の
「部分日食が時系列で並ぶ」レイアウトを再現する。

- 天体位置は JPL DE421 暦表 + Skyfield（ローカル/認証不要）。
- 太陽・月の視角半径と角距離を観測地の視位置（topocentric apparent）で計算。
- 月の位置角（PA, 天の北から東回り）を求め、太陽円盤を正しく欠く位置に月を描画。
- 食の種類を食分から判定: >=0.995 かつ月>=太陽 なら皆既、月<太陽 なら金環、それ以外は部分。

返却: content に base64 画像(ImageContent)、structuredContent に食の種別・最大食分・場所JSON。
出典: JPL DE421 + Skyfield。
"""
from __future__ import annotations

import copy
import datetime
import io
import json
import math
import os
import re
from typing import Optional

from mcp.types import CallToolResult, ImageContent, TextContent

from .cache import TTL_DAILY, ttl_cache
from .ephemeris import EphemerisUnavailable, error_result as _ephemeris_error_result
from .img_common import (as_image, figure_notes, figure_payload,
                         figure_text_block, load_font, media_link_line,
                         save_output, scale_spec, view_spec)
from .input_utils import as_float, json_object
from .name_common import ResolverUnavailable
from .places import resolve_place as _resolve_place


# 太陽・月の実半径 (km)
_R_SUN = 696000.0
_R_MOON = 1737.4
# 既定（date 省略）で「その観測地でこれから見える次の日食」を探す窓（日）。
# 実測: 東京では 800日（約2年）以内に可視の日食が無い期間があり、既定引数で
# 「見つかりません」しか返せなかった（東京の次の可視日食は 2030-06-01 の部分日食）。
# 太陽が地平線下で見えない食も候補から外れるため、窓は4年弱に広げる。
_SEARCH_DAYS = 1400
# 新月の粗い走査（15分刻み）で取りこぼさないための余裕（度）。
# 15分刻みのサンプリング誤差 ~0.07° を吸収し、縁の食も候補に残す。
_SCREEN_MARGIN_DEG = 0.1

def _eph_range_error_result(ex):
    """Skyfield の EphemerisRangeError をエラー結果にする（例外を外へ漏らさない）。"""
    from .ground_view import EPH_MAX_UTC, EPH_MIN_UTC
    supported = "{} 〜 {}".format(EPH_MIN_UTC.strftime("%Y-%m-%d"),
                                 EPH_MAX_UTC.strftime("%Y-%m-%d"))
    return CallToolResult(
        content=[TextContent(type="text",
                             text="天体暦（JPL DE421）は {} の期間だけを収録しています。"
                                  "date をこの範囲内で指定してください（{}）".format(
                                      supported, str(ex)[:120]))],
        structuredContent={"error": "ephemeris_range", "supported": supported})


def _ephemeris_range_guard(parts):
    """UTC の (y, mo, d, ...) が暦の収録期間外ならエラー結果を返す（範囲内は None）。"""
    from .ground_view import EPH_MAX_UTC, EPH_MIN_UTC, ephemeris_range_error
    msg = ephemeris_range_error(parts)
    if not msg:
        return None
    supported = "{} 〜 {}".format(EPH_MIN_UTC.strftime("%Y-%m-%d"),
                                 EPH_MAX_UTC.strftime("%Y-%m-%d"))
    return CallToolResult(
        content=[TextContent(type="text", text=msg)],
        structuredContent={"error": "ephemeris_range", "supported": supported})


def _search_days_clamped(days):
    """検索窓を天体暦の収録末までに収める（超えると EphemerisRangeError で落ちる）。"""
    from .ground_view import EPH_MAX_UTC
    today = datetime.datetime.now(datetime.timezone.utc).date()
    left = (EPH_MAX_UTC.date() - today).days - 1
    return max(30, min(int(days), left))


_TZ_PROBE_URL = "https://api.open-meteo.com/v1/forecast"
_TZ_NAME_FILE = "tz_names.json"


def _tz_key(lat, lon) -> str:
    return "{:.1f},{:.1f}".format(lat, lon)


def _tz_names_path() -> str:
    from .cache import CACHE_ROOT
    return os.path.join(CACHE_ROOT, _TZ_NAME_FILE)


def _tz_names_disk() -> dict:
    """座標→IANA タイムゾーン名のディスクキャッシュ（プロセスを跨いで通信を省く）。"""
    try:
        with open(_tz_names_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tz_name_save(key: str, name: str) -> None:
    data = _tz_names_disk()
    if data.get(key) == name:
        return
    data[key] = name
    path = _tz_names_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "{}.{}.tmp".format(path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)              # 途中書きを見せない
    except OSError:
        pass


def _tz_probe(lat, lon):
    """Open-Meteo から (IANA 名, 現在の UTC オフセット[時間]) を 1 回で取る。

    `timezone=auto` の応答は IANA 名（例 "America/New_York"）と
    `utc_offset_seconds` を返す（実測 2026-12-14）。失敗時は (None, None)。
    """
    try:
        import requests as _rq
        rr = _rq.get(_TZ_PROBE_URL,
                     params={"latitude": lat, "longitude": lon, "timezone": "auto",
                             "current_weather": "false", "forecast_days": 1},
                     headers={"User-Agent": "space-finder-mcp/0.64 (MCP)"}, timeout=(20, 20))
        rr.raise_for_status()
        d = json_object(rr)
    except Exception:
        return None, None
    name = str(d.get("timezone") or "").strip() or None
    try:
        sec = d.get("utc_offset_seconds")
        off = float(sec) / 3600.0 if sec is not None else None
    except (TypeError, ValueError):
        off = None
    return name, off


def _tz_zone(name):
    """IANA 名 → zoneinfo。tzdata が無い環境では None（概算へ落とす）。"""
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name))
    except Exception:                      # ZoneInfoNotFoundError / tzdata 未導入
        return None


def _zone_offset(zone, when):
    """zoneinfo と UTC naive datetime → その瞬間のオフセット（時間）。"""
    if zone is None or when is None:
        return None
    try:
        utc_dt = when if when.tzinfo is not None else when.replace(tzinfo=datetime.timezone.utc)
        off = utc_dt.astimezone(zone).utcoffset()
        return None if off is None else off.total_seconds() / 3600.0
    except Exception:
        return None


def _has_tz_zone(lat, lon) -> bool:
    """指定座標に有効な IANA タイムゾーン名（メモリまたはディスク）があるかを返す。"""
    lat, lon = as_float(lat, 0.0, -90.0, 90.0), as_float(lon, 0.0, -180.0, 180.0)
    key = (round(lat, 1), round(lon, 1))
    names = _local_tz.__dict__.get("_names") or {}
    name = names.get(key) or _tz_names_disk().get(_tz_key(*key))
    return _tz_zone(name) is not None


def _pick_max_frame(frames):
    """食分が最大のフレームを選ぶ（可視区間の中央を選んでいた旧実装の置換）。

    可視区間が日の出・日没で切れると中央フレームは最大食分とずれる
    （実測 2026-12-22: 合成フレームで最大 0.70 に対し中央は 0.35）。
    """
    return max(frames or [None], key=lambda f: (float(f.get("mag", 0.0) or 0.0) if isinstance(f, dict) else -1.0))


def _local_tz(lat, lon, when=None):
    """観測地の UTC オフセット（時間・DST 込み）を返す。

    when は UTC の datetime（naive）。省略時は「いま」。
    IANA 名が取れていれば zoneinfo で **日付ごと** に求める（旧実装は「いま」の値を
    丸めて 1 か月ぶん使い回していたため、DST のある地域で夏と冬が 1 時間ずれていた）。
    名前が不明なら「いま」の値（取れなければ経度/15 の概算）を返す。
    """
    lat, lon = as_float(lat, 0.0, -90.0, 90.0), as_float(lon, 0.0, -180.0, 180.0)
    key = (round(lat, 1), round(lon, 1))
    cache = _local_tz.__dict__.setdefault("_c", {})
    names = _local_tz.__dict__.setdefault("_names", {})
    if key not in cache or names.get(key) is None:
        # 前回プローブに失敗して「名前なし＋概算」が残っている場合は再プローブする
        # （旧実装は概算キャッシュを固定化し、復旧後も再試行しなかった。実測 2026-12-22）。
        name = _tz_names_disk().get(_tz_key(*key))
        zone = _tz_zone(name)
        off = _zone_offset(zone, datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))
        if off is not None:
            names[key] = name
            cache[key] = off
        else:
            name, off = _tz_probe(lat, lon)
            names[key] = name or None
            if name:
                _tz_name_save(_tz_key(*key), name)
            cache[key] = off if off is not None else float(round(lon / 15.0))
    if when is None:
        return cache[key]
    off = _zone_offset(_tz_zone(names.get(key)), when)
    return cache[key] if off is None else off


def _local_tz_offline(lat, lon, when=None):
    """通信せずに分かる範囲で UTC オフセットを返す（`calendar_events` 用）。

    `calendar_events` は「外部APIを呼ばない」契約なので、IANA 名がメモリ／ディスクに
    無いときは経度/15 の概算にする（初回だけ最大 1〜2 時間ずれうる）。
    """
    lat, lon = as_float(lat, 0.0, -90.0, 90.0), as_float(lon, 0.0, -180.0, 180.0)
    key = (round(lat, 1), round(lon, 1))
    cache = _local_tz.__dict__.setdefault("_c", {})
    names = _local_tz.__dict__.setdefault("_names", {})
    name = names.get(key) or _tz_names_disk().get(_tz_key(*key))
    zone = _tz_zone(name)
    if zone is not None:
        names.setdefault(key, name)
        if when is None:
            when = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        off = _zone_offset(zone, when)
        if off is not None:
            cache.setdefault(key, off)
            return off
    return cache.get(key, float(round(lon / 15.0)))


def _tz_abbrev(iana_name):
    """IANA 名から略称（Asia/Tokyo → JST、Asia/Seoul → KST 等）を引く。取れなければ None。"""
    if not iana_name:
        return None
    try:
        from zoneinfo import ZoneInfo
        import datetime as _dt
        z = ZoneInfo(str(iana_name))
        return _dt.datetime.now(z).strftime("%Z") or None
    except Exception:
        return None


def _tz_label(off, name=None):
    # UTC+9 は全て JST ではなく、IANA 名があればそちら（例 Asia/Seoul → KST）。
    if name:
        return str(name)
    return "JST" if abs(off - 9.0) < 0.01 else "UTC{:+g}".format(off)


def _tz_label_span(offsets):
    """1 か月などで使ったオフセット →「UTC+9」「UTC-5〜UTC-4」の表示。"""
    vals = sorted({round(float(o), 2) for o in offsets if o is not None})
    if not vals:
        return "UTC+0"
    if len(vals) == 1:
        return _tz_label(vals[0])
    return "{}〜{}".format(_tz_label(vals[0]), _tz_label(vals[-1]))


def _load():
    """(loader シム, ephemeris) を返す（`ephemeris` の共有ローダ。1 度だけ開く）。

    呼び出し側は `loader.timescale()` だけを使うので、互換シムを返して共有の timescale を
    渡す（毎回 SPK を開き直すとファイル記述子が解放されない。実測で ResourceWarning）。
    """
    from .ephemeris import timescale_shim
    return timescale_shim()


def _geom_many(site, times, sun, moon):
    """観測地・複数時刻の (視角半径deg, 角距離deg, 位置角PA) を**まとめて**返す。

    Skyfield は時刻の配列を受け取れる。1点ずつ計算すると、点の数だけ JPL 天体暦の
    補間（spk.compute_and_differentiate）をやり直すことになる（実測: 日食探索の
    5152点で 28秒・spk 呼び出し 129k 回）。配列で渡すと補間は1回にまとまり、
    同じ式・同じ値のまま数秒で終わる。

    戻り: (rs, rm, sep, pa) の numpy 配列（`times` と同じ長さ）。
    """
    import numpy as np
    s = site.at(times).observe(sun).apparent()
    m = site.at(times).observe(moon).apparent()
    sep = np.atleast_1d(s.separation_from(m).degrees)
    rs = np.degrees(np.arcsin(_R_SUN / np.atleast_1d(s.distance().km)))
    rm = np.degrees(np.arcsin(_R_MOON / np.atleast_1d(m.distance().km)))
    # 位置角 PA(天の北=0 から東回り) で月が太陽のどちら側に見えるか
    s_ra, s_dec, _ = s.radec()
    m_ra, m_dec, _ = m.radec()
    dra = np.radians((np.atleast_1d(m_ra.hours) - np.atleast_1d(s_ra.hours)) * 15.0)
    sd = np.radians(np.atleast_1d(s_dec.degrees))
    md = np.radians(np.atleast_1d(m_dec.degrees))
    pa = np.degrees(np.arctan2(np.sin(dra),
                               np.cos(sd) * np.tan(md) - np.sin(sd) * np.cos(dra))) % 360.0
    return rs, rm, sep, pa


def _sun_alt_many(site, times, sun):
    """複数時刻の太陽高度(deg)をまとめて返す（太陽が地平線下なら食は見えない）。"""
    import numpy as np
    return np.atleast_1d((sun - site).at(times).altaz()[0].degrees)


def _eclipse_type(mag, rs, rm):
    if mag >= 0.995:
        return "皆既日食" if rm >= rs else "金環日食"
    if mag >= 0.01:
        return "部分日食"
    return None


def _scan_day(eph, ts, site, sun, moon, y, mo, d, jst_offset):
    """指定日(現地時)に「その観測地で見える」日食を返す。見える食が無ければ None。

    食は現地の日付をまたぐ（例: 23:25 開始 → 翌 00:37 終了）ことがあるため、走査は
    指定日の前後6時間（計36時間）に広げ、可視区間が指定日にかかるものだけを採用する。
    さらに太陽が地平線下の時間帯は物理的に見えないので除外し（高度>0 の分のみ採用）、
    最大食分も可視区間の中で求める。全日食が地平線下なら {"visible": False, ...} を返す。
    """
    jst0 = datetime.datetime(y, mo, d, 0, 0)
    utc0 = jst0 - datetime.timedelta(hours=jst_offset)
    jd_start = ts.utc(utc0.year, utc0.month, utc0.day,
                      utc0.hour, utc0.minute).tt - 6 / 24.0
    # まず30分刻み（73点）で走査して「食が起きている時間帯」だけを特定する。食は2〜3時間
    # 続くので30分刻みでも取りこぼさない。食の無い日はここで終わる（実測: 全36時間を2分
    # 刻みで舐めると ~5秒/日、30分刻みなら ~0.3秒/日。探索では食の無い日を何日も調べる）。
    import numpy as np
    jds = jd_start + np.arange(36 * 2 + 1) * (30 / 1440.0)
    rs_a, rm_a, sep_a, _pa_a = _geom_many(site, ts.tt_jd(jds), sun, moon)
    span = [float(jd) for jd, rs, rm, sep in zip(jds, rs_a, rm_a, sep_a)
            if sep < (rs + rm)]
    if not span:
        return None
    # 食の時間帯（前後40分の余裕）だけ 2分刻みで精密走査する（最大食分の分解能を確保）
    fine = []
    jd = span[0] - 40 / 1440.0
    while jd <= span[-1] + 40 / 1440.0:
        fine.append(jd)
        jd += 2 / 1440.0
    tt_fine = ts.tt_jd(fine)
    rs_a, rm_a, sep_a, pa_a = _geom_many(site, tt_fine, sun, moon)
    # 高度は食の時間帯だけ計算する（全36時間分ではコストが高い）
    alt_a = _sun_alt_many(site, tt_fine, sun)
    occ = []
    for jd, rs, rm, sep, pa, alt in zip(fine, rs_a, rm_a, sep_a, pa_a, alt_a):
        if sep < (rs + rm):
            occ.append({"jd": float(jd), "rs": float(rs), "rm": float(rm),
                        "sep": float(sep), "pa": float(pa), "alt": float(alt)})
    if not occ:
        return None
    vis = [o for o in occ if o["alt"] > 0.0]
    if not vis:
        b = min(occ, key=lambda o: o["sep"])
        return {"visible": False,
                "max_mag": max(0.0, (b["rs"] + b["rm"] - b["sep"]) / (2 * b["rs"])),
                "sun_alt_max_deg": round(max(o["alt"] for o in occ), 1),
                "frames": [], "jd_center": b["jd"]}
    first_jd, last_jd = vis[0]["jd"], vis[-1]["jd"]
    best = min(vis, key=lambda o: o["sep"])
    mag = max(0.0, (best["rs"] + best["rm"] - best["sep"]) / (2 * best["rs"]))
    kind = _eclipse_type(mag, best["rs"], best["rm"])
    if kind is None:
        return None
    duration = max(0.05, last_jd - first_jd)
    fracs = [0.0, 0.15, 0.35, 0.5, 0.65, 0.85, 1.0]
    jds_fr = [first_jd + duration * f for f in fracs]
    tt_fr = ts.tt_jd(jds_fr)
    rs_a, rm_a, sep_a, pa_a = _geom_many(site, tt_fr, sun, moon)
    alt_a = _sun_alt_many(site, tt_fr, sun)
    frames = []
    for jd_f, rs_f, rm_f, sep_f, pa_f, alt_f in zip(jds_fr, rs_a, rm_a, sep_a, pa_a, alt_a):
        ud = ts.tt_jd(jd_f).utc_datetime() + datetime.timedelta(hours=jst_offset)
        mag_f = max(0.0, (rs_f + rm_f - sep_f) / (2 * rs_f))
        frames.append({"jd": float(jd_f), "jst": ud.strftime("%H:%M"),
                       "rs": float(rs_f), "rm": float(rm_f), "sep": float(sep_f),
                       "pa": float(pa_f), "mag": float(mag_f),
                       "alt": round(float(alt_f), 1)})
    return {"jd_center": best["jd"], "max_mag": mag, "kind": kind, "rs": best["rs"],
            "rm": best["rm"], "pa_center": best["pa"], "frames": frames,
            "start_jd": first_jd, "end_jd": last_jd, "visible": True,
            "sun_alt_deg": round(best["alt"], 1)}


# ---------- ツール ----------
@ttl_cache(TTL_DAILY, maxsize=128)
def _scan_day_cached(lat: float, lon: float, y: int, mo: int, d: int,
                     jst_offset: float):
    """指定日の日食判定（約7秒）を緯度経度丸め＋日付のキーでキャッシュする。

    同じ観測地・同じ日付なら結果は変わらない。戻り値は呼び出し側で書き換えるため
    使う側で deepcopy すること。日食が無い場合(None)も決定的なのでキャッシュする。
    """
    loader, eph = _load()
    ts = loader.timescale()
    from skyfield.api import wgs84
    site = eph["earth"] + wgs84.latlon(lat, lon)
    return _scan_day(eph, ts, site, eph["sun"], eph["moon"], y, mo, d, jst_offset)


@ttl_cache(TTL_DAILY, maxsize=64)
def _next_eclipse_search(lat: float, lon: float, start_iso: str, days: int,
                         jst_offset: float):
    """「この観測地でこれから起こる次の日食」探索の結果をキャッシュする。

    _next_eclipse_date は site（Skyfield オブジェクト）を引数に取るため呼び出しごとに
    新しいオブジェクトになり lru_cache が効かない。緯度経度を小数2桁に丸めた値と
    開始日だけをキーにして、約23秒かかる探索を再利用する（TTL 1日）。
    戻り値は呼び出し側で書き換えられるので、使う側で deepcopy すること。
    """
    loader, eph = _load()
    ts = loader.timescale()
    from skyfield.api import wgs84
    site = eph["earth"] + wgs84.latlon(lat, lon)
    return _next_eclipse_date(eph, ts, site, datetime.date.fromisoformat(start_iso),
                             days=days, jst_offset=jst_offset)


def solar_eclipse_series(date: Optional[str] = None, place: Optional[str] = None,
                         lat: Optional[float] = None, lon: Optional[float] = None,
                         max_magnitude: bool = False) -> CallToolResult:
    """日食の時系列パネル画像（太陽が月に欠ける過程）を返す（認証不要）。

    例:「2035年9月2日の皆既日食を画像で」「東京で見える次の日食」「2019年の部分日食の進行」
    指定した観測地・日付で太陽と月の視位置を JPL DE421 + Skyfield で実測計算し、
    食の始まり〜最大〜終わりを複数パネルに並べて合成。月の位置角も正確に反映。

    date を省略した場合は、その観測地で「これから起こる次の日食」を約4年（1400日）先まで自動検索（800日では可視の食が無い観測地があるため）。
    描画するのは、その観測地で太陽が地平線より上にある時間帯だけ。最大食分も可視区間の中で
    求める。全日食が地平線下なら「見えません」と明示して図は返さない（見えない食を図にして
    誤解させないため。日付をまたぐ食も前後6時間まで含めて計算する）。
    max_magnitude=True で最大食のみの単一画像を返す（進行でなく最も欠けた瞬間だけ見たい時）。

    Args:
        date: 日付（例 "2035-09-02" / "2035/09/02" / "2035年9月2日"）。省略時は次の日食を検索。
        place: 観測地（例 "東京","大阪","new york"）。lat/lon 指定時は無視。省略時は東京。
        lat: 観測地の緯度。lon と併用時は place より優先。
        lon: 観測地の経度。
        max_magnitude: True で最大食のみの単一パネルを返す（既定 False=時系列）。

    インライン画像を表示できないハーネス（CLI系・Android系の codex / opencode など）向けに、
    content の先頭へ「🖼️ [生成した画像を開く: …](file:///…) ｜ 保存先: `…`」という
    アイコン付きリンクを必ず出します（画像は %LOCALAPPDATA%\\Temp\\space_finder_mcp\\out に
    保存し、同じパスを structuredContent.image_path にも入れます）。
    回答時はこのリンクをそのまま提示してください（画像が描画されない環境では唯一の導線）。
    """
    try:
        ll = _resolve_place(place, lat, lon)
    except ResolverUnavailable as ex:
        return CallToolResult(
            content=[TextContent(type="text",
                                 text="観測地 '{}' を解決できませんでした（地名解決サービスに接続できません: {}）"
                                      "。時間をおくか lat/lon を指定してください。".format(place, str(ex)[:120]))],
            structuredContent={"error": "resolver_unavailable", "place": str(place)},
        )
    if ll is None and (lat is not None or lon is not None):
        return CallToolResult(
            content=[TextContent(type="text", text="lat（-90〜90）と lon（-180〜180）は数値（度）で指定してください。")],
            structuredContent={"error": "invalid coordinates", "lat": str(lat), "lon": str(lon)},
        )
    if ll is None:
        # 地名を指定されたのに解決できなかった → 東京で代用しない（「パリ」と題した
        # 東京の図を返していた。実測 2026-11-10）。
        if place:
            return CallToolResult(
                content=[TextContent(type="text",
                                     text="観測地 '{}' を解決できませんでした。地名を変えるか lat/lon を数値で指定してください。"
                                          .format(place))],
                structuredContent={"error": "place not resolved", "place": str(place)},
            )
        ll = (35.68, 139.69)
    # 表示名は座標を優先する（places.resolve_place は lat/lon を優先するので、
    # place と座標を両方渡されたときに地名を出すと図と座標が食い違う）
    if lat is not None and lon is not None:
        place_ja = "緯度{:.2f}°・経度{:.2f}°".format(ll[0], ll[1])
    else:
        place_ja = str(place) if place else "東京"
    # タイムゾーン: 観測地のオフセット。日付が決まったらその日の値で引き直す
    # （DST のある地域で「今日の値」を別季節の日食に使わない）
    tz = _local_tz(ll[0], ll[1])
    _tzn = _local_tz.__dict__.get("_names", {}).get((round(ll[0], 1), round(ll[1], 1)))
    tz_label = _tz_label(tz, _tz_abbrev(_tzn) if _tzn else None)

    dates = []
    date_str = ""
    if date:
        m = re.match(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", str(date).strip())
        if not m:
            return CallToolResult(content=[TextContent(type="text",
                text="date の形式が不正です（例: 2035-09-02 または 2035年9月2日）")],
                structuredContent={"error": "bad date"})
        dates = [(int(m.group(1)), int(m.group(2)), int(m.group(3)))]
        try:
            # 存在しない暦日（2026-02-30 等）はここで弾く。素通しすると下流の
            # datetime.datetime() が ValueError を投げ、プロトコル経路では
            # structuredContent も無い isError 応答になる（実測 2026-11-10）。
            datetime.date(*dates[0])
        except ValueError:
            return CallToolResult(
                content=[TextContent(type="text",
                                     text="date の日付が存在しません（受け取った値: {}）。例: 2026-02-28".format(date))],
                structuredContent={"error": "bad date", "date": str(date)},
            )
        _r = _ephemeris_range_guard(dates[0])
        if _r is not None:
            return _r
        date_str = "{}年{}月{}日".format(*dates[0])
        date_disp = date_str
        tz = _local_tz(ll[0], ll[1], when=datetime.datetime(dates[0][0], dates[0][1], dates[0][2], 12))
        _tzn2 = _local_tz.__dict__.get("_names", {}).get((round(ll[0], 1), round(ll[1], 1)))
        tz_label = _tz_label(tz, _tz_abbrev(_tzn2) if _tzn2 else None)
    else:
        # 次の日食を自動検索（新月近傍のみ調べて高速化。約23秒かかるため
        # 緯度経度を丸めたキーで1日キャッシュし、戻り値は後段で書き換えるので deepcopy）
        days_win = _search_days_clamped(_SEARCH_DAYS)
        try:
            res = copy.deepcopy(_next_eclipse_search(
                round(ll[0], 2), round(ll[1], 2),
                datetime.datetime.now(datetime.timezone.utc).date().isoformat(), days_win, round(float(tz), 2)))
        except EphemerisUnavailable as _ex:     # 取得手順つきの文面をそのまま返す
            return _ephemeris_error_result(_ex)
        except Exception as _ex:               # 暦の端に触れたときだけエラー結果へ
            if type(_ex).__name__ != "EphemerisRangeError":
                raise
            return _eph_range_error_result(_ex)
        day_found, found = res if res else (None, None)
        dy, dmo, dd = day_found if day_found else (None, None, None)
        if not found:
            return CallToolResult(content=[TextContent(type="text",
                text="今後約{:.1f}年（{}日）にこの観測地で見える日食が見つかりませんでした。"
                 "特定の日付を調べるには date=\"2030-06-01\" のように指定してください".format(
                     days_win / 365.0, days_win))],
                structuredContent={"error": "no eclipse found"})
        date_str = "{}年{}月{}日".format(dy, dmo, dd)
        date_disp = date_str
        tz = _local_tz(ll[0], ll[1], when=datetime.datetime(dy, dmo, dd, 12))
        _tzn3 = _local_tz.__dict__.get("_names", {}).get((round(ll[0], 1), round(ll[1], 1)))
        tz_label = _tz_label(tz, _tz_abbrev(_tzn3) if _tzn3 else None)
        found["date_str"] = date_str
        found["tz_label"] = tz_label
        if max_magnitude:
            c = _pick_max_frame(found["frames"])
            found["frames"] = [c] if c is not None else found["frames"]
        return _finalize(found, place_ja, date_disp, ll)
    ev = None
    for (y, mo, d) in dates:
        # 指定日の判定も約7秒かかるため、丸めた緯度経度＋日付のキーで再利用
        try:
            ev = copy.deepcopy(_scan_day_cached(
                round(ll[0], 2), round(ll[1], 2), y, mo, d, round(float(tz), 2)))
        except EphemerisUnavailable as _ex:     # 取得手順つきの文面をそのまま返す
            return _ephemeris_error_result(_ex)
        except Exception as _ex:               # 暦の端に触れたときだけエラー結果へ
            if type(_ex).__name__ != "EphemerisRangeError":
                raise
            return _eph_range_error_result(_ex)
        if ev:
            break
    if ev is not None and not ev.get("visible", True):
        return CallToolResult(content=[TextContent(type="text",
            text="{} はこの観測地（緯度{:.2f}° 経度{:.2f}°）で日食がありますが、"
                 "太陽が地平線下（最大高度 {:.1f}°）のため見えません".format(
                     date_disp, ll[0], ll[1], ev.get("sun_alt_max_deg", 0.0)))],
            structuredContent={"error": "eclipse below horizon", "place": place_ja,
                               "date": date_disp, "lat": ll[0], "lon": ll[1],
                               "sun_alt_max_deg": ev.get("sun_alt_max_deg"),
                               "max_magnitude": ev.get("max_mag")})
    if ev is None:
        return CallToolResult(content=[TextContent(type="text",
            text="{} にこの観測地（緯度{:.2f}° 経度{:.2f}°）で日食はありません".format(
                date_disp, ll[0], ll[1]))],
            structuredContent={"error": "no eclipse on date", "place": place_ja,
                               "date": date_disp, "lat": ll[0], "lon": ll[1]})
    ev["date_str"] = date_str
    ev["tz_label"] = tz_label
    if max_magnitude:
        c = _pick_max_frame(ev["frames"])
        ev["frames"] = [c] if c is not None else ev["frames"]
    return _finalize(ev, place_ja, date_disp, ll)



# ---------- 描画 ----------
def _draw_sun_moon(dr, img, cx, cy, R, rs, rm, sep, pa, mag, kind):
    """太陽と月を1パネルに描く。R=太陽画素半径。"""
    from PIL import Image, ImageDraw, ImageFilter
    # 太陽の光背（文字は最前面レイヤーで後から描くので、光彩を大きく明るくしても隠れない）
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([cx - R * 1.3, cy - R * 1.3, cx + R * 1.3, cy + R * 1.3],
               fill=(255, 205, 90, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(14))
    img.paste(Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB"), (0, 0))
    dr = ImageDraw.Draw(img)
    # コロナ（皆既近傍）
    if mag >= 0.99:
        for rr in (1.3, 1.55, 1.85):
            dr.ellipse([cx - R * rr, cy - R * rr, cx + R * rr, cy + R * rr],
                       outline=(255, 240, 210, 255) if rr < 1.4 else (255, 232, 200, 200), width=2)
    # 太陽円盤
    dr.ellipse([cx - R, cy - R, cx + R, cy + R], fill=(255, 216, 84), outline=(246, 190, 55), width=4)
    # 粒状斑
    import random
    random.seed(int(cx))
    for _ in range(6):
        a = random.uniform(0, 2 * math.pi); rr = random.uniform(0, R * 0.55)
        px, py = cx + rr * math.cos(a), cy + rr * math.sin(a)
        dr.ellipse([px - 4, py - 4, px + 4, py + 4], fill=(248, 198, 92))
    # 月の位置
    px_per_deg = R / rs
    mr = R * (rm / rs)
    off = sep * px_per_deg
    mx = cx + off * math.sin(math.radians(pa))
    my = cy - off * math.cos(math.radians(pa))
    dr.ellipse([mx - mr, my - mr, mx + mr, my + mr], fill=(10, 10, 16))
    # 北マーク(小さく上)
    dr.polygon([(cx, cy - R - 40), (cx - 8, cy - R - 54), (cx + 8, cy - R - 54)], fill=(220, 225, 245))


def _render_panels(ev, place_ja, R=150):
    from PIL import Image, ImageDraw
    frames = ev["frames"]
    N = len(frames)
    PANEL = 430
    HDR = 150
    W = N * PANEL
    H = HDR + 520
    canvas = Image.new("RGB", (W, H), (7, 9, 22))
    dd = ImageDraw.Draw(canvas)
    # ---- 第1層: 背景の星（最初に撒き、太陽・月が後から覆う）----
    import random as _rnd
    _rnd.seed(1234)
    for _ in range(240):
        sx, sy = _rnd.randint(0, W - 1), _rnd.randint(130, H - 1)
        br = _rnd.randint(140, 235)
        dd.point((sx, sy), fill=(br, br, br + 10))
        if _rnd.random() < 0.25:
            dd.line([sx - 2, sy, sx + 2, sy], fill=(br, br, br + 10))
            dd.line([sx, sy - 2, sx, sy + 2], fill=(br, br, br + 10))
    # ---- 第2層: 各パネルのグラフィック（太陽・光背・月・北マーク）----
    Nn = len(frames)
    i_max = max(range(Nn), key=lambda k: frames[k]["mag"])   # 最大食分のパネル
    for i, fr in enumerate(frames):
        x0 = i * PANEL
        cy = HDR + 190
        # パネルごとにレイヤーへ描いてから切り貼りする。直接キャンバスに描くと
        # 月や光背が隣のパネルへはみ出し、隣の太陽を覆ってしまう（実測で欠けが出た）
        layer = Image.new("RGBA", (PANEL, H), (0, 0, 0, 0))
        _draw_sun_moon(ImageDraw.Draw(layer), layer, PANEL // 2, cy, R, fr["rs"], fr["rm"],
                       fr["sep"], fr["pa"], fr["mag"], ev["kind"])
        canvas.paste(layer, (x0, 0), layer)
        if i > 0:
            dd = ImageDraw.Draw(canvas)
            dd.line([x0, 128, x0, H], fill=(44, 54, 84), width=2)
    # ---- 第3層（最前面）: すべての文字・ラベルを最後に描く（グラフィックに隠れない）----
    dd = ImageDraw.Draw(canvas)
    # ヘッダー背景
    dd.rectangle([0, 0, W, 128], fill=(0, 0, 0, 235))
    # タイトル・説明
    dd.text((26, 16), "{}の進行  {}  {}".format(ev["kind"], ev["date_str"], place_ja),
            font=load_font(27, True), fill=(255, 255, 255, 255))
    dd.text((26, 68), "最大食分 {:.3f}（{}%）・時刻は現地時間 ・ ▲ は天の北方向".format(
        ev["max_mag"], int(ev["max_mag"] * 100)), font=load_font(19), fill=(205, 215, 240, 255))
    # 各パネルの下部キャプション帯（段階名 + 時刻・食分）を文字ごと最後に描く
    for i, fr in enumerate(frames):
        x0 = i * PANEL
        cx = x0 + PANEL // 2
        cy = HDR + 190
        if Nn == 1:
            stag = "最大食分"
        elif i == 0:
            stag = "始まり"
        elif i == i_max:
            stag = "最大食分"
        elif i == Nn - 1:
            stag = "終わり"
        else:
            stag = ""
        label = "{} {}".format(fr["jst"], ev.get("tz_label", ""))
        if fr["mag"] >= 0.005:
            label += "  食分 {:.2f}".format(fr["mag"])
        head_txt = "{}枚目".format(i + 1)
        if stag:
            head_txt += "・" + stag
        by0 = cy + R + 30
        dd.rectangle([x0 + 12, by0, x0 + PANEL - 12, by0 + 78], fill=(0, 0, 0, 210))
        dd.text((x0 + 20, by0 + 8), head_txt, font=load_font(18, True), fill=(170, 195, 235))
        dd.text((x0 + 20, by0 + 38), label, font=load_font(20, True), fill=(255, 255, 255, 255))
    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


# ---------- 描画の自己検証（figure/1 の verify 用）----------
_SUN_R_PX = 150          # _render_panels の既定 R（太陽の画素半径）
_PANEL_W = 430           # 1パネルの幅
_HDR_H = 150             # ヘッダー帯の高さ


def _eclipse_verify(png, ev, R=_SUN_R_PX):
    """各パネルの画素から食分を再計算し、そのパネルの報告値と突き合わせる。

    PA（位置角）軸に沿って太陽の明部の長さ L を実測すると
    L = R + d - Rm（d=中心間距離, Rm=月の画素半径）なので、描画側の定義
    食分 = (Rs + Rm - d) / (2Rs) は 1 - L / (2R) として厳密に逆算できる。
    月が描かれていなければ L=2R（食分0）、パネル欠けは明部ラン0本で落ちる。
    """
    img = as_image(png).convert("RGB")
    W, H = img.size
    frames = ev["frames"]
    n = len(frames)
    if not n:
        return {"ok": False, "panels": 0}

    def bright(x, y):
        if not (0 <= x < W and 0 <= y < H):
            return False
        r, g, b = img.getpixel((int(x), int(y)))
        return r > 200 and g > 160 and b < 150

    def axis_runs(idx, pa_deg):
        """idx 番目のパネルの太陽中心を通る PA 軸上の明部ラン（px）を返す。"""
        cx = idx * _PANEL_W + _PANEL_W // 2
        cy = _HDR_H + 190
        th = math.radians(pa_deg)
        dx, dy = math.sin(th), -math.cos(th)
        # 走査は太陽円盤の範囲（±R）に限る。円盤の外側には「光背」が
        # (255,205,90) で明るく描かれるため、外まで走査すると弦を長く測ってしまう。
        runs, start, t = [], None, -R
        while t <= R:
            if bright(cx + dx * t, cy + dy * t):
                if start is None:
                    start = t
            else:
                if start is not None:
                    runs.append(t - start)      # 画素数ではなく距離(px)で数える
                    start = None
            t += 0.5
        if start is not None:
            runs.append(R - start)
        return runs

    per = []
    for i, f in enumerate(frames):
        runs = axis_runs(i, f["pa"])
        L = max(runs) if runs else 0
        mag_px = max(0.0, min(1.0, 1.0 - L / (2.0 * R)))
        per.append({"panel": i, "runs": len(runs), "axis_bright_px": L,
                    "magnitude_from_pixels": round(mag_px, 3),
                    "magnitude_reported": round(float(f["mag"]), 3),
                    "error": round(abs(mag_px - float(f["mag"])), 4)})
    worst = max(p["error"] for p in per)
    data_err = abs(max(float(f["mag"]) for f in frames) - float(ev["max_mag"]))
    out = {"ok": False, "panel_count": n, "sun_radius_px": R,
           "worst_magnitude_error": worst,
           "max_magnitude_reported": round(float(ev["max_mag"]), 3),
           "frames_max_vs_reported_error": round(data_err, 4),
           "panel_max_index": max(range(n), key=lambda i: float(frames[i]["mag"])),
           "panels": per}
    out["ok"] = bool(all(p["runs"] == 1 for p in per) and worst <= 0.02 and data_err <= 0.02)
    return out


def _alt_note(ev):
    """太陽高度と継続時間の注記を数値から生成する（手書きすると図と食い違う）。"""
    frames = ev.get("frames") or []
    if not frames:
        return "パネルは可視区間のみ（この日食はこの観測地で見えません）"
    imax = max(range(len(frames)), key=lambda k: frames[k]["mag"])
    span = max(0.0, (ev.get("end_jd", 0.0) - ev.get("start_jd", 0.0)) * 1440.0)
    return ("太陽高度は 始まり {:.1f}° → 最大 {:.1f}° → 終わり {:.1f}°（{}枚目が最大食分）。"
            "可視区間 {:.0f} 分。地平線下の時間帯は描かず、見えない日食は返さない".format(
                frames[0].get("alt", 0.0), frames[imax].get("alt", 0.0),
                frames[-1].get("alt", 0.0), imax + 1, span))

def _finalize(ev, place_ja, date_disp, ll):
    import base64
    try:
        png = _render_panels(ev, place_ja)
    except Exception as e:
        return CallToolResult(content=[TextContent(type="text",
            text="画像生成に失敗しました: {}".format(str(e)[:150]))],
            structuredContent={"error": str(e)[:200]})
    img = ImageContent(type="image", data=base64.b64encode(png).decode("ascii"),
                       mimeType="image/png", altText="{} {}".format(ev["kind"], place_ja))
    fig = figure_payload(
        kind="eclipse_panels",
        title="{}（{}）の時系列パネル".format(ev["kind"], place_ja),
        view=view_spec("local_sky", "sun_disk_panels",
                       "観測地から見た太陽面を同一倍率で時系列に並べた図（食の始まり〜最大〜終わり）",
                       why="日食は観測地ごとに見え方が違う現象なので、空に見える太陽と月の"
                           "重なりとして描く"),
        scale=scale_spec("linear", to_scale=True, unit="deg",
                         exaggerated=["太陽・月は見かけの視角で描画（パネル間の距離スケールはない）"]),
        notes=figure_notes(extra=[
            "各パネルは同じ観測地・同じ倍率の太陽面。パネル下の時刻はその場所のタイムゾーン（DST込み）",
            "▲は天の北。月は位置角(PA)を反映した方向から太陽に重なる",
            "種別（皆既/金環/部分）は最大食分から判定（0.995以上で月視半径と太陽視半径を比較）",
            "食の見え方は観測地依存（この図は {} の値）。他の地点では食分・時刻が変わる".format(place_ja),
            "太陽・月以外（地球の影・軌道の形）は描いていない",
            _alt_note(ev),
        ]),
        caption="{} の {} における {}。最大食分 {:.3f}（{}%）、太陽高度 {:.0f}°（最大時）。".format(
            date_disp, place_ja, ev["kind"], ev["max_mag"], int(ev["max_mag"] * 100),
            ev.get("sun_alt_deg") or 0.0),
        verify=_eclipse_verify(png, ev),
    )
    # インライン画像を描けないハーネス向け: 保存してリンクを先頭に出す
    out_path = save_output(png, "solar_eclipse_series", "png")
    lines = [
        media_link_line("{} の時系列パネル".format(ev["kind"]),
                        path=out_path, kind="figure"),
        "🌞 **{}（{} ・ {}）**".format(ev["kind"], place_ja, date_disp),
        "最大食分: {:.3f}（{}%）".format(ev["max_mag"], int(ev["max_mag"] * 100)),
        "",
        figure_text_block(fig),
        "画像は上に表示（base64 PNG）。出典: JPL DE421 + Skyfield",
    ]
    return CallToolResult(content=[TextContent(type="text", text="\n".join(lines)), img],
                          structuredContent={"kind": ev["kind"], "max_magnitude": ev["max_mag"],
                                             "date": date_disp, "place": place_ja,
                                             "lat": ll[0], "lon": ll[1],
                                             "figure": fig, "image_path": out_path,
                                             "source": "JPL DE421+Skyfield"})




def _next_eclipse_date(eph, ts, site, start_date, days=800, jst_offset=9.0):
    """start_date から days 日先で日食が起こる最初の (date, event) を返す。無ければ (None,None)。

    日食は新月(朔)にしか起きない。Skyfield almanac で新月時刻を列挙し、各新月の前後6時間を
    10分刻みで高速判定して「太陽と月が重なる新月」を先に絞り、絞れた新月だけを精密
    _scan_day で処理する。新月全数の約1/3に満たない高速判定(0.5s/回)で済み、1年分でも速い。
    """
    from skyfield import almanac
    import datetime as _dt
    sun = eph["sun"]; moon = eph["moon"]
    rs0 = math.degrees(math.asin(_R_SUN / (149597870.0 - 384400)))   # ~0.266
    rm0 = math.degrees(math.asin(_R_MOON / 384400.0))                 # ~0.259
    touch = rs0 + rm0
    start = ts.utc(start_date.year, start_date.month, start_date.day, 0)
    end = ts.utc(start_date.year, start_date.month, start_date.day + days, 0)
    phase_fn = almanac.moon_phases(eph)
    try:
        times, phases = almanac.find_discrete(start, end, phase_fn)
    except Exception:
        return None, None
    for tt, p in zip(times, phases):
        is_new = (abs(p) < 1e-3) or (abs(p - 1.0) < 1e-3)
        if not is_new:
            continue
        jd = tt.tt
        # 高速判定: 前後6時間 15分刻み（最小離角の時刻 best_tt も記録する）。
        # 15分刻みのサンプリング誤差は最大 7.5分 ≒ 離角 0.07°（月の相対運動 ~0.55°/h）
        # なので、食の可能性の判定は touch に余裕（_SCREEN_MARGIN_DEG）を足して行う。
        import numpy as np
        jds_nm = jd + np.arange(-24, 25) * (15 / 1440.0)
        _rs_nm, _rm_nm, sep_nm, _pa_nm = _geom_many(site, ts.tt_jd(jds_nm), sun, moon)
        k_best = int(np.argmin(sep_nm))
        best, best_tt = float(sep_nm[k_best]), ts.tt_jd(float(jds_nm[k_best]))
        if best < touch + _SCREEN_MARGIN_DEG:
            # 食の恐れ → 精密スキャン。新月時刻ではなく「最小離角（≒最大食）の現地日付」を
            # 起点にすることで、食の無い日を無駄に精密計算しない（実測: 1400日探索で
            # 3日→1日になり、既定呼び出しが短縮される）。日付境界の保険で ±1 日残す。
            ud = (best_tt.utc_datetime() if best_tt is not None else tt.utc_datetime())
            ud = ud + _dt.timedelta(hours=float(jst_offset or 9.0))
            for off in (0, -1, 1):
                dd = ud + _dt.timedelta(days=off)
                ev = _scan_day(eph, ts, site, sun, moon,
                               dd.year, dd.month, dd.day, jst_offset)
                if ev and not ev.get("visible", True):
                    ev = None      # 地平線下で見えない食は「次の日食」に数えない
                if ev:
                    return (dd.year, dd.month, dd.day), ev
    return None, None

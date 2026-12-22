"""地上から見上げた星空のパノラマ（正距円筒・方位-高度）。

従来の `sky_map_with_satellites` は天頂中心の円形図（魚眼）で、恒星は16個の
固定リストだった。このモジュールはそれを「地上から見上げた空」に置き換える:

- 投影: 地平線が下・方位が横軸の正距円筒パノラマ（`span` で 30〜360° を切り出す）
- 恒星: Hipparcos 実星表（Vmag<8.5, 約6.1万星）を Skyfield で alt/az に。
        等級・色（B-V→色温度）・大気減光（Kasten-Young）を反映
- 時間帯: 太陽高度で空の色・限界等級・天の川の見え方が変わる（昼/朝焼け/夕方/薄明/夜）
- 天の川: 各画素の銀経・銀緯から面輝度を近似（暗黒帯・大裂溝・塊状構造つき）。
          昼・薄明は銀河面を破線で示す
- 月: 位相（照度）と距離を反映し、明るい側が太陽の方向を向く
- 見えていない天体: 惑星・主要恒星・銀河は○の輪郭で「位置」を示す（昼でも分かる）
- 下部: 手続き生成の街並み（建物が低空の天体を隠す）＋方位目盛り（左右端に方位）
- 人工衛星: CelesTrak の TLE を SGP4 で伝播（低軌道は前後の軌道予測を破線で描く）

暦は既存ツールと同じ JPL de421 + Skyfield。星表は初回だけ VizieR から取得して
キャッシュし、取得できない環境では既存の明るい星リストで代用する（描画は続く）。
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import math
import os
import random
import re

import numpy as np
from mcp.types import CallToolResult, ImageContent, TextContent

import base64

from .cache import TTL_DAILY, disk_get, local_appdata, ttl_cache
from .ephemeris import EphemerisUnavailable, error_result as _ephemeris_error_result
from .img_common import (figure_notes, figure_payload, figure_text_block, load_font,
                         media_link_line, pixel_near, primary_spec, save_output,
                         scale_spec, symbol_rgb, view_spec)
from .input_utils import as_float, error_brief

_LOCAL = local_appdata()
CACHE_DIR = os.path.join(_LOCAL, "Temp", "space_finder_mcp")
CATALOG_CSV = os.path.join(CACHE_DIR, "stars_hip85.csv")
# 天体暦の置き場は `ephemeris.DATA_DIR`（複数モジュールで共有）が持つ。
CATALOG_URL = ("https://vizier.cds.unistra.fr/viz-bin/asu-tsv?-source=I/239/hip_main"
               "&-out=HIP,_RA,_DE,Vmag,B-V&-out.max=unlimited&Vmag=%3C8.5")
CATALOG_LABEL = "Hipparcos 実星表（Vmag<8.5）"

# ---------- 見た目の指定（描画と説明が食い違わないよう1か所にまとめる） ----------
CITY_NIGHT = {"body": (7, 8, 13), "far": (22, 19, 23), "top": (26, 28, 38)}
CITY_DAY = {"body": (54, 58, 66), "far": (86, 92, 102), "top": (108, 114, 124)}
POLLUTION = np.array([62, 42, 26], np.float32) / 255.0   # 街あかり（暖色）
AIRGLOW = np.array([10, 20, 18], np.float32) / 255.0     # 大気光（淡い緑）
AZ_CITY = 170.0                                          # 街あかりが最も強い方位（南＝都心方向）
WINDOW = (255, 214, 138)                                 # 窓あかり
LAMP = (255, 196, 120)                                   # 街灯
SIGN = ((220, 70, 70), (90, 170, 255), (110, 220, 150), (255, 190, 90))
RULER_BG = (10, 11, 17)
RULER_FG = (200, 209, 232)
RULER_DIM = (110, 120, 146)
HDR_BG = (6, 7, 12)
HDR_FG = (234, 240, 252)
HDR_DIM = (152, 164, 192)
SAT_RGB = (255, 60, 50)           # 人工衛星のマーカー（検証で色を探すので固定）
SAT_LABEL = (255, 176, 166)
SAT_TRAIL = (255, 138, 128)

GAIN = 0.105           # 星の明るさの基準（mag 6.5 の星が淡い点になる程度）
BG_DIM = 0.55          # 背景の星の減光（淡い星ほど落として、注目天体を目立たせる）
BLDG_H = 0.50          # 建物の高さの倍率（1.0=従来、0.5=半分）
FOCUS_BOOST = 1.30     # 注目天体（惑星・主要恒星・銀河）のマーカーの強調
EXT_K = 0.22           # 大気減光係数 (mag/airmass, Vバンド)
SAT_MAG = 1.10         # これより明るい星は芯を大きく＋スパイクを描く
BLOOM = (2, 2, 0.55)   # 光背: ぼかし半径2px×2回、元画像へ 0.55 倍で加算
TRAIL_MINUTES = 60     # 低軌道衛星の軌道予測（前後この分数・1分刻み）
TRAIL_STEP_MIN = 1
HORIZON_MIN_ALT = 0.6  # 「地平線より上」とみなす高度。恒星・惑星・銀河・衛星で同じ値を使う
HEADER_H = 116         # 広い図のヘッダ高さ（左に題名・右に恒星の出典を2段）

# 光害の程度。限界等級・天の川の見え方・空の明るさをまとめて切り替える。
LP_MODES = {
    "city":   dict(lim_z=4.6, lim_h=3.2, mw=0.012, poll=2.00, name="都心（光害 強）"),
    "suburb": dict(lim_z=7.2, lim_h=4.8, mw=0.065, poll=0.95, name="郊外（光害 中）"),
    "dark":   dict(lim_z=8.6, lim_h=5.4, mw=0.105, poll=0.45, name="山間・離島（光害 弱）"),
}
def _set_lp(mode):
    """光害モードを解決して返す。グローバル状態を持たない（並行呼び出しで混ざらない）。"""
    key = str(mode).strip().lower() if mode is not None else ""
    return dict(LP_MODES.get(key, LP_MODES["suburb"]))


def _lp_is_known(mode):
    """指定された光害モードが対応表にあるか（未対応を黙って既定に落とさないための判定）。"""
    return mode is None or str(mode).strip().lower() in LP_MODES


# 太陽高度ごとの空の色（昼→夕焼け→薄明→夜）。太陽高度で線形補間する。
# (太陽高度, 天頂色, 反対側の地平線色, 太陽側の焼け色, 焼けの強さ, 天頂限界等級, 地平線限界等級, 天の川)
SKY_STATES = [
    (-30.0, (3, 4, 11), (7, 7, 13), (22, 16, 20), 0.10, 8.6, 5.4, 1.00),
    (-18.0, (4, 6, 22), (10, 10, 19), (35, 25, 30), 0.16, 6.5, 4.6, 0.85),
    (-15.0, (6, 9, 30), (15, 15, 28), (55, 35, 40), 0.24, 5.5, 4.0, 0.60),
    (-12.0, (13, 18, 50), (30, 30, 52), (100, 56, 54), 0.40, 4.5, 3.0, 0.35),
    (-8.0, (26, 34, 80), (68, 64, 88), (185, 92, 66), 0.66, 2.5, 1.5, 0.10),
    (-4.0, (38, 52, 112), (118, 104, 122), (245, 120, 72), 1.00, 0.5, 0.0, 0.00),
    (0.0, (52, 72, 138), (188, 160, 152), (255, 150, 80), 1.25, -1.5, -1.5, 0.00),
    (3.0, (72, 100, 170), (205, 190, 178), (255, 190, 130), 0.80, -4.6, -4.6, 0.00),
    (10.0, (95, 140, 215), (195, 210, 228), (255, 225, 195), 0.35, -4.6, -4.6, 0.00),
    (40.0, (105, 150, 220), (190, 210, 230), (255, 240, 220), 0.15, -4.6, -4.6, 0.00),
]

# 依頼表示の対象にする代表的な銀河・星団・星雲（J2000 の位置と代表等級）
_DSO = [
    ("M31 アンドロメダ銀河", 0.7122, 41.269, 3.4, "galaxy"),
    ("M33 さんかく座銀河", 1.5642, 30.660, 5.7, "galaxy"),
    ("M42 オリオン大星雲", 5.5881, -5.391, 4.0, "nebula"),
    ("M45 プレアデス星団", 3.7900, 24.117, 1.6, "cluster"),
    ("M8 干潟星雲", 18.0633, -24.383, 6.0, "nebula"),
    ("M13 ヘルクレス座球状星団", 16.6947, 36.460, 5.8, "cluster"),
    ("M27 あれい星雲", 19.9933, 22.721, 7.4, "nebula"),
]
_DSO_COLOR = {"galaxy": (206, 186, 255), "nebula": (186, 255, 226), "cluster": (255, 226, 186)}
# 見えるかどうかの判定に使う代表的な実効等級（実際の等級は時々で変わる近似値）
PLANET_MAG = {"太陽": -26.7, "月": -12.7, "水星": -0.5, "金星": -4.4, "火星": 0.5,
              "木星": -2.5, "土星": 0.7, "天王星": 5.7, "海王星": 7.8}
_PLANET_COLOR = {"太陽": (1.00, 0.97, 0.88), "月": (0.95, 0.95, 0.96), "水星": (0.80, 0.78, 0.74),
                 "金星": (1.00, 0.94, 0.78), "火星": (1.00, 0.62, 0.45), "木星": (1.00, 0.93, 0.80),
                 "土星": (0.96, 0.90, 0.70), "天王星": (0.70, 0.90, 0.95),
                 "海王星": (0.55, 0.70, 0.98)}
_PLANET_ORDER = ("太陽", "月", "水星", "金星", "火星", "木星", "土星", "天王星", "海王星")
_CARD = {0: "北", 45: "北東", 90: "東", 135: "南東", 180: "南", 225: "南西", 270: "西", 315: "北西"}


# ---------- データ（星表・暦） ----------
def _load_ephemeris():
    """(timescale, ephemeris) を返す（`ephemeris` の共有ローダ。1 度だけ開く）。"""
    from .ephemeris import load as _load_shared
    return _load_shared()


def _read_catalog_csv(path):
    ra, dec, mag, bv = [], [], [], []
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                ra.append(float(row["ra_deg"])); dec.append(float(row["dec_deg"]))
                mag.append(float(row["vmag"])); bv.append(float(row["bv"]))
            except (KeyError, ValueError):
                continue
    return dict(ra_deg=np.array(ra, np.float64), dec_deg=np.array(dec, np.float64),
                vmag=np.array(mag, np.float32), bv=np.array(bv, np.float32))


def _parse_vizier_tsv(text):
    """VizieR の asu-tsv（HIP, _RAJ2000, _DEJ2000, Vmag, B-V）を CSV に直す。"""
    out = ["hip,ra_deg,dec_deg,vmag,bv"]
    started = False
    for line in str(text).splitlines():
        if line.startswith("------"):
            started = True
            continue
        if not started:
            continue
        p = line.split("\t")
        if len(p) < 5:
            continue
        try:
            int(p[0]); float(p[1]); float(p[2]); float(p[3]); float(p[4])
        except ValueError:
            continue
        out.append(",".join(x.strip() for x in p[:5]))
    return "\n".join(out) + "\n"


@ttl_cache(TTL_DAILY, maxsize=2, skip_if=lambda c: bool((c or {}).get("fallback")))
def _star_catalog():
    """Hipparcos 実星表（Vmag<8.5）を返す。

    初回だけ VizieR から取得して CSV にキャッシュする（de421.bsp と同じ扱い）。
    取得できない環境では既存の明るい星リストで代用し、描画自体は続ける。
    戻り値の "source" は実際に使った出典（偽らない）。
    """
    if os.path.exists(CATALOG_CSV) and os.path.getsize(CATALOG_CSV) > 100000:
        try:
            cat = _read_catalog_csv(CATALOG_CSV)
            if len(cat["vmag"]) > 100:
                cat["source"] = CATALOG_LABEL
                cat["fallback"] = False
                return cat
        except Exception:
            pass
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        raw = disk_get(CATALOG_URL, subdir="stars", ttl=TTL_DAILY, timeout=90,
                       max_bytes=20_000_000)
        if raw:
            csv_text = _parse_vizier_tsv(raw.decode("utf-8", "replace"))
            tmp = CATALOG_CSV + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write(csv_text)
            os.replace(tmp, CATALOG_CSV)
            cat = _read_catalog_csv(CATALOG_CSV)
            if len(cat["vmag"]) > 100:
                cat["source"] = CATALOG_LABEL
                cat["fallback"] = False
                return cat
    except Exception:
        pass
    from .sky_overlay import _BRIGHT_STARS                    # 星表が取れないときの代用
    ra = np.array([r for _n, r, _d in _BRIGHT_STARS], np.float64)
    dec = np.array([d for _n, _r, d in _BRIGHT_STARS], np.float64)
    return dict(ra_deg=ra * 15.0, dec_deg=dec, vmag=np.full(len(ra), 1.0, np.float32),
                bv=np.full(len(ra), 0.6, np.float32),
                source="名のある明るい恒星のみ（星表を取得できませんでした）", fallback=True)


# ---------- 天文計算 ----------
def airmass(alt_deg):
    """Kasten & Young (1989) の大気質量。"""
    alt = np.clip(np.asarray(alt_deg, np.float64), 0.0, 90.0)
    return 1.0 / (np.sin(np.radians(alt)) + 0.50572 * (alt + 6.07995) ** -1.6364)


def bv_to_rgb(bv):
    """B-V 色指数 → 星の色（Ballesteros の Teff 近似 → 黒体色）。彩度は落とす。"""
    bv = np.clip(np.asarray(bv, np.float32), -0.40, 2.00)
    t = 4600.0 * (1.0 / (0.92 * bv + 1.70) + 1.0 / (0.92 * bv + 0.62))   # K
    tt = np.clip(t, 1000.0, 40000.0) / 100.0
    r = np.where(tt <= 66, 255.0, 329.698727446 * np.maximum(tt - 60.0, 1e-3) ** -0.1332047592)
    g = np.where(tt <= 66,
                 99.4708025861 * np.log(np.maximum(tt, 1e-3)) - 161.1195681661,
                 288.1221695283 * np.maximum(tt - 60.0, 1e-3) ** -0.0755148492)
    b = np.where(tt >= 66, 255.0,
                 np.where(tt <= 19, 0.0,
                          138.5177312231 * np.log(np.maximum(tt - 10.0, 1e-3)) - 305.0447927307))
    rgb = np.clip(np.stack([r, g, b], -1) / 255.0, 0.0, 1.0)
    rgb /= np.maximum(rgb.max(-1, keepdims=True), 1e-6)          # 明るさを正規化
    rgb = rgb * 0.85 + 0.15                                      # 白へ寄せる（実視の星はほぼ白）
    return (rgb / np.maximum(rgb.max(-1, keepdims=True), 1e-6)).astype(np.float32)


def box_blur(a, r):
    """分離ボックスぼかし（cumsum のみ。scipy 非依存）。

    0 でない領域の外接矩形＋半径ぶんだけをぼかして貼り戻す。外接矩形の外は
    全チャンネル 0 なので、全画面をぼかした結果と厳密に同じになる（地面側の
    0 領域を計算しない。実測: 光背の 2 回でウォーム時間の約 12%）。
    """
    if a.ndim < 2:
        return a.astype(np.float32, copy=True)
    rows = np.flatnonzero(np.any(a != 0, axis=tuple(range(1, a.ndim))))
    if rows.size == 0:
        return a.astype(np.float32, copy=True)
    y0 = max(0, int(rows[0]) - r)
    y1 = min(a.shape[0], int(rows[-1]) + r + 1)
    out = a[y0:y1].astype(np.float32, copy=True)
    k = 2 * r + 1
    for ax in (0, 1):
        n = out.shape[ax]
        pad = [(0, 0)] * out.ndim
        pad[ax] = (r, r)
        c = np.cumsum(np.pad(out, pad, mode="edge"), axis=ax)
        c = np.concatenate([np.zeros_like(np.take(c, [0], axis=ax)), c], axis=ax)
        out = (np.take(c, np.arange(k, k + n), axis=ax) - np.take(c, np.arange(n), axis=ax)) / k
    res = a.astype(np.float32, copy=True)
    res[y0:y1] = out
    return res


# 天体暦（JPL DE421）の収録期間（UTC）。範囲外は Skyfield が EphemerisRangeError を
# 投げるので、公開ツールの入口で先に弾いて「エラー結果」にする（例外を外へ漏らさない契約）。
EPH_MIN_UTC = _dt.datetime(1899, 7, 29)
EPH_MAX_UTC = _dt.datetime(2053, 10, 9)


def ephemeris_range_error(when_parts):
    """UTC の (y, mo, d, h, mi, s) が天体暦（de421）の収録期間外なら理由文を返す。

    範囲内・判定不能なら None。`skyfield` は期間外で `EphemerisRangeError` を投げるが、
    それは**ツール外へ漏れてはいけない**（CallToolResult を返す契約）。入口で先に弾く。
    収録期間は de421 の実データに合わせる（実測: 1899-07-29 〜 2053-10-09）。
    """
    try:
        parts = [int(v) for v in (when_parts or [])[:6]]
        parts = (parts + [0] * (6 - len(parts)))[:6]
        dt_ = _dt.datetime(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5])
    except (TypeError, ValueError):
        return None
    if EPH_MIN_UTC <= dt_ <= EPH_MAX_UTC:
        return None
    return ("天体暦（JPL DE421）は {} 〜 {} の期間だけを収録しています。"
            "when をこの範囲内の日時で指定してください（範囲外は計算できません）"
            .format(EPH_MIN_UTC.strftime("%Y-%m-%d"), EPH_MAX_UTC.strftime("%Y-%m-%d")))


def _parse_when(when):
    """when（ISO8601）→ UTC の (y, mo, d, h, mi, s)。不正なら "bad"、省略なら現在時刻。

    タイムゾーンは `Z` / `+hh:mm` / `-hh:mm` を解釈して UTC に直す。数値オフセットを
    黙って UTC として読むと 9 時間ずれた図が無警告で出る（実測の不具合）。
    オフセット省略時は UTC とみなす。空白のみも "bad" にする（None を返すと
    `ts.utc(*None)` で TypeError がツール外へ漏れる）。
    """
    txt = "" if when is None else str(when).strip()
    if not txt:
        now = _dt.datetime.now(_dt.timezone.utc)
        return (now.year, now.month, now.day, now.hour, now.minute, now.second)
    m = re.match(r"([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?"
                 r"(?:\.[0-9]+)?\s*(Z|z|[+-][0-9]{2}:?[0-9]{2})?\s*$", txt)
    if not m:
        return "bad"
    try:
        g = [int(x) if x else 0 for x in m.groups()[:6]]
        base = _dt.datetime(g[0], g[1], g[2], g[3], g[4], g[5], tzinfo=_dt.timezone.utc)
    except ValueError:
        return "bad"                                   # 2026-02-30 のような日付は暦で弾く
    off = m.group(7)
    if off and off not in ("Z", "z"):
        body = off[1:].replace(":", "")
        shift = _dt.timedelta(hours=int(body[:2]), minutes=int(body[2:4]))
        try:
            base = base - shift if off[0] == "+" else base + shift
        except OverflowError:
            # 年 1 / 9999 の端をまたぐオフセットは datetime の範囲を越える。
            # 例外にせず、暦範囲外として弾ける端の値へ寄せる（実測 2026-12-22）。
            base = (_dt.datetime(1, 1, 1, tzinfo=_dt.timezone.utc) if off[0] == "+"
                    else _dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=_dt.timezone.utc))
    return (base.year, base.month, base.day, base.hour, base.minute, base.second)


def _sky_state(sun_alt):
    """太陽高度 → 空の色・限界等級・天の川の見え方（表を線形補間）。"""
    alts = np.array([s[0] for s in SKY_STATES], np.float64)

    def col(idx):                       # 色はチャンネルごとに補間する
        return [int(round(float(np.interp(sun_alt, alts, [s[idx][c] for s in SKY_STATES]))))
                for c in range(3)]

    def sc(i):
        return float(np.interp(sun_alt, alts, [s[i] for s in SKY_STATES]))

    return dict(zenith=col(1), horizon=col(2), glow=col(3), glow_strength=sc(4),
                lim_z=sc(5), lim_h=sc(6), mw=sc(7))


def phase_name(sun_alt, rising):
    """表示用の時間帯名。"""
    if sun_alt > 3.0:
        return "昼"
    if sun_alt > -0.5:
        return "朝焼け" if rising else "夕方"
    if sun_alt > -6.0:
        return "薄明（市民）" + ("・明け" if rising else "・暮れ")
    if sun_alt > -12.0:
        return "薄明（航海）" + ("・明け" if rising else "・暮れ")
    if sun_alt > -18.0:
        return "薄明（天文）" + ("・明け" if rising else "・暮れ")
    return "夜"


def _sun_state(eph, ts, t, lat, lon):
    """太陽の高度・方位と、昇っているか沈んでいるか（15分後と比べる）。"""
    from skyfield.api import wgs84
    where = eph["earth"] + wgs84.latlon(lat, lon)
    alt0, az0, _ = where.at(t).observe(eph["sun"]).apparent().altaz()
    alt1, _, _ = where.at(ts.tt_jd(t.tt + 15.0 / 1440.0)).observe(eph["sun"]).apparent().altaz()
    return dict(alt=float(alt0.degrees), az=float(az0.degrees),
                rising=bool(alt1.degrees > alt0.degrees))


def _sky_background(sky_h, W, span, az0, sun_alt, sun_az, lp):
    """太陽高度で変わる空の地色。焼けは太陽の方位に出る。夜は街あかり（光害）を重ねる。"""
    st = _sky_state(sun_alt)
    rows = np.arange(sky_h, dtype=np.float32)
    alt = 90.0 * (1.0 - rows / float(sky_h))
    t = (alt / 90.0)[:, None, None]
    zen = np.array(st["zenith"], np.float32) / 255.0
    hor = np.array(st["horizon"], np.float32) / 255.0
    glo = np.array(st["glow"], np.float32) / 255.0
    sky = zen[None, None, :] + (hor - zen)[None, None, :] * (1.0 - t) ** 2.0
    az_cols = az0 + (np.arange(W, dtype=np.float32) + 0.5) / W * span
    daz_sun = np.abs(((az_cols - sun_az + 180.0) % 360.0) - 180.0)
    sunside = np.exp(-(daz_sun / 75.0) ** 2)[None, :, None] * np.exp(-alt / 17.0)[:, None, None]
    sky = sky + glo[None, None, :] * st["glow_strength"] * sunside
    night = float(np.clip(-(sun_alt + 6.0) / 6.0, 0.0, 1.0))     # 太陽が低いほど街あかりが効く
    if night > 0.0:
        daz_city = np.abs(((az_cols - AZ_CITY + 180.0) % 360.0) - 180.0)
        sky = sky + POLLUTION[None, None, :] * night * lp["poll"] * (
            0.34 * np.exp(-alt / 11.0)[:, None, None]
            + 0.78 * np.exp(-(daz_city / 78.0) ** 2)[None, :, None] * np.exp(-alt / 9.0)[:, None, None])
        sky = sky + AIRGLOW[None, None, :] * night * np.exp(-alt / 26.0)[:, None, None]
    return np.clip(sky, 0.0, 1.0), st


def galactic_lb(sky_h, W, span, az0, lat, lon, lst_hours):
    """各画素（高度・方位）→ 銀経 l・銀緯 b（J2000）。

    高度は行だけで・方位は列だけで決まるので、sin/cos は 1 次元で計算して放送する
    （2 次元配列への三角関数呼び出しを減らす。式と演算順は同じなので結果は同一）。
    """
    rows = np.arange(sky_h, dtype=np.float64)
    alt = np.repeat((90.0 * (1.0 - rows / sky_h))[:, None], W, 1)
    a = np.radians(az0 + (np.arange(W) + 0.5) / W * span)
    d = np.radians(alt[:, 0])                 # 行ごとの高度（alt は行一定）
    phi = math.radians(lat)
    sin_d, cos_d = np.sin(d), np.cos(d)
    sin_a, cos_a = np.sin(a), np.cos(a)
    sin_dec = sin_d[:, None] * math.sin(phi) + cos_d[:, None] * math.cos(phi) * cos_a[None, :]
    dec = np.arcsin(np.clip(sin_dec, -1.0, 1.0))
    ha = np.arctan2(-sin_a[None, :] * cos_d[:, None],
                    sin_d[:, None] * math.cos(phi) - cos_d[:, None] * math.sin(phi) * cos_a[None, :])
    ra = np.radians(((lst_hours - np.degrees(ha) / 15.0) % 24.0) * 15.0)
    aG, dG = math.radians(192.85948), math.radians(27.12825)
    y = np.cos(dec) * np.sin(ra - aG)
    x = np.sin(dec) * math.cos(dG) - np.cos(dec) * math.sin(dG) * np.cos(ra - aG)
    b = np.degrees(np.arcsin(np.clip(np.sin(dec) * math.sin(dG)
                                     + np.cos(dec) * math.cos(dG) * np.cos(ra - aG), -1.0, 1.0)))
    l = (122.93192 - np.degrees(np.arctan2(y, x))) % 360.0
    return l, b, alt


def milky_way_layer(l, b, alt):
    """銀経・銀緯から天の川の面輝度を近似（銀河中心側で明るく細い＋暗黒帯＋斑状構造）。"""
    dl = ((l + 180.0) % 360.0) - 180.0                           # -180..180（0=銀河中心）
    bw = 6.0 + 5.5 * (1.0 - np.exp(-(dl / 70.0) ** 2))           # 幅（中心側は細い）
    amp = 0.50 + 1.25 * np.exp(-(dl / 52.0) ** 2) + 0.60 * np.exp(-((l - 78.0) / 26.0) ** 2)
    band = amp * np.exp(-(b / bw) ** 2)
    lane = 1.0 - 0.55 * np.exp(-(b / 1.5) ** 2) * (0.5 + 0.5 * np.sin(np.radians(l * 3.7) + 1.1))
    rift = 1.0 - 0.45 * np.exp(-(b / 3.0) ** 2) * np.exp(-((l - 45.0) / 28.0) ** 2)   # 大裂溝
    tex = 0.66 + 0.38 * (0.5 + 0.5 * np.sin(np.radians(l * 5.1 + 30.0))
                         * np.sin(np.radians(b * 7.3 + 12.0)))
    d_car = ((l - 305.0 + 180.0) % 360.0) - 180.0
    clump = (1.0 + 0.85 * np.exp(-(dl / 9.0) ** 2 - (b / 5.0) ** 2)          # いて座の星雲
             + 0.70 * np.exp(-((l - 80.0) / 12.0) ** 2 - (b / 6.0) ** 2)     # はくちょう座
             + 0.55 * np.exp(-(d_car / 16.0) ** 2 - (b / 7.0) ** 2))         # りゅうこつ座
    mw = band * lane * rift * tex * clump
    ext = 10.0 ** (-0.4 * EXT_K * (airmass(alt) - 1.0))          # 大気減光（1 回だけ計算）
    mw = mw * ext
    mw = mw * np.clip(alt / 12.0, 0.0, 1.0)                      # 低空は光害で見えない
    warm = 0.30 + 0.70 * np.exp(-(dl / 60.0) ** 2)               # 銀河中心側は赤っぽい
    col = np.stack([np.full_like(mw, 1.00), 1.00 - 0.05 * warm, 1.00 - 0.14 * warm], -1)
    # 未分解の星の粒（帯のざらつき。星の密集そのものは星表の淡い層が担う）
    g = np.random.default_rng(20261010)
    prob = np.clip(band / max(1e-9, float(band.max())) * 0.30, 0.0, 0.45)
    grain = (g.random(mw.shape) < prob) * g.uniform(0.35, 1.0, mw.shape)
    grain = grain * np.clip(alt / 20.0, 0.0, 1.0) * ext
    return mw, col, grain * 0.014


def _mean_where(arr, sel):
    """arr の sel 部分の平均。該当が 1 つも無いときは 0.0。

    空スライスの平均は NaN になり（RuntimeWarning）、`structuredContent` に
    NaN が載ると JSON として不正になる（span を狭めて銀河面が視野に入らないときに発生）。
    """
    v = arr[sel]
    return round(float(v.mean()), 4) if v.size else 0.0


def mw_guide_points(b, alt_g, sky_h, header, band=7.0):
    """銀河面（銀緯 0）と帯の縁（±band）の画面上の点列。昼でも天の川の位置が分かるように。"""
    rows = []
    for bb in (0.0, -band, band):
        pts = []
        for x in range(b.shape[1]):
            col = b[:, x]
            i = int(np.argmin(np.abs(col - bb)))
            if abs(float(col[i]) - bb) > 2.0 or float(alt_g[i, x]) <= 1.0:
                pts.append(None)
            else:
                pts.append((x, header + (90.0 - float(alt_g[i, x])) / 90.0 * sky_h))
        rows.append(pts)
    return rows


# ---------- 描画の部品 ----------
def _fit_font(dr, text, size, bold, max_w, min_size=12):
    """max_w に収まる最大サイズのフォントを返す（下限 min_size）。"""
    for s in range(int(size), int(min_size) - 1, -1):
        f = load_font(s, bold)
        if dr.textlength(text, font=f) <= max_w:
            return f
    return load_font(int(min_size), bold)


LABEL_PAD = 6          # 名札と図の端に残す余白（px）
LABEL_MIN_SIZE = 13    # 名札を縮めるときの下限サイズ


def _fit_label(dr, text, x, y, W, dx, dy, size, bold, pad=LABEL_PAD,
               min_size=LABEL_MIN_SIZE, avoid=()):
    """名札（惑星・恒星・銀河）をキャンバス内に収める描画位置・フォント・アンカーを返す。

    マーカーの右に置けないときは左へ回して右揃えにし、どちらも狭ければ余裕のある側で
    フォントを縮める。どこにも入らないときは None（描かない）。
    旧実装は x+12 に置くだけで右端のクランプが無く、狭い視野で名札が切れていた
    （実測: W=444・span=40 で「フォーマルハウト」が 122px、W=333・span=30 で
    「月（照度 96%）」が 52px はみ出し）。

    `avoid` は既に置いた名札の矩形 (x0, y0, x1, y1) のリスト。重ならない候補を選ぶ
    （実測: 従来は「火星」×「木星」が 363px² 重なっていた）。どの候補も重なるときは
    先頭の候補を返す（名札を丸ごと落とすと情報が消える）。
    """
    font = load_font(int(size), bold)
    tw = dr.textlength(text, font=font)
    cands = []
    # dy をずらした候補も用意する（近接する天体の名札が重なるのを避ける。実測:
    # 「木星」×「レグルス」624px²・「金星」×「スピカ」294px²）
    for ddy in (0, -16, 16, -32, 32, -48, 48, -64):
        if x + dx + tw <= W - pad:                # 既定: マーカーの右に左揃え
            cands.append((x + dx, y + dy + ddy, font, "la"))
        if x - dx - tw >= pad:                    # 右が狭い → 左へ回して右揃え
            cands.append((x - dx, y + dy + ddy, font, "ra"))
    room_r = W - pad - (x + dx)                   # どちらも狭い → 余裕のある側で縮小
    room_l = x - dx - pad
    room = max(room_r, room_l)
    if room >= 24:
        small = _fit_font(dr, text, size, bold, room, min_size=min_size)
        if dr.textlength(text, font=small) <= room:
            cands.append((x + dx, y + dy, small, "la") if room_r >= room_l
                         else (x - dx, y + dy, small, "ra"))
    if not cands:                                 # 縮めても読めない幅しかない
        return None
    for (qx, qy, qf, qa) in cands:
        bb = dr.textbbox((qx, qy), text, font=qf, anchor=qa)
        if any(not (bb[2] < q[0] - 2 or bb[0] > q[2] + 2
                    or bb[3] < q[1] - 2 or bb[1] > q[3] + 2) for q in avoid):
            continue
        return (qx, qy, qf, qa)
    return cands[0]


def _label_box(text, tx, ty, font, anchor, dr):
    """描いた名札の占有範囲（画素検証・回帰テスト用）。

    以前は `y0 = ty - size` と近似していたが、実際の textbbox は `ty+6..ty+29`
    （anchor="la"・size=26）で、箱が上へ 20px ほどズレていた。その箱で重なりを
    避けても実際は重なる（実測: 金星×スピカ 1078px²）。textbbox で実寸を取る。
    """
    bb = dr.textbbox((tx, ty), text, font=font, anchor=anchor)
    return dict(text=text, x0=round(float(bb[0]), 1), x1=round(float(bb[2]), 1),
                y=round(float(ty), 1), y0=round(float(bb[1]), 1), y1=round(float(bb[3]), 1),
                size=int(getattr(font, "size", 0)), anchor=anchor)


def _wrap_to_width(dr, text, font, max_w):
    """max_w に収まるよう「／」で折り返す。それでも入らない部分は文字単位で折る。"""
    def _hard(s):
        out, cur = [], ""
        for ch in s:
            if cur and dr.textlength(cur + ch, font=font) > max_w:
                out.append(cur)
                cur = ch
            else:
                cur += ch
        if cur:
            out.append(cur)
        return out

    lines = []
    for part in re.split(r"\s*／\s*", text):
        if lines and dr.textlength(lines[-1] + " ／ " + part, font=font) <= max_w:
            lines[-1] = lines[-1] + " ／ " + part
        elif dr.textlength(part, font=font) <= max_w:
            lines.append(part)
        else:
            lines.extend(_hard(part))
    return lines or [text]


def _header_plan(W, cat, scene, phase, jst, span, label, lp, st):
    """ヘッダの行を画像幅に合わせて組む。戻り値は (ヘッダ高さ, [(x, y, 文, フォント, 色, anchor)])。

    固定座標で描くと、span を狭めて W が小さくなった図で題名と右寄せの行が重なり、端が
    切れる（実測: W=333 でタイトル 400px＋右寄せ 435px＋凡例 1062px が全幅 0..332 に載り、
    タイトル色と右寄せ色が同じ帯に同居）。幅を測ってから左右 2 段か縦積みかを決める。
    """
    from PIL import Image, ImageDraw
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    title = "地上から見上げた星空"
    sub_txt = "{} JST ／ 緯度{:.2f}° 経度{:.2f}° ／ 視野 {:.0f}°×90° ／ {}".format(
        jst.strftime("%Y-%m-%d %H:%M"), scene["lat"], scene["lon"], span, phase)
    src = "恒星: {}".format(cat["source"])
    cal = "暦: JPL de421 + Skyfield ／ 投影: 正距円筒" + (
        " ／ 光害: " + lp["name"] if st["mw"] > 0.3 else "")
    legend = ("● 見えている天体 ／ ○ 今は見えないが見える位置（惑星・主要恒星・銀河）"
              " ／ 背景の星は実際の見え方（淡い星は減光）")
    pad, gap = 18, 36
    avail = max(80, W - 2 * pad)
    f_t = _fit_font(probe, title, 40, True, avail)
    f_2 = load_font(24)
    right = [src, cal] + ([label] if label else [])
    right_w = max(probe.textlength(t, font=f_2) for t in right)
    items = []
    if probe.textlength(title, font=f_t) + right_w + gap <= avail:
        items.append((pad, 8, title, f_t, HDR_FG, "la"))
        items.append((pad, 58, sub_txt, f_2, HDR_DIM, "la"))
        items.append((W - pad, 10, src, f_2, HDR_DIM, "ra"))
        items.append((W - pad, 40, cal, f_2, HDR_DIM, "ra"))
        if label:
            items.append((W - pad, 70, label, f_2, (120, 210, 165), "ra"))
        f_lg = _fit_font(probe, legend, 19, False, avail)
        if probe.textlength(legend, font=f_lg) <= avail:
            items.append((pad, 88, legend, f_lg, (128, 140, 166), "la"))
        return HEADER_H, items
    y = 8                                                   # 狭い図: 左寄せで縦に積む
    for text, size, bold, color in ((title, 32, True, HDR_FG), (sub_txt, 20, False, HDR_DIM),
                                    (src, 19, False, HDR_DIM), (cal, 19, False, HDR_DIM),
                                    (legend, 16, False, (128, 140, 166))):
        f = _fit_font(probe, text, size, bold, avail, min_size=13)
        for ln in _wrap_to_width(probe, text, f, avail):
            items.append((pad, y, ln, f, color, "la"))
            y += int(size * 1.15) + 1
        y += 2
    if label:
        f = _fit_font(probe, label, 24, False, avail, min_size=13)
        for ln in _wrap_to_width(probe, label, f, avail):
            items.append((pad, y, ln, f, (120, 210, 165), "la"))
            y += 32
    return y + 8, items


def _gauss(r):
    """中心が最大のガウス（マーカー用）。"""
    rad = int(math.ceil(3.2 * r))
    gx = np.arange(-rad, rad + 1, dtype=np.float32)
    return np.exp(-(gx[None, :] ** 2 + gx[:, None] ** 2) / (2.0 * r * r)).astype(np.float32)


def _ring_patch(r, w):
    """中心が空いたリング（「今は見えないが見える位置」を示すマーカー）。"""
    rad = int(math.ceil(r + 3.0 * w))
    gx = np.arange(-rad, rad + 1, dtype=np.float32)
    d = np.sqrt(gx[None, :] ** 2 + gx[:, None] ** 2)
    return np.exp(-((d - r) / w) ** 2).astype(np.float32)


def _add_patch(lin, patch, x, y):
    """patch（H×W か H×W×3）を (x,y) 中心に加算する（画面外は切る）。"""
    if patch.ndim == 2:
        patch = patch[:, :, None]
    h, w = patch.shape[:2]
    x0, y0 = int(round(x - (w - 1) / 2.0)), int(round(y - (h - 1) / 2.0))
    xa, ya = max(0, x0), max(0, y0)
    xb, yb = min(lin.shape[1], x0 + w), min(lin.shape[0], y0 + h)
    if xb > xa and yb > ya:
        lin[ya:yb, xa:xb] += patch[ya - y0:yb - y0, xa - x0:xb - x0]


def _moon_shade(size, illum, angle):
    """Lambert 球の位相マスク（0=新月, 1=満月）。

    angle は「太陽がどの向きにあるか」を画像座標のラジアンで表したもの。
    欠けの形は位相角（照度）から、明るい側の向きは太陽の方向から決まる。
    """
    r = size / 2.0
    yy, xx = np.mgrid[0:size, 0:size]
    u = (xx - (size - 1) / 2.0) / r
    v = (yy - (size - 1) / 2.0) / r
    d2 = u * u + v * v
    w = np.sqrt(np.clip(1.0 - d2, 0.0, 1.0))
    uu = u * math.cos(angle) + v * math.sin(angle)          # 太陽方向へ回した座標
    ca = 2.0 * float(illum) - 1.0                           # 位相角の余弦
    sa = math.sqrt(max(0.0, 1.0 - ca * ca))
    return np.where(d2 <= 1.0, np.clip(uu * sa + w * ca, 0.0, 1.0), 0.0).astype(np.float32)


def draw_stars(lin, cat, alt, az, span, az0, sky_h, W, header, lim_z, lim_h):
    """恒星を「加算光」として lin（線形RGB）に積む。等級・色・減光を反映。"""
    alt = np.asarray(alt, np.float64); az = np.asarray(az, np.float64)
    up = alt > HORIZON_MIN_ALT
    x_all = ((az - az0) % 360.0) / span * W
    keep = up & (x_all >= 0.0) & (x_all < W)                     # 視野内外は本文・検証と同じ判定
    idx = np.nonzero(keep)[0]
    x, alt, m0, bv = x_all[idx], alt[idx], cat["vmag"][idx].astype(np.float64), cat["bv"][idx]

    m = m0 + EXT_K * (airmass(alt) - 1.0)                        # 大気減光
    lim = lim_h + (lim_z - lim_h) * (alt / 90.0) ** 0.5
    vis = m < lim
    x, alt, m, m0, bv = x[vis], alt[vis], m[vis], m0[vis], bv[vis]

    y = header + (90.0 - alt) / 90.0 * sky_h
    amp = (10.0 ** (-0.4 * (m - 6.5)) * GAIN).astype(np.float32)
    rc = (0.45 + 0.62 * np.maximum(0.0, 6.5 - m) ** 0.80).astype(np.float32)
    rgb = bv_to_rgb(bv)
    deep = m0 > 6.1                                              # 淡い星＝天の川の粒（減光前の等級で判定）
    amp[deep] *= 1.6
    rc[deep] = np.maximum(rc[deep], 0.9)
    bgdim = np.clip((m - 2.5) / 3.5, 0.0, 1.0)                   # 背景の星は淡いものほど落とす
    amp *= (1.0 - (1.0 - BG_DIM) * bgdim).astype(np.float32)

    H, Wd = lin.shape[0], lin.shape[1]
    for i in range(len(x)):
        xi, yi, r, a = float(x[i]), float(y[i]), float(rc[i]), float(amp[i])
        if a < 0.0018 or yi < -6 or yi > H + 6:
            continue
        rad = max(1, int(math.ceil(3.0 * r)))
        x0, x1 = int(xi) - rad, int(xi) + rad + 1
        y0, y1 = int(yi) - rad, int(yi) + rad + 1
        if x1 <= 0 or x0 >= Wd or y1 <= 0 or y0 >= H:
            continue
        gx = np.arange(max(0, x0), min(Wd, x1), dtype=np.float32) - xi
        gy = np.arange(max(0, y0), min(H, y1), dtype=np.float32) - yi
        g = np.exp(-(gx[None, :] ** 2 + gy[:, None] ** 2) / (2.0 * r * r)).astype(np.float32) * a
        sx0, sy0 = max(0, x0), max(0, y0)
        lin[sy0:sy0 + g.shape[0], sx0:sx0 + g.shape[1]] += g[:, :, None] * rgb[i][None, None, :]
        if m[i] < SAT_MAG:                                       # 明るい星は4方向の淡いスパイク
            sp = min(a, 3.0) * 0.055
            span_k = int(4 * r) + 8
            for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0)):
                for k in range(1, span_k):
                    px, py = int(round(xi + dx * k)), int(round(yi + dy * k))
                    if 0 <= px < Wd and 0 <= py < H:
                        lin[py, px] += sp * rgb[i] * (1.0 - k / float(span_k)) ** 1.6
    return dict(stars_total=int(len(cat["vmag"])), stars_up=int(up.sum()),
                stars_in_view=int(keep.sum()), stars_drawn=int(len(x)),
                faint_drawn=int(deep.sum()))


def _planet_icons(name):
    """惑星を見分けるための種類別アイコン（土星＝環・木星＝縞・火星＝極冠）。

    旧 engine="simple"（Pillow 実写合成）と engine="accurate"（matplotlib 極座標星図）が
    持っていたアイコンを ground_view へ取り込んだもの（見た目の統合）。色は
    img_common.symbol_rgb（共通の記号色）から引き、戻りは (patch, dx, dy) のリスト。
    該当しない天体は空のリストを返す。
    """
    def _col(key):
        return (np.array(symbol_rgb(key), np.float32) / 255.0)[None, None, :]
    if name == "土星":                          # 環（横長の細い楕円リング）
        rx, ry, w = 17.0, 7.0, 2.0
        rw, rh = int(rx + 3 * w) + 1, int(ry + 3 * w) + 1
        yy, xx = np.mgrid[-rh:rh + 1, -rw:rw + 1].astype(np.float32)
        d = np.sqrt((xx / rx) ** 2 + (yy / ry) ** 2)
        return [(np.exp(-((d - 1.0) / 0.18) ** 2)[:, :, None] * _col("ring"), 0.0, 0.0)]
    if name == "木星":                          # 縞（本体の上下に細い横線を2本）
        band = np.full((3, 27), 0.85, np.float32)[:, :, None] * _col("band")
        return [(band, 0.0, -8.0), (band, 0.0, 6.0)]
    if name == "火星":                          # 極冠（本体の上の小さな丸）
        return [(_gauss(3.2)[:, :, None] * 0.9 * _col("cap"), 0.0, -9.0)]
    return []


def draw_planets(lin, pl, span, az0, sky_h, W, header, lim_fn, sun_az, sun_alt, in_focus=None):
    """太陽系天体を描く。空が明るくて見えなくても「位置」は示す（白い輪郭マーカー）。

    見えている天体は実物に近い色の点＋リング。月は位相と距離を反映する。
    """
    drawn, labels = {}, []
    for nm in _PLANET_ORDER:
        v = pl.get(nm)
        if not v or v["alt"] <= (-1.5 if nm == "太陽" else HORIZON_MIN_ALT):
            continue
        x = _frame_x(v["az"], span, az0, W)
        if not _in_frame(x, W):                  # 視野の方位外（描画・本文・検証で同じ判定）
            continue
        y = header + (90.0 - v["alt"]) / 90.0 * sky_h
        rgb = np.array(_PLANET_COLOR.get(nm, (1, 1, 1)), np.float32)
        vis = PLANET_MAG.get(nm, 5.0) < lim_fn(float(v["alt"]))
        if in_focus is not None and not in_focus(nm):
            # 依頼表示の対象外は小さな点だけ。月・太陽も同じ扱いにする
            # （実装漏れで show を絞っても月が常に描かれ・ラベルされていた）
            if vis:
                _add_patch(lin, _gauss(3.4)[:, :, None] * 0.9 * rgb[None, None, :], x, y)
            continue
        label_txt = nm
        if nm == "月":
            illum = float(v.get("illum", 1.0))
            label_txt = "月（照度 {:.0f}%）".format(illum * 100)
            d_az = ((sun_az - v["az"] + 180.0) % 360.0) - 180.0
            # 画像は x=方位の増加方向, y=高度の減少方向。太陽のいる向きへ欠けの明るい側を向ける
            ang = math.atan2(-(float(sun_alt) - float(v["alt"])),
                             d_az * math.cos(math.radians(float(v["alt"]))))
            r_moon = 13.5 * min(1.08, max(0.92, 384400.0 / max(1.0, float(v.get("dist_km", 384400.0)))))
            if illum < 0.03:                              # 新月前後は円盤が暗いので位置だけ示す
                _add_patch(lin, (_ring_patch(12.0, 1.3) * 0.85)[:, :, None] * np.ones(3, np.float32), x, y)
                labels.append((label_txt, float(x), float(y), False))
                drawn[nm] = dict(az=round(v["az"], 1), alt=round(v["alt"], 1), visible=False,
                                 illum=round(illum, 4), dist_km=round(float(v.get("dist_km", 0)), 0))
                continue
            _add_patch(lin, (_moon_shade(int(round(r_moon * 2)) + 1, illum, ang) * 0.95)[:, :, None]
                       * rgb[None, None, :], x, y)
        elif nm == "太陽":
            g = _gauss(46.0) * 1.20                       # 芯＋広い光背（眩しさ）
            c = _gauss(13.0) * 2.5
            o = (g.shape[0] - c.shape[0]) // 2
            g[o:o + c.shape[0], o:o + c.shape[1]] += c
            _add_patch(lin, np.clip(g, 0.0, 1.0)[:, :, None] * 0.95 * rgb[None, None, :], x, y)
        elif vis:                                         # 見えている: 実物に近い点＋細いリング
            _add_patch(lin, (_gauss(5.0) * FOCUS_BOOST)[:, :, None] * rgb[None, None, :], x, y)
            _add_patch(lin, (_ring_patch(10.0, 1.0) * 0.40)[:, :, None] * np.ones(3, np.float32), x, y)
            for _icon, _dx, _dy in _planet_icons(nm):    # 種類別アイコン（環・縞・極冠）
                _add_patch(lin, _icon, x + _dx, y + _dy)
        else:                                             # 昼・薄明: 位置だけを示す
            _add_patch(lin, (_ring_patch(10.0, 1.3) * 0.85)[:, :, None] * np.ones(3, np.float32), x, y)
        labels.append((label_txt, float(x), float(y), bool(vis)))
        drawn[nm] = dict(az=round(v["az"], 1), alt=round(v["alt"], 1), visible=bool(vis),
                         illum=round(float(v.get("illum", 0.0)), 4) if nm == "月" else None,
                         dist_km=round(float(v.get("dist_km", 0.0)), 0) if nm == "月" else None)
    return drawn, labels


def dso_altaz(ts, eph, when_utc, lat, lon):
    """代表的な銀河・星団・星雲の alt/az。"""
    from skyfield.api import Star, wgs84
    t = ts.utc(*when_utc)
    pos = Star(ra_hours=np.array([d[1] for d in _DSO]), dec_degrees=np.array([d[2] for d in _DSO]))
    app = (eph["earth"] + wgs84.latlon(lat, lon)).at(t).observe(pos).apparent()
    alt, az, _ = app.altaz()
    return alt.degrees, az.degrees


def draw_focus_points(lin, items, span, az0, sky_h, W, header, lim_fn, in_focus=None):
    """依頼表示の天体（主要恒星・銀河・星団）の位置を示す。

    見えている天体は色付きの点＋リング、今は見えない天体は輪郭だけ（位置ガイド）。
    """
    out = []
    for nm, alt_d, az_d, mag, rgb, kind in items:
        if alt_d <= HORIZON_MIN_ALT or (in_focus is not None and not in_focus(nm)):
            continue
        x = _frame_x(az_d, span, az0, W)
        if not _in_frame(x, W):                           # 視野の方位外
            continue
        y = header + (90.0 - alt_d) / 90.0 * sky_h
        col = np.array(rgb, np.float32)
        vis = float(mag) < lim_fn(float(alt_d))
        if vis:
            _add_patch(lin, (_gauss(4.2) * FOCUS_BOOST)[:, :, None] * col[None, None, :], x, y)
            _add_patch(lin, (_ring_patch(9.0, 1.0) * 0.40)[:, :, None] * np.ones(3, np.float32), x, y)
        else:
            _add_patch(lin, (_ring_patch(9.0, 1.3) * 0.80)[:, :, None] * np.ones(3, np.float32), x, y)
        out.append((nm, float(x), float(y), bool(vis), kind))
    return out


def _skyline_row(dr, W, H, y_horizon, ground_h, rng, near=True, lit=True, pal=None):
    """建物を1列描く（near=手前の列: 窓あかり・看板あり / 奥の列: 一段暗い）。

    色は pal（`_city_palette`）で受け取る。モジュールグローバルを書き換えると、
    並行に走った別の呼び出しの色が混ざる。
    """
    pal = pal or CITY_NIGHT
    out, x = [], -30
    pxdeg = ground_h / 14.0
    while x < W + 30:
        w = rng.randint(26, 116) if near else rng.randint(40, 150)
        deg = (rng.uniform(1.0, 3.6) if near else rng.uniform(0.7, 2.4)) * BLDG_H
        if rng.random() < (0.24 if near else 0.06):
            deg = rng.uniform(4.5, 9.5) * BLDG_H
        h = max(8, min(int(deg * pxdeg), int(ground_h * (0.92 if near else 0.62) * BLDG_H)))
        top = y_horizon - h
        body = pal["body"] if near else pal["far"]
        dr.rectangle([x, top, x + w, H], fill=body + (255,))
        if near:
            dr.line([x, top, x + w, top], fill=pal["top"] + (255,), width=2)
            if rng.random() < 0.30:                                   # 段状の上層部
                w2 = int(w * rng.uniform(0.35, 0.65))
                x2 = x + (w - w2) // 2
                dr.rectangle([x2, top - int(h * 0.35), x2 + w2, top + 2], fill=body + (255,))
                dr.line([x2, top - int(h * 0.35), x2 + w2, top - int(h * 0.35)],
                        fill=pal["top"] + (255,), width=2)
            if rng.random() < 0.18:                                   # 屋上のアンテナ
                ax = x + w // 2
                dr.line([ax, top, ax, top - rng.randint(5, 17)], fill=pal["top"] + (255,), width=2)
            dens = rng.uniform(0.04, 0.14) if lit else 0.0            # 建物ごとに灯り密度を変える
            for wy in range(top + 10, min(H - 4, y_horizon + ground_h - 8), 11):   # 窓あかり
                for wx in range(x + 5, x + w - 5, 9):
                    if rng.random() < dens:
                        u = rng.random()
                        c = WINDOW if u < 0.55 else ((190, 210, 255) if u < 0.85 else (255, 246, 226))
                        dr.rectangle([wx, wy, wx + 3, wy + 4], fill=c + (rng.randint(140, 255),))
            if lit and rng.random() < 0.12:                           # 看板
                sx = x + rng.randint(4, max(5, w - 34))
                sy = top + rng.randint(14, 40)
                dr.rectangle([sx, sy, sx + 26, sy + 9], fill=SIGN[rng.randrange(4)] + (225,))
        out.append((x, x + w, top))
        x += w + (rng.randint(2, 10) if near else rng.randint(6, 26))
    return out


def _city_palette(day_mix):
    """昼（0.0）〜夜（1.0）の街の色。戻り値は辞書（グローバルを書き換えない）。"""
    m = float(np.clip(day_mix, 0.0, 1.0))
    return {k: tuple(int(round(CITY_NIGHT[k][i] + (CITY_DAY[k][i] - CITY_NIGHT[k][i]) * m))
                     for i in range(3)) for k in CITY_NIGHT}


def draw_ground(img, y_horizon, ground_h, W, seed=20261010, day_mix=0.0):
    """画面下部の街並み（手続き生成）。建物が低空の星を隠す。昼は明るいシルエットで灯りなし。

    戻り値は (layer, skyline, occl)。occl は**描いた層の不透明画素から測った**列ごとの
    遮蔽上端で、塔・段状上層部・アンテナも含む。建物矩形の top だけから作ると、正しい図でも
    `_ground_verify` が「視野内なのに描かれていない」と誤判定して ok=False になる（実測:
    実シルエットは最大 70px＝6.3° 上、span=30 では 37% の列で上回っていた）。
    """
    from PIL import Image, ImageDraw, ImageFilter
    rng = random.Random(seed)
    H = img.size[1]
    day_mix = float(np.clip(day_mix, 0.0, 1.0))
    pal = _city_palette(day_mix)

    def _mix(a, b):
        return tuple(int(round(a[i] + (b[i] - a[i]) * day_mix)) for i in range(3))

    lit = day_mix < 0.55
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dr = ImageDraw.Draw(layer)
    dr.rectangle([0, y_horizon, W, H], fill=_mix((4, 5, 8), (46, 50, 56)) + (255,))   # 地面
    far_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))              # 奥の列（霞ませる）
    far = _skyline_row(ImageDraw.Draw(far_layer), W, H, y_horizon, ground_h, rng,
                       near=False, lit=lit, pal=pal)
    layer.alpha_composite(far_layer.filter(ImageFilter.GaussianBlur(1.6)))
    if lit:
        haze = Image.new("L", (W, 150), 0)                           # 奥の列と手前の列の間の街あかり
        hd = ImageDraw.Draw(haze)
        for x in range(0, W, 4):
            hd.line([x, 150, x, 150 - int(rng.uniform(24, 62))], fill=76)
        layer.paste(Image.new("RGBA", (W, 150), (132, 86, 44, 255)),
                    (0, y_horizon - 150), haze.filter(ImageFilter.GaussianBlur(26)))
    near = _skyline_row(dr, W, H, y_horizon, ground_h, rng, near=True, lit=lit,
                        pal=pal)                                                # 手前の列

    tx, th = int(W * 0.62), int(ground_h * 1.02 * BLDG_H)            # 塔（東京タワー風）
    dr.polygon([(tx - 16, y_horizon), (tx + 16, y_horizon), (tx + 5, y_horizon - th),
                (tx - 5, y_horizon - th)], fill=pal["body"] + (255,))
    dr.line([tx - 20, y_horizon - th + 12, tx + 20, y_horizon - th + 12],
            fill=pal["top"] + (255,), width=2)
    dr.ellipse([tx - 4, y_horizon - th - 8, tx + 4, y_horizon - th], fill=(255, 90, 70, 235))
    for _ in range(max(6, W // 220) if lit else 0):                  # 街灯
        lx = rng.randint(10, W - 10)
        ly = y_horizon + ground_h + rng.randint(4, 22)
        g = Image.new("RGBA", (140, 140), (0, 0, 0, 0))
        ImageDraw.Draw(g).ellipse([52, 52, 88, 88], fill=LAMP + (150,))
        layer.alpha_composite(g.filter(ImageFilter.GaussianBlur(18)), (lx - 70, ly - 70))
        dr.ellipse([lx - 2, ly - 2, lx + 2, ly + 2], fill=LAMP + (255,))
    skyline = near + far
    alpha = np.asarray(layer)[:, :, 3]                          # 実際に描かれた層から遮蔽を測る
    above = alpha[:y_horizon] > 40                              # 霞んだ奥の列の薄い裾は含めない
    occl = np.full(W, float(y_horizon), np.float32)
    hit = above.any(axis=0)
    if hit.any():
        occl[hit] = above.argmax(axis=0)[hit].astype(np.float32)
    return layer, skyline, occl


def draw_scale(dr, W, H, top, span, az0, font_s, font_m, font_b):
    """下部の方位目盛り。5°刻みの目盛り、30°ごとに数値、45°ごとに漢字（2段に分ける）。"""
    dr.rectangle([0, top, W, H], fill=RULER_BG)
    dr.line([0, top, W, top], fill=(60, 66, 88), width=2)
    for a in range(int(math.floor(az0 / 5.0) * 5), int(math.ceil((az0 + span) / 5.0) * 5) + 1, 5):
        x = (a - az0) / span * W
        if x < 0 or x > W:
            continue
        a360 = a % 360
        major, mid = (a360 % 45 == 0), (a360 % 30 == 0)
        ln = 18 if major else (12 if mid else 6)
        dr.line([x, top + 3, x, top + 3 + ln], fill=(RULER_FG if major else RULER_DIM),
                width=2 if major else 1)
        lx = min(max(x, 30), W - 30)          # 端のラベルが切れないよう内側へ寄せる
        if mid and not major:
            dr.text((lx, top + 26), "{}°".format(a360), font=font_s, fill=RULER_DIM, anchor="ma")
        if major:
            txt = _CARD[a360]
            tw = dr.textlength(txt, font=font_m)
            dr.rectangle([lx - tw / 2 - 7, top + 42, lx + tw / 2 + 7, top + 80], fill=(22, 24, 34))
            dr.text((lx, top + 61), txt, font=font_m, fill=RULER_FG, anchor="mm")
    right = az0 + span
    right = right if right <= 360.0 else right - 360.0
    for xx, aa, anchor in ((12, az0 % 360, "la"), (W - 12, right, "ra")):
        dr.text((xx, top - 38), "方位 {:03.0f}° {}".format(aa, _CARD.get(int(round(aa)) % 360, "")),
                font=font_b, fill=HDR_FG, anchor=anchor)


# ---------- 人工衛星（既存ツールと同じ TLE + SGP4） ----------
def _satellites(ts, eph, t, lat, lon):
    """重点衛星の alt/az と低軌道の軌道予測。出典は取得できたホスト名を返す。"""
    from skyfield.api import EarthSatellite, wgs84
    from .sky_overlay import _SAT_CATALOG, _fetch_tles_parallel
    topos = wgs84.latlon(lat, lon)
    sats, errors, sources = {}, {}, {}
    # TLE の取得は衛星ごとに独立なので並列に取る（実測: 直列 20.4 秒 → 3.4 秒）。
    _tles = _fetch_tles_parallel([c[1] for c in _SAT_CATALOG])
    for nm, catnr, kind in _SAT_CATALOG:
        try:
            tle, src = _tles.get(catnr, (None, ""))
            if not tle:
                # 黙って落とすと本文が「なし(地平線下)」と嘘の理由を書く（実測: ひまわり9号）。
                errors[nm] = "TLE を取得できませんでした（CelesTrak と代替源のいずれも返しませんでした）"
                continue
            sources[nm] = src
            sat = EarthSatellite(tle[0], tle[1], ts=ts)

            def _aa(tt):
                alt, az, _ = (sat.at(tt) - topos.at(tt)).altaz()
                return float(az.degrees), float(alt.degrees)

            az0_, alt0_ = _aa(t)
            trail = []
            if kind == "leo":
                for i in range(-TRAIL_MINUTES, TRAIL_MINUTES + 1, TRAIL_STEP_MIN):
                    a, h = _aa(ts.tt_jd(t.tt + i * TRAIL_STEP_MIN * 60.0 / 86400.0))
                    if h > HORIZON_MIN_ALT:
                        # min（観測時刻からの分）を持たせ、可視区間が飛んだら破線を分けて描く
                        trail.append({"az": a, "alt": h, "min": i})
            if alt0_ > HORIZON_MIN_ALT:
                sats[nm] = {"catnr": catnr, "kind": kind, "az": az0_, "alt": alt0_, "trail": trail}
        except Exception as e:
            errors[nm] = "{}: {}".format(type(e).__name__, str(e)[:100])
    return sats, errors, sources


def _tle_source_summary(sources):
    hosts = sorted({v for v in sources.values() if v})
    if not hosts:
        return "TLE未取得"
    from .celestrak import CELESTRAK_SOURCE
    return "CelesTrak TLE" if hosts == [CELESTRAK_SOURCE] else "TLE出典: {}".format("、".join(hosts))


def draw_satellites(img, sats, span, az0, sky_h, header, font, avoid=()):
    """人工衛星を赤いマーカー＋名札＋軌道予測の破線で描く（色は検証で探すので固定）。

    視野の方位外（`_in_frame` が偽）の衛星は描かない。本文も同じ判定で「視野外」と書くので、
    「図には無いのに本文では見えている」という食い違いが起きない。
    """
    from PIL import ImageDraw
    dr = ImageDraw.Draw(img)
    W = img.size[0]
    pts = {}

    def _trail_run(run):
        """連続した可視区間だけを破線で結ぶ（1 周回内なので方位の跳びは目盛りの継ぎ目だけ）。"""
        prev = None
        for p in run:
            px = _frame_x(p["az"], span, az0, W)
            py = header + (90.0 - p["alt"]) / 90.0 * sky_h
            if prev is not None and abs(px - prev[0]) < W / 2.0:   # 0°/360° の継ぎ目は結ばない
                dr.line([prev[0], prev[1], prev[0] + (px - prev[0]) * 0.6,
                         prev[1] + (py - prev[1]) * 0.6], fill=SAT_TRAIL, width=3)
            prev = (px, py)

    for nm, s in sats.items():
        x = _frame_x(s["az"], span, az0, W)
        if not _in_frame(x, W):
            continue
        y = header + (90.0 - s["alt"]) / 90.0 * sky_h
        pts[nm] = (x, y)
        for run in _trail_runs(s.get("trail")):      # 軌道予測（破線＝各区間の6割だけ描く）
            _trail_run(run)
    for nm, (x, y) in pts.items():
        dr.ellipse([x - 14, y - 14, x + 14, y + 14], fill=(120, 20, 18))
        dr.ellipse([x - 9, y - 9, x + 9, y + 9], fill=SAT_RGB, outline=(255, 255, 255), width=3)
    # 名札の「自マーカー回避」: 候補判定に自マーカー矩形も含める（実測 2026-12-22:
    # 狭い span で名札がキャンバス幅を超え自分のマーカーを覆っていた）。
    _self_boxes = [(x - 14, y - 14, x + 14, y + 14) for (x, y) in pts.values()]
    placed = []
    for nm, (x, y) in pts.items():
        # 名札はキャンバス右端で切れないようにクランプする（月・惑星の _fit_label と同じ
        # 規約。実測: span=90 で「ひまわり9号」の名札 339px 中 334px が画面外だった）。
        # ただし固定オフセットだと近接する衛星同士で重なる（実測: 「ひまわり9号」×
        # 「みちびき4号」が 1693px²）ので、既に置いた名札と重ならない位置を探す。
        tw = dr.textlength(nm, font=font)
        _font_used = font
        # 名札幅がキャンバスを超える場合はフォントを小さくしてキャンバス内に収める
        # （従来はクランプしても右端が切れていた: 実測 W=333 で名札幅 339px）
        if tw > W - 12:
            for _sz in (26, 22, 19, 16, 14, 12, 10, 9):
                _cand = load_font(_sz, bold=True)
                if dr.textlength(nm, font=_cand) <= W - 12:
                    _font_used = _cand
                    tw = dr.textlength(nm, font=_cand)
                    break
        def _clamp_x(v):
            return max(6.0, min(v, max(6.0, W - tw - 6)))
        cands = [
            (_clamp_x(x + 14), y - 30),
            (_clamp_x(x - 14 - tw), y - 30),
            (_clamp_x(x + 14), y + 18),
            (_clamp_x(x - 14 - tw), y + 18),
            (_clamp_x(x - tw / 2.0), y - 52),
            (_clamp_x(x - tw / 2.0), y + 22),
        ]
        chosen = None
        for (cx_, cy_) in cands:
            bb = dr.textbbox((cx_, cy_), nm, font=_font_used)
            bb = (bb[0] - 4, bb[1] - 4, bb[2] + 4, bb[3] + 4)   # 白フチ分
            if any(not (bb[2] < q[0] or bb[0] > q[2]
                        or bb[3] < q[1] or bb[1] > q[3])
                   for q in list(placed) + list(avoid) + _self_boxes):
                continue
            chosen = (cx_, cy_, bb)
            break
        if chosen is None:
            # 全候補がマーカーと重なる（狭い span で名札幅 > キャンバス等）: 最も
            # キャンバス内に収まる候補を選び、マーカーを最後に描き直して隠さない。
            cx_, cy_ = cands[0]
            bb = dr.textbbox((cx_, cy_), nm, font=_font_used)
            chosen = (cx_, cy_, (bb[0] - 4, bb[1] - 4, bb[2] + 4, bb[3] + 4))
        dr.text((chosen[0], chosen[1]), nm, font=_font_used, fill=SAT_LABEL,
                stroke_width=3, stroke_fill=(0, 0, 0))
        placed.append(chosen[2])
    # 名札で覆われたマーカーは最後に描き直す（verify の赤画素が消えない）
    # ※地面合成後に redraw_satellite_markers で同じ座標へ描き直すため、
    #   ここは名札の下に隠れないための初描きのみ（合成で薄まる分はそちらで復元する）。
    for nm, (x, y) in pts.items():
        dr.ellipse([x - 9, y - 9, x + 9, y + 9], fill=SAT_RGB, outline=(255, 255, 255), width=3)
    return pts, placed


def redraw_satellite_markers(img, pts):
    """衛星マーカーを指定座標へ（再）描画する（合成後に上書きする用）。

    draw_satellites は街並みの**下**に描くため、地面の合成（alpha_composite）で
    マーカーが雪・建物・地面色に薄まることがある。verify の対象座標は描画側と
    同じ式で計算するため、合成の後にこの関数で同じ座標へ描き直す。
    外側の暗赤い円は描かず、verify が探す芯（SAT_RGB）の画素だけを復元する
    （暗い円を上書きすると芯の近傍画素が減り、逆に verify が落ちるため）。
    """
    from PIL import ImageDraw
    dr = ImageDraw.Draw(img)
    for nm, (x, y) in (pts or {}).items():
        dr.ellipse([x - 9, y - 9, x + 9, y + 9], fill=SAT_RGB, outline=(255, 255, 255), width=3)
    return pts


def _frame_x(az, span, az0, W):
    """方位を図の画素 x に変換する（視野外なら 0..W の外の値になる）。"""
    return ((az - az0) % 360.0) / span * W


def _in_frame(x, W):
    """画素 x が図の中か。描画・本文・検証で同じ述語を使う（食い違いを作らない）。"""
    return 0.0 <= float(x) < float(W)


def _trail_runs(trail):
    """軌道予測の点列を、時間が連続した可視区間ごとに分ける。

    ±60 分の中に可視区間が 2 つ入ることがあり（実測: ISS）、地平線下を捨てた点列を
    そのまま結ぶと別々のパスが 1 本の破線で繋がってしまう。
    """
    runs, cur = [], []
    for p in trail or []:
        if cur and p.get("min", 0) - cur[-1].get("min", 0) != TRAIL_STEP_MIN:
            runs.append(cur)
            cur = []
        cur.append(p)
    return runs + ([cur] if cur else [])


def _ground_verify(img_bytes, sats, span, az0, sky_h, header, occl, sat_pts=None):
    """報告した人工衛星が、報告した方位・高度の画素に実際に描かれているかを検証する。

    描画側と同じ投影（x=方位, y=高度）で画素位置を再計算し、マーカー色（赤）が
    そこにあるかを確かめる。次の3つは「描かれないのが正しい」ので欠落に数えない:
    建物に隠れている（occluded）／この視野の方位に入らない（out_of_frame）／
    地平線下（below_horizon）。欠落（missing）は「視野内なのに描かれていない」場合だけ。

    sat_pts（描画側が実際に描いた画素位置）を渡された場合はそちらを優先して数える
    （式の取り違え・CSS のような拡大縮小を検出できるようにするため）。
    """
    from PIL import Image
    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    W, H = img.size
    out = {"ok": True, "satellites_reported": len(sats), "markers_at_expected_position": 0,
           "occluded": [], "out_of_frame": [], "below_horizon": [], "missing": [],
           "projection": {"kind": "equirectangular", "span_deg": span, "az0_deg": az0,
                          "sky_height_px": sky_h}}
    for nm, s in sats.items():
        if float(s["alt"]) <= 0.0:
            out["below_horizon"].append(nm)            # 地平線下
            continue
        x = _frame_x(s["az"], span, az0, W)
        y = header + (90.0 - s["alt"]) / 90.0 * sky_h
        if sat_pts and nm in sat_pts:
            x, y = sat_pts[nm]
        if not (0 <= x < W):
            out["out_of_frame"].append(nm)             # この視野の方位に入らない
            continue
        if y > float(occl[min(int(x), W - 1)]) - 4.0:
            out["occluded"].append(nm)                 # 街並みの後ろ（描かれていないのが正しい）
            continue
        n = pixel_near(img, (x, y), SAT_RGB, tol=40, r=12)
        if n >= 40:
            out["markers_at_expected_position"] += 1
        else:
            out["missing"].append([nm, round(x), round(y), n])
    if not sats:
        out["note"] = "可視衛星なし（配置検査は対象外）"
    out["ok"] = not out["missing"]
    return out


# ---------- 本体 ----------
def render(scene, *, span, az0, sky_h, seed=20261010, label="", focus=None, lp=None):
    """地上視点の星空パノラマを描いて (JPEG bytes, 描画情報) を返す。"""
    from PIL import Image, ImageDraw
    cat = scene["catalog"]
    alt, az = scene["star_alt"], scene["star_az"]
    pl, sun = scene["planets"], scene["sun"]
    lp = lp or _set_lp(None)

    pxdeg = sky_h / 90.0
    W = int(round(pxdeg * span))
    jst = _dt.datetime(*[int(v) for v in scene["when_utc"][:5]]) + _dt.timedelta(hours=9)
    phase = phase_name(sun["alt"], sun["rising"])
    sky, st = _sky_background(sky_h, W, span, az0, sun["alt"], sun["az"], lp)
    header, hdr_items = _header_plan(W, cat, scene, phase, jst, span, label, lp, st)
    ground_h, ruler = int(pxdeg * 14.0), 100
    H = header + sky_h + ground_h + ruler
    y_horizon = header + sky_h

    lz, lh = min(lp["lim_z"], st["lim_z"]), min(lp["lim_h"], st["lim_h"])
    lim_fn = lambda a: lh + (lz - lh) * (a / 90.0) ** 0.5          # その高度で見える限界等級

    lin = np.zeros((H, W, 3), np.float32)                        # 天体の光（線形・加算）
    stats = draw_stars(lin, cat, alt, az, span, az0, sky_h, W, header, lz, lh)
    mw_stats, mw_guide = {}, None
    l, b, alt_g = galactic_lb(sky_h, W, span, az0, scene["lat"], scene["lon"],
                              float(scene["t"].gmst) + scene["lon"] / 15.0)
    k = lp["mw"] * st["mw"]
    if k > 0.001:
        mw, col, grain = milky_way_layer(l, b, alt_g)
        lin[header:y_horizon] += mw[:, :, None] * col * k + grain[:, :, None] * k
        mw_stats = dict(peak=round(float(mw.max()), 4),
                        b_center_mean=_mean_where(mw, np.abs(b) < 8),
                        b_high_mean=_mean_where(mw, np.abs(b) > 45))
    if st["mw"] < 0.85:                                          # 昼・薄明は銀河面を破線で示す
        mw_guide = mw_guide_points(b, alt_g, sky_h, header)
    planets, labels = draw_planets(lin, pl, span, az0, sky_h, W, header, lim_fn,
                                   sun["az"], sun["alt"],
                                   (lambda n: _in_focus(n, focus)) if focus else None)
    focus_items = []                                             # 主要恒星（名のある星）
    for nm, rah, decd in _named_stars():
        i = _nearest(cat, rah, decd)
        if i is None or cat["vmag"][i] > 2.5 or alt[i] <= HORIZON_MIN_ALT:
            continue
        c = np.atleast_1d(bv_to_rgb(cat["bv"][i]))
        focus_items.append((nm, float(alt[i]), float(az[i]), float(cat["vmag"][i]),
                            (0.45 + 0.55 * float(c[0]), 0.45 + 0.55 * float(c[1]),
                             0.45 + 0.55 * float(c[2])), "star"))
    for (nm, _ra, _de, mag, kind), a_d, z_d in zip(_DSO, scene["dso_alt"], scene["dso_az"]):
        focus_items.append((nm, float(a_d), float(z_d), float(mag), _DSO_COLOR[kind], kind))
    focus_labels = draw_focus_points(lin, focus_items, span, az0, sky_h, W, header, lim_fn,
                                     (lambda n: _in_focus(n, focus)) if focus else None)

    def _pl_out(nm):                                             # 地平線上だが視野外の惑星
        v = pl.get(nm)
        if not v or v["alt"] <= (-1.5 if nm == "太陽" else HORIZON_MIN_ALT):
            return False
        if focus and not _in_focus(nm, focus):
            return False                                         # 依頼表示の対象外は視野外ではない
        return not _in_frame(_frame_x(v["az"], span, az0, W), W)

    out_of_view = [nm for nm in _PLANET_ORDER if _pl_out(nm)]
    out_of_view += [nm for nm, a_d, z_d, _m, _c, _k in focus_items
                    if a_d > HORIZON_MIN_ALT and (not focus or _in_focus(nm, focus))
                    and not _in_frame(_frame_x(z_d, span, az0, W), W)]

    def _marker(nm, az_d, alt_d, vis, in_frame):
        return {"id": nm, "label": nm, "kind": "planet",
                "color": "#{:02x}{:02x}{:02x}".format(
                    *[int(round(c * 255)) for c in _PLANET_COLOR.get(nm, (1, 1, 1))]),
                "az_deg": round(float(az_d), 1), "alt_deg": round(float(alt_d), 1),
                "visible": bool(vis), "in_frame": bool(in_frame)}

    planet_markers = [_marker(nm, v["az"], v["alt"], v["visible"], True)
                      for nm, v in planets.items()]
    planet_markers += [_marker(nm, pl[nm]["az"], pl[nm]["alt"],
                               PLANET_MAG.get(nm, 5.0) < lim_fn(float(pl[nm]["alt"])), False)
                       for nm in out_of_view if nm in pl]
    if BLOOM[0] > 0:                                             # 光背（にじみ）
        bl = lin
        for _ in range(BLOOM[1]):
            bl = box_blur(bl, BLOOM[0])
        lin = lin + bl * BLOOM[2]

    lum_c = np.clip(lin.max(-1, keepdims=True), 0.0, None)       # 最大チャンネルで圧縮し、
    disp = (1.0 - np.exp(-lum_c)) * (lin / np.maximum(lum_c, 1e-6))   # 色度は保つ
    bg = np.zeros((H, W, 3), np.float32)
    bg[header:y_horizon] = sky
    img = Image.fromarray((np.clip(1.0 - (1.0 - bg) * (1.0 - disp), 0.0, 1.0) * 255.0
                           + 0.5).astype(np.uint8), "RGB")
    f_s, f_m, f_b = load_font(19), load_font(26, True), load_font(24, True)
    sat_pts, sat_boxes = {}, []
    if scene["satellites"]:                                      # 街並みの下に描く（建物が隠す）
        sat_pts, sat_boxes = draw_satellites(img, scene["satellites"], span, az0,
                                             sky_h, header, f_m)

    day_mix = float(np.clip((sun["alt"] + 4.0) / 10.0, 0.0, 1.0))
    ground, skyline, occl = draw_ground(img, y_horizon, ground_h, W, seed, day_mix)
    img = Image.alpha_composite(img.convert("RGBA"), ground).convert("RGB")
    # 地面合成で薄まった衛星マーカーを verify 対象座標へ描き直す（雪・地面に埋もれる対策）
    # ただし街並み（建物の不透明層）の下にある衛星は「隠れている」のが正しく、
    # 描き直すと verify の occluded 判定と矛盾する（実測 2026-12-22: みちびき4号は
    # 建物に隠れる側で、合成後に描き直すと verify 座標とずれて落ちていた）。
    if sat_pts:
        _vis_pts = {nm: pt for nm, pt in sat_pts.items()
                    if pt[1] <= float(occl[min(max(int(pt[0]), 0), W - 1)]) - 4.0}
        if _vis_pts:
            redraw_satellite_markers(img, _vis_pts)
            sat_pts = _vis_pts

    def _hidden(x, y):
        return y > float(occl[min(max(int(x), 0), W - 1)]) - 4.0

    dr = ImageDraw.Draw(img)
    label_boxes = []                                             # 描いた名札の箱（画素検証用）
    if mw_guide:                                                 # 天の川（銀河面）の位置ガイド
        mixv = float(np.clip(st["mw"], 0.0, 1.0))
        lc = np.array([205, 218, 244], np.float32) * mixv + np.array([34, 42, 70], np.float32) * (1 - mixv)
        for j, pts in enumerate(mw_guide):
            col = tuple(int(v) for v in (lc if j == 0 else lc * 0.45))
            prev = None
            for p in pts:
                if p is None:
                    prev = None
                    continue
                on = (int(p[0]) % 16) < 9 if j == 0 else (int(p[0]) % 22) < 8
                if prev is not None and on:
                    dr.line([prev[0], prev[1], p[0], p[1]], fill=col, width=2 if j == 0 else 1)
                prev = p
        for p in mw_guide[0]:
            if not p or not (60 < p[0] < W - 60):
                continue
            box = _fit_label(dr, "天の川（銀河面）", p[0], p[1], W, 10, -32, 19, False)
            if box is None:
                continue
            tx, ty, fnt, anc = box
            dr.text((tx, ty), "天の川（銀河面）", font=fnt, fill=tuple(int(v) for v in lc),
                    anchor=anc, stroke_width=3,
                    stroke_fill=(255, 255, 255) if mixv < 0.5 else (0, 0, 0))
            label_boxes.append(_label_box("天の川（銀河面）", tx, ty, fnt, anc, dr))
            break
    placed_boxes = []            # 実描画した名札の矩形（名札同士の回避用）
    for nm, x, y, vis in labels:                                 # 月・惑星の名札
        if x < 10 or x > W - 10 or _hidden(x, y):
            continue
        # 回避には「実描画した textbbox」を使う（_label_box は y が実テキストより
        # 上にズレているため、その箱で避けても実際は重なる。実測: 金星×スピカ 1078px²）
        box = _fit_label(dr, nm, x, y, W, 12, -22, 26, True,
                         avoid=placed_boxes + list(sat_boxes))
        if box is None:
            continue
        tx, ty, fnt, anc = box
        dr.text((tx, ty), nm, font=fnt, anchor=anc,
                fill=(255, 250, 214) if vis else (198, 210, 234),
                stroke_width=3, stroke_fill=(0, 0, 0))
        label_boxes.append(_label_box(nm, tx, ty, fnt, anc, dr))
        _bb = dr.textbbox((tx, ty), nm, font=fnt, anchor=anc)
        placed_boxes.append((_bb[0] - 2, _bb[1] - 2, _bb[2] + 2, _bb[3] + 2))
    for nm, x, y, vis, kind in focus_labels:                     # 主要恒星・銀河の名札
        if x < 10 or x > W - 10 or _hidden(x, y):
            continue
        col = (216, 226, 252) if kind == "star" else _DSO_COLOR[kind]
        if not vis:
            col = tuple(int(v * 0.78) for v in col)
        box = _fit_label(dr, nm, x, y, W, 11, 8, 19, False, avoid=placed_boxes)
        if box is None:
            continue
        tx, ty, fnt, anc = box
        dr.text((tx, ty), nm, font=fnt, fill=col, anchor=anc,
                stroke_width=3, stroke_fill=(0, 0, 0))
        label_boxes.append(_label_box(nm, tx, ty, fnt, anc, dr))
        _bb = dr.textbbox((tx, ty), nm, font=fnt, anchor=anc)
        placed_boxes.append((_bb[0] - 2, _bb[1] - 2, _bb[2] + 2, _bb[3] + 2))

    dr.rectangle([0, 0, W, header], fill=HDR_BG)
    for hx, hy, htext, hfont, hcol, hanchor in hdr_items:
        dr.text((hx, hy), htext, font=hfont, fill=hcol, anchor=hanchor)
    draw_scale(dr, W, H, H - ruler, span, az0, f_s, f_m, f_b)
    # 惑星・恒星名札は衛星マーカーの上に描かれるため、最後に衛星マーカーを描き直す
    # （名札の黒フチで芯の赤画素が消え、verify が落ちていた。実測 2026-12-22）。
    if sat_pts:
        redraw_satellite_markers(img, sat_pts)

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=93, subsampling=0, optimize=True)
    info = dict(size=[W, H], sky_h=sky_h, header=header, ground_h=ground_h, ruler=ruler,
                y_horizon=y_horizon, phase=phase, sun=scene["sun"], planets=planets,
                star_stats=stats, milky_way=mw_stats, buildings=len(skyline), sky_state=st,
                limit_mag=dict(z=lz, h=lh), out_of_view=out_of_view,
                planet_markers=planet_markers,
                focus=dict(visible=[n for n, _x, _y, v, _k in focus_labels if v],
                           position_only=[n for n, _x, _y, v, _k in focus_labels if not v]),
                occl=occl, focus_labels=focus_labels, labels=labels, satellite_px=sat_pts,
                sat_label_boxes=[{"x0": b[0], "y0": b[1], "x1": b[2], "y1": b[3]} for b in sat_boxes],
                label_boxes=label_boxes)
    return buf.getvalue(), info


def _in_focus(name, want):
    """依頼表示（show）の一致判定。完全一致のほか前方一致・部分一致も許す（例: M31）。"""
    return want is None or any(w == name or name.startswith(w) or w in name for w in want)


def _named_stars():
    from .sky_overlay import _BRIGHT_STARS
    return _BRIGHT_STARS


def _nearest(cat, rah, decd):
    """星表から (rah, decd) に最も近い星の添字（0.5° 以内に無ければ None）。

    RA は 0h/24h をまたぐので、差を [-12h, 12h) に畳んでから測る（畳まないと
    0h 付近の星が 24h 側の候補と一致せず、黙って図から消える）。
    """
    dra = ((cat["ra_deg"] / 15.0 - rah + 12.0) % 24.0) - 12.0
    d = (dra * 15.0 * math.cos(math.radians(decd))) ** 2 + (cat["dec_deg"] - decd) ** 2
    i = int(np.argmin(d))
    return i if d[i] < 0.5 ** 2 else None


def sky_ground(place=None, lat=None, lon=None, when=None, span=360.0, az0=0.0,
               lp="suburb", show=None):
    """地上から見上げた星空のパノラマ（正距円筒・方位-高度）を返す。

    例:「東京の空を地上から見上げた図」「今見える惑星と人工衛星」「昼の空の惑星の位置」
    恒星は Hipparcos 実星表（Vmag<8.5）を Skyfield で計算、天の川は銀経・銀緯から描画、
    人工衛星は CelesTrak TLE + SGP4（すべて認証不要）。

    Args:
        place: 観測地（例 "東京","大阪","new york"）。lat/lon 指定時は無視。省略時は東京。
        lat: 観測地の緯度。lon と併用時は place より優先。
        lon: 観測地の経度。
        when: 観測時刻 ISO8601（例 "2026-10-10T12:00:00Z"）。省略時は現在時刻。
        span: 横方向の視野（度, 30〜360）。360 で全天。
        az0: 左端の方位（度）。span=180, az0=225 なら南西→北東。
        lp: 光害の程度 "city"（都心）/ "suburb"（郊外, 既定）/ "dark"（山間・離島）。
            未対応の値は既定（郊外）に落とし、その旨を本文に明示する。
        show: 依頼表示する天体名（カンマ区切り。例 "木星,ベガ,M31"）。省略時は全部。
            指定した天体だけをマーカー＋名札で強調し、指定外の天体（月・太陽を含む）は
            小さな点だけを描く。地平線上でも視野（span/az0）の外にある天体は描かず、
            本文に「この視野の外」として列挙する（図に無いものを「見えている」と
            書かないため）。
    """
    from .name_common import ResolverUnavailable
    from .places import resolve_place as _resolve_place
    from .sky_overlay import _SAT_CATALOG as _sat_catalog
    span = as_float(span, 360.0, 30.0, 360.0) or 360.0
    az0 = as_float(az0, 0.0, -360.0, 360.0) or 0.0
    focus = [f.strip() for f in str(show).split(",") if f.strip()] if show else None
    lpinfo = _set_lp(lp)
    lp_unknown = not _lp_is_known(lp)

    try:
        ll = _resolve_place(place, lat, lon)
    except ResolverUnavailable as ex:
        return CallToolResult(
            content=[TextContent(type="text",
                                 text="観測地 '{}' を解決できませんでした（地名解決サービスに接続できません: {}）"
                                      "。時間をおくか lat/lon を指定してください。".format(place, str(ex)[:120]))],
            structuredContent={"error": "resolver_unavailable", "place": str(place)})
    if ll is None and (lat is not None or lon is not None):
        return CallToolResult(
            content=[TextContent(type="text",
                                 text="lat（-90〜90）と lon（-180〜180）は数値（度）で指定してください。")],
            structuredContent={"error": "invalid coordinates", "lat": str(lat), "lon": str(lon)})
    if ll is None:
        # 地名を指定されたのに解決できなかった → 東京で代用しない
        if place:
            return CallToolResult(
                content=[TextContent(type="text",
                                     text="観測地 '{}' を解決できませんでした。地名を変えるか lat/lon を数値で指定してください。"
                                          .format(place))],
                structuredContent={"error": "place not resolved", "place": str(place)})
        ll = (35.68, 139.69)                                     # 東京（既定）
    when_utc = _parse_when(when)
    if when_utc == "bad":
        return CallToolResult(
            content=[TextContent(type="text",
                                 text="when は ISO8601（例 2026-10-10T12:00:00Z）で指定してください。")],
            structuredContent={"error": "bad when", "when": str(when)})
    _ph_err = ephemeris_range_error(when_utc)
    if _ph_err:
        return CallToolResult(
            content=[TextContent(type="text", text=_ph_err)],
            structuredContent={"error": "ephemeris_range", "when": str(when),
                               "supported": [EPH_MIN_UTC.strftime("%Y-%m-%d"),
                                             EPH_MAX_UTC.strftime("%Y-%m-%d")]})
    lat_v, lon_v = float(ll[0]), float(ll[1])

    cat = _star_catalog()
    try:
        ts, eph = _load_ephemeris()
    except EphemerisUnavailable as e:
        return _ephemeris_error_result(e)
    from skyfield.api import Star, wgs84
    from skyfield import almanac
    t = ts.utc(*when_utc)
    topos = wgs84.latlon(lat_v, lon_v)
    where = (eph["earth"] + topos).at(t)
    try:
        app = where.observe(Star(ra_hours=cat["ra_deg"] / 15.0, dec_degrees=cat["dec_deg"])).apparent()
        star_alt, star_az, _ = app.altaz()
        star_alt, star_az = star_alt.degrees, star_az.degrees
    except Exception as e:
        return CallToolResult(
            content=[TextContent(type="text", text="恒星位置の計算に失敗しました: " + error_brief(e))],
            structuredContent={"error": str(e)[:200]})

    pl = {}
    for nm, key in (("太陽", "sun"), ("月", "moon"), ("水星", "mercury"), ("金星", "venus"),
                    ("火星", "mars"), ("木星", "jupiter barycenter"),
                    ("土星", "saturn barycenter"), ("天王星", "uranus barycenter"),
                    ("海王星", "neptune barycenter")):
        p = where.observe(eph[key]).apparent()
        a, z, _ = p.altaz()
        pl[nm] = dict(alt=float(a.degrees), az=float(z.degrees))
        if nm == "月":
            pl[nm]["dist_km"] = float(p.distance().km)
            pl[nm]["illum"] = float(almanac.fraction_illuminated(eph, "moon", t))
    sun = _sun_state(eph, ts, t, lat_v, lon_v)
    sats, sat_errors, tle_sources = _satellites(ts, eph, t, lat_v, lon_v)
    dso_a, dso_z = dso_altaz(ts, eph, when_utc, lat_v, lon_v)
    tstr = t.utc_strftime("%Y-%m-%d %H:%M UTC")

    sky_h = int(min(1000, 3400 * 90.0 / max(30.0, span)))
    scene = dict(catalog=cat, star_alt=star_alt, star_az=star_az, planets=pl, sun=sun,
                 satellites=sats, dso_alt=dso_a, dso_az=dso_z, lat=lat_v, lon=lon_v,
                 t=t, when_utc=when_utc)
    try:
        img_bytes, info = render(scene, span=span, az0=az0, sky_h=sky_h, focus=focus,
                                 lp=lpinfo)
    except Exception as e:
        return CallToolResult(
            content=[TextContent(type="text", text="画像生成に失敗しました: {}".format(error_brief(e)))],
            structuredContent={"error": str(e)[:200]})

    out_path = save_output(img_bytes, "sky_map_with_satellites", "jpg")
    verify = _ground_verify(img_bytes, sats, span, az0, sky_h, info["header"], info["occl"],
                            sat_pts=info.get("satellite_px"))
    phase = info["phase"]

    lines = [media_link_line("星空マップ・地上視点パノラマ", path=out_path, kind="figure"),
             "🗺️ **{} の空（地上視点・{}）**".format(tstr, phase),
             "場所: 緯度 {:.2f}° 経度 {:.2f}° ／ 視野 {:.0f}°×90°（左端 方位 {:.0f}°）".format(
                 lat_v, lon_v, span, az0 % 360),
             "**時間帯**: {}（太陽高度 {:.1f}°・方位 {:.0f}°）".format(phase, sun["alt"], sun["az"]),
             "**恒星**: {}（{:,} 星／地平線上 {:,} 星／この視野に {:,} 星を描画）".format(
                 cat["source"], info["star_stats"]["stars_total"], info["star_stats"]["stars_up"],
                 info["star_stats"]["stars_drawn"]),
             ""]
    vis_pl = [n for n, v in info["planets"].items() if v["visible"]]
    pos_pl = [n for n, v in info["planets"].items() if not v["visible"]]
    lines.append("**見えている天体**: " + (", ".join(vis_pl) if vis_pl else "なし"))
    if info["focus"]["visible"]:
        lines.append("**見えている主要恒星・銀河**: " + ", ".join(info["focus"]["visible"]))
    if pos_pl or info["focus"]["position_only"]:
        lines.append("**今は見えないが見える位置（○）**: "
                     + ", ".join(pos_pl + info["focus"]["position_only"]))
    if info["out_of_view"]:
        lines.append("**地平線上だがこの視野の外（図には描かれない）**: "
                     + ", ".join(info["out_of_view"]))
    if focus:
        cand = ([nm for nm in _PLANET_ORDER if nm in pl]
                + [nm for nm, _rah, _decd in _named_stars()] + [d[0] for d in _DSO])
        if not any(_in_focus(nm, focus) for nm in cand):
            lines.append("⚠️ show={} に一致する天体がありません（名前を確認してください）".format(show))
    if lp_unknown:
        lines.append("⚠️ lp={} は未対応の値です（city / suburb / dark のいずれか）。"
                     "「{}」で描画しました".format(lp, lpinfo["name"]))
    W_img = len(info["occl"])
    in_frame = [nm for nm, s in sats.items()
                if _in_frame(_frame_x(s["az"], span, az0, W_img), W_img)]
    off_frame = [nm for nm in sats if nm not in in_frame]
    if in_frame:
        sat_line = ", ".join(in_frame)
    elif sats:
        sat_line = "なし（視野外のみ）"
    elif len(sat_errors) >= len(_sat_catalog):
        # 全機 TLE 未取得。「地平線下」と書くと嘘になる（実測: ひまわり9号 が仰角48°でも
        # 代替源の一時的な 508 で取得できず、本文が地平線下と言い切っていた）
        sat_line = "なし（TLE を取得できなかったため位置を計算できません）"
    else:
        sat_line = "なし(地平線下)"
    lines.append("**見えている人工衛星**: " + sat_line)
    for nm in in_frame:
        lines.append("- {}: 方位 {:.0f}° 仰角 {:.0f}°".format(nm, sats[nm]["az"], sats[nm]["alt"]))
    for nm in off_frame:
        lines.append("- {}: 方位 {:.0f}° 仰角 {:.0f}°（この視野の方位に入らないため図には描かれない）"
                     .format(nm, sats[nm]["az"], sats[nm]["alt"]))
    for nm, msg in sat_errors.items():
        lines.append("- ⚠️ {}: 位置を計算できませんでした（{}）".format(nm, msg))
    mw_info = info["milky_way"]
    if mw_info and mw_info.get("b_center_mean", 0.0) > 0.002:
        lines.append("- 天の川: 銀河面の帯を描画（{:.0f}°×90° の視野内）".format(span))
    elif mw_info:
        lines.append("- 天の川: 銀河面（銀緯 0°）はこの視野の外にあるため帯は描かれていない")
    elif info["star_stats"]["stars_drawn"]:
        lines.append("- 天の川: この時間帯は太陽が高く、銀河面の位置のみ破線で表示")

    fig = figure_payload(
        kind="sky_view",
        title="{} の空（地上視点・惑星と人工衛星）".format(tstr),
        view=view_spec("local_sky", "altaz",
                       "観測地から見上げた空（方位-高度の正距円筒）に恒星・惑星・天の川・人工衛星を重ねた図",
                       why="地上から見上げた見え方（方位と高度）をそのまま示す投影だから"),
        primary=primary_spec("地球", "observer",
                             note="観測地から見た空の図。地球や軌道の形は描いていない"),
        scale=scale_spec("linear", to_scale=True, unit="deg",
                         exaggerated=["惑星・人工衛星のマーカー（実寸ではない）",
                                      "月の円盤（実際の視直径より大きい）"]),
        markers=(info["planet_markers"]
                 + [{"id": nm, "label": nm, "kind": "satellite", "color": "#ff3b30",
                     "az_deg": round(v["az"], 1), "alt_deg": round(v["alt"], 1),
                     "in_frame": nm in in_frame}
                    for nm, v in list(sats.items())[:8]]),
        notes=figure_notes(extra=[
            "この図は観測地の空（方位・高度）の見かけの位置。地平線より下の天体は描かれない。"
            "視野は方位 {:.0f}°〜{:.0f}° で、地平線上でもこの範囲外の天体は描かれていない{}".format(
                az0 % 360, (az0 + span) % 360,
                "（{}）".format("、".join(info["out_of_view"])) if info["out_of_view"] else ""),
            "恒星は{}の実測位置。等級・色（B-V）・大気減光を反映し、淡い星ほど減光している".format(
                cat["source"]),
            "時間帯は太陽高度で決まる（現在 {}・高度 {:.1f}°）。昼や薄明は空が明るく、見えない天体は"
            "○の輪郭で位置だけを示す".format(phase, sun["alt"]),
            "天の川は銀経・銀緯から面輝度を近似した描画（実写ではない）。"
            "昼・薄明は銀河面を破線で示す",
            ("月は位相（照度 {:.0f}%）と距離を反映し、明るい側が太陽の方向を向く。"
             "円盤は実際の視直径より大きい（マーカーとしての誇張）".format(
                 float(pl["月"].get("illum", 0.0)) * 100)
             if "月" in info["planets"] else
             "この時刻の月は地平線下（またはこの視野の外）なので図には描かれていない"),
            "惑星の代表等級は固定値の近似（実際の等級変動は反映しない）",
            ("人工衛星は最新TLEをSGP4で伝播したその時刻の位置（予報ではない）。"
             "低軌道衛星 {} の可視区間（前後{}分・{}分刻み）を破線で描く".format(
                 ", ".join(k for k, v in sats.items() if v.get("trail")),
                 TRAIL_MINUTES, TRAIL_STEP_MIN)
             if any(v.get("trail") for v in sats.values()) else
             "人工衛星は最新TLEをSGP4で伝播したその時刻の位置（予報ではない）。"
             "軌道予測の破線を描ける低軌道衛星がこの時刻は地平線上にないため、破線は描かれていない"
             "（静止衛星は動かないので破線を描かない）"),
            "街並みは手続き生成（実際の都市景観ではない）。建物が低空の天体を隠す",
            "光害の設定: {}（限界等級 {:.1f}〜{:.1f} 等）".format(lpinfo["name"], lh_of(info, "h"),
                                                                  lh_of(info, "z")),
        ]),
        caption="{:.2f}°N {:.2f}°E の {}（{}）の空。惑星: {}{} ／ 人工衛星: {}".format(
            lat_v, lon_v, tstr, phase,
            ", ".join(info["planets"]) or "なし",
            ("（視野外: {}）".format(", ".join(info["out_of_view"]))
             if info["out_of_view"] else ""),
            ", ".join("{}（視野外）".format(nm) if nm in off_frame else nm
                      for nm in sats) or "なし"),
        verify=verify,
    )
    lines.append("")
    lines.append(figure_text_block(fig))
    lines.append("画像は上に表示（base64 JPEG）。出典: JPL de421 + Skyfield ／ {} ／ {}".format(
        cat["source"], _tle_source_summary(tle_sources)))
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines)),
                 ImageContent(type="image", data=base64.b64encode(img_bytes).decode("ascii"),
                              mimeType="image/jpeg",
                              altText="地上から見上げた空（正距円筒）に恒星・惑星・天の川・人工衛星を重ねた図")],
        structuredContent={"time_utc": tstr, "lat": lat_v, "lon": lon_v, "span": span, "az0": az0,
                           "engine": "ground (Pillow, 地上視点パノラマ)", "phase": phase,
                           "sun": {k: (round(v, 1) if k != "rising" else v) for k, v in sun.items()},
                           "planets": info["planets"], "stars": info["focus"],
                           "star_catalog": {"source": cat["source"], "stars": info["star_stats"]["stars_total"],
                                            "fallback": bool(cat.get("fallback")),
                                            "drawn": info["star_stats"]["stars_drawn"]},
                           "satellites": sats, "satellite_errors": sat_errors,
                           "milky_way": info["milky_way"], "light_pollution": lpinfo,
                           "out_of_view": info["out_of_view"],
                           "limit_mag": info["limit_mag"],
                           "figure": fig, "image_path": out_path, "tle_sources": tle_sources,
                           "source": "JPL de421+Skyfield / {} / {}".format(
                               cat["source"], _tle_source_summary(tle_sources))})


def lh_of(info, which):
    """図の注記用に、実際に使った限界等級（天頂/地平線）を返す。

    render が実効値（光害モードと空の明るさの小さい方）を `limit_mag` に入れる。
    無い場合は旧 info 互換として sky_state から読む（グローバル LP は参照しない）。
    """
    key = "z" if which == "z" else "h"
    lim = (info.get("limit_mag") or {}).get(key)
    if lim is None:
        lim = (info.get("sky_state") or {}).get("lim_z" if key == "z" else "lim_h", 0.0)
    return float(lim)

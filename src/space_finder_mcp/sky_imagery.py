"""外部実画像サーベイ切り出し & 太陽画像取得（CDS HiPS2FITS / Helioviewer API v2）。

どちらも認証不要（2026-12 実測 200 OK）:
- `hips2fits`: CDS HiPS2FITS（`alasky.cds.unistra.fr/hips-image-services/hips2fits`）
  DSS2 / 2MASS / AllWISE / SDSS / PanSTARRS 等の全天サーベイから任意座標・画角を切り出す。
- `helioviewer`: Helioviewer API v2（`api.helioviewer.org/v2/takeScreenshot/`）
  SDO/AIA・SOHO/LASCO・GOES/CCOR-1 等の太陽・コロナグラフ画像を返す。

メディアリンク契約（README §メディアのリンク）に準拠し、画像ブロックより前に
`img_common.media_link_line()` のリンク行を配置し、`save_output()` の保存先を
`structuredContent.image_path` に入れる。
"""
from __future__ import annotations

import base64
import datetime as _dt
from typing import Optional

import requests
from mcp.types import CallToolResult, ImageContent, TextContent

from .cache import TTL_SHORT, is_error_result, ttl_cache
from .img_common import media_link_line, save_output
from .input_utils import as_float, as_int, error_brief
from .name_common import resolve_object

HIPS_URL = "https://alasky.cds.unistra.fr/hips-image-services/hips2fits"
HV_URL = "https://api.helioviewer.org/v2/takeScreenshot/"
UA = {"User-Agent": "space-finder-mcp/0.71 (MCP; Sky Imagery)", "Accept": "image/*,*/*"}

# 定番 HiPS サーベイ別名
HIPS_PRESETS = {
    "dss2": "CDS/P/DSS2/color",
    "2mass": "CDS/P/2MASS/color",
    "allwise": "CDS/P/allWISE/color",
    "sdss": "CDS/P/SDSS9/color",
    "galex": "CDS/P/GALEXGR6/AIS/color",
    "panstarrs": "CDS/P/PanSTARRS/DR1/color-z-zg-g",
}

# Helioviewer 代表 sourceId（2026-12 実測）
HV_PRESETS = {
    "aia171": (10, "SDO/AIA 171Å（コロナ・極端紫外線）"),
    "aia193": (11, "SDO/AIA 193Å（コロナホール・高温プラズマ）"),
    "aia304": (13, "SDO/AIA 304Å（彩層・プロミネンス）"),
    "aia131": (9, "SDO/AIA 131Å（フレア高温領域）"),
    "aia211": (12, "SDO/AIA 211Å（活動領域）"),
    "hmi": (19, "SDO/HMI 磁気図"),
    "lasco_c2": (4, "SOHO/LASCO C2 コロナグラフ"),
    "lasco_c3": (5, "SOHO/LASCO C3 コロナグラフ"),
    "ccor1": (132, "GOES/CCOR-1 コロナグラフ"),
}


def _fetch_hips(
    target: Optional[str],
    ra: Optional[float],
    dec: Optional[float],
    fov_deg: float,
    survey: str,
    size: int,
) -> CallToolResult:
    ra_v = as_float(ra, None, 0.0, 360.0) if ra is not None else None
    dec_v = as_float(dec, None, -90.0, 90.0) if dec is not None else None
    resolved_label = ""
    if (ra_v is None or dec_v is None) and target:
        try:
            hit = resolve_object(str(target).strip())
        except Exception as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"天体名 '{target}' の解決中に通信エラー: {error_brief(e)}")],
                structuredContent={"error": "resolver_unavailable", "target": str(target)},
            )
        if not hit:
            return CallToolResult(
                content=[TextContent(type="text", text=f"天体名 '{target}' の座標を解決できませんでした。ra/dec を指定してください。")],
                structuredContent={"error": "name unresolved", "target": str(target)},
            )
        ra_v, dec_v = float(hit["ra_deg"]), float(hit["dec_deg"])
        resolved_label = str(hit.get("matched_name") or target)
    if ra_v is None or dec_v is None:
        return CallToolResult(
            content=[TextContent(type="text", text="target または ra/dec を指定してください（例: ra=10.6847, dec=41.2687）。")],
            structuredContent={"error": "missing coordinates", "source": "hips2fits"},
        )
    s_raw = str(survey or "dss2").strip()
    hips_id = HIPS_PRESETS.get(s_raw.lower(), s_raw)
    params = {
        "hips": hips_id,
        "width": size,
        "height": size,
        "fov": fov_deg,
        "projection": "TAN",
        "ra": round(ra_v, 6),
        "dec": round(dec_v, 6),
        "format": "jpg",
    }
    try:
        r = requests.get(HIPS_URL, params=params, headers=UA, timeout=(10, 30))
        r.raise_for_status()
        data = r.content
        if len(data) < 200 or not (r.headers.get("Content-Type", "").startswith("image/")):
            return CallToolResult(
                content=[TextContent(type="text", text=f"HiPS2FITS が画像データを返しませんでした（{hips_id}）。")],
                structuredContent={"error": "invalid image response", "source": "hips2fits", "hips": hips_id},
            )
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"CDS HiPS2FITS への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "hips2fits", "hips": hips_id},
        )
    out_path = save_output(data, "sky_image_fetch", "jpg")
    subj = f"{resolved_label or f'RA {ra_v:.3f} Dec {dec_v:+.3f}'} のサーベイ画像（{hips_id}）"
    link_line = media_link_line(subj, path=out_path, url=r.url if not out_path else None, kind="figure")
    lines = [
        link_line,
        "",
        f"🌌 **CDS HiPS2FITS サーベイ切り出し**: {resolved_label or '-'}",
        f"座標: RA {ra_v:.4f}°, Dec {dec_v:+.4f}° ／ 画角: {fov_deg}° ／ サーベイ: `{hips_id}` ／ サイズ: {size}×{size}px",
        "※ 外部アーカイブの実画像切り出しです（モード図ではありません）。",
        "出典: CDS HiPS2FITS (https://alasky.cds.unistra.fr/hips-image-services/hips2fits)",
    ]
    return CallToolResult(
        content=[
            TextContent(type="text", text="\n".join(lines)),
            ImageContent(
                type="image",
                data=base64.b64encode(data).decode("ascii"),
                mimeType="image/jpeg",
            ),
        ],
        structuredContent={
            "schema": "sky_imagery/1",
            "source": "hips2fits",
            "hips": hips_id,
            "target": resolved_label or None,
            "ra_deg": ra_v,
            "dec_deg": dec_v,
            "fov_deg": fov_deg,
            "size_px": [size, size],
            "image_path": out_path,
            "image_url": r.url,
            "image_semantics": "image_product",
        },
    )


def _fetch_helioviewer(layer: str, date: Optional[str], size: int, image_scale: float) -> CallToolResult:
    lkey = str(layer or "aia171").strip().lower()
    if lkey in HV_PRESETS:
        sid, desc = HV_PRESETS[lkey]
    else:
        sid = as_int(lkey, 10, 1, 999)
        desc = f"Helioviewer sourceId={sid}"
    dt_s = str(date or "").strip()
    if not dt_s:
        dt_s = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif len(dt_s) == 10 and dt_s[4] == "-" and dt_s[7] == "-":
        dt_s += "T00:00:00Z"
    params = {
        "date": dt_s,
        "imageScale": image_scale,
        "layers": f"[{sid},1,100]",
        "x0": 0,
        "y0": 0,
        "width": size,
        "height": size,
        "display": "true",
    }
    try:
        r = requests.get(HV_URL, params=params, headers=UA, timeout=(10, 30))
        r.raise_for_status()
        data = r.content
        if len(data) < 200 or not (r.headers.get("Content-Type", "").startswith("image/")):
            return CallToolResult(
                content=[TextContent(type="text", text=f"Helioviewer が画像データを返しませんでした（sourceId={sid}）。")],
                structuredContent={"error": "invalid image response", "source": "helioviewer", "source_id": sid},
            )
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"Helioviewer API v2 への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "helioviewer", "source_id": sid},
        )
    ext = "png" if "png" in r.headers.get("Content-Type", "").lower() else "jpg"
    mime = "image/png" if ext == "png" else "image/jpeg"
    out_path = save_output(data, "sky_image_fetch", ext)
    subj = f"太陽画像 {desc}（{dt_s}）"
    link_line = media_link_line(subj, path=out_path, url=r.url if not out_path else None, kind="figure")
    lines = [
        link_line,
        "",
        f"☀️ **Helioviewer 太陽画像**: {desc}",
        f"要求時刻: {dt_s} ／ サイズ: {size}×{size}px ／ imageScale: {image_scale}\"/px",
        "出典: Helioviewer Project API v2 (https://api.helioviewer.org/v2/)",
    ]
    return CallToolResult(
        content=[
            TextContent(type="text", text="\n".join(lines)),
            ImageContent(
                type="image",
                data=base64.b64encode(data).decode("ascii"),
                mimeType=mime,
            ),
        ],
        structuredContent={
            "schema": "sky_imagery/1",
            "source": "helioviewer",
            "layer": lkey,
            "source_id": sid,
            "date": dt_s,
            "size_px": [size, size],
            "image_scale": image_scale,
            "image_path": out_path,
            "image_url": r.url,
            "image_semantics": "image_product",
        },
    )


@ttl_cache(TTL_SHORT, maxsize=64, skip_if=is_error_result)
def sky_image_fetch(
    source: str = "hips2fits",
    target: Optional[str] = None,
    ra: Optional[float] = None,
    dec: Optional[float] = None,
    fov_deg: float = 1.5,
    survey: str = "dss2",
    layer: str = "aia171",
    date: Optional[str] = None,
    size: int = 512,
    image_scale: float = 2.42,
) -> CallToolResult:
    """全天サーベイ画像切り出し（CDS HiPS2FITS）または最新太陽画像（Helioviewer v2）を取得する（認証不要）。

    例:「M31のDSS2画像」「2MASSでオリオン大星雲を切り出して」「最新の太陽SDO/AIA 171Å画像」
    回答時は先頭行のメディアリンク（🖼️）をそのまま提示してください。

    Args:
        source: "hips2fits"（既定・全天サーベイ切り出し）/ "helioviewer"（太陽・コロナグラフ画像）。
        target: 天体名（hips2fits 時。ra/dec 省略時に Sesame で解決）。
        ra: 赤経（度、0〜360）。
        dec: 赤緯（度、-90〜90）。
        fov_deg: 視野角（度、既定 1.5、0.05〜30.0）。
        survey: HiPS 別名（"dss2", "2mass", "allwise", "sdss", "galex", "panstarrs"）または HiPS ID。
        layer: Helioviewer レイヤー（"aia171", "aia193", "aia304", "aia131", "aia211", "hmi", "lasco_c2", "lasco_c3", "ccor1"）。
        date: Helioviewer 要求時刻（ISO8601 または YYYY-MM-DD、省略時は直近1時間前 UTC）。
        size: 出力画像サイズ（px、既定 512、128〜1024）。
        image_scale: Helioviewer の 1px あたり秒角（既定 2.42、0.5〜100.0）。
    """
    skey = str(source or "hips2fits").strip().lower()
    sz = as_int(size, 512, 128, 1024)
    if skey == "hips2fits":
        fov = as_float(fov_deg, 1.5, 0.05, 30.0) or 1.5
        return _fetch_hips(target, ra, dec, fov, survey, sz)
    if skey == "helioviewer":
        sc = as_float(image_scale, 2.42, 0.5, 100.0) or 2.42
        return _fetch_helioviewer(layer, date, sz, sc)
    return CallToolResult(
        content=[TextContent(type="text", text=f"未知のソース '{skey}'。指定可: hips2fits, helioviewer")],
        structuredContent={"error": "unknown source", "source": skey},
    )

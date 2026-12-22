"""CADC（カナダ天文データセンター）TAP 観測データ検索（認証不要）。

Canadian Astronomy Data Centre (CADC) はハッブル宇宙望遠鏡(HST)・ジェミニ望遠鏡・
NEOSSat 等の観測データを集約する世界規模の天文データセンター。
TAP (Table Access Protocol) で CAOM2 観測メタデータを ADQL クエリで検索できる。

パブリックメタデータは認証不要。画像・FITS ファイルのダウンロードは一部要認証。
出典: ws.cadc-ccda.hia-iha.nrc-cnrc.gc.ca/argus/sync（CADC TAP, パブリック）
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_FORECAST, ttl_cache, is_empty_result, is_error_result
from .input_utils import as_float, as_int, error_brief
from .name_common import ResolverUnavailable, resolve_object

TAP = "https://ws.cadc-ccda.hia-iha.nrc-cnrc.gc.ca/argus/sync"
UA = {"User-Agent": "space-finder-mcp/0.13 (MCP; CADC TAP)"}


def _do_query(query: str, limit: int = 10) -> tuple[Optional[list[list]], Optional[str]]:
    """ADQL クエリを実行し、CSV 行を返す。エラー時は (None, err)。"""
    q = query
    if "TOP" not in q.split("SELECT", 1)[-1][:60].upper():
        # TOP 指定がなければ追加
        q = q.replace("SELECT", f"SELECT TOP {limit}", 1)
    try:
        r = requests.post(TAP, data={
            "REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "csv",
            "QUERY": q,
        }, headers=UA, timeout=(40, 40))
        r.raise_for_status()
    except requests.RequestException as e:
        return None, f"CADC TAP 接続失敗: {error_brief(e)}"
    if "VOTABLE" in r.text[:200] or r.text.strip().startswith("<"):
        # エラー VOTable
        if "ERROR" in r.text[:300]:
            return None, "ADQL クエリエラー（列名・テーブル名を確認してください）"
        return None, "応答を解析できませんでした"
    lines = [l for l in r.text.strip().splitlines() if l.strip()]
    if not lines:
        return [], None
    rows = []
    for l in lines[1:]:
        rows.append(l.split(","))
    return rows[:limit], None


@ttl_cache(TTL_FORECAST, maxsize=64,
           skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def cadc_observations(object_name: Optional[str] = None,
                      ra: Optional[float] = None, dec: Optional[float] = None,
                      radius: float = 0.5, telescope: Optional[str] = None,
                      limit: int = 8) -> CallToolResult:
    """CADC（カナダ天文データセンター）の観測データを検索する（認証不要）。

    HST(ハッブル)・ジェミニ望遠鏡・NEOSSat 等の観測メタデータを、
    天体名または座標（ra/dec）で ADQL 検索する。

    例:「ハッブルが撮ったNGC 300」「オリオン星雲の観測データ」「ジェミニの観測一覧」
    パブリックメタデータは認証不要。画像ダウンロードは一部要認証。

    Args:
        object_name: 天体名（例 "M31", "Orion", "NGC 300", "M104", "Sombrero", "HL Tau"）。
            座標指定より優先。内蔵テーブルに無い名前は **SIMBAD/NED（Sesame）で座標解決**し、
            和名（オリオン大星雲 等）も英語名に展開して解決する（推測では検索しない）。
        ra: 赤経（度）。object_name 省略時、dec と併用。
        dec: 赤緯（度）。
        radius: 検索半径（度, 既定 0.5）。
        telescope: 望遠鏡で絞り込み（例 "HST", "Gemini-North", "TESS"）。
        limit: 返す件数（既定 8、最大 20）。
    """
    limit = as_int(limit, 8, 1, 20)
    # 天体名 -> 座標（簡易既知テーブル）
    _KNOWN = {
        "m31": (10.68, 41.27), "andromeda": (10.68, 41.27), "andromeda galaxy": (10.68, 41.27),
        "orion": (83.82, -5.39), "orion nebula": (83.82, -5.39), "m42": (83.82, -5.39),
        "crab": (83.63, 22.01), "m1": (83.63, 22.01), "crab nebula": (83.63, 22.01),
        "pleiades": (56.75, 24.12), "m45": (56.75, 24.12),
        "ngc 300": (13.72, -37.68), "ngc300": (13.72, -37.68),
        "ngc 2808": (138.01, -64.86), "ngc2808": (138.01, -64.86),
        "cartwheel": (6.06, -33.71), "cartwheel galaxy": (6.06, -33.71),
    }
    resolved = None
    if object_name:
        object_name = str(object_name).strip()
        key = object_name.lower()
        if key in _KNOWN:
            ra, dec = _KNOWN[key]
            resolved = {"input": object_name, "matched": object_name, "via": "内蔵テーブル"}
        else:
            # 内蔵テーブルに無い名前は Sesame/CDS（SIMBAD・NED 横断）で座標解決する。
            # 以前はここで即エラーにしていたため、M104 / Sombrero / HL Tau / 和名 といった
            # 自然な入力で必ず失敗していた（実測 2026-09）。
            try:
                hit = resolve_object(object_name)
            except ResolverUnavailable as e:
                return CallToolResult(
                    content=[TextContent(type="text", text=(
                        "天体名の解決サービス（Sesame/CDS）に接続できませんでした: {}\n"
                        "ra/dec（度）を直接指定するか、内蔵テーブルの星表名"
                        "（例 'M104', 'NGC 4594'）で指定してください。").format(error_brief(e)))],
                    structuredContent={"error": "resolver_unavailable", "object": object_name},
                )
            if hit:
                ra, dec = hit["ra_deg"], hit["dec_deg"]
                object_name = hit["input_name"]
                resolved = {"input": hit["input_name"], "matched": hit["matched_name"],
                            "via": hit["resolver"], "otype": hit.get("otype"),
                            "ra_deg": ra, "dec_deg": dec,
                            "other_resolvers": [p["resolver"] for p in hit["all_positions"][1:]],
                            "resolver_spread_deg": hit.get("resolver_spread_deg")}
            else:
                return CallToolResult(
                    content=[TextContent(type="text", text=(
                        f"天体 '{object_name}' の座標を解決できませんでした"
                        "（内蔵テーブル → SIMBAD/NED(Sesame) の順で試行）。\n"
                        "英語の星表名（例 'M104', 'NGC 4594', 'HL Tau'）で指定するか、"
                        "ra/dec（度）を直接指定してください。"))],
                    structuredContent={"error": "unresolved object", "object": object_name,
                                       "note": "内蔵テーブル → Sesame（SIMBAD/NED）でも解決できませんでした"},
                )
    elif ra is None or dec is None:
        return CallToolResult(
            content=[TextContent(type="text", text="object_name か、ra(赤経)とdec(赤緯)を指定してください。")],
            structuredContent={"error": "location required"},
        )

    # 数値は数値として検証する（文字列がそのまま ADQL に連結されると検索条件を改変できる）。
    ra_f = as_float(ra, None)
    dec_f = as_float(dec, None)
    radius_f = as_float(radius, None) if radius is not None else 0.5
    if ra is not None and (ra_f is None or not (-360.0 <= ra_f <= 360.0)):
        return CallToolResult(
            content=[TextContent(type="text", text="ra は数値（度、-360〜360）で指定してください。")],
            structuredContent={"error": "invalid ra", "ra": str(ra)})
    if dec is not None and (dec_f is None or not (-90.0 <= dec_f <= 90.0)):
        return CallToolResult(
            content=[TextContent(type="text", text="dec は数値（度、-90〜90）で指定してください。")],
            structuredContent={"error": "invalid dec", "dec": str(dec)})
    if radius_f is None or not (0.0 < radius_f <= 30.0):
        return CallToolResult(
            content=[TextContent(type="text", text="radius は数値（度、0 より大きく 30 以下）で指定してください。")],
            structuredContent={"error": "invalid radius", "radius": str(radius)})
    if ra_f is not None:
        ra = ra_f
    if dec_f is not None:
        dec = dec_f
    radius = float(radius_f)
    # ADQL クエリ構築（位置列は caom2.Plane にあるため JOIN が必要）
    tel_cond = ""
    if telescope:
        _tel = str(telescope).replace("'", "").replace("%", "").replace("_", "")
        tel_cond = f" AND UPPER(o.telescope_name) LIKE '%{_tel.upper()}%'"

    query = (
        f"SELECT TOP {limit} o.obsID, o.observationID, o.telescope_name, "
        f"o.instrument_name, o.target_name, o.type "
        f"FROM caom2.Observation o JOIN caom2.Plane p ON o.obsID=p.obsID "
        f"WHERE INTERSECTS(p.position_bounds, CIRCLE('ICRS', {ra}, {dec}, {radius})) = 1{tel_cond}"
    )
    rows, err = _do_query(query, limit)
    if err:
        return CallToolResult(
            content=[TextContent(type="text", text=f"CADC 検索に失敗しました: {error_brief(err)}")],
            structuredContent={"error": err, "source": "cadc TAP"},
        )
    if rows is None:
        return CallToolResult(content=[TextContent(type="text", text=f"CADC 検索エラー: {error_brief(err)}")], structuredContent={"error": err})
    if not rows:
        target = object_name or f"RA {ra}° Dec {dec}° (r={radius}°)"
        return CallToolResult(
            content=[TextContent(type="text", text=f"指定位置に観測データが見つかりませんでした（{target}）。")],
            structuredContent={"object": object_name, "ra": ra, "dec": dec, "radius": radius, "total": 0, "results": []},
        )
    lines = [f"🔭 CADC 観測データ（{'天体' if object_name else f'RA {ra}° Dec {dec}° r={radius}°'}）: {len(rows)} 件"]
    if resolved:
        lines.append("ℹ️ 名前解決: 「{}」→ {}（{}） RA {:.4f}° Dec {:.4f}°{}".format(
            resolved["input"], resolved["matched"], resolved["via"], ra, dec,
            "　※他の解決: " + ", ".join(resolved["other_resolvers"])
            if resolved.get("other_resolvers") else ""))
    records = []
    for i, r in enumerate(rows, 1):
        # CSV は列順: obsID, observationID, telescope, instrument, target, type, date
        rec = {"obsID": r[0] if len(r) > 0 else "", "observationID": r[1] if len(r) > 1 else "",
               "telescope": r[2] if len(r) > 2 else "", "instrument": r[3] if len(r) > 3 else "",
               "target": r[4] if len(r) > 4 else "", "obs_type": r[5] if len(r) > 5 else "",
               "date": r[6] if len(r) > 6 else ""}
        records.append(rec)
        lines.append(f"{i}. **{rec['target'] or '?'}**（{rec['telescope']} / {rec['instrument']}）")
        lines.append(f"   {rec['observationID']}  {rec['date'][:10]}  [{rec['obs_type']}]")
    lines.append("出典: ws.cadc-ccda.hia-iha.nrc-cnrc.gc.ca（CADC TAP, パブリックメタデータ）／ 画像DLは一部要認証。")
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"object": object_name, "ra": ra, "dec": dec, "radius": radius,
                           "name_resolution": resolved,
                           "shown": len(records), "results": records},
    )

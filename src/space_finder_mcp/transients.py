"""過渡天体アラートブローカー（ANTARES / ALeRCE）統合クライアント（認証不要）。

ZTF（および今後の Rubin/LSST 世界公開ストリーム）の光学過渡天体・ML 分類・
光度曲線メタデータを 1 ツールで横断取得する。

2026-12 実測:
- **ANTARES** (NOIRLab): `https://api.antares.noirlab.edu/v1/loci`（200 OK・596ms）
  個別取得 `/v1/loci/{locus_id}` も 200 OK（光度曲線 CSV 内包）。
- **ALeRCE**: `https://api.alerce.online/ztf/v1/objects/`（200 OK・1,581ms）
  クラス分類フィルタ（`classifier="lc_classifier"`, `class="SNIa"` 等）・個別 `/objects/{oid}` 完備。
- `Fink` は本環境で ConnectTimeout のため既定経路には含めない。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_SHORT, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_object

ANTARES_API = "https://api.antares.noirlab.edu/v1"
ALERCE_API = "https://api.alerce.online/ztf/v1"
UA = {"User-Agent": "space-finder-mcp/0.68 (MCP; Transients)", "Accept": "application/json"}


def _fetch_antares(object_id: Optional[str], limit: int) -> tuple[list[dict], Optional[dict]]:
    if object_id:
        r = requests.get(f"{ANTARES_API}/loci/{object_id}", headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r).get("data") or {}
        if not isinstance(d, dict):
            return [], None
        at = d.get("attributes") or {}
        props = at.get("properties") or {}
        item = {
            "source": "antares",
            "id": d.get("id") or object_id,
            "ztf_id": props.get("ztf_object_id"),
            "ra": at.get("ra"),
            "dec": at.get("dec"),
            "tags": as_list(at.get("tags")),
            "catalogs": as_list(at.get("catalogs")),
            "newest_mag": props.get("newest_alert_magnitude"),
            "newest_mjd": props.get("newest_alert_observation_time"),
            "brightest_mag": props.get("brightest_alert_magnitude"),
            "lightcurve_rows": max(0, len((at.get("lightcurve") or "").splitlines()) - 1),
        }
        return [item], item
    r = requests.get(f"{ANTARES_API}/loci", params={"page[limit]": limit}, headers=UA, timeout=(10, 25))
    r.raise_for_status()
    out = []
    for d in as_list(json_object(r).get("data")):
        if not isinstance(d, dict):
            continue
        at = d.get("attributes") or {}
        props = at.get("properties") or {}
        out.append({
            "source": "antares",
            "id": d.get("id") or "",
            "ztf_id": props.get("ztf_object_id"),
            "ra": at.get("ra"),
            "dec": at.get("dec"),
            "tags": as_list(at.get("tags")),
            "newest_mag": props.get("newest_alert_magnitude"),
            "newest_mjd": props.get("newest_alert_observation_time"),
        })
    return out, None


def _fetch_alerce(object_id: Optional[str], obj_class: Optional[str], limit: int) -> tuple[list[dict], Optional[dict]]:
    if object_id:
        r = requests.get(f"{ALERCE_API}/objects/{object_id}", headers=UA, timeout=(12, 30))
        r.raise_for_status()
        it = json_object(r)
        if not it.get("oid"):
            return [], None
        item = {
            "source": "alerce",
            "id": it.get("oid"),
            "ra": it.get("meanra"),
            "dec": it.get("meandec"),
            "ndet": it.get("ndet"),
            "first_mjd": it.get("firstmjd"),
            "last_mjd": it.get("lastmjd"),
            "class": it.get("class"),
            "probability": it.get("probability"),
            "classifier": it.get("classifier"),
            "stellar": it.get("stellar"),
        }
        return [item], item
    params: dict = {"page_size": limit, "order_by": "lastmjd", "order_mode": "DESC"}
    if obj_class:
        params["classifier"] = "lc_classifier"
        params["class"] = obj_class
    r = requests.get(f"{ALERCE_API}/objects/", params=params, headers=UA, timeout=(12, 30))
    r.raise_for_status()
    out = []
    for it in as_list(json_object(r).get("items")):
        if not isinstance(it, dict):
            continue
        out.append({
            "source": "alerce",
            "id": it.get("oid") or "",
            "ra": it.get("meanra"),
            "dec": it.get("meandec"),
            "ndet": it.get("ndet"),
            "last_mjd": it.get("lastmjd"),
            "class": it.get("class"),
            "probability": it.get("probability"),
            "classifier": it.get("classifier"),
        })
    return out, None


@ttl_cache(TTL_SHORT, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def transient_alerts(
    broker: str = "alerce",
    object_id: Optional[str] = None,
    obj_class: Optional[str] = None,
    limit: int = 10,
) -> CallToolResult:
    """ZTF / Rubin 系の過渡天体アラート・ML 分類を取得する（ALeRCE / ANTARES・認証不要）。

    例:「最新の超新星候補（SNIa）」「ZTF26ackmrgn の詳細」「ANTARES の最新過渡天体」
    GCN Circulars（速報文書）とは別層の、実測アラート・分類・検出回数データを返します。

    Args:
        broker: "alerce"（既定・クラス分類に強い）/ "antares"（NOIRLab・カタログ突合に強い）。
        object_id: 個別ID（例 ALeRCE: "ZTF26ackmrgn", ANTARES: "ANT2021y65ce"）。
        obj_class: ML 分類クラス（ALeRCE のみ。例 "SNIa", "SNII", "AGN", "RRL", "EB", "CV/Nova"）。
        limit: 返す件数（既定 10、最大 30）。
    """
    bkey = str(broker or "alerce").strip().lower()
    if bkey not in ("alerce", "antares"):
        return CallToolResult(
            content=[TextContent(type="text", text=f"未知のブローカー '{bkey}'。指定可: alerce, antares")],
            structuredContent={"error": "unknown broker", "broker": bkey},
        )
    lim = as_int(limit, 10, 1, 30)
    oid = str(object_id or "").strip() or None
    ocls = str(obj_class or "").strip() or None

    try:
        if bkey == "antares":
            items, detail = _fetch_antares(oid, lim)
            src_label = "NOIRLab ANTARES"
            credit = "ANTARES Alert Broker (https://antares.noirlab.edu)"
        else:
            items, detail = _fetch_alerce(oid, ocls, lim)
            src_label = "ALeRCE (ZTF)"
            credit = "ALeRCE Alert Broker (https://alerce.online)"
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{bkey.upper()} ブローカーへの接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "broker": bkey},
        )

    if not items:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{src_label} で条件一致する過渡天体は 0 件でした。")],
            structuredContent={"schema": "transients/1", "broker": bkey, "shown": 0, "items": []},
        )

    if detail:
        lines = [f"✨ **{src_label} 過渡天体詳細: {detail['id']}**"]
        ra, dec = detail.get("ra"), detail.get("dec")
        if ra is not None and dec is not None:
            lines.append(f"座標: RA {float(ra):.5f}°, Dec {float(dec):+.5f}°")
        if bkey == "alerce":
            lines.append(f"検出数: {detail.get('ndet')} ／ 最終 MJD: {detail.get('last_mjd')} ／ 分類: {detail.get('class') or '-'} (p={detail.get('probability')})")
        else:
            lines.append(f"ZTF ID: {detail.get('ztf_id') or '-'} ／ 最新等級: {detail.get('newest_mag')} ／ 光度曲線行数: {detail.get('lightcurve_rows')}")
            if detail.get("tags"):
                lines.append(f"タグ: {', '.join(str(t) for t in detail['tags'][:8])}")
        lines += ["", f"出典: {credit}"]
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={"schema": "transients/1", "broker": bkey, "detail": detail, "items": items},
        )

    head = f"✨ **{src_label} 過渡天体一覧**: {len(items)} 件"
    if bkey == "alerce" and ocls:
        head += f"（クラス `{ocls}`）"
    if bkey == "alerce":
        lines = [head, "", "| OID | RA | Dec | 検出数 | 最終 MJD | 分類 (確率) |", "|---|---|---|---|---|---|"]
        for it in items:
            ra_s = f"{float(it['ra']):.4f}" if it.get("ra") is not None else "-"
            dec_s = f"{float(it['dec']):+.4f}" if it.get("dec") is not None else "-"
            cls_s = f"{it.get('class') or '-'}"
            if it.get("probability") is not None:
                cls_s += f" ({float(it['probability']):.2f})"
            lines.append(f"| {it['id']} | {ra_s} | {dec_s} | {it.get('ndet') or '-'} | {it.get('last_mjd') or '-'} | {cls_s} |")
    else:
        lines = [head, "", "| Locus ID | ZTF ID | RA | Dec | 最新等級 | MJD |", "|---|---|---|---|---|---|"]
        for it in items:
            ra_s = f"{float(it['ra']):.4f}" if it.get("ra") is not None else "-"
            dec_s = f"{float(it['dec']):+.4f}" if it.get("dec") is not None else "-"
            mag_s = f"{float(it['newest_mag']):.2f}" if it.get("newest_mag") is not None else "-"
            lines.append(f"| {it['id']} | {it.get('ztf_id') or '-'} | {ra_s} | {dec_s} | {mag_s} | {it.get('newest_mjd') or '-'} |")
    lines += ["", f"出典: {credit}"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "transients/1", "broker": bkey, "shown": len(items), "items": items},
    )

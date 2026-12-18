"""ESA Copernicus Data Space Ecosystem（欧州）STAC API。

検索・プレビューURL取得は認証不要。本サーバーは認証付きダウンロード（OAuth2
client_credentials）は行わないため、CDSE のクレデンシャルは使用しない
（ダウンロードが必要な場合は CDSE 側で取得してください）。

エンドポイント（2026-12 実測）:
- 旧 `stac.dataspace.copernicus.eu/v1` はコレクション 10 件のみで Q1 2027 廃止予定。
- 新 OpenSearch STAC `https://stac.opensearch.dataspace.copernicus.eu/v1` は
  STAC 1.1.0・`numberMatched: 784` で稼働し、`GET /collections?q=...&limit=...` と
  `POST /search`（bbox / datetime / CQL2 filter `eo:cloud_cover`）に対応。
- 旧 ID の `sentinel-3-olci` / `sentinel-3-slstr` / `sentinel-5p` は旧でも 404・新では
  403（細分化された `sentinel-5p-l2-*` 等へ移行済み）。`sentinel-2-l2a` /
  `sentinel-2-l1c` / `sentinel-1-grd` は認証不要で取得可。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, TTL_SHORT, ttl_cache, is_empty_result, is_error_result
from .stac_common import datetime_error, expand_datetime, parse_bbox, parse_cloud_cover
from .input_utils import as_int, as_list, json_object, error_brief

STAC = "https://stac.opensearch.dataspace.copernicus.eu/v1"
SOURCE_HOST = "stac.opensearch.dataspace.copernicus.eu"
UA = {"User-Agent": "space-finder-mcp/0.66 (MCP; Copernicus STAC)"}

# 認証不要で実測確認済みの定番コレクション（Sentinel-1/2）
COMMON_COLLECTIONS = {
    "sentinel-2-l2a": "Sentinel-2 光学・可視/近赤外（地表反射率）",
    "sentinel-2-l1c": "Sentinel-2 光学・可視（トップオブ大気）",
    "sentinel-1-grd": "Sentinel-1 合成開口レーダー（地表）",
}


def _fetch_collections(limit: int = 20, query: Optional[str] = None) -> tuple[list[dict], Optional[int]]:
    params: dict = {"limit": limit}
    q = str(query or "").strip()
    if q:
        params["q"] = q
    r = requests.get(f"{STAC}/collections", headers=UA, params=params, timeout=(25, 25))
    r.raise_for_status()
    data = json_object(r)
    cols = as_list(data.get("collections"))
    matched = data.get("numberMatched")
    if isinstance(matched, bool) or not isinstance(matched, int):
        matched = None
    return cols, matched


@ttl_cache(TTL_DAILY, maxsize=64,
           skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def copernicus_collections(limit: int = 20, query: Optional[str] = None) -> CallToolResult:
    """ESA Copernicus の利用可能な衛星データコレクション一覧を返す（認証不要）。

    例:「Copernicusの衛星データ」「Sentinelのコレクション」「sentinel-5 の一覧」
    content に表示用サマリ、structuredContent に JSON を返す。

    Args:
        limit: 返す件数（既定 20、最大 100）。
        query: コレクション絞り込み語（例 "sentinel-2" / "sentinel-5"）。省略時は先頭から取得。
    """
    limit = as_int(limit, 20, 1, 100)
    q = str(query or "").strip() or None
    try:
        cols, matched = _fetch_collections(limit=limit, query=q)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"Copernicus STAC への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": SOURCE_HOST},
        )
    total = matched if matched is not None else len(cols)
    shown_cols = cols[:limit]
    head = f"ESA Copernicus 衛星データコレクション"
    if q:
        head += f"（検索 '{q}'）"
    head += f"（全 {total} 件中、先頭 {len(shown_cols)} 件）:"
    lines = [head]
    for i, c in enumerate(shown_cols, 1):
        cid = c.get("id", "?")
        title = c.get("title", "") or ""
        desc = (c.get("description", "") or "")[:90]
        mark = ""
        if cid in COMMON_COLLECTIONS:
            mark = f" ★ {COMMON_COLLECTIONS[cid]}"
        lines.append(f"{i}. **{cid}** — {title}{mark}")
        if desc:
            lines.append(f"   {desc}")
    if not q:
        lines.append(
            "💡 定番 ID（認証不要・実測済）: `sentinel-2-l2a` / `sentinel-2-l1c` / `sentinel-1-grd`。"
            "他は `query=\"sentinel-5\"` 等で絞り込めます（旧 `sentinel-3-olci` / `sentinel-5p` は廃止・細分化）。"
        )
    lines.append(f"出典: {SOURCE_HOST}（CDSE 新 OpenSearch STAC v1）／ 検索は copernicus_search ツールで。")
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "total": total,
            "shown": len(shown_cols),
            "query": q,
            "source": SOURCE_HOST,
            "results": [
                {
                    "id": c.get("id"),
                    "title": c.get("title"),
                    "description": (c.get("description") or "")[:200],
                }
                for c in shown_cols
            ],
        },
    )


@ttl_cache(TTL_SHORT, maxsize=64,
           skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def copernicus_search(collection: str = "sentinel-2-l2a", bbox: Optional[str] = None,
                      datetime: Optional[str] = None, max_cloud_cover: Optional[float] = None,
                      limit: int = 5) -> CallToolResult:
    """ESA Copernicus（Sentinel ほか）の衛星画像を STAC で検索する（検索は認証不要）。

    例:「東京のSentinel-2画像」「関東の最近の衛星画像」
    content に表示用サマリ、structuredContent に JSON（id/日時/bbox/雲量/プレビューURL）を返す。
    画像のダウンロードには CDSE アカウント（OAuth2）が必要だが、検索・プレビューURL取得は無料。

    Args:
        collection: STAC コレクションID（既定 "sentinel-2-l2a"）。copernicus_collections で確認可。
        bbox: 空間範囲（"lon_min,lat_min,lon_max,lat_max"、例 東京: "139.6,35.5,139.9,35.8"）。
        datetime: 時間範囲（"YYYY-MM-DD" または "start/end"、例 "2026-01-01/2026-03-31"）。省略で最新。
                 日付のみの指定は RFC3339（T00:00:00Z）へ展開して送る（CDSE は date-only を 422/400 で拒否するため）。
        max_cloud_cover: 雲量の上限（%）（Sentinel-2 等 eo:cloud_cover を持つ場合）。
        limit: 返す件数（既定 5、最大 10）。
    """
    limit = as_int(limit, 5, 1, 10)
    collection = str(collection or "sentinel-2-l2a").strip() or "sentinel-2-l2a"
    body: dict = {"limit": limit, "collections": [collection]}
    bbox_vals, bbox_err = parse_bbox(bbox)
    if bbox_err:
        return CallToolResult(
            content=[TextContent(type="text", text=bbox_err)],
            structuredContent={"error": "bad bbox", "bbox": bbox},
        )
    if bbox_vals:
        body["bbox"] = bbox_vals
    if datetime:
        # CDSE は date-only を 422/400 で拒否する（"invalid datetime separator, expected `T`"）
        dt_exp = expand_datetime(datetime)
        if dt_exp is None:
            code, why = datetime_error(datetime)
            return CallToolResult(
                content=[TextContent(type="text", text=why)],
                structuredContent={"error": code, "datetime": str(datetime)},
            )
        body["datetime"] = dt_exp
    cloud, cloud_err = parse_cloud_cover(max_cloud_cover)
    if cloud_err:
        return CallToolResult(
            content=[TextContent(type="text", text=cloud_err)],
            structuredContent={"error": "bad max_cloud_cover", "max_cloud_cover": max_cloud_cover},
        )
    if cloud is not None:
        body["filter"] = {"op": "<=", "args": [{"property": "eo:cloud_cover"}, cloud]}
    try:
        r = requests.post(f"{STAC}/search", headers=UA, json=body, timeout=(35, 35))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        hint = ""
        resp = getattr(e, "response", None)
        code = getattr(resp, "status_code", None)
        if code in (403, 404):
            hint = "（旧 ID 廃止またはアクセス制限の可能性があります。copernicus_collections(query=...) で確認してください）"
        return CallToolResult(
            content=[TextContent(type="text", text=f"Copernicus STAC 検索に失敗しました: {error_brief(e)}{hint}")],
            structuredContent={"error": str(e), "source": SOURCE_HOST},
        )

    feats = d.get("features", [])
    if not feats:
        return CallToolResult(
            content=[TextContent(type="text", text=f"コレクション '{collection}' に条件一致の画像がありませんでした。")],
            structuredContent={"collection": collection, "total": 0, "results": []},
        )

    records = []
    for it in feats:
        props = it.get("properties", {})
        assets = it.get("assets") or {}
        rec = {
            "id": it.get("id", ""),
            "datetime": (props.get("datetime") or props.get("start_datetime") or "")[:19],
            "cloud_cover": props.get("eo:cloud_cover"),
            "bbox": it.get("bbox"),
            "collection": collection,
            "thumbnail": None,
            "assets": {k: v.get("href") for k, v in list(assets.items())[:6]},
        }
        # プレビュー/サムネイルを探す
        for key in ("thumbnail", "preview", "quicklook", "visual"):
            if key in assets:
                rec["thumbnail"] = assets[key].get("href")
                break
        records.append(rec)

    lines = [f"Copernicus {collection} の衛星画像（{len(records)} 件）:"]
    for i, r in enumerate(records, 1):
        cc = r["cloud_cover"]
        cc_s = f"雲量 {cc}%" if cc is not None else ""
        lines.append(f"{i}. **{r['id'][:44]}**  {r['datetime']} UTC  {cc_s}")
        if r["bbox"]:
            lines.append(f"   領域 bbox: {[round(x,2) for x in r['bbox']]}")
        if r.get("thumbnail"):
            lines.append(f"   プレビュー: {r['thumbnail']}")
    lines.append(f"出典: {SOURCE_HOST}（CDSE 新 OpenSearch STAC v1）／ ダウンロードには CDSE アカウント(OAuth2)が必要。")
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"collection": collection, "shown": len(records), "source": SOURCE_HOST, "results": records},
    )

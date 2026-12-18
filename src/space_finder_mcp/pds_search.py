"""惑星科学一次アーカイブ横断（NASA PDS / USGS GeoSTAC / IMCCE SsODNet）。

すべて認証不要（2026-12 実測）:
- `pds`: NASA PDS Search API（`pds.nasa.gov/api/search/1/products`）
  `q=pds:Target_Identification.pds:name eq "<Target>"` が有効（実測: Mars で 2,687 万件、
  IPDA 連携で JAXA DARTS 製品も横断。小惑星は formal 名 `"(162173) Ryugu"` 形式）。
- `usgs`: USGS Astrogeology STAC API（`stac.astrogeology.usgs.gov/api`）
  18 コレクション（かぐや TC DTM / LOLA / HiRISE / CTX / Galileo 等）。
- `ssodnet`: IMCCE SsODNet `ssoCard`（`ssp.imcce.fr/webservices/ssodnet/api/ssocard.php`）
  太陽系小天体の軌道・物理量・分類統合カード。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_object

PDS_API = "https://pds.nasa.gov/api/search/1/products"
USGS_STAC = "https://stac.astrogeology.usgs.gov/api"
SSODNET_API = "https://ssp.imcce.fr/webservices/ssodnet/api/ssocard.php"
UA = {"User-Agent": "space-finder-mcp/0.69 (MCP; Planetary Archives)", "Accept": "application/json"}


def _search_pds(target: Optional[str], limit: int) -> CallToolResult:
    tgt = str(target or "").strip()
    params: dict = {"limit": limit}
    if tgt:
        safe = tgt.replace('"', "")
        params["q"] = f'pds:Target_Identification.pds:name eq "{safe}"'
    try:
        r = requests.get(PDS_API, params=params, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"NASA PDS Search API への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "pds.nasa.gov"},
        )
    hits = (d.get("summary") or {}).get("hits")
    items = [it for it in as_list(d.get("data")) if isinstance(it, dict)]
    if not items:
        return CallToolResult(
            content=[TextContent(type="text", text=f"NASA PDS で '{tgt or '(指定なし)'}' に一致する製品は 0 件でした。")],
            structuredContent={"schema": "planetary_archive/1", "source": "pds", "target": tgt, "total": 0, "items": []},
        )
    records = []
    lines = [
        f"🪐 **NASA PDS Search API**" + (f"（天体: {tgt}）" if tgt else "") + f": 全 {hits if hits is not None else '?'} 件中 {len(items)} 件表示",
        "",
        "| LIDVID / ID | タイトル | クラス |",
        "|---|---|---|",
    ]
    for it in items:
        pid = str(it.get("id") or "")
        title = str(it.get("title") or "-").replace("|", "\\|")[:70]
        pclass = str((it.get("properties") or {}).get("product_class") or it.get("type") or "-")
        records.append({"id": pid, "title": it.get("title"), "type": pclass})
        lines.append(f"| {pid[:48]} | {title} | {pclass} |")
    lines += ["", "出典: NASA Planetary Data System Search API (https://pds.nasa.gov)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "schema": "planetary_archive/1",
            "source": "pds",
            "target": tgt or None,
            "total": hits,
            "shown": len(records),
            "items": records,
        },
    )


def _search_usgs(collection: Optional[str], query: Optional[str], limit: int) -> CallToolResult:
    col = str(collection or "").strip()
    q = str(query or "").strip().lower()
    if col:
        try:
            r = requests.post(f"{USGS_STAC}/search", json={"collections": [col], "limit": limit}, headers=UA, timeout=(10, 25))
            r.raise_for_status()
            d = json_object(r)
        except requests.RequestException as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"USGS Astrogeology STAC 検索に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "source": "stac.astrogeology.usgs.gov", "collection": col},
            )
        feats = [f for f in as_list(d.get("features")) if isinstance(f, dict)]
        matched = d.get("numberMatched")
        if not feats:
            return CallToolResult(
                content=[TextContent(type="text", text=f"USGS STAC コレクション '{col}' に該当アイテムはありませんでした。")],
                structuredContent={"schema": "planetary_archive/1", "source": "usgs", "collection": col, "total": 0, "items": []},
            )
        records = []
        lines = [
            f"🗺️ **USGS Astrogeology STAC — `{col}`**: 全 {matched if matched is not None else '?'} 件中 {len(feats)} 件表示",
            "",
            "| ID | 日時 | 主要アセット |",
            "|---|---|---|",
        ]
        for f in feats:
            fid = str(f.get("id") or "")
            dt = str((f.get("properties") or {}).get("datetime") or "-")[:19]
            assets = f.get("assets") or {}
            first_href = ""
            if isinstance(assets, dict) and assets:
                first_val = next(iter(assets.values()))
                if isinstance(first_val, dict):
                    first_href = str(first_val.get("href") or "")
            records.append({"id": fid, "datetime": dt, "href": first_href})
            lines.append(f"| {fid[:44]} | {dt} | {first_href[:60] or '-'} |")
        lines += ["", "出典: USGS Astrogeology STAC (https://stac.astrogeology.usgs.gov)"]
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={
                "schema": "planetary_archive/1",
                "source": "usgs",
                "collection": col,
                "total": matched,
                "shown": len(records),
                "items": records,
            },
        )
    # コレクション一覧
    try:
        r = requests.get(f"{USGS_STAC}/collections", headers=UA, timeout=(10, 25))
        r.raise_for_status()
        cols = [c for c in as_list(json_object(r).get("collections")) if isinstance(c, dict)]
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"USGS Astrogeology STAC コレクション取得に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "stac.astrogeology.usgs.gov"},
        )
    if q:
        cols = [c for c in cols if q in str(c.get("id") or "").lower() or q in str(c.get("title") or "").lower()]
    shown = cols[:limit]
    if not shown:
        return CallToolResult(
            content=[TextContent(type="text", text=f"USGS STAC で '{q}' に一致するコレクションは 0 件でした。")],
            structuredContent={"schema": "planetary_archive/1", "source": "usgs", "total": 0, "items": []},
        )
    records = [{"id": c.get("id"), "title": c.get("title")} for c in shown]
    lines = [
        f"🗺️ **USGS Astrogeology STAC コレクション一覧**: 該当 {len(cols)} 件中 {len(shown)} 件表示",
        "",
        "| コレクションID | 題名 |",
        "|---|---|",
    ]
    for rec in records:
        ttl = str(rec["title"] or "-").replace("|", "\\|")[:72]
        lines.append(f"| {rec['id']} | {ttl} |")
    lines += [
        "",
        "アイテム検索は `planetary_archive(source=\"usgs\", collection=\"ID\")` を指定してください。",
        "出典: USGS Astrogeology STAC (https://stac.astrogeology.usgs.gov)",
    ]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "planetary_archive/1", "source": "usgs", "total": len(cols), "shown": len(records), "items": records},
    )


def _search_ssodnet(target: Optional[str]) -> CallToolResult:
    tgt = str(target or "").strip()
    if not tgt:
        return CallToolResult(
            content=[TextContent(type="text", text="小天体名（target）を指定してください。例: \"Ryugu\", \"Ceres\", \"Vesta\", \"Bennu\"")],
            structuredContent={"error": "missing target", "source": "ssodnet"},
        )
    try:
        r = requests.get(SSODNET_API, params={"q": tgt}, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"IMCCE SsODNet への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "ssp.imcce.fr", "target": tgt},
        )
    if not d.get("id") and not d.get("title"):
        return CallToolResult(
            content=[TextContent(type="text", text=f"IMCCE SsODNet で '{tgt}' は見つかりませんでした。")],
            structuredContent={"error": "not found", "source": "ssodnet", "target": tgt},
        )
    params = d.get("parameters") or {}
    phys = params.get("physical") if isinstance(params, dict) else {}
    dyn = params.get("dynamical") if isinstance(params, dict) else {}
    oe = dyn.get("orbital_elements") if isinstance(dyn, dict) else {}
    card = {
        "id": d.get("id"),
        "title": d.get("title"),
        "number": d.get("number"),
        "type": d.get("type"),
        "class": d.get("class"),
        "aliases": as_list(d.get("aliases"))[:10],
        "physical": phys if isinstance(phys, dict) else {},
        "orbital_elements": oe if isinstance(oe, dict) else {},
    }
    lines = [f"☄️ **IMCCE SsODNet ssoCard: {card['title'] or card['id']}**"]
    meta = []
    if card["type"]:
        meta.append(f"種別: {card['type']}")
    if card["class"]:
        meta.append(f"軌道分類: {card['class']}")
    if card["number"]:
        meta.append(f"番号: {card['number']}")
    if meta:
        lines.append(" ・ ".join(meta))
    if isinstance(phys, dict):
        p_parts = []
        for k, label in (("diameter", "直径"), ("albedo", "アルベド"), ("taxonomy", "スペクトル分類"), ("absolute_magnitude", "絶対等級H")):
            v = phys.get(k)
            if isinstance(v, dict) and v.get("value") is not None:
                p_parts.append(f"{label}: {v.get('value')} {v.get('unit') or ''}".strip())
        if p_parts:
            lines.append("物理量: " + " ／ ".join(p_parts))
    if card["aliases"]:
        lines.append("別名: " + ", ".join(str(a) for a in card["aliases"][:6]))
    lines += ["", "出典: IMCCE SsODNet / LTE (https://ssp.imcce.fr/webservices/ssodnet/)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "planetary_archive/1", "source": "ssodnet", "card": card},
    )


@ttl_cache(TTL_DAILY, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def planetary_archive(
    source: str = "pds",
    target: Optional[str] = None,
    collection: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 10,
) -> CallToolResult:
    """惑星科学の一次アーカイブ・地形 STAC・小天体統合カードを横断検索する（認証不要）。

    対応ソース:
    - `pds`: NASA PDS Search API（探査機観測製品メタデータ・9,629 万件超）
    - `usgs`: USGS Astrogeology STAC（かぐや TC DTM / LOLA / HiRISE / CTX / Galileo 等 18 コレクション）
    - `ssodnet`: IMCCE SsODNet ssoCard（小天体の分類・物理量・別名統合カード）

    例:「NASA PDS の火星データ」「USGS の月地形 STAC」「SsODNet でリュウグウの物理量」

    Args:
        source: "pds"（既定）/ "usgs" / "ssodnet"。
        target: 天体名（pds: "Mars", "Moon", "Europa" 等 / ssodnet: "Ryugu", "Ceres" 等）。
        collection: USGS STAC のコレクションID（指定時はアイテム検索、省略時は一覧）。
        query: USGS STAC コレクション一覧の絞り込み語（例 "kaguya", "lola", "hirise"）。
        limit: 返す件数（既定 10、最大 30）。
    """
    skey = str(source or "pds").strip().lower()
    lim = as_int(limit, 10, 1, 30)
    if skey == "pds":
        return _search_pds(target, lim)
    if skey == "usgs":
        return _search_usgs(collection, query, lim)
    if skey == "ssodnet":
        return _search_ssodnet(target)
    return CallToolResult(
        content=[TextContent(type="text", text=f"未知のソース '{skey}'。指定可: pds, usgs, ssodnet")],
        structuredContent={"error": "unknown source", "source": skey},
    )

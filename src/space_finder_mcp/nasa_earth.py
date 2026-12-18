"""NASA EONET v3（地球自然イベント）と NASA EPIC（DSCOVR L1 地球全盤画像）。

どちらも認証不要・`DEMO_KEY` 枠を消費しない別ホスト（2026-12 実測 200 OK）。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_SHORT, is_empty_result, is_error_result, ttl_cache
from .img_common import media_link_line
from .input_utils import as_int, as_list, error_brief, json_array, json_object

EONET_API = "https://eonet.gsfc.nasa.gov/api/v3/events"
EPIC_API = "https://epic.gsfc.nasa.gov/api/natural"
EPIC_IMG = "https://epic.gsfc.nasa.gov/archive/natural/{y}/{m}/{d}/png/{name}.png"
UA = {"User-Agent": "space-finder-mcp/0.69 (MCP; NASA Earth Events/EPIC)", "Accept": "application/json"}


def _fetch_eonet(category: Optional[str], status: str, limit: int) -> CallToolResult:
    params: dict = {"limit": limit, "status": status if status in ("open", "closed", "all") else "open"}
    cat = str(category or "").strip()
    if cat:
        params["category"] = cat
    try:
        r = requests.get(EONET_API, params=params, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"NASA EONET v3 への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "eonet.gsfc.nasa.gov"},
        )
    events = [ev for ev in as_list(d.get("events")) if isinstance(ev, dict)]
    if not events:
        return CallToolResult(
            content=[TextContent(type="text", text="NASA EONET に条件一致の自然イベントはありませんでした。")],
            structuredContent={"schema": "nasa_earth/1", "kind": "events", "shown": 0, "events": []},
        )
    records = []
    lines = [
        f"🌍 **NASA EONET 自然イベント**（status={params['status']} / {len(events)} 件）",
        "",
        "| ID | イベント | カテゴリ | 最新日時 | 座標 (lon, lat) |",
        "|---|---|---|---|---|",
    ]
    for ev in events:
        eid = str(ev.get("id") or "")
        title = str(ev.get("title") or "-").replace("|", "\\|")[:56]
        cats = ", ".join(str(c.get("title") or c.get("id") or "") for c in as_list(ev.get("categories")) if isinstance(c, dict))
        geoms = [g for g in as_list(ev.get("geometry")) if isinstance(g, dict)]
        latest = geoms[-1] if geoms else {}
        dt = str(latest.get("date") or "-")[:19]
        coords = latest.get("coordinates")
        coord_s = f"{coords[0]:.2f}, {coords[1]:.2f}" if isinstance(coords, list) and len(coords) >= 2 and isinstance(coords[0], (int, float)) else "-"
        records.append({"id": eid, "title": ev.get("title"), "categories": cats, "date": dt, "coordinates": coords})
        lines.append(f"| {eid} | {title} | {cats or '-'} | {dt} | {coord_s} |")
    lines += ["", "出典: NASA Earth Observatory Natural Event Tracker v3 (https://eonet.gsfc.nasa.gov)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "nasa_earth/1", "kind": "events", "status": params["status"], "shown": len(records), "events": records},
    )


def _fetch_epic(date: Optional[str], limit: int) -> CallToolResult:
    dt_s = str(date or "").strip()
    url = f"{EPIC_API}/date/{dt_s}" if dt_s else EPIC_API
    try:
        r = requests.get(url, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        items = [it for it in json_array(r) if isinstance(it, dict)]
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"NASA EPIC への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "epic.gsfc.nasa.gov"},
        )
    if not items:
        return CallToolResult(
            content=[TextContent(type="text", text="NASA EPIC の地球全盤画像が見つかりませんでした。")],
            structuredContent={"schema": "nasa_earth/1", "kind": "epic", "shown": 0, "images": []},
        )
    shown = items[:limit]
    records = []
    lines = [f"🌎 **NASA EPIC（DSCOVR L1 地球全盤自然光画像）**: {len(items)} 枚中 先頭 {len(shown)} 枚", ""]
    for it in shown:
        img_name = str(it.get("image") or "")
        raw_dt = str(it.get("date") or "")
        y, m, d = raw_dt[0:4], raw_dt[5:7], raw_dt[8:10]
        img_url = EPIC_IMG.format(y=y, m=m, d=d, name=img_name) if (y and m and d and img_name) else ""
        cc = it.get("centroid_coordinates") or {}
        records.append({
            "identifier": it.get("identifier"),
            "date": raw_dt,
            "image": img_name,
            "image_url": img_url,
            "centroid": cc,
            "caption": it.get("caption"),
        })
        lines.append(f"- **{raw_dt} UTC**（中心緯度 {cc.get('lat')}, 経度 {cc.get('lon')}）")
        if img_url:
            lines.append("")
            lines.append(media_link_line(f"NASA EPIC 地球全盤 {raw_dt}", url=img_url, kind="image"))
            lines.append("")
    lines.append("出典: NASA EPIC / DSCOVR L1 (https://epic.gsfc.nasa.gov)")
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "nasa_earth/1", "kind": "epic", "shown": len(records), "images": records},
    )


@ttl_cache(TTL_SHORT, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def earth_events(
    kind: str = "events",
    category: Optional[str] = None,
    status: str = "open",
    date: Optional[str] = None,
    limit: int = 10,
) -> CallToolResult:
    """NASA EONET v3（自然災害・火山・山火事等）と EPIC（DSCOVR 地球全盤画像）を取得する（認証不要）。

    例:「現在起きている地球の自然イベント」「最新の火山噴火」「DSCOVRの最新地球全盤画像」
    `DEMO_KEY` 枠を消費しない別ホストです。EPIC の画像URLはリンク（🖼️）で返します。

    Args:
        kind: "events"（既定・EONET v3）/ "epic"（DSCOVR L1 地球全盤自然光画像）。
        category: EONET カテゴリID（例 "volcanoes", "wildfires", "severeStorms", "seaLakeIce"）。
        status: EONET の状態（"open" 既定 / "closed" / "all"）。
        date: EPIC の日付（YYYY-MM-DD、省略時は最新）。
        limit: 返す件数（既定 10、最大 20）。
    """
    k = str(kind or "events").strip().lower()
    lim = as_int(limit, 10, 1, 20)
    if k == "epic":
        return _fetch_epic(date, min(lim, 5))
    if k == "events":
        return _fetch_eonet(category, str(status or "open").strip().lower(), lim)
    return CallToolResult(
        content=[TextContent(type="text", text=f"未知の kind '{k}'。指定可: events, epic")],
        structuredContent={"error": "unknown kind", "kind": k},
    )

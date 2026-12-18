"""SatNOGS DB API — 人工衛星の送信機・周波数・変調モード情報（認証不要・CC BY-SA 4.0）。

2026-12 実測:
- `/api/transmitters/?norad_cat_id=...` はフィルタが無視されて全 5,224 件返るため使わない。
- 正しい経路は `/api/satellites/?norad_cat_id=<ID>` で `sat_id` を解決し、
  `/api/transmitters/?sat_id=<sat_id>` で対象衛星の送信機だけを取得する（実測: ISS 25544 → 57 件）。
- `telemetry` / `artifacts` エンドポイントは 401（要認証）のため扱わない。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, error_brief, json_array

API = "https://db.satnogs.org/api"
UA = {"User-Agent": "space-finder-mcp/0.69 (MCP; SatNOGS DB)", "Accept": "application/json"}


def _fmt_hz(val) -> str:
    if not isinstance(val, (int, float)) or val <= 0:
        return "-"
    if val >= 1e9:
        return f"{val / 1e9:.4f} GHz"
    if val >= 1e6:
        return f"{val / 1e6:.3f} MHz"
    if val >= 1e3:
        return f"{val / 1e3:.1f} kHz"
    return f"{val} Hz"


@ttl_cache(TTL_DAILY, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def satellite_transmitters(
    norad_cat_id: Optional[int] = None,
    sat_id: Optional[str] = None,
    active_only: bool = True,
    limit: int = 20,
) -> CallToolResult:
    """SatNOGS DB から人工衛星の送信機・周波数・変調モード・稼働状態を取得する（認証不要・CC BY-SA 4.0）。

    例:「ISS(25544)の通信周波数」「NOAA 19(33591)のダウンリンク周波数」

    Args:
        norad_cat_id: NORAD カタログ番号（例 ISS=25544, NOAA 19=33591, ハッブル=20580）。
        sat_id: SatNOGS 内部衛星 ID（省略時は norad_cat_id から自動解決）。
        active_only: 稼働中（alive=true）の送信機だけに絞るか（既定 true）。
        limit: 返す最大件数（既定 20、最大 50）。
    """
    lim = as_int(limit, 20, 1, 50)
    nid = as_int(norad_cat_id, None, 1, 999999) if norad_cat_id is not None else None
    sid = str(sat_id or "").strip() or None
    if not nid and not sid:
        return CallToolResult(
            content=[TextContent(type="text", text="norad_cat_id（例 ISS=25544）または sat_id を指定してください。")],
            structuredContent={"error": "missing identifier"},
        )
    sat_meta = None
    if not sid and nid:
        try:
            r = requests.get(f"{API}/satellites/", params={"norad_cat_id": nid}, headers=UA, timeout=(10, 25))
            r.raise_for_status()
            sats = [s for s in json_array(r) if isinstance(s, dict)]
        except requests.RequestException as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"SatNOGS DB 衛星検索に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "norad_cat_id": nid, "source": "db.satnogs.org"},
            )
        if not sats:
            return CallToolResult(
                content=[TextContent(type="text", text=f"NORAD ID {nid} は SatNOGS DB に見つかりませんでした。")],
                structuredContent={"error": "not found", "norad_cat_id": nid, "source": "db.satnogs.org"},
            )
        sat_meta = sats[0]
        sid = str(sat_meta.get("sat_id") or "")
    try:
        r2 = requests.get(f"{API}/transmitters/", params={"sat_id": sid}, headers=UA, timeout=(10, 25))
        r2.raise_for_status()
        txs = [t for t in json_array(r2) if isinstance(t, dict)]
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"SatNOGS DB 送信機取得に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "sat_id": sid, "source": "db.satnogs.org"},
        )
    if active_only:
        txs = [t for t in txs if t.get("alive") is True]
    total = len(txs)
    shown = txs[:lim]
    name = (sat_meta or {}).get("name") or sid
    if not shown:
        return CallToolResult(
            content=[TextContent(type="text", text=f"衛星 {name} の該当送信機は 0 件でした（active_only=False で停止中も表示）。")],
            structuredContent={"schema": "satnogs/1", "sat_id": sid, "norad_cat_id": nid, "total": 0, "transmitters": []},
        )
    records = []
    lines = [
        f"📡 **SatNOGS DB 送信機情報: {name}**（NORAD {nid or '-'} / 該当 {total} 件中 {len(shown)} 件）",
        "",
        "| 説明 | 状態 | ダウンリンク | アップリンク | モード | ボーレート |",
        "|---|---|---|---|---|---|",
    ]
    for t in shown:
        desc = str(t.get("description") or "-").replace("|", "\\|")[:40]
        status = "稼働" if t.get("alive") else str(t.get("status") or "停止")
        dl = _fmt_hz(t.get("downlink_low"))
        ul = _fmt_hz(t.get("uplink_low"))
        mode = str(t.get("mode") or "-")
        baud = str(t.get("baud") if t.get("baud") is not None else "-")
        records.append({
            "uuid": t.get("uuid"),
            "description": t.get("description"),
            "alive": t.get("alive"),
            "status": t.get("status"),
            "downlink_low_hz": t.get("downlink_low"),
            "uplink_low_hz": t.get("uplink_low"),
            "mode": t.get("mode"),
            "baud": t.get("baud"),
        })
        lines.append(f"| {desc} | {status} | {dl} | {ul} | {mode} | {baud} |")
    lines += ["", "出典: SatNOGS DB / Libre Space Foundation (https://db.satnogs.org, CC BY-SA 4.0)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "schema": "satnogs/1",
            "sat_id": sid,
            "norad_cat_id": nid,
            "name": name,
            "total": total,
            "shown": len(records),
            "transmitters": records,
        },
    )

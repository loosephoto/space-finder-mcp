"""HAPI（Heliophysics Application Programmer's Interface）統一クライアント。

宇宙天気・太陽風・地球磁気・電離圏の時系列データを、COSPAR 推奨の HAPI 2.x/3.x
共通仕様で横断取得する（すべて認証不要）。

2026-12 実測サーバー（4 機関・計 4,951 データセット）:
- `wdc_kyoto`: 京都大学 WDC for Geomagnetism（HAPI 3.3.1・1,050 件・Dst/AE/Kp）
- `noaa_ncei`: NOAA NCEI Space Weather Portal（HAPI 3.2.0・74 件・DSCOVR/GOES）
- `vires_swarm`: ESA VirES for Swarm（HAPI 3.0・174 件・磁場/GRACE-FO TEC）
- `nasa_cdas`: NASA CDAWeb / SPDF（HAPI 2.0・3,653 件・太陽風/磁気圏衛星）

HAPI 2.x は `id`/`time.min`/`time.max`、3.x は `dataset`/`start`/`stop` を使うため、
サーバー定義の `version` に応じてパラメータ名を自動切替する。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, TTL_SHORT, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_object

UA = {"User-Agent": "space-finder-mcp/0.67 (MCP; HAPI)", "Accept": "application/json"}

SERVERS = {
    "wdc_kyoto": {
        "label": "京都大学 WDC 地磁気データセンター",
        "base": "https://wdc.kugi.kyoto-u.ac.jp/hapi",
        "hapi_major": 3,
        "credit": "WDC for Geomagnetism, Kyoto (https://wdc.kugi.kyoto-u.ac.jp/hapi/)",
        "examples": ["hour_dst", "hour3h_kp", "day_ap", "min_ae"],
    },
    "noaa_ncei": {
        "label": "NOAA NCEI Space Weather Portal",
        "base": "https://www.ncei.noaa.gov/cloud-access/space-weather-portal/api/v1/hapi",
        "hapi_major": 3,
        "credit": "NOAA NCEI Space Weather Portal API (HAPI 3.2.0)",
        "examples": ["f1m_dscovr"],
    },
    "vires_swarm": {
        "label": "ESA VirES for Swarm",
        "base": "https://vires.services/hapi",
        "hapi_major": 3,
        "credit": "ESA VirES for Swarm (https://vires.services/hapi/)",
        "examples": ["SW_OPER_MAGB_LR_1B", "GF_OPER_TEC1TMS_2F"],
    },
    "nasa_cdas": {
        "label": "NASA CDAWeb / SPDF",
        "base": "https://cdaweb.gsfc.nasa.gov/hapi",
        "hapi_major": 2,
        "credit": "NASA GSFC SPDF CDAWeb (https://cdaweb.gsfc.nasa.gov/hapi/)",
        "examples": ["A1_K0_MPA", "AC_H0_MFI"],
    },
}


def _normalize_iso(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return s
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s + "T00:00:00Z"
    return s


@ttl_cache(TTL_DAILY, maxsize=16, skip_if=lambda v: not v[0])
def _fetch_catalog(server_key: str) -> tuple[list[dict], str]:
    srv = SERVERS[server_key]
    r = requests.get(f"{srv['base']}/catalog", headers=UA, timeout=(10, 30))
    r.raise_for_status()
    d = json_object(r)
    items = [it for it in as_list(d.get("catalog")) if isinstance(it, dict) and it.get("id")]
    return items, str(d.get("HAPI") or f"{srv['hapi_major']}.0")


def _id_params(srv: dict, dataset: str) -> dict:
    if srv["hapi_major"] >= 3:
        return {"dataset": dataset}
    return {"id": dataset}


def _data_params(srv: dict, dataset: str, start: str, stop: str, parameters: Optional[str]) -> dict:
    if srv["hapi_major"] >= 3:
        p = {"dataset": dataset, "start": start, "stop": stop, "format": "json"}
    else:
        p = {"id": dataset, "time.min": start, "time.max": stop, "format": "json"}
    if parameters:
        p["parameters"] = parameters
    return p


@ttl_cache(TTL_SHORT, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def heliophysics_timeseries(
    server: str = "wdc_kyoto",
    dataset: Optional[str] = None,
    query: Optional[str] = None,
    start: Optional[str] = None,
    stop: Optional[str] = None,
    parameters: Optional[str] = None,
    limit: int = 24,
) -> CallToolResult:
    """HAPI 統一規格で宇宙天気・地磁気・太陽風のカタログ／時系列データを取得する（認証不要）。

    4 機関（計 4,951 データセット）に対応:
    - `wdc_kyoto`: 京都大学 WDC（Dst / AE / Kp 等 1,050 件。1957年〜現在）
    - `noaa_ncei`: NOAA NCEI（DSCOVR / GOES 等 74 件）
    - `vires_swarm`: ESA VirES for Swarm（磁場・TEC 等 174 件）
    - `nasa_cdas`: NASA CDAWeb（太陽風・磁気圏衛星 3,653 件）

    例:「京大WDCのDst指数」「2026-12-01のDst推移」「NOAA NCEIのHAPIカタログ」「Swarmのデータセット一覧」

    Args:
        server: "wdc_kyoto"（既定）/ "noaa_ncei" / "vires_swarm" / "nasa_cdas"。
        dataset: データセットID（例 "hour_dst", "hour3h_kp"）。省略時はカタログ一覧を返す。
        query: カタログ検索時のID・題名部分一致フィルタ（例 "dst", "kp", "dscovr"）。
        start: 開始時刻（ISO8601 または YYYY-MM-DD）。dataset と start/stop 指定で実データを返す。
        stop: 終了時刻（ISO8601 または YYYY-MM-DD）。start/stop 省略時はデータセット仕様(/info)を返す。
        parameters: 取得パラメータ名（カンマ区切り）。省略時は全パラメータ。
        limit: 返す最大行数・カタログ件数（既定 24、最大 100）。
    """
    skey = str(server or "wdc_kyoto").strip().lower()
    if skey not in SERVERS:
        return CallToolResult(
            content=[TextContent(type="text", text=f"未知の HAPI サーバー '{skey}'。指定可: {', '.join(SERVERS)}")],
            structuredContent={"error": "unknown server", "server": skey, "available_servers": list(SERVERS)},
        )
    srv = SERVERS[skey]
    lim = as_int(limit, 24, 1, 100)
    ds = str(dataset or "").strip() or None
    q = str(query or "").strip().lower() or None
    t0 = _normalize_iso(start or "") if start else None
    t1 = _normalize_iso(stop or "") if stop else None
    p_sel = str(parameters or "").strip() or None

    # ---- カタログ検索モード ----
    if not ds:
        try:
            items, hapi_ver = _fetch_catalog(skey)
        except requests.RequestException as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"{srv['label']} HAPI カタログ取得に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "server": skey, "source": srv["base"]},
            )
        if q:
            items = [
                it for it in items
                if q in str(it.get("id") or "").lower() or q in str(it.get("title") or "").lower()
            ]
        total = len(items)
        shown = items[:lim]
        if not shown:
            return CallToolResult(
                content=[TextContent(type="text", text=f"{srv['label']} に '{q}' に一致するデータセットはありませんでした。")],
                structuredContent={"schema": "hapi/1", "server": skey, "total": 0, "datasets": []},
            )
        lines = [
            f"🧲 **{srv['label']} HAPI カタログ**（HAPI {hapi_ver} / 該当 {total} 件中 {len(shown)} 件）",
            "",
            "| データセットID | 題名 |",
            "|---|---|",
        ]
        for it in shown:
            did = str(it.get("id") or "")
            ttl = str(it.get("title") or "").replace("|", "\\|")[:80]
            lines.append(f"| {did} | {ttl or '-'} |")
        lines += [
            "",
            f"代表例: {', '.join(srv['examples'])}",
            f"仕様確認は `heliophysics_timeseries(server=\"{skey}\", dataset=\"ID\")`、時系列取得は `start` / `stop` を指定してください。",
            f"出典: {srv['credit']}",
        ]
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={
                "schema": "hapi/1",
                "server": skey,
                "hapi_version": hapi_ver,
                "query": q,
                "total": total,
                "shown": len(shown),
                "datasets": [{"id": it.get("id"), "title": it.get("title")} for it in shown],
                "source": srv["base"],
            },
        )

    # ---- メタデータ(/info)モード ----
    if not (t0 and t1):
        try:
            r = requests.get(f"{srv['base']}/info", params=_id_params(srv, ds), headers=UA, timeout=(10, 25))
            r.raise_for_status()
            d = json_object(r)
        except requests.RequestException as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"{srv['label']} の '{ds}' 仕様取得に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "server": skey, "dataset": ds},
            )
        params_meta = [p for p in as_list(d.get("parameters")) if isinstance(p, dict)]
        lines = [
            f"🧲 **{srv['label']} — `{ds}`**",
            f"収録期間: {d.get('startDate') or '?'} 〜 {d.get('stopDate') or '?'} ／ 周期: {d.get('cadence') or '不定'}",
            "",
            "| パラメータ | 型 | 単位 | 説明 |",
            "|---|---|---|---|",
        ]
        for p in params_meta[:lim]:
            nm = str(p.get("name") or "")
            ty = str(p.get("type") or "")
            un = str(p.get("units") or "-")
            desc = str(p.get("description") or "").replace("|", "\\|")[:80]
            lines.append(f"| {nm} | {ty} | {un} | {desc or '-'} |")
        lines += ["", f"時系列データ取得には `start` と `stop` を指定してください。", f"出典: {srv['credit']}"]
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={
                "schema": "hapi/1",
                "server": skey,
                "dataset": ds,
                "hapi_version": d.get("HAPI"),
                "start_date": d.get("startDate"),
                "stop_date": d.get("stopDate"),
                "cadence": d.get("cadence"),
                "parameters": params_meta,
                "source": srv["base"],
            },
        )

    # ---- 時系列データ(/data)モード ----
    try:
        r = requests.get(
            f"{srv['base']}/data",
            params=_data_params(srv, ds, t0, t1, p_sel),
            headers=UA,
            timeout=(10, 30),
        )
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{srv['label']} の '{ds}' データ取得に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "server": skey, "dataset": ds, "start": t0, "stop": t1},
        )

    params_meta = [p for p in as_list(d.get("parameters")) if isinstance(p, dict)]
    col_names = [str(p.get("name") or f"col{i}") for i, p in enumerate(params_meta)]
    raw_rows = as_list(d.get("data"))
    total_rows = len(raw_rows)
    shown_rows = raw_rows[:lim]
    if not shown_rows:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{srv['label']} `{ds}`（{t0}〜{t1}）に該当データはありませんでした。")],
            structuredContent={"schema": "hapi/1", "server": skey, "dataset": ds, "total_rows": 0, "rows": []},
        )

    # 先頭〜最大 6 列を表に表示（幅を抑える）
    show_cols = col_names[:6] if col_names else [f"col{i}" for i in range(min(6, len(as_list(shown_rows[0]))))]
    lines = [
        f"🧲 **{srv['label']} — `{ds}`**（{t0} 〜 {t1} / 全 {total_rows} 行中 {len(shown_rows)} 行表示）",
        "",
        "| " + " | ".join(show_cols) + " |",
        "|" + "|".join(["---"] * len(show_cols)) + "|",
    ]
    for row in shown_rows:
        vals = as_list(row)
        cells = [str(vals[i]) if i < len(vals) else "" for i in range(len(show_cols))]
        lines.append("| " + " | ".join(c.replace("|", "\\|")[:28] for c in cells) + " |")
    if total_rows > len(shown_rows):
        lines.append(f"\n…ほか {total_rows - len(shown_rows)} 行（`limit` または期間を絞ってください）。")
    lines += ["", f"出典: {srv['credit']}"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "schema": "hapi/1",
            "server": skey,
            "dataset": ds,
            "hapi_version": d.get("HAPI"),
            "start": t0,
            "stop": t1,
            "columns": col_names,
            "total_rows": total_rows,
            "truncated": total_rows > len(shown_rows),
            "rows": shown_rows,
            "source": srv["base"],
        },
    )

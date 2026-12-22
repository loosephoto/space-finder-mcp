"""GWOSC（Gravitational Wave Open Science Center）API v2。

LIGO・Virgo・KAGRA の重力波観測イベントカタログ（GWTC 等）とイベント詳細・
GCN 連携リンクを取得する（認証不要・CC BY 4.0）。
生波形（strain）ファイル本体はサイズが大きいためダウンロードせず、メタデータと
リンクのみを返す。

実測メモ（2026-12）:
- `/api/v2/catalogs` → 19 カタログ（GWTC-6.0 まで収録、GWTC 累積 492 件）。
- `/api/v2/events?search=...` は `search` を無視して全件返すため、イベント名検索は
  `/api/v2/events/{event_name}` を直接呼び、一覧絞り込みはクライアント側で行う。
- パラメータ推定値は `/catalogs/{catalog}/events?include-default-parameters=true`
  の `default_parameters` に入る。イベント詳細側の `versions[-1].detail_url` は
  `parameters_url` / `gcn_notice` / `gcn_circular` / `strain_files_url` を持つ。
"""
from __future__ import annotations

from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_object

API = "https://gwosc.org/api/v2"
UA = {"User-Agent": "space-finder-mcp/0.67 (MCP; GWOSC)", "Accept": "application/json"}
SOURCE = "gwosc.org"

KEY_PARAMS = (
    "chirp_mass_source",
    "mass_1_source",
    "mass_2_source",
    "final_mass_source",
    "luminosity_distance",
    "network_matched_filter_snr",
    "p_astro",
    "far",
)


def _fmt_param(p: dict) -> str:
    best = p.get("best")
    if best is None:
        return ""
    unit = p.get("unit") or ""
    if unit == "M_sun":
        unit = " M☉"
    elif unit:
        unit = f" {unit}"
    return f"{best}{unit}"


def _extract_params(raw_list) -> dict:
    out = {}
    for p in as_list(raw_list):
        if not isinstance(p, dict):
            continue
        nm = p.get("name")
        if nm in KEY_PARAMS:
            out[nm] = {
                "best": p.get("best"),
                "unit": p.get("unit") or "",
                "upper_error": p.get("upper_error"),
                "lower_error": p.get("lower_error"),
            }
    return out


def _get_json(url: str, params: Optional[dict] = None) -> dict:
    r = requests.get(url, params=params, headers=UA, timeout=(10, 25))
    r.raise_for_status()
    return json_object(r)


@ttl_cache(TTL_DAILY, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def gw_events(
    event_name: Optional[str] = None,
    catalog: str = "GWTC",
    detector: Optional[str] = None,
    limit: int = 10,
) -> CallToolResult:
    """重力波観測イベント（LIGO/Virgo/KAGRA）を検索・取得する（GWOSC API v2・認証不要）。

    例:「最新の重力波イベント」「GW150914の詳細」「GW170817の検出器とGCN」「GWTCカタログ一覧」
    content に表示用マークダウン表／詳細、structuredContent に純粋 JSON（gwosc/1）を返す。
    データは CC BY 4.0（Gravitational Wave Open Science Center）。

    Args:
        event_name: 個別イベント名（例 "GW150914", "GW170817"）。指定すると詳細・GCN リンクを返す。
        catalog: カタログ名（既定 "GWTC"。例 "GWTC-6.0", "GWTC-5.0", "GWTC-3-confident"）。
                 "list" または "catalogs" を指定すると利用可能カタログ一覧を返す。
        detector: 検出器コードでの絞り込み（例 "H1", "L1", "V1", "K1"）。一覧モード時のみ有効。
        limit: 一覧の返す件数（既定 10、最大 50）。
    """
    lim = as_int(limit, 10, 1, 50)
    ev_q = str(event_name or "").strip()
    cat_q = str(catalog or "GWTC").strip() or "GWTC"
    det_q = str(detector or "").strip().upper() or None

    # ---- カタログ一覧モード ----
    if not ev_q and cat_q.lower() in ("list", "catalogs"):
        try:
            d = _get_json(f"{API}/catalogs")
        except requests.RequestException as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"GWOSC カタログ取得に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "source": SOURCE},
            )
        rows = [c for c in as_list(d.get("results")) if isinstance(c, dict)]
        if not rows:
            return CallToolResult(
                content=[TextContent(type="text", text="GWOSC カタログが返りませんでした。")],
                structuredContent={"schema": "gwosc/1", "source": SOURCE, "catalogs": [], "total": 0},
            )
        lines = [f"GWOSC 重力波イベントカタログ一覧（{len(rows)} 件）:", "", "| カタログ | 説明 |", "|---|---|"]
        out_cats = []
        for c in rows:
            nm = str(c.get("name") or "")
            desc = str(c.get("description") or "").replace("|", "\\|")[:100]
            lines.append(f"| {nm} | {desc} |")
            out_cats.append({"name": nm, "description": desc})
        lines += ["", "出典: Gravitational Wave Open Science Center (https://gwosc.org, CC BY 4.0)"]
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={"schema": "gwosc/1", "source": SOURCE, "total": len(out_cats), "catalogs": out_cats},
        )

    # ---- 個別イベント詳細モード ----
    if ev_q:
        try:
            d = _get_json(f"{API}/events/{ev_q}")
        except requests.RequestException as e:
            resp = getattr(e, "response", None)
            if getattr(resp, "status_code", None) == 404:
                return CallToolResult(
                    content=[TextContent(type="text", text=f"重力波イベント '{ev_q}' は GWOSC に見つかりませんでした。")],
                    structuredContent={"error": "not found", "event_name": ev_q, "source": SOURCE},
                )
            return CallToolResult(
                content=[TextContent(type="text", text=f"GWOSC イベント取得に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "event_name": ev_q, "source": SOURCE},
            )
        versions = [v for v in as_list(d.get("versions")) if isinstance(v, dict)]
        latest_ver = versions[-1] if versions else {}
        v_detail = {}
        v_url = latest_ver.get("detail_url")
        if isinstance(v_url, str) and v_url.startswith("https://"):
            try:
                v_detail = _get_json(v_url)
            except requests.RequestException:
                v_detail = {}
        # カタログ側からデフォルト物理量も拾う（detail に無い場合）
        cat_name = v_detail.get("catalog") or latest_ver.get("catalog") or ""
        params_map = _extract_params(v_detail.get("default_parameters"))
        ev_info = {
            "name": d.get("name") or ev_q,
            "grace_id": d.get("grace_id"),
            "run": d.get("run"),
            "catalog": cat_name,
            "version": latest_ver.get("version"),
            "gps": v_detail.get("gps"),
            "detectors": as_list(v_detail.get("detectors")),
            "doi": v_detail.get("doi"),
            "aliases": as_list(d.get("aliases")),
            "gcn_notice": d.get("gcn_notice") or v_detail.get("gcn_notice"),
            "gcn_circular": d.get("gcn_circular") or v_detail.get("gcn_circular"),
            "parameters_url": v_detail.get("parameters_url"),
            "strain_files_url": v_detail.get("strain_files_url"),
            "parameters": params_map,
        }
        lines = [f"🌊 **重力波イベント: {ev_info['name']}**"]
        meta = []
        if ev_info["catalog"]:
            meta.append(f"カタログ: {ev_info['catalog']}")
        if ev_info["run"]:
            meta.append(f"観測ラン: {ev_info['run']}")
        if ev_info["grace_id"]:
            meta.append(f"GraceDB: {ev_info['grace_id']}")
        if ev_info["detectors"]:
            meta.append(f"検出器: {', '.join(str(x) for x in ev_info['detectors'])}")
        if ev_info["gps"] is not None:
            meta.append(f"GPS: {ev_info['gps']}")
        if meta:
            lines.append(" ・ ".join(meta))
        if ev_info["doi"]:
            lines.append(f"DOI: {ev_info['doi']}")
        if ev_info["gcn_circular"]:
            lines.append(f"GCN Circulars: {ev_info['gcn_circular']}")
        if ev_info["gcn_notice"]:
            lines.append(f"GCN Notice: {ev_info['gcn_notice']}")
        if ev_info["parameters_url"]:
            lines.append(f"パラメータ JSON: {ev_info['parameters_url']}")
        if ev_info["strain_files_url"]:
            lines.append(f"歪み波形リンク一覧: {ev_info['strain_files_url']}")
        lines.append("")
        lines.append(f"出典: GWOSC API v2 (https://gwosc.org/eventapi/, CC BY 4.0)")
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={"schema": "gwosc/1", "source": SOURCE, "event": ev_info},
        )

    # ---- カタログ内イベント一覧モード ----
    # 検出器で絞り込む場合は先頭ページだけでは誤答になる（実測 2026-12-22:
    # GW170817（G1 含む）は 10 ページ目にあり、先頭 100 件では total=0 になっていた）。
    # `next` が無くなるまでページをたどり、絞り込み後に lim 件集まったら打ち切る。
    raw_items: list = []
    total = None
    d = None
    try:
        url_next = f"{API}/catalogs/{cat_q}/events"
        _page = 1
        while True:
            d = _get_json(url_next, params={"pagesize": 50,
                                            "include-default-parameters": "true",
                                            "page": _page})
            if total is None:
                total = d.get("results_count")
            raw_items.extend(it for it in as_list(d.get("results")) if isinstance(it, dict))
            if not det_q:
                break
            _matched = sum(1 for it in raw_items
                           if det_q in [str(x).upper() for x in as_list(it.get("detectors"))])
            if _matched >= lim:
                break
            nxt = d.get("next")
            if not isinstance(nxt, str) or not nxt.startswith("https://"):
                break
            url_next = nxt
            _page += 1
            if _page > 100:
                break
    except requests.RequestException as e:
        resp = getattr(e, "response", None)
        if getattr(resp, "status_code", None) == 404:
            return CallToolResult(
                content=[TextContent(type="text", text=f"カタログ '{cat_q}' が見つかりませんでした。catalog='list' で一覧を確認できます。")],
                structuredContent={"error": "catalog not found", "catalog": cat_q, "source": SOURCE},
            )
        return CallToolResult(
            content=[TextContent(type="text", text=f"GWOSC イベント一覧の取得に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "catalog": cat_q, "source": SOURCE},
        )

    events: list[dict] = []
    for it in raw_items:
        dets = [str(x) for x in as_list(it.get("detectors"))]
        if det_q and det_q not in [x.upper() for x in dets]:
            continue
        pmap = _extract_params(it.get("default_parameters"))
        events.append({
            "name": it.get("name") or "",
            "short_name": it.get("shortName") or "",
            "catalog": it.get("catalog") or cat_q,
            "gps": it.get("gps"),
            "detectors": dets,
            "parameters": pmap,
            "detail_url": it.get("detail_url"),
        })
        if len(events) >= lim:
            break

    if not events:
        return CallToolResult(
            content=[TextContent(type="text", text=f"カタログ '{cat_q}' に条件一致の重力波イベントはありませんでした。")],
            structuredContent={"schema": "gwosc/1", "source": SOURCE, "catalog": cat_q, "total": 0, "events": []},
        )

    head = f"🌊 **GWOSC 重力波イベント（{cat_q}）**: 全 {total if total is not None else '?'} 件中 {len(events)} 件表示"
    if det_q:
        head += f"（検出器 {det_q} で絞り込み）"
    lines = [
        head,
        "",
        "| イベント | カタログ | 検出器 | チャープ質量 | 最終質量 | 距離 |",
        "|---|---|---|---|---|---|",
    ]
    for ev in events:
        pm = ev["parameters"]
        mc = _fmt_param(pm["chirp_mass_source"]) if "chirp_mass_source" in pm else "-"
        mf = _fmt_param(pm["final_mass_source"]) if "final_mass_source" in pm else "-"
        dl = _fmt_param(pm["luminosity_distance"]) if "luminosity_distance" in pm else "-"
        dets_s = ",".join(ev["detectors"]) if ev["detectors"] else "-"
        lines.append(f"| {ev['name']} | {ev['catalog']} | {dets_s} | {mc} | {mf} | {dl} |")
    lines += [
        "",
        "個別イベントの GCN リンクや詳細は `gw_events(event_name=\"GW150914\")` で取得できます。",
        "出典: Gravitational Wave Open Science Center (https://gwosc.org, CC BY 4.0)",
    ]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "schema": "gwosc/1",
            "source": SOURCE,
            "catalog": cat_q,
            "detector_filter": det_q,
            "total": total,
            "shown": len(events),
            "events": events,
        },
    )

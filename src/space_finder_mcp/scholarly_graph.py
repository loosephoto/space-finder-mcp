"""学術補助・研究グラフ・宇宙生物学・コードレジストリ横断ツール（認証不要）。

2026-12 実測 200 OK の 7 ソースを 1 ツールで統合:
- `citations`: OpenCitations Meta v1 / Index v2（DOI の被引用数・メタデータ）
- `ror`: ROR API v2（研究機関 ID・所在地・公式 URL）
- `orcid`: ORCID Public API v3.0（研究者 ID 検索）
- `ascl`: Astrophysics Source Code Library（`/code/json` 4,144 件・7 日ディスクキャッシュ）
- `osdr`: NASA Open Science Data Repository（宇宙生物学・GeneLab/ALSDA）
- `dryad`: Dryad API v2（オープン研究データセット）
- `hal`: HAL Open Archive API（仏 CNRS/CNES 系文献）
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import CACHE_ROOT, TTL_DAILY, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_array, json_object

UA = {"User-Agent": "space-finder-mcp/0.70 (MCP; Scholarly Graph)", "Accept": "application/json"}
ASCL_CACHE_TTL = 7 * 86400


def _esc(val) -> str:
    return str(val or "").replace("|", "\\|")


def _bare_doi(val: str) -> str:
    s = str(val or "").strip()
    return re.sub(r"^(?:https?://)?(?:dx\.)?doi\.org/|^doi:", "", s, flags=re.I).strip()


def _citations(query: str) -> CallToolResult:
    doi = _bare_doi(query)
    if not doi:
        return CallToolResult(
            content=[TextContent(type="text", text="DOI を指定してください（例: 10.1038/nature12373）。")],
            structuredContent={"error": "missing doi", "source": "opencitations"},
        )
    try:
        rc = requests.get(f"https://api.opencitations.net/index/v2/citation-count/doi:{doi}", headers=UA, timeout=(10, 20))
        rc.raise_for_status()
        cnt_arr = json_array(rc)
        count = as_int((cnt_arr[0] or {}).get("count"), None) if cnt_arr and isinstance(cnt_arr[0], dict) else None
        rm = requests.get(f"https://api.opencitations.net/meta/v1/metadata/doi:{doi}", headers=UA, timeout=(10, 20))
        rm.raise_for_status()
        meta_arr = json_array(rm)
        meta = meta_arr[0] if meta_arr and isinstance(meta_arr[0], dict) else {}
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"OpenCitations への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "opencitations", "doi": doi},
        )
    title = str(meta.get("title") or "-")
    pub_date = str(meta.get("pub_date") or "-")
    author = str(meta.get("author") or "-")
    venue = str(meta.get("venue") or "-")
    lines = [
        f"📈 **OpenCitations 引用情報**: `https://doi.org/{doi}`",
        f"被引用数: **{count if count is not None else '不明'}**",
        f"題名: {title}",
        f"著者: {author[:160]}",
        f"掲載誌: {venue[:120]} ／ 発行: {pub_date}",
        "",
        "出典: OpenCitations Meta v1 / Index v2 (https://api.opencitations.net)",
    ]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "schema": "scholarly_graph/1", "source": "citations", "doi": doi,
            "citation_count": count, "metadata": meta,
        },
    )


def _ror(query: str, limit: int) -> CallToolResult:
    try:
        r = requests.get("https://api.ror.org/v2/organizations", params={"query": query}, headers=UA, timeout=(10, 20))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"ROR API への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "ror"},
        )
    items = [it for it in as_list(d.get("items")) if isinstance(it, dict)]
    if not items:
        return CallToolResult(
            content=[TextContent(type="text", text=f"ROR で '{query}' に一致する機関は 0 件でした。")],
            structuredContent={"schema": "scholarly_graph/1", "source": "ror", "total": 0, "items": []},
        )
    shown = items[:limit]
    records = []
    lines = [
        f"🏛️ **ROR 研究機関検索（'{query}'）**: 全 {d.get('number_of_results') or len(items)} 件中 {len(shown)} 件",
        "", "| ROR ID | 機関名 | 国 | サイト |", "|---|---|---|---|",
    ]
    for it in shown:
        rid = str(it.get("id") or "")
        names = [n.get("value") for n in as_list(it.get("names")) if isinstance(n, dict) and n.get("value")]
        disp_name = next((n for n in names if len(n) < 60), names[0] if names else "-")
        locs = [l for l in as_list(it.get("locations")) if isinstance(l, dict)]
        country = ((locs[0].get("geonames_details") or {}).get("country_name")) if locs else "-"
        links = [lk for lk in as_list(it.get("links")) if isinstance(lk, dict) and lk.get("type") == "website"]
        site = str(links[0].get("value") or "-") if links else "-"
        records.append({"id": rid, "name": disp_name, "country": country, "website": site})
        lines.append(f"| {rid} | {_esc(disp_name)[:48]} | {_esc(country)} | {site} |")
    lines += ["", "出典: Research Organization Registry v2 (https://api.ror.org)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "scholarly_graph/1", "source": "ror", "total": d.get("number_of_results"), "shown": len(records), "items": records},
    )


def _orcid(query: str, limit: int) -> CallToolResult:
    try:
        r = requests.get("https://pub.orcid.org/v3.0/search/", params={"q": query, "rows": limit}, headers=UA, timeout=(10, 20))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"ORCID API への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "orcid"},
        )
    res = [it for it in as_list(d.get("result")) if isinstance(it, dict)]
    if not res:
        return CallToolResult(
            content=[TextContent(type="text", text=f"ORCID で '{query}' に一致する研究者は 0 件でした。")],
            structuredContent={"schema": "scholarly_graph/1", "source": "orcid", "total": 0, "items": []},
        )
    records = []
    lines = [
        f"🧑‍🔬 **ORCID 研究者検索（'{query}'）**: 全 {d.get('num-found') or len(res)} 件中 {len(res)} 件",
        "", "| ORCID iD | プロフィール URL |", "|---|---|",
    ]
    for it in res[:limit]:
        oid = it.get("orcid-identifier") or {}
        path = str(oid.get("path") or "")
        uri = str(oid.get("uri") or f"https://orcid.org/{path}")
        records.append({"orcid": path, "uri": uri})
        lines.append(f"| {path} | {uri} |")
    lines += ["", "出典: ORCID Public API v3.0 (https://pub.orcid.org)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "scholarly_graph/1", "source": "orcid", "total": d.get("num-found"), "shown": len(records), "items": records},
    )


def _load_ascl_catalog() -> dict:
    cache_path = os.path.join(CACHE_ROOT, "ascl_catalog.json")
    try:
        if os.path.isfile(cache_path) and (time.time() - os.path.getmtime(cache_path)) < ASCL_CACHE_TTL:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                return data
    except Exception:
        pass
    r = requests.get("https://ascl.net/code/json", headers=UA, timeout=(15, 35))
    r.raise_for_status()
    data = json_object(r)
    if data:
        try:
            os.makedirs(CACHE_ROOT, exist_ok=True)
            tmp = cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, cache_path)
        except Exception:
            pass
    return data


def _ascl(query: str, limit: int) -> CallToolResult:
    try:
        cat = _load_ascl_catalog()
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"ASCL カタログ取得に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "ascl"},
        )
    ql = query.lower()
    hits = []
    for entry in cat.values():
        if not isinstance(entry, dict):
            continue
        blob = " ".join([
            str(entry.get("title") or ""),
            str(entry.get("abstract") or ""),
            str(entry.get("ascl_id") or ""),
        ]).lower()
        if ql in blob:
            hits.append({
                "ascl_id": entry.get("ascl_id"),
                "title": entry.get("title"),
                "credit": entry.get("credit"),
                "url": f"https://ascl.net/{entry.get('ascl_id')}" if entry.get("ascl_id") else None,
            })
    shown = hits[:limit]
    if not shown:
        return CallToolResult(
            content=[TextContent(type="text", text=f"ASCL（全 {len(cat)} 件）で '{query}' に一致するコードは 0 件でした。")],
            structuredContent={"schema": "scholarly_graph/1", "source": "ascl", "total": 0, "items": []},
        )
    lines = [
        f"💻 **ASCL 天文学研究コード（'{query}'）**: 該当 {len(hits)} 件中 {len(shown)} 件（母数 {len(cat)} 件）",
        "", "| ASCL ID | タイトル | 著者 |", "|---|---|---|",
    ]
    for it in shown:
        lines.append(f"| {it['ascl_id']} | {_esc(it['title'])[:52]} | {_esc(it['credit'])[:32]} |")
    lines += ["", "出典: Astrophysics Source Code Library (https://ascl.net)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "scholarly_graph/1", "source": "ascl", "total": len(hits), "shown": len(shown), "items": shown},
    )


def _osdr(query: str, limit: int) -> CallToolResult:
    try:
        r = requests.get("https://osdr.nasa.gov/osdr/data/search", params={"term": query, "size": limit}, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"NASA OSDR への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "osdr"},
        )
    hits_obj = d.get("hits") or {}
    total = hits_obj.get("total")
    hits = [h for h in as_list(hits_obj.get("hits")) if isinstance(h, dict)]
    if not hits:
        return CallToolResult(
            content=[TextContent(type="text", text=f"NASA OSDR で '{query}' に一致する研究は 0 件でした。")],
            structuredContent={"schema": "scholarly_graph/1", "source": "osdr", "total": 0, "items": []},
        )
    records = []
    lines = [
        f"🧬 **NASA OSDR 宇宙生物学データ（'{query}'）**: 全 {total if total is not None else '?'} 件中 {len(hits)} 件",
        "", "| Accession | 題名 | 生物種 | プラットフォーム |", "|---|---|---|---|",
    ]
    for h in hits[:limit]:
        s = h.get("_source") or {}
        acc = str(s.get("Accession") or "-")
        title = _esc(s.get("Study Title") or s.get("Project Title") or "-")[:50]
        org = _esc(s.get("Organism") or "-")[:24]
        plat = _esc(s.get("Experiment Platform") or "-")[:20]
        records.append({"accession": acc, "title": s.get("Study Title") or s.get("Project Title"), "organism": s.get("Organism"), "url": s.get("Authoritative Source URL")})
        lines.append(f"| {acc} | {title} | {org} | {plat} |")
    lines += ["", "出典: NASA Open Science Data Repository (https://osdr.nasa.gov)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "scholarly_graph/1", "source": "osdr", "total": total, "shown": len(records), "items": records},
    )


def _dryad(query: str, limit: int) -> CallToolResult:
    try:
        r = requests.get("https://datadryad.org/api/v2/search", params={"q": query, "per_page": limit}, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"Dryad API への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "dryad"},
        )
    ds = [x for x in as_list((d.get("_embedded") or {}).get("stash:datasets")) if isinstance(x, dict)]
    if not ds:
        return CallToolResult(
            content=[TextContent(type="text", text=f"Dryad で '{query}' に一致するデータセットは 0 件でした。")],
            structuredContent={"schema": "scholarly_graph/1", "source": "dryad", "total": 0, "items": []},
        )
    records = []
    lines = [
        f"📦 **Dryad 研究データセット（'{query}'）**: 全 {d.get('total') or len(ds)} 件中 {len(ds)} 件",
        "", "| 識別子 | 題名 | 公開日 |", "|---|---|---|",
    ]
    for it in ds[:limit]:
        ident = str(it.get("identifier") or "-")
        title = _esc(it.get("title") or "-")[:56]
        dt = str(it.get("publicationDate") or "-")
        records.append({"identifier": ident, "title": it.get("title"), "publication_date": dt, "url": it.get("sharingLink")})
        lines.append(f"| {ident} | {title} | {dt} |")
    lines += ["", "出典: Dryad Data Repository API v2 (https://datadryad.org)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "scholarly_graph/1", "source": "dryad", "total": d.get("total"), "shown": len(records), "items": records},
    )


def _hal(query: str, limit: int) -> CallToolResult:
    try:
        r = requests.get(
            "https://api.archives-ouvertes.fr/search/",
            params={"q": query, "rows": limit, "wt": "json", "fl": "docid,title_s,authFullName_s,publicationDateY_i,doiId_s,uri_s"},
            headers=UA, timeout=(10, 25),
        )
        r.raise_for_status()
        resp = (json_object(r).get("response")) or {}
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"HAL Open Archive への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "hal"},
        )
    docs = [x for x in as_list(resp.get("docs")) if isinstance(x, dict)]
    if not docs:
        return CallToolResult(
            content=[TextContent(type="text", text=f"HAL で '{query}' に一致する文献は 0 件でした。")],
            structuredContent={"schema": "scholarly_graph/1", "source": "hal", "total": 0, "items": []},
        )
    records = []
    lines = [
        f"📚 **HAL Open Archive（'{query}'）**: 全 {resp.get('numFound') or len(docs)} 件中 {len(docs)} 件",
        "", "| 年 | 題名 | 著者 | DOI / URI |", "|---|---|---|---|",
    ]
    for it in docs[:limit]:
        titles = as_list(it.get("title_s"))
        title = _esc(titles[0] if titles else "-")[:52]
        auths = [str(a) for a in as_list(it.get("authFullName_s"))]
        who = _esc(", ".join(auths[:2]))[:28]
        yr = str(it.get("publicationDateY_i") or "-")
        link = f"https://doi.org/{it['doiId_s']}" if it.get("doiId_s") else str(it.get("uri_s") or "-")
        records.append({"docid": it.get("docid"), "title": titles[0] if titles else None, "year": it.get("publicationDateY_i"), "url": link})
        lines.append(f"| {yr} | {title} | {who or '-'} | {link} |")
    lines += ["", "出典: HAL Open Archive (https://api.archives-ouvertes.fr)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "scholarly_graph/1", "source": "hal", "total": resp.get("numFound"), "shown": len(records), "items": records},
    )


@ttl_cache(TTL_DAILY, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def scholarly_graph(
    source: str = "ror",
    query: Optional[str] = None,
    limit: int = 10,
) -> CallToolResult:
    """学術補助 API（引用数・機関ID・研究者ID・天文コード・宇宙生物学・データセット・仏 HAL）を横断検索する（認証不要）。

    対応ソース:
    - `citations`: OpenCitations Meta v1 / Index v2（query に DOI を指定）
    - `ror`: ROR API v2（研究機関 ID）
    - `orcid`: ORCID Public API v3.0（研究者 ID）
    - `ascl`: Astrophysics Source Code Library（天文学コード 4,144 件・7日キャッシュ）
    - `osdr`: NASA OSDR（宇宙生物学・微小重力実験）
    - `dryad`: Dryad API v2（オープン研究データセット）
    - `hal`: HAL Open Archive API（仏 CNRS/CNES 系文献）

    例:「JAXAのROR ID」「10.1038/nature12373の被引用数」「ASCLでorbit検索」「NASA OSDRでmars」

    Args:
        source: "ror"（既定）/ "citations" / "orcid" / "ascl" / "osdr" / "dryad" / "hal"。
        query: 検索語（citations の場合は DOI）。
        limit: 返す最大件数（既定 10、最大 30）。
    """
    skey = str(source or "ror").strip().lower()
    q = str(query or "").strip()
    lim = as_int(limit, 10, 1, 30)
    if not q:
        return CallToolResult(
            content=[TextContent(type="text", text="検索語（query）を指定してください（citations は DOI）。")],
            structuredContent={"error": "missing query", "source": skey},
        )
    if skey == "citations":
        return _citations(q)
    if skey == "ror":
        return _ror(q, lim)
    if skey == "orcid":
        return _orcid(q, lim)
    if skey == "ascl":
        return _ascl(q, lim)
    if skey == "osdr":
        return _osdr(q, lim)
    if skey == "dryad":
        return _dryad(q, lim)
    if skey == "hal":
        return _hal(q, lim)
    return CallToolResult(
        content=[TextContent(type="text", text=f"未知のソース '{skey}'。指定可: citations, ror, orcid, ascl, osdr, dryad, hal")],
        structuredContent={"error": "unknown source", "source": skey},
    )

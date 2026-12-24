"""補助宇宙データソース横断（GFZ Potsdam Kp / SDSS DR18 / ESA PSA / Europlanet VESPA）。

すべて認証不要（2026-12 実測 200 OK）:
- `gfz_kp`: GFZ Potsdam Kp JSON API（CC BY 4.0、Kp/ap/Ap/Cp/C9/Hp30/Hp60/SN/Fobs/Fadj）
- `sdss`: SDSS SkyServer DR18 SQL API（可視光サーベイ・SELECT のみ）
- `psa`: ESA Planetary Science Archive（EPN-TAP）
- `vespa`: Europlanet VESPA（EPN-TAP）
"""
from __future__ import annotations

import csv
import io
import re
from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_array, json_object

UA = {"User-Agent": "space-finder-mcp/0.70 (MCP; Extra Archives)", "Accept": "*/*"}
GFZ_INDICES = ("Kp", "ap", "Ap", "Cp", "C9", "Hp30", "Hp60", "ap30", "ap60", "SN", "Fobs", "Fadj")
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|EXEC|EXECUTE|INTO)\b",
    re.I,
)


def _esc(val) -> str:
    return str(val or "").replace("|", "\\|")


def _validate_select(sql: str) -> Optional[str]:
    s = sql.strip()
    if not re.match(r"^SELECT\b", s, re.I):
        return "SQL は SELECT クエリのみ許可されています。"
    if ";" in s:
        return "セミコロン（複数文）は使えません。"
    if _FORBIDDEN_SQL_RE.search(s):
        return "変更系キーワードが含まれているため拒否しました。"
    return None


def _gfz_default_window():
    """gfz_kp の既定期間（直近 2 日間 UTC）。

    以前は 2026-12-01〜02 に固定されていたため、時間が経つほど古い窓を返していた
    （実測 2026-12-22）。実行時刻基準の直近窓にする（GFZ は現在〜過去数日分を返す）。
    """
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    return ((now - _dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            now.strftime("%Y-%m-%dT%H:%M:%SZ"))


def _gfz_kp(index: str, start: Optional[str], end: Optional[str], limit: int) -> CallToolResult:
    raw_idx = str(index or "Kp").strip() or "Kp"
    idx = {n.lower(): n for n in GFZ_INDICES}.get(raw_idx.lower())
    if idx is None:
        return CallToolResult(
            content=[TextContent(type="text", text="未知の指数 '{}' です。指定可: {}".format(
                raw_idx[:40], ", ".join(GFZ_INDICES)))],
            structuredContent={"error": "unknown index", "source": "gfz_kp",
                               "index": raw_idx[:40], "valid": list(GFZ_INDICES)},
        )
    st = str(start or "").strip() or _gfz_default_window()[0]
    en = str(end or "").strip() or _gfz_default_window()[1]
    try:
        r = requests.get("https://kp.gfz.de/app/json/", params={"start": st, "end": en, "index": idx}, headers=UA, timeout=(10, 25))
        r.raise_for_status()
        d = json_object(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"GFZ Potsdam Kp API への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "kp.gfz.de"},
        )
    times = as_list(d.get("datetime"))
    vals = as_list(d.get(idx))
    if not times or not vals:
        return CallToolResult(
            content=[TextContent(type="text", text=f"GFZ `{idx}`（{st}〜{en}）のデータはありませんでした。")],
            structuredContent={"schema": "extra_archives/1", "source": "gfz_kp", "index": idx, "shown": 0, "rows": []},
        )
    rows = [{"datetime": t, idx: v} for t, v in zip(times, vals)]
    shown = rows[:limit]
    lines = [
        f"🧲 **GFZ Potsdam 地磁気・太陽指数 `{idx}`**（{st} 〜 {en} / 全 {len(rows)} 件中 {len(shown)} 件）",
        "", f"| 時刻 (UTC) | {idx} |", "|---|---|",
    ]
    for row in shown:
        lines.append(f"| {row['datetime']} | {row[idx]} |")
    lines += ["", "出典: GFZ Helmholtz Centre Potsdam (https://kp.gfz.de, CC BY 4.0)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "extra_archives/1", "source": "gfz_kp", "index": idx, "total": len(rows), "shown": len(shown), "rows": shown},
    )


def _sdss(sql: Optional[str], limit: int) -> CallToolResult:
    q = str(sql or f"SELECT TOP {limit} objid,ra,dec,u,g,r FROM PhotoObj").strip()
    err = _validate_select(q)
    if err:
        return CallToolResult(
            content=[TextContent(type="text", text=err)],
            structuredContent={"error": "invalid sql", "source": "sdss"},
        )
    try:
        r = requests.get(
            "https://skyserver.sdss.org/dr18/SkyServerWS/SearchTools/SqlSearch",
            params={"cmd": q, "format": "json"}, headers=UA, timeout=(10, 25),
        )
        r.raise_for_status()
        arr = json_array(r)
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"SDSS SkyServer DR18 への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": "sdss"},
        )
    rows = as_list((arr[0] if arr and isinstance(arr[0], dict) else {}).get("Rows"))
    dict_rows = [x for x in rows if isinstance(x, dict)]
    if not dict_rows:
        return CallToolResult(
            content=[TextContent(type="text", text="SDSS DR18 クエリの結果は 0 件でした。")],
            structuredContent={"schema": "extra_archives/1", "source": "sdss", "shown": 0, "rows": []},
        )
    shown = dict_rows[:limit]
    cols = list(shown[0].keys())[:7]
    lines = [
        f"✨ **SDSS SkyServer DR18**: {len(shown)} 件表示",
        "", "| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * len(cols)) + "|",
    ]
    for row in shown:
        lines.append("| " + " | ".join(_esc(row.get(c))[:24] for c in cols) + " |")
    lines += ["", "出典: SDSS SkyServer DR18 (https://skyserver.sdss.org/dr18/)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "extra_archives/1", "source": "sdss", "query": q, "columns": cols, "shown": len(shown), "rows": shown},
    )


def _epn_tap(source_key: str, url: str, label: str, query: Optional[str], limit: int) -> CallToolResult:
    sql_in = str(query or "").strip()
    if sql_in and re.match(r"^SELECT\b", sql_in, re.I):
        err = _validate_select(sql_in)
        if err:
            return CallToolResult(
                content=[TextContent(type="text", text=err)],
                structuredContent={"error": "invalid adql", "source": source_key},
            )
        adql = sql_in
    else:
        where = ""
        if sql_in:
            safe = re.sub(r"[^A-Za-z0-9_.\-]", "", sql_in)
            if safe:
                where = f" WHERE table_name LIKE '%{safe}%'"
        adql = f"SELECT TOP {limit} table_name FROM TAP_SCHEMA.tables{where}"
    try:
        r = requests.get(
            url,
            params={"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "csv", "QUERY": adql},
            headers=UA, timeout=(10, 25),
        )
        r.raise_for_status()
        parsed = list(csv.reader(io.StringIO(r.text.lstrip())))
    except requests.RequestException as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{label} への接続に失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "source": source_key},
        )
    if len(parsed) <= 1:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{label} で該当データは 0 件でした。")],
            structuredContent={"schema": "extra_archives/1", "source": source_key, "shown": 0, "rows": []},
        )
    cols = [c.strip() for c in parsed[0]][:7]
    rows = [row[:len(cols)] for row in parsed[1:limit + 1]]
    lines = [
        f"🪐 **{label}**: {len(rows)} 件表示",
        "", "| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * len(cols)) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_esc(c)[:36] for c in row) + " |")
    lines += ["", f"出典: {label} ({url})"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"schema": "extra_archives/1", "source": source_key, "query": adql, "columns": cols, "shown": len(rows), "rows": rows},
    )


@ttl_cache(TTL_DAILY, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def extra_archives(
    source: str = "gfz_kp",
    query: Optional[str] = None,
    index: str = "Kp",
    start: Optional[str] = None,
    end: Optional[str] = None,
    limit: int = 12,
) -> CallToolResult:
    """補助アーカイブ（GFZ Potsdam Kp / SDSS DR18 / ESA PSA / Europlanet VESPA）を検索する（認証不要）。

    例:「GFZのKp指数」「SDSS DR18の測光データ」「VESPAの惑星テーブル」「ESA PSAのテーブル」

    Args:
        source: "gfz_kp"（既定）/ "sdss" / "psa" / "vespa"。
        query: sdss は SELECT SQL、psa/vespa はテーブル名フィルタまたは SELECT ADQL。
        index: GFZ の指数名（Kp, ap, Ap, Cp, C9, Hp30, Hp60, SN, Fobs, Fadj）。
        start: GFZ の開始時刻（ISO8601）。
        end: GFZ の終了時刻（ISO8601）。
        limit: 返す最大件数（既定 12、最大 50）。
    """
    skey = str(source or "gfz_kp").strip().lower()
    lim = as_int(limit, 12, 1, 50)
    if skey == "gfz_kp":
        return _gfz_kp(index, start, end, lim)
    if skey == "sdss":
        return _sdss(query, lim)
    if skey == "psa":
        return _epn_tap("psa", "https://archives.esac.esa.int/psa-tap/tap/sync", "ESA PSA (EPN-TAP)", query, lim)
    if skey == "vespa":
        return _epn_tap("vespa", "http://vespa-ae.oma.be/tap/sync", "Europlanet VESPA (EPN-TAP)", query, lim)
    return CallToolResult(
        content=[TextContent(type="text", text=f"未知のソース '{skey}'。指定可: gfz_kp, sdss, psa, vespa")],
        structuredContent={"error": "unknown source", "source": skey},
    )

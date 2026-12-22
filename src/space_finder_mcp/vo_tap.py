"""IVOA TAP / ADQL 共通クライアント（認証不要・7 アーカイブ横断）。

対象アーカイブ（2026-12 実測）:
- `gaia`: ESA Gaia Archive（`gaiadr3.gaia_source` / `gaiadr4.*` 120 テーブル）
- `heasarc`: NASA HEASARC（X 線・γ 線・CMB・`xmmmaster` 等）※VOTable XML を返す
- `irsa`: NASA/IPAC IRSA（赤外 `fp_psc` 2MASS 等）
- `ned`: NASA/IPAC NED（系外銀河）
- `euclid`: ESA Euclid Archive（`q1.mer_catalogue` / `q1.phz_catalogue` / `q1.spe_catalogue`）
- `esasky`: ESA ESASky（多波長横断・重力波連携テーブル等）
- `eso`: ESO Science Archive（`ivoa.ObsCore`）

実測で応答形式が CSV / JSON / VOTable XML と混在するため、Content-Type と先頭バイトで
自動判別して正規化する。ADQL は読み取り専用（SELECT のみ）に制限する。
"""
from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import TTL_DAILY, TTL_SHORT, is_empty_result, is_error_result, ttl_cache
from .input_utils import as_float, as_int, error_brief
from .name_common import resolve_object

UA = {"User-Agent": "space-finder-mcp/0.68 (MCP; VO-TAP)", "Accept": "*/*"}

ARCHIVES = {
    "gaia": {
        "label": "ESA Gaia Archive",
        "url": "https://gea.esac.esa.int/tap-server/tap/sync",
        "default_table": "gaiadr3.gaia_source",
        "default_cols": "source_id,ra,dec,parallax,pmra,pmdec,phot_g_mean_mag",
        "ra_col": "ra",
        "dec_col": "dec",
        "format": "csv",
        "credit": "ESA Gaia Archive (https://gea.esac.esa.int)",
        "note": "DR3 は `gaiadr3.gaia_source`、DR4 は `gaiadr4.*`（例 `gaiadr4.all_source_astrometry`）。",
    },
    "heasarc": {
        "label": "NASA HEASARC",
        "url": "https://heasarc.gsfc.nasa.gov/xamin/vo/tap/sync",
        "default_table": "xmmmaster",
        "default_cols": "name,obsid,ra,dec,estimated_exposure,time",
        "ra_col": "ra",
        "dec_col": "dec",
        "coord_frame": "ICRS",
        "format": "text",
        "credit": "NASA HEASARC (https://heasarc.gsfc.nasa.gov)",
        "note": "X線/γ線/CMB（Chandra / XMM / Swift / Fermi 等）。`FORMAT=text`（パイプ区切り）で取得。",
    },
    "irsa": {
        "label": "NASA/IPAC IRSA",
        "url": "https://irsa.ipac.caltech.edu/TAP/sync",
        "default_table": "fp_psc",
        "default_cols": "designation,ra,dec,j_m,h_m,k_m",
        "ra_col": "ra",
        "dec_col": "dec",
        "coord_frame": "J2000",
        "format": "csv",
        "credit": "NASA/IPAC IRSA (https://irsa.ipac.caltech.edu)",
        "note": "2MASS / WISE / Spitzer 等の赤外サーベイ（fp_psc は混雑時に 25〜40 秒かかる場合あり）。",
    },
    "ned": {
        "label": "NASA/IPAC NED",
        "url": "https://ned.ipac.caltech.edu/tap/sync",
        "default_table": "objdir",
        "default_cols": "*",
        "ra_col": "ra",
        "dec_col": "dec",
        "coord_frame": "ICRS",
        "format": "csv",
        "credit": "NASA/IPAC Extragalactic Database (https://ned.ipac.caltech.edu)",
        "note": "系外銀河・赤方偏移・多波長カタログ。テーブル名は `table_filter` で確認可。",
    },
    "euclid": {
        "label": "ESA Euclid Archive",
        "url": "https://eas.esac.esa.int/tap-server/tap/sync",
        "default_table": "q1.mer_catalogue",
        "default_cols": "*",
        "ra_col": "right_ascension",
        "dec_col": "declination",
        "coord_frame": "ICRS",
        "format": "csv",
        "credit": "ESA Euclid Archive (https://eas.esac.esa.int)",
        "note": "Euclid Q1 カタログ（`q1.mer_catalogue` / `q1.phz_catalogue` / `q1.spe_catalogue`）。",
    },
    "esasky": {
        "label": "ESA ESASky",
        "url": "https://sky.esa.int/esasky-tap/tap/sync",
        "default_table": "observations.mv_cheops_obs_fdw",
        "default_cols": "targname,ra_deg,dec_deg,obs_id,mag_chps",
        "ra_col": "ra_deg",
        "dec_col": "dec_deg",
        "coord_frame": "ICRS",
        "format": "csv",
        "credit": "ESA ESASky (https://sky.esa.int)",
        "note": "ESA 宇宙望遠鏡・外部アーカイブ横断 TAP（JWST/HST/XMM 等は `table_filter` で確認）。",
    },
    "eso": {
        "label": "ESO Science Archive",
        "url": "https://archive.eso.org/tap_obs/sync",
        "default_table": "ivoa.ObsCore",
        "default_cols": "target_name,instrument_name,s_ra,s_dec,t_exptime,dp_id",
        "ra_col": "s_ra",
        "dec_col": "s_dec",
        "coord_frame": "ICRS",
        "format": "csv",
        "credit": "ESO Science Archive (https://archive.eso.org)",
        "note": "VLT/La Silla/Paranal の観測アーカイブ（空間検索が重い場合は adql に `WHERE target_name='M31'` を推奨）。",
    },
}

_SAFE_TABLE_RE = re.compile(r"^[A-Za-z0-9_.\"]+$")
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|EXEC|EXECUTE|INTO)\b",
    re.I,
)


def _strip_xml_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _votable_has_binary(root) -> bool:
    """VOTable に BINARY/STREAM データがあるか（未対応形式の検出）。"""
    for el in root.iter():
        if _strip_xml_ns(el.tag) in ("BINARY", "STREAM"):
            return True
    return False


def _parse_votable(text: str) -> tuple[list[str], list[list]]:
    raw = text.encode("utf-8") if isinstance(text, str) else text
    root = ET.fromstring(raw)
    cols: list[str] = []
    rows: list[list] = []
    if _votable_has_binary(root):
        raise ValueError("VOTable の BINARY/STREAM 形式には未対応です（TABLEDATA 形式で再取得してください）")
    for el in root.iter():
        nm = _strip_xml_ns(el.tag)
        if nm == "INFO" and el.attrib.get("name") == "QUERY_STATUS" and el.attrib.get("value", "").upper() == "ERROR":
            raise ValueError((el.text or "TAP QUERY_STATUS=ERROR").strip())
        if nm == "FIELD" and not rows:
            cols.append(el.attrib.get("name") or el.attrib.get("ID") or f"col{len(cols)}")
        elif nm == "TR":
            rows.append(["".join(td.itertext()).strip() for td in el if _strip_xml_ns(td.tag) == "TD"])
    return cols, rows


def _parse_tap_response(resp) -> tuple[list[str], list[list]]:
    """TAP 応答（JSON / CSV / VOTable XML）を (columns, rows) に正規化する。"""
    text = (getattr(resp, "text", "") or "").lstrip()
    ctype = (getattr(resp, "headers", {}) or {}).get("Content-Type", "").lower()
    if not text:
        return [], []
    if text.startswith("{") or "json" in ctype:
        try:
            d = resp.json()
        except ValueError:
            return [], []
        if isinstance(d, dict) and "metadata" in d and "data" in d:
            cols = [str(m.get("name") or f"col{i}") for i, m in enumerate(d.get("metadata") or []) if isinstance(m, dict)]
            rows = [list(r) if isinstance(r, list) else [r] for r in (d.get("data") or [])]
            return cols, rows
        return [], []
    if text.startswith("<") or "xml" in ctype or "votable" in ctype:
        try:
            return _parse_votable(text)
        except ET.ParseError:
            return [], []
        except ValueError:
            raise
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines and "|" in lines[0] and "," not in lines[0]:
        return [c.strip() for c in lines[0].split("|")], [[c.strip() for c in ln.split("|")] for ln in lines[1:]]
    reader = csv.reader(io.StringIO(text))
    all_rows = list(reader)
    if not all_rows:
        return [], []
    return [c.strip() for c in all_rows[0]], all_rows[1:]


def _validate_adql(adql: str) -> Optional[str]:
    s = adql.strip()
    if not re.match(r"^SELECT\b", s, re.I):
        return "ADQL は SELECT クエリのみ許可されています。"
    if ";" in s:
        return "ADQL にセミコロン（複数文）は使えません。"
    if _FORBIDDEN_SQL_RE.search(s):
        return "ADQL に変更系キーワードが含まれているため拒否しました。"
    return None


@ttl_cache(TTL_DAILY, maxsize=32, skip_if=lambda v: not v[1])
def _list_tables(archive_key: str, pattern: Optional[str], limit: int) -> tuple[list[str], list[list]]:
    arc = ARCHIVES[archive_key]
    where = ""
    if pattern:
        safe = re.sub(r"[^A-Za-z0-9_.\-]", "", pattern)
        if safe:
            where = f" WHERE table_name LIKE '%{safe}%'"
    q = f"SELECT TOP {limit} table_name FROM TAP_SCHEMA.tables{where}"
    r = requests.get(
        arc["url"],
        params={"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": arc["format"], "QUERY": q},
        headers=UA,
        timeout=(10, 25),
    )
    r.raise_for_status()
    return _parse_tap_response(r)


@ttl_cache(TTL_SHORT, maxsize=64, skip_if=lambda r: is_error_result(r) or is_empty_result(r))
def archive_search(
    archive: str = "gaia",
    target: Optional[str] = None,
    ra: Optional[float] = None,
    dec: Optional[float] = None,
    radius_deg: float = 0.05,
    table: Optional[str] = None,
    table_filter: Optional[str] = None,
    adql: Optional[str] = None,
    limit: int = 10,
) -> CallToolResult:
    """IVOA TAP / ADQL で 7 つの主要天文アーカイブを横断検索する（認証不要）。

    対応アーカイブ:
    - `gaia` (ESA Gaia Archive: DR3 `gaiadr3.gaia_source` / DR4 `gaiadr4.*`)
    - `heasarc` (NASA HEASARC: X 線・γ 線・CMB・XRISM/Chandra/XMM 等)
    - `irsa` (NASA/IPAC IRSA: 赤外 2MASS/WISE/Spitzer)
    - `ned` (NASA/IPAC NED: 系外銀河)
    - `euclid` (ESA Euclid Archive: `q1.mer_catalogue` 等)
    - `esasky` (ESA ESASky: 多波長横断)
    - `eso` (ESO Science Archive: `ivoa.ObsCore`)

    例:「Gaia の M31 周辺天体」「Gaia DR4 のテーブル一覧」「HEASARC の M31 X 線観測」「Euclid Q1 のテーブル」

    Args:
        archive: "gaia"（既定）/ "heasarc" / "irsa" / "ned" / "euclid" / "esasky" / "eso"。
        target: 天体名（例 "M31", "Sirius"）。ra/dec 省略時に Sesame で座標解決する。
        ra: 赤経（度、0〜360）。
        dec: 赤緯（度、-90〜90）。
        radius_deg: コーン検索の半径（度、既定 0.05、最大 5.0）。
        table: 検索テーブル名（省略時は各アーカイブの代表テーブル）。
        table_filter: 指定時はテーブル一覧検索モード（例 "gaiadr4", "xrism", "q1."）。
        adql: 直接実行する SELECT 文（読み取り専用・セミコロン不可）。
        limit: 返す最大行数（既定 10、最大 50）。
    """
    akey = str(archive or "gaia").strip().lower()
    if akey not in ARCHIVES:
        return CallToolResult(
            content=[TextContent(type="text", text=f"未知のアーカイブ '{akey}'。指定可: {', '.join(ARCHIVES)}")],
            structuredContent={"error": "unknown archive", "archive": akey, "available_archives": list(ARCHIVES)},
        )
    arc = ARCHIVES[akey]
    lim = as_int(limit, 10, 1, 50)

    # ---- テーブル一覧モード ----
    tf = str(table_filter or "").strip()
    if tf or (not adql and not target and ra is None and dec is None):
        try:
            cols, rows = _list_tables(akey, tf or None, lim)
        except (requests.RequestException, ValueError) as e:
            return CallToolResult(
                content=[TextContent(type="text", text=f"{arc['label']} のテーブル一覧取得に失敗しました: {error_brief(e)}")],
                structuredContent={"error": str(e), "archive": akey, "source": arc["url"]},
            )
        shown = rows[:lim]
        lines = [
            f"🔭 **{arc['label']} テーブル一覧**" + (f"（フィルタ '{tf}'）" if tf else "") + f": {len(shown)} 件",
            "",
            "| テーブル名 |",
            "|---|",
        ]
        for r in shown:
            nm = str(r[0]) if r else ""
            lines.append(f"| {nm} |")
        lines += ["", arc["note"], f"出典: {arc['credit']}"]
        return CallToolResult(
            content=[TextContent(type="text", text="\n".join(lines))],
            structuredContent={
                "schema": "votap/1",
                "archive": akey,
                "mode": "tables",
                "table_filter": tf or None,
                "columns": cols,
                "shown": len(shown),
                "rows": shown,
                "source": arc["url"],
            },
        )

    # ---- クエリ組み立て ----
    query_str = ""
    resolved_info = None
    if adql:
        q_in = str(adql).strip()
        err = _validate_adql(q_in)
        if err:
            return CallToolResult(
                content=[TextContent(type="text", text=err)],
                structuredContent={"error": "invalid adql", "archive": akey},
            )
        query_str = q_in
    else:
        ra_v = as_float(ra, None, 0.0, 360.0) if ra is not None else None
        dec_v = as_float(dec, None, -90.0, 90.0) if dec is not None else None
        rad = as_float(radius_deg, 0.05, 0.0001, 5.0) or 0.05
        if (ra_v is None or dec_v is None) and target:
            try:
                hit = resolve_object(str(target).strip())
            except Exception as e:
                return CallToolResult(
                    content=[TextContent(type="text", text=f"天体名 '{target}' の解決中に通信エラー: {error_brief(e)}")],
                    structuredContent={"error": "resolver_unavailable", "target": str(target)},
                )
            if not hit:
                return CallToolResult(
                    content=[TextContent(type="text", text=f"天体名 '{target}' の座標を解決できませんでした。ra/dec を直接指定してください。")],
                    structuredContent={"error": "name unresolved", "target": str(target)},
                )
            ra_v, dec_v = float(hit["ra_deg"]), float(hit["dec_deg"])
            resolved_info = {"input": str(target), "matched": hit.get("matched_name"), "ra_deg": ra_v, "dec_deg": dec_v}
        if ra_v is None or dec_v is None:
            return CallToolResult(
                content=[TextContent(type="text", text="target または ra/dec を指定してください（テーブル一覧は table_filter を指定）。")],
                structuredContent={"error": "missing coordinates", "archive": akey},
            )
        tbl = str(table or arc["default_table"]).strip()
        if not _SAFE_TABLE_RE.match(tbl):
            return CallToolResult(
                content=[TextContent(type="text", text=f"不正なテーブル名です: {tbl}")],
                structuredContent={"error": "invalid table", "table": tbl},
            )
        cols_expr = arc["default_cols"] if tbl == arc["default_table"] else "*"
        rc, dc = arc["ra_col"], arc["dec_col"]
        frame = arc.get("coord_frame", "ICRS")
        query_str = (
            f"SELECT TOP {lim} {cols_expr} FROM {tbl} "
            f"WHERE CONTAINS(POINT('{frame}',{rc},{dc}),CIRCLE('{frame}',{ra_v:.6f},{dec_v:.6f},{rad:.6f}))=1"
        )

    # ---- 実行 ----
    try:
        r = requests.get(
            arc["url"],
            params={"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": arc["format"], "QUERY": query_str},
            headers=UA,
            timeout=(10, 45),
        )
        r.raise_for_status()
        cols, rows = _parse_tap_response(r)
    except (requests.RequestException, ValueError) as e:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{arc['label']} TAP クエリに失敗しました: {error_brief(e)}")],
            structuredContent={"error": str(e), "archive": akey, "query": query_str, "source": arc["url"]},
        )

    shown = rows[:lim]
    if not shown:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{arc['label']} で条件一致するレコードは 0 件でした。")],
            structuredContent={"schema": "votap/1", "archive": akey, "query": query_str, "shown": 0, "columns": cols, "rows": []},
        )

    show_cols = cols[:7] if cols else [f"col{i}" for i in range(min(7, len(shown[0])))]
    lines = [
        f"🔭 **{arc['label']} 検索結果**: {len(shown)} 件表示",
        "",
        "| " + " | ".join(show_cols) + " |",
        "|" + "|".join(["---"] * len(show_cols)) + "|",
    ]
    for row in shown:
        cells = [str(row[i]) if i < len(row) else "" for i in range(len(show_cols))]
        lines.append("| " + " | ".join(c.replace("|", "\\|")[:28] for c in cells) + " |")
    if resolved_info:
        lines.append(f"\n座標解決: {resolved_info['input']} → RA {resolved_info['ra_deg']:.4f}°, Dec {resolved_info['dec_deg']:+.4f}°")
    lines += ["", f"出典: {arc['credit']}"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "schema": "votap/1",
            "archive": akey,
            "query": query_str,
            "resolved": resolved_info,
            "columns": cols,
            "shown": len(shown),
            "rows": shown,
            "source": arc["url"],
        },
    )

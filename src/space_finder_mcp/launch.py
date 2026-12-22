"""ロケット打ち上げ情報 (Launch Library 2 / The Space Devs、フォールバック: RocketLaunch.Live)。"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import os
import threading
import time
from typing import Optional

import requests
from mcp.types import CallToolResult, TextContent

from .cache import CACHE_ROOT, TTL_SHORT, is_error_result, ttl_cache
from .input_utils import as_int, as_list, error_brief, json_object

LL2 = "https://ll.thespacedevs.com/2.3.0"
RLL_NEXT5 = "https://fdo.rocketlaunch.live/json/launches/next/5"
RLL_API = "https://fdo.rocketlaunch.live/json/launches"

# 匿名 LL2 は約 15 req/h と厳しいため、共通の upcoming 取得結果を 30 分ディスクに保持し、
# upcoming / china / russia の 3 ツールで共有する（429 時は期限切れキャッシュ → RLL の順にフォールバック）。
LL2_CACHE_TTL = 1800
RLL_CACHE_TTL = 600
_UA = "space-finder-mcp (+https://github.com/loosephoto/space-finder-mcp)"

# ---- LL2 のレート制限（匿名は約 15 req/h）を記憶して fail fast する ----
# 実測: 429 の Retry-After は 104 秒。遮断中に素の呼び出しを投げると、そのツールが
# そのぶん待たされ、並列で走っている他のツール呼び出しも巻き込まれる。
# カレンダー（space_calendar）と同じ匿名枠を共有するので、記憶は 1 箇所（＋ディスク）に置く。
_LOCK = threading.Lock()
_STATE = {"blocked_until": 0.0, "reason": ""}
_STATE_LOADED = False
_MEM_UPCOMING: dict = {"ts": 0.0, "rows": None}
_MEM_RLL: dict = {"ts": 0.0, "rows": None}


def _state_path() -> str:
    return os.path.join(CACHE_ROOT, "ll2_state.json")


def _upcoming_cache_path() -> str:
    return os.path.join(CACHE_ROOT, "ll2_upcoming.json")


def ll2_headers() -> dict:
    """LL2 リクエスト用の共通ヘッダ（環境変数にトークンがあれば自動付与）。"""
    headers = {"User-Agent": _UA, "Accept": "application/json"}
    token = (os.environ.get("LL2_API_TOKEN") or os.environ.get("LL2_API_KEY")
             or os.environ.get("THESPACEDEVS_API_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Token {token}"
    return headers


def _parse_retry_after(retry_after) -> float:
    """Retry-After ヘッダ（秒数または HTTP-date）を待機秒数へ変換する。"""
    if retry_after is None:
        return 60.0
    text = str(retry_after).strip()
    if not text:
        return 60.0
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return max(0.0, parsed.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 60.0


def _load_state_locked() -> None:
    """初回のみディスク上の 429 遮断状態を読み込む（呼び出し元で _LOCK 保持）。"""
    global _STATE_LOADED
    if _STATE_LOADED:
        return
    _STATE_LOADED = True
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            until = float(data.get("blocked_until") or 0.0)
            if until > _STATE["blocked_until"]:
                _STATE["blocked_until"] = until
                _STATE["reason"] = str(data.get("reason") or "")
    except (OSError, ValueError, TypeError):
        pass


def _save_state_locked() -> None:
    """429 遮断状態をディスクへ保存する（失敗しても無視）。"""
    try:
        path = _state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_STATE, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def blocked_left() -> float:
    """LL2 が 429 で遮断されている残り秒（0 なら送信してよい）。"""
    with _LOCK:
        _load_state_locked()
        return max(0.0, _STATE["blocked_until"] - time.time())


def note_429(retry_after=None) -> None:
    """429 を受けたことを記録する（Retry-After を尊重。過大な値は丸める）。"""
    wait = min(max(_parse_retry_after(retry_after), 5.0), 900.0)
    with _LOCK:
        _STATE["blocked_until"] = time.time() + wait
        _STATE["reason"] = "Launch Library 2 が 429（Retry-After={:.0f}秒・匿名は約15req/h）".format(wait)
        _save_state_locked()


def reset_blocked() -> None:
    """遮断の記憶を消す（成功時・テスト用）。"""
    with _LOCK:
        _STATE["blocked_until"] = 0.0
        _STATE["reason"] = ""
        try:
            os.remove(_state_path())
        except OSError:
            pass


def blocked_message() -> str:
    """遮断中の説明文（残り秒つき）。"""
    left = blocked_left()
    with _LOCK:
        return "{}（あと {:.0f} 秒で解除）".format(_STATE["reason"], left)


def clear_ll2_cache(include_disk: bool = True) -> None:
    """共有 LL2 / RLL キャッシュを消去する（テスト・強制更新用）。"""
    with _LOCK:
        _MEM_UPCOMING["ts"] = 0.0
        _MEM_UPCOMING["rows"] = None
        _MEM_RLL["ts"] = 0.0
        _MEM_RLL["rows"] = None
        if include_disk:
            try:
                os.remove(_upcoming_cache_path())
            except OSError:
                pass


def _read_disk_upcoming() -> tuple[Optional[list], float]:
    """ディスクに保存された LL2 upcoming 一覧と保存時刻を返す。"""
    try:
        with open(_upcoming_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("rows"), list):
            return data["rows"], float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError):
        pass
    return None, 0.0


def _write_disk_upcoming(rows: list, ts: float) -> None:
    """LL2 upcoming 一覧をディスクへ保存する。"""
    try:
        path = _upcoming_cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "rows": rows}, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _get_cached_upcoming(allow_stale: bool = False) -> tuple[Optional[list], bool]:
    """メモリ→ディスクの順にキャッシュを参照する。戻り値: (rows, is_stale)。"""
    now = time.time()
    with _LOCK:
        mem_rows = _MEM_UPCOMING["rows"]
        mem_ts = _MEM_UPCOMING["ts"]
    if mem_rows is not None:
        if now - mem_ts <= LL2_CACHE_TTL:
            return list(mem_rows), False
        if allow_stale:
            return list(mem_rows), True
    disk_rows, disk_ts = _read_disk_upcoming()
    if disk_rows is not None:
        with _LOCK:
            _MEM_UPCOMING["rows"] = disk_rows
            _MEM_UPCOMING["ts"] = disk_ts
        if now - disk_ts <= LL2_CACHE_TTL:
            return list(disk_rows), False
        if allow_stale:
            return list(disk_rows), True
    return None, False


def _normalize_iso_utc(raw: str) -> str:
    """'2026-12-09T23:25Z' 等の短縮 ISO 文字列を 'YYYY-MM-DDTHH:MM:SSZ' へ正規化する。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.endswith("Z"):
        body = s[:-1]
    elif s.endswith("+00:00"):
        body = s[:-6]
    else:
        body = s
    if len(body) == 16 and body[10] in ("T", " "):
        return body.replace(" ", "T") + ":00Z"
    if len(body) >= 19 and body[10] in ("T", " "):
        return body[:19].replace(" ", "T") + "Z"
    return s


def _normalize_rll_row(item: dict) -> dict:
    """RocketLaunch.Live の 1 件を LL2 互換の辞書形式へ変換する。"""
    vehicle = (item.get("vehicle") or {}).get("name") or "?"
    mission_name = item.get("name") or "?"
    name = f"{vehicle} | {mission_name}" if vehicle != "?" and vehicle not in mission_name else mission_name
    has_t0 = bool(item.get("t0"))
    raw_window = item.get("t0") or item.get("win_open") or item.get("date_str") or ""
    window = _normalize_iso_utc(raw_window)
    status_name = "Scheduled" if has_t0 else ("Day" if window else "To Be Determined")
    pad = item.get("pad") if isinstance(item.get("pad"), dict) else {}
    loc = pad.get("location") if isinstance(pad.get("location"), dict) else {}
    pad_name = loc.get("name") or pad.get("name") or "?"
    country = loc.get("country") or ""
    site = f"{pad_name}, {country}" if country and country not in pad_name else pad_name
    provider = (item.get("provider") or {}).get("name") or ""
    desc = item.get("launch_description") or ""
    rid = item.get("id") or f"{mission_name}:{window[:16]}"
    return {
        "id": str(rid),
        "name": name,
        "window_start": window,
        "net_precision": {"name": "Minute" if has_t0 else ("Day" if window else "Month")},
        "status": {"name": status_name},
        "pad": {
            "location": {"name": site, "country": {"name": country}},
            "country": {"name": country},
            "launcher": {"name": vehicle},
        },
        "rocket": {"configuration": {"name": vehicle}},
        "launch_service_provider": {"name": provider},
        "mission": {"description": desc},
        "_fallback_source": "rll",
    }


def cached_upcoming_rows(allow_stale: bool = True) -> Optional[list]:
    """他モジュール（space_calendar 等）向けに LL2 共有キャッシュ行を返す。"""
    rows, _ = _get_cached_upcoming(allow_stale=allow_stale)
    return rows


def fetch_rll_fallback() -> Optional[list]:
    """他モジュール（space_calendar 等）向けに RocketLaunch.Live の代替行を返す。"""
    return _fetch_rll_fallback()


def _fetch_rll_fallback() -> Optional[list]:
    """RocketLaunch.Live から直近打ち上げを取得する（LL2 429 時の代替ソース）。"""
    now = time.time()
    with _LOCK:
        if _MEM_RLL["rows"] is not None and (now - _MEM_RLL["ts"]) <= RLL_CACHE_TTL:
            return list(_MEM_RLL["rows"])

    key = (os.environ.get("ROCKETLAUNCH_LIVE_KEY") or "").strip()
    headers = {"User-Agent": _UA, "Accept": "application/json"}
    if key:
        url = RLL_API
        headers["Authorization"] = f"Bearer {key}"
        params = {"limit": 25}
    else:
        url = RLL_NEXT5
        params = None
    try:
        r = requests.get(url, params=params, headers=headers, timeout=(8, 15))
        if r.status_code != 200:
            return None
        d = json_object(r)
        raw = as_list(d.get("result"))
        if not raw:
            return None
        rows = [_normalize_rll_row(x) for x in raw if isinstance(x, dict)]
        if rows:
            with _LOCK:
                _MEM_RLL["rows"] = rows
                _MEM_RLL["ts"] = time.time()
        return rows or None
    except requests.RequestException:
        return None


def _fetch_upcoming_pool(use_cache: bool = True, allow_fallback: bool = True) -> dict:
    """LL2 の upcoming 一覧を共通取得する。

    戻り値 dict:
        rows: list[dict] | None
        source: "ll2" | "ll2-stale" | "rll" | "error"
        error: str | None
        retry_after_sec: int | None
        notice: str | None
    """
    if use_cache:
        cached, _ = _get_cached_upcoming(allow_stale=False)
        if cached is not None:
            return {"rows": cached, "source": "ll2", "error": None, "retry_after_sec": None, "notice": None}

    if blocked_left() > 0:
        msg = blocked_message()
        if use_cache:
            stale, _ = _get_cached_upcoming(allow_stale=True)
            if stale is not None:
                return {
                    "rows": stale,
                    "source": "ll2-stale",
                    "error": None,
                    "retry_after_sec": round(blocked_left()),
                    "notice": f"※ {msg}のため、前回取得したキャッシュを表示しています。",
                }
        if allow_fallback:
            rll = _fetch_rll_fallback()
            if rll is not None:
                return {
                    "rows": rll,
                    "source": "rll",
                    "error": None,
                    "retry_after_sec": round(blocked_left()),
                    "notice": f"※ {msg}のため、代替ソース（RocketLaunch.Live）から取得しました。",
                }
        return {
            "rows": None,
            "source": "error",
            "error": msg,
            "retry_after_sec": round(blocked_left()),
            "notice": None,
        }

    params = {"limit": 100, "ordering": "window_start"}
    try:
        r = requests.get(f"{LL2}/launches/upcoming/", params=params, headers=ll2_headers(), timeout=(10, 25))
        if r.status_code == 429:
            note_429(r.headers.get("Retry-After"))
            msg = blocked_message()
            if use_cache:
                stale, _ = _get_cached_upcoming(allow_stale=True)
                if stale is not None:
                    return {
                        "rows": stale,
                        "source": "ll2-stale",
                        "error": None,
                        "retry_after_sec": round(blocked_left()),
                        "notice": f"※ {msg}のため、前回取得したキャッシュを表示しています。",
                    }
            if allow_fallback:
                rll = _fetch_rll_fallback()
                if rll is not None:
                    return {
                        "rows": rll,
                        "source": "rll",
                        "error": None,
                        "retry_after_sec": round(blocked_left()),
                        "notice": f"※ {msg}のため、代替ソース（RocketLaunch.Live）から取得しました。",
                    }
            return {
                "rows": None,
                "source": "error",
                "error": msg,
                "retry_after_sec": round(blocked_left()),
                "notice": None,
            }
        r.raise_for_status()
        reset_blocked()                          # 成功したら遮断の記憶を解除する
        d = json_object(r)
    except requests.RequestException as e:
        if use_cache:
            stale, _ = _get_cached_upcoming(allow_stale=True)
            if stale is not None:
                return {
                    "rows": stale,
                    "source": "ll2-stale",
                    "error": None,
                    "retry_after_sec": None,
                    "notice": f"※ Launch Library 2 への接続に失敗したため、前回取得したキャッシュを表示しています（{error_brief(e)}）。",
                }
        if allow_fallback:
            rll = _fetch_rll_fallback()
            if rll is not None:
                return {
                    "rows": rll,
                    "source": "rll",
                    "error": None,
                    "retry_after_sec": None,
                    "notice": f"※ Launch Library 2 への接続に失敗したため、代替ソース（RocketLaunch.Live）から取得しました（{error_brief(e)}）。",
                }
        return {
            "rows": None,
            "source": "error",
            "error": str(e),
            "retry_after_sec": None,
            "notice": None,
        }

    rows = [x for x in as_list(d.get("results")) if isinstance(x, dict)]
    if rows and use_cache:
        now = time.time()
        with _LOCK:
            _MEM_UPCOMING["rows"] = rows
            _MEM_UPCOMING["ts"] = now
        _write_disk_upcoming(rows, now)
    return {"rows": rows, "source": "ll2", "error": None, "retry_after_sec": None, "notice": None}


def _row_text_blob(row: dict) -> str:
    """国・機関フィルタ用の検索テキストを組み立てる。"""
    pad = row.get("pad") if isinstance(row.get("pad"), dict) else {}
    loc = pad.get("location") if isinstance(pad.get("location"), dict) else {}
    lsp = row.get("launch_service_provider") if isinstance(row.get("launch_service_provider"), dict) else {}
    rocket = row.get("rocket") if isinstance(row.get("rocket"), dict) else {}
    cfg = rocket.get("configuration") if isinstance(rocket.get("configuration"), dict) else {}
    mission = row.get("mission") if isinstance(row.get("mission"), dict) else {}
    parts = [
        row.get("name"),
        loc.get("name"),
        pad.get("name"),
        (pad.get("country") or {}).get("name") if isinstance(pad.get("country"), dict) else "",
        (pad.get("country") or {}).get("alpha_2_code") if isinstance(pad.get("country"), dict) else "",
        (loc.get("country") or {}).get("name") if isinstance(loc.get("country"), dict) else "",
        (loc.get("country") or {}).get("alpha_2_code") if isinstance(loc.get("country"), dict) else "",
        lsp.get("name"),
        cfg.get("name"),
        mission.get("name"),
    ]
    countries = lsp.get("country") if isinstance(lsp.get("country"), list) else []
    for c in countries:
        if isinstance(c, dict):
            parts.extend([c.get("name"), c.get("alpha_2_code"), c.get("alpha_3_code")])
    return " ".join(str(p) for p in parts if p).lower()


_CHINA_KEYWORDS = (
    "china", "chinese", "casc", "casic", "cnsa", "long march", "chang zheng",
    "jiuquan", "xichang", "taiyuan", "wenchang", "haiyang",
    "landspace", "galactic energy", "expace", "space pioneer", "orienspace",
    "cas space", "kinetica", "ceres-1", "ceres-2", "zhuque", "shenzhou", "tianzhou",
)

_RUSSIA_KEYWORDS = (
    "roscosmos", "russia", "russian", "baikonur", "vostochny", "plesetsk",
    "soyuz", "proton", "angara", "progress ms", "khrunichev",
)


def _is_china_launch(row: dict) -> bool:
    pad = row.get("pad") if isinstance(row.get("pad"), dict) else {}
    for obj in (pad.get("country"), (pad.get("location") or {}).get("country") if isinstance(pad.get("location"), dict) else None):
        if isinstance(obj, dict) and str(obj.get("alpha_2_code") or "").upper() == "CN":
            return True
    blob = _row_text_blob(row)
    return any(k in blob for k in _CHINA_KEYWORDS)


def _is_russia_launch(row: dict) -> bool:
    pad = row.get("pad") if isinstance(row.get("pad"), dict) else {}
    for obj in (pad.get("country"), (pad.get("location") or {}).get("country") if isinstance(pad.get("location"), dict) else None):
        if isinstance(obj, dict) and str(obj.get("alpha_2_code") or "").upper() == "RU":
            return True
    blob = _row_text_blob(row)
    return any(k in blob for k in _RUSSIA_KEYWORDS)


def _format_launch_table(rows: list) -> tuple[list, list, list]:
    """打ち上げ行を表行・JSONレコード・ミッション概要リストに整形する。"""
    records = []
    table_lines = [
        "| # | 打ち上げ | 日時（UTC） | 状態 | ロケット | 射場 |",
        "|---|---|---|---|---|---|",
    ]
    missions = []
    for i, l in enumerate(rows, 1):
        name = l.get("name", "?")
        window = (l.get("window_start") or "")[:16].replace("T", " ")
        status = (l.get("status") or {}).get("name", "?") if isinstance(l.get("status"), dict) else "?"
        pad = l.get("pad") if isinstance(l.get("pad"), dict) else {}
        site = (pad.get("location") or {}).get("name", "?") if isinstance(pad.get("location"), dict) else "?"
        rocket = l.get("rocket") if isinstance(l.get("rocket"), dict) else {}
        cfg = rocket.get("configuration") if isinstance(rocket.get("configuration"), dict) else {}
        launcher = (pad.get("launcher") or {}).get("name") if isinstance(pad.get("launcher"), dict) else None
        launcher = launcher or cfg.get("name", "?")
        mission = (l.get("mission") or {}).get("description", "") if isinstance(l.get("mission"), dict) else ""
        rec = {"name": name, "window_start_utc": window, "status": status,
               "launch_site": site, "rocket": launcher}
        records.append(rec)
        # 表のセル内の | はエスケープする（GFM の表区切りと衝突するため）
        table_lines.append("| {} | **{}** | {} | {} | {} | {} |".format(
            i, str(name).replace("|", "\\|"), window, status,
            str(launcher).replace("|", "\\|"), str(site).replace("|", "\\|")))
        if mission:
            missions.append("- **{}**: {}".format(name, " ".join(mission.split())[:90]))
    return records, table_lines, missions


def _error_result(res: dict) -> CallToolResult:
    """取得エラー時の共通 CallToolResult を返す。"""
    err = res["error"] or "Launch Library 2 の取得に失敗しました"
    sc = {"error": err, "source": "ll.thespacedevs.com"}
    if res.get("retry_after_sec") is not None:
        sc["retry_after_sec"] = res["retry_after_sec"]
        text = err + "。しばらく待って再試行してください。"
    else:
        text = f"Launch Library 2 への接続に失敗しました: {error_brief(err)}"
    return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=sc)


def _source_footer(source: str, suffix: str = "") -> str:
    if source == "rll":
        return "出典: Data by RocketLaunch.Live (rocketlaunch.live)" + (f" ／ {suffix}" if suffix else "")
    return "出典: Launch Library 2 (ll.thespacedevs.com)" + (f" ／ {suffix}" if suffix else "")


def _attach_source_meta(sc: dict, res: dict) -> dict:
    if res["source"] == "rll":
        sc["source"] = "rocketlaunch.live"
        sc["fallback"] = True
    elif res["source"] == "ll2-stale":
        sc["source"] = "ll.thespacedevs.com"
        sc["stale_cache"] = True
    if res.get("notice"):
        sc["notice"] = res["notice"]
    return sc


def _upcoming_launches_impl(limit: int = 5, *, use_cache: bool = True) -> CallToolResult:
    limit = as_int(limit, 5, 1, 15)
    res = _fetch_upcoming_pool(use_cache=use_cache)
    if res["source"] == "error":
        return _error_result(res)
    rows = res["rows"] or []
    if not rows:
        return CallToolResult(
            content=[TextContent(type="text", text="予定されている打ち上げが見つかりませんでした。")],
            structuredContent={"total": 0, "results": []},
        )
    rows = rows[:limit]
    records, table_lines, missions = _format_launch_table(rows)
    lines = ["今後のロケット打ち上げ:"]
    if res.get("notice"):
        lines.append(res["notice"])
    lines += [""] + table_lines
    if missions:
        lines += ["", "ミッション概要:"] + missions
    lines.append(_source_footer(res["source"]))
    sc = _attach_source_meta({"shown": len(records), "results": records}, res)
    return CallToolResult(content=[TextContent(type="text", text="\n".join(lines))], structuredContent=sc)


@ttl_cache(TTL_SHORT, maxsize=32, skip_if=is_error_result)
def upcoming_launches(limit: int = 5) -> CallToolResult:
    """今後予定されているロケット打ち上げの一覧を返す。

    例:「今後のロケット打ち上げは？」「来月の打ち上げ予定」

    認証不要（LL2 が 429 制限中の場合はキャッシュまたは RocketLaunch.Live に自動フォールバック）。
    content に表示用サマリ、structuredContent に JSON を返す。

    Args:
        limit: 返す件数（既定 5、最大 15）。
    """
    return _upcoming_launches_impl(limit=limit, use_cache=True)


def _china_launches_impl(limit: int = 8, status: Optional[str] = None, *, use_cache: bool = True) -> CallToolResult:
    limit = as_int(limit, 8, 1, 15)
    res = _fetch_upcoming_pool(use_cache=use_cache)
    if res["source"] == "error":
        return _error_result(res)
    rows = [x for x in (res["rows"] or []) if _is_china_launch(x)]
    if status:
        st = str(status).strip().lower()
        rows = [x for x in rows if (x.get("status") or {}).get("name", "").strip().lower() == st]
    if not rows:
        msg = "中国の打ち上げ予定が見つかりませんでした（直近の日程確定前の可能性あり）。"
        if res.get("notice"):
            msg = res["notice"] + "\n" + msg
        sc = _attach_source_meta({"country": "China", "total": 0, "results": []}, res)
        return CallToolResult(content=[TextContent(type="text", text=msg)], structuredContent=sc)
    rows = rows[:limit]
    records, table_lines, missions = _format_launch_table(rows)
    lines = [f"中国のロケット打ち上げ予定（{len(rows)} 件）:"]
    if res.get("notice"):
        lines.append(res["notice"])
    lines += [""] + table_lines
    if missions:
        lines += ["", "ミッション概要:"] + missions
    lines.append(_source_footer(res["source"], "射場は酒泉・西昌・太原・文昌・海上等。"))
    sc = _attach_source_meta({"country": "China", "shown": len(records), "results": records}, res)
    return CallToolResult(content=[TextContent(type="text", text="\n".join(lines))], structuredContent=sc)


@ttl_cache(TTL_SHORT, maxsize=32, skip_if=is_error_result)
def china_launches(limit: int = 8, status: Optional[str] = None) -> CallToolResult:
    """中国のロケット打ち上げ予定（長征シリーズ・LandSpace等の民間企業を含む）を返す。

    Launch Library 2 の共通 upcoming 取得結果から中国関連の打ち上げを抽出する
    （429 制限中はキャッシュまたは RocketLaunch.Live に自動フォールバック）。
    認証不要。content に表示用サマリ、structuredContent に JSON を返す。

    Args:
        limit: 返す件数（既定 8、最大 15）。
        status: 状態で絞り込み（例 "Go for Launch", "To Be Determined"）。省略で全状態。
    """
    return _china_launches_impl(limit=limit, status=status, use_cache=True)


def _russia_launches_impl(limit: int = 8, status: Optional[str] = None, *, use_cache: bool = True) -> CallToolResult:
    limit = as_int(limit, 8, 1, 15)
    res = _fetch_upcoming_pool(use_cache=use_cache)
    if res["source"] == "error":
        return _error_result(res)
    rows = [x for x in (res["rows"] or []) if _is_russia_launch(x)]
    if status:
        st = str(status).strip().lower()
        rows = [x for x in rows if (x.get("status") or {}).get("name", "").strip().lower() == st]
    if not rows:
        msg = "ロシア（Roscosmos）の打ち上げ予定が見つかりませんでした。"
        if res.get("notice"):
            msg = res["notice"] + "\n" + msg
        sc = _attach_source_meta({"country": "Russia", "total": 0, "results": []}, res)
        return CallToolResult(content=[TextContent(type="text", text=msg)], structuredContent=sc)
    rows = rows[:limit]
    records, table_lines, missions = _format_launch_table(rows)
    lines = [f"🇷🇺 ロシア（Roscosmos）のロケット打ち上げ予定（{len(rows)} 件）:"]
    if res.get("notice"):
        lines.append(res["notice"])
    lines += [""] + table_lines
    if missions:
        lines += ["", "ミッション概要:"] + missions
    lines.append(_source_footer(res["source"], "射場はバイコヌール・ボストチヌイ・プレセツク等。"))
    lines.append("🤖 【AIからのインテリジェントアドバイス】ロシア直のオープンAPIは公開されていないため、グローバル集約API（Launch Library 2 等）経由で取得しています。")
    sc = _attach_source_meta({"country": "Russia", "shown": len(records), "results": records}, res)
    return CallToolResult(content=[TextContent(type="text", text="\n".join(lines))], structuredContent=sc)


@ttl_cache(TTL_SHORT, maxsize=32, skip_if=is_error_result)
def russia_launches(limit: int = 8, status: Optional[str] = None) -> CallToolResult:
    """ロシア（Roscosmos）のロケット打ち上げ予定を返す（ソユーズ・プロトン・アンガラ等）。

    Launch Library 2 の共通 upcoming 取得結果からロシア（Roscosmos）関連を抽出する
    （429 制限中はキャッシュまたは RocketLaunch.Live に自動フォールバック）。
    ロシア直のオープンAPIは存在しないため（Roscosmos REST は404）、グローバル集約API経由。
    認証不要。content に表示用サマリ、structuredContent に JSON を返す。

    Args:
        limit: 返す件数（既定 8、最大 15）。
        status: 状態で絞り込み（例 "Go for Launch"）。省略で全状態。
    """
    return _russia_launches_impl(limit=limit, status=status, use_cache=True)


# __wrapped__ 直接呼び出し（既存ユニットテスト等）はキャッシュをバイパスし、
# cache_clear() はツール単位キャッシュと共通 LL2 メモリキャッシュをまとめて消去する。
def _wrap_cache_clear(fn):
    orig_clear = fn.cache_clear

    def _clear():
        orig_clear()
        clear_ll2_cache(include_disk=False)

    fn.cache_clear = _clear


_wrap_cache_clear(upcoming_launches)
_wrap_cache_clear(china_launches)
_wrap_cache_clear(russia_launches)
# __wrapped__ を注釈なし lambda に差し替えると FastMCP の入力 schema が string に化ける
# （inspect.signature が注釈なしを Any＋string として扱う。実測 2026-12-22 で確定）。
# ラッパーと元関数で注釈をそろえて integer を保つ。
upcoming_launches.__wrapped__ = lambda limit=5: _upcoming_launches_impl(limit=limit, use_cache=False)
upcoming_launches.__wrapped__.__annotations__ = {"limit": int}
china_launches.__wrapped__ = lambda limit=8, status=None: _china_launches_impl(limit=limit, status=status, use_cache=False)
china_launches.__wrapped__.__annotations__ = {"limit": int, "status": Optional[str]}
russia_launches.__wrapped__ = lambda limit=8, status=None: _russia_launches_impl(limit=limit, status=status, use_cache=False)
russia_launches.__wrapped__.__annotations__ = {"limit": int, "status": Optional[str]}

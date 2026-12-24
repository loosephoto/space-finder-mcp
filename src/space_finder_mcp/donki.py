"""NASA DONKI — 宇宙天気（スペースウェザー）予報・観測データ（NASA CCMC）。

DONKI (Database Of Notifications, Knowledge, Information) は太陽活動に伴う
宇宙環境の乱れ（太陽フレア・CME・地磁気嵐・太陽粒子現象）を観測・警報するAPI。
天体観測・通信障害・衛星運用・航空運航などの影響評価に使える。

認証: **不要**。2026-09-30 に DONKI の URL が移転し、旧 `api.nasa.gov/DONKI` と
`kauai.ccmc.gsfc.nasa.gov/DONKI/WS/get` は 301 で CCMC のお知らせページ（HTML）へ
転送される。新エンドポイント `ccmc.gsfc.nasa.gov/DONKI-API/get` は API キーを
受け付けず（実測: 200/application/json、`X-Rate-Limit-Remaining: 9999`）、
NASA の DEMO_KEY（30リクエスト/時/IP）とも別枠なので、`nasa_budget` を通さず
`api_key` も送らない。**キーを持たないホストへ利用者のキーを渡さない。**
出典: ccmc.gsfc.nasa.gov/DONKI-API（NASA CCMC / M2M-SWAO）
"""
from __future__ import annotations

import datetime
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from mcp.types import CallToolResult, TextContent

from . import nasa_budget
from .cache import TTL_SHORT, ttl_cache, is_error_result
from .input_utils import as_int, as_list, error_brief

# 2026-09-30 の移転後のベース（末尾は `/get`。呼び出し側が `/{endpoint}` を足す）
DONKI = "https://ccmc.gsfc.nasa.gov/DONKI-API/get"
UA = {"User-Agent": "space-finder-mcp/0.6 (MCP; NASA DONKI space weather)"}
CONNECT_TIMEOUT = 10        # 外部 HTTP は (connect, read) で必ず打ち切る
READ_TIMEOUT = 30
CME_DEFAULT_DAYS = 30       # CME は日付が必須。無指定時は他のカテゴリの既定（直近30日）に合わせる

# 接続再利用（Keep-Alive）用の共有セッション。kind="all" の 4 並列取得でも
# TCP/TLS 接続プールを共有し、次回呼び出しでも再利用する。
# 既存テストやオフライン注入が `donki.requests.get` を差し替えた場合はそちらを優先する。
_ORIG_REQUESTS_GET = requests.get
_session = requests.Session()
_session.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=8))


def _default_window(days: int = CME_DEFAULT_DAYS) -> dict:
    """日付が必須のエンドポイントへ渡す既定の期間（直近 days 日）。

    移転先の CME は `startDate`/`endDate` を省くと **400 Bad Request** になる
    （実測。FLR/GST/SEP は省略してもサーバ側の既定＝直近30日を返す）。旧 URL は
    301 で到達していなかったため気付かなかった潜在バグ。
    """
    end = datetime.datetime.now(datetime.timezone.utc).date()  # DONKI の日付境界は UTC
    return {"startDate": (end - datetime.timedelta(days=days)).isoformat(),
            "endDate": end.isoformat()}


# DONKI のイベント時刻フィールド（カテゴリごとに名前が違う）
_TIME_KEY = {"FLR": "beginTime", "CME": "startTime", "GST": "startTime", "SEP": "eventTime"}


def _newest(data, lim: int, time_key: str) -> list:
    """イベントを**新しい順**に `lim` 件返す。

    DONKI は**昇順**（古い順）で返すので、`data[:lim]` だと「最近の N 件」ではなく
    **最古の N 件**になる（実測: 30日窓の CME は95件あり、`kind="all"` が
    09-07〜09-09 の最古10件を表示していた。FLR は30日で10件だったため気付きにくい）。
    サーバの並び順に依存しないよう、時刻で降順ソートする（ISO 8601 の UTC 文字列は
    辞書順＝時系列順）。
    """
    rows = [r for r in (data or []) if isinstance(r, dict)]
    rows.sort(key=lambda r: str(r.get(time_key) or ""), reverse=True)
    return rows[:max(1, int(lim or 1))]


# フレア規模の説明
_FLARE_CLASS = {
    "A": "微小(観測機器でしか検知されない)", "B": "微弱", "C": "小規模（地球への大きな影響は通常なし）",
    "M": "中規模（高緯度でオーロラ・短波通信障害の可能性）", "X": "大規模（広域通信障害・放射線被ばくの可能性）",
}
# 地磁気嵐 Kp 指数の説明
_KP_LEVEL = {
    (0, 2): "静穏", (3, 4): "やや活発", (5, 5): "磁気嵐(小)", (6, 6): "磁気嵐(中)",
    (7, 7): "磁気嵐(強)", (8, 9): "磁気嵐(激甚)",
}


def _kp_label(kp: float) -> str:
    """Kp 値（1/3 刻み: 5.67 等）を日本語の水準にする。

    Kp は 0.33/0.67 刻みで来るため整数の閉区間だけでは隙間に入って空文字に
    なっていた（実測: DONKI の GST が Kp最大 5.67 のときラベルが消えた）。
    NOAA の kp_index と同じく整数へ四捨五入してから区分を引く。
    """
    try:
        k = int(float(kp) + 0.5)
    except (TypeError, ValueError, OverflowError):
        return ""
    for (lo, hi), lab in _KP_LEVEL.items():
        if lo <= k <= hi:
            return lab
    return ""


def _parse_ymd(value) -> Optional[datetime.date]:
    """YYYY-MM-DD 形式の実在する日付なら date を返す（それ以外は None）。"""
    s = str(value).strip() if value not in (None, "") else ""
    parts = s.split("-")
    if (len(parts) != 3 or [len(p) for p in parts] != [4, 2, 2]
            or not all(p.isascii() and p.isdigit() for p in parts)):
        return None
    try:
        return datetime.date(int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return None


def _num(v):
    """数値化できない値（None・文字列等）は 0 に落とす（行データの型異常で落とさない）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    return f


def _get(endpoint: str, params: dict, timeout: int = READ_TIMEOUT) -> list:
    """DONKI の1エンドポイントを取得して JSON を返す（認証不要・予算管理なし）。

    URL 移転（301）と「JSON でない応答」を**明示的に検知**する。追跡先の HTML を
    そのまま `r.json()` に渡すと `Expecting value: line 1 column 1 (char 0)` という
    原因の分からない文言になり、実測では「NASA API の一時的障害」と誤診した
    （旧 `api.nasa.gov/DONKI/*` が CCMC のお知らせページへ 301 していた）。
    """
    url = f"{DONKI}/{endpoint}"
    # テスト等で `donki.requests.get` が差し替えられている場合はそれを尊重する
    if requests.get is _ORIG_REQUESTS_GET:
        r = _session.get(url, params=dict(params), headers=UA,
                         timeout=(CONNECT_TIMEOUT, timeout))
    else:
        r = requests.get(url, params=dict(params), headers=UA,
                         timeout=(CONNECT_TIMEOUT, timeout))
    if r.history:
        # 301/302 を追跡した＝API の URL が移転した
        raise requests.RequestException(
            "DONKI の URL が転送されました（HTTP {} → {}）。API の移転先を確認してください"
            .format(r.history[0].status_code, r.url))
    r.raise_for_status()
    try:
        payload = r.json()
    except ValueError:
        raise requests.RequestException(
            "DONKI が JSON を返しませんでした（HTTP {}・{} bytes・Content-Type {}）"
            .format(r.status_code, len(r.content or b""),
                    (r.headers.get("Content-Type") or "?").split(";")[0]))
    if not isinstance(payload, list):
        # HTTP 200 でも dict（メッセージ等）が返ることがある。list でなければ「記録なし」
        # ではなく取得失敗として扱う（実測 2026-12-22: {"message": "rate limited"} が
        # 成功応答になっていた）。
        raise requests.RequestException(
            "DONKI が予期しない応答形式を返しました（HTTP {}・{}）".format(
                r.status_code, type(payload).__name__))
    return payload


@ttl_cache(TTL_SHORT, maxsize=64)
def _get_cached(endpoint: str, start_date: Optional[str] = None,
                end_date: Optional[str] = None) -> list:
    """DONKI 1エンドポイントを**カテゴリ単位**でキャッシュして取得する。

    `space_weather(kind="all")` は FLR/CME/GST/SEP の4エンドポイントを叩く。カテゴリ
    単位でキャッシュすると、続けて kind を変えたとき（all → flare 等）や同じ kind の
    再呼び出しで同じカテゴリを取り直さず、外部への往復を減らせる（移転後は認証不要なので
    `DEMO_KEY` の共有枠は消費しない）。
    例外（通信失敗・URL 移転・非 JSON 等）はそのまま伝播しキャッシュされない（失敗を固定化しない）。
    """
    p = {}
    if start_date:
        p["startDate"] = start_date
    if end_date:
        p["endDate"] = end_date
    return _get(endpoint, p)


@ttl_cache(TTL_SHORT, maxsize=32, skip_if=is_error_result)
def space_weather(kind: str = "all", start_date: Optional[str] = None,
                  end_date: Optional[str] = None, limit: int = 10) -> CallToolResult:
    """NASA DONKI の宇宙天気（太陽フレア・CME・地磁気嵐・太陽粒子現象）を返す。

    天体観測や通信・衛星運用に影響する太陽活動を確認できる。

    **DONKI（ccmc.gsfc.nasa.gov/DONKI-API・認証不要・専用のレート枠）が障害のときは、認証不要の NOAA SWPC（Kp・NOAA スケール・
    GOES X線・フレアイベント（直近7日）・太陽風・陽子・警報・黒点相対数）に自動で切り替えて返す**（どちらの出典かを
    content と structuredContent.source に明記する）。API キーは不要（`NASA_API_KEY` は apod / neo_today のみで使用）。

    **予報（`kind="forecast"`）は DONKI に存在しない**（DONKI は観測・警報の記録）ので、
    フレア発生確率・活動領域別確率・NOAA 3日予報を返す NOAA SWPC を**通常経路**として使う
    （障害時のフォールバックとは別物）。
    例:「最近の太陽フレア」「CME(コロナ質量放出)の情報」「地磁気嵐は起きてる?」
    content に表示用サマリ、structuredContent に JSON を返す。

    Args:
        kind: データ種別
            - "all": 太陽フレア・CME・地磁気嵐・太陽粒子をまとめて表示（既定）
            - "flare": 太陽フレア(FLR)
            - "cme": コロナ質量放出(CME)
            - "gst": 地磁気嵐(GST)
            - "sep": 太陽高エネルギー粒子現象(SEP)
            - "forecast": **予報**（フレアの発生確率 C/M/X 級・活動領域（黒点群）別の確率・
              NOAA 3日予報の予想最大 Kp と S/R スケール確率・公式の根拠文）。
              **DONKI は予報を提供しないため NOAA SWPC から取得**する（出典を明記）
        start_date: 開始日（YYYY-MM-DD）。省略時は既定（最近）。**forecast では使わない**。
        end_date: 終了日（YYYY-MM-DD）。省略時は既定。**forecast では使わない**。
        limit: 各カテゴリの返す件数（既定 10、最大 20）。forecast では活動領域の表示数。
    """
    limit = as_int(limit, 10, 1, 20)
    kind = str(kind or "all").strip().lower()
    if kind == "forecast":
        # 予報は DONKI に存在しない（DONKI は観測・警報の記録で、フレア発生確率・
        # 3日予報・活動領域別確率は NOAA SWPC のプロダクト）。よって障害時の
        # フォールバックではなく、SWPC を**通常経路**として使う。
        from . import swpc
        try:
            return swpc.space_weather_forecast(limit)
        except Exception as e:                  # 例外をツール外へ漏らさない
            return CallToolResult(
                content=[TextContent(type="text",
                                     text="宇宙天気の予報を取得できませんでした: {}".format(error_brief(e)))],
                structuredContent={"error": "forecast failed", "kind": kind,
                                   "detail": str(e)[:200]},
            )
    # 日付は実在する YYYY-MM-DD を要求する（不正日付は DONKI が 200 で既定窓の
    # データを返し、structuredContent が取得していない窓を名乗る。逆転期間は
    # 400 → SWPC フォールバックで DONKI 障害と誤表示になる）。
    start_s = str(start_date).strip() if start_date not in (None, "") else None
    end_s = str(end_date).strip() if end_date not in (None, "") else None
    start_d = _parse_ymd(start_s) if start_s is not None else None
    end_d = _parse_ymd(end_s) if end_s is not None else None
    for _label, _raw, _parsed in (("start_date", start_s, start_d), ("end_date", end_s, end_d)):
        if _raw is not None and _parsed is None:
            return CallToolResult(
                content=[TextContent(type="text",
                                     text=("{} は YYYY-MM-DD 形式の実在する日付で指定してください"
                                           "（受け取った値: {}）").format(_label, _raw[:40]))],
                structuredContent={"error": "bad date", _label: _raw[:40]},
            )
    if start_d and end_d and start_d > end_d:
        return CallToolResult(
            content=[TextContent(type="text",
                                 text="start_date（{}）が end_date（{}）より後です。".format(
                                     start_d.isoformat(), end_d.isoformat()))],
            structuredContent={"error": "bad date", "start_date": start_d.isoformat(),
                               "end_date": end_d.isoformat()},
        )
    params = {}
    if start_s:
        params["startDate"] = start_s
    if end_s:
        params["endDate"] = end_s

    result_map = {}  # カテゴリ -> 表示行リスト
    result_json = {}
    errors = []

    def _fetch_one(cat: str, label: str, parse, p: dict):
        try:
            # カテゴリ単位のキャッシュ経由（同じカテゴリを取り直さない）
            data = _get_cached(cat, p.get("startDate"), p.get("endDate"))
            rows, jrows = parse(data, limit)
            return label, rows, jrows, None
        except requests.RequestException as e:
            return label, None, None, "{}: {}".format(label, nasa_budget.redact(e)[:80])
        except Exception as e:
            # 行データの型異常（classType が数値等）で例外を漏らさず、そのカテゴリを失敗として報告する
            return label, None, None, "{}: {}".format(label, error_brief(e))

    def _str(v):
        """文字列以外（None・数値等）を行に埋め込まないための正規化。"""
        return v if isinstance(v, str) else ""

    def _dicts(v):
        """dict のリストだけを取り出す（null・非 list・非 dict 要素で落とさない）。"""
        return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []

    def _parse_flare(data, lim):
        rows, jrows = [], []
        for r in _newest(data, lim, _TIME_KEY["FLR"]):
            ct = r.get("classType")
            ct = str(ct) if ct not in (None, "") else "?"
            cls = ct[0] if ct and ct[0] in "ABCMX" else "?"
            desc = _FLARE_CLASS.get(cls, "")
            _bt = _str(r.get("beginTime"))
            row = f"- **{ct}** フレア  開始 {_bt[:16].replace('T',' ')}  "
            _loc = _str(r.get("sourceLocation"))
            if _loc:
                row += f"位置 {_loc}  "
            row += f"({desc})" if desc else ""
            rows.append(row)
            jrows.append({"id": r.get("flrID"), "class": ct,
                          "begin": r.get("beginTime"), "peak": r.get("peakTime"),
                          "end": r.get("endTime"), "source": r.get("sourceLocation")})
        return rows, jrows

    def _parse_cme(data, lim):
        rows, jrows = [], []
        for r in _newest(data, lim, _TIME_KEY["CME"]):
            _an = r.get("cmeAnalyses")
            speed_raw = (_an[0].get("speed") if isinstance(_an, list) and _an
                         and isinstance(_an[0], dict) else None)
            try:
                speed = float(speed_raw) if speed_raw is not None else None
            except (TypeError, ValueError):
                speed = None
            _st = _str(r.get("startTime"))
            row = f"- CME  開始 {_st[:16].replace('T',' ')}"
            _loc = _str(r.get("sourceLocation"))
            if _loc:
                row += f"  太陽面位置 {_loc}"
            if speed is not None:
                row += f"  速度 {speed:.0f} km/s"
            rows.append(row)
            jrows.append({"id": r.get("activityID"), "start": r.get("startTime"),
                          "source": r.get("sourceLocation"), "speed_km_s": speed,
                          "instruments": [i.get("displayName") for i in _dicts(r.get("instruments"))]})
        return rows, jrows

    def _parse_gst(data, lim):
        rows, jrows = [], []
        for r in _newest(data, lim, _TIME_KEY["GST"]):
            kp_list = as_list(r.get("allKpIndex"))
            kp_list = [k for k in kp_list if isinstance(k, dict)]
            max_kp = max((_num(k.get("kpIndex")) for k in kp_list), default=0)
            lab = _kp_label(max_kp)
            _st = _str(r.get("startTime"))
            row = f"- 地磁気嵐  開始 {_st[:16].replace('T',' ')}  Kp最大 {max_kp}"
            row += f"（{lab}）" if lab else ""
            rows.append(row)
            jrows.append({"id": r.get("gstID"), "start": r.get("startTime"),
                          "max_kp": max_kp, "kp_level": lab,
                          "kp_series": [{"time": k.get("observedTime"), "kp": k.get("kpIndex")} for k in kp_list]})
        return rows, jrows

    def _parse_sep(data, lim):
        rows, jrows = [], []
        for r in _newest(data, lim, _TIME_KEY["SEP"]):
            ev = _str(r.get("eventTime"))
            _inst = _dicts(r.get("instruments"))
            row = f"- 太陽粒子現象  発生 {ev[:16].replace('T',' ')}  "
            if _inst:
                row += "(" + ", ".join(str(i.get("displayName") or "?") for i in _inst[:2]) + ")"
            rows.append(row)
            jrows.append({"id": r.get("sepID"), "event_time": ev,
                          "instruments": [i.get("displayName") for i in _inst],
                          "linked_events": [e.get("activityID") for e in _dicts(r.get("linkedEvents"))]})
        return rows, jrows

    # CME だけは日付が必須（無指定は 400）。片方だけ指定されたときは指定側を
    # 基準に 30 日の窓を作る（start を「今日−30日」で埋めると過去の end_date で
    # startDate > endDate になり 400 → 誤って SWPC フォールバックしていた）。
    cme_params = dict(params)
    if not cme_params.get("endDate"):
        cme_params["endDate"] = _default_window()["endDate"]
    if not cme_params.get("startDate"):
        _end = datetime.date.fromisoformat(cme_params["endDate"])
        cme_params["startDate"] = (_end - datetime.timedelta(days=CME_DEFAULT_DAYS)).isoformat()
    if cme_params["startDate"] > cme_params["endDate"]:
        # start_date だけを未来に指定した場合（end を今日で埋めると逆転する）
        cme_params["endDate"] = cme_params["startDate"]

    tasks = []
    if kind in ("all", "flare"):
        tasks.append(("FLR", "太陽フレア", _parse_flare, params))
    if kind in ("all", "cme"):
        tasks.append(("CME", "コロナ質量放出(CME)", _parse_cme, cme_params))
    if kind in ("all", "gst"):
        tasks.append(("GST", "地磁気嵐", _parse_gst, params))
    if kind in ("all", "sep"):
        tasks.append(("SEP", "太陽粒子現象", _parse_sep, params))

    if len(tasks) > 1:
        # 4 カテゴリを並列取得して合計待ち時間を短縮する（表示順は tasks の定義順を維持）
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futures = [ex.submit(_fetch_one, *t) for t in tasks]
            outcomes = [f.result() for f in futures]
    else:
        outcomes = [_fetch_one(*t) for t in tasks]

    for label, rows, jrows, err in outcomes:
        if err is not None:
            errors.append(err)
        else:
            result_map[label] = rows
            result_json[label] = jrows

    if not result_map:
        valid = {"flare", "cme", "gst", "sep", "all", "forecast"}
        if kind not in valid:
            return CallToolResult(
                content=[TextContent(type="text", text="kind は flare/cme/gst/sep/forecast/all のいずれかを指定してください。")],
                structuredContent={"error": "bad kind", "kind": kind, "valid": sorted(valid)},
            )
        # kind は正しいが取得失敗（DONKI 側の障害・URL 移転・JSON でない応答など）。
        # DONKI は認証不要でレート枠も専用（`X-Rate-Limit-Remaining: 9999`）なので、
        # ここで nasa_budget（DEMO_KEY の 30リクエスト/時/IP 共有枠）に触れない。
        # 触れると、apod/neo_today が使い切っただけの枠で**呼び出し前に**止まり、
        # 生きている DONKI まで返せなくなる（移転前の実装にあった二重の害）。
        nasa_reason = ("DONKI の取得に失敗: " + "; ".join(errors)) if errors else "DONKI の取得に失敗"
        nasa_reason = nasa_reason[:300]
        # DONKI が使えないときは**認証不要の NOAA SWPC にフォールバック**する。
        # どちらのデータを返したかは content / structuredContent の両方に明記する（出所の取り違え防止）。
        swpc_error = ""
        try:
            from . import swpc
            fallback = swpc.space_weather_now(kind, nasa_reason=nasa_reason)
        except Exception as e:                      # SWPC 側も例外を漏らさない
            fallback, swpc_error = None, str(e)[:150]
        if fallback is not None:
            return fallback
        return CallToolResult(
            content=[TextContent(type="text", text="宇宙天気データを取得できませんでした（NASA DONKI の取得失敗）。")],
            structuredContent={"error": "fetch failed", "kind": kind, "detail": errors,
                               "swpc_error": swpc_error},
        )

    lines = ["☀️ **NASA 宇宙天気（DONKI）** 出典: ccmc.gsfc.nasa.gov/DONKI-API（NASA CCMC）"]
    for label, rows in result_map.items():
        lines.append(f"\n### {label}")
        if rows:
            lines.extend(rows)
        else:
            lines.append("（期間内の記録なし）")
    if errors:
        lines.append("\n⚠️ 一部カテゴリの取得に失敗: " + "; ".join(errors))
    if kind == "all":
        lines.append("\n🤖 【AIからのインテリジェントアドバイス】宇宙天気は天体観測（オーロラ・電波）や通信・衛星運用に影響します。M級以上のフレアや地磁気嵐が発生している間は、高緯度での短波通信障害や衛星測位誤差が起きやすくなります。")
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={"kind": kind, "start": start_s, "end": end_s,
                           "source": "ccmc.gsfc.nasa.gov/DONKI-API", "data": result_json,
                           "errors": errors},
    )

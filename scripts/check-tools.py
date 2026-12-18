#!/usr/bin/env python3
"""全ツールの回帰検証スクリプト（依存追加なし・標準ライブラリのみ）。

使い方（リポジトリ直下で実行）:
    uv run python scripts/check-tools.py              # 全77ツールを実呼び出し
    uv run python scripts/check-tools.py --offline    # ネットワーク全断を注入して例外漏れを検査
    uv run python scripts/check-tools.py --dead-code  # 未参照定義・未使用importの走査
    uv run python scripts/check-tools.py --only sat_tle,apod
    uv run python scripts/check-tools.py --stdio      # 実クライアント経路（stdio）で代表ツールが応答するか
    uv run python scripts/check-tools.py --concurrency # 並列呼び出し（single-flight・スレッド逃がし）
    uv run python scripts/check-tools.py --json       # 結果をJSONで出力（CI向け）

終了コード: 0=すべて正常 / 1=異常あり（例外漏れ・structuredContent欠落・タイムアウト・デッドコード）
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import collections
import inspect
import json
import os
import re
import sys
import threading
import time
import traceback
import warnings

warnings.filterwarnings("ignore")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

# ツールを「正常系」で実行するためのダミー引数。
# 既定値が None の任意引数（place / object_name / name などは排他グループ）にも入れる。
# PRIMARY が1つでも埋まったツールには座標系（COORDS）を入れない（本来の経路を試すため）。
PRIMARY = {
    "name": "iss", "object_name": "M31", "query": "sentinel", "place": "東京",
    "location": "東京", "identifier": "N1_NO2",
    "category": "人工衛星", "from_port": "東京", "to_port": "大島",
    "telescope": "JCMT", "band": 6, "limit": 3, "max_results": 3,
}
COORDS = {"latitude": 35.68, "lat": 35.68, "longitude": 139.69, "lon": 139.69,
          "ra": 83.82, "dec": -5.39}


# 引数が必須のツールは None を渡すと「引数を指定してください」で終わり、経路が検証されない。
# ゲート専用の安全な引数をここで与える（存在しない ID を渡す削除は冪等なので副作用なし）。
GATE_ARGS = {
    "sky_image_fetch": {"source": "hips2fits", "ra": 10.6847, "dec": 41.2687, "fov_deg": 1.5, "size": 256},
    "scholarly_graph": {"source": "ror", "query": "JAXA", "limit": 3},
    "satellite_transmitters": {"norad_cat_id": 25544, "limit": 5},
    "calendar_event_add": {"title": "ゲート検証用の予定", "date": "2026-10-24", "time": "19:30"},
    "calendar_event_remove": {"id": "user:gate-does-not-exist"},
    # 学術文献は「実際に文献が返る」クエリで経路を検証する（sentinel では何も検証できない）
    "space_literature_search": {"query": "Mars global dust storm", "limit": 3},
    "planetary_evidence": {"object_name": "火星", "limit": 3},
    # 系外惑星・星表・天体情報は「実際に惑星/天体が返る」クエリで経路を検証する
    "exoplanet_search": {"object_name": "TRAPPIST-1", "limit": 3},
    "catalog_search": {"object_name": "M31", "catalog": "2mass", "max_rows": 3},
    "object_lookup": {"object_name": "シリウス", "neighbors": 2},
}
# カレンダーのストアに書き込むツールは、ゲートでは一時ストアへ逃がす（利用者の実データを汚さない）
# 天体異常系（fireball_reports / neo_close_approach）は呼び出し結果を蓄積するのでここに含める。
STORE_WRITE_TOOLS = ("calendar_event_add", "fireball_reports", "neo_close_approach")


def _fill_kwargs(fn) -> dict:
    params = [p for p in inspect.signature(fn).parameters.values()
              if p.default is inspect.Parameter.empty or p.default is None]
    kw = {}
    for p in params:
        if p.name in PRIMARY:
            kw[p.name] = PRIMARY[p.name]
    if not any(p.name in PRIMARY for p in params):
        for p in params:
            if p.name in COORDS:
                kw[p.name] = COORDS[p.name]
    for p in params:
        if p.default is inspect.Parameter.empty and p.name not in kw:
            kw[p.name] = None
    return kw


def sync_fn(tool):
    """ツールの「元の同期関数」を返す。

    server.py は同期ツールを `anyio.to_thread` の async ラッパーとして登録している
    （LLM の並列ツール呼び出しを実際に並行実行するため）。ゲートはネットワークを
    差し替えたりスレッドで直接呼ぶので、ラッパーが持つ `.sync_fn` を使う。
    """
    fn = getattr(tool, "fn", None)
    return getattr(fn, "sync_fn", fn)


def _is_error(result) -> bool:
    sc = getattr(result, "structuredContent", None)
    return isinstance(sc, dict) and bool(sc.get("error"))


# 自前で図を描くツール（figure/1 の注記が必須）。第三者の画像を返すだけの
# ツール（NASA画像検索・EOダッシュボード等）は対象外。
DRAWN_FIGURE_TOOLS = (
    "solar_system_now", "sat_ground_track", "planetary_orbiter_track",
    "planetary_rover_location_map", "sky_map_with_satellites", "solar_eclipse_series",
    "astronomy_weather", "moon_phase_map", "space_calendar", "observing_sheet",
)


def figure_issues(tool: str, result) -> list:
    """figure/1（図の注記）の検証。

    LLM はピクセルから描画規約を推測できないため、描画系ツールは
    structuredContent.figure（注記・視点・縮尺・自己検証）を必ず返す。
    """
    sc = getattr(result, "structuredContent", None)
    if not isinstance(sc, dict):
        return []
    fig = sc.get("figure")
    if not isinstance(fig, dict):
        if tool in DRAWN_FIGURE_TOOLS:
            return ["figure/1 未対応（描画系なのに structuredContent.figure がありません）"]
        return []
    out = []
    if fig.get("schema") != "figure/1":
        out.append("figure.schema が figure/1 ではありません")
    notes = fig.get("notes")
    if not isinstance(notes, list) or not notes or not all(
            isinstance(n, str) and n.strip() for n in notes):
        out.append("figure.notes が空です（図の注記は必須）")
    cap = fig.get("caption")
    if not isinstance(cap, str) or not cap.strip():
        out.append("figure.caption がありません")
    ver = fig.get("verify")
    if ver is not None:
        if not (isinstance(ver, dict) and ver.get("ok")):
            out.append("figure.verify.ok が真ではありません: {}".format(str(ver)[:120]))
        elif ver.get("periapsis_resolvable") is False:
            # 近点が画素から確認できないと申告した図は、その旨を注記に必ず書いていること
            joined = "".join(fig.get("notes") or [])
            if "内側" not in joined and "確認できない" not in joined:
                out.append("verify.periapsis_resolvable が偽なのに、注記に説明がありません")
    return out



# メディア（画像/音声/動画）を返すツールは、インライン描画できないハーネス
# （CLI系・Android系の codex / opencode など）向けに「アイコン付きリンク」を
# メディア本体より前に必ず出す。ここではその徹底を機械的に検査する。
MEDIA_LINK_RE = re.compile(
    r"(?:🖼|🎧|🎬|📄)" + chr(0xFE0F) + "?"
    + r"\s*\[[^\]]+\]\((?:https?://|file://)")


def _has_media_ref(obj) -> bool:
    """structuredContent のどこかに画像/音声/動画のURLか保存パスがあるか。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and v and isinstance(k, str) and (
                    k.endswith("_url") or k.endswith("_path") or k in ("images", "path", "url")):
                return True
            if isinstance(v, list) and v and k == "images":
                return True
            if _has_media_ref(v):
                return True
    elif isinstance(obj, list):
        return any(_has_media_ref(v) for v in obj[:5])
    return False


def _has_key(obj, suffixes) -> bool:
    """structuredContent のどこかに指定の接尾辞のキーがあるか（音声/動画URLの検出）。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.endswith(tuple(suffixes)) and isinstance(v, str) and v:
                return True
            if _has_key(v, suffixes):
                return True
    elif isinstance(obj, list):
        return any(_has_key(v, suffixes) for v in obj[:5])
    return False


def _icon_link(text: str, icon: str) -> bool:
    """指定アイコンの直後（VS16・空白を挟んで可）に markdown リンクが続いているか。"""
    for i, ch in enumerate(text):
        if ch != icon:
            continue
        rest = text[i + 1:]
        if rest.startswith(chr(0xFE0F)):      # 異体字セレクタ（絵文字表示）は読み飛ばす
            rest = rest[1:]
        if re.match(r"\s*\[[^\]]+\]\((?:https?://|file://)", rest):
            return True
    return False


def _media_text_issues(text: str) -> list:
    """content のテキストが「リンクの見た目」と「改行」の規約を守っているか。

    (a) リンク行は `🖼️ [画像を開く: 対象](URL)` の統一形式（`img_common` が生成する
        動詞5種のみ）。ツールごとに手書きすると「サムネイル画像を開く: 」「動画を再生: 」
        のようにばらつく。
    (b) 配信される形でメディアのリンク行が前後とも空行で区切られていること。Markdown は
        単一改行を同一段落に畳み込むため、複数の画像を返すとリンクが1行に融合する
        （クライアント描画で実測）。配信時は `server._delivered` が
        `img_common.layout_media_links` で空行を補うので、**整形後**のテキストで検査する
        （ツールが空行を書くかどうかではなく、ユーザーが見る形を検査する）。
        整形そのものが機能しているかは `delivery_issues()` が確かめる。
    """
    from space_finder_mcp import img_common as _ic
    out = []
    for line in text.split(chr(10)):
        if not _ic.is_media_link_line(line):
            continue
        label = _ic.media_link_label(line) or ""
        if not _ic.canonical_media_label(label):
            out.append("リンクの見た目が統一されていません（`{}` → `画像を開く: …` 等）: {}"
                       .format(label[:40], line.strip()[:80]))
    laid = _ic.layout_media_links(text)
    lines = laid.split(chr(10))
    for i, line in enumerate(lines):
        if not _ic.is_media_link_line(line):
            continue
        prev = lines[i - 1] if i > 0 else ""
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if prev.strip() or nxt.strip():
            out.append("メディアのリンク行が空行で区切られていません（改行が畳み込まれます）: {}"
                       .format(line.strip()[:80]))
    return out


def count_media_links(result) -> int:
    """content のテキストにある「アイコン付きリンク行」の数。"""
    from space_finder_mcp import img_common as _ic
    n = 0
    for c in (getattr(result, "content", None) or []):
        if getattr(c, "type", "") != "text":
            continue
        for line in (getattr(c, "text", "") or "").split(chr(10)):
            if _ic.is_media_link_line(line):
                n += 1
    return n


def delivery_issues() -> list:
    """`server._threaded`（全ツールの唯一の出口）が content を整形して配送するかを検査する。

    ゲートは同期関数（`.sync_fn`）を直接叩くため、出口の整形は別途ここで確かめる。
    融合したリンクを含む結果を流し、配送後に空行で区切られていることを見る。
    """
    from space_finder_mcp.server import _threaded
    from mcp.types import CallToolResult, TextContent
    from space_finder_mcp import img_common as _ic

    def fake_tool():
        return CallToolResult(
            content=[TextContent(type="text", text=chr(10).join([
                "caption",
                "🖼️ [画像を開く: A](https://example.invalid/a.jpg)",
                "🖼️ [画像を開く: B](https://example.invalid/b.jpg)",
                "tail"]))],
            structuredContent={"image_url": "https://example.invalid/a.jpg"})

    out = []
    r = asyncio.run(_threaded(fake_tool)())
    text = chr(10).join(getattr(c, "text", "") for c in (getattr(r, "content", None) or []))
    lines = text.split(chr(10))
    for i, line in enumerate(lines):
        if not _ic.is_media_link_line(line):
            continue
        prev = lines[i - 1] if i > 0 else ""
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if prev.strip() or nxt.strip():
            out.append("配信時（_threaded）にリンク行が空行で区切られていません: {}"
                       .format(line.strip()[:80]))
    if r is not None and getattr(r, "structuredContent", None) != \
            {"image_url": "https://example.invalid/a.jpg"}:
        out.append("配信時に structuredContent が失われています")
    return out


def media_issues(tool, result) -> list:
    """メディアを含む結果の「リンク先行」検査。

    画像ブロックを返すツールは content の画像より前にアイコン付きリンク
    （🖼️/🎧/🎬/📄 [◯◯を開く](URL または file:///…)）を必ず置く。インライン画像を
    描かないツール（apod / eodashboard_detail / search_space_audio 等）も、
    structuredContent に image_url / audio_url / video_url を載せるなら
    そのアイコンのリンクが content に必要。structuredContent には再参照できるよう
    URLか保存パスを入れ、image_path がある場合は実ファイルの存在まで確かめる。
    """
    blocks = list(getattr(result, "content", None) or [])
    kinds = [getattr(c, "type", "?") for c in blocks]
    sc = getattr(result, "structuredContent", None)
    has_image = _has_key(sc, ("image_url",))
    has_audio = _has_key(sc, ("audio_url",))
    has_video = _has_key(sc, ("video_url",))
    text = chr(10).join(getattr(c, "text", "") for c in blocks if getattr(c, "type", "") == "text")
    # メディアを返さないツールでも、リンクがあるなら見た目・改行の規約は検査する。
    # 検査は配信時（`server._delivered`）と同じく「テキストブロック単位」で行う
    # （ブロックをまたいだ連結は描画側の段落とは限らないため）。
    out = []
    for blk in blocks:
        if getattr(blk, "type", "") == "text":
            out.extend(_media_text_issues(getattr(blk, "text", "") or ""))
    if "image" not in kinds and not has_image and not has_audio and not has_video:
        return out
    if "image" in kinds:
        idx = kinds.index("image")
        before = chr(10).join(getattr(c, "text", "") for c in blocks[:idx])
        if not MEDIA_LINK_RE.search(before):
            out.append("画像より前にアイコン付きリンク（🖼️ [◯◯を開く](URL)）がありません")
    if has_image and not _icon_link(text, "🖼"):
        out.append("画像URLがあるのにアイコン付きリンク（🖼️ [◯◯を開く](URL)）が content にありません")
    if has_audio and not _icon_link(text, "🎧"):
        out.append("音声のアイコン付きリンク（🎧 [◯◯を開く](URL)）が content にありません")
    if has_video and not _icon_link(text, "🎬"):
        out.append("動画のアイコン付きリンク（🎬 [◯◯を開く](URL)）が content にありません")
    if not isinstance(sc, dict) or not _has_media_ref(sc):
        out.append("structuredContent に画像のURL/保存パスがありません（image_url / image_path 等）")
    if isinstance(sc, dict):
        path = sc.get("image_path")
        if isinstance(path, str) and path and not os.path.exists(path):
            out.append("structuredContent.image_path のファイルが存在しません: {}".format(path))
    return out


# 引数を変えないと通らない経路（彗星の軌道面ビュー）を明示的に叩く。
# (表示名, 引数, 期待する円錐曲線の種別)
FIGURES_EXTRA_CALLS = (
    ("solar_system_now[comet_orbit/ellipse]", "solar_system_now",
     {"comet": "ハレー彗星", "view": "comet_orbit"}, {"conic_kind": "ellipse"}),
    ("solar_system_now[asteroid_orbit/ellipse]", "solar_system_now",
     {"asteroid": "ベンヌ", "view": "asteroid_orbit"}, {"conic_kind": "ellipse"}),
    ("solar_system_now[comet_orbit/hyperbola]", "solar_system_now",
     {"comet": "C/2023 A3", "view": "comet_orbit"}, {"conic_kind": "hyperbola"}),
    # 超長距離の楕円（a≳10^4 AU）: 近日点が画面で数px以下になり、誇張した太陽円盤の
    # 内側に入る。近点の等値検査はできず「注記で明示＋上界検査」になる経路を固定する。
    ("solar_system_now[comet_orbit/超長距離楕円]", "solar_system_now",
     {"comet": "C/2004 R2", "view": "comet_orbit"}, {"conic_kind": "ellipse"}),
    # 複数パネル（1彗星=1パネル）: conic は panels[] 側に入るので kind だけ検査する
    ("solar_system_now[comet_orbit/複数パネル]", "solar_system_now",
     {"comet": "ハレー彗星,C/2004 R2", "view": "comet_orbit"}, {"figure_kind": "orbit_plane_set"}),
    # 彗星の見え方チャート（距離 r/Δ・予想光度・太陽離角の3段パネル）。
    # 位置は Horizons の N 体解で、近日点・地球最接近・今日の縦線と極値ラベルが入る。
    ("solar_system_now[apparition]", "solar_system_now",
     {"comet": "169P", "view": "apparition", "days": 120}, {"figure_kind": "comet_apparition"}),
    # 期間の端で r が最小（＝近日点ではなく期間内の最小）になる経路: マーカーを
    # 「近日点」と呼ばず、注記も「期間の端」を明示する（ハレー彗星は 2061 年まで近づく）
    #   基準時刻は固定する。この経路の構図（曲線とラベルの位置関係）は「今日」に依存し、
    #   日が変わると極値ラベルの置き場所が変わる。2026 年 10 月の実測では 1px のラベル重なりで
    #   ゲートが落ちた（日付依存の化粧ずれ）。他の 2 経路は now 経路を覆うため固定しない。
    ("solar_system_now[apparition/期間の端]", "solar_system_now",
     {"comet": "ハレー彗星", "view": "apparition", "days": 400,
      "when": "2026-10-27T00:00:00+09:00"}, {"figure_kind": "comet_apparition"}),
    # 双曲線彗星（e>1・閉じない・次回の近日点は無い）
    ("solar_system_now[apparition/双曲線]", "solar_system_now",
     {"comet": "C/2023 A3", "view": "apparition", "days": 120}, {"figure_kind": "comet_apparition"}),
    # 太陽系俯瞰図に彗星の通過経路（破線）を重ねる経路。対数縮尺では形が歪むことを注記に
    # 出し、太陽の描画円盤の内側に来る目印は「描かず理由を注記」にする分岐を固定する。
    ("solar_system_now[route/simple]", "solar_system_now",
     {"comet": "エンケ彗星", "route": True}, {"figure_kind": "heliocentric_overview"}),
    # 線形縮尺（±45AU に収まるので accurate を維持）: 経路の形が本当の軌道になる経路
    ("solar_system_now[route/accurate]", "solar_system_now",
     {"comet": "エンケ彗星", "route": True, "engine": "accurate"},
     {"figure_kind": "heliocentric_overview"}),
    # 近日点が誇張した太陽円盤の内側に入る経路（目印は描かず、確認できない旨を注記に出す）
    ("solar_system_now[route/近日点が太陽円盤の内側]", "solar_system_now",
     {"comet": "紫金山・アトラス彗星", "route": True}, {"figure_kind": "heliocentric_overview"}),
    # 表示範囲の指定（range_au）: 土星より内側だけを拡大して見せる経路。範囲外の天体・軌道の円は
    # 描かず、注記へ数値付きで列挙する分岐（黙って消さない）を両エンジンで固定する。
    # 斜め俯瞰（projection="oblique"）: 弱い透視・対数動径。verify は期待 px を
    # 描画と同じ投影から出してマーカーの白点を画素で確かめる（method=oblique_expected_px+marker_core）。
    ("solar_system_now[oblique/惑星]", "solar_system_now",
     {"projection": "oblique", "when": "2026-10-30T03:00:00Z"},
     {"figure_kind": "heliocentric_overview"}),
    ("solar_system_now[oblique/彗星+経路]", "solar_system_now",
     {"projection": "oblique", "comet": "ハレー彗星", "route": True,
      "when": "2026-10-30T03:00:00Z"},
     {"figure_kind": "heliocentric_overview"}),
    ("solar_system_now[range_au=10/simple]", "solar_system_now",
     {"range_au": 10}, {"figure_kind": "heliocentric_overview"}),
    ("solar_system_now[range_au=10/accurate]", "solar_system_now",
     {"range_au": 10, "engine": "accurate"}, {"figure_kind": "heliocentric_overview"}),
    # 経路が範囲内に収まる（線形維持）／収まらない（対数版へ落ちて範囲外を注記）の両方
    ("solar_system_now[range_au=10/route内に収まる]", "solar_system_now",
     {"comet": "エンケ彗星", "route": True, "engine": "accurate", "range_au": 10},
     {"figure_kind": "heliocentric_overview"}),
    ("solar_system_now[range_au=5/routeが範囲外]", "solar_system_now",
     {"comet": "ハレー彗星", "route": True, "range_au": 5},
     {"figure_kind": "heliocentric_overview"}),
    # 天体名・"fit" での範囲指定（LLM が「火星まで」と判断して縮尺を選ぶ経路）。
    # 名前は長半径×1.08 で解決し、決め方を figure.notes と structuredContent.range_resolved に出す。
    ("solar_system_now[range_au=木星まで]", "solar_system_now",
     {"range_au": "木星まで", "engine": "accurate"}, {"figure_kind": "heliocentric_overview"}),
    ("solar_system_now[range_au=fit]", "solar_system_now",
     {"range_au": "fit", "comet": "エンケ彗星", "route": True},
     {"figure_kind": "heliocentric_overview"}),
    # 1光日の系: 探査機を指定すると、真距離の1光日リング・投影での1光日リング・◇（到達時
    # の方向）・到達予測日を図と注記に出す経路。リングが枠に入るよう表示範囲も広げる。
    # （黄緯 35.2° のボイジャー1号＝投影 141.6 AU と真距離 173.14 AU が別の円になる例）
    ("solar_system_now[1光日/ボイジャー1号]", "solar_system_now",
     {"probe": "ボイジャー1号"}, {"figure_kind": "heliocentric_overview"}),
    # 黄緯が小さい例（パイオニア10号・黄緯 3.0°）: 真距離の円と投影の円が図上でほぼ重なり、
    # その旨を注記に出す分岐を固定する
    ("solar_system_now[1光日/パイオニア10号]", "solar_system_now",
     {"probe": "パイオニア10号"}, {"figure_kind": "heliocentric_overview"}),
    # 表示範囲を絞ったときは1光日リングを描かず、理由（範囲外）を注記に出す分岐
    ("solar_system_now[1光日/表示範囲外]", "solar_system_now",
     {"probe": "ボイジャー1号", "range_au": 10}, {"figure_kind": "heliocentric_overview"}),
    # 日食は既定引数だと「その観測地で見える食」が無い場合があるため、可視の例で叩く
    # 1光日リング/◇は範囲外・探査機マーカーも範囲外（描いていないものを検証で探さない）
    ("solar_system_now[1光日/範囲外の探査機]", "solar_system_now",
     {"probe": "ボイジャー1号", "probe2": "ボイジャー2号", "route": True, "range_au": 40,
      "when": "2026-10-31T00:00:00Z"}, {"figure_kind": "heliocentric_overview"}),
    # 天体中心 3D の斜め俯瞰（mode="orbit3d"）。軌道傾斜は Horizons の接触軌道要素から出す経路。
    ("planetary_orbiter_track[3D斜め俯瞰/LRO]", "planetary_orbiter_track",
     {"body": "moon", "orbiter": "lro", "mode": "orbit3d",
      "when": "2026-10-31T00:00:00Z"}, {"figure_kind": "orbit3d"}),
    ("planetary_orbiter_track[3D斜め俯瞰/真上]", "planetary_orbiter_track",
     {"body": "moon", "orbiter": "lro", "mode": "orbit3d", "elevation": 90,
      "when": "2026-10-31T00:00:00Z"}, {"figure_kind": "orbit3d"}),
    # 地点マーカー（落点マップ）: 過去機の公表落点を天体面地図に描く経路
    ("planetary_orbiter_track[かぐや落点]", "planetary_orbiter_track",
     {"body": "moon", "orbiter": "かぐや"}, {"figure_kind": "impact_site_map"}),
    # 地点マーカーの複数描画（着陸地点6地点＝番号＋凡例、単独＝局所図）
    ("planetary_orbiter_track[アポロ6地点]", "planetary_orbiter_track",
     {"body": "moon", "sites": "apollo"}, {"figure_kind": "landing_site_map"}),
    ("planetary_orbiter_track[アポロ11号]", "planetary_orbiter_track",
     {"body": "moon", "sites": "apollo11"}, {"figure_kind": "landing_site_map"}),
    # 新しくできたクレーター（自然衝突の最新＝マクゲッチン／人工物衝突の最新＝ファルコン9上段）。
    # 人工物の地点は経度が 0〜360°E で公表されるため、折り返し描画の経路もここで通す。
    ("planetary_orbiter_track[月の新クレーター2地点]", "planetary_orbiter_track",
     {"body": "moon", "sites": "newcrater"}, {"figure_kind": "impact_site_map"}),
    ("planetary_orbiter_track[マクゲッチン]", "planetary_orbiter_track",
     {"body": "moon", "sites": "mcgetchin"}, {"figure_kind": "impact_site_map"}),
    ("planetary_orbiter_track[ファルコン9上段]", "planetary_orbiter_track",
     {"body": "moon", "sites": "falcon9"}, {"figure_kind": "impact_site_map"}),
    # 全球地形画像が無い天体（木星）: 座標グリッドに衝突地点を描く経路
    ("planetary_orbiter_track[木星SL9衝突地点]", "planetary_orbiter_track",
     {"body": "jupiter", "sites": "all"}, {"figure_kind": "impact_site_map"}),
    # 他惑星: 金星（座標グリッド・9地点）と火星（画像地図・12地点）
    ("planetary_orbiter_track[金星着陸9地点]", "planetary_orbiter_track",
     {"body": "venus", "sites": "all"}, {"figure_kind": "landing_site_map"}),
    ("planetary_orbiter_track[火星着陸12地点]", "planetary_orbiter_track",
     {"body": "mars", "sites": "all"}, {"figure_kind": "landing_site_map"}),
    # 1枚全球画像ベースマップ（タイタン＝Cassini 全球図にホイヘンス着陸点）
    ("planetary_orbiter_track[タイタン着陸点]", "planetary_orbiter_track",
     {"body": "titan", "sites": "all"}, {"figure_kind": "landing_site_map"}),
    # 地点なしの地図のみ（全球画像を表示するだけの経路）
    ("planetary_orbiter_track[エウロパ全球図]", "planetary_orbiter_track",
     {"body": "europa", "sites": "map"}, {"figure_kind": "body_map"}),
    ("solar_eclipse_series[可視の日食]", "solar_eclipse_series",
     {"place": "ロンドン"}, {"figure_kind": "eclipse_panels"}),
    ("solar_eclipse_series[深い部分食]", "solar_eclipse_series",
     {"place": "東京", "date": "2035-09-02"}, {"figure_kind": "eclipse_panels"}),
    # 雨雲・降水画像（日本国内のみ添付される）: figure.kind を検査
    ("astronomy_weather[雨雲・降水画像]", "astronomy_weather",
     {"place": "東京"}, {"figure_kind": "weather_rain_panels"}),
    # 観測判断シート（判定＋雲量の予報＋衛星＋雨雲の合成）: 判定と地点マーカーの画素を見る
    ("observing_sheet[判断シート]", "observing_sheet",
     {"place": "東京"}, {"figure_kind": "observing_sheet"}),
    # 月齢マップ: 月齢カレンダー・朔の日（照度0で輝面を描かない経路）・朔望月パネル。
    ("moon_phase_map[月齢カレンダー]", "moon_phase_map",
     {"date": "2026-09", "place": "東京"}, {"figure_kind": "moon_phase_calendar"}),
    ("moon_phase_map[朔の日]", "moon_phase_map",
     {"date": "2026-09-11", "place": "東京"}, {"figure_kind": "moon_phase_calendar"}),
    ("moon_phase_map[朔望月パネル]", "moon_phase_map",
     {"layout": "lunation", "place": "東京", "days": 8},
     {"figure_kind": "moon_phase_lunation"}),
    # ローバーのフォボス（MMX / IDEFIX）経路: 着陸地点未公表（制約帯のみ）と、
    # 地点を明示した経路（公表後に使う）。全局図ベースマップなので verify.ok を見る。
    ("planetary_rover_location_map[フォボス着陸地点未公表]", "planetary_rover_location_map",
     {"body": "phobos", "rover": "idefix"}, {"figure_kind": "ground_track_map"}),
    ("planetary_rover_location_map[フォボス地点指定]", "planetary_rover_location_map",
     {"body": "phobos", "rover": "idefix", "site_lat": 1.0, "site_lon_w": 49.0},
     {"figure_kind": "ground_track_map"}),
    # 月面ローバー: 2 段構え（位置図 + 局地サイトプラン）。
    # Apollo 15 は LM・旗・ALSEP・LRRR・LRV の 5 点が全部描ける最も情報量の多い例。
    ("planetary_rover_location_map[アポロ15号月面遺跡]", "planetary_rover_location_map",
     {"body": "moon", "rover": "apollo15"}, {"figure_kind": "ground_track_map"}),
    # Apollo 12 は LM のすぐ隣にサーベイヤー3号があり、近傍着陸地点の重ね表示も出る。
    ("planetary_rover_location_map[アポロ12号月面遺跡]", "planetary_rover_location_map",
     {"body": "moon", "rover": "apollo12"}, {"figure_kind": "ground_track_map"}),
)


def content_noise_issues(result) -> list:
    """content 本文（人間向けチャネル）に機械向けのノイズが載っていないか検査する。

    生の例外 repr（urllib3 の接続プール表現など）や HTML の断片が本文に埋まると、
    表示がログになる（実測: DLR の読み込みタイムアウトで 200 字超、SIMBAD の 404 で
    HTML の head がそのまま返った）。元の文字列は structuredContent.error（機械向け
    チャネル）に残し、content には input_utils.error_brief の短い文を使う。
    エラー結果の本文こそ人間が読むので、ERROR_RESULT より優先して失敗と数える。
    """
    issues = []
    pats = (
        ("ConnectionPool(", "生の例外 repr（urllib3）"),
        ("Max retries exceeded", "生の例外 repr（urllib3）"),
        ("Traceback (most recent", "トレースバック"),
        ("<!doctype", "HTML の断片"),
    )
    for c in getattr(result, "content", []) or []:
        text = getattr(c, "text", "") or ""
        for pat, label in pats:
            if pat in text:
                issues.append("本文に{}が含まれる: {!r}".format(label, pat))
    return issues


def figure_extra_rows(timeout=180.0) -> list:
    """figure/1 の追加経路（view="comet_orbit"）を実行して検証する。

    全ツール実行は既定引数で呼ぶため、view を変えないと通らない経路は
    ここで明示的にカバーする（e>=1 の閉じない軌道の扱いも検査する）。
    """
    from space_finder_mcp.server import mcp as _mcp
    rows = []
    for label, tool_name, kw, expect in FIGURES_EXTRA_CALLS:
        # 登録済みツールは anyio スレッド実行の async ラッパーなので、元の同期関数を取る
        fn = sync_fn(_mcp._tool_manager._tools[tool_name])
        out = {}

        def call():
            try:
                out["r"] = fn(**kw)
            except Exception as e:
                out["exc"] = "{}: {}".format(type(e).__name__, e)

        th = threading.Thread(target=call, daemon=True)
        t0 = time.perf_counter()
        th.start()
        th.join(timeout)
        dt = time.perf_counter() - t0
        if th.is_alive():
            rows.append({"tool": label, "status": "TIMEOUT", "seconds": round(dt, 2)})
            continue
        if "exc" in out:
            rows.append({"tool": label, "status": "LEAKED_EXCEPTION", "seconds": round(dt, 2),
                         "detail": str(out["exc"])[:200]})
            continue
        r = out["r"]
        sc = getattr(r, "structuredContent", None)
        fig = (sc or {}).get("figure") if isinstance(sc, dict) else None
        conic = (fig or {}).get("conic") or {}
        issues = figure_issues(tool_name, r)
        want_kind = expect.get("conic_kind")
        if want_kind and conic.get("kind") != want_kind:
            issues.append("conic.kind={} を期待（実際 {}）".format(want_kind, conic.get("kind")))
        if want_kind in ("hyperbola", "parabola") and conic.get("closed"):
            issues.append("閉じない軌道なのに conic.closed が真")
        want_fig = expect.get("figure_kind")
        if want_fig and (fig or {}).get("kind") != want_fig:
            issues.append("figure.kind={} を期待（実際 {}）".format(want_fig, (fig or {}).get("kind")))
        if not ((fig or {}).get("verify") or {}).get("ok"):
            issues.append("figure.verify.ok が真ではありません")
        rows.append({"tool": label, "status": "FIGURE_INVALID" if issues else "OK",
                     "seconds": round(dt, 2), "figure_issues": issues, "conic": conic,
                     "figure": {"kind": (fig or {}).get("kind"),
                                "notes": len((fig or {}).get("notes") or []),
                                "verify_ok": ((fig or {}).get("verify") or {}).get("ok")}})
    return rows

# 画像を返す条件が既定引数では満たされないツールの追加経路（規約13のリンク先行を機械的に検査する）。
MEDIA_EXTRA_CALLS = (
    # MAST は preview_image のときだけプレビュー画像を返す（既定はテキストのみ）
    ("mast_observations[preview_image]", "mast_observations",
     {"ra": 189.9976, "dec": -11.6231, "radius": 0.02, "mission": "JWST",
      "preview_image": True, "limit": 1}),
    # 彗星の見え方チャートは view="apparition" のときだけ画像を返す（content の先頭に
    # アイコン付きリンク＋保存先、structuredContent.image_path が入るかを機械的に検査）
    ("solar_system_now[apparition]", "solar_system_now",
     {"comet": "169P", "view": "apparition", "days": 60}),
    # 通過経路を重ねた俯瞰図も画像を返す（リンク先行と image_path を機械的に検査）
    ("solar_system_now[route]", "solar_system_now",
     {"comet": "エンケ彗星", "route": True}),
    ("solar_system_now[asteroid_orbit]", "solar_system_now",
     {"asteroid": "ベンヌ", "view": "asteroid_orbit"}),
)


def media_extra_rows(timeout=180.0) -> list:
    """メディア（画像）を返す追加経路を実行し、リンク先行（規約13）を検査する。"""
    from space_finder_mcp.server import mcp as _mcp
    rows = []
    for label, tool_name, kw in MEDIA_EXTRA_CALLS:
        fn = sync_fn(_mcp._tool_manager._tools[tool_name])
        out = {}

        def call():
            try:
                out["r"] = fn(**kw)
            except Exception as e:
                out["exc"] = "{}: {}".format(type(e).__name__, e)

        th = threading.Thread(target=call, daemon=True)
        t0 = time.perf_counter()
        th.start()
        th.join(timeout)
        dt = time.perf_counter() - t0
        if th.is_alive():
            rows.append({"tool": label, "status": "TIMEOUT", "seconds": round(dt, 2)})
            continue
        if "exc" in out:
            rows.append({"tool": label, "status": "LEAKED_EXCEPTION", "seconds": round(dt, 2),
                         "detail": str(out["exc"])[:200]})
            continue
        r = out["r"]
        blocks = [getattr(c, "type", "?") for c in (getattr(r, "content", None) or [])]
        issues = media_issues(tool_name, r)
        rows.append({"tool": label, "status": "MEDIA_INVALID" if issues else "OK",
                     "seconds": round(dt, 2), "blocks": blocks,
                     "media_links": count_media_links(r), "media_issues": issues})
    return rows


def run_all(only=None, timeout=180, offline=False) -> list:
    """全ツールを実行して結果を返す。offline=True なら requests を必ず失敗させる。"""
    import requests
    from space_finder_mcp.server import mcp

    orig_get, orig_post = requests.get, requests.post
    orig_sess_req = requests.Session.request
    if offline:
        def boom(*a, **k):
            raise requests.ConnectionError("check-tools: simulated network failure")
        requests.get, requests.post = boom, boom
        requests.Session.request = boom

    import os
    import tempfile
    from space_finder_mcp import calendar_store

    rows = []
    orig_store_path = calendar_store.STORE_PATH
    names = sorted(mcp._tool_manager._tools)
    if only:
        names = [n for n in names if n in only]
    try:
        for name in names:
            fn = sync_fn(mcp._tool_manager._tools[name])
            out = {}

            tmp_store = None
            if name in STORE_WRITE_TOOLS:                   # 実ストアを汚さないよう一時ファイルへ
                fd, tmp_store = tempfile.mkstemp(suffix=".json")
                os.close(fd)
                os.remove(tmp_store)
                calendar_store.STORE_PATH = tmp_store

            def call():
                try:
                    kw = _fill_kwargs(fn)
                    kw.update(GATE_ARGS.get(name, {}))
                    out["result"] = fn(**kw)
                except Exception as e:                      # 例外が外へ漏れた = 異常
                    out["exc"] = "{}: {}".format(type(e).__name__, e)

            try:
                th = threading.Thread(target=call, daemon=True)
                t0 = time.perf_counter()
                th.start()
                th.join(timeout)
                dt = time.perf_counter() - t0
            finally:
                calendar_store.STORE_PATH = orig_store_path
                if tmp_store and os.path.exists(tmp_store):
                    try:
                        os.remove(tmp_store)
                    except OSError:
                        pass
            if th.is_alive():
                rows.append({"tool": name, "status": "TIMEOUT", "seconds": round(dt, 2)})
                continue
            if "exc" in out:
                rows.append({"tool": name, "status": "LEAKED_EXCEPTION", "seconds": round(dt, 2),
                             "detail": str(out["exc"])[:200]})
                continue
            r = out.get("result")
            sc = getattr(r, "structuredContent", None)
            kinds = [getattr(c, "type", "?") for c in getattr(r, "content", [])]
            fig = sc.get("figure") if isinstance(sc, dict) else None
            fissues = figure_issues(name, r) if "image" in kinds else []
            missues = media_issues(name, r)
            nissues = content_noise_issues(r)
            # 「未対応（figure なし）」は移行中のため警告どまり、内容が不正なら FAIL。
            invalid = [i for i in fissues if not i.startswith("figure/1 未対応")]
            fsum = ({"kind": fig.get("kind"), "notes": len(fig.get("notes") or []),
                     "verify_ok": (fig.get("verify") or {}).get("ok")}
                    if isinstance(fig, dict) else None)
            rows.append({"tool": name,
                         "status": ("CONTENT_NOISE" if nissues
                                    else ("ERROR_RESULT" if _is_error(r)
                                          else ("MEDIA_INVALID" if missues
                                                else ("FIGURE_INVALID" if invalid else "OK")))),
                         "seconds": round(dt, 2), "blocks": kinds,
                         "has_structured_content": isinstance(sc, dict),
                         "figure": fsum, "figure_issues": fissues,
                         "media_links": count_media_links(r),
                         "media_issues": missues,
                         "noise_issues": nissues,
                         "detail": (sc.get("error") if _is_error(r) else None)})
    finally:
        calendar_store.STORE_PATH = orig_store_path
        requests.get, requests.post = orig_get, orig_post
        requests.Session.request = orig_sess_req
    return rows


def stdio_report(timeout: float = 90.0) -> list:
    """stdio（実際の MCPクライアント経路）で代表ツールが応答するかを検査する。

    起動方法はドキュメントと同じ `python -c "from space_finder_mcp import main; main()"`。
    mcp の stdio サーバーが動き出した後に numpy / matplotlib / skyfield を import すると
    **import が返らずツール呼び出しが無応答になる**（実測: Windows 11 + Python 3.11。
    numpy・matplotlib.pyplot・skyfield.api が HANG、PIL.Image・sgp4・requests は OK）。
    server.py が起動時に numpy を事前 import して回避しているが、再発はここで検出する
    （関数を直接呼ぶ他の検査では絶対に見つからない種類の不具合）。
    """
    import json as _json
    import subprocess
    import threading

    calls = [
        ("constellation_now", {"place": "東京"}, "numpy をツール実行時に import する経路"),
        ("moon_phase_map", {"place": "東京"}, "skyfield + numpy の計算経路"),
        ("sky_map_with_satellites", {"place": "東京", "engine": "accurate"},
         "旧 engine 名（互換）を渡したときの Pillow 描画経路"),
        ("solar_system_now", {"engine": "accurate"}, "線形縮尺の Pillow 描画経路"),
        ("sat_ground_track", {"name": "iss"}, "sgp4 + Pillow の描画経路"),
        ("space_weather", {"kind": "forecast"},
         "SWPC 予報の取得経路（DONKI を経由しない forecast 分岐）"),
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-c", "from space_finder_mcp import main; main()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=ROOT, env=env, text=True, encoding="utf-8", bufsize=1)
    lines = []
    threading.Thread(target=lambda: [lines.append(x) for x in proc.stdout], daemon=True).start()

    def send(obj):
        proc.stdin.write(_json.dumps(obj) + chr(10))
        proc.stdin.flush()

    def wait_for(msg_id, limit):
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < limit:
            for ln in lines:
                if '"id": {}'.format(msg_id) in ln or '"id":{}'.format(msg_id) in ln:
                    return time.perf_counter() - t0
            time.sleep(0.2)
        return None

    rows = []
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                         "clientInfo": {"name": "check-tools", "version": "1"}}})
        if wait_for(1, 30) is None:
            rows.append({"tool": "(handshake)", "status": "TIMEOUT", "seconds": 0.0,
                         "detail": "initialize に応答がありません"})
            return rows
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        dt = wait_for(2, 30)
        rows.append({"tool": "(tools/list)", "status": "OK" if dt is not None else "TIMEOUT",
                     "seconds": round(dt or 0.0, 2),
                     "detail": "ツール一覧が返るか（stdio ハンドシェイク）"})
        for i, (name, args, why) in enumerate(calls, start=3):
            send({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                  "params": {"name": name, "arguments": args}})
            dt = wait_for(i, timeout)
            rows.append({"tool": name, "status": "OK" if dt is not None else "TIMEOUT",
                         "seconds": round(dt or 0.0, 2), "detail": why})
    finally:
        try:
            proc.kill()
        except Exception:
            pass
    return rows


def concurrency_report(timeout: float = 120.0) -> list:
    """並列ツール呼び出しの検査（LLM が複数ツールを同時に投げる前提の検証）。

    1. **single-flight**: 同じ引数の並行呼び出しは1回の実行にまとまる（ttl_cache）。
       まとめが無いと N 並列＝N 回の API 呼び出しになり、共有枠（NASA DEMO_KEY 等）を
       無駄に食う。
    2. **実際に並行に走る**: 別々の引数の並行呼び出しは wall ≈ 最大値（合計にならない）。
       server.py は同期ツールを `anyio.to_thread` に逃がしているので、イベントループを
       塞がない（逃がす前は wall = 合計だった）。
    3. **並行でも壊れない**: 全ツールが CallToolResult（structuredContent 付き）を返し、
       例外を外へ漏らさない。
    """
    import concurrent.futures as cf
    import requests
    from space_finder_mcp.cache import ttl_cache
    from space_finder_mcp.server import mcp

    rows = []

    # --- 1) single-flight（合成関数で決定的に検査。ネットワーク不要）---
    calls = []

    @ttl_cache(60, maxsize=4)
    def _probe(x):
        calls.append(x)
        time.sleep(0.3)
        return {"v": x}

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        t0 = time.perf_counter()
        outs = list(ex.map(lambda _: _probe(11), range(8)))
        dt = time.perf_counter() - t0
    issues = []
    if len(calls) != 1:
        issues.append("同じ引数の8並列で実行が {} 回（single-flight 未実装）".format(len(calls)))
    if dt > 1.5:
        issues.append("single-flight でも wall {:.2f}s（1回の実行 0.3s を大きく超える）".format(dt))
    if any(o != {"v": 11} for o in outs):
        issues.append("並行呼び出しの戻り値が一致しません")
    rows.append({"check": "single-flight（同一引数の並行呼び出しを1回に集約）",
                 "status": "OK" if not issues else "NG", "detail": " / ".join(issues),
                 "seconds": round(dt, 2), "executions": len(calls)})

    # --- 2) サーバーが同期ツールをワーカースレッドへ逃がしているか（I/O 待ちで決定的に検査）---
    # ここが本題: FastMCP は同期関数をイベントループ上でそのまま呼ぶため、逃がしていないと
    # 1つのツールの API 待ちが他のツール呼び出しを全部止める（実測 wall = 合計）。
    # CPU 律速のツール（Skyfield/Pillow の計算）は GIL で並列化しないので、I/O 待ちで測る。
    import asyncio
    from space_finder_mcp.server import _threaded
    issues = []

    @_threaded
    def _sleepy(tag: str) -> str:
        time.sleep(0.4)
        return tag

    async def _gather3():
        # ラッパー自身がワーカースレッドへ逃がすので、そのまま gather する
        return await asyncio.gather(*[_sleepy(t) for t in ("a", "b", "c")])

    t0 = time.perf_counter()
    got = asyncio.run(_gather3())
    dt = time.perf_counter() - t0
    dur = 0.4 * 3
    if got != ["a", "b", "c"]:
        issues.append("戻り値が不一致: {}".format(got))
    if dt > dur * 0.75:
        issues.append("I/O待ち3並列の wall {:.2f}s ≒ 逐次合計 {:.2f}s（スレッドへ逃がしていない）".format(dt, dur))
    # 登録済みツールが「スレッド実行の async ラッパー」になっていること（.sync_fn が目印）
    from space_finder_mcp.server import mcp as _mcp
    not_wrapped = [n for n, tl in _mcp._tool_manager._tools.items() if not hasattr(tl.fn, "sync_fn")]
    if not_wrapped:
        issues.append("スレッド実行ラッパーでないツール: {}".format(", ".join(sorted(not_wrapped)[:5])))
    rows.append({"check": "並行実行（同期ツールを anyio のワーカースレッドへ逃がしている）",
                 "status": "OK" if not issues else "NG",
                 "detail": " / ".join(issues) or "I/O待ち3並列 {:.2f}s < 逐次合計 {:.2f}s".format(dt, dur),
                 "seconds": round(dt, 2), "executions": 3})

    # --- 3) 実ツールを混ぜて並行に呼び、例外・structuredContent 欠落が無いこと ---
    batch = [("constellation_now", {"place": "東京"}),
             ("stac_collections", {}),
             ("iss_now", {}),
             ("satellite_status", {"query": "ひまわり"})]
    issues = []
    t0 = time.perf_counter()

    def _call(item):
        name, kw = item
        tl = mcp._tool_manager._tools.get(name)
        if tl is None:
            return name, "MISSING", None
        try:
            return name, "OK", sync_fn(tl)(**kw)
        except Exception as e:                      # 例外が外へ漏れた = 異常
            return name, "LEAKED_EXCEPTION", "{}: {}".format(type(e).__name__, e)

    with cf.ThreadPoolExecutor(max_workers=len(batch)) as ex:
        for name, st, r in ex.map(_call, batch):
            if st != "OK":
                issues.append("{}: {}".format(name, st))
            elif not isinstance(getattr(r, "structuredContent", None), dict):
                issues.append("{}: structuredContent 無し".format(name))
    rows.append({"check": "混在4ツールの並行呼び出し（例外漏れ・structuredContent欠落なし）",
                 "status": "OK" if not issues else "NG", "detail": " / ".join(issues),
                 "seconds": round(time.perf_counter() - t0, 2), "executions": len(batch)})
    return rows


def fuzz_args(only=None, timeout=60, live=False) -> list:
    """全引数へ不正値を入れて例外が漏れないか検査する。

    MCPクライアントは型を保証しないため、int()/float() を引数へ直に適用すると
    ValueError が、str 引数へ `.strip()` を直に適用すると AttributeError が
    ツール外へ漏れる。全ツール入口で input_utils / str() 正規化を通していることを
    機械的に確認する。

    v0.59.0 の強化点:
      - 数値注釈の引数には**範囲外の整数**（-999 / 99999 / 0）も入れる。
        旧実装は "abc" などの文字列だけを入れており、`calendar_events(year=-999)` が
        ValueError（year is out of range）を漏らすのを見逃していた（実測）。
      - 数値注釈でない引数にも不正値を入れる（旧実装は数値引数だけを対象にしていたため、
        `sat_tle(name=True)` の AttributeError を検出できなかった）。
      - 1 呼び出しが重いツールは文字列引数の総当たりから外す（実行時間の抑制）。
    """
    import inspect as _inspect
    import requests
    from space_finder_mcp.server import mcp

    orig_get, orig_post = requests.get, requests.post
    orig_sess_req = requests.Session.request
    if not live:
        def boom(*a, **k):
            raise requests.ConnectionError("check-tools: simulated network failure")
        requests.get, requests.post = boom, boom
        requests.Session.request = boom

    names = sorted(mcp._tool_manager._tools)
    if only:
        names = [n for n in names if n in only]
    # 数値引数は範囲外の整数まで、文字列引数は型違いまで試す
    NUM_BAD = ("abc", "5件", [], {}, -999, 99999, 0)
    TEXT_BAD = ("abc", 99999, True)
    # 実測が重いツール（1 呼び出し 5 秒以上）は文字列引数の総当たりから外す
    SLOW_TOOLS = {"space_calendar", "sky_map_with_satellites", "solar_eclipse_series",
                  "moon_phase_map", "observing_sheet", "astronomy_weather"}
    rows = []
    try:
        for name in names:
            # 登録済みツールは async ラッパーなので、元の同期関数を直接呼ぶ（sync_fn）
            fn = sync_fn(mcp._tool_manager._tools[name])
            base = _fill_kwargs(fn)
            for p in _inspect.signature(fn).parameters.values():
                ann = str(p.annotation)
                if any(k in ann for k in ("int", "float")):
                    bads = NUM_BAD
                elif name in SLOW_TOOLS:
                    continue
                else:
                    bads = TEXT_BAD
                for bad in bads:
                    kw = dict(base)
                    kw[p.name] = bad
                    out = {}

                    def call():
                        try:
                            out["r"] = fn(**kw)
                        except Exception as e:
                            out["exc"] = "{}: {}".format(type(e).__name__, e)

                    th = threading.Thread(target=call, daemon=True)
                    th.start()
                    th.join(timeout)
                    if th.is_alive():
                        rows.append({"tool": name, "arg": p.name, "value": repr(bad), "status": "TIMEOUT"})
                        continue
                    if "exc" in out:
                        rows.append({"tool": name, "arg": p.name, "value": repr(bad),
                                     "status": "LEAKED_EXCEPTION", "detail": str(out["exc"])[:160]})
                    else:
                        rows.append({"tool": name, "arg": p.name, "value": repr(bad), "status": "OK"})
    finally:
        requests.get, requests.post = orig_get, orig_post
        requests.Session.request = orig_sess_req
    return rows


def fonts_report() -> list:
    """日本語フォントの解決結果を検査する（Windows / macOS / Linux 共通の探索）。

    画像内の日本語が豆腐（□）にならないよう、解決したフォントが実際に日本語グリフを
    持つこと（cmap を直接確認）を確かめる（描画は Pillow のみになったので、確認するのは
    画像描画経路のフォントだけ）。日本語フォントが無い環境では SPACE_FINDER_FONT で指定する。
    """
    from space_finder_mcp import img_common as ic
    rows = []
    status = ic.font_status()
    for key, label in (("regular", "標準"), ("bold", "太字")):
        info = status.get(key) or {}
        ok = info.get("japanese_glyphs") is True
        rows.append({
            "check": "フォント({})".format(label),
            "status": "OK" if ok else "NG",
            "path": info.get("path"),
            "source": info.get("source"),
            "detail": "" if ok else (
                "日本語フォントを解決できません（画像の日本語が豆腐になります）。"
                "そのOSの日本語フォントを入れるか、環境変数 SPACE_FINDER_FONT で指定してください"),
        })
    return rows


def scan_dead_code() -> list:
    """未参照の定義・未使用 import を返す（__future__ は除外）。"""
    files = sorted(f for f in os.listdir(SRC + os.sep + "space_finder_mcp") if f.endswith(".py"))
    texts = {f: open(os.path.join(SRC, "space_finder_mcp", f), encoding="utf-8").read() for f in files}
    findings = []
    defs = []
    for f in files:
        for node in ast.parse(texts[f]).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.append((f, node.name, "def", node.lineno))
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        defs.append((f, t.id, "const", node.lineno))
    for f, name, kind, ln in defs:
        if name == "main":
            continue
        total = sum(len(re.findall(r"\b" + re.escape(name) + r"\b", t)) for t in texts.values()) - 1
        if total <= 0:
            findings.append({"file": f, "line": ln, "kind": "unreferenced_" + kind, "name": name})
    for f in files:
        src = texts[f]
        imported = []
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                imported += [(a.asname or a.name.split(".")[0], node.lineno) for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                imported += [(a.asname or a.name, node.lineno) for a in node.names if a.name != "*"]
        for name, ln in imported:
            if len(re.findall(r"\b" + re.escape(name) + r"\b", src)) <= 1:
                findings.append({"file": f, "line": ln, "kind": "unused_import", "name": name})
    return findings


def main() -> int:
    ap = argparse.ArgumentParser(description="space-finder-mcp 回帰検証")
    ap.add_argument("--offline", action="store_true", help="ネットワーク全断を注入して例外漏れを検査")
    ap.add_argument("--dead-code", action="store_true", help="未参照定義・未使用importの走査のみ")
    ap.add_argument("--fuzz", action="store_true", help="数値引数へ不正値を入れて例外漏れを検査（ネットワーク断で高速）")
    ap.add_argument("--fuzz-live", action="store_true", help="--fuzz を実APIに対して実行する")
    ap.add_argument("--figures", action="store_true",
                    help="描画系ツールの figure/1（図の注記・自己検証）を検査")
    ap.add_argument("--stdio", action="store_true",
                    help="実クライアント経路（stdio）で代表ツールが応答するか検査（固定の代表セット。--only は効かない）")
    ap.add_argument("--concurrency", action="store_true",
                    help="並列ツール呼び出し（single-flight・実際に並行・例外漏れなし）を検査（固定の代表セット）")
    ap.add_argument("--media-links", action="store_true",
                    help="メディア（画像/音声/動画）を返すツールの「アイコン付きリンク先行」を検査")
    ap.add_argument("--fonts", action="store_true",
                    help="日本語フォントの解決（Windows/macOS/Linux 共通）を検査。解決したフォントが日本語グリフを持つか（豆腐回避）")
    ap.add_argument("--only", help="カンマ区切りのツール名で絞り込み")
    ap.add_argument("--timeout", type=float, default=180.0, help="1ツールあたりの制限秒（既定180）")
    ap.add_argument("--json", action="store_true", help="JSONで出力")
    args = ap.parse_args()

    if args.dead_code:
        found = scan_dead_code()
        if args.json:
            print(json.dumps({"dead_code": found}, ensure_ascii=False, indent=2))
        else:
            print("=== デッドコード走査 ===")
            for x in found:
                print("  {file}:{line} {kind}: {name}".format(**x))
            print("  検出数:", len(found))
        return 1 if found else 0

    if args.fonts:
        rows = fonts_report()
        bad = [r for r in rows if r["status"] != "OK"]
        if args.json:
            print(json.dumps({"mode": "fonts", "rows": rows, "problems": bad},
                             ensure_ascii=False, indent=2))
        else:
            print("=== 日本語フォントの検査（Windows / macOS / Linux 共通）===")
            for r in rows:
                print("  {m} {c:24s} path={p} source={s}".format(
                    m="ok " if r["status"] == "OK" else "NG ",
                    c=r["check"], p=r["path"], s=r["source"]))
                if r["detail"]:
                    print("      ! " + r["detail"])
            print("  検査項目:", len(rows), "/ 問題:", len(bad))
        return 1 if bad else 0

    only = set(x.strip() for x in args.only.split(",")) if args.only else None

    if args.fuzz or args.fuzz_live:
        rows = fuzz_args(only=only, timeout=min(args.timeout, 60.0), live=args.fuzz_live)
        bad = [r for r in rows if r["status"] in ("TIMEOUT", "LEAKED_EXCEPTION")]
        if args.json:
            print(json.dumps({"mode": "fuzz", "rows": rows, "problems": bad}, ensure_ascii=False, indent=2))
        else:
            print("=== 不正引数の注入テスト（数値引数 × 7種 / 文字列引数 × 3種）===")
            for r in bad:
                # 行によっては detail が無い（TIMEOUT など）ので .get で埋める
                print("  EXC {tool} {arg}={value}  {detail}".format(
                    tool=r.get("tool"), arg=r.get("arg"), value=r.get("value"),
                    detail=r.get("detail", "")))
            print("  検査した組み合わせ:", len(rows), "／ 例外漏れ:", len(bad))
        return 1 if bad else 0

    if args.stdio:
        rows = stdio_report(timeout=max(30.0, min(args.timeout, 120.0)))
        bad = [r for r in rows if r["status"] != "OK"]
        if args.json:
            print(json.dumps({"mode": "stdio", "rows": rows, "problems": bad},
                             ensure_ascii=False, indent=2))
        else:
            print("=== stdio（実クライアント経路）の応答検査 ===")
            for r in rows:
                print("  {m} {t:26s} {s:6.2f}s  {d}".format(
                    m="ok " if r["status"] == "OK" else "NG ", t=r["tool"],
                    s=r.get("seconds") or 0.0, d=r.get("detail") or ""))
            print("  検査項目:", len(rows), "／ 無応答:", len(bad))
        return 1 if bad else 0

    if args.concurrency:
        rows = concurrency_report(timeout=args.timeout)
        bad = [r for r in rows if r["status"] != "OK"]
        if args.json:
            print(json.dumps({"mode": "concurrency", "rows": rows, "problems": bad},
                             ensure_ascii=False, indent=2))
        else:
            print("=== 並列処理の検査（LLM が複数ツールを同時に投げる前提）===")
            for r in rows:
                print("  {m} {c}  [{s:.2f}s]".format(
                    m="ok " if r["status"] == "OK" else "NG ", c=r["check"], s=r.get("seconds") or 0.0))
                if r.get("detail"):
                    print("      " + r["detail"])
            print("  検査項目:", len(rows), "／ 問題:", len(bad))
        return 1 if bad else 0

    if args.media_links:
        rows = run_all(only=only, timeout=args.timeout, offline=False)
        out = [r for r in rows
               if "image" in (r.get("blocks") or []) or (r.get("media_links") or 0) > 0]
        out = out + (media_extra_rows(timeout=args.timeout) if not only else [])
        dissues = delivery_issues()
        out.append({"tool": "delivery(_threaded)", "blocks": ["text"], "media_links": 3,
                    "status": "MEDIA_INVALID" if dissues else "OK", "media_issues": dissues})
        bad = [r for r in out if r["status"] in ("TIMEOUT", "LEAKED_EXCEPTION", "MEDIA_INVALID")
               or r.get("media_issues")]
        if args.json:
            print(json.dumps({"mode": "media-links", "rows": out, "problems": bad},
                             ensure_ascii=False, indent=2))
        else:
            print("=== メディアのリンク先行検査（画像・音声・動画）===")
            for r in out:
                print("  {m} {t:30s} images={n} blocks={b}".format(
                    m="ok " if not r.get("media_issues") else "NG ",
                    t=r["tool"], n=(r.get("blocks") or []).count("image"),
                    b="+".join(r.get("blocks") or [])))
                for i in r.get("media_issues") or []:
                    print("      ! " + i)
            print("  検査した画像系ツール:", len(out), "／ 問題:", len(bad))
            print("  検査内容: リンク先行（規約13）・リンク形式の統一・改行（空行区切り）"
                  "・structuredContent のURL/保存パス・配信時（_threaded）の整形")
        return 1 if bad else 0

    if args.figures:
        rows = run_all(only=only, timeout=args.timeout, offline=False)
        out = [r for r in rows if r["tool"] in DRAWN_FIGURE_TOOLS]
        extra_rows = figure_extra_rows(timeout=args.timeout) if not only else []
        # 図を返すはずのツールが error 結果（= 画像未生成）を返した場合も失敗として数える。
        # 旧実装は ERROR_RESULT を素通りさせていたため、主 10 ツールが全部画像を返さなくても
        # exit 0 になっていた（実測）。外部 API 障害でも落ちるが、黙って通すより再実行で
        # 気付けるほうが良い（ゲートは緩めない方針）。
        bad = [r for r in out + extra_rows
               if r["status"] in ("FIGURE_INVALID", "TIMEOUT", "LEAKED_EXCEPTION", "ERROR_RESULT")
               or r.get("figure_issues")]
        if args.json:
            print(json.dumps({"mode": "figures", "rows": out, "problems": bad},
                             ensure_ascii=False, indent=2))
        else:
            print("=== 図の注記（figure/1）検査 ===")
            for r in out:
                f = r.get("figure")
                if f:
                    print("  ok  {t:30s} kind={k} notes={n} verify_ok={v}".format(
                        t=r["tool"], k=f.get("kind"), n=f.get("notes"), v=f.get("verify_ok")))
                else:
                    print("  --  {t:30s} figure 未対応".format(t=r["tool"]))
                for i in r.get("figure_issues", []):
                    print("      ! " + i)
            for r in extra_rows:
                f = r.get("figure") or {}
                print("  ok  {t:36s} kind={k} notes={n} verify_ok={v} conic={c}".format(
                    t=r["tool"], k=f.get("kind"), n=f.get("notes"), v=f.get("verify_ok"),
                    c=(r.get("conic") or {}).get("kind")))
                for i in r.get("figure_issues", []):
                    print("      ! " + i)
            missing = [r for r in out if r["status"] == "ERROR_RESULT"]
            for r in missing:
                print("  NG  {t:30s} 図が未生成（error={e}）".format(
                    t=r["tool"], e=str((r.get("detail") or "")[:60])))
            print("  描画系:", len(out), "／ figure 未対応:",
                  sum(1 for r in out if not r.get("figure")),
                  "／ error 結果:", len(missing),
                  "／ 追加経路:", len(extra_rows))
        return 1 if bad else 0

    rows = run_all(only=only, timeout=args.timeout, offline=args.offline)

    bad = [r for r in rows if r["status"] in ("TIMEOUT", "LEAKED_EXCEPTION", "FIGURE_INVALID",
                                              "MEDIA_INVALID", "CONTENT_NOISE")
           or (not r.get("has_structured_content") and r["status"] != "TIMEOUT")]
    if args.json:
        print(json.dumps({"mode": "offline" if args.offline else "live", "rows": rows,
                          "problems": bad}, ensure_ascii=False, indent=2))
    else:
        mode = "オフライン（ネットワーク全断）" if args.offline else "通常"
        print("=== 全ツール検証（{}）===".format(mode))
        counter = collections.Counter(r["status"] for r in rows)
        for r in rows:
            mark = {"OK": "ok ", "ERROR_RESULT": "err", "TIMEOUT": "T/O",
                    "LEAKED_EXCEPTION": "EXC", "FIGURE_INVALID": "FIG",
                    "MEDIA_INVALID": "MED", "CONTENT_NOISE": "NOZ"}[r["status"]]
            extra = "  " + str(r.get("detail"))[:60] if r.get("detail") else ""
            blocks = r.get("blocks", "")
            print("  {mark} {tool:30s} {sec:6.2f}s {blocks}{extra}".format(
                mark=mark, tool=r["tool"], sec=r.get("seconds", 0.0),
                blocks=blocks, extra=extra))
        for r in rows:
            for i in r.get("media_issues") or []:
                print("      ! {}: {}".format(r["tool"], i))
        for r in rows:
            for i in r.get("noise_issues") or []:
                print("      ! {}: {}".format(r["tool"], i))
        print("  内訳:", dict(counter))
        if bad:
            print("  ★ 要修正:", [(r["tool"], r["status"]) for r in bad])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

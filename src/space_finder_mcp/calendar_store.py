"""宇宙・天文カレンダーの蓄積ストア（正規化レコード＋来歴／ユーザー予定の読み書き）。

設計の位置づけ:
- 保存先は ``%LOCALAPPDATA%\space-finder-mcp\calendar_store.json``。``cache.CACHE_ROOT`` は
  ``%LOCALAPPDATA%\Temp\space_finder_mcp`` で Windows のディスククリーンアップ対象なので流用しない
  （ユーザーの予定が消えてはいけない）。``img_common.save_output()`` も keep 超過分を削除するため不可。
- 書き込みは tmp ファイル＋``os.replace``（部分書き込みを見せない）＋ ``threading.RLock``。
  LLM は1ターンで複数のツールを並行に呼ぶので、このファイルは同一プロセスの複数スレッドから触られる。
- レコードはキーでマージする（後勝ち・``first_seen`` は保持）。API 由来は prune の対象、
  ``user:`` の予定は永久に残し、削除は tombstone で行う。
- **エラーは蓄積しない**。取れなかったソースは ``sources[dst]["failed"]`` に残して ``complete=false`` にし、
  その状態では「窓を覆った」と見なさない（穴を凍結しない）。
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import os
import re
import threading
import time
import uuid
from typing import Iterable, Optional

from .cache import local_appdata

STORE_DIR = os.path.join(local_appdata(), "space-finder-mcp")
STORE_PATH = os.path.join(STORE_DIR, "calendar_store.json")
STORE_VERSION = 1

# ソース別 TTL（秒）。打ち上げは窓が動く（TBD→Go・日付変更）ので現在月は短く、未来月は長め。
TTL_LAUNCH_CURRENT = 30 * 60
TTL_LAUNCH_FUTURE = 6 * 3600
TTL_PUBLIC = 24 * 3600
TTL_NASA_LIST = 24 * 3600
TTL_NEVER = None          # 計算値は決定的なので期限なし（キーに年月が入る）
# 天体異常系（火球・地球接近）の蓄積レコード。呼び出し時に入るが、接近は観測が進むと
# 予報が更新されるので、1日で「要再確認」として扱う（カレンダー側は取得しない）。
TTL_ANOMALY = 24 * 3600
# 過去日の API 由来レコードを保持する日数（これを過ぎたら prune で消える）。
# 有効なユーザー予定はこの対象外（永久に残す）。
KEEP_PAST_DAYS = 45

# カテゴリ（表示名と色）。図の描画と figure.notes の双方がこの1つの表を出典にする。
KINDS = {
    "user":    ("ユーザー予定", (255, 138, 196)),
    "launch":  ("打ち上げ", (110, 168, 254)),
    "sky":     ("天文現象", (245, 200, 107)),
    # 天体異常系（ssd.py のツール呼び出しで蓄積。カレンダー自身は取得しない）
    "neo":     ("小惑星接近", (255, 138, 74)),
    "fireball": ("火球観測", (236, 92, 92)),
    "public":  ("公開・イベント", (126, 224, 168)),
    "holiday": ("暦・祝日", (154, 164, 178)),
}
KIND_ORDER = ("user", "launch", "sky", "neo", "fireball", "public", "holiday")

_LOCK = threading.RLock()
_LOCK_LOCAL = threading.local()
_REPEATS = ("none", "daily", "weekly", "monthly", "yearly")
# 年末に置かれる「日付未定」のプレースホルダ（LL2 と NASA の双方で実測）。
_YEAR_END = re.compile(r"-12-(30|31)$|-01-01$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@contextmanager
def _store_lock(timeout: float = 10.0):
    """スレッド内 RLock と OS ファイルロック（Windows: msvcrt / POSIX: fcntl）で
    同一プロセス内・複数プロセス間の読取〜変更〜置換を直列化する。
    """
    with _LOCK:
        path = os.path.abspath(STORE_PATH)
        depths = getattr(_LOCK_LOCAL, "depths", None)
        if depths is None:
            depths = {}
            _LOCK_LOCAL.depths = depths
        depth = depths.get(path, 0)
        if depth > 0:
            depths[path] = depth + 1
            try:
                yield
            finally:
                depths[path] -= 1
                if depths[path] <= 0:
                    depths.pop(path, None)
            return

        lock_path = path + ".lock"
        parent = os.path.dirname(lock_path) or STORE_DIR
        os.makedirs(parent, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                deadline = time.monotonic() + float(timeout)
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("カレンダーストアのロック取得がタイムアウトしました")
                        time.sleep(0.01)
            else:
                import fcntl
                deadline = time.monotonic() + float(timeout)
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("カレンダーストアのロック取得がタイムアウトしました")
                        time.sleep(0.01)
            depths[path] = 1
            yield
        finally:
            if path in depths:
                depths[path] -= 1
                if depths[path] <= 0:
                    depths.pop(path, None)
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _now() -> float:
    return time.time()


def _blank() -> dict:
    return {"version": STORE_VERSION, "sources": {}, "events": {}, "kv": {}}


def _load_strict() -> tuple:
    """書き込み用の厳密読込。未作成のみ新規空ストアを許可し、読取失敗・破損・未対応版は拒否する。"""
    try:
        with open(STORE_PATH, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return _blank(), None
    except OSError as e:
        return None, "カレンダーストアを読み取れませんでした（既存データ保護のため保存を中止しました）: {}".format(e)
    except (ValueError, RecursionError) as e:
        return None, "カレンダーストアが破損しています（JSON 構文エラー・既存データ保護のため保存を中止しました）: {}".format(e)
    if not isinstance(data, dict):
        return None, "カレンダーストアの形式が不正です（既存データ保護のため保存を中止しました）"
    ver = data.get("version")
    if ver != STORE_VERSION:
        return None, "未対応のカレンダーストア形式（version={!r}・既存データ保護のため保存を中止しました）".format(ver)
    data.setdefault("sources", {})
    data.setdefault("events", {})
    data.setdefault("kv", {})
    return data, None


def load() -> dict:
    """ストアを読む（無い・壊れている場合は空で開始。例外を外へ出さない）。"""
    data, err = _load_strict()
    return _blank() if err or data is None else data


def save(data: dict) -> bool:
    """ストアを原子的に書く（tmp に書いて os.replace）。成功したら True。"""
    tmp = "{}.{}.{}.tmp".format(STORE_PATH, os.getpid(), threading.get_ident())
    try:
        os.makedirs(os.path.dirname(STORE_PATH) or STORE_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, STORE_PATH)      # 途中書きを見せない
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def is_year_end_placeholder(start_iso: Optional[str]) -> bool:
    """日付が年末（12/30〜01/01）なら「日付未定」のプレースホルダと見なす。

    LL2 は net_precision が Year/Quarter の行を 2026-12-31 に置き、NASA のイベントも
    年末に吹き溜まる（実測）。両源に共通の判定を入れて、日付セルに架空の予定を描かない。
    """
    return bool(start_iso and _YEAR_END.search(str(start_iso)[:10]))


def _upsert_checked(records: Iterable[dict], source: str, *, window: Optional[str] = None,
                    complete: bool = True, failed: Iterable[str] = (), ttl: Optional[float] = None,
                    clear_computed_range: Optional[tuple] = None) -> tuple:
    """排他ロック＋厳密読込＋原子的保存を行い、(保存件数, エラー文またはNone) を返す。"""
    rows = [r for r in records if isinstance(r, dict) and r.get("key") and r.get("title")]
    try:
        with _store_lock():
            data, err = _load_strict()
            if err or data is None:
                return 0, err or "カレンダーストアを読み取れませんでした"
            if clear_computed_range is not None:
                wt0_iso, wt1_iso, ym = clear_computed_range
                new_keys = {str(r["key"]) for r in rows}
                for key, old_rec in list(data["events"].items()):
                    if not str(key).startswith("computed:") or key in new_keys:
                        continue
                    if not isinstance(old_rec, dict):
                        data["events"].pop(key, None)
                        continue
                    su = str(old_rec.get("start_utc") or "")
                    sl = str(old_rec.get("start_local") or "")
                    if (su and wt0_iso <= su <= wt1_iso) or (sl and ym and sl.startswith(ym)):
                        data["events"].pop(key, None)
            now = _now()
            for r in rows:
                key = str(r["key"])
                old = data["events"].get(key)
                rec = dict(r)
                rec.setdefault("kind", "sky")
                rec["last_seen"] = now
                if old:
                    rec["first_seen"] = old.get("first_seen", now)
                    rec["revision"] = int(old.get("revision", 1)) + 1
                    # 削除済み（tombstone）は API 側の再取得で復活させない
                    if old.get("deleted"):
                        rec["deleted"] = True
                else:
                    rec["first_seen"] = now
                    rec["revision"] = 1
                data["events"][key] = rec
            data["sources"][source] = {
                "fetched_at": now, "window": window, "complete": bool(complete),
                "failed": sorted({str(f) for f in failed}), "count": len(rows), "ttl": ttl,
            }
            if not save(data):
                return 0, "カレンダーストアへの保存に失敗しました（ファイルに書き込めませんでした）"
            return len(rows), None
    except OSError as e:
        return 0, "カレンダーストアのロックまたは書き込みに失敗しました: {}".format(e)


def upsert(records: Iterable[dict], source: str, *, window: Optional[str] = None,
           complete: bool = True, failed: Iterable[str] = (), ttl: Optional[float] = None) -> int:
    """正規化レコードを取り込み、ソースの来歴（取得時刻・窓・失敗）を記録する。

    - 同一キーは後勝ちで更新し、``first_seen`` と ``revision`` の履歴は保持する。
    - ``complete=False`` でもレコードは入れるが、``sources[source]["complete"]`` を False にして
      「窓を覆った」とは見なさない（呼び出し側が再取得を判断できるようにする）。
    - **エラーそのものは蓄積しない**（呼び出し側がエラー結果を records に入れない）。
    - 既存ファイルの読取失敗・破損・保存失敗時は元ファイルを上書きせず 0 を返す。
    """
    n, err = _upsert_checked(records, source, window=window, complete=complete, failed=failed, ttl=ttl)
    return 0 if err else n


def remove_prefix_for_months(prefix: str, months: Iterable[str]) -> int:
    """指定プレフィックス（例 'rll:'）かつ対象年月（'YYYY-MM'）の仮レコードを削除する。

    LL2 の正式取得（complete=True）が復旧した際、代替ソース由来の仮レコードと
    重複表示されるのを防ぐために使う。
    """
    want = {str(m) for m in months if m}
    if not want:
        return 0
    removed = 0
    try:
        with _store_lock():
            data, err = _load_strict()
            if err or data is None:
                return 0
            for key, rec in list(data["events"].items()):
                if not str(key).startswith(prefix):
                    continue
                ym = str((rec or {}).get("start_utc") or (rec or {}).get("start_local") or "")[:7]
                if ym in want:
                    data["events"].pop(key, None)
                    removed += 1
            if removed and not save(data):
                return 0
    except OSError:
        return 0
    return removed


def source_meta(source: str) -> dict:
    """ソースの来歴（取得時刻・窓・失敗・TTL）を返す。無ければ空 dict。"""
    return copy.deepcopy(load().get("sources", {}).get(source, {}) or {})


def source_is_fresh(source: str, ttl: Optional[float], window: Optional[str] = None) -> bool:
    """ソースが「TTL 内」かつ「同じ窓」かつ「完全に取得できている」か。"""
    meta = source_meta(source)
    if not meta or meta.get("complete") is False:
        return False
    if window is not None and meta.get("window") != window:
        return False
    if ttl is None:
        return bool(meta)
    return (_now() - float(meta.get("fetched_at") or 0)) < float(ttl)


def records(*, kinds: Optional[Iterable[str]] = None, sources: Optional[Iterable[str]] = None,
            include_deleted: bool = False) -> list:
    """蓄積レコードを返す（コピーを返す＝呼び出し側がストアの中身を書き換えない）。"""
    want_k = set(kinds) if kinds else None
    want_s = set(sources) if sources else None
    out = []
    for rec in load().get("events", {}).values():
        if not isinstance(rec, dict):
            continue
        if rec.get("deleted") and not include_deleted:
            continue
        if want_k is not None and rec.get("kind") not in want_k:
            continue
        if want_s is not None and rec.get("source") not in want_s:
            continue
        out.append(copy.deepcopy(rec))
    return out


def prune(keep_past_days: int = KEEP_PAST_DAYS, tombstone_days: int = 180) -> int:
    """古い API 由来レコードと古い tombstone を消す（``user:`` の予定は消さない）。

    整理で消された月（または月の途中で保持期限をまたぐ月）のソース鮮度メタデータも
    同時に失効させ、消えた月が「取得済み」と誤判定されないようにする。
    """
    now = _now()
    removed = 0
    sources_changed = False
    try:
        with _store_lock():
            data, err = _load_strict()
            if err or data is None:
                return 0
            keep_past = now - keep_past_days * 86400
            pruned_yms = set()
            import calendar as _cal
            for key, rec in list(data["events"].items()):
                if not isinstance(rec, dict):
                    data["events"].pop(key, None)
                    removed += 1
                    continue
                kind = rec.get("kind")
                if kind == "user" and not rec.get("deleted"):
                    continue                      # ユーザーの予定は永久に残す
                stamp = rec.get("start_local") or rec.get("start_utc") or ""
                if rec.get("deleted"):
                    if now - float(rec.get("deleted_at") or now) > tombstone_days * 86400:
                        data["events"].pop(key, None)
                        removed += 1
                    continue
                try:
                    when = _cal.timegm(time.strptime(str(stamp)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S"))
                except (ValueError, OverflowError):
                    try:
                        when = _cal.timegm(time.strptime(str(stamp)[:10], "%Y-%m-%d"))
                    except (ValueError, OverflowError):
                        continue
                if when < keep_past:
                    data["events"].pop(key, None)
                    removed += 1
                    ym = str(stamp)[:7]
                    if len(ym) == 7 and ym[4] == "-":
                        pruned_yms.add((str(key).split(":", 1)[0], ym))
            for prefix, ym in pruned_yms:
                if prefix == "computed":
                    if data["sources"].pop("computed:" + ym, None) is not None:
                        sources_changed = True
            for src_key in list(data["sources"].keys()):
                if not src_key.startswith("computed:"):
                    continue
                ym = src_key.split(":", 1)[1]
                try:
                    month_start = _cal.timegm(time.strptime(ym + "-01", "%Y-%m-%d"))
                except (ValueError, OverflowError):
                    continue
                if month_start < keep_past:
                    data["sources"].pop(src_key, None)
                    sources_changed = True
            if (removed or sources_changed) and not save(data):
                return 0
    except OSError:
        return 0
    return removed


def parse_iso_date(value):
    """厳密な YYYY-MM-DD（10桁・実在日）だけを date に変換する。不正は None。"""
    import datetime as dt
    s = str(value or "").strip()
    if not _ISO_DATE_RE.match(s):
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


# ---- 日付・時刻の解析（ツール入口の防御的変換。テスト可能な純関数としてここに置く）----
_DATE_PATTERNS = (
    re.compile(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$"),
    re.compile(r"^(\d{1,2})[-/月](\d{1,2})日?$"),
)


def parse_local_date(value, *, today=None):
    """'2026-10-24' / '2026/10/24' / '2026年10月24日' / '10/24' / '10月24日' を date にする。

    年の無い入力は**今年**と解釈するが、その結果が今日より 180 日以上過去になる場合は
    推測せず None を返す（呼び出し側が「年を指定してください」と候補を提示する）。
    解釈できない場合も None。
    """
    import datetime as dt
    s = str(value or "").strip()
    if not s:
        return None
    m = _DATE_PATTERNS[0].match(s)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _DATE_PATTERNS[1].match(s)
    if m:
        base = today or dt.date.today()
        try:
            cand = dt.date(base.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        if (base - cand).days > 180:
            return None
        return cand
    return None


def parse_local_time(value):
    """'10:30' / '10時30分' / '10時' を (時, 分) にする。解釈できなければ None。"""
    s = str(value or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{1,2})\s*[:：時]\s*(\d{1,2})?\s*分?$", s)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2) or 0)
    return (hh, mm) if 0 <= hh <= 23 and 0 <= mm <= 59 else None


def _fmt_local(date_obj, time_obj) -> str:
    return date_obj.isoformat() + "T" + time_obj.strftime("%H:%M")


def user_add(title: str, start_date, *, time_value=None, end_date=None, repeat: str = "none",
             note: str = "") -> tuple:
    """ユーザー予定を追加する。戻り: (record, error)。予定は**フローティングなローカル日時**で持つ。

    UTC に正規化すると、``place`` を変えて見たときに自分の予定が別の日に移る（設計判断）。
    削除は tombstone で行う（他のプロセスが持つ古いコピーで復活しないように）。
    """
    import datetime as dt
    rep = str(repeat or "none").strip().lower() or "none"
    if rep not in _REPEATS:
        return None, "repeat は {} のいずれかにしてください: {!r}".format("/".join(_REPEATS), repeat)
    if start_date is None:
        return None, "日付を解釈できませんでした（例: 2026-10-24 / 10/24 / 2026年10月24日）"
    hhmm = parse_local_time(time_value)
    if time_value and hhmm is None:
        return None, "時刻を解釈できませんでした（例: 10:30 / 10時30分）"
    if end_date is not None and end_date < start_date:
        return None, "終了日が開始日より前です: {} < {}".format(end_date, start_date)
    start_local = _fmt_local(start_date, dt.time(*hhmm) if hhmm else dt.time(0, 0))
    end_local = end_date.isoformat() if end_date else None
    key = "user:" + uuid.uuid4().hex[:12]
    rec = {"key": key, "kind": "user", "title": str(title).strip()[:120],
           "detail": str(note or "")[:400], "start_local": start_local, "end_local": end_local,
           "all_day": hhmm is None, "repeat": rep, "source": "ユーザー予定",
           "certainty": "user", "url": "", "venue": ""}
    _n, err = _upsert_checked([rec], "user", complete=True)
    if err:
        return None, err
    return copy.deepcopy(rec), None


def user_remove(*, key=None, title=None, date=None) -> tuple:
    """ユーザー予定を削除する（tombstone）。戻り: (removed_record, candidates, error)。

    - 既に無い/既に削除済みなら ``(None, [], None)``＝エラーにしない（冪等）。
    - 題名＋日付で複数該当したら **削除せず候補を返す**（推測して消さない）。
    - ``date`` が指定された場合は厳密な YYYY-MM-DD の実在日のみ受理し、完全一致で照合する。
    """
    want_date = None
    if date is not None and str(date).strip() != "":
        parsed_d = parse_iso_date(date)
        if parsed_d is None:
            return None, [], "date は実在する日付を YYYY-MM-DD 形式で指定してください（受け取った値: {!r}）".format(
                str(date)[:40])
        want_date = parsed_d.isoformat()
    try:
        with _store_lock():
            data, err = _load_strict()
            if err or data is None:
                return None, [], err or "カレンダーストアを読み取れませんでした"
            cands = []
            for k, rec in data["events"].items():
                if not isinstance(rec, dict) or rec.get("deleted") or rec.get("kind") != "user":
                    continue
                if key and k != str(key):
                    continue
                if title and str(rec.get("title", "")).strip() != str(title).strip():
                    continue
                if want_date and str(rec.get("start_local", ""))[:10] != want_date:
                    continue
                cands.append(k)
            if not cands:
                return None, [], None
            if len(cands) > 1 and not key:
                return None, [copy.deepcopy(data["events"][c]) for c in cands], None
            target = str(key) if key else cands[0]
            rec = data["events"].get(target)
            if not rec:
                return None, [], None
            rec["deleted"] = True
            rec["deleted_at"] = _now()
            rec["last_seen"] = _now()
            if not save(data):
                return None, [], "カレンダーストアへの保存に失敗しました（削除を反映できませんでした）"
            return copy.deepcopy(rec), [], None
    except OSError as e:
        return None, [], "カレンダーストアのロックまたは書き込みに失敗しました: {}".format(e)


def expand_user_occurrences(rec: dict, year: int, month: int) -> list:
    """ユーザー予定を指定月の occurrence に展開する（repeat・月またぎ継続対応・上限つき）。"""
    import calendar as _cal
    import datetime as dt
    out = []
    raw = str(rec.get("start_local") or "")
    try:
        base = dt.datetime.strptime(raw[:16], "%Y-%m-%dT%H:%M")
    except ValueError:
        return out
    rep = str(rec.get("repeat") or "none")
    days = _cal.monthrange(year, month)[1]
    first, last = dt.date(year, month, 1), dt.date(year, month, days)
    span_days = 1
    if rec.get("end_local"):
        try:
            span_days = max(1, (dt.date.fromisoformat(str(rec["end_local"])[:10])
                                - dt.date(base.year, base.month, base.day)).days + 1)
        except ValueError:
            span_days = 1

    base_date = dt.date(base.year, base.month, base.day)
    search_start = max(base_date, first - dt.timedelta(days=span_days - 1))
    seen = set()

    def emit(day_start: dt.date):
        # 開始日より前の回は出さない（issue #3）。対象月に重なる複数日予定は月初から継続表示する（issue #11）。
        if day_start < base_date or day_start > last:
            return
        day_end = day_start + dt.timedelta(days=span_days - 1)
        if day_end < first:
            return
        vis_start = max(day_start, first)
        s = dt.datetime.combine(vis_start, base.time())
        e = dt.datetime.combine(day_end, base.time()) if span_days > 1 else None
        pair = (s, e)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)

    if rep == "none":
        emit(base_date)
    elif rep == "daily":
        d = search_start
        while d <= last:
            emit(d)
            d += dt.timedelta(days=1)
    elif rep == "weekly":
        offset = (base_date.weekday() - search_start.weekday()) % 7
        d = search_start + dt.timedelta(days=offset)
        while d <= last:
            emit(d)
            d += dt.timedelta(days=7)
    elif rep == "monthly":
        y, m = search_start.year, search_start.month
        while (y, m) <= (last.year, last.month):
            if base_date.day <= _cal.monthrange(y, m)[1]:
                emit(dt.date(y, m, base_date.day))
            if m == 12:
                y, m = y + 1, 1
            else:
                m += 1
    elif rep == "yearly":
        for y in range(search_start.year, last.year + 1):
            if base_date.day <= _cal.monthrange(y, base_date.month)[1]:
                emit(dt.date(y, base_date.month, base_date.day))
    out.sort(key=lambda pair: (pair[0], pair[1] or pair[0]))
    return out[:62]


def stats() -> dict:
    """ストアの要約（件数・ソース別の取得状況）。"""
    data = load()
    counts = {}
    for rec in data.get("events", {}).values():
        if isinstance(rec, dict) and not rec.get("deleted"):
            counts[rec.get("kind")] = counts.get(rec.get("kind"), 0) + 1
    return {"path": STORE_PATH, "events": counts, "total": sum(counts.values()),
            "sources": copy.deepcopy(data.get("sources", {})), "size_bytes": (
                os.path.getsize(STORE_PATH) if os.path.exists(STORE_PATH) else 0)}


def kv_put(key: str, value) -> bool:
    """小さな付随データ（NASA の打ち上げリスト等）を TTL 付きで保存する。"""
    try:
        with _store_lock():
            data, err = _load_strict()
            if err or data is None:
                return False
            data.setdefault("kv", {})[str(key)] = {"at": _now(), "value": value}
            return save(data)
    except OSError:
        return False


def kv_get(key: str, ttl: Optional[float] = None, *, allow_stale: bool = False):
    """付随データを読む（TTL 切れなら None。allow_stale なら期限切れでも返す）。"""
    item = (load().get("kv", {}) or {}).get(str(key)) or {}
    if not isinstance(item, dict) or "value" not in item:
        return None
    if ttl is not None and (_now() - float(item.get("at") or 0)) >= float(ttl) and not allow_stale:
        return None
    return copy.deepcopy(item["value"])

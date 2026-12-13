"""Collect local Codex usage and quota windows for Dialga."""
import fcntl
import contextlib
import os
import glob
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import tempfile as _tempfile
import time as _time
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta, date, timezone
from functools import lru_cache
from pathlib import Path


HOME = os.path.expanduser("~")


def _state_path(*parts):
    return os.path.join(HOME, "Library", "Application Support", "Dialga", *parts)


def _is_abs_project_path(path):
    return isinstance(path, str) and os.path.isabs(path)


CODEX_DIR = os.path.join(HOME, ".codex", "sessions")
CODEX_ARCHIVED_DIR = os.path.join(HOME, ".codex", "archived_sessions")
CODEX_AUTH = os.path.join(HOME, ".codex", "auth.json")
CODEX_CONFIG = os.path.join(HOME, ".codex", "config.toml")
CODEX_QUOTA_CACHE = _state_path("codex_quota_cache.json")


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _model_identity_id(model: str):
    """Resolve only exact catalog identities; never guess an unknown model family."""
    s = (model or "").strip()
    if not s or s.lower() == "<synthetic>":
        return None
    if s.lower() == "gpt-5.6":
        return "openai/gpt-5.6-sol"
    if s.lower() in {"gpt-5.5", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
                     "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-6.1-sol", "gpt-6.1-terra",
                     "gpt-6.2-sol", "gpt-6.2-astra"}:
        return "openai/" + s.lower()
    return s


TOKEN_FIELDS = ("in", "out", "cr", "cw", "reason")


def parse_ts(s: str):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


_SCAN_CACHE_FILE = _state_path("cache", "scan_cache.json")
_SCAN_CACHE_VERSION = 21
_CODEX_EVENT_CACHE_SUFFIX = ".codex-events"
_CODEX_PARSER_VERSION = 19
_CODEX_ACCOUNTING_VERSION = 7
_CODEX_RESERVE_MODEL = "gpt-reserve"
_CODEX_RESERVE_LIMIT_NAMES = frozenset({"gpt-reserve"})
_CODEX_RESERVE_LIMIT_IDS = frozenset({"base_model_inference"})


def _codex_is_reserve_model(model):
    if not isinstance(model, str):
        return False
    m = model.strip().lower()
    if m == _CODEX_RESERVE_MODEL:
        return True
    return m.rsplit("/", 1)[-1] == _CODEX_RESERVE_MODEL


def _codex_is_reserve_limits(rl):
    if not isinstance(rl, dict):
        return False
    name = rl.get("limit_name")
    if isinstance(name, str) and name.strip().lower() in _CODEX_RESERVE_LIMIT_NAMES:
        return True
    limit_id = rl.get("limit_id")
    return isinstance(limit_id, str) and limit_id.strip() in _CODEX_RESERVE_LIMIT_IDS


_CODEX_SCAN_CHECKPOINT_INTERVAL = 5.0


def _remove_codex_event_cache_dir():
    import shutil
    shutil.rmtree(f"{_SCAN_CACHE_FILE}{_CODEX_EVENT_CACHE_SUFFIX}", ignore_errors=True)


_SCAN_CACHE_TRANSIENT_KEYS = frozenset({"_dirty", "_keys"})
_SCAN_SHARD_MANIFEST = "manifest.json"
_SCAN_SHARD_GRACE = 120
_SCAN_SHARD_BUCKET_BYTES = 512 * 1024
_SCAN_SHARD_BUCKET_MIN_ENTRIES = 16
_SCAN_SHARD_BUCKETS = 256


def _scan_shard_dir():
    return os.path.splitext(_SCAN_CACHE_FILE)[0] + ".d"


def _scan_shard_name(key, payload):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key) or "_"
    return f"{safe}.{hashlib.sha1(payload).hexdigest()[:16]}.json"


def _scan_shard_payloads(key, value):
    """[(文件名, 内容)]：小的整片一个文件，大的按条目拆桶。"""
    def encode(data):
        return json.dumps(data, separators=(",", ":")).encode("utf-8")
    if isinstance(value, dict) and len(value) > _SCAN_SHARD_BUCKET_MIN_ENTRIES:
        import zlib
        buckets = {}
        for position, (item_key, item) in enumerate(value.items()):
            index = zlib.crc32(str(item_key).encode("utf-8")) % _SCAN_SHARD_BUCKETS
            buckets.setdefault(index, []).append([position, item_key, item])
        parts = [(index, encode({"items": bucket})) for index, bucket in sorted(buckets.items())]
        if sum(len(payload) for _, payload in parts) > _SCAN_SHARD_BUCKET_BYTES:
            return [(_scan_shard_name(f"{key}.b{index:03d}", payload), payload)
                    for index, payload in parts]
    payload = encode(value)
    return [(_scan_shard_name(key, payload), payload)]


def _read_scan_cache_file():
    directory = _scan_shard_dir()
    manifest_path = os.path.join(directory, _SCAN_SHARD_MANIFEST)
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    cache = dict(manifest.get("meta") or {})
    damaged = False
    for key, names in (manifest.get("shards") or {}).items():
        try:
            if isinstance(names, list):
                items = []
                for name in names:
                    with open(os.path.join(directory, name), "r", encoding="utf-8") as f:
                        items.extend(json.load(f)["items"])
                items.sort(key=lambda item: item[0])
                value = {item_key: item for _, item_key, item in items}
            else:
                with open(os.path.join(directory, names), "r", encoding="utf-8") as f:
                    value = json.load(f)
            cache[key] = value
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            damaged = True  # 只丢这一个键（哪怕只坏了一个桶），下一轮重扫补上
    return cache, damaged


def _write_sharded_scan_cache(cache):
    directory = _scan_shard_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    def write(path, payload):
        fd, tmp = _tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    shards, meta = {}, {}
    for key, value in cache.items():
        if key in _SCAN_CACHE_TRANSIENT_KEYS:
            continue
        if not isinstance(value, (dict, list)):
            meta[key] = value
            continue
        names = []
        for name, payload in _scan_shard_payloads(key, value):
            path = os.path.join(directory, name)
            if not os.path.exists(path):
                write(path, payload)
            names.append(name)
        shards[key] = names if len(names) > 1 else names[0]
    write(os.path.join(directory, _SCAN_SHARD_MANIFEST),
          json.dumps({"format": 1, "shards": shards, "meta": meta},
                     separators=(",", ":")).encode("utf-8"))

    keep = {_SCAN_SHARD_MANIFEST}
    for names in shards.values():
        keep.update(names if isinstance(names, list) else [names])
    horizon = _time.time() - _SCAN_SHARD_GRACE
    for entry in os.scandir(directory):
        try:
            if entry.name not in keep and entry.stat().st_mtime < horizon:
                os.unlink(entry.path)
        except OSError:
            pass


def _load_scan_cache():

    try:
        c, rewrite = _read_scan_cache_file()
        if c.get("v") != _SCAN_CACHE_VERSION:
            raise ValueError("Unexpected scan format")
        c["_dirty"] = rewrite
        c["_keys"] = {k for k in c if not k.startswith("_")}
        return c
    except Exception:
        _remove_codex_event_cache_dir()
        return {"v": _SCAN_CACHE_VERSION, "_dirty": True}


def _save_scan_cache(cache):
    prev_keys = cache.pop("_keys", set())
    current_keys = {k for k in cache if not k.startswith("_")}
    dirty = cache.pop("_dirty", False) or current_keys != prev_keys
    if not dirty:
        return
    cache["v"] = _SCAN_CACHE_VERSION
    _write_sharded_scan_cache(cache)


_LEDGER_FILE = _state_path("ledger.json")
_LEDGER_VERSION = 1
_LEDGER_CACHE = {"data": None, "dirty": False}


def _ledger_mark_dirty():
    _LEDGER_CACHE["dirty"] = True


def _load_ledger():
    if _LEDGER_CACHE["data"] is not None:
        return _LEDGER_CACHE["data"]
    _LEDGER_CACHE["data"] = _load_ledger_from_disk()
    return _LEDGER_CACHE["data"]


def _load_ledger_from_disk():
    try:
        with open(_LEDGER_FILE, encoding="utf-8") as f:
            ledger = json.load(f)
    except FileNotFoundError:
        return {"v": _LEDGER_VERSION, "tools": {}}
    if ledger.get("v") != _LEDGER_VERSION or not isinstance(ledger.get("tools"), dict):
        raise ValueError("Invalid ledger")
    return ledger


def ledger_flush():
    if _LEDGER_CACHE["dirty"]:
        ledger = _LEDGER_CACHE["data"]
        _prune_ledger_sources(ledger)
        _atomic_write_json(_LEDGER_FILE, ledger)
        _LEDGER_CACHE["dirty"] = False


_LEDGER_SOURCES_RETAIN_DAYS = 45


def _prune_ledger_sources(ledger, today=None):
    """把过了保留期的天的 _sources 收拢掉，合计值不动。返回是否有改动。"""
    today = today or date.today()
    cutoff = (today - timedelta(days=_LEDGER_SOURCES_RETAIN_DAYS)).isoformat()
    pruned = False
    for days in (ledger.get("tools") or {}).values():
        if not isinstance(days, dict):
            continue
        for day_key, day in days.items():
            if day_key >= cutoff or not isinstance(day, dict):
                continue
            if day.pop("_sources", None) is not None:
                pruned = True
    return pruned


def _ledger_day_total(day):
    """字段无关的当日体量:累加所有数值字段(cost/cost_cny 除外),适配任意工具的 day 结构。"""
    return sum(float(v) for k, v in day.items()
               if isinstance(v, (int, float)) and not isinstance(v, bool)
               and k not in ("cost", "cost_cny") and not k.startswith("_"))


def _ledger_record_version(day):
    """Return the schema version for a persisted daily record.

    ``_cost_version`` is retained for existing collectors.  New parsers can use
    the broader ``_ledger_version`` when a deduplication or token-accounting
    change must replace an older high-water value, even when the new total is
    lower.
    """
    if not isinstance(day, dict):
        return 0
    value = day.get("_ledger_version", day.get("_cost_version", 0))
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _ledger_perf_values(left, right, subtract=False):
    """账本里的 perf：逐模型把 o/g/n 和 TTFT 直方图直接相加（或相减），
    不走通用的逐键递归——每天每个来源都带一份直方图，递归是账本合并里最贵的一段。"""
    left = left if isinstance(left, dict) else {}
    right = right if isinstance(right, dict) else {}
    sign = -1 if subtract else 1
    result = {}
    for model in left.keys() | right.keys():
        a, b = left.get(model), right.get(model)
        a = a if isinstance(a, dict) else {}
        b = b if isinstance(b, dict) else {}
        stats = {}
        for field in ("o", "n"):
            value = int(a.get(field, 0) or 0) + sign * int(b.get(field, 0) or 0)
            stats[field] = max(value, 0)
        if "en" in a or "en" in b:
            stats["en"] = max(int(a.get("en", 0) or 0) + sign * int(b.get("en", 0) or 0), 0)
        stats["g"] = max(round(float(a.get("g", 0) or 0) + sign * float(b.get("g", 0) or 0), 3), 0.0)
        for key in ("th", "t"):
            hist_a, hist_b = a.get(key), b.get(key)
            if not hist_a and not hist_b:
                continue
            hist = dict(hist_a) if isinstance(hist_a, dict) else {}
            for bucket, count in (hist_b.items() if isinstance(hist_b, dict) else ()):
                hist[bucket] = hist.get(bucket, 0) + sign * count
            hist = {bucket: count for bucket, count in hist.items() if count > 0}
            if hist:
                stats[key] = hist
        result[model] = stats
    return result


def _ledger_values(left, right, subtract=False):
    """Combine JSON day counters, including model/hour details; never sum metadata."""
    result = {}
    for key in left.keys() | right.keys():
        if key == "_sources":
            continue
        a, b = left.get(key), right.get(key)
        if key == "perf":
            result[key] = _ledger_perf_values(a, b, subtract)
        elif isinstance(a, dict) or isinstance(b, dict):
            result[key] = _ledger_values(a if isinstance(a, dict) else {},
                                         b if isinstance(b, dict) else {}, subtract)
        elif key.startswith("_"):
            result[key] = max(a or 0, b or 0)
        elif isinstance(a, (int, float)) or isinstance(b, (int, float)):
            result[key] = max((a or 0) - (b or 0), 0) if subtract else (a or 0) + (b or 0)
        elif key == "hours":
            aa, bb = a or [0] * 24, b or [0] * 24
            result[key] = [max(x-y, 0) if subtract else x+y for x, y in zip(aa, bb)]
        elif isinstance(a, (list, set)) or isinstance(b, (list, set)):
            result[key] = sorted(set(a or []) - set(b or []) if subtract else set(a or []) | set(b or []))
        elif a is not None or b is not None:
            result[key] = a if subtract else b if b is not None else a
    return result


def _ledger_source_preferred(candidate, kept):
    if kept is None:
        return True
    revision = lambda value: (value.get("_accounting_version", 0), _ledger_record_version(value))
    return (revision(candidate) > revision(kept) or
            (revision(candidate) == revision(kept) and
             _ledger_day_total(candidate) >= _ledger_day_total(kept)))


def _codex_legacy_day(day):
    """Keep historical totals, but do not invent attribution for an old remainder."""
    day = dict(day)
    inp, out = day.get("in", 0), day.get("out", 0)
    day["cached"] = min(day.get("cached", 0), inp)
    day["reason"] = min(day.get("reason", 0), out)
    expected = {"in": inp - day["cached"], "out": out, "cr": day["cached"],
                "cw": 0, "reason": day["reason"], "cost": day.get("cost", 0)}
    models = day.get("models") or {}
    if any(sum(v.get(k, 0) for v in models.values()) != expected[k] for k in TOKEN_FIELDS):
        day["models"] = {"unknown": expected} if inp + out or expected["cost"] else {}
    hours = day.get("hours") or []
    if sum(hours) > inp + out:
        day["hours"] = [0] * 24  # Unreliable old hour allocation is explicitly absent.
    return day


def _ledger_merge_sources(kept, current, tool=None):
    """Retain absent sources and replace known sources, never max the whole day."""
    kept = kept or {}
    sources = dict(kept.get("_sources") or {})
    if "_sources" not in kept and kept:
        live = {}
        for snapshot in current.values():
            live = _ledger_values(live, snapshot)
        # v1 had no provenance. Preserve only its unattributed remainder, not
        # the whole old total plus all currently visible sessions.
        sources["legacy"] = _perf_drop_empty(_ledger_values(kept, live, subtract=True))
    for source, snapshot in current.items():
        authoritative_codex_source = (
            tool in ("codex", "codex_reserve")
            and snapshot.get("_accounting_version", 0) >= _CODEX_ACCOUNTING_VERSION
        )
        if authoritative_codex_source or _ledger_source_preferred(snapshot, sources.get(source)):
            sources[source] = snapshot
    if tool == "codex" and "legacy" in sources:
        sources["legacy"] = _codex_legacy_day(sources["legacy"])
    result = {}
    for snapshot in sources.values():
        result = _ledger_values(result, snapshot)
    result["_sources"] = sources
    return result


def _ledger_same(left, right, skip=()):
    """账本里同一天的两份值是否相同。浮点允许末位误差：来源「先减后加」会差一个 ulp，
    不能因此认为这天变了、把整份账本重写一遍。"""
    if isinstance(left, dict) and isinstance(right, dict):
        return all(_ledger_same(left.get(key), right.get(key))
                   for key in (left.keys() | right.keys()) if key not in skip)
    if (isinstance(left, float) or isinstance(right, float)) and \
            isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)
    return left == right


def ledger_reconcile(tool, live_days, source_days):
    """按来源更新本机记录，保留没有对应日志的账目。"""
    ledger = _load_ledger()
    stored = ledger["tools"].setdefault(tool, {})
    dirty = False
    # 不把明显异常的日志日期写入历史账本。
    max_day = (date.today() + timedelta(days=1)).isoformat()
    # 过了保留期的天落盘时会裁掉 _sources，下一轮对账又加回来；只差这一项不算改动，
    # 否则这些天每轮都「变了」，账本每 30 秒整份重写一次
    source_cutoff = (date.today() - timedelta(days=_LEDGER_SOURCES_RETAIN_DAYS)).isoformat()
    by_day = {}
    for source, days in source_days.items():
        source_id = hashlib.sha256(str(source).encode()).hexdigest()
        for dk, day in days.items():
            by_day.setdefault(dk, {})[source_id] = _ledger_values({}, day)
    for dk in stored.keys() | live_days.keys() | by_day.keys():
        kept = stored.get(dk)
        current = by_day.get(dk, {})
        if not current:
            value = kept if kept is not None else live_days.get(dk, {})
            if tool == "codex" and kept:
                value = (_ledger_merge_sources(kept, {}, tool) if "_sources" in kept
                         else _codex_legacy_day(kept))
                if value != kept:
                    stored[dk] = value
                    dirty = True
            continue
        kept_sources = kept.get("_sources") if isinstance(kept, dict) else None
        if isinstance(kept_sources, dict) and all(
                kept_sources.get(source_id) == snapshot
                for source_id, snapshot in current.items()):
            # 这一天的来源一个没变（通常只有今天在变）：合并结果就是账本里那份，
            # 不必每轮把每一天的所有来源重新相加
            value = dict(kept)
        else:
            value = _ledger_merge_sources(kept, current, tool)
        # Preserve non-counter attribution supplied by the scanner.
        for key in ("projects", "sessions"):
            live = live_days.get(dk, {}).get(key)
            if isinstance(live, (list, set)):
                value[key] = sorted(set(value.get(key) or []) | set(live))
        if "2025-01-01" <= dk <= max_day and kept != value:
            old_day = kept is not None and dk < source_cutoff and "_sources" not in kept
            if kept is not None and _ledger_same(kept, value, ("_sources",) if old_day else ()):
                continue
            stored[dk] = value
            dirty = True
    if dirty:
        _ledger_mark_dirty()


def ledger_touch(tool):
    tools = _load_ledger()["tools"]
    if tool not in tools:
        tools[tool] = {}
        _ledger_mark_dirty()


def _sqlite_ro_uri(path):
    return Path(path).resolve().as_uri() + "?mode=ro"


def _sqlite_open_readonly(path, timeout=5.0, module=None):
    """只读打开 SQLite 库，WAL 库被写方 checkpoint 清掉侧车后仍可打开。

    工具干净退出会 checkpoint 并删除 -wal/-shm 侧车，但主库文件头仍是
    WAL 模式，mode=ro 连接重建 wal-index 需要写权限，会直接 OperationalError。
    此时主库文件已包含全部已提交行，降级 immutable=1 绕过 wal-index 即可打开；
    侧车仍存在且非空时保持普通只读连接——immutable 会忽略 WAL，读到旧数据。
    """
    module = module or sqlite3
    try:
        conn = module.connect(_sqlite_ro_uri(path), uri=True, timeout=timeout)
        conn.execute("SELECT 1")
        return conn
    except module.OperationalError:
        try:
            has_pending_wal = os.path.getsize(str(path) + "-wal") > 0
        except OSError:
            has_pending_wal = False
        if has_pending_wal:
            raise
        conn = module.connect(_sqlite_ro_uri(path) + "&immutable=1", uri=True, timeout=timeout)
        conn.execute("SELECT 1")
        return conn


_PERF_MIN_OUTPUT = 20       # 输出太少的请求，时间基本都花在网络和排队上，速度没有意义
_PERF_MAX_TPS = 3000.0      # 比这还快说明时间戳不可信
_PERF_MAX_SECONDS = 1800.0  # 单个请求超过半小时，多半是中途挂起或时间戳错位
_PERF_MAX_TTFT = 120.0
_PERF_TTFT_BASE = 0.05      # 第 0 桶是 [0, 0.05)，第 k 桶是 [0.05×1.05^(k-1), 0.05×1.05^k)
_PERF_TTFT_RATIO = 1.05


def _perf_ttft_bucket(seconds):
    import math
    if seconds < _PERF_TTFT_BASE:
        return 0
    return int(math.floor(math.log(seconds / _PERF_TTFT_BASE) / math.log(_PERF_TTFT_RATIO))) + 1


def _perf_add(perf, model, out_tokens, gen_seconds, ttft_seconds=None, *, includes_wait=False):
    try:
        out = int(out_tokens or 0)
        gen = float(gen_seconds or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    if out < _PERF_MIN_OUTPUT or not 0.2 < gen <= _PERF_MAX_SECONDS or out / gen > _PERF_MAX_TPS:
        return False
    stats = perf.setdefault(model or "unknown", {"o": 0, "g": 0.0, "n": 0})
    stats["o"] += out
    stats["g"] = round(stats["g"] + gen, 3)
    stats["n"] += 1
    if includes_wait:
        stats["en"] = stats.get("en", 0) + 1
    try:
        ttft = float(ttft_seconds) if ttft_seconds is not None else None
    except (TypeError, ValueError):
        ttft = None
    if ttft is not None and 0 <= ttft <= _PERF_MAX_TTFT:
        hist = stats.setdefault("th", {})
        bucket = str(_perf_ttft_bucket(ttft))
        hist[bucket] = hist.get(bucket, 0) + 1
    return True


def _perf_merge(dst, src):
    for model, stats in (src or {}).items():
        if not isinstance(stats, dict):
            continue
        target = dst.setdefault(model, {"o": 0, "g": 0.0, "n": 0})
        target["o"] += int(stats.get("o", 0) or 0)
        target["g"] = round(target["g"] + float(stats.get("g", 0) or 0), 3)
        target["n"] += int(stats.get("n", 0) or 0)
        if stats.get("en"):
            target["en"] = int(target.get("en", 0) or 0) + int(stats["en"])
        for key in ("th", "t"):
            for bucket, count in (stats.get(key) or {}).items():
                hist = target.setdefault(key, {})
                hist[bucket] = hist.get(bucket, 0) + count
    return dst


def _perf_drop_empty(day):
    """账本里「旧记录减去现有日志」得到的余量：请求数减到 0 的速度统计没有意义，去掉。"""
    perf = day.get("perf") if isinstance(day, dict) else None
    if isinstance(perf, dict):
        kept = {model: stats for model, stats in perf.items()
                if isinstance(stats, dict) and int(stats.get("n", 0) or 0) > 0}
        if kept:
            day["perf"] = kept
        else:
            day.pop("perf", None)
    return day


def _add_model_usage(models, model, inp=0, out=0, cr=0, cw=0, reason=0,
                     cost=0.0, credits=0.0, cost_cny=0.0):
    if not model:
        return
    mm = models.setdefault(model, {"in": 0, "out": 0, "cr": 0, "cw": 0,
                                    "reason": 0, "cost": 0.0, "credits": 0.0,
                                    "cost_cny": 0.0})
    mm["in"] += int(inp or 0); mm["out"] += int(out or 0)
    mm["cr"] += int(cr or 0); mm["cw"] += int(cw or 0); mm["reason"] += int(reason or 0)
    mm["cost"] += float(cost or 0)
    mm["credits"] = float(mm.get("credits", 0) or 0) + float(credits or 0)
    mm["cost_cny"] = mm.get("cost_cny", 0.0) + float(cost_cny or 0)


def _safe_scan(name, fn, fallback, errors):
    try:
        return fn()
    except Exception as e:
        errors[name] = f"{type(e).__name__}: {e}"
        return fallback()


_QUOTA_EXHAUSTED_RECHECK_TTL = 3600


def _atomic_write_json(path, data, *, exclusive=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        if exclusive:
            # Publish only the complete private copy, without replacing an existing file.
            os.link(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _codex_limits_have_active_window(limits, now_epoch=None):
    now = float(now_epoch if now_epoch is not None else datetime.now().timestamp())
    for slot_name in ("primary", "secondary"):
        slot = (limits or {}).get(slot_name) or {}
        reset = slot.get("resets_at")
        try:
            if reset is not None and float(reset) > now:
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False


def _codex_limits_exhausted_reset_at(limits, now_epoch=None):
    """额度耗尽且有未来的重置时刻时返回最早重置时间戳；未耗尽返回 None。

    当 5h 窗口或周配额已用满 (used_percent >= 100) 时，在重置之前官方接口
    并不会提前释放额度，期间每 5 分钟重复请求既毫无意义又容易招致 429。
    有正额度 Credits 垫底时不视为耗尽。
    任一窗口已过重置时刻也返回 None：那一格的读数已经失真，得去刷新。
    """
    if not isinstance(limits, dict):
        return None
    credits = limits.get("credits")
    if isinstance(credits, dict) and credits.get("has_credits"):
        try:
            if float(credits.get("balance") or 0) > 0:
                return None
        except (TypeError, ValueError):
            pass
    now = float(now_epoch if now_epoch is not None else datetime.now().timestamp())
    exhausted_resets = []
    future_resets = []
    for slot_name in ("primary", "secondary"):
        slot = limits.get(slot_name) or {}
        used = slot.get("used_percent")
        reset = slot.get("resets_at")
        try:
            if reset is None:
                continue
            reset_epoch = float(reset)
            if reset_epoch <= now:
                return None
            future_resets.append(reset_epoch)
            if used is not None and float(used) >= 100.0:
                exhausted_resets.append(reset_epoch)
        except (TypeError, ValueError, OverflowError):
            continue
    if not exhausted_resets and limits.get("rate_limit_reached_type"):
        exhausted_resets = future_resets
    return min(exhausted_resets) if exhausted_resets else None


def _cached_codex_live_limits(max_age, allow_active_window=False, account_key=None,
                              now_epoch=None):
    cached = _load_json(CODEX_QUOTA_CACHE, {})
    fetched_at = cached.get("fetched_at")
    limits = cached.get("limits")
    if not fetched_at or not limits:
        return None
    cached_account_key = cached.get("account_key")
    if account_key and cached_account_key != account_key:
        return None
    now = float(now_epoch if now_epoch is not None else datetime.now().timestamp())
    try:
        fetched_at = float(fetched_at)
    except (TypeError, ValueError, OverflowError):
        return None
    age = now - fetched_at
    if _codex_limits_exhausted_reset_at(limits, now_epoch=now) is not None:
        max_age = max(max_age, _QUOTA_EXHAUSTED_RECHECK_TTL)
    if age > max_age and not (
            allow_active_window and _codex_limits_have_active_window(limits, now_epoch=now)):
        return None
    return limits, cached.get("plan"), fetched_at


def _decode_jwt_claims(token):
    if not isinstance(token, str) or token.count(".") < 2:
        return {}
    try:
        import base64
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload))
        return decoded if isinstance(decoded, dict) else {}
    except Exception:
        return {}


def _codex_config():
    """识别所选 provider 及指向官方 Codex 端点的本机别名。"""
    try:
        with open(CODEX_CONFIG, "rb") as f:
            raw = f.read(64 * 1024)
    except OSError:
        return {}
    try:
        import tomllib
    except ImportError:
        # 系统 Python 缺少 tomllib 时仅读取 provider 名与端点。
        text = raw.decode("utf-8", errors="ignore")
        sections = re.split(r"(?m)^[ \t]*\[([^\]\n]+)\][^\n]*$", text)
        hit = re.search(r'^\s*model_provider\s*=\s*["\']([^"\']+)["\']', sections[0], re.M)
        provider = hit.group(1) if hit else None
        declared = {}
        for section, body in zip(sections[1::2], sections[2::2]):
            if section.startswith("model_providers."):
                endpoint = re.search(r'^\s*base_url\s*=\s*["\']([^"\']+)["\']', body, re.M)
                declared[section[len("model_providers."):]] = {"base_url": endpoint[1] if endpoint else None}
    else:
        try:
            data = tomllib.loads(raw.decode("utf-8", errors="ignore"))
        except ValueError:
            return {}
        provider = data.get("model_provider")
        declared = data.get("model_providers") or {}
    official = {"openai"}
    if not isinstance(declared, dict):
        declared = {}
    for name, details in declared.items():
        endpoint = details.get("base_url") if isinstance(details, dict) else None
        if isinstance(endpoint, str) and endpoint.rstrip("/") == "https://chatgpt.com/backend-api/codex":
            official.add(name)
        elif endpoint:
            official.discard(name)
    return {
        "model_provider": provider if isinstance(provider, str) else None,
        "official_providers": official,
    }


def _codex_auth_context(auth):
    if not isinstance(auth, dict):
        return {}
    nested = auth.get("tokens")
    tokens = nested if isinstance(nested, dict) else {}

    def value(*names):
        for source in (tokens, auth):
            for name in names:
                item = source.get(name)
                if isinstance(item, str) and item:
                    return item
        return None

    access_token = value("access_token", "accessToken")
    if not access_token:
        return {}
    id_token = value("id_token", "idToken")
    claims = _decode_jwt_claims(access_token)
    id_claims = _decode_jwt_claims(id_token)
    auth_claim = claims.get("https://api.openai.com/auth")
    id_auth_claim = id_claims.get("https://api.openai.com/auth")
    auth_claim = auth_claim if isinstance(auth_claim, dict) else {}
    id_auth_claim = id_auth_claim if isinstance(id_auth_claim, dict) else {}
    account_id = value("account_id", "accountId")
    account_id = account_id or auth_claim.get("chatgpt_account_id")
    account_id = account_id or id_auth_claim.get("chatgpt_account_id")
    if not account_id:
        return {}
    return {
        "account_id": str(account_id) if account_id else None,
        "account_key": hashlib.sha256(str(account_id).encode("utf-8")).hexdigest(),
    }


def _codex_event_key(event):
    if not isinstance(event, list) or len(event) < 11:
        return None
    total_values = event[2:6]
    if not all(value is not None for value in total_values):
        return None
    return tuple(event[2:10])


def _codex_events_match(left, right):
    if len(left) > 12 and left[12] and len(right) > 12 and right[12]:
        return left[12] == right[12]
    key = _codex_event_key(left)
    return key is not None and key == _codex_event_key(right)


def _codex_event_cache_dir():
    return f"{_SCAN_CACHE_FILE}{_CODEX_EVENT_CACHE_SUFFIX}"


_REALPATH_MEMO = {}


def _realpath_memo(path):
    """同一轮采集里同一个路径只解析一次：realpath 要沿路径逐级 lstat，几千个会话文件每轮
    解析两遍就是几万次系统调用。采集器每轮是新进程，不会用到过期的结果。"""
    real = _REALPATH_MEMO.get(path)
    if real is None:
        real = _REALPATH_MEMO[path] = os.path.realpath(path)
    return real


def _realpath_in_dir(path):
    """目录的 realpath 复用，文件本身是软链接时才单独解析；结果与 os.path.realpath 相同。"""
    if os.path.islink(path):
        return _realpath_memo(path)
    directory, name = os.path.split(path)
    return os.path.join(_realpath_memo(directory), name)


def _codex_event_cache_path(file_path):
    normalized = os.path.normcase(_realpath_memo(file_path))
    digest = hashlib.sha256(normalized.encode("utf-8", errors="surrogatepass")).hexdigest()
    return os.path.join(_codex_event_cache_dir(), f"{digest}.jsonl")


def _codex_event_cache_has_expected_events(file_path, expected_count):
    """Validate a shortened sidecar without loading its events into memory."""
    if expected_count < 0:
        return False
    count = 0
    last_byte = b""
    try:
        with open(_codex_event_cache_path(file_path), "rb", buffering=0) as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                count += chunk.count(b"\n")
                if count > expected_count:
                    return False
                last_byte = chunk[-1:]
    except OSError:
        return False
    return count == expected_count and (expected_count == 0 or last_byte == b"\n")


def _codex_event_cache_ready(file_path, entry, repair_short=False):
    if not isinstance(entry, dict) or entry.get("event_count") is None:
        return False
    try:
        expected_size = int(entry.get("event_cache_size", -1))
        actual_size = os.path.getsize(_codex_event_cache_path(file_path))
    except (OSError, TypeError, ValueError):
        return False
    if expected_size < 0:
        return False
    if actual_size >= expected_size:
        return True
    if not repair_short:
        return False
    try:
        expected_count = int(entry.get("event_count", -1))
    except (TypeError, ValueError):
        return False
    if not _codex_event_cache_has_expected_events(file_path, expected_count):
        return False
    # The event count proves the atomic sidecar is complete, so retain it and
    # repair the append boundary instead of reparsing the source rollout.
    entry["event_cache_size"] = actual_size
    return True


def _codex_write_event_cache(file_path, events):
    directory = _codex_event_cache_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    destination = _codex_event_cache_path(file_path)
    fd, tmp = _tempfile.mkstemp(prefix=".codex-events-", suffix=".jsonl", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, destination)
        return os.path.getsize(destination)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _codex_append_event_cache(file_path, events, expected_size):
    destination = _codex_event_cache_path(file_path)
    with os.fdopen(os.open(destination, os.O_RDWR | os.O_NOFOLLOW), "r+b") as handle:
        stat = os.fstat(handle.fileno())
        if stat.st_nlink != 1:
            raise OSError("Shared event cache")
        current_size = stat.st_size
        if current_size < expected_size:
            raise OSError("Codex event cache is shorter than its committed size")
        handle.truncate(expected_size)
        handle.seek(expected_size)
        for event in events:
            payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            handle.write(payload.encode("utf-8"))
            handle.write(b"\n")
        return handle.tell()


def _codex_remove_event_cache(file_path):
    try:
        os.remove(_codex_event_cache_path(file_path))
    except OSError:
        pass


def _codex_clear_event_cache(file_cache):
    for file_path in list(file_cache):
        _codex_remove_event_cache(file_path)
    file_cache.clear()


def _iter_codex_cached_events(file_path, start_index=0, limit=None):
    emitted = 0
    with open(_codex_event_cache_path(file_path), "r", encoding="utf-8") as handle:
        for index, line in enumerate(handle):
            if index < start_index:
                continue
            if limit is not None and emitted >= limit:
                break
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                raise OSError("Codex event cache contains invalid JSON")
            if not isinstance(event, list):
                raise OSError("Codex event cache contains an invalid event")
            emitted += 1
            yield event


def _codex_event_metadata(events):
    keys = []
    first_ts = None
    last_ts = None
    for event in events:
        if first_ts is None and event:
            first_ts = str(event[0])
        if event:
            last_ts = str(event[0])
        if len(keys) < 2:
            key = _codex_event_key(event)
            if key is not None:
                keys.append(list(key))
    return {
        "event_count": len(events),
        "first_keys": keys,
        "first_event_ts": first_ts,
        "last_event_ts": last_ts,
    }


def _iter_codex_accounted_events(cache, replays=None):
    """Follow the same canonical file, replay-prefix and response rules as scan_codex."""
    seen_by_session = {}
    for path, entry in sorted((cache.get("codex") or {}).items()):
        if not entry.get("canonical"):
            continue
        seen = seen_by_session.setdefault(entry.get("session_id") or path, set())
        skip = int(entry.get("drop_count", 0))
        count = int(entry.get("event_count", 0))
        if count <= skip:
            continue
        legacy = set()
        for event in _codex_kept_events(path, skip, count, seen):
            if not event[12]:
                key = _codex_event_key(event)
                # 交错写入的通知可重放同一累计值和增量。重新起算的首笔可以相同。
                if key and key[:4] != key[4:] and any(key[:4]):
                    if key in legacy:
                        if replays is not None:
                            session = entry.get("session_id") or os.path.basename(path)
                            replays[(session, event[1], event[11].removeprefix("openai/"))] += event[6] + event[8]
                        continue
                    legacy.add(key)
            yield path, entry, event


def _codex_kept_events(file_path, start_index, event_count, seen_responses):
    limit = None if event_count is None else max(int(event_count) - start_index, 0)
    for event in _iter_codex_cached_events(
            file_path, start_index=start_index, limit=limit):
        response_id = event[12] if len(event) > 12 else None
        if seen_responses is not None and response_id:
            if response_id in seen_responses:
                continue
            seen_responses.add(response_id)
        yield event


def _codex_days_from_cached_events(file_path, start_index=0, event_count=None, seen_responses=None):
    days = {}
    for event in _codex_kept_events(file_path, start_index, event_count, seen_responses):
        _codex_add_event(days, event)
    return days


def _codex_entry_prefix_key(entry):
    values = entry.get("first_keys") or []
    if len(values) < 2:
        return None
    try:
        return tuple(values[0]), tuple(values[1])
    except TypeError:
        return None


def _codex_cached_prefix_match_count(
        child_path, parent_path, child_count=None, parent_count=None):
    count = 0
    child_events = _iter_codex_cached_events(child_path, limit=child_count)
    parent_events = _iter_codex_cached_events(parent_path, limit=parent_count)
    for child, parent in zip(child_events, parent_events):
        if not _codex_events_match(child, parent):
            break
        count += 1
    return count


def _codex_cached_burst_count(file_path, start_index, event_count):
    burst_second = None
    count = 0
    for event in _iter_codex_cached_events(
            file_path, start_index=start_index,
            limit=max(int(event_count) - start_index, 0)):
        if not event:
            break
        if len(event) > 12 and event[12]:
            break  # Identified responses are real calls, even in the same second.
        event_second = str(event[0])[:19]
        if burst_second is None:
            burst_second = event_second
        elif event_second != burst_second:
            break
        count += 1
    return count if count >= 5 else 0


def _codex_cached_drop_count(file_path, entry, file_cache):
    by_sid = {
        candidate.get("session_id"): (path, candidate)
        for path, candidate in file_cache.items()
        if candidate.get("session_id")
    }
    event_count = int(entry.get("event_count", 0) or 0)
    drop_count = 0
    prefix_open = False

    parent = by_sid.get(entry.get("forked_from_id"))
    if parent and parent[0] != file_path:
        drop_count = _codex_cached_prefix_match_count(
            file_path, parent[0], event_count, parent[1].get("event_count"))
        prefix_open = drop_count > 0 and drop_count == event_count

    prefix_key = _codex_entry_prefix_key(entry)
    if drop_count == 0 and prefix_key is not None and event_count >= 2:
        child_first_ts = str(entry.get("first_event_ts") or "")
        best = 0
        for parent_path, parent_entry in file_cache.items():
            if parent_path == file_path or _codex_entry_prefix_key(parent_entry) != prefix_key:
                continue
            parent_first_ts = str(parent_entry.get("first_event_ts") or "")
            if not parent_first_ts or parent_first_ts >= child_first_ts:
                continue
            best = max(best, _codex_cached_prefix_match_count(
                file_path, parent_path, event_count, parent_entry.get("event_count")))
        if best >= 2:
            drop_count = best
            prefix_open = drop_count == event_count

    burst_count = _codex_cached_burst_count(file_path, drop_count, event_count)
    if burst_count:
        drop_count += burst_count

    if event_count < 2 and not entry.get("forked_from_id"):
        prefix_open = True
    elif entry.get("forked_from_id") and parent is None:
        prefix_open = True
    return min(drop_count, event_count), prefix_open


def _codex_day():
    return {"in": 0, "cached": 0, "out": 0, "reason": 0,
            "cost": 0.0, "models": {}, "hours": [0] * 24,
            "model_hours": {}}


def _codex_add_event_perf(perf, key, event):
    _perf_add(perf, key, event[8], event[13], event[14] if len(event) > 14 else None,
              includes_wait=len(event) > 19 and event[19])


def _codex_add_event(days, event):
    dk = event[1]
    li, lc, lo, lr, _ = event[6:11]
    model = event[11] if len(event) > 11 else None
    cost = 0.0
    day = days.setdefault(dk, _codex_day())
    day["in"] += li
    day["cached"] += lc
    day["out"] += lo
    day["reason"] += lr
    day["cost"] += cost
    _add_model_usage(day["models"], model, max(li - lc, 0), lo, lc, 0, lr, cost)
    if len(event) > 13 and event[13]:
        _codex_add_event_perf(day.setdefault("perf", {}), model, event)
    try:
        hour = datetime.fromisoformat(event[0]).astimezone().hour
        amount = li + lo
        day["hours"][hour] += amount
        model_hours = day.setdefault("model_hours", {}).setdefault(model, [0] * 24)
        model_hours[hour] += amount
    except (TypeError, ValueError):
        pass


def _codex_day_has_usage(day):
    return bool(day.get("models")) or any(day.get(key, 0) for key in (
        "in", "cached", "out", "reason", "cost"))


def _codex_split_day(day):
    """Split one parsed Codex day without losing event-level hour attribution."""
    main, reserve = _codex_day(), _codex_day()
    models = day.get("models") or {}
    if not models:
        for key in ("in", "cached", "out", "reason", "cost"):
            main[key] = day.get(key, 0)
        main["hours"] = list((day.get("hours") or [0] * 24)[:24])
        main["hours"] += [0] * (24 - len(main["hours"]))
        return main, reserve

    model_hours = day.get("model_hours") or {}
    for model, stats in (day.get("perf") or {}).items():
        target = reserve if _codex_is_reserve_model(model) else main
        _perf_merge(target.setdefault("perf", {}), {model: stats})
    for model, usage in models.items():
        target = reserve if _codex_is_reserve_model(model) else main
        li = usage.get("in", 0)
        lc = usage.get("cr", 0)
        lo = usage.get("out", 0)
        lr = usage.get("reason", 0)
        cost = usage.get("cost", 0)
        target["in"] += li + lc
        target["cached"] += lc
        target["out"] += lo
        target["reason"] += lr
        target["cost"] += cost
        _add_model_usage(target["models"], model, li, lo, lc,
                         usage.get("cw", 0), lr, cost)
        allocated = model_hours.get(model)
        if isinstance(allocated, list):
            for hour, amount in enumerate(allocated[:24]):
                target["hours"][hour] += amount

    # 无逐模型小时数据时，仅对单一额度池保留小时分布。
    if not model_hours:
        has_reserve = any(_codex_is_reserve_model(model) for model in models)
        has_main = any(not _codex_is_reserve_model(model) for model in models)
        if has_reserve != has_main:
            target = reserve if has_reserve else main
            target["hours"] = list((day.get("hours") or [0] * 24)[:24])
            target["hours"] += [0] * (24 - len(target["hours"]))
    return main, reserve


def _codex_split_sources(file_cache):
    main_days, reserve_days = {}, {}
    main_sources, reserve_sources = {}, {}
    for path, entry in file_cache.items():
        if not isinstance(entry, dict):
            continue
        identity = str(entry.get("session_id") or path)
        for dk, day in (entry.get("days") or {}).items():
            main, reserve = _codex_split_day(day)
            has_main = _codex_day_has_usage(main)
            has_reserve = _codex_day_has_usage(reserve)
            if has_main:
                main_days[dk] = _ledger_values(main_days.get(dk, {}), main)
            if has_reserve:
                reserve_days[dk] = _ledger_values(reserve_days.get(dk, {}), reserve)
            if has_main:
                source_days = main_sources.setdefault(identity, {})
                source_days[dk] = _ledger_values(source_days.get(dk, {}), main)
                source_days[dk]["_accounting_version"] = _CODEX_ACCOUNTING_VERSION
                source_days[dk]["_ledger_version"] = _CODEX_ACCOUNTING_VERSION
            if has_reserve:
                source_days = reserve_sources.setdefault(identity, {})
                source_days[dk] = _ledger_values(source_days.get(dk, {}), reserve)
                source_days[dk]["_accounting_version"] = _CODEX_ACCOUNTING_VERSION
                source_days[dk]["_ledger_version"] = _CODEX_ACCOUNTING_VERSION
    return main_days, reserve_days, main_sources, reserve_sources


def _codex_migrate_mixed_ledger(main_sources, reserve_sources):
    """Replace pre-split Codex source snapshots using the reconstructed v7 split."""
    stored = _load_ledger().setdefault("tools", {}).setdefault("codex", {})
    main_by_day, reserve_by_day = {}, {}
    for target, sources in ((main_by_day, main_sources), (reserve_by_day, reserve_sources)):
        for identity, days in sources.items():
            source_id = hashlib.sha256(str(identity).encode()).hexdigest()
            for dk, day in days.items():
                target.setdefault(dk, {})[source_id] = day

    changed = False
    for dk, reserve_current in reserve_by_day.items():
        kept = stored.get(dk)
        if not isinstance(kept, dict):
            continue
        main_current = main_by_day.get(dk, {})
        if "_sources" not in kept:
            actual = {}
            for source_id in main_current.keys() | reserve_current.keys():
                actual = _ledger_values(actual, main_current.get(source_id, {}))
                actual = _ledger_values(actual, reserve_current.get(source_id, {}))
            legacy = _codex_legacy_day(_ledger_values(kept, actual, subtract=True))
            legacy["_accounting_version"] = _CODEX_ACCOUNTING_VERSION
            legacy["_ledger_version"] = _CODEX_ACCOUNTING_VERSION
            sources = {"legacy": legacy} if _codex_day_has_usage(legacy) else {}
        else:
            sources = dict(kept.get("_sources") or {})

        for source_id, reserve_snapshot in reserve_current.items():
            replacement = main_current.get(source_id)
            if replacement is None:
                replacement = {"_accounting_version": _CODEX_ACCOUNTING_VERSION,
                               "_ledger_version": _CODEX_ACCOUNTING_VERSION}
            # The current v7 event cache is authoritative for this visible source.
            # Replace even at the same accounting version so an incremental
            # response-first backfill can move usage out of the main ledger.
            if sources.get(source_id) != replacement:
                sources[source_id] = replacement

        result = {}
        for snapshot in sources.values():
            result = _ledger_values(result, snapshot)
        result["_sources"] = sources
        result["_ledger_version"] = _CODEX_ACCOUNTING_VERSION
        if kept != result:
            stored[dk] = result
            changed = True
    if changed:
        _ledger_mark_dirty()


def _codex_reclassify_reserve_event(event):
    if not isinstance(event, list) or len(event) < 12:
        return False
    li, lc, lo = event[6], event[7], event[8]
    cost = 0.0
    if event[11] == _CODEX_RESERVE_MODEL and event[10] == cost:
        return False
    event[10] = cost
    event[11] = _CODEX_RESERVE_MODEL
    return True


def _codex_fill_turn_context(events, contexts):
    for event in events:
        context = contexts.get(event[15]) if len(event) > 17 else None
        if context is None:
            continue
        if event[11] == "unknown" and context.get("model"):
            event[11] = _model_identity_id(context["model"]) or "unknown"
            event[10] = 0.0
        event[16] = event[16] or context.get("effort")
        event[17] = event[17] or context.get("requested")


def _codex_backfill_reserve_mirror(file_path, events, entry, mirror):
    """Route a response already emitted before its Reserve legacy mirror."""
    candidates = events
    cached = False
    if not candidates and isinstance(entry, dict):
        try:
            candidates = list(_iter_codex_cached_events(file_path))
            cached = True
        except OSError:
            return False
    for event in reversed(candidates):
        if len(event) > 9 and list(event[6:10]) == mirror:
            changed = _codex_reclassify_reserve_event(event)
            if changed and cached:
                entry["event_cache_size"] = _codex_write_event_cache(file_path, candidates)
            return changed
    return False


def _codex_link_segment_mirrors(file_cache):
    """Give dual-written events one response ID across resumed thread segments."""
    groups = {}
    for path, entry in file_cache.items():
        if isinstance(entry, dict):
            groups.setdefault(entry.get("session_id") or path, []).append(path)

    changed_paths = set()
    for paths in groups.values():
        if len(paths) < 2:
            continue
        loaded = {}
        identified = {}
        served_tiers = {}
        try:
            for path in paths:
                events = list(_iter_codex_cached_events(path))
                loaded[path] = events
                for event in events:
                    key = _codex_event_key(event)
                    response_id = event[12] if len(event) > 12 else None
                    if key is not None and response_id:
                        identified.setdefault(key, (response_id, event, path))
                    if response_id and len(event) > 18 and event[18]:
                        served_tiers.setdefault(response_id, set()).add(event[18])
        except OSError:
            continue

        for path, events in loaded.items():
            for event in events:
                key = _codex_event_key(event)
                response_id = event[12] if len(event) > 12 else None
                match = identified.get(key)
                if not response_id and match is not None:
                    response_id, response_event, response_path = match
                    while len(event) <= 12:
                        event.append(None)
                    event[12] = response_id
                    changed_paths.add(path)
                    if (_codex_is_reserve_model(event[11])
                            or _codex_is_reserve_model(response_event[11])):
                        if _codex_reclassify_reserve_event(event):
                            changed_paths.add(path)
                        if _codex_reclassify_reserve_event(response_event):
                            changed_paths.add(response_path)
                values = served_tiers.get(response_id)
                if values and len(event) > 18:
                    actual = next(iter(values)) if len(values) == 1 else None
                    if event[18] != actual:
                        event[18] = actual
                        changed_paths.add(path)

        for path in changed_paths.intersection(paths):
            entry = file_cache[path]
            entry["event_cache_size"] = _codex_write_event_cache(path, loaded[path])
    return changed_paths


_CODEX_MODEL_RECORD_TYPES = {"turn_context", "session_meta"}
_CODEX_USAGE_RECORD_MARKERS = (
    b'"token_count"', b'"token_usage_record"', b'"task_started"',
    b'"turn_context"', b'"session_meta"', b'"thread_settings_applied"', b'"task_complete"',
)


def _codex_decode_json_string(raw):
    try:
        if b"\\" not in raw:
            return raw.decode("utf-8")
        return json.loads(b'"' + raw + b'"')
    except Exception:
        return raw.decode("utf-8", errors="ignore")


def _codex_probe_record_header(data, context=None):
    """Read selected JSON fields from a bounded record prefix.

    This structural probe tracks
    object depth instead of depending on serialized key order, while leaving
    large unrelated JSONL records bounded by the caller's prefix limits.
    """
    timestamp = None
    root_type = None
    payload_type = None
    model = None
    pending_keys = {}
    containers = []
    payload_depth = None
    depth = 0
    i = 0
    size = len(data)

    while i < size:
        ch = data[i]
        if ch in b" \t\r\n":
            i += 1
            continue

        if ch == 0x22:  # JSON string
            start = i + 1
            i = start
            while i < size:
                if data[i] == 0x5C:  # escape
                    i += 2
                    continue
                if data[i] == 0x22:
                    break
                i += 1
            if i >= size:
                break

            value = _codex_decode_json_string(bytes(data[start:i]))
            i += 1
            lookahead = i
            while lookahead < size and data[lookahead] in b" \t\r\n":
                lookahead += 1
            if lookahead < size and data[lookahead] == 0x3A:  # colon
                pending_keys[depth] = value
                i = lookahead + 1
                continue

            key = pending_keys.pop(depth, None)
            if depth == 1:
                if key == "timestamp":
                    timestamp = value
                elif key == "type":
                    root_type = value
            elif payload_depth is not None and depth == payload_depth:
                if key == "type":
                    payload_type = value
                elif key == "model":
                    model = value
                if context is not None and key in ("model", "turn_id", "effort", "service_tier"):
                    context[key] = value
            i = lookahead
            continue

        if ch in (0x7B, 0x5B):  # object or array open
            parent_depth = depth
            key = pending_keys.pop(parent_depth, None)
            containers.append(ch)
            depth += 1
            if ch == 0x7B and parent_depth == 1 and key == "payload":
                payload_depth = depth
            i += 1
            continue

        if ch in (0x7D, 0x5D):  # object or array close
            pending_keys.pop(depth, None)
            if payload_depth == depth:
                payload_depth = None
            if containers:
                containers.pop()
            depth = max(0, depth - 1)
            i += 1
            continue

        if ch == 0x2C:  # comma
            pending_keys.pop(depth, None)
        i += 1

    return timestamp, root_type, payload_type, model


_CODEX_FAST_HEADER = re.compile(
    rb'^\{\s*"timestamp":\s*"([^"]+)"(?:,\s*"ordinal":\s*\d+)?,\s*"type":\s*"(\w+)",\s*"payload":\s*\{\s*"type":\s*"(\w+)"')
_CODEX_TRIGGER_TYPES = {
    (b"response_item", b"function_call_output"), (b"response_item", b"custom_tool_call_output"),
    (b"event_msg", b"user_message"),
}
_CODEX_OUTPUT_ITEM = re.compile(rb'"item":\s*\{\s*"type":\s*"(Reasoning|AgentMessage)"')
_CODEX_ITEM_STARTED = re.compile(rb'"started_at_ms":\s*(\d+)')


class _CodexZstdStream:
    """Normalize decoder errors and own an optional CLI decoder process."""

    def __init__(self, inner, process=None):
        self._inner = inner
        self._process = process

    def _read(self, method, n):
        try:
            data = getattr(self._inner, method)(n)
            if self._process is not None and (not data and n != 0 or n < 0):
                status = self._process.wait(timeout=1)
                if status:
                    raise OSError(f"zstd decoder exited with status {status}")
            return data
        except OSError:
            raise
        except Exception as exc:
            raise OSError(str(exc)) from exc

    def read(self, n=-1):
        return self._read("read", n)

    def readline(self, n=-1):
        return self._read("readline", n)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        try:
            self._inner.close()
        finally:
            process = self._process
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1)


def _open_zstd_stream(path):
    """Open a zstd-compressed file as a binary stream (stdlib 3.14+ / zstandard / zstd CLI)."""
    stream = None
    try:
        from compression import zstd as _zstd  # Python 3.14+
        stream = _zstd.open(path, "rb")
    except Exception:
        stream = None
    if stream is None:
        source = None
        try:
            import io
            import zstandard as _zstandard
            source = open(path, "rb", buffering=0)
            stream = io.BufferedReader(
                _zstandard.ZstdDecompressor().stream_reader(source))
        except Exception:
            if source is not None:
                source.close()
            stream = None
    if stream is not None:
        return _CodexZstdStream(stream)
    import shutil
    candidates = ["/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd"]
    path_exe = shutil.which("zstd")
    if path_exe:
        candidates.append(path_exe)
    for exe in dict.fromkeys(candidates):
        if not os.path.exists(exe):
            continue
        try:
            process = subprocess.Popen([exe, "-dc", "--", path],
                                       stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
        except OSError:
            continue
        return _CodexZstdStream(process.stdout, process)
    raise OSError("no zstd decoder available")


def _open_codex_rollout(path):
    """Open a rollout without rewriting the compressed source."""
    path = os.fspath(path)
    if not path.endswith(".zst"):
        return open(path, "rb", buffering=0)
    return _open_zstd_stream(path)


def _iter_codex_usage_records(path, chunk_size=64 * 1024, header_limit=1024,
                              model_limit=64 * 1024, start_offset=0, end_offset=None,
                              include_context=False):
    """Yield model changes and token records without buffering unrelated large JSONL lines.

    另外为计时产出两类记录：("trigger", 时间戳)——工具结果或用户消息写入，下一个请求从这里
    开始；("item", started_at_ms)——模型开始输出思考或回复的时刻。"""
    item_tail = None
    # Recent permission profiles put payload.model beyond the old 4 KB prefix.
    # Keep model probing bounded so large instructions never require full buffering.
    prefix = bytearray()
    candidate = None
    kind = None

    with _open_codex_rollout(path) as fh:
        if start_offset:
            fh.seek(start_offset)
        while True:
            if end_offset is not None:
                remaining = end_offset - fh.tell()
                if remaining <= 0:
                    break
                chunk = fh.read(min(chunk_size, remaining))
            else:
                chunk = fh.read(chunk_size)
            if not chunk:
                break

            start = 0
            while start < len(chunk):
                newline = chunk.find(b"\n", start)
                end = len(chunk) if newline < 0 else newline
                piece = memoryview(chunk)[start:end]

                if kind == "token":
                    candidate.extend(piece)
                elif kind == "context":
                    prefix.extend(piece[:max(0, model_limit - len(prefix))])
                elif kind == "item":
                    item_tail = (item_tail + bytes(piece))[-200:]
                elif kind == "model":
                    take = min(len(piece), model_limit - len(prefix))
                    prefix.extend(piece[:take])
                    _, _, _, model = _codex_probe_record_header(prefix)
                    if model:
                        yield "model", model
                        prefix = bytearray()
                        kind = "ignore"
                    elif len(prefix) >= model_limit:
                        prefix = bytearray()
                        kind = "ignore"
                elif kind is None and len(prefix) < header_limit:
                    take = min(len(piece), header_limit - len(prefix))
                    prefix.extend(piece[:take])
                    fast = _CODEX_FAST_HEADER.match(prefix)
                    if fast and (fast.group(2), fast.group(3)) in _CODEX_TRIGGER_TYPES:
                        yield "trigger", fast.group(1).decode("ascii", "ignore")
                        prefix = bytearray()
                        kind = "ignore"
                        if newline < 0:
                            break
                        prefix = bytearray()
                        candidate = None
                        kind = None
                        start = newline + 1
                        continue
                    if (fast and fast.group(3) == b"item_completed"
                            and _CODEX_OUTPUT_ITEM.search(prefix)):
                        # started_at_ms 在行尾，只留最后一小段，不缓冲整行思考内容
                        item_tail = (bytes(prefix) + bytes(piece[take:]))[-200:]
                        prefix = bytearray()
                        kind = "item"
                        if newline < 0:
                            break
                        started = _CODEX_ITEM_STARTED.search(item_tail)
                        if started:
                            yield "item", int(started.group(1))
                        item_tail = None
                        candidate = None
                        kind = None
                        start = newline + 1
                        continue
                    if any(marker in prefix for marker in _CODEX_USAGE_RECORD_MARKERS):
                        timestamp, root_type, payload_type, model = (
                            _codex_probe_record_header(prefix)
                        )
                    else:
                        timestamp = root_type = payload_type = model = None
                    if timestamp and (root_type == "token_usage_record" or
                            (root_type == "event_msg" and
                             (payload_type in ("token_count", "task_started") or
                              (include_context and payload_type in ("thread_settings_applied", "task_complete"))))):
                        candidate = prefix
                        prefix = bytearray()
                        kind = "token"
                        if take < len(piece):
                            candidate.extend(piece[take:])
                    elif timestamp and include_context and root_type == "turn_context":
                        kind = "context"
                        prefix.extend(piece[take:take + max(0, model_limit - len(prefix))])
                    elif timestamp and root_type in _CODEX_MODEL_RECORD_TYPES:
                        kind = "model"
                        if take < len(piece):
                            extra = min(len(piece) - take, model_limit - len(prefix))
                            prefix.extend(piece[take:take + extra])
                        _, _, _, model = _codex_probe_record_header(prefix)
                        if model:
                            yield "model", model
                            prefix = bytearray()
                            kind = "ignore"
                    elif (root_type is not None
                          and root_type not in _CODEX_MODEL_RECORD_TYPES
                          and (root_type != "event_msg"
                               or (payload_type is not None
                                   and payload_type != "token_count"))):
                        prefix = bytearray()
                        kind = "ignore"
                    elif len(prefix) >= header_limit:
                        prefix = bytearray()
                        kind = "ignore"

                if newline < 0:
                    break

                if candidate is not None:
                    yield "token", bytes(candidate)
                if kind == "context":
                    context = {}
                    try:
                        payload = json.loads(prefix)["payload"]
                        settings = (payload.get("collaboration_mode") or {}).get("settings") or {}
                        context = {k: payload[k] for k in ("model", "turn_id", "effort", "service_tier") if k in payload}
                        if not context.get("effort"):
                            context["effort"] = settings.get("reasoning_effort")
                    except (ValueError, TypeError, AttributeError, KeyError):
                        _codex_probe_record_header(prefix, context)
                    yield "context", {k: v for k, v in context.items() if isinstance(v, str) and v}
                if kind == "item" and item_tail:
                    started = _CODEX_ITEM_STARTED.search(item_tail)
                    if started:
                        yield "item", int(started.group(1))
                    item_tail = None
                prefix = bytearray()
                candidate = None
                kind = None
                start = newline + 1

    if candidate is not None:
        yield "token", bytes(candidate)


def _codex_complete_offset(path, size, chunk_size=64 * 1024):
    """Return the byte offset after the last complete JSONL record."""
    if size <= 0:
        return 0
    try:
        with open(path, "rb", buffering=0) as fh:
            fh.seek(size - 1)
            if fh.read(1) == b"\n":
                return size
            position = size
            while position > 0:
                start = max(0, position - chunk_size)
                fh.seek(start)
                data = fh.read(position - start)
                newline = data.rfind(b"\n")
                if newline >= 0:
                    return start + newline + 1
                position = start
    except OSError:
        return 0
    return 0


def _codex_offset_guard(path, offset, guard_size=4096):
    if offset <= 0:
        return ""
    try:
        import hashlib
        with open(path, "rb", buffering=0) as fh:
            start = max(0, offset - guard_size)
            fh.seek(start)
            data = fh.read(offset - start)
        return hashlib.sha256(data).hexdigest()
    except OSError:
        return None


_CODEX_PROJECT_BACKFILL_PER_SCAN = 150
_CODEX_PROJECT_BACKFILL_DAYS = 60


def _codex_session_cwd(path, max_lines=8, max_line_bytes=128 * 1024):
    """会话的工作目录。cwd 在文件头部的 session_meta 记录里，所以只读前几行——
    为了一个字段重解析几千个会话文件是不值当的。

    只认 session_meta 那一行：按 cwd 匹配会一路扫到后面的大事件行上去,
    几千个会话累计起来就是几十秒。"""
    try:
        with _open_codex_rollout(path) as fh:
            for _ in range(max_lines):
                line = fh.readline(max_line_bytes)
                if not line:
                    break
                if b'"session_meta"' not in line:
                    continue
                try:
                    record = json.loads(line.decode("utf-8", errors="ignore"))
                except Exception:
                    continue
                payload = record.get("payload")
                cwd = payload.get("cwd") if isinstance(payload, dict) else record.get("cwd")
                if isinstance(cwd, str) and _is_abs_project_path(cwd):
                    return cwd
    except OSError:
        return None
    return None


def _codex_session_meta(path, max_lines=20, max_line_bytes=2 * 1024 * 1024, details=None):
    try:
        with _open_codex_rollout(path) as fh:
            for _ in range(max_lines):
                line = fh.readline(max_line_bytes)
                if not line:
                    break
                if b'"session_meta"' not in line:
                    continue
                try:
                    o = json.loads(line.decode("utf-8", errors="ignore"))
                except Exception:
                    continue
                if o.get("type") != "session_meta":
                    continue
                meta = o.get("payload") or {}
                if details is not None:
                    account = meta.get("creator_account_id")
                    if isinstance(account, str) and account:
                        details["account_key"] = hashlib.sha256(account.encode()).hexdigest()
                    if isinstance(meta.get("model_provider"), str):
                        details["provider"] = meta["model_provider"]
                    if _is_abs_project_path(meta.get("cwd")):
                        details["proj"] = meta["cwd"]
                parent_id = meta.get("forked_from_id") or meta.get("parent_thread_id")
                if not parent_id:
                    source = meta.get("source") or {}
                    subagent = source.get("subagent") if isinstance(source, dict) else None
                    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
                    if isinstance(spawn, dict):
                        parent_id = spawn.get("parent_thread_id")
                # 分页续页（history_mode=paginated）用 history_base 标明接在哪一页之后。
                history_base = meta.get("history_base")
                if not isinstance(history_base, dict) or not history_base:
                    history_base = None
                return meta.get("id") or meta.get("session_id"), parent_id, history_base
    except OSError:
        pass
    return None, None, None


def _codex_rollout_files():
    roots = [CODEX_DIR, CODEX_ARCHIVED_DIR]
    files = []
    seen = set()
    for root in roots:
        paths = glob.glob(os.path.join(root, "**", "rollout-*.jsonl"), recursive=True)
        # Codex Desktop compacts old rollouts to zstd ('legacy_to_paginated_v1').
        paths += glob.glob(os.path.join(root, "**", "rollout-*.jsonl.zst"), recursive=True)
        for path in sorted(paths):
            real = _realpath_in_dir(path)
            key = os.path.normcase(real)
            if key not in seen and os.path.isfile(real):
                seen.add(key)
                files.append(real)
    return files


_CODEX_UNKNOWN = object()


def _codex_page_key(path, entry):
    """同一会话里「这是哪一页」。

    Codex Desktop 会把一个长会话分页写成多个文件，续页的 session_meta 带
    history_base（接在第几条之后）。同一页的镜像（sessions/ 与 archived_sessions/
    各一份）history_base 相同；不同续页各不相同；第一页没有 history_base。
    早先缓存的条目没存这个字段，用到时再读一次文件头补上。
    """
    if "history_base" not in entry:
        entry["history_base"] = _codex_session_meta(path)[2]
    base = entry.get("history_base")
    return json.dumps(base, sort_keys=True) if isinstance(base, dict) else None


def _codex_canonical_file_cache(file_cache):
    """Keep resumed segments; discard only copies covered by another segment.

    有 response_ids 的文件按 id 覆盖去重；没有 id 的旧式文件无法逐条比对，
    同一会话、同一页只留最完整的一份。续页各是一页，不会被当成前一页的副本丢掉。
    """
    canonical = {}
    groups = {}
    for path, entry in file_cache.items():
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id")
        key = ("session", str(sid)) if sid else ("rollout", os.path.basename(path))
        groups.setdefault(key, []).append((path, entry))
    def score(item):
        entry = item[1]
        events = entry.get("events") or []
        timestamps = [str(e[0]) for e in events if isinstance(e, list) and e]
        return (int(entry.get("event_count", len(events)) or 0),
                str(entry.get("last_event_ts") or max(timestamps, default="")),
                int(entry.get("parsed_size", 0) or 0))
    for copies in groups.values():
        covered = set()
        legacy_pages = set()
        # 只有同一会话里有两个以上无 id 的文件时才需要分页，平常不碰文件。
        paged = sum(1 for _, entry in copies if not entry.get("response_ids")) > 1
        for path, entry in sorted(copies, key=score, reverse=True):
            ids = set(entry.get("response_ids") or [])
            if ids:
                if ids <= covered:
                    continue
                covered.update(ids)
            else:
                page = _codex_page_key(path, entry) if paged else None
                if page in legacy_pages:
                    continue
                legacy_pages.add(page)
            canonical[path] = entry
    return canonical


_CODEX_PERF_VERSION = 3
_CODEX_PERF_BACKFILL_DAYS = 7
_CODEX_PERF_BACKFILL_BYTES = 120 * 1024 * 1024


def _codex_perf_backfill_targets(file_cache, paths, now=None):
    now = _time.time() if now is None else now
    candidates = []
    for path in paths:
        entry = file_cache.get(path)
        if not isinstance(entry, dict) or entry.get("perf_v") == _CODEX_PERF_VERSION:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        if now - st.st_mtime <= _CODEX_PERF_BACKFILL_DAYS * 86400:
            candidates.append((st.st_mtime, st.st_size, path))
    targets, budget = set(), _CODEX_PERF_BACKFILL_BYTES
    for _mtime, size, path in sorted(candidates, reverse=True):
        if targets and size > budget:
            break
        targets.add(path)   # 第一个文件再大也补，否则超大会话永远轮不到
        budget -= size
    return targets


def scan_codex(cache):
    ledger_touch("codex")
    fc = cache.setdefault("codex", {})
    rollout_files = _codex_rollout_files()

    stale = set(fc.keys())
    dedupe_paths = set()
    next_checkpoint = _time.monotonic() + _CODEX_SCAN_CHECKPOINT_INTERVAL
    perf_backfill = _codex_perf_backfill_targets(fc, rollout_files)

    for f in rollout_files:
        stale.discard(f)
        st = os.stat(f)
        size = st.st_size
        is_zst = f.endswith(".zst")
        sig = f"{st.st_mtime_ns}:{size}"
        entry = fc.get(f)
        previous_event_cache_size = (
            entry.get("event_cache_size") if isinstance(entry, dict) else None
        )
        event_cache_ready = _codex_event_cache_ready(f, entry, repair_short=True)
        if (event_cache_ready and isinstance(entry, dict)
                and entry.get("event_cache_size") != previous_event_cache_size):
            cache["_dirty"] = True
        if (not entry or entry.get("sig") != sig
                or entry.get("parser_version") != _CODEX_PARSER_VERSION
                or entry.get("accounting_version") != _CODEX_ACCOUNTING_VERSION
                or not event_cache_ready or f in perf_backfill):
            # Compressed rollouts are immutable snapshots: always parse them whole
            # (offsets would refer to compressed bytes, not records).
            complete_offset = None if is_zst else _codex_complete_offset(f, size)
            file_id = f"{st.st_dev}:{st.st_ino}"
            append_from = None
            if (isinstance(entry, dict) and f not in perf_backfill and not is_zst
                    and entry.get("parser_version") == _CODEX_PARSER_VERSION
                    and entry.get("accounting_version") == _CODEX_ACCOUNTING_VERSION):
                old_offset = int(entry.get("parsed_size", 0) or 0)
                if (entry.get("file_id") == file_id and old_offset <= complete_offset
                        and entry.get("parsed_guard") == _codex_offset_guard(f, old_offset)
                        and event_cache_ready):
                    append_from = old_offset

            if append_from is None:
                events = []
                session_details = {}
                session_id, forked_from_id, history_base = _codex_session_meta(f, details=session_details)
                file_limits = None; file_limits_ts = None; file_plan = None
                quota_readings = {}
                quota_history = {}
                quota_points = {}
                weekly_pairs = {}
                file_g_limits = None; file_g_ts = None; file_g_plan = None
                file_r_limits = None; file_r_ts = None
                file_last_total = None
                prev_total_key = None
                file_model = None
                thread_tier = active_turn = None
                turn_contexts = {}
                waiting_turns = set()
                response_ids = set()
                pending_responses = []
                last_legacy_snapshot = None
                perf_trigger = perf_first = perf_turn = None
                parse_start = 0
            else:
                events = []
                session_id = entry.get("session_id")
                forked_from_id = entry.get("forked_from_id")
                session_details = {key: entry[key] for key in ("account_key", "provider", "proj") if key in entry}
                # 老缓存没有这个键时保持「未知」，由 _codex_page_key 按需补读。
                history_base = entry.get("history_base", _CODEX_UNKNOWN)
                file_limits = entry.get("limits"); file_limits_ts = entry.get("limits_ts")
                quota_readings = dict(entry.get("quota_readings") or {})
                quota_history = dict(entry.get("quota_history") or {})
                quota_points = dict(entry.get("quota_points") or {})
                weekly_pairs = dict(entry.get("weekly_pairs") or {})
                file_plan = entry.get("plan")
                file_g_limits = entry.get("g_limits"); file_g_ts = entry.get("g_ts")
                file_g_plan = entry.get("g_plan")
                file_r_limits = entry.get("reserve_limits"); file_r_ts = entry.get("reserve_limits_ts")
                file_last_total = entry.get("last_total")
                previous = entry.get("prev_total_key")
                prev_total_key = tuple(previous) if isinstance(previous, (list, tuple)) else None
                file_model = entry.get("active_model")
                thread_tier = entry.get("thread_tier")
                active_turn = entry.get("active_turn")
                turn_contexts = dict(entry.get("turn_contexts") or {})
                waiting_turns = set(entry.get("waiting_turns") or [])
                response_ids = set(entry.get("response_ids") or [])
                pending_responses = list(entry.get("pending_responses") or [])
                last_legacy_snapshot = entry.get("last_legacy_snapshot")
                perf_trigger, perf_first, perf_turn = (list(entry.get("perf_state") or []) + [None] * 3)[:3]
                parse_start = append_from

            turn_ttft = dict(entry.get("turn_ttft_ms", {})) if append_from is not None else {}
            late_contexts = {}
            try:
                for record_kind, record in _iter_codex_usage_records(
                        f, start_offset=parse_start, end_offset=complete_offset, include_context=True):
                    if record_kind == "model":
                        file_model = record
                        continue
                    if record_kind == "turn_end":
                        active_turn = None
                        file_model = None
                        continue
                    if record_kind == "context":
                        active_turn = record.get("turn_id") or active_turn
                        file_model = record.get("model")
                        turn_contexts[active_turn or ""] = {
                            "model": file_model, "effort": record.get("effort"),
                            "requested": record.get("service_tier") or thread_tier,
                            "explicit_tier": bool(record.get("service_tier")),
                        }
                        if active_turn in waiting_turns:
                            waiting_turns.remove(active_turn)
                            late_contexts[active_turn] = turn_contexts[active_turn].copy()
                        continue
                    if record_kind == "trigger":
                        # 工具结果 / 用户消息写入：下一个请求从这一刻开始
                        trigger_ts = parse_ts(record)
                        if trigger_ts:
                            perf_trigger = int(trigger_ts.timestamp() * 1000)
                            perf_first = None
                            perf_turn = active_turn
                        continue
                    if record_kind == "item":
                        # 模型开始输出思考或回复；一个请求取最早的那一刻作为首字时间
                        if (perf_trigger is None or record >= perf_trigger) and (
                                perf_first is None or record < perf_first):
                            perf_first = record
                            perf_turn = perf_turn or active_turn
                        continue
                    try:
                        o = json.loads(record.decode("utf-8", errors="ignore"))
                    except Exception:
                        continue
                    ts = parse_ts(o.get("timestamp", ""))
                    if not ts:
                        continue
                    payload = o.get("payload") or {}
                    if payload.get("type") == "task_complete":
                        turn = payload.get("turn_id")
                        ms = payload.get("time_to_first_token_ms")
                        duration = payload.get("duration_ms")
                        if (isinstance(turn, str) and turn and type(ms) is int and 0 <= ms < 2**63
                                and (duration is None or (type(duration) is int and ms <= duration))):
                            turn_ttft[turn] = ms
                        active_turn = file_model = None
                        continue
                    if payload.get("type") == "thread_settings_applied":
                        if not payload.get("thread_id") or payload["thread_id"] == session_id:
                            settings = payload.get("thread_settings") or {}
                            if isinstance(settings, dict):
                                tier = settings.get("service_tier")
                                thread_tier = tier if isinstance(tier, str) and tier else None
                                if active_turn is not None:
                                    active = turn_contexts.setdefault(active_turn, {})
                                    if not active.get("explicit_tier"):
                                        active["requested"] = thread_tier
                                    for key, field in (("model", "model"), ("effort", "reasoning_effort")):
                                        if not active.get(key) and isinstance(settings.get(field), str):
                                            active[key] = settings[field]
                        continue
                    if payload.get("type") == "task_started":
                        raw_turn = payload.get("turn_id")
                        if turn_contexts:
                            file_model = None
                        active_turn = raw_turn if isinstance(raw_turn, str) else None
                        turn_contexts[active_turn or ""] = {"requested": thread_tier}
                        pending_responses = []
                        last_legacy_snapshot = None
                        perf_trigger = int(ts.timestamp() * 1000)
                        perf_first = None
                        perf_turn = active_turn
                        continue
                    is_response = o.get("type") == "token_usage_record"
                    response_id = None
                    actual_tier = None
                    response_model = None
                    if is_response:
                        response = payload.get("response") or {}
                        if isinstance(payload.get("model"), str):
                            response_model = payload["model"]
                        actual_tier = payload.get("actual_service_tier")
                        if isinstance(response, dict):
                            actual_tier = actual_tier or response.get("service_tier")
                            if isinstance(response.get("model"), str):
                                response_model = response["model"]
                        if not isinstance(actual_tier, str) or actual_tier == "auto":
                            actual_tier = None
                        usage = payload.get("usage") or {}
                        if not isinstance(usage, dict):
                            continue
                        # Persist the mirror across incremental scans split between the
                        # authoritative record and its legacy token_count notification.
                        response_usage = [usage.get(k, 0) or 0 for k in (
                            "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")]
                        raw_id = payload.get("response_id")
                        response_id = hashlib.sha256(str(raw_id).encode()).hexdigest() if raw_id else None
                        if response_id and response_id in response_ids:
                            continue
                        if response_id:
                            response_ids.add(response_id)
                        response_total = payload.get("thread_token_usage") or {}
                        snapshot_key = [response_total.get(k, 0) or 0 for k in (
                            "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")] + response_usage
                        if response_total and snapshot_key == last_legacy_snapshot:
                            # Attach identity to the legacy event already counted, so
                            # overlapping runtime segments can deduplicate it too.
                            prior_events = events
                            if not prior_events and append_from is not None:
                                prior_events = list(_iter_codex_cached_events(f))
                            if prior_events and list(prior_events[-1][2:10]) == snapshot_key:
                                prior = prior_events[-1]
                                prior[12] = response_id or prior[12]
                                if actual_tier:
                                    prior[18] = actual_tier
                                if response_model and not _codex_is_reserve_model(prior[11]):
                                    prior[11] = _model_identity_id(response_model) or prior[11]
                                    prior[10] = 0.0
                                    dedupe_paths.add(f)
                                if prior_events is not events:
                                    entry["event_cache_size"] = _codex_write_event_cache(f, prior_events)
                                    dedupe_paths.add(f)
                            last_legacy_snapshot = None
                            continue  # Legacy-first dual write, already counted.
                        pending_responses.append(response_usage)
                        owner = payload.get("thread_id") or payload.get("session_id")
                        if owner and session_id and owner != session_id:
                            continue  # A fork copied a parent's response and its mirror.
                        info = {"last_token_usage": usage,
                                "total_token_usage": payload.get("thread_token_usage") or {}}
                    else:
                        info = payload.get("info") or {}
                    last = info.get("last_token_usage") or {}
                    total = info.get("total_token_usage") or {}
                    total_key = None
                    duplicate_total = False
                    if total:
                        total_key = (total.get("input_tokens", 0) or 0,
                                     total.get("cached_input_tokens", 0) or 0,
                                     total.get("output_tokens", 0) or 0,
                                     total.get("reasoning_output_tokens", 0) or 0)
                        duplicate_total = not is_response and total_key == prev_total_key
                        prev_total_key = total_key
                        file_last_total = total
                    if not is_response and last:
                        mirror = [last.get(k, 0) or 0 for k in (
                            "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")]
                        last_legacy_snapshot = list(total_key or (None,) * 4) + mirror
                        if mirror in pending_responses:
                            duplicate_total = True
                            pending_responses.remove(mirror)
                            if _codex_is_reserve_limits(payload.get("rate_limits")):
                                if _codex_backfill_reserve_mirror(f, events, entry, mirror):
                                    dedupe_paths.add(f)
                    rl = (o.get("payload") or {}).get("rate_limits")
                    if ts and rl:
                        ts_iso = ts.isoformat()
                        observed = list(_quota_readings(rl, ts.timestamp()))
                        _remember_weekly_pair(weekly_pairs, observed)
                        for window, reading in observed:
                            if _reading_rank(reading) >= _reading_rank(quota_readings.get(window)):
                                quota_readings[window] = reading
                            _remember_quota_sample(quota_history, window, reading, "rollout",
                                                        allow_zero=bool(last.get("input_tokens") or last.get("output_tokens")))
                            if _reading_rank(reading)[0] and reading["observed_at"] < reading["resets_at"]:
                                key = f"{window}:{reading['resets_at']}"
                                quota_points.setdefault(key, []).append(
                                    [reading["observed_at"], reading["used_percent"], reading["plan"]])
                        if file_g_ts is None or ts_iso > file_g_ts:
                            file_g_ts = ts_iso
                            file_g_limits = rl
                            file_g_plan = rl.get("plan_type")
                        if rl.get("limit_id") == "codex" and (file_limits_ts is None or ts_iso > file_limits_ts):
                            file_limits_ts = ts_iso
                            file_limits = rl
                            file_plan = rl.get("plan_type")
                        # Reserve 是第二缸油:额度独立展示,不混入主额度读数。
                        if _codex_is_reserve_limits(rl) and (file_r_ts is None or ts_iso > file_r_ts):
                            file_r_ts = ts_iso
                            file_r_limits = rl
                    # Codex may emit the same cumulative snapshot twice; in that case
                    # last_token_usage is repeated too, so counting it again overstates usage.
                    if ts and last and not duplicate_total:
                        dk = ts.astimezone().date().isoformat()
                        li = last.get("input_tokens", 0) or 0
                        lc = last.get("cached_input_tokens", 0) or 0
                        lo = last.get("output_tokens", 0) or 0
                        lr = last.get("reasoning_output_tokens", 0) or 0
                        # 无模型字段(老版本 CLI 日志/截断会话)标为 unknown,不冒充 gpt-5.5;
                        # 计费仍按 gpt-5.5 保守估算(下行 price_model 兜底)
                        raw_turn = payload.get("turn_id")
                        turn_id = raw_turn if isinstance(raw_turn, str) and raw_turn else active_turn
                        context = turn_contexts.get(turn_id or "", {})
                        current_model = file_model if active_turn == turn_id else None
                        model = _model_identity_id(response_model or context.get("model") or current_model) or "unknown"
                        # 同一文件可先走主额度后切 Reserve:事件级额度优先于文件级模型。
                        if _codex_is_reserve_limits(rl):
                            model = _CODEX_RESERVE_MODEL
                        cost = 0.0
                        totals = total_key if total_key is not None else (None, None, None, None)
                        # 这个请求的计时：有首字时间就算纯生成（并给出首字延迟），否则算端到端
                        gen = ttft = None
                        includes_wait = False
                        if turn_id == (perf_turn or active_turn):
                            end_ms = ts.timestamp() * 1000
                            if perf_first is not None and end_ms > perf_first:
                                gen = round((end_ms - perf_first) / 1000, 3)
                                if perf_trigger is not None and perf_first >= perf_trigger:
                                    ttft = round((perf_first - perf_trigger) / 1000, 3)
                            elif perf_trigger is not None and end_ms > perf_trigger:
                                gen = round((end_ms - perf_trigger) / 1000, 3)
                                includes_wait = True
                            if li or lc or lo or lr:
                                perf_trigger = perf_first = perf_turn = None
                        # timestamp, local day, cumulative usage, incremental usage, cost,
                        # model, response id, generation seconds, TTFT, turn, effort, requested and served tier, wait flag
                        if li or lc or lo or lr:
                            if turn_id and "model" not in context:
                                waiting_turns.add(turn_id)
                            known = [name for name in ("input_tokens", "cached_input_tokens",
                                                       "output_tokens", "reasoning_output_tokens")
                                     if type(last.get(name)) is int and last[name] >= 0]
                            events.append([ts.isoformat(), dk, *totals, li, lc, lo, lr, cost, model,
                                           response_id, gen, ttft, turn_id, context.get("effort"),
                                           context.get("requested"), actual_tier, includes_wait, known])
            except OSError:
                raise
            if late_contexts:
                # Compaction usage may precede the turn_context, even across incremental scans.
                _codex_fill_turn_context(events, late_contexts)
                if append_from is not None and late_contexts.keys() & set(entry.get("waiting_turns") or []):
                    prior_events = list(_iter_codex_cached_events(f))
                    _codex_fill_turn_context(prior_events, late_contexts)
                    entry["event_cache_size"] = _codex_write_event_cache(f, prior_events)
                    dedupe_paths.add(f)

            if append_from is None:
                event_cache_size = _codex_write_event_cache(f, events)
                metadata = _codex_event_metadata(events)
                deduped_days = {}
                drop_count = 0
                dedupe_open = True
                was_canonical = False
                dedupe_paths.add(f)
            else:
                event_cache_size = _codex_append_event_cache(
                    f, events, int(entry.get("event_cache_size", 0) or 0))
                metadata = {
                    "event_count": int(entry.get("event_count", 0) or 0) + len(events),
                    "first_keys": entry.get("first_keys") or [],
                    "first_event_ts": entry.get("first_event_ts"),
                    "last_event_ts": (
                        str(events[-1][0]) if events else entry.get("last_event_ts")
                    ),
                }
                if len(metadata["first_keys"]) < 2 and metadata["event_count"]:
                    prefix_events = list(_iter_codex_cached_events(f, limit=2))
                    prefix_metadata = _codex_event_metadata(prefix_events)
                    metadata["first_keys"] = prefix_metadata["first_keys"]
                    metadata["first_event_ts"] = prefix_metadata["first_event_ts"]
                deduped_days = entry.get("deduped_days")
                if not isinstance(deduped_days, dict):
                    deduped_days = dict(entry.get("days") or {})
                drop_count = int(entry.get("drop_count", 0) or 0)
                dedupe_open = bool(entry.get("dedupe_open"))
                was_canonical = bool(entry.get("canonical"))
                if dedupe_open:
                    dedupe_paths.add(f)
                else:
                    for event in events:
                        _codex_add_event(deduped_days, event)

            fc[f] = {
                **session_details,
                "sig": sig, "days": entry.get("days", {}) if isinstance(entry, dict) else {},
                "deduped_days": deduped_days,
                "session_id": session_id, "forked_from_id": forked_from_id,
                "limits": file_limits, "limits_ts": file_limits_ts, "plan": file_plan,
                "quota_readings": quota_readings,
                "quota_history": quota_history,
                "quota_points": quota_points,
                "weekly_pairs": weekly_pairs,
                "g_limits": file_g_limits, "g_ts": file_g_ts, "g_plan": file_g_plan,
                "reserve_limits": file_r_limits, "reserve_limits_ts": file_r_ts,
                "last_total": file_last_total, "prev_total_key": prev_total_key,
                "active_model": file_model, "parser_version": _CODEX_PARSER_VERSION,
                "thread_tier": thread_tier, "active_turn": active_turn, "turn_contexts": turn_contexts,
                "turn_ttft_ms": turn_ttft,
                "waiting_turns": sorted(waiting_turns),
                "accounting_version": _CODEX_ACCOUNTING_VERSION,
                "response_ids": sorted(response_ids), "pending_responses": pending_responses,
                "last_legacy_snapshot": last_legacy_snapshot,
                "perf_state": [perf_trigger, perf_first, perf_turn],
                # 整份解析过的才带全了计时；只续读过新增部分的，旧事件还没有
                "perf_v": (_CODEX_PERF_VERSION if append_from is None
                           else (entry.get("perf_v") if isinstance(entry, dict) else None)),
                "file_id": file_id, "parsed_size": complete_offset,
                "parsed_guard": (None if complete_offset is None
                                 else _codex_offset_guard(f, complete_offset)),
                "event_cache_size": event_cache_size,
                "event_count": metadata["event_count"],
                "first_keys": metadata["first_keys"],
                "first_event_ts": metadata["first_event_ts"],
                "last_event_ts": metadata["last_event_ts"],
                "drop_count": drop_count, "dedupe_open": dedupe_open,
                "canonical": was_canonical,
                "dedupe_peers": entry.get("dedupe_peers") if isinstance(entry, dict) else None,
            }
            if history_base is not _CODEX_UNKNOWN:
                fc[f]["history_base"] = history_base
            cache["_dirty"] = True
            if _time.monotonic() >= next_checkpoint:
                _save_scan_cache(cache)
                next_checkpoint = _time.monotonic() + _CODEX_SCAN_CHECKPOINT_INTERVAL

    for p in stale:
        fc.pop(p, None)
        _codex_remove_event_cache(p)
        cache["_dirty"] = True

    linked_paths = _codex_link_segment_mirrors(fc)
    if linked_paths:
        dedupe_paths.update(linked_paths)
    # 项目路径按需补齐,让 Codex 参与项目足迹与回顾页。没读到也写空串占位,
    # 免得每轮扫描都为同一批读不出 cwd 的会话重复开文件。
    horizon = (datetime.now() - timedelta(days=_CODEX_PROJECT_BACKFILL_DAYS)).isoformat()
    pending, skipped = [], []
    for f, entry in fc.items():
        if not isinstance(entry, dict) or "proj" in entry:
            continue
        stamp = str(entry.get("last_event_ts") or "")
        (pending if stamp >= horizon else skipped).append((stamp, f, entry))
    if pending or skipped:
        # 窗口外的直接占位，不开文件；窗口内的最近活跃优先，按轮次上限分摊。
        for _, _f, entry in skipped:
            entry["proj"] = ""
        pending.sort(reverse=True)
        for _, f, entry in pending[:_CODEX_PROJECT_BACKFILL_PER_SCAN]:
            entry["proj"] = _codex_session_cwd(f) or ""
        cache["_dirty"] = True

    # A session can briefly exist in active and archived directories together.
    # Select the more complete copy before applying fork/replay deduplication.
    canonical_fc = _codex_canonical_file_cache(fc)
    for f, entry in fc.items():
        is_canonical = f in canonical_fc
        if is_canonical and not entry.get("canonical"):
            dedupe_paths.add(f)
        if entry.get("canonical") != is_canonical:
            entry["canonical"] = is_canonical
            cache["_dirty"] = True

    # Different runtime segments can overlap responses while sharing a thread ID.
    # Rebuild these groups together so a warm scan cannot retain a stale duplicate.
    session_groups = {}
    for path, entry in canonical_fc.items():
        session_groups.setdefault(entry.get("session_id") or path, []).append(path)
    shared_seen = {}
    for sid, paths in session_groups.items():
        peers = sorted(paths)
        for path in paths:
            entry = canonical_fc[path]
            if entry.get("dedupe_peers") != peers:
                entry["dedupe_peers"] = peers
                dedupe_paths.add(path)
                cache["_dirty"] = True
        if len(paths) > 1:
            seen = set()
            for path in paths:
                shared_seen[path] = seen
                dedupe_paths.add(path)

    for f in sorted(dedupe_paths):
        entry = canonical_fc.get(f)
        if entry is None:
            continue
        try:
            drop_count, dedupe_open = _codex_cached_drop_count(f, entry, canonical_fc)
            deduped_days = _codex_days_from_cached_events(
                f, start_index=drop_count, event_count=entry.get("event_count"),
                seen_responses=shared_seen.get(f))
        except OSError:
            _codex_clear_event_cache(fc)
            cache["_dirty"] = True
            raise
        if (entry.get("drop_count") != drop_count or
                entry.get("dedupe_open") != dedupe_open or
                entry.get("deduped_days") != deduped_days):
            entry["drop_count"] = drop_count
            entry["dedupe_open"] = dedupe_open
            entry["deduped_days"] = deduped_days
            cache["_dirty"] = True

    for f, entry in fc.items():
        days = entry.get("deduped_days", {}) if f in canonical_fc else {}
        if entry.get("days") != days:
            entry["days"] = days
            cache["_dirty"] = True

    live_days, live_reserve_days, main_sources, reserve_sources = _codex_split_sources(canonical_fc)
    _codex_migrate_mixed_ledger(main_sources, reserve_sources)

    ledger_reconcile("codex", live_days, main_sources)
    ledger_reconcile(
        "codex_reserve", live_reserve_days, reserve_sources)


def _quota_plan_id(value):
    plan = value.strip().lower() if isinstance(value, str) else ""
    return plan if plan and plan != "unknown" else None


def _quota_plan(value):
    plan = _quota_plan_id(value)
    return "pro" if plan and plan.startswith("pro") else plan


def _quota_readings(limits, observed):
    reserve = _codex_is_reserve_limits(limits)
    if not isinstance(limits, dict) or not reserve and (
            limits.get("limit_id") not in (None, "codex")
            or limits.get("limit_id") is None and limits.get("limit_name")):
        return
    for name, legacy_minutes in (("primary", 300), ("secondary", 10080)):
        slot = limits.get(name)
        if not isinstance(slot, dict) or not slot:
            continue
        minutes = slot.get("window_minutes")
        reason = None
        if minutes is None:
            minutes = legacy_minutes
            reason = "日志缺少窗口时长，按额度槽位估算"
        if type(minutes) not in (int, float) or minutes not in (300, 10080):
            continue
        used = slot.get("used_percent")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            used = None
        reset = slot.get("resets_at")
        if type(reset) not in (int, float) or not 0 < reset <= 253402300799:
            reset = None
        start = int(reset) - int(minutes) * 60 if reset is not None else None
        if slot.get("estimated_reset"):
            note = "重置时间按官方剩余秒数估算"
            reason = f"{reason}。{note}" if reason else note
        window = "week" if minutes == 10080 else "5h"
        yield ("reserve_" if reserve else "") + window, {
            "used_percent": used, "resets_at": int(reset) if reset is not None else None,
            "start_at": start, "observed_at": observed, "estimate_reason": reason,
            "plan": limits.get("plan_type") if isinstance(limits.get("plan_type"), str) else None,
        }


def _reading_rank(reading):
    if not reading:
        return (False, -1)
    start = reading["start_at"]
    complete = reading["used_percent"] is not None and start is not None and start <= reading["observed_at"]
    return complete, reading["observed_at"]


def _remember_weekly_pair(pairs, observed):
    # Only one original limits payload establishes that the two windows were reported together.
    slots = dict(observed)
    for window, week in observed:
        if (not window.endswith("week") or _quota_plan_id(week["plan"]) or week["estimate_reason"]
                or not _reading_rank(week)[0] or not 0 < week["observed_at"] < week["resets_at"]):
            continue
        short = slots.get(window.replace("week", "5h"))
        if not short or short["estimate_reason"] or not _reading_rank(short)[0]:
            continue
        anchor = f"{window}:{week['resets_at']}"
        pairs.setdefault(anchor, []).append([week["observed_at"], week["used_percent"],
                                             short["resets_at"], short["used_percent"]])


def _weekly_pair_evidence(source, anchors, now):
    pairs = sorted({tuple(p) for key in anchors for p in source.get(key, ()) if p[0] <= now})
    margin = _QUOTA_ANCHOR_JITTER
    for i, pair in enumerate(pairs):
        stamp, used, reset, _ = pair
        if stamp < reset:
            yield pair
        elif i and i + 1 < len(pairs) and stamp - reset <= margin:
            # At rollover, require valid paired reports on both sides from this same source.
            before, after = pairs[i - 1], pairs[i + 1]
            if (stamp - margin <= before[0] < reset <= stamp < after[0] <= stamp + margin
                    and before[0] < before[2] <= stamp and after[0] < after[2]
                    and abs(after[2] - 300 * 60 - stamp) <= margin
                    and before[1] <= used <= after[1] and used in (before[1], after[1])):
                yield pair


def _remember_quota_sample(samples, window, reading, source, allow_zero=False):
    start, end = reading["start_at"], reading["resets_at"]
    observed, used = reading["observed_at"], reading["used_percent"]
    if start is None or used is None or not start <= observed < end:
        return
    key = f"{window}:{end}"
    previous = samples.get(key)
    # An idle API can report a moving reset until the window starts accruing usage.
    if not used and not (previous or allow_zero):
        return
    first = reading.get("first_at", observed)
    sample = dict(reading, window=window, source=source, first_at=first)
    if previous:
        first = min(first, previous["first_at"])
        if (previous["observed_at"], previous["source"] == "api") > (observed, source == "api"):
            sample = dict(previous)
        sample["first_at"] = first
    samples[key] = sample


_QUOTA_WINDOWS = ("week", "5h", "reserve_week", "reserve_5h")


def _quota_cycles(readings, account, saved, now):
    cycles = []
    for window in _QUOTA_WINDOWS:
        samples = [(owner, row) for owner in {"", account}
                   for row in readings.get(owner, {}).values()
                   if row["window"] == window and row["observed_at"] <= now]
        clusters = []
        for owner, sample in sorted(samples, key=lambda item: item[1]["resets_at"]):
            reset = sample["resets_at"]
            if not clusters:
                clusters.append([])
                latest = sample["observed_at"]
            else:
                previous_reset = clusters[-1][-1][1]["resets_at"]
                drift = reset - previous_reset
                # Staggered rollout writes can shift the same reset by minutes. Overlapping
                # observations distinguish these from short, consecutively observed windows.
                overlaps_readings = sample["first_at"] <= latest
                cluster_drift = reset - clusters[-1][0][1]["resets_at"]
                if cluster_drift > 900 or (drift > _QUOTA_ANCHOR_JITTER and not overlaps_readings):
                    clusters.append([])
                    latest = sample["observed_at"]
                else:
                    latest = max(latest, sample["observed_at"])
            clusters[-1].append((owner, sample))

        rows = []
        previous = [row for row in saved.values() if row["window"] == window]
        for cluster in clusters:
            owner, sample = max(cluster, key=lambda item: (bool(item[0]), item[1]["observed_at"],
                                                          item[1]["source"] == "api"))
            lo, hi = cluster[0][1]["resets_at"], cluster[-1][1]["resets_at"]
            # 零用量时重置时间可能随采样移动，不把漂移的读数切成多个虚假周期。
            if hi - lo > _QUOTA_ANCHOR_JITTER and not any(r["used_percent"] for _, r in cluster):
                continue
            old = next((row for row in previous if lo <= row["resets_at"] <= hi), None)
            rows.append(dict(sample, id=old["id"] if old else f"{window}:{lo}", end_at=sample["resets_at"],
                             account_verified=bool(owner), reset_drift=hi - lo,
                             anchors=[f"{window}:{r['resets_at']}" for who, r in cluster if who == account],
                             reanchored=False, overlap=False))

        for row, following in zip(rows, rows[1:]):
            next_start = following["start_at"]
            if next_start >= row["end_at"]:
                continue
            if row["observed_at"] < next_start:
                row.update(end_at=next_start, reanchored=True)
            else:
                row["overlap"] = following["overlap"] = True
        for earlier, row in zip(rows, rows[1:]):
            row["gap_before"] = max(row["start_at"] - earlier["end_at"], 0)
        cycles.extend(rows)
    return cycles


def _quota_cycle_activity(cache, cycles, official, account, now):
    activity = {row["id"]: {} for row in cycles}
    if not activity:
        return activity
    spans = []
    for window in _QUOTA_WINDOWS:
        rows = [row for row in cycles if row["window"] == window]
        if rows:
            spans.append((window.startswith("reserve_"), rows, [row["start_at"] for row in rows]))

    source_ids = {}
    feedback = _codex_feedback_tiers()
    for path, entry, event in _iter_codex_accounted_events(cache):
        owner = entry.get("account_key") or ""
        model = event[11] if len(event) > 11 else None
        if (owner not in ("", account)
                or entry.get("provider") and entry["provider"] not in official):
            continue
        ts = parse_ts(event[0])
        tokens = int(event[6] or 0) + int(event[8] or 0)
        if ts is None or tokens <= 0:
            continue
        stamp = ts.timestamp()
        if stamp > now:
            continue
        if path not in source_ids:
            identity = json.dumps([entry.get("session_id") or path, entry.get("history_base")], sort_keys=True)
            source_ids[path] = hashlib.sha256(identity.encode()).hexdigest()
        model = (model or "unknown").removeprefix("openai/")
        requested = feedback.get((entry.get("session_id") or os.path.basename(path), event[15]), event[17])
        tier = requested.lower() if isinstance(requested, str) else ""
        mode = "Fast" if tier in ("fast", "priority") else "标准" if tier in ("default", "standard") else None
        cached = None
        if "cached_input_tokens" in event[20] and "input_tokens" in event[20] and 0 <= event[7] <= event[6]:
            cached = event[7]
        for reserve, rows, starts in spans:
            if reserve != _codex_is_reserve_model(model):
                continue
            for index in range(bisect_right(starts, stamp) - 1, -1, -1):
                row = rows[index]
                if stamp >= row["resets_at"]:
                    break
                if stamp >= row["end_at"]:
                    continue
                source = activity[row["id"]].setdefault(source_ids[path], {
                    "models": Counter(), "paired": Counter(), "count": 0,
                    "first_at": stamp, "last_at": stamp, "cutoff": row["observed_at"], "unverified": 0,
                })
                source["models"][model] += tokens
                if stamp <= row["observed_at"]:
                    source["paired"][model] += tokens
                source["first_at"] = min(source["first_at"], stamp)
                source["last_at"] = max(source["last_at"], stamp)
                source["count"] += 1
                if not owner:
                    source["unverified"] += tokens
                else:
                    source.setdefault("usage", []).append([stamp, model, event[16], mode, event[6], event[8], cached])
    return activity


def _is_auto_review(model):
    return isinstance(model, str) and model.strip().lower().removeprefix("openai/") == "codex-auto-review"


def _retain_quota_sources(row, sources, saved):
    retained = partial = False
    observed = row["observed_at"]
    for key, old in saved.items():
        current = sources.get(key)
        if current and (current["count"] >= old["count"] and current["first_at"] <= old["first_at"]
                        and current["last_at"] >= old["last_at"]):
            continue
        if not row["start_at"] <= old["first_at"] <= old["last_at"] < row["end_at"]:
            partial |= any(not _is_auto_review(model) for model in old["models"])
            continue
        retained = True
        source = dict(old)
        source_partial = old.get("partial", False)
        if old["last_at"] <= observed:
            source.update(paired=source["models"], cutoff=observed)
        elif old["cutoff"] > observed:
            source.update(paired={}, cutoff=observed)
            source_partial = True
        elif old["cutoff"] < observed:
            source_partial = True
        if current and old["last_at"] < current["first_at"]:
            source.update(models=Counter(source["models"]) + Counter(current["models"]),
                          paired=Counter(source["paired"]) + Counter(current["paired"]),
                          usage=source.get("usage", []) + current.get("usage", []),
                          last_at=current["last_at"], count=source["count"] + current["count"],
                          unverified=source["unverified"] + current["unverified"], cutoff=observed)
        elif current:
            source_partial = True
        source["partial"] = source_partial
        partial |= source_partial and any(not _is_auto_review(model) for model in source["models"])
        sources[key] = source
    return retained, partial


def _quota_efficiency(row, points, sources, cycles=()):
    """Keep weekly deltas separate so their plan and effective dates survive aggregation."""
    weekly = row.get("window") in ("week", "reserve_week")
    if row["partial"] or not row["account_verified"] or row["unverified_tokens"]:
        return []
    lower, upper = row["start_at"], row.get("end_at", math.inf)
    if row["overlap"]:
        if not weekly or not cycles:
            return []
        # Only the intersection of the paired ranges can claim the same events twice.
        for other in cycles:
            if other["window"] != row["window"] or other["id"] == row["id"]:
                continue
            if other["start_at"] < row["start_at"]:
                lower = max(lower, other["observed_at"])
            else:
                upper = min(upper, other["start_at"])
    paired = [event for src in sources.values() for event in src.get("usage", [])
              if row["start_at"] <= event[0] <= row["observed_at"]]
    events = sorted((e for e in paired if not _is_auto_review(e[1])), key=lambda e: e[0])
    if "models" in row:
        excluded = sum(m["tokens"] for m in row["models"] if _is_auto_review(m["model"]))
    else:
        excluded = sum(e[4] + e[5] for e in paired if _is_auto_review(e[1]))
    if not events or sum(e[4] + e[5] for e in events) + excluded != row["tokens"]:
        return []
    readings = {}
    cycle_plan = _quota_plan(row["plan"])
    for stamp, used, raw in points:
        if not row["start_at"] <= stamp <= row["observed_at"]:
            continue
        if not weekly and _quota_plan(raw) not in (None, cycle_plan):
            return []
        plan = _quota_plan_id(raw) if weekly else cycle_plan
        if readings.setdefault(stamp, (used, plan)) != (used, plan):
            if not weekly:
                return []
            readings[stamp] = None
            row["conflict"] = True

    totals, peaks = {}, {}
    start = end = 0
    previous = baseline = None
    recovering = False
    for stamp, reading in sorted(readings.items()):
        if reading is None:
            recovering = True
            continue
        used, plan = reading
        while end < len(events) and events[end][0] <= stamp:
            end += 1
        peak = peaks.get(plan)
        if peak is None or plan != previous or used < peak or recovering:
            # Re-entering a plan cannot count a rebound from below its earlier peak.
            recovering = peak is not None and used < peak
            peaks[plan] = peak if recovering else used
            previous, baseline, start = plan, stamp, end
            continue
        if used == peak:
            continue
        batch = events[start:end]
        delta, since = used - peak, baseline
        start, peaks[plan], baseline = end, used, stamp
        if not batch or since < lower or stamp >= upper:
            continue
        first = batch[0]
        day = datetime.fromtimestamp(first[0]).date()
        if day != datetime.fromtimestamp(batch[-1][0]).date():
            continue
        model = first[1]
        if not model or model == "unknown" or any(e[1] != model or e[3] not in ("标准", "Fast") for e in batch):
            continue
        key = stamp if weekly else (day, model)
        item = totals.setdefault(key, dict(stamp=first[0], model=model, points=0, by_mode={}))
        if weekly:
            item.update(plan=plan, start_at=since, end_at=stamp)
        item["points"] += delta
        for _, _, _, mode, inp, out, cached in batch:
            usage = item["by_mode"].setdefault(mode, dict(tokens=0, input=0, read=0, cache_input=0))
            usage["tokens"] += inp + out
            usage["input"] += inp
            if cached is not None:
                usage["read"] += cached
                usage["cache_input"] += inp
    return list(totals.values())


def _infer_weekly_plus(rows, records, now):
    for window in ("week", "reserve_week"):
        candidates = [r for r in rows if r["window"] == window and r.get("plan_key")]
        if not candidates:
            continue
        # Bracket the unknown readings with official personal-plan evidence in this account and pool.
        known, readings = {}, {}
        personal = True
        for record in records.values():
            if record["window"] not in (window, window.replace("week", "5h")):
                continue
            for stamp, used, raw in record["points"]:
                if not 0 < stamp <= now:
                    continue
                if readings.setdefault((record["window"], stamp), used) != used:
                    known[stamp] = None
                plan = _quota_plan_id(raw)
                if not plan:
                    continue
                if plan not in ("plus", "prolite", "pro", "promax"):
                    personal = False
                if record["window"] == window or plan != "plus":
                    if known.setdefault(stamp, plan) != plan:
                        known[stamp] = None
        if not personal:
            continue
        stamps = sorted(known)
        for row in candidates:
            if row.get("conflict") or row["overlap"] or row["partial"] or row["unverified_tokens"]:
                continue
            record = records[row["id"]]
            missing = {(t, used) for t, used, raw in record["points"]
                       if row["start_at"] <= t <= row["observed_at"] and not _quota_plan_id(raw)}
            missing.difference_update((t, used) for t, used, raw in record["points"] if _quota_plan_id(raw))
            pairs = record.get("paired_5h", ())
            counts = Counter(p[0] for p in pairs)
            inferred = set()
            for stamp, used, _, _ in pairs:
                if counts[stamp] != 1 or (stamp, used) not in missing or stamp in known:
                    continue
                index = bisect_right(stamps, stamp)
                if 0 < index < len(stamps) and known[stamps[index - 1]] == known[stamps[index]] == "plus":
                    inferred.add(stamp)
            if not inferred:
                continue
            row["plus_evidence"] = {"latest": row["observed_at"] in inferred,
                                    "complete": len(inferred) == len(missing)}
            for sample in row["efficiency"]:
                if not sample["plan"] and sample["start_at"] in inferred and sample["end_at"] in inferred:
                    sample["inferred_plus"] = True


def build_quota_history(cache, now_epoch=None):
    """Persist official reset anchors and local per-source splits, independent of the scan cache."""
    now = _time.time() if now_epoch is None else now_epoch
    path = _state_path("codex_quota_history.json")
    try:
        with open(path, encoding="utf-8") as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        stored = {"v": 1, "readings": {}, "cycles": {}}
    if (not isinstance(stored, dict) or stored.get("v") != 1
            or not all(isinstance(stored.get(key), dict) for key in ("readings", "cycles"))):
        raise ValueError("Unsupported Codex quota history")

    readings = {owner: dict(samples) for owner, samples in stored["readings"].items()}
    series = {}
    pair_sources = {}
    config = _codex_config()
    official = config.get("official_providers", {"openai"})
    auth = _codex_auth_context(_load_json(CODEX_AUTH, {}))
    account = auth.get("account_key") if auth.get("account_id") else None
    for entry in (cache.get("codex") or {}).values():
        if entry.get("provider") and entry["provider"] not in official:
            continue
        owner = entry.get("account_key") or ""
        if owner:
            if entry.get("provider") in official and entry.get("weekly_pairs"):
                pair_sources.setdefault(owner, []).append(entry["weekly_pairs"])
            for anchor, samples in entry.get("quota_points", {}).items():
                series.setdefault((owner, anchor), []).extend(samples)
        for row in (entry.get("quota_history") or {}).values():
            if row["observed_at"] <= now:
                _remember_quota_sample(readings.setdefault(owner, {}), row["window"], row,
                                            "rollout", allow_zero=True)

    api = _load_json(CODEX_QUOTA_CACHE, {})
    stamp = api.get("fetched_at")
    if type(stamp) in (int, float) and 0 < stamp <= now:
        owner = api.get("account_key") or ""
        observed = list(_quota_readings(api.get("limits"), stamp))
        if owner and not _quota_plan_id(api.get("plan")):
            pairs = {}
            _remember_weekly_pair(pairs, observed)
            pair_sources.setdefault(owner, []).append(pairs)
        for window, row in observed:
            row["plan"] = row["plan"] or api.get("plan")
            _remember_quota_sample(readings.setdefault(owner, {}), window, row, "api")
            if owner and _reading_rank(row)[0] and stamp < row["resets_at"]:
                anchor = f"{window}:{row['resets_at']}"
                series.setdefault((owner, anchor), []).append([stamp, row["used_percent"], row["plan"]])
    if account is None:
        account = max((owner for owner in readings if owner),
                      key=lambda owner: max((r["observed_at"] for r in readings[owner].values()), default=0),
                      default="")

    saved = stored["cycles"].get(account, {})
    cycles = _quota_cycles(readings, account, saved, now)
    activity = _quota_cycle_activity(cache, cycles, official, account, now)
    records, output = {}, []
    for row in cycles:
        key = row["id"]
        sources = activity[key]
        previous = saved.get(key, {})
        retained, partial = _retain_quota_sources(row, sources, previous.get("sources", {}))
        points = {tuple(p) for p in previous.get("points", [])}
        anchors = row.pop("anchors")
        for anchor in anchors:
            points.update(tuple(p) for p in series.get((account, anchor), []) if p[0] <= now)
        if row["account_verified"]:
            points.add((row["observed_at"], row["used_percent"], row["plan"]))
        points = [list(p) for p in sorted(points, key=lambda p: (p[0], p[1], p[2] or ""))]
        models, paired = Counter(), Counter()
        unverified = 0
        for source in sources.values():
            models.update(source["models"])
            paired.update(source["paired"])
            if source["unverified"]:
                # A retained source can combine verified usage with unverified events.
                unmatched = Counter(source["models"])
                for event in source.get("usage", ()):
                    unmatched[event[1]] -= event[4] + event[5]
                if sum(unmatched.values()) == source["unverified"] and all(n >= 0 for n in unmatched.values()):
                    unverified += sum(n for model, n in unmatched.items() if not _is_auto_review(model))
                else:
                    unverified += source["unverified"]
        records[key] = {"id": key, "window": row["window"], "resets_at": row["resets_at"],
                        "sources": sources, "points": points}
        output.append(dict(row, tokens=sum(paired.values()) if sources else None,
                           window_tokens=sum(models.values()) if sources else None,
                           models=[{"model": model, "tokens": count} for model, count in paired.most_common()],
                           window_models=[{"model": model, "tokens": count} for model, count in models.most_common()],
                           unverified_tokens=unverified,
                           retained=retained, partial=partial))
        if row["window"] in ("week", "reserve_week"):
            # A matching official plan fills a blank without replacing either archived reading.
            identified = {(stamp, used) for stamp, used, raw in points if _quota_plan_id(raw)}
            points = [p for p in points if (p[0], p[1]) not in identified or _quota_plan_id(p[2])]
            if not _quota_plan_id(row["plan"]) and (row["observed_at"], row["used_percent"]) in identified:
                latest = {_quota_plan_id(raw) for stamp, used, raw in points
                          if stamp == row["observed_at"] and used == row["used_percent"]}
                if len(latest) == 1:
                    output[-1]["plan"] = latest.pop()
            plans = {_quota_plan_id(raw) or "" for stamp, _, raw in points
                     if row["start_at"] <= stamp <= row["observed_at"]}
            plans.add(_quota_plan_id(output[-1]["plan"]) or "")
            output[-1]["plans"] = sorted(plans)
            if row["account_verified"] and "" in plans:
                # The archived ID includes the pool and survives reset drift.
                output[-1]["plan_key"] = hashlib.sha256(f"{account}:{key}".encode()).hexdigest()
                pairs = {tuple(p) for p in previous.get("paired_5h", ())}
                for source in pair_sources.get(account, ()):
                    pairs.update(_weekly_pair_evidence(source, anchors, now))
                if pairs:
                    records[key]["paired_5h"] = [list(p) for p in sorted(pairs)]
        output[-1]["efficiency"] = _quota_efficiency(output[-1], points, sources, cycles)

    _infer_weekly_plus(output, records, now)
    saved_cycles = dict(stored["cycles"])
    saved_cycles[account] = records
    archive = {"v": 1, "readings": readings, "cycles": saved_cycles}
    if archive != stored:
        _atomic_write_json(path, archive)
    return sorted(output, key=lambda row: (row["window"], -row["end_at"]))


def _current_quota_samples(samples, account, series, now):
    # A switch back to the same plan must not revive a window from before the switch.
    latest = {False: {}, True: {}}

    def observe(window, stamp, raw):
        plan = _quota_plan(raw)
        if plan and 0 < stamp <= now:
            pool = latest[window.startswith("reserve_")]
            pool[plan] = max(stamp, pool.get(plan, 0))

    for name, row, owner, _ in samples:
        if owner == account and _reading_rank(row)[0] and row["observed_at"] < row["resets_at"]:
            observe(name, row["observed_at"], row.get("plan"))
    # Per-reset summaries can hide an intervening plan in the same cycle.
    for owner, window, points in series:
        if owner == account:
            for stamp, _, raw in points:
                observe(window, stamp, raw)

    current = {}
    for reserve, pool in latest.items():
        if pool:
            plan = max(pool, key=pool.get)
            cutoff = max((stamp for other, stamp in pool.items() if other != plan), default=0)
            current[reserve] = (plan, cutoff)

    for sample in samples:
        name, row, owner, _ = sample
        if owner not in (None, account):
            continue
        reserve = name.startswith("reserve_")
        if reserve in current:
            plan, cutoff = current[reserve]
            if owner != account or _quota_plan(row.get("plan")) != plan or row["observed_at"] <= cutoff:
                continue
        yield sample


def quota_windows(cache, now_epoch=None):
    """将本机主额度事件对齐到各官方窗口独立的采样与重置时间。"""
    rows = {
        name: {"window": name, "status": "missing", "used_percent": None,
               "observed_at": None, "start_at": None, "resets_at": None, "tokens": None,
               "estimated": False, "estimate_reason": None, "source": None}
        for name in ("5h", "week")
    }
    config = _codex_config()
    official = config.get("official_providers", {"openai"})
    if (config.get("model_provider") or "openai") not in official:
        return list(rows.values())

    auth = _codex_auth_context(_load_json(CODEX_AUTH, {}))
    account = auth.get("account_key") if auth.get("account_id") else None
    samples, series = [], []
    now = _time.time() if now_epoch is None else now_epoch
    for entry in (cache.get("codex") or {}).values():
        if entry.get("provider") and entry["provider"] not in official:
            continue
        owner = entry.get("account_key")
        for name, reading in (entry.get("quota_readings") or {}).items():
            samples.append((name, reading, owner, "rollout"))
        for reading in (entry.get("quota_history") or {}).values():
            samples.append((reading["window"], reading, owner, "rollout"))
        for anchor, points in (entry.get("quota_points") or {}).items():
            series.append((owner, anchor.split(":")[0], points))
    if account:
        archive = _load_json(_state_path("codex_quota_history.json"), {})
        for reading in archive.get("readings", {}).get(account, {}).values():
            samples.append((reading["window"], reading, account, reading["source"]))
        for cycle in archive.get("cycles", {}).get(account, {}).values():
            series.append((account, cycle["window"], cycle.get("points", [])))
        # An expired short window can still supersede an active week from another plan.
        cached = _cached_codex_live_limits(7 * 86400, account_key=account, now_epoch=now)
        if cached:
            limits, plan, stamp = cached
            for name, reading in _quota_readings(limits, stamp):
                reading["plan"] = reading["plan"] or plan
                samples.append((name, reading, account, "api"))
    samples = [s for s in samples if s[1]["observed_at"] <= now]
    if account is None:
        known = [s for s in samples if s[2]]
        if known:
            account = max(known, key=lambda s: s[1]["observed_at"])[2]

    samples = list(_current_quota_samples(samples, account, series, now))
    for name, _, _, _ in samples:
        if name.startswith("reserve_"):
            rows[name] = dict(rows["week"], window=name)
    cutoffs = {}
    reasons = {}
    for name, row in rows.items():
        choices = [s for s in samples if s[0] == name]
        if not choices:
            continue
        _, reading, owner, source = max(choices, key=lambda s: (
            (s[1]["resets_at"] or 0) > now and _reading_rank(s[1])[0],
            bool(s[2]), _reading_rank(s[1])))
        row.update(reading, source=source)
        reasons[name] = [reading["estimate_reason"]] if reading["estimate_reason"] else []
        if not owner:
            reasons[name].append("额度读数缺少账号标识")
        if reading["start_at"] is not None and reading["start_at"] <= reading["observed_at"]:
            cutoffs[name] = reading["observed_at"]
            if row["used_percent"] is not None:
                row["status"] = "expired" if row["resets_at"] <= now else "observed"

    if cutoffs:
        unknown_owner = set()
        for _, entry, event in _iter_codex_accounted_events(cache):
            if entry.get("account_key") not in (None, account):
                continue
            if entry.get("provider") and entry["provider"] not in official:
                continue
            reserve = len(event) > 11 and _codex_is_reserve_model(event[11])
            dt = parse_ts(event[0])
            if dt is None:
                continue
            stamp = dt.timestamp()
            for name, cutoff in cutoffs.items():
                if reserve != name.startswith("reserve_"):
                    continue
                row = rows[name]
                if row["tokens"] is None:
                    row["tokens"] = 0
                if row["start_at"] <= stamp < row["resets_at"] and stamp <= cutoff:
                    row["tokens"] += int(event[6] or 0) + int(event[8] or 0)
                    if not entry.get("account_key"):
                        unknown_owner.add(name)
        for name in unknown_owner:
            reasons[name].append("部分会话缺少账号标识，Token 按同窗归集")
    for name, notes in reasons.items():
        if notes:
            rows[name].update(estimated=True, estimate_reason="。".join(notes))
    return list(rows.values())


def _input_output_cache_total(usage):
    return sum(usage.get(key, 0) for key in ("in", "out", "cr", "cw"))


_QUOTA_ANCHOR_JITTER = 120


@lru_cache(maxsize=1024)
def _git_paths(cwd):
    """Resolve each distinct Codex working directory once per collector process."""
    if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return None
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
            env={"PATH": os.defpath, "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_GLOBAL": os.devnull},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=2, check=True)
        root, common = result.stdout.decode("utf-8").splitlines()
        if not os.path.isabs(root) or not os.path.isabs(common):
            return None
        common = os.path.realpath(common)
        project = os.path.dirname(common) if os.path.basename(common) == ".git" else common
        return project, os.path.realpath(root)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _project_rows(projects):
    result = []
    for path, models in projects.items():
        rows = [{"model": name, "tokens": amount} for name, amount in sorted(
            models.items(), key=lambda item: (-item[1], item[0])) if amount]
        result.append({"name": os.path.basename(path.rstrip("/")) or path, "path": path,
                       "tokens": sum(models.values()), "models": rows})
    return sorted(result, key=lambda project: (-project["tokens"], project["path"]))


def _codex_feedback_tiers():
    """Feedback tags record the requested tier for a specific thread and turn."""
    path = os.path.join(os.path.dirname(CODEX_DIR), "logs_2.sqlite")
    if not os.path.isfile(path):
        return {}
    tiers = {}
    try:
        with contextlib.closing(_sqlite_open_readonly(path)) as db:
            for thread, body in db.execute(
                    "SELECT thread_id, feedback_log_body FROM logs WHERE target='feedback_tags'"):
                if not thread or not isinstance(body, str):
                    continue
                before, _, raw = body.partition("tags_json=")
                turn = re.search(r'\bturn_id="?([\w-]+)', before)
                if not turn or not raw:
                    continue
                try:
                    tags, _ = json.JSONDecoder().raw_decode(raw.lstrip())
                except ValueError:
                    continue
                tier = tags.get("service_tier") if isinstance(tags, dict) else None
                if isinstance(tier, str) and tier:
                    tiers.setdefault((thread, turn[1]), set()).add(tier)
    except sqlite3.Error:
        pass
    return {key: next(iter(values)) for key, values in tiers.items() if len(values) == 1}


def _iter_codex_tier_usage(cache, replays=None):
    feedback = _codex_feedback_tiers()
    for path, entry, event in _iter_codex_accounted_events(cache, replays):
        session = entry.get("session_id") or os.path.basename(path)
        project = entry.get("proj") or ""
        turn, effort, requested, actual = (event[15:19] + [None] * 4)[:4]
        requested = feedback.get((session, turn), requested)
        model = event[11] if len(event) > 11 else None
        dimensions = (model or "unknown", effort or "unknown", requested or "unknown", actual or "unknown")
        yield session, project, event, dimensions


def _codex_tier_rows(groups, prefix_fields=()):
    fields = (*prefix_fields, "model", "effort", "requested", "actual")
    model_index = len(prefix_fields)
    combined = {}
    for key, group in groups.items():
        model = key[model_index]
        dims = (*key[:model_index], model.removeprefix("openai/"), *key[model_index + 1:])
        combined[dims] = _ledger_values(combined.get(dims, {}), group)

    rows = []
    for dims, group in sorted(combined.items(), key=lambda item: (-item[1]["tokens"], item[0])):
        if not group["tokens"]:
            continue
        row = dict(zip(fields, dims), tokens=group["tokens"])
        rows.append(row)
    return rows


def build_activity(cache):
    """Keep the additive counters so every filter uses the same denominators."""
    rows = {}
    recorded = {}
    replays = Counter()
    previous_totals = {}
    first_usage = {}
    for session, project, event, dims in _iter_codex_tier_usage(cache, replays):
        model, effort, requested, actual = dims
        model = model.removeprefix("openai/")
        inp, read, out, reason = event[6:10]
        if not inp and not out:
            continue
        if any(type(n) is not int or n < 0 for n in (inp, read, out, reason)):
            raise ValueError("Invalid Codex token count")
        stamp = parse_ts(event[0]).astimezone()
        hour = int(stamp.replace(minute=0, second=0, microsecond=0).timestamp())
        key = (hour, session, project, model, effort, requested, actual)
        if key not in rows:
            rows[key] = dict(hour=hour, ledger_day=event[1], session=session, project=project, model=model, effort=effort,
                             requested=requested, actual=actual, tokens=0, input=0, output=0,
                             read=0, cache_input=0, reasoning=0, requests=0, cache_samples=0,
                             reasoning_samples=0, perf={})
        row = rows[key]
        turn = event[15]
        if turn:
            identity = (session, turn)
            if identity not in first_usage or stamp < first_usage[identity][0]:
                first_usage[identity] = (stamp, row)
        row["last_at"] = max(row.get("last_at", 0), stamp.timestamp())
        row["tokens"] += inp + out
        row["input"] += inp
        row["output"] += out
        row["requests"] += 1
        if not event[12] and event[2] is not None and event[4] is not None:
            total = event[2] + event[4]
            if session in previous_totals and total - previous_totals[session] != inp + out:
                row["discontinuous"] = True
            previous_totals[session] = total
        known = event[20]
        if "cached_input_tokens" in known and "input_tokens" in known and read <= inp:
            row["cache_samples"] += 1
            row["cache_input"] += inp
            row["read"] += read
        if "reasoning_output_tokens" in known and reason <= out:
            row["reasoning_samples"] += 1
            row["reasoning"] += reason
        if event[13]:
            _codex_add_event_perf(row["perf"], "elapsed" if event[19] else "generation", event)
        pool = "codex_reserve" if _codex_is_reserve_model(model) else "codex"
        recorded.setdefault((pool, event[1]), Counter())[model] += inp + out

    # 完成事件和首笔用量可能分属不同分页。每个回合只计一次首字延迟。
    for path, entry in (cache.get("codex") or {}).items():
        session = entry.get("session_id") or os.path.basename(path)
        for turn, ms in entry.get("turn_ttft_ms", {}).items():
            first = first_usage.pop((session, turn), None)
            if first is not None:
                first[1].setdefault("ttft_ms", []).append(ms)

    result = list(rows.values())
    # 已清理的会话只有与账本余额逐模型吻合时才恢复明细。
    previous = _load_json(_state_path("snapshot.json"), {})
    # 账本保留原始高水位，扣除已识别的重放，防止归档清理后作为余额加回。
    sessions = {row["session"] for row in result}
    for session, day, model, amount in previous.get("legacy_replays", []):
        if session not in sessions:
            replays[(session, day, model)] = amount
    for (_, day, model), amount in replays.items():
        pool = "codex_reserve" if _codex_is_reserve_model(model) else "codex"
        recorded.setdefault((pool, day), Counter())[model] += amount
    missing = {}
    live = {(row["ledger_day"], row["session"], row["model"]) for row in result}
    for row in previous.get("activity", []):
        if not isinstance(row, dict):
            continue
        if not row.get("ledger_day") or not row.get("session"):
            continue
        key = (row["ledger_day"], row["session"], row["model"])
        if key not in live:
            missing.setdefault((row["ledger_day"], row["model"]), []).append(row)
    for pool in ("codex", "codex_reserve"):
        for day, usage in _load_ledger()["tools"].get(pool, {}).items():
            seen = recorded.get((pool, day), {})
            balance = usage.get("in", 0) + usage.get("out", 0) - sum(seen.values())
            if balance <= 0:
                continue
            residual = Counter()
            for model, values in usage.get("models", {}).items():
                residual[model.removeprefix("openai/")] += _input_output_cache_total(values)
            residual -= Counter(seen)
            if sum(residual.values()) != balance:
                residual = {"unknown": balance}
            for model, tokens in residual.items():
                saved = missing.get((day, model), [])
                if sum(row["tokens"] for row in saved) == tokens:
                    result.extend(saved)
                    continue
                result.append(dict(hour=int(datetime.fromisoformat(day).timestamp()), session="", project="",
                                   model=model, effort="unknown", requested="unknown", actual="unknown",
                                   tokens=tokens, retained=True))
    # 工作树清理后，同一会话仍沿用已核实的仓库与工作区；新会话重新识别。
    saved_paths = {
        (r["session"], r["cwd"]): (r["project"], r["workspace"])
        for r in previous.get("activity", [])
        if isinstance(r, dict) and r.get("session") and r.get("cwd") and r.get("project") and r.get("workspace")
    }
    for row in result:
        cwd = row.get("cwd", row["project"])
        paths = saved_paths.get((row["session"], cwd)) or _git_paths(cwd)
        if paths:
            row.update(project=paths[0], workspace=paths[1], cwd=cwd)
    return result, [[*key, amount] for key, amount in replays.items()]


def _snapshot():
    cache = _load_scan_cache()
    scan_codex(cache)
    _save_scan_cache(cache)
    ledger_flush()
    activity, replays = build_activity(cache)
    projects, tiers = {}, {}
    for row in activity:
        projects.setdefault(row["project"], Counter())[row["model"]] += row["tokens"]
        key = tuple(row[k] for k in ("session", "project", "model", "effort", "requested", "actual"))
        tiers.setdefault(key, {"tokens": 0})["tokens"] += row["tokens"]
    errors = {}
    quota = _safe_scan("codex_quota", lambda: quota_windows(cache), list, errors)
    history = _safe_scan("codex_quota_history", lambda: build_quota_history(cache), list, errors)
    # The archive also covers sessions removed since the previous reading.
    for window in quota:
        cycle = next((r for r in history if r["window"] == window["window"]
                      and r["resets_at"] == window["resets_at"]
                      and r["observed_at"] == window["observed_at"]), None)
        if cycle:
            window["tokens"] = cycle["tokens"]
    snapshot = {
        "activity": activity,
        "legacy_replays": replays,
        "projects": _project_rows(projects),
        "tiers": _codex_tier_rows(tiers, ("session", "project")),
        "quota": quota, "quota_history": history,
        "generated_at": _time.time(), "scan_errors": sorted(errors),
    }
    _atomic_write_json(_state_path("snapshot.json"), snapshot)
    return snapshot


def _import_state():
    root = Path(_state_path())
    marker = root / ".imported"
    if marker.exists():
        return
    source = root.parent / "Tokei Fork"
    if source.is_symlink():
        raise ValueError("Unsafe import directory")

    def fields(row, keys):
        return {key: row[key] for key in keys if key in row}

    def sanitize(row):
        for key in ("access_token", "refresh_token", "id_token", "auth_key", "api_key", "password"):
            row.pop(key, None)
        return row

    for name in ("ledger.json", "snapshot.json", "codex_quota_history.json", "codex_quota_cache.json"):
        target = root / name
        if target.exists():
            continue
        path = source / name
        if path.is_symlink():
            raise ValueError("Unsafe import file")
        if not path.is_file():
            continue
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as f:
            data = json.load(f, object_hook=sanitize)
        if not isinstance(data, dict):
            raise ValueError("Invalid import")
        if name == "ledger.json":
            if data.get("v") != 1 or not isinstance(data.get("tools"), dict):
                raise ValueError("Invalid ledger")
            data = {"v": 1, "tools": fields(data["tools"], ("codex", "codex_reserve"))}
        elif name == "snapshot.json":
            if not isinstance(data.get("activity"), list):
                raise ValueError("Invalid snapshot")
            data = fields(data, ("activity", "legacy_replays", "quota", "quota_history",
                                 "generated_at", "scan_errors", "projects", "tiers"))
        elif name == "codex_quota_history.json":
            if data.get("v") != 1 or not all(isinstance(data.get(k), dict) for k in ("readings", "cycles")):
                raise ValueError("Invalid history")
            data = fields(data, ("v", "readings", "cycles"))
        else:
            data = fields(data, ("fetched_at", "account_key", "plan", "limits"))
            limits = fields(data["limits"], ("primary", "secondary", "limit_id", "limit_name", "plan_type"))
            for slot in ("primary", "secondary"):
                if slot in limits:
                    limits[slot] = fields(limits[slot] or {}, ("window_minutes", "used_percent",
                                                              "resets_at", "estimated_reset"))
            data["limits"] = limits
        _atomic_write_json(target, data, exclusive=True)
    marker.touch(mode=0o600, exist_ok=False)


def collect():
    root = Path(_state_path())
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    for path in (root, root / "cache", Path(_scan_shard_dir()), Path(_codex_event_cache_dir()),
                 root / "snapshot.json", root / "ledger.json", root / "codex_quota_history.json",
                 root / "codex_quota_cache.json", root / ".imported"):
        if path.is_symlink():
            raise ValueError("Unsafe Dialga path")
    with os.fdopen(os.open(root / "collector.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            _import_state()
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RuntimeError("Dialga import failed") from error
        _snapshot()


if __name__ == "__main__":
    os.umask(0o077)
    collect()

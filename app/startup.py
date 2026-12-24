"""可选启动诊断：仅记录阶段耗时，不记录文件路径或文档内容。"""
import json
import os
import time
from threading import Lock

_started = time.perf_counter()
_previous = _started
_path = os.environ.get("PAGEARK_STARTUP_LOG")
BENCHMARK = bool(_path and os.environ.get("PAGEARK_BENCHMARK") in ("timing", "trace"))
TRACE_PAGES = BENCHMARK and os.environ["PAGEARK_BENCHMARK"] == "trace"
_seen = set()
_lock = Lock()


def _write(record):
    try:
        with open(_path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
    except OSError:
        pass


def observation(stage, **fields):
    """仅供启动基准。和外部启动器共用单调时钟，重复事件不参与阶段去重。"""
    if BENCHMARK:
        now = time.perf_counter_ns()
        with _lock:
            _write(dict(pid=os.getpid(), stage=stage, clock_ns=now, **fields))


def next_reader():
    """A new reader has a new document store whose anonymous IDs start at one."""
    if _path:
        with _lock:
            _seen.clear()


def mark(stage: str, *, request_id: int | None = None) -> None:
    """每个阶段/匿名序号记录一次；日志不可写时不影响应用启动。"""
    global _previous
    if not _path:
        return
    with _lock:
        key = stage if request_id is None else (stage, request_id)
        if key in _seen:
            return
        _seen.add(key)
        now = time.perf_counter()
        record = dict(pid=os.getpid(), stage=stage,
                      elapsed_ms=round((now - _started) * 1000, 3),
                      delta_ms=round((now - _previous) * 1000, 3))
        if request_id is not None:
            record['request_id'] = request_id
        if BENCHMARK:
            record["clock_ns"] = round(now * 1e9)
        _previous = now
        _write(record)

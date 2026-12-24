"""启动基准的计时边界。无需操作桌面或打开用户文档。"""
from pathlib import Path
import runpy

from app import startup


bench = runpy.run_path(str(Path(__file__).parents[1] / "packaging/benchmark_startup.py"))


def test_readable_event_is_distinct_from_page_ready(tmp_path, monkeypatch):
    log = tmp_path / "startup.jsonl"
    monkeypatch.setattr(startup, "_path", str(log))
    monkeypatch.setattr(startup, "_seen", set())
    monkeypatch.setattr(startup, "BENCHMARK", True)
    for name in ("python_entry", "window_state_ready", "window_build_ready", "window_painted",
                 "document_loaded", "first_page_ready", "first_readable_painted"):
        startup.mark(name)
    for request in (1, 1, 2):
        startup.mark("document_readable_painted", request_id=request)
    with log.open("ab") as stream:
        stream.write(b'{"stage":')
    rows = bench["records"](log)
    assert len(rows) == 9
    assert bench["find_stage"](rows, "document_readable_painted", 2) == rows[-1]
    start = rows[0]["clock_ns"]
    metrics = bench["startup_metrics"](rows, start, {}, True)
    assert metrics["first_page_ms"] == round((rows[5]["clock_ns"] - start) / 1e6, 3)
    assert metrics["first_readable_ms"] == round((rows[6]["clock_ns"] - start) / 1e6, 3)
    later = dict(rows[4], request_id=2, clock_ns=rows[-1]["clock_ns"] + 10**9)
    assert bench["startup_metrics"]([*rows, later], start, {}, True) == metrics


def test_preview_summary_groups_requests_and_splits_at_paint():
    rows = [dict(stage="first_readable_painted", clock_ns=100_000_000)]
    for job, role, begin, end in [(1, "current", 20, 90), (2, "thumbnail", 95, 105),
                                  (3, "current", 115, 135), (4, "neighbor", None, None)]:
        request = dict(stage="preview_requested", job=job, role=role, page=1, width=500,
                       viewport_dip=[800, 600], scrolling=False, priority=10)
        rows.append(request)
        if job == 1:
            rows.append(request)
        if begin is not None:
            rows.append(dict(stage="preview_rendered", job=job, start_ns=begin * 10**6,
                             end_ns=end * 10**6, pixels=[500, 708]))
    rows.append(dict(stage="preview_delivered", job=1))
    jobs = bench["preview_jobs"](rows)
    assert [j["phase"] for j in jobs] == ["before", "overlap", "after"]
    assert [j["start_ms"] for j in jobs] == [-80, -5, 15]
    assert [j["delivered"] for j in jobs] == [True, False, False]
    assert len(jobs[0]["roles"]) == 2

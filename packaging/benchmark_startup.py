"""Windows 启动实测。只在隔离的绿色副本中打开自动生成的 PDF。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def environment_info():
    import winreg
    user32 = ctypes.WinDLL("user32")
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    ram = ctypes.c_ulonglong()
    installed = ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory(ctypes.byref(ram))
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    except OSError:
        cpu = platform.processor()
    return dict(windows=platform.version(), cpu=cpu, logical_processors=os.cpu_count(),
                ram_gib=round(ram.value / 1024**2, 1) if installed else None,
                primary_px=[user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)],
                system_scale_pct=round(user32.GetDpiForSystem() * 100 / 96, 2),
                monitors=user32.GetSystemMetrics(80))


@contextmanager
def isolated_app(executable):
    """不从原目录读取 Data，也不接入正在使用的实例。每轮重置测试配置。"""
    from runpy import run_path
    version = run_path(str(ROOT / "app/__init__.py"))["__version__"]
    parent = ROOT / "release/preview" / f"v{version}"
    parent.mkdir(parents=True, exist_ok=True)
    prefix = datetime.now().strftime("%Y%m%d-%H%M%S-startup-")
    with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as name:
        root = Path(name)
        if executable:
            source = executable.resolve()
            if not source.is_file() or not (source.parent / "_internal").is_dir():
                raise ValueError("请指定含 _internal 的目录包 EXE")
            shutil.copy2(source, root / source.name)
            shutil.copytree(source.parent / "_internal", root / "_internal")
            command = [str(root / source.name)]
        else:
            shutil.copy2(ROOT / "run.py", root)
            shutil.copytree(ROOT / "app", root / "app", ignore=shutil.ignore_patterns("__pycache__"))
            (root / "packaging").mkdir()
            icon = ROOT / "packaging/app.ico"
            if icon.is_file():
                shutil.copy2(icon, root / "packaging")
            command = [sys.executable, str(root / "run.py")]
        (root / "portable.ini").touch()
        (root / "Data").mkdir()
        yield root, command


def make_pdf(path, scan):
    import pymupdf
    with pymupdf.open() as doc:
        if scan:
            with pymupdf.open() as original:
                page = original.new_page()
                for i in range(42):
                    y = 60 + 17 * i
                    page.insert_text((45, y), f"Sample {i:02d}  100/200  C35  GB50010  600x600mm", fontsize=9)
                    page.draw_line((40, y + 3), (550, y + 3), width=.5)
                data = page.get_pixmap(dpi=300, alpha=False).tobytes("png")
            page = doc.new_page()
            page.insert_image(page.rect, stream=data)
        else:
            for index in range(12):
                doc.new_page().insert_text((72, 100), f"Synthetic startup page {index + 1}")
        doc.save(path, no_new_id=True)


def visible_window(pid):
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def find(hwnd, _):
        owner = wintypes.DWORD()
        handle = wintypes.HWND(hwnd)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(handle):
            rect = wintypes.RECT()
            if user32.GetClientRect(handle, ctypes.byref(rect)) and rect.right and rect.bottom:
                found.append((rect.right * rect.bottom, hwnd))
        return True

    user32.EnumWindows(find, 0)
    return max(found)[1] if found else None


def records(path):
    if not path.exists():
        return []
    # 日志可能只写到半行，下一轮再读。
    data = path.read_bytes()
    return [json.loads(line) for line in data.split(b"\n")[:-1] if line]


def find_stage(rows, stage, request_id=None):
    return next((r for r in rows if r["stage"] == stage and
                 (request_id is None or r.get("request_id") == request_id)), None)


def wait_for(process, path, predicate, description, observed=None):
    deadline = time.perf_counter() + 30
    while time.perf_counter() < deadline:
        rows = records(path)
        if observed is not None and rows and "clock_ns" not in rows[0]:
            # 旧目录包只有进程内的相对时间，另存外部首次观察时间，不伪造跨进程时间戳。
            now = time.perf_counter_ns()
            for row in rows:
                observed.setdefault(row["stage"], now)
        if predicate(rows):
            return rows
        if process.poll() is not None:
            raise RuntimeError(f"{description}前进程退出，退出码 {process.returncode}")
        time.sleep(.005)
    raise TimeoutError(f"30 秒内未完成{description}")


def delta_ms(end, start):
    return round((end - start) / 1e6, 3)


def startup_metrics(rows, started, observed, with_pdf):
    exact = "clock_ns" in rows[0]
    result = dict(clock="perf_counter" if exact else "external_poll")
    stages = {}
    for row in rows:
        # 重放二次打开的完整日志时，首份文档的载入时间不能被第二份覆盖。
        stages.setdefault(row["stage"], row)
    for stage, metric in (("python_entry", "python_entry_ms"), ("window_painted", "window_painted_ms"),
                          ("document_loaded", "document_loaded_ms"), ("first_page_ready", "first_page_ms"),
                          ("first_readable_painted", "first_readable_ms")):
        if stage in stages:
            end = stages[stage]["clock_ns"] if exact else observed[stage]
            result[metric] = delta_ms(end, started)

    def duration(begin, end):
        if exact:
            return delta_ms(stages[end]["clock_ns"], stages[begin]["clock_ns"])
        return round(stages[end]["elapsed_ms"] - stages[begin]["elapsed_ms"], 3)

    result["window_build_ms"] = duration("window_state_ready", "window_build_ready")
    if with_pdf:
        result["load_to_readable_ms"] = duration("document_loaded", "first_readable_painted")
        result["ready_to_paint_ms"] = duration("first_page_ready", "first_readable_painted")
    return result


def preview_jobs(rows):
    """按实际完成的 render_preview 归并，合并请求、丢弃结果和跨首帧的任务分开标注。"""
    painted = find_stage(rows, "first_readable_painted")["clock_ns"]
    jobs = {}
    for row in rows:
        if "job" not in row:
            continue
        job = jobs.setdefault(row["job"], dict(roles=[], delivered=False))
        if row["stage"] == "preview_requested":
            job["roles"].append(row["role"])
            job.update({key: row[key] for key in ("page", "width", "viewport_dip", "scrolling", "priority")})
        elif row["stage"] == "preview_rendered":
            start, end = row["start_ns"], row["end_ns"]
            phase = "before" if end <= painted else "after" if start >= painted else "overlap"
            job.update(phase=phase, pixels=row["pixels"], start_ms=delta_ms(start, painted),
                       end_ms=delta_ms(end, painted), render_ms=delta_ms(end, start))
        elif row["stage"] == "preview_delivered":
            job["delivered"] = True
    return sorted((job for job in jobs.values() if "phase" in job), key=lambda j: j["start_ms"])


def second_open(command, fixture, folder, env, host, first_id):
    """转发确认来自新进程。终点必须是原窗口中第二份文件自己的可读事件。"""
    launch = list(command)
    if fixture:
        second = folder / "second.pdf"
        shutil.copy2(fixture, second)
        launch.append(str(second))
    log = folder / "forward.jsonl"
    started = time.perf_counter_ns()
    subprocess.run(launch, cwd=ROOT, timeout=30, check=True,
                   env={**env, "PAGEARK_STARTUP_LOG": str(log)})
    exit_ns = time.perf_counter_ns()
    forward = records(log)
    ack = find_stage(forward, "forward_acknowledged")
    if not ack:
        raise RuntimeError("未记录转发确认，请使用已支持二次打开计时的程序")

    def second_readable(rows):
        # A fresh reader after a tray close owns a new store, whose first ID may be 1 again.
        fresh = [r for r in rows if r.get("clock_ns", 0) >= started]
        if not fixture:
            return find_stage(fresh, "reader_woken") and find_stage(fresh, "window_painted")
        loaded = next((r for r in fresh if r["stage"] == "document_loaded"
                       and r["request_id"] != first_id), None)
        return loaded and find_stage(fresh, "document_readable_painted", loaded["request_id"])

    rows = wait_for(host, folder / "startup.jsonl", second_readable, "新文档首屏绘制" if fixture else "首页绘制")
    if first_id is None and not find_stage(rows, "reader_woken"):
        raise RuntimeError("没有收到原进程的托盘唤醒记录")
    result = dict(forward_ms=delta_ms(ack["clock_ns"], started),
                  forward_exit_ms=delta_ms(exit_ns, started), forward_stages=forward)
    result["second_readable_ms" if fixture else "second_window_painted_ms"] = delta_ms(
        second_readable(rows)["clock_ns"], started)
    return result


def idle_usage(pid, seconds):
    """Measure working set, private commit and actual process CPU time of the resident PID."""
    class Memory(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak", "rss", "pool1", "pool2", "pool3",
                                                "pool4", "pagefile", "peak_pagefile", "private")]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = wintypes.HANDLE(kernel.OpenProcess(0x0410, False, pid))
    if not handle.value:
        raise ctypes.WinError(ctypes.get_last_error())

    def cpu():
        stamps = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(v) for v in stamps)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (stamps[2].value + stamps[3].value) / 10000

    try:
        samples = []
        start_cpu = cpu()
        start = time.perf_counter()
        for i in range(seconds):
            time.sleep(1)
            data = Memory()
            data.cb = ctypes.sizeof(data)
            if not kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(data), data.cb):
                raise ctypes.WinError(ctypes.get_last_error())
            samples.append([round(x / 2**20, 2) for x in (data.rss, data.private)])
        used = cpu() - start_cpu
        elapsed = (time.perf_counter() - start) * 1000
        return dict(idle_elapsed_ms=round(elapsed, 2), idle_cpu_ms=round(used, 3),
                    idle_core_pct=round(100 * used / elapsed, 4),
                    idle_working_set_mib=statistics.median(s[0] for s in samples),
                    idle_private_mib=statistics.median(s[1] for s in samples),
                    idle_memory_samples=samples)
    finally:
        kernel.CloseHandle(handle)


def measure(command, root, folder, fixture, args, system_scale):
    log = folder / "startup.jsonl"
    env = os.environ.copy()
    for key in ("QT_QPA_PLATFORM", "QT_SCREEN_SCALE_FACTORS", "QT_SCALE_FACTOR", "QT_ENABLE_HIGHDPI_SCALING",
                "QT_AUTO_SCREEN_SCALE_FACTOR", "PAGEARK_READING_LOG"):
        env.pop(key, None)
    if args.scale:
        env["QT_SCALE_FACTOR"] = str(args.scale / system_scale)
    env.update(PAGEARK_STARTUP_LOG=str(log), PAGEARK_BENCHMARK="trace" if args.trace else "timing",
               TEMP=str(folder), TMP=str(folder))
    (root / "Data/preferences.ini").write_bytes(args.preferences)
    launch = [*command, str(fixture)] if fixture else command
    started = time.perf_counter_ns()
    process = subprocess.Popen(launch, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    window = None
    try:
        def shown(rows):
            # venv 在 Windows 上可能再启动一个 Python 进程，以埋点 PID 为准。
            nonlocal window
            if rows:
                window = visible_window(rows[0]["pid"])
            return window

        observed = {}
        wait_for(process, log, shown, "窗口显示", observed)
        result = dict(window_visible_ms=delta_ms(time.perf_counter_ns(), started))
        end = "first_readable_painted" if fixture else "window_painted"
        rows = wait_for(process, log, lambda r: find_stage(r, end) and find_stage(r, "window_shown")
                        and (find_stage(r, "display") or "clock_ns" not in r[0])
                        and (fixture or find_stage(r, "pdf_engine_ready")), end, observed)
        display = find_stage(rows, "display")
        resident = getattr(args, "resident", False)
        if not display and (args.trace or args.second_open or args.scale or args.size or resident):
            raise RuntimeError("指定缩放、窗口尺寸、渲染追踪或二次打开需要含新版埋点的程序")
        result["display"] = {k: display[k] for k in ("dpr", "window_dip", "screen_dip")} if display else None
        if args.scale and abs(display["dpr"] * 100 - args.scale) > 1:
            raise RuntimeError(f"实际缩放 {display['dpr'] * 100}% 与指定值不符")
        if args.size and display["window_dip"] != args.size:
            raise RuntimeError(f"窗口尺寸与指定值不符，实际为 {display['window_dip']}")
        result.update(startup_metrics(rows, started, observed, bool(fixture)))
        if resident:
            time.sleep(1)
            closed = time.perf_counter_ns()
            ctypes.windll.user32.PostMessageW(wintypes.HWND(window), 0x0010, 0, 0)
            window = None
            parked = wait_for(process, log, lambda r: find_stage(r, "standby_ready"), "关闭文档并进入托盘")
            ready = find_stage(parked, "standby_ready")
            released = find_stage(parked, "reader_released")
            if (not released or released["documents"] or released["cache_entries"] or released["page_images"]
                    or released["pages"] or released["undo"]
                    or ready["visible"] or not ready["tray"] or ready["documents"] or ready["cache_entries"]):
                raise RuntimeError("未进入空白待命状态")
            result["park_ms"] = delta_ms(ready["clock_ns"], closed)
            time.sleep(.5)
            result.update(idle_usage(ready["pid"], args.idle_seconds))
            result.update(second_open(command, fixture, folder, env, process, None))
            window = visible_window(ready["pid"])
            if not window:
                raise RuntimeError("原进程未恢复可见窗口")
            # Only the temporary profile is touched. The second close must exit normally.
            from PyQt6.QtCore import QSettings
            prefs = QSettings(str(root / "Data/preferences.ini"), QSettings.Format.IniFormat)
            prefs.setValue("window/quickStart", False)
            prefs.sync()
        elif args.second_open:
            # 留给首个文档的预加载，不把这段等待计入第二次打开。
            time.sleep(1)
            result.update(second_open(command, fixture, folder, env, process,
                                      find_stage(rows, "document_loaded")["request_id"]))
        if args.trace:
            time.sleep(.7)  # 观察跨过首次绘制和随后执行的后台预加载。
    finally:
        if window and process.poll() is None:
            ctypes.windll.user32.PostMessageW(wintypes.HWND(window), 0x0010, 0, 0)
        try:
            process.wait(timeout=10 if window else 1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise RuntimeError("基准程序未正常关闭")
    if process.returncode:
        raise RuntimeError(f"测试进程异常退出 {process.returncode}")
    result["stages"] = records(log)
    if args.trace:
        result["previews"] = preview_jobs(result["stages"])
    return result


def medians(runs):
    if not runs:
        return {}
    return {k: round(statistics.median(r[k] for r in runs), 4) for k in runs[0]
            if k.endswith(("_ms", "_mib", "_pct"))}


def preferences(args, root, system_scale):
    panels = "true" if args.panels else "false"
    ini = root / "settings.ini"
    ini.write_text(
        "[updates]\nautomatic=false\n"
        + ("[window]\nquickStart=true\n" if getattr(args, "resident", False) else "")
        + "[reading]\nhistoryEnabled=false\n"
        f"sidebarAutoHide={'false' if args.panels else 'true'}\ndefaultLayout={args.layout}\n"
        f"[mainWindow]\npagesVisible={panels}\ntoolsVisible={panels}\n", encoding="ascii")
    if args.size:
        # 用 Qt 自身的窗口恢复格式构造独立配置，在计时前一次性完成。
        from PyQt6.QtCore import QSettings, Qt
        from PyQt6.QtWidgets import QApplication, QWidget
        if args.scale:
            os.environ["QT_SCALE_FACTOR"] = str(args.scale / system_scale)
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        app = QApplication(["benchmark"])
        window = QWidget(flags=Qt.WindowType.FramelessWindowHint)
        window.setGeometry(0, 0, *args.size)
        settings = QSettings(str(ini), QSettings.Format.IniFormat)
        settings.setValue("mainWindow/geometry", window.saveGeometry())
        settings.sync()
        window.close()
        app.quit()
    return ini.read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path, help="目录包 EXE，默认测源码")
    parser.add_argument("--samples", type=int, default=5)
    fixtures = parser.add_mutually_exclusive_group()
    fixtures.add_argument("--with-pdf", action="store_true", help="打开 12 页合成 PDF")
    fixtures.add_argument("--scan", action="store_true", help="改用一页 300 DPI 合成扫描件")
    opening = parser.add_mutually_exclusive_group()
    opening.add_argument("--second-open", action="store_true", help="首屏后再启动进程转发另一份文件")
    opening.add_argument("--resident", action="store_true", help="关闭至托盘，测量待命资源和再次打开")
    opening.add_argument("--resident-home", action="store_true", help="无文档时从托盘恢复到首页")
    parser.add_argument("--idle-seconds", type=int, default=5, help="每轮待命采样秒数，默认 5")
    parser.add_argument("--scale", type=int, help="仅对子进程设置目标 Qt 缩放百分比，默认使用系统值")
    parser.add_argument("--trace", action="store_true", help="详细跟踪预览任务，单独运行，勿计入常规基线")
    parser.add_argument("--panels", action="store_true", help="模拟上次关闭时页面栏和工具面板均展开")
    parser.add_argument("--layout", choices=("single", "spread", "four"), default="single")
    parser.add_argument("--size", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"), help="固定窗口逻辑宽高")
    parser.add_argument("--storage", help="记录实测机器所在盘的类型，如 NVMe，留空表示未知")
    parser.add_argument("--output", type=Path, default=ROOT / "build/startup-benchmark.json")
    args = parser.parse_args()
    if sys.platform != "win32" or args.samples < 1:
        parser.error("仅支持 Windows，样本数须大于零")
    if args.scale is not None and not 75 <= args.scale <= 400:
        parser.error("--scale 请使用百分数，如 125")
    if args.size and (args.size[0] < 980 or args.size[1] < 680):
        parser.error("--size 不能小于主窗口的最小尺寸 980 680")
    if args.idle_seconds < 1:
        parser.error("--idle-seconds 至少为 1 秒")
    if args.resident_home:
        if args.with_pdf or args.scan:
            parser.error("--resident-home 不接受文档")
        args.resident = True
    if args.trace and (args.second_open or args.resident):
        parser.error("请把 --trace 和 --second-open 分开运行，以区分两个文档的渲染")
    pdf = args.with_pdf or args.scan or args.second_open or args.trace or (args.resident and not args.resident_home)
    info = environment_info()
    info["storage_label"] = args.storage
    args.output.parent.mkdir(parents=True, exist_ok=True)
    runs = []
    with isolated_app(args.executable) as (root, command):
        args.preferences = preferences(args, root, info["system_scale_pct"])
        fixture = root / "synthetic.pdf" if pdf else None
        if fixture:
            make_pdf(fixture, args.scan)
        report = dict(environment=info, program="exe" if args.executable else "source",
                      executable_sha256=hashlib.sha256(Path(command[0]).read_bytes()).hexdigest(),
                      profile="isolated portable", panels=args.panels, layout=args.layout, requested_scale_pct=args.scale,
                      mode="trace" if args.trace else "timing", second_open=args.second_open,
                      resident=args.resident, idle_seconds=args.idle_seconds if args.resident else None,
                      cache_state="separate processes; no OS cache clearing, first run is not a cold boot",
                      synthetic_pdf=pdf, fixture="scan300" if args.scan else "text12" if pdf else "empty",
                      fixture_sha256=hashlib.sha256(fixture.read_bytes()).hexdigest() if fixture else None, runs=runs)
        for index in range(args.samples):
            folder = root / str(index)
            folder.mkdir()
            result = measure(command, root, folder, fixture, args, info["system_scale_pct"])
            if runs and runs[0]["display"] != result["display"]:
                raise RuntimeError("缩放或窗口尺寸发生变化，停止合并样本")
            runs.append(result)
            report.update(median=medians(runs), median_after_first=medians(runs[1:]))
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"{index + 1}: {medians([result])}", flush=True)
        print(f"Median: {report['median']}\nReport: {args.output}")


if __name__ == "__main__":
    main()

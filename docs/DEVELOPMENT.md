# 开发与发布验证

## 源码运行

使用 Windows x64 和 64 位 Python，推荐 Python 3.12。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m app
```

双击 `run.pyw` 可以从源码打开软件，适合日常界面测试。Windows 的 `.pyw` 文件关联需要指向已安装项目依赖的 Python；需要固定使用项目虚拟环境时，可以执行：

```powershell
.venv\Scripts\pythonw.exe run.pyw
```

## 构建

在仓库根目录运行 `.\build.bat`。正式构建要求当前提交带有同版本标签。尚未发布的本机改动可用 `.\build.bat --preview`，对应版本标签须已在当前提交的历史中。构建包括依赖安装、应用打包、静态检查和绿色 ZIP 生成。安装了 Inno Setup 时也会生成安装包。正式版和预览版都归档到根目录的 `release/`，检查完成前不要清理暂存目录。正式版遇到同名但内容不同的文件会停止，测试请使用 `--preview`。

| 产物 | 位置 |
| --- | --- |
| 目录式程序 | `release/.stage/ZhiXuPDF/`，使用时保留整个目录 |
| 安装包 | `release/vX.Y.Z/ZhiXuPDF-Setup.exe` |
| 绿色版 | `release/vX.Y.Z/ZhiXuPDF-Portable-vX.Y.Z.zip` |
| 校验文件 | `release/vX.Y.Z/SHA256SUMS.txt` |
| 本机测试和预览 | `release/preview/vX.Y.Z/时间戳/` |
| OCR 发行包 | `release/ocr/vX.Y.Z/ZhiXuPDF-OCR-win-x64.zip` |
| 商店发行包 | `release/msix/vX.Y.Z/构建标识/` |
| 静态检查报告 | `build/build-report.json` |

打包随程序提供 `_internal/licenses/` 和 `SOURCES.txt`，记录实际依赖和对应源码。更改核心依赖时核对上游许可。OCR 包独立构建和分发，组件兼容性及构建方法见 [OCR 说明](OCR.md)。发版和镜像同步见 [仓库维护](REPOSITORY.md)。

## 验证

```powershell
.venv\Scripts\python.exe -m compileall -q app packaging run.py run.pyw
.venv\Scripts\python.exe packaging/repo_lint.py
.venv\Scripts\python.exe packaging/sync_translations.py --check --require-complete
.venv\Scripts\python.exe -m pytest -q --basetemp build/tests
```

按改动运行对应回归。Windows CI 按模块运行测试，生成 JUnit 报告，并检查基础应用、安装器与独立 OCR 包。需核对本机安装器时，可以运行 `python packaging/verify_exe.py --skip-runtime --installer release/.stage/ZhiXuPDF-Setup.exe`。

正式发布时按改动范围安排实机验收：

- Windows 安装、升级和卸载。用前一正式版验证覆盖更新、设置和 OCR 保留。涉及资源管理器入口时，验证多选、菜单登记和卸载清理；涉及便携版时，验证独立设置和移动目录后的登记修复。
- Word 导出。用 Microsoft Word 实际打开、逐页检查并编辑保存。核对文字、行列、分页、图章和插图，记录输入样本和编辑器版本。
- 实体打印。用目标驱动核对纸张、缩放、双面和取消行为。
- 阅读、审阅和窗口行为。在目标 Windows 显示缩放下核对快速滚动、停稳清晰度与关闭响应。性能对比固定电脑、窗口尺寸、显示比例和样本。

真实业务样本须获授权，样本及其派生文件保存在本地。

## 本机排障

- 阅读启动和性能日志默认关闭。启用时使用 `PAGEARK_STARTUP_LOG` 或 `PAGEARK_READING_LOG` 指定本地日志文件。首屏对比使用实际可阅读的首次绘制指标 `first_readable_painted`。阅读日志记录事件时差、队列、渲染和缓存数据。
- `packaging/benchmark_startup.py` 测量启动。`packaging/benchmark_annotations.py` 可以先生成批注测试输入，再用同一份输入对比两份源码。两个脚本均可用 `--help` 查看参数。
- 原生 Word 验收位于 `tests/test_word_fidelity_office.py` 和 `tests/test_word_native_export.py`。涉及实际 Office 时，使用安装了对应版本的隔离 Windows 环境。
- 翻译更新见 [多语言维护](LOCALIZATION.md)。用户操作与功能边界见 [使用指南](USAGE.md)。

### Windows 启动基线

在同一台机器上固定输入、窗口逻辑尺寸、阅读布局和缩放。以下命令各运行一组独立进程。去掉 `--executable` 和路径即可测源码。

```powershell
$python = '.\.venv\Scripts\python.exe'
$exe = 'release\.stage\ZhiXuPDF\ZhiXuPDF.exe'
& $python packaging/benchmark_startup.py --executable $exe --samples 7 --output build/empty.json
& $python packaging/benchmark_startup.py --executable $exe --with-pdf --samples 11 --output build/text.json
& $python packaging/benchmark_startup.py --executable $exe --scan --samples 7 --output build/scan.json
& $python packaging/benchmark_startup.py --executable $exe --second-open --samples 7 --output build/second.json
& $python packaging/benchmark_startup.py --executable $exe --resident --samples 5 --idle-seconds 5 --output build/resident.json
& $python packaging/benchmark_startup.py --executable $exe --resident-home --samples 5 --output build/resident-home.json
& $python packaging/benchmark_startup.py --executable $exe --trace --samples 3 --output build/trace.json
```

脚本在 `release/preview/` 下使用临时绿色副本，关闭自动检查和阅读历史，不读取原配置。测试样本为 12 页简单文字或一页 300 DPI 合成扫描件。每组保留首轮、全部样本的中位数 `median` 及去掉首轮的 `median_after_first`。复制程序和首次启动都可能影响文件缓存，未清理系统缓存，首轮不能当作重启电脑后的冷启动。

新版使用跨进程单调时钟。已有可读埋点的旧目录包支持基础测量，标记为 `external_poll`，从进程启动到里程碑的时间包含外部轮询延迟。指定缩放、固定窗口尺寸、二次打开和渲染追踪需要包含新版埋点的目录包。

- 空窗看 `window_painted_ms`，直开看 `first_readable_ms`，均从启动进程前计时。`window_visible_ms` 是外部轮询观察值，`first_page_ms` 只代表预览图片就绪。二次打开时，首份文档可读后等待一秒，再启动新进程发送另一份同内容文件，分别报告收到确认的 `forward_ms` 和原窗口中新文档可读的 `second_readable_ms`。
- `--resident` 在隔离配置中开启快速启动。关窗后等到文档和缓存释放、托盘可用且没有可见主窗口，再采样原进程的工作集和专用提交量（MiB）。`idle_core_pct` 按一个逻辑核心的容量折算。每轮从启动转发进程前计到原进程新文档实际可读，文档序号在新窗口中可重新从 1 开始，须按时间分隔。结束前关闭测试副本的快速启动并验证进程正常退出。不要把转发确认或托盘准备时间当作首屏时间。
- `--resident-home` 单独测量无文档的首页。比较 `window_painted_ms` 与 `second_window_painted_ms`，后者从再次启动程序计到托盘恢复后的首页绘制。
- 默认使用系统缩放。加 `--scale 125` 只改变本次 Qt 进程的缩放，按实际窗口的 `display.dpr` 验证，无需更改系统设置。可用 `--size 1440 980`、`--panels` 和 `--layout spread` 分别指定窗口逻辑尺寸、固定左右面板和双页布局。跨机器比较时保留 CPU、内存、屏幕、程序和样本摘要，用 `--storage NVMe` 等标注测试目录所在盘的类型。
- `--trace` 单独采集，避免把附加日志的开销混入基线。`previews` 按实际完成的整页渲染任务归并，页码从 1 开始。以首屏可读为零点，`before` 为此前完成，`overlap` 为跨过该时刻，`after` 为此后启动。相同任务可收到多次请求，`delivered` 表示结果传给界面，不能据此判断图片已经显示。详细模式继续观察约 700 毫秒。

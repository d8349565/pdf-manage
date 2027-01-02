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

内置朗读使用 [mili-tts v0.3.7](https://github.com/kevinzhow/mili-tts/tree/v0.3.7) 的原生 Rust 接口。打包时自动构建。从源码体验内置音色时，请先准备 Windows x64 Rust 稳定工具链和下文的 pefile 依赖，再执行 `.venv\Scripts\python.exe packaging/build_mili.py`。首次构建会获取锁定的 Rust 依赖，下载并校验约 7.4 MB 的模型。缓存齐全后可加 `--offline`。

生成的 `build/mili/release/zhixu-mili.exe` 包含双语主模型、三种音色和多音字模型，随主程序打包。朗读时通过本机管道传递文字和 24 kHz 单声道音频。内置朗读不可用时，程序会尝试使用 Windows 本机语音。构建和运行均不再依赖独立朗读语音包，离线 OCR 组件仍按原流程管理。

“我的工作流”使用 PyQt6 原生窗口、WebView2 子窗口和随应用提供的 HTML。源码下使用这个功能时，需要 Windows x64、Microsoft Edge WebView2 运行时和 Rust 稳定工具链。构建程序会自动编译桥接库。开发时请在首次运行或更改桥接源码后执行以下命令。

```powershell
.venv\Scripts\python.exe -m pip install pefile==2024.8.26
.venv\Scripts\python.exe packaging/build_workflow.py
```

桥接库位于 `build/workflow-webview/release/`。有 MSVC 构建工具时使用 MSVC，否则需已安装 Rust 的 `stable-x86_64-pc-windows-gnu` 工具链。脚本负责选择链接器、校验导入和收集必要的加载器。首次构建会获取锁定依赖，缓存齐全时可用 `--offline`。静态页面在 `app/workflow_web/`，无需安装 Node 或启动服务。页面只编辑流程参数，文件访问、权限、识别、核对和提交由宿主完成。

#### 工作流模块

- 现有模块能完成的需求，直接交付一个 UTF-8 的 `.workflow.json` 文件。格式可参考[申报材料压缩](../app/workflow_templates/submission.workflow.json)和[每两页拆分](../app/workflow_templates/two-pages.workflow.json)。普通分享文件无需改源码、登记菜单或重打安装包。只有随软件分发的初始模板才放进 `app/workflow_templates/`。
- 顶层 `format` 为 `zhixu.workflow`，`version` 为整数 1，另有 `name`、有序的 `steps`、可选的 `output` 和 `ocr`。步骤用 `kind` 引用 `workflowmodules.MODULES`，省略参数时沿用模块默认值。压缩上限 `limit_bytes` 是不含边界的字节数，精度为 10,000 字节。分类使用 `branches` 和 `other`，各自包含 `steps`。输出包括 `open`、`review_all`、`conflict`、`action` 和可选的 `print`。
- `output.action` 默认 `save`，`print` 仅打印，`both` 先保存再打印。纯打印允许空的 `steps`。打印参数见 `workflowoutput.PRINT_DEFAULTS`，导入导出不允许 `printer` 和驱动数据。仅打印时不解析目标目录，复用处理后的页面。保存并打印只使用本次完成且复核过的输出文件。本地保存的 `print.delivery` 默认为 `preview`。仅用户选择固定打印机、启用 `direct` 且从首页直接拖入已保存流程时，才允许免预览提交一次。测试预览、点击选文件或导入分享模板均不携带直接打印授权。提交后不自动重试。
- 交付前用 `workflowtemplates.read(path)` 检查目标文件，返回值的 `summary` 是首页步骤摘要。该方法不保存配置或运行任务。分享格式独立于本机存储版本，导入会重新分配步骤标识。用户确认后才创建本地副本并绑定识别规则。导出按白名单提取 OCR 参数，不复制来源文件名、样本或配置里的扩展元数据。
- 首页按钮可绑定已保存的工作流或内置模板。保存的流程按托管文件名存储显示偏好，执行前复核文件位置与版本。内置模板用独立的稳定标识，运行时由 `workflow.template` 建立新定义，编辑后可另存。只有拖到具名按钮上的文件才在执行窗口就绪时自动开始一次。
- “申报材料压缩”复用压缩写入器和子文件夹模块。按每个成品的实际字节数做严格上限检查，未达标的临时文件不提交。只包含大小限制和固定子目录、未启用保存前确认的流程可以逐份交付。拆分、字段判断、重复检查等组合仍走整批核对逻辑。
- `workflowui.WorkflowDialog` 负责编辑与单份预览。样本不转交给执行窗口。编辑器的试读始终传入 `first_only=True`，写入器也拒绝预览任务。`workflowrun.WorkflowRunner` 使用独立的 WebView2 窗口和独立的文件清单。网页只传选择序号和按钮事件，文件路径由宿主从当前 PDF、系统拖放和文件选择框获取。
- `workflowhost.launch` 为每个阅读窗口维护一个独立工作流进程。重复打开通过私有管道唤回当前对话框，阅读器保留外部打开请求的接收权。关闭时通过事件请求取消，子窗口由内向外退出，阅读器异步完成关闭或快速启动驻留。放弃退出会恢复阅读器。打包入口在启动 Qt 之前处理进程分派。
- 同批全文 OCR 和已保存配置的识别共用 `workflowcompute.RecognitionWorker`。分析、渲染和逐页校验在独立进程运行。取消通过事件传递，结束时回收工作进程。只有宿主提交最终文件。
- 执行前校验命名配置和来源，按实际文件占用生成计划。`review_all` 控制执行窗口是否在保存整批前确认一次，不再产生文档异常。用户明确勾选后才更新已保存流程的偏好。需要人工处理或排除页面时才进入详细核对。整批就绪时调用 `workflowcommit.commit_pending`，部分写入失败时沿用已完成记录，禁止重写成功项。

- `app/workflowmodules.py` 的 `MODULES` 是内置模块目录。用固定的 `kind` 注册名称、参数类型和默认值、编辑器类型、顺序依赖、分支范围与处理函数。`catalogue()` 只把可序列化的描述传给 WebView2。添加同类型模块时复用现有编辑器，新增参数交互时再扩展 `editor.js`。浏览器不能指定执行函数或配置文件路径。
- `workflowlibrary.definition()` 按白名单读取流程。版本 2 的输入节点只标识入口。读取版本 1 时将非整份的分组规则转换为显式拆分步骤，保留原配置绑定、分支和输出设置。打开和列举不会改写磁盘文件。
- `workflow.validate()` 检查启用的模块、顺序、每条路径的重命名次数及上游可用字段。`compile_pipeline()` 排除停用模块。`partition` 按源文件计算每份原页，`prepare` 准备页面与字段，`compose` 按用户顺序生成名称和目录。拆分前后使用不同的页数、范围和序号。核对时修改字段只重新计算规则和输出计划。
- 拆分与全文 OCR 可交换位置。全文 OCR 保留原页索引，只识别需要的页，生成任务专用临时副本供下游读取，关闭任务时清理。字段提取按分份结果读取，既可独立按需识别，也可使用 OCR 副本。只在最终提交时发布用户可见的成品。
- 当前每条主流程最多使用一次“拆分 PDF”“让扫描件可搜索”“识别指定内容”“检查重复项”和“按条件分开处理”。分支可使用“重命名”“给文件名加字”和“保存到子文件夹”，汇合后继续执行公共步骤。暂不支持循环、嵌套分类或一份材料同时输出多种成品。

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

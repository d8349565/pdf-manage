# 入库范围

仓库只保存别人运行、构建和维护纸序 PDF 所需的文件。

| 入库 | 留在本机 |
| --- | --- |
| 应用源码、启动入口 | 虚拟环境和下载的依赖 |
| 测试代码 | 真实 PDF、Word、Excel 和其他业务数据 |
| 依赖清单、构建脚本、安装器配置 | EXE、安装包、构建报告和日志 |
| 应用图标、合成材料演示截图、`LICENSE` 与第三方许可说明 | 私人赞赏图片、真实文档截图 |
| README、更新记录、本页与开发说明 | 本机配置、密钥、令牌、编辑器与 AI 工具配置 |
| `.gitignore`、`.gitattributes` | 私人开发记录、旧验收记录、旧提交历史备份 |

`.gitignore` 使用明确允许的文件范围。新增项目资源或说明时，需要同时检查内容并更新允许规则。忽略规则不会自动移除已经跟踪的文件。

赞赏图片位于本机的 `app/assets/donation.png`，不进入 Git 源码仓库。本机打包时如存在该图片，会将它带入程序和安装包，显示微信赞赏区；从公开源码构建且没有该图片时，自动隐藏赞赏区。

## 初始化 GitHub 仓库

发布快照使用单独的根提交，提交描述为“初始化仓库”，标签 `v0.1.0`，不带入旧提交中的私人邮箱和开发记录。旧历史在本机留作备份。

推送时只推送准备好的初始化分支与 `v0.1.0`。不要将旧分支、旧标签或本机历史备份一并公开。

生成的程序和安装包适合放在 GitHub Releases，而不是源码仓库。发布前单独检查待上传的文件。

OCR 增强包单独分发，包含模型、字符字典和推理运行库。源码仓库仅保存接口、固定依赖、模型校验值、构建脚本及许可说明；
不接收 ONNX 权重、下载缓存、增强 ZIP、基础程序目录或安装 EXE。
增强包默认安装到 `%LOCALAPPDATA%/ZhiXuPDF/ocr/`，也可在“文件 → 应用设置 → 存储管理”选择其他磁盘。
任务缓存与默认输出位置可独立设置；安装器不打入 OCR 组件，主程序卸载也不会自动删除独立组件或用户选择的存储目录。

## 正式发布与蓝奏云同步

每次正式发布同时提供安装器 `ZhiXuPDF-Setup.exe` 和同版绿色包 `ZhiXuPDF-Portable-vX.Y.Z.zip`。绿色包复用同一份目录式程序，只添加便携标记和使用说明；不改变安装器原有流程，不包含个人设置、缓存或 OCR 模型。构建和校验脚本为 `packaging/make_portable.py`、`packaging/verify_portable.py`；所有安装器仍直接生成到固定的 `dist-installer/ZhiXuPDF-Setup.exe`。

每次正式发布后，安装 EXE 和绿色 ZIP 必须一起同步到蓝奏云既有 `ZhiXuPDF-Setup` 文件夹，作为发布流程的一部分。安装器使用 `ZhiXuPDF-Setup-vX.Y.Z.exe`，绿色包使用 `ZhiXuPDF-Portable-vX.Y.Z-绿色版.zip`。复用该版 GitHub Release 已验证的对应附件，仅创建改名副本，逐个核对字节及 SHA-256，不为同步重新构建。

通过蓝奏云官方管理网页复用现有登录会话上传；登录失效时，请用户在页面中完成验证。上传前分别检查两类同版文件，已存在且核验一致的直接复用，只补传缺失的附件，保留历史版本。

安装包和绿色版均完成网页文件名、显示大小核对，并分别取得分享链接后，才算同步完成。发布结果应同时报告两类附件的同步状态和链接；有一类受阻时，明确列出尚未完成的附件。

## 正式发布与 Gitee 同步

GitHub 是正式发布源。每次 GitHub 正式发行版公开并回读后，立即从发布机把同版标签和原始附件同步到 Gitee。这一步是正式发布的一部分。Gitee 普通仓库的上限为单附件 100 MB、全部附件 1 GB。[Gitee 发行版说明](https://help.gitee.com/repository/release/create)

### 本机凭据

Gitee 私人令牌须有权向 `ldzfy/pdf-manage` 推送标签、发布发行版和上传附件。令牌的唯一持久化位置是发布机上当前 Windows 用户的环境变量 `GITEE_TOKEN`。发版时用 `[Environment]::GetEnvironmentVariable('GITEE_TOKEN', 'User')` 读取，仅在本机发布进程内使用，用完清除进程中的临时值。操作记录只显示结果，令牌值只用于向 Gitee 认证。

读取 GitHub 发行信息时可复用已有的 `gh` 登录。将 `gh auth token --hostname github.com` 的输出直接赋给本机发布进程的 `GITHUB_TOKEN`，用于 GitHub API 查询。

### 每次发布

1. 回读 GitHub 正式发行版，确认包含安装 EXE、同版绿色 ZIP、OCR ZIP 和 `SHA256SUMS.txt`。发生 OCR 组件兼容变化时，按实际包清单更新 `OCR_COMPATIBILITY` 及 `OCR_PACKAGE` 的官方标签、大小和摘要。
2. 用 `git ls-remote` 核对 GitHub 和 Gitee 的同名标签指向。注释标签以 `refs/tags/vX.Y.Z^{}` 给出的提交为准。Gitee 标签指向相同提交时直接复用，指向不同时停止并核对。缺少标签时，先确认本机标签和 GitHub 一致，再向 `https://gitee.com/ldzfy/pdf-manage.git` 仅推送 `refs/tags/vX.Y.Z:refs/tags/vX.Y.Z`，推送后回读提交。推送前用本机令牌生成临时 HTTPS Basic 请求头，通过 `--config-env=http.https://gitee.com/ldzfy/pdf-manage.git.extraHeader=ZHIXUPDF_GITEE_AUTH_HEADER` 传给 Git。推送参数用 `--no-follow-tags`，并保留已有分支和标签。
3. 在仓库根目录打开本机发布终端，将 `GITEE_TOKEN` 注入该进程，运行 `.\.venv\Scripts\python.exe -B packaging/sync_gitee.py --tag vX.Y.Z`，把 `vX.Y.Z` 换成本次正式标签。脚本从 GitHub 取原包，只补 Gitee 缺少的附件，并匿名直连下载校验大小和 SHA-256。OCR 增强包的 SHA-256 已有一致文件时，复用其 Gitee 下载链接。遇到同名文件校验失败时，查清原因后再继续同步。
4. 回读 Gitee 公开发行页，确认正式发行版、标签指向的提交、安装版、绿色版、校验文件和 OCR 下载入口。全部校验通过后，在发布结果中给出 Gitee 发行页链接。[Gitee 国内备用发布页](https://gitee.com/ldzfy/pdf-manage/releases)

### 应用内更新验收

应用从 GitHub 或 Gitee 的公开正式发行版检查更新。Gitee 发行版列出 `ZhiXuPDF-Setup.exe` 和同版 `SHA256SUMS.txt` 后即可进入安装版更新流程。附件校验失败时，用同一标签重新运行同步脚本回读。

安排应用内升级验收时，在隔离的 Windows 环境选择 Gitee 为默认更新来源，检查版本、下载、校验和安装，并记录升级后的版本、设置与 OCR 结果。清理旧发行版附件前，核对客户端和发行说明中仍在使用的下载地址，并取得授权。

### 手动下载与升级

在 [Gitee 国内备用发布页](https://gitee.com/ldzfy/pdf-manage/releases)选择要安装的正式版本。安装版下载 `ZhiXuPDF-Setup.exe`，关闭旧程序后覆盖安装到原位置。绿色版下载对应的 `ZhiXuPDF-Portable-vX.Y.Z.zip`，按[绿色版更新说明](USAGE.md)处理。

## 每次提交前

检查暂存文件清单和内容，确认没有真实文档、凭证、私人图片或本机路径。新提交的作者邮箱使用公开的 GitHub noreply 邮箱，避免把私人邮箱写入提交记录。

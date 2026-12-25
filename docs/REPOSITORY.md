# 入库范围

公开文件范围由 `.gitignore` 定义，仓库检查覆盖已跟踪的文件。新增截图时使用合成材料，并人工核对画面中可辨认的信息。

“支持作者”页面可从首页、帮助菜单、“关于”窗口或“查找功能”打开。本机打包时会按需包含 `app/assets/donation.png`，该图片不进入 Git 仓库。缺少图片时，页面隐藏微信赞赏码和留言提示，保留开发者寄语、项目历程和特别鸣谢。

鸣谢名单只保存用于展示的昵称，不提交账单、金额或原始留言。项目天数按首次提交日期和本机日期计算。打包时从完整 Git 历史提取最新提交日期和累计提交次数，无法取得完整历史时省略提交统计。

## 正式发布与 Gitee 同步

GitHub 是正式发布源，Gitee 是国内备用发行页。GitHub 正式发行版公开并回读后，从发布机把同版标签和已验证的原始附件同步到 Gitee。Gitee 普通仓库的上限为单附件 100 MB、全部附件 1 GB。[Gitee 发行版说明](https://help.gitee.com/repository/release/create)

每次正式发布提供安装器 `ZhiXuPDF-Setup.exe` 和同版绿色包 `ZhiXuPDF-Portable-vX.Y.Z.zip`，并核对两个包均来自同一候选。绿色包复用目录式程序，添加便携标记和使用说明。构建和校验脚本为 `packaging/make_portable.py`、`packaging/verify_portable.py`。在根目录运行 `.\build.bat`，从 `release/vX.Y.Z/` 选取安装器、绿色包和 `SHA256SUMS.txt`。安装器与绿色包先在 `release/.stage/` 检查，再按版本归档。目录规则见 [AGENTS.md](../AGENTS.md#本机打包与清理)。

发布说明和更新记录沿用“新增”“优化”“修复”“说明”的纯文本条目，便于应用内阅读。安装包从发行页附件下载。Gitee 复用兼容 OCR 包时，脚本在说明中写明对应版本，完整页面可从应用内的“完整发布说明”打开。

### 本机凭据

Gitee 私人令牌须有权向 `ldzfy/pdf-manage` 推送标签、发布发行版、上传附件并按已确认的规则清理旧发行版。令牌的唯一持久化位置是发布机上当前 Windows 用户的环境变量 `GITEE_TOKEN`。发版时用 `[Environment]::GetEnvironmentVariable('GITEE_TOKEN', 'User')` 读取，仅在本机发布进程内使用，用完清除进程中的临时值。操作记录只显示结果，令牌值只用于向 Gitee 认证。

读取 GitHub 发行信息时可复用已有的 `gh` 登录。将 `gh auth token --hostname github.com` 的输出直接赋给本机发布进程的 `GITHUB_TOKEN`，用于 GitHub API 查询。

### 每次发布

1. v1.6.1 首次发布原生引擎 OCR 包，附件为安装 EXE、绿色 ZIP、OCR ZIP 和 `SHA256SUMS.txt`。校验文件列出三项摘要。后续主程序版本默认复用 [v1.6.1 的 OCR 包](https://github.com/d8349565/pdf-manage/releases/download/v1.6.1/ZhiXuPDF-OCR-win-x64.zip)，无变化时只上传主程序的两个包和校验文件，在说明中注明共享包入口。校验文件仍须包含共享 OCR 包的摘要，本地原包保存在 `release/ocr/v1.6.1/`。仅当 OCR 包变化时才发布新包，按实际清单核对 `OCR_COMPATIBILITY`、`OCR_PACKAGE`、同步脚本的共享包版本和保留规则及中英文 README。旧客户端依赖的 v1.3.4、v1.6.0 OCR 包须保留。
2. 用 `git ls-remote` 核对 GitHub 和 Gitee 的同名标签指向。注释标签以 `refs/tags/vX.Y.Z^{}` 给出的提交为准。Gitee 标签指向相同提交时直接复用，指向不同时停止并核对。缺少标签时，先确认本机标签和 GitHub 一致，再向 `https://gitee.com/ldzfy/pdf-manage.git` 仅推送 `refs/tags/vX.Y.Z:refs/tags/vX.Y.Z`，推送后回读提交。推送前用本机令牌生成临时 HTTPS Basic 请求头，通过 `--config-env=http.https://gitee.com/ldzfy/pdf-manage.git.extraHeader=ZHIXUPDF_GITEE_AUTH_HEADER` 传给 Git。推送参数用 `--no-follow-tags`，并保留已有分支和标签。
3. 在仓库根目录打开本机发布终端，将 `GITEE_TOKEN` 注入该进程，运行 `.\.venv\Scripts\python.exe -B packaging/sync_gitee.py --tag vX.Y.Z --prune-old-releases`，把 `vX.Y.Z` 换成本次正式标签。脚本从 GitHub 取原包，只补 Gitee 缺少的附件，并匿名直连下载校验大小和 SHA-256。兼容版本已有相同的 OCR 包时会复用。遇到同名文件校验失败时，查清原因后再继续同步。
4. 最新版附件校验成功后，脚本清理 Gitee 的旧正式发行版和对应附件，`v1.3.4`、`v1.6.0` 和 `v1.6.1` 在不再是最新版时各自单独保留 OCR 兼容包，供已安装的客户端继续下载。回读时确认最新版安装器、绿色包、校验文件、OCR 下载入口和清理结果，再给出 Gitee 发行页链接。遇到清理失败时，先回读发行版状态，再用同一最新版标签继续同步。[Gitee 国内备用发布页](https://gitee.com/ldzfy/pdf-manage/releases)

### 应用内更新验收

应用从 GitHub 或 Gitee 的公开正式发行版检查更新。Gitee 发行版列出 `ZhiXuPDF-Setup.exe` 和同版 `SHA256SUMS.txt` 后即可进入安装版更新流程。附件校验失败时，用同一标签重新运行同步脚本回读。

安排应用内升级验收时，在隔离的 Windows 环境选择 Gitee 为默认更新来源，检查版本、下载、校验和安装，并记录升级后的版本、设置与 OCR 结果。如果 OCR 的下载版本发生变化，先核对已有客户端仍在使用的兼容包，再调整保留规则。

### 手动下载与升级

在 [Gitee 国内备用发布页](https://gitee.com/ldzfy/pdf-manage/releases)选择要安装的正式版本。安装版下载 `ZhiXuPDF-Setup.exe`，关闭旧程序后覆盖安装到原位置。绿色版下载对应的 `ZhiXuPDF-Portable-vX.Y.Z.zip`，按[绿色版更新说明](USAGE.md)处理。

## 每次提交前

检查暂存文件清单和内容，确认没有真实文档、凭证、私人图片或本机路径。新提交的作者邮箱使用公开的 GitHub noreply 邮箱，避免把私人邮箱写入提交记录。

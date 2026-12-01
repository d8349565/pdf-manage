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

GitHub 是正式发布源。[Gitee 国内备用仓库](https://gitee.com/ldzfy/pdf-manage)从 GitHub 公开仓库导入。首次同步目标为当前已发布的 `v1.3.1`，后续可指定任一已在 GitHub 发布的正式标签。同步 Git 标签后仍需单独同步发行版附件。Gitee 普通仓库当前的上限为单附件 100 MB、全部附件 1 GB。[Gitee 发行版说明](https://help.gitee.com/repository/release/create)

### 首次启用

1. Gitee 已从公开的 `main` 建立 `zhixupdf-stable` 分支，用于保存 `stable.json`。发版前将目标标签从 GitHub 同步到 Gitee。脚本会比较两边标签指向的提交，出现差异就停止。首次导入已经带入的标签可直接使用。之后可用 `git push https://gitee.com/ldzfy/pdf-manage.git refs/tags/vX.Y.Z` 单独补标签。
2. 维护者在受控环境生成 RSA-3072 签名密钥。用 `openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out release-signing.pem` 生成，用 `openssl rsa -in release-signing.pem -noout -modulus` 取得公钥。将 `Modulus=` 后的公开十六进制值填入 `app/release_mirror.py` 的 `GITEE_SIGNING_MODULUS`。地址已固定为 `ldzfy/pdf-manage`。公钥为空时，主程序更新走 GitHub，OCR 增强包下载可用 Gitee 上同一标签的 ZIP 作备用，并按程序中固定的大小和 SHA-256 校验。
3. 在 GitHub 仓库的 `gitee-release` 环境中配置 Secrets。`GITEE_RELEASE_SIGNING_KEY` 保存签名私钥，`GITEE_TOKEN` 使用可操作目标仓库 Release 与清单分支的最小权限。密钥与令牌只进入 Secrets，仓库仅保存公开密钥。

### 每次发布

1. 在 GitHub 发布正式版，将同标签同步到 Gitee。GitHub Release 要有安装 EXE、同版绿色 ZIP、OCR ZIP 与 `SHA256SUMS.txt`。发生 OCR 组件兼容变化时，按实际包清单更新 `OCR_COMPATIBILITY` 及 `OCR_PACKAGE` 的官方标签、大小和摘要。
2. 在 GitHub **Actions → Sync stable Release to Gitee → Run workflow** 输入标签，选择 `stage`。流程从 GitHub 取原始附件，核对 GitHub 提供的大小和摘要，只补 Gitee 缺少的文件。已有相同 SHA-256 的 OCR 只引用已有下载地址，脚本完整下载核对。现有同名文件若校验失败，先查原因再补发。
3. 在国内 Windows 关闭系统代理、Clash TUN 等转发，退出 Gitee 登录或用匿名命令。通过 Gitee 发行版页面完整下载正式的 EXE、OCR ZIP、绿色 ZIP 和校验文件。用 `Get-FileHash -Algorithm SHA256 <文件路径>` 与 GitHub 正式发布的摘要逐一比较。命令行可用 `curl.exe -q --noproxy '*' --fail --location --output <本地文件> <附件地址>`，并确认当前默认路由来自实际网卡。
4. 直连验收后再次运行工作流，选择 `publish` 并勾选 `windows_accepted`。脚本重新核对所有必需附件，最后一次性更新签名清单。同步期间失败会保留原清单。网络在提交清单时断开，可重跑相同标签核对结果。手动入口也适用于由 GitHub Actions 的 `GITHUB_TOKEN` 创建的 Release。[GitHub 工作流触发规则](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
5. 在装有双源功能的隔离 Windows 测试环境中，只让 GitHub 域名不可达，并验证软件里检查新版、下载、校验后确认安装。记录升级后版本、选定的设置以及已有 OCR 的识别结果。最好分别记录宽带与手机热点。模拟测试结果单独记录。

签名清单只列最近三个已验收正式版。工作流会列出更早版本的 EXE 和绿色 ZIP 供人工清理。清理前核对这三个版本和仍支持的客户端引用，保留仍被引用的 OCR 原下载地址及所属 Release。首轮只同步和核验附件。

### 旧版手动升级

在 [Gitee 国内备用发布页](https://gitee.com/ldzfy/pdf-manage/releases)选择已公布、明确支持双源的正式版本。安装版下载 `ZhiXuPDF-Setup.exe`，关闭旧程序后覆盖安装到原位置。绿色版下载对应的 `ZhiXuPDF-Portable-vX.Y.Z.zip`，按[绿色版更新说明](USAGE.md)处理。`v1.3.1` 的原包可用于手动升级到 `v1.3.1`，双源功能需等后续包含本改动和生产公钥的正式版。

## 每次提交前

检查暂存文件清单和内容，确认没有真实文档、凭证、私人图片或本机路径。新提交的作者邮箱使用公开的 GitHub noreply 邮箱，避免把私人邮箱写入提交记录。

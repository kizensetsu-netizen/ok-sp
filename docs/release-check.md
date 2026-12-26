# 发布包校验

正式版和本地便携测试包共用 `tools/verify_release.py` 的同一组检查。命令在仓库根目录运行，Windows 用 `py -3.12`，WSL/Linux 用 Python 3.11 及以上。除 CI 发布用法外均为只读，不删除、不改写任何文件，包括玩家配置。

| 用途 | 命令 |
| --- | --- |
| 构建前检查源码 | `python tools/verify_release.py --preflight --version v0.0.34` |
| 本地便携测试包（ZIP 或解压目录） | `python tools/verify_release.py --portable 包.zip --version v0.0.34-beta.1` |
| 只读复核正式发布目录 | `python tools/verify_release.py --check-only pyappify_dist --version v0.0.34` |
| CI 发布（会改动 pyappify_dist） | `python tools/verify_release.py pyappify_dist`，版本取 `GITHUB_REF_NAME` |

- 返回码 0 为通过，1 为校验失败，2 为参数或环境错误（例如读不到 git 提交）。每项结果逐行列出，失败项写明文件和原因。设置了 `GITHUB_STEP_SUMMARY` 时会把摘要写入 Actions 页面。
- `--version` 省略时取 `GITHUB_REF_NAME`，否则取源码 `VERSION`。发布通道默认取 `RELEASE_CHANNEL`，否则按版本号判断，可用 `--channel` 指定。
- 包内 `working/` 与 `--source-ref`（默认 `HEAD`）对比，工作区未提交的改动不算源码。模板审核摘要随源码变化，核对已发布的旧版本时请在该标签的检出中运行，并传 `--source-ref v0.0.33` 这样的标签。
- 非 Windows 环境无法读取启动器 EXE 的管理员清单，摘要会标「跳过」。正式发布在 Windows 运行，这一项必须通过。

## 检查内容

- **版本**：目标版本、打包源码 `VERSION`、界面显示版本、启动器 `app.json`、`pyappify-package.json`、更新索引、包名和安装包名必须一致。测试版不能进入稳定通道，正式包启动器不能默认跟随测试版更新，测试版不能生成安装包。
- **素材**：通用模板按 `assets/templates.sha256` 的审核摘要逐个核对文件名、内容和自动更新清单，不看总数。旅馆角色图与发布提交逐张一致。
- **受管文件清单**：`pyappify-package.json` 与包内文件一一对应，大小和摘要相符。清单不能接管 `app.json`、`update-settings.json`、`working/configs/` 等玩家数据，升级时保留用户设置。
- **源码**：`working/` 与发布提交逐文件一致（允许 Windows 检出的 CRLF），旧文件、漏文件和改动都会失败。
- **附件**：更新索引的文件名、大小和摘要与 ZIP 相符。正式版须有两个可区分的 PE 安装包和 `SHA256SUMS.txt`。本地便携测试包只核对包本身，允许上游生成的两个 `.cmd` 脚本。
- **路径**：条目只能是 `ok-sp.exe` 和 `data/apps/ok-sp/` 下的 `app.json`、`pyappify-package.json`、`pyappify-launcher.exe`、`python/`、`working/`，大小写须一致。`python/` 根目录只允许内置解释器的已知文件。拒绝大小写重名、`.` 或空路径段、以点或空格结尾、反斜杠、`:`、Windows 保留名和符号链接。解压目录中与 `ok-sp/` 并列的文件也会报出。
- **个人数据**：在整个包内拒绝待核验及归档记录、日志、录像和凭据文件（`python/` 中的 CA 证书 `cacert.pem` 除外），在包根、应用根、`python/` 根和 `working/` 根拒绝 `configs/`、`logs/`、`screenshots/`、`reports/` 等目录。`working/` 中审核清单以外的图片和压缩包按扩展名和文件头拒绝，任务本地日志和素材同样拒绝。
- **未覆盖**：只按路径、扩展名和文件头判断，不扫描文件正文，写进普通文本文件的令牌或账号无法发现。
- **运行要求**：正式包关闭 MCP，`pyappify.yml` 和启动器配置以管理员运行，原生启动器与受管副本一致。

## 快速发布（只准备正式版）

在上游仓库的 Actions 选择「快速发布」，分支选 `main`，填写如 `v0.0.37`。默认只预览。也可在本地更新 `origin/main` 和标签后，在干净的主线目录运行 `python tools/prepare_release.py v0.0.37`。加 `--write` 会更新 `src/config.py`、`tools/stable-versions.txt`、`README.md` 和 `CHANGELOG.md`。

1. 勾选「创建版本 PR」可创建或复用 `release/v0.0.37`。如仓库禁止创建 PR，按摘要里的比较链接手动创建，或允许 Actions 创建 PR 后重跑。已有分支不会被覆盖。
2. 把 `CHANGELOG.md` 中按合并标题分组的草稿改成给玩家看的说明。
3. 摘要里有 Windows 检查链接。首次调度的检查摘要分别列出准备、排队（提交检查到首步启动）和检查用时。修改后以最新主线和 PR 提交的检查为准，按[贡献说明](../CONTRIBUTING.md#分支与协作)独立核对工作流和合并结果，通过后由维护者 Squash 合并。
4. 合并后先核对 PR 页的合并提交号。用 `git rev-parse "<合并提交>^1" "<合并提交>^{tree}"` 对照通过检查的主线和文件树。只在一致时给该合并提交打本地标签。用 `git rev-parse "refs/tags/v0.0.37^{commit}"` 确认正是该提交，再推送这个标签。任何一项不符都先停下复核。快速发布不会打标签或发布。

## 发布流程

`release.yml` 先运行 `--preflight`，构建后运行 CI 发布用法，测试通过后再用 `--check-only` 复核，任一失败都不会执行发布步骤。新增通用图片需要同时更新 `IMAGES` 白名单或模板清单。

在 Actions 的「Windows x64 发布」选 `main`，填已有标签（如 `v0.0.36`）手动运行，可演练打包、五组包内测试，以及发布前的下载和复核，不会发布或同步到 Mirror酱。不同标签不能互用缓存，在 `main` 演练一次可让后续标签复用相同配置的启动器和下载文件。要强制完整构建，先把仓库的 Actions 变量 `RELEASE_NO_CACHE` 设为 `true`，运行后删除该变量。

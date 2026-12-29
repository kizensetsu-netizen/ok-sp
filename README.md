<p align="center">
  <img src="assets/ok-sp.png" width="160" height="160" alt="ok-sp 金色侦探图标">
</p>
<h1 align="center">ok-sp</h1>

<p align="center">QQ 交流群 <strong>698130590</strong></p>
<p align="center">想参与 ok-sp 开发，建议先加入 QQ 交流群联系维护者。项目已整理好资源库，进群后可以先沟通开发方向和所需资料。</p>

<p align="center">
  基于 <a href="https://github.com/ok-oldking/ok-script">ok-script</a> 的《白银之城》国服 PC 日常助手<br>
  A visual daily assistant for Silver Palace on Windows, built with <a href="https://github.com/ok-oldking/ok-script">ok-script</a>.
</p>

<p align="center">
  <img alt="Windows x64" src="https://img.shields.io/badge/platform-Windows%20x64-3777af">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-76a9ce">
  <img alt="ok-script 3.0.26" src="https://img.shields.io/badge/ok--script-3.0.26-b56c26">
  <img alt="v0.0.42 正式版" src="https://img.shields.io/badge/stable-v0.0.42-238636">
</p>

<p align="center"><a href="docs/README.en.md">English</a> · <strong>简体中文</strong></p>
<p align="center">
  <a href="#下载与更新">下载与更新</a> ·
  <a href="https://github.com/Xicheng-Z/ok-sp/releases/latest">最新正式版</a> ·
  <a href="docs/unified-daily.md">日常使用说明</a> ·
  <a href="TEST-RESULT.txt">测试记录</a> ·
  <a href="docs/launch.md">公测研究</a> ·
  <a href="THIRD_PARTY.md">版权与许可</a>
</p>

## 下载与更新

### OK-SP v0.0.42 正式版

[下载 Windows x64 便携包](https://github.com/Xicheng-Z/ok-sp/releases/download/v0.0.42/ok-sp-win32-Windows-full-v0.0.42.zip) · [安装包与更新说明](https://github.com/Xicheng-Z/ok-sp/releases/tag/v0.0.42)

### v0.0.42 网盘下载

| Windows x64 便携版 | 提取码 |
| --- | :---: |
| [夸克网盘](https://pan.quark.cn/s/c4b142a03512) | 无需提取码 |
| [百度网盘](https://pan.baidu.com/s/1BEln2cfbqQ2i-bbAILypaA) | `qv9c` |
| [迅雷云盘](https://pan.xunlei.com/s/VP9zwg5kTtygZGnjyLx7W8U9A1?pwd=zbdy) | `zbdy` |

便携包 SHA-256 为 `256c6ce2e4f9b6525015de65b07fa6b87a273bc2f6c819c6b74a1bb1da1b7a10`。

### 启动便携版

完整解压 ZIP 后，双击与 `data` 文件夹同级的 `ok-sp.exe`。不要在压缩包内运行，也不要单独拖出或重命名 `ok-sp.exe`。

如果便携版出现「正在安装应用」（可能提示 `Failed to fetch updates for …\repo`），说明启动器没认出便携包。请关闭安装窗口，保留原目录。把整个 ZIP 重新解压到 OneDrive 不同步的本地空文件夹，再从新目录启动。

原有设置和待核验记录不会自动迁移。换目录前请先在原目录核对待核验的奖励是否到账，避免重复领取。

### 其他下载方式

- [GitHub 最新正式版](https://github.com/Xicheng-Z/ok-sp/releases/latest) 提供免费安装包和便携包。[查看历史版本与更新记录](https://github.com/Xicheng-Z/ok-sp/releases)。
- [Mirror 酱](https://mirrorchyan.com/zh/projects?rid=Xicheng-Z_ok-sp) 下载需要有效 CDK。

HTTP 安装版和便携版每次打开助手时会在后台检查一次正式版。发现新版时，主窗口会显示版本号。点「查看更新」可到「关于」看更新内容，点「更新」才会下载。任务运行时请等任务结束再更新。

也可以在「关于」手动点「检查更新」。图形启动器版在启动器里更新。

### 用 OK 脚本管家安装和自动更新

[OK 脚本管家](https://github.com/ok-oldking/ok-manager/releases/latest)从 **v0.1.57** 起收录本项目，版本在管家「关于」页查看，较旧时先在「关于」→「检查更新」更新管家。

1. 「项目管理」→「添加项目」→「内置项目…」→「白银之城 ok-sp（Xicheng-Z）」。同名的 ok-sp 请按括号里的作者区分，本项目是 Xicheng-Z。
2. 选来源前先看电脑上有没有 ok-sp：已有时优先选「使用本地已有安装」并选原目录，配置和待核验记录保留在原处。原目录未处理的待核验记录不会随新安装迁移；改用新目录或试用测试版前，先在原目录处理完并确认到账，否则可能重复领取。
3. 「选择来源」：「从 GitHub 下载」免费；「从 Mirror酱 下载」需要 CDK；已有 ok-sp 时选「使用本地已有安装」。
4. 展开项目卡片，勾选「运行前自动更新」，再打开「加入队列」开关。

管家只跟随正式版，看不到测试版。用「自定义脚本」添加的 ok-sp 不能自动更新。旧版管家、同名项目、已有本地安装的排查顺序，以及手动试用测试版的方法见[管家安装与更新说明](docs/ok-manager.md)。

## 快速开始

1. 启动 `ok-sp.exe` 即可打开助手。简中 PC 客户端建议使用无黑边的 16:9 窗口，优先 1920×1080。分辨率不对（如 1920×1200）时，点开始后游戏上方会提醒怎么改；「高级」里的 **分辨率不对时自动改** 开着时，助手会直接改成屏幕放得下的标准尺寸（4K、2K、1080p，小屏幕更小）。
2. 选择「任务 → 一键日常」，在「全部」里勾选本轮要做的项目，切到「已选」核对顺序，再点右上角的「运行」。游戏未打开时，助手会尝试通过官方启动器启动并连接，启动器位于前台时会点击一次「开始游戏」。需要登录或更新时请手动完成。
3. 运行时不要遮挡游戏窗口或操作键鼠；**按 F10 停止**，排在后面的任务一起取消。想在游戏里看进度，可在「高级」打开 **日志小窗** 或按 **F8**；小窗开着时**长按 F10 开始**，看到「松开即可开始」再松手，就会运行最近用过的任务。

![晴空渐变主题下的一键日常任务页，左侧为任务列表，右侧可勾选日常项目](docs/daily-ui.png)

*图为开发版的一键日常页。点击任务卡右侧的箭头可调整设置。想使用图中的背景，在窗口右上角的「外观」里选择「晴空渐变」。*

### 普通桌面自动启动

任务页的手动任务按一键日常、自动重案回顾、自动历练、咖啡工坊、红藤秘弈、希尔伯特旅馆、自动悬赏、自动刷狼人排列，顺序不代表命令行编号。自动战斗、自动剧情和地图快速传送在「实时辅助」分类里，是常驻开关；单场的自动战斗只能从命令行启动。普通桌面 `-t 1` 只启动并登录，原一键日常计划请改用 `-t DailyUnifiedTask`。`-t 3`、`-t 4` 咖啡工坊和红藤秘弈，`-t 6`、`-t 7`、`-t 8` 自动战斗、自动历练和希尔伯特旅馆。独立地产入口和骑术任务已下线，旧版的 `-t 2`、`-t 5`、`--activities -t 3` 及其任务名会停止并提示调整计划任务，地产收益请用一键日常领取。新建计划可直接用任务类名，例如 `-t TrainingTask`。

普通桌面运行 `python main.py -t 1` 时，若当前权限不足，Windows 会先请求管理员授权。确认后，助手会连接已有游戏，或通过官方启动器启动游戏，并尝试登录，不运行日常。分辨率调整沿用图形界面的设置。可搭配 `--combat` 或 `--activities`。带 `-h` 或 `--headless` 时，使用相同的启动流程，不显示主窗口。

**国际服（实验性）** 在普通桌面上，可通过图形界面或命令行启动简中 PC 客户端，也可连接手动启动的游戏。实测大部分内置任务可正常运行，尚未覆盖全部任务。国际服暂不支持 Windows 子会话。若连接自检提示「游戏的权限级别高于助手」，请退出助手，右键选择「以管理员身份运行」后重试。

助手优先使用已打开的启动器。若国服和国际服启动器同时可见，请先关闭不使用的那个。图形界面和命令行都使用助手上次连接的游戏路径查找官方启动器。首次使用或更换安装路径后，请先手动打开游戏并连接一次。

账号认证、验证码和更新需手动完成。启动器在前台且确认「开始游戏」按钮后，助手会尝试点击一次。

截图连接后，助手会尝试将游戏切到前台。游戏已运行且未识别到标题页时，跳过登录流程。各受支持分辨率的截图统一缩放到 1920×1080 进行识别，标题页会等 3 秒复核再点击。10 秒后仍能确认标题页时最多补点一次。登录期间短暂失焦会暂停并等待原窗口恢复，连续两次确认大世界或主菜单后才开始日常。请保持游戏在前台，加载期间不要操作键鼠。

## 功能

- **一键日常** 可领取城市地产收益、邮件附件、声望奖励、成就奖励、足迹和侦探行令奖励。还可以添加地产协助和每日送礼，在「日常方案」里保存不同组合。重案回顾和自动历练默认关闭，按需设置消耗计划后再开启。
- **独立任务**：[自动战斗、历练](docs/combat.md)，以及[咖啡工坊、红藤秘弈](docs/activities.md)，[自动悬赏](docs/bounty.md)。
- **打轴（实验）**：在左侧「打轴」页编好每个人上场后依次做什么，再到「实时辅助」打开「打轴」。战斗时画面上方会显示现在该按什么、后面几步是什么。打轴默认关闭，和「自动战斗（常驻）」开一个就会关掉另一个。开启后默认只提醒，不替玩家按键，游戏的操作模式用经典、简化都行。「谁来打」选「程序打」时用简化模式（用经典模式也会照着打，但化解和闪避要自己按），有倒计时的战斗由助手照着打，你按切人、技能键或持续手动操作时会让开，松手后从你打到的地方接着打。可以按队伍排一套参考轴再改，也可以把轴复制成文字发给别人。
- **实验与可选**：[希尔伯特旅馆（实验）](docs/combat.md) 可从大世界任何地方启动，停在别的页面时会先退出来，再自己走到旅馆。旅馆的三个层级都能选，默认「辉煌岁月」。旅馆难度默认选最低，也能直接选难度 I～V。所选难度还没解锁时，改打已解锁的最高难度。「旅馆自动选人」默认关闭。开启后可指定主 C 配队，选「跟随队伍」会保留原队，新队用灰姑娘。自动刷狼人（实验）照「侦破高危人员」的地图一个个巡逻点找街上的伪装者，揭发并打完；默认只抓，设了领取次数才花空闲行程领古董币。打过希尔伯特旅馆后街上可能不再出现可疑的人，从主菜单返回登录界面再进来就会恢复。[Windows 子会话](docs/child-session.md)是可选功能，默认关闭。
- **抽卡总结**：在左侧「抽卡总结」页点「一键导入」，自动打开游戏里的「破幕记录」逐页读取，看每个卡池离保底还差几抽、每个五星用了多少抽，也可以保存成图片。开始前让游戏停在大世界。导入时不破幕，不花任何东西，记录只存在本机。游戏里只能查到最近半年的记录，导入过的会一直留着。有哪一页没读出来时，前面读到的先留着并标明「没读全」，下次导入再从头补全。[国际服社区实测（#451）](https://github.com/Xicheng-Z/ok-sp/issues/451)：在简中界面、远程桌面和 1280×720 游戏窗口下，已解锁「待办事项」的账号成功读完 5 个卡池。未解锁时可能停在识别主菜单这一步（[#450](https://github.com/Xicheng-Z/ok-sp/issues/450)）。

> 本项目为非官方工具，通过截图、模板和本地 OCR 识别画面。自动化可能受游戏规则限制，请先核实使用授权。诊断截图会模糊左下 UID 区域，画面有留边时可能遮挡不全。反馈问题前请检查昵称和账号信息，不要公开个人配置或原始日志。

## 创意工坊

在左侧「创意工坊」按名称、作者、标签或分享码查找插件。随包示例可以离线安装。登录后可收藏、订阅和评分。点「分享作品」前往[工坊网站](https://ok-sp-workshop.3131763179.workers.dev/)投稿，点「管理已安装」可从 ZIP 或 GitHub 导入、检查更新或删除插件。

**插件会以助手的权限执行 Python 代码，请只安装可信来源。** 安装前请查看作者、版本和源码，按提示确认。更新或删除后按提示重启。详见[安装与投稿说明](docs/workshop.md)。

## 反馈与开发

问题可以发到 [Issues](https://github.com/Xicheng-Z/ok-sp/issues)。

[开发约定](AGENTS.md) · [测试记录](TEST-RESULT.txt) · [依赖清单](DEPENDENCIES.md)

## 支持作者

侦探，今天的日常就交给我吧！

如果觉得这位小助手还算称职，欢迎请我喝杯咖啡 ☕

<p align="center">
  <img src="docs/wechat-appreciation.jpg" width="400" alt="ok-sp 作者的微信赞赏码"><br>
  <sub>微信赞赏码</sub>
</p>

## ❤️ 致谢

### 贡献者

<p>
  <a href="https://github.com/Xicheng-Z"><img src="https://avatars.githubusercontent.com/u/187289357?v=4&amp;s=104" width="52" height="52" alt="@Xicheng-Z" title="Xicheng-Z"></a>
  <a href="https://github.com/yyan160"><img src="https://avatars.githubusercontent.com/u/22333122?v=4&amp;s=104" width="52" height="52" alt="@yyan160" title="yyan160"></a>
  <a href="https://github.com/kizensetsu-netizen"><img src="https://avatars.githubusercontent.com/u/364497987?v=4&amp;s=104" width="52" height="52" alt="@kizensetsu-netizen" title="kizensetsu-netizen"></a>
  <a href="https://github.com/LevelDownRefine"><img src="https://avatars.githubusercontent.com/u/83861062?v=4&amp;s=104" width="52" height="52" alt="@LevelDownRefine" title="LevelDownRefine"></a>
  <a href="https://github.com/jie200598"><img src="https://avatars.githubusercontent.com/u/247167009?v=4&amp;s=104" width="52" height="52" alt="@jie200598" title="jie200598"></a>
  <a href="https://github.com/Tofu-22"><img src="https://avatars.githubusercontent.com/u/57919677?v=4&amp;s=104" width="52" height="52" alt="@Tofu-22" title="Tofu-22"></a>
  <a href="https://github.com/xuan06zyx"><img src="https://avatars.githubusercontent.com/u/126635659?v=4&amp;s=104" width="52" height="52" alt="@xuan06zyx" title="xuan06zyx"></a>
  <a href="https://github.com/MAXture0716"><img src="https://avatars.githubusercontent.com/u/336318350?v=4&amp;s=104" width="52" height="52" alt="@MAXture0716" title="MAXture0716"></a>
  <a href="https://github.com/2-07665"><img src="https://avatars.githubusercontent.com/u/239072401?v=4&amp;s=104" width="52" height="52" alt="@2-07665" title="2-07665"></a>
  <a href="https://github.com/HouV001"><img src="https://avatars.githubusercontent.com/u/127182387?v=4&amp;s=104" width="52" height="52" alt="@HouV001" title="HouV001"></a>
  <a href="https://github.com/MirrorChyanDesu"><img src="https://avatars.githubusercontent.com/u/277286474?v=4&amp;s=104" width="52" height="52" alt="@MirrorChyanDesu" title="MirrorChyanDesu"></a>
</p>

感谢每一位提交代码、补充文档、参与实测和反馈问题的朋友。[查看全部贡献记录](https://github.com/Xicheng-Z/ok-sp/graphs/contributors)

### 特别感谢

- [ok-oldking/ok-script](https://github.com/ok-oldking/ok-script) 提供任务调度、窗口捕获、画面识别和键鼠操作框架。
- [Gloaming02/silverpalace-auto](https://github.com/Gloaming02/silverpalace-auto) 提供红藤秘弈的策略、识别和自动挑战流程，以及部分咖啡工坊逻辑。详见[移植说明](docs/silverpalace-auto.md)和[上游 MIT 许可证](licenses/silverpalace-auto-MIT.txt)。

### 第三方项目

- [PyAppify](https://github.com/ok-oldking/pyappify) 用于 Windows 打包、启动和更新。
- [OpenCV](https://opencv.org/) 用于图像处理与模板匹配。
- [onnxocr-ppocrv6](https://pypi.org/project/onnxocr-ppocrv6/) 提供本地文字识别模型。

## 📄 许可证

本项目自有且有权授权的代码采用 [AGPL-3.0](LICENSE) 许可证开源。第三方代码、依赖和游戏素材不因本项目的许可而改变授权范围，详见[版权与第三方声明](THIRD_PARTY.md)。

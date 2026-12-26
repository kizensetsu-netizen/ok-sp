# 版权与第三方声明

ok-sp 在原 v0.0.1 工程上继续开发。自有代码版权归各权利人所有。本项目自有且有权授权的代码采用 [AGPL-3.0](LICENSE)；第三方代码、依赖及素材不因本项目采用 AGPL-3.0 而改变原有权利或许可。游戏名称、商标和作品权利归相应权利人。项目维护者提供应用图标，README 使用同一图标中的 PNG。

## 框架与参考

- [silverpalace-auto](https://github.com/Gloaming02/silverpalace-auto/tree/cb9afc49b2a3a82a46810cbf821d21b014a68244)，Copyright (c) 2026 Gloaming02，[MIT 许可证原文](licenses/silverpalace-auto-MIT.txt)。复用红藤策略、识别与咖啡流程中的代码，详见[固定版本与移植说明](docs/silverpalace-auto.md)。不分发该项目的游戏素材。
- [SilverPalaceGachaStats](https://github.com/Wrhyija1379/SilverPalaceGachaStats/tree/049cc7cf4e96c6500815b2819d40cd09cb2255a2)，Copyright (c) 2026 SilverPalaceGachaStats contributors，[MIT 许可证原文](licenses/SilverPalaceGachaStats-MIT.txt)。「抽卡总结」的合并和统计规则取自该项目的小程序版。
- [ok-script](https://github.com/ok-oldking/ok-script) 3.0.26，Copyright (c) 2026 ok-oldking。适用 [ok-script 许可证原文](licenses/ok-script.txt)，包含 [Apache 2.0](licenses/Apache-2.0.txt)、Commons Clause 及附加条款。保留可见署名和上游链接，遵守有关出售框架、竞争性产品、合法授权及 Qt 组件的限制。本应用只在自身运行时适配窗口信息查询，不修改上游安装文件。
- [ok-script-app](https://github.com/ok-oldking/ok-script-app) 用于核对入口、依赖和打包配置。ok-ap、ok-ww、March7thAssistant 和 ok-genshin-impact 仅作工程参考，详见[项目来源和许可说明](docs/daily.md)。未复制这些项目的源码、图标或识别素材。公开录像仅作人工观察，未获得再分发许可的画面不随包提供。
- [PyAppify Python 包](https://github.com/ok-oldking/pyappify-python) 1.0.29 的构建元数据标为 MIT，随附 [MIT 条文](licenses/PyAppify-MIT.txt) 与出处。
- 独立启动器由 [PyAppify v2.0.1 源码](https://github.com/ok-oldking/pyappify/tree/v2.0.1)构建，遵循 [GPLv3](licenses/GPL-3.0.txt)。[生成流程](https://github.com/Xicheng-Z/ok-sp/blob/main/.github/workflows/release.yml)使用[指定版本的上游工具](https://github.com/ok-oldking/pyappify-action/tree/b5cdc88a19d855e43e60810f1d93e1638f991323)应用本项目的名称、图标和配置。启动器和 Python 应用分别运行。

## 本地测试环境

[依赖清单](DEPENDENCIES.md)列出构建使用的 Python 包。上游 wheel 自带的 LICENSE、NOTICE、COPYING、元数据及随附组件声明保留在便携环境的 `runtime/Lib/site-packages/`，常见位置为各包的 `*.dist-info/licenses/`。pywin32 另见 win32 和 win32com 下的许可文件。Python 3.12.10 x64 使用[官方嵌入发行包](https://www.python.org/downloads/release/python-31210/)，见 `runtime/LICENSE.txt`。

- Qt、PySide6 和 Shiboken6 的著作权归 The Qt Company Ltd. 及相关贡献者。Qt 运行库按可替换的动态库使用。ok-pyside-minimal 6.12.0.post2 为第三方精简发行版，见 [Qt NOTICE](licenses/Qt-NOTICE.txt)、[LGPLv3](licenses/LGPL-3.0.txt)、[GPLv3](licenses/GPL-3.0.txt) 和该 wheel 的 upstream.json。允许依照适用许可替换库和为调试修改进行逆向工程。[Qt 6.12.0 源码](https://download.qt.io/official_releases/qt/6.12/6.12.0/)，[PySide6 源码](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.0-src/)，[构建说明](https://doc.qt.io/qtforpython-6/building_from_source/index.html)。未另外引入 PyQt-Fluent-Widgets。
- [pynput](https://pypi.org/project/pynput/1.8.2/) 为上游依赖，见其 LGPL 许可和[源代码](https://github.com/moses-palmer/pynput)。用户启动自动任务后，助手通过 OK 原生前台键鼠接口操作已核对的游戏窗口。
- 「自动刷狼人」用 [YOLOX 0.1.1rc0](https://github.com/Megvii-BaseDetection/YOLOX/releases/tag/0.1.1rc0) 官方发布的 YOLOX-Nano 模型框出画面里的人，Copyright (c) 2021-2022 Megvii Inc.，适用 [Apache 2.0](licenses/Apache-2.0.txt)。文件是 `assets/models/yolox_nano.onnx`，未改动，由 OpenVINO 在本机运行；没有使用 YOLOX 的代码。
- OpenCV 精简包、OpenVINO、ONNX OCR、OpenCC 等依赖包含各自许可或第三方声明。OCR 模型来自 onnxocr-ppocrv6 发行文件，未另行导入游戏素材。

GitHub 发布的 PyAppify 完整包将 Python 及其依赖放在 `data/apps/ok-sp/python/`。可替换其中动态链接的库。各组件的版权与许可按上游发行包保留，详见上述源代码链接和[依赖清单](DEPENDENCIES.md)。

## 游戏界面识别模板

v0.0.28 最初随包提供 398 张简中 PC 识别裁图。当前发布范围以 [模板清单](assets/templates.sha256) 为准。维护者允许所有玩法从项目资料包和获准使用的游戏画面中提取用于识别的相关区域，按[贡献说明](CONTRIBUTING.md#游戏识别模板)提交为识别模板并加入清单。游戏素材的权利仍归相应权利人。本项目的代码许可不改变第三方素材的权利范围。

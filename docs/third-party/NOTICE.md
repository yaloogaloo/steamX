# 第三方组件声明

本目录为与 steamX Windows 发布物一起提供的第三方许可和来源信息。steamX 项目自身的许可由项目所有者另行决定。

| 组件 | 发布构建使用版本 | 许可文本及对应源代码 |
|---|---|---|
| Qt Core、Gui、Widgets、Network、SVG 及使用的插件 | 6.11.2 | GNU LGPL v3，见本目录 LGPL 和 GPL 文本。对应上游源码见 [Qt Base](https://github.com/qt/qtbase/tree/v6.11.2)、[Qt SVG](https://github.com/qt/qtsvg/tree/v6.11.2)、[Qt Image Formats](https://github.com/qt/qtimageformats/tree/v6.11.2)。 |
| PySide6 Essentials 与 Shiboken6 | 6.11.2 | GNU LGPL v3。见 [Qt for Python 对应源码](https://github.com/pyside/pyside-setup/tree/v6.11.2)及[对应的 PyPI 构建](https://pypi.org/project/PySide6-Essentials/6.11.2/)。 |
| CPython | 3.11.9 | 本目录 CPython.txt 及[对应源代码](https://github.com/python/cpython/tree/v3.11.9)。 |
| PyInstaller | 6.22.3 | 本目录 PyInstaller.txt。GPL 及 bootloader 分发例外，见[许可说明](https://pyinstaller.org/en/stable/license.html)。 |
| PyYAML | 6.0.4 | MIT，见本目录 PyYAML.txt 及[上游源码](https://github.com/yaml/pyyaml)。 |
| Ludusavi 和 Ludusavi Manifest | 0.31.0 引擎及本地缓存使用的数据集 | MIT，见本目录相应文本及 [Ludusavi 源码](https://github.com/mtkennerly/ludusavi/tree/v0.31.0)、[Ludusavi Manifest](https://github.com/mtkennerly/ludusavi-manifest)。 |

Google OAuth 与 HTTP 依赖的版本和许可文本由构建收集到 `licenses/drive`，对应源码可从各包的 [PyPI 项目](https://pypi.org/)获取。

可通过对应版本的项目源码、依赖清单和 `build.ps1`，用兼容的修改版 Qt／PySide6 构建或运行本应用。前述库的修改、替换和为调试修改所需的逆向工程依其 LGPL 条款执行。 Windows 发布包单独提供本目录，独立 EXE 也内嵌许可文本。

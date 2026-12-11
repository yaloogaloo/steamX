# steamX

<img src="resourcemgr/assets/brand/steamX.svg" width="48" height="48" alt="steamX 图标">

steamX 是 Windows x64 桌面工具，用于保管、部署和恢复 ZIP 资源包，并按目录备份游戏存档。云端备份页面提供 Google Drive 资产、传输任务和备份策略。

[下载 Windows x64 发布包](https://github.com/yaloogaloo/steamX/releases/latest) · [查看全部发布](https://github.com/yaloogaloo/steamX/releases)

![steamX 游戏库，使用隔离示例数据](docs/screenshots/library.png)

## 主要功能

- **游戏库**。拖入 ZIP 即可入库，保留原始归档与摘要。支持按游戏管理多个资源来源，手动调整归属，或通过公开的 Steam 游戏信息辅助识别。
- **资源部署**。每个游戏只使用一个部署来源。Lua 和 Manifest 可独立安装、移除和恢复。部署会核验文件归属，并在异常时回滚。
- **核心组件**。独立保存、部署和移除用户提供的核心包。运行中的 Steam 要求退出时，应用会先提示确认。
- **存档管理**。使用 Ludusavi 发现本机存档。可靠发现的目录自动纳入备份，每个目录一份 ZIP，同次操作共用一个批次。单目录失败时保留已成功的卷。
- **本地配置**。备份路径和数据目录可配置。资源网站收藏和外观偏好保存在本机。
- **云端备份**。已保管的原始资源 ZIP、已核验的存档 ZIP 和可选快照可上传 Google Drive。自动上传由用户启用。

## Windows 使用

1. 从 Releases 下载并解压 Windows x64 ZIP，运行 `steamX.exe`。
2. 在「设置」选择 Lua、Manifest、核心组件目录，按需指定独立的存档备份目录。入库资源包时可暂不设置部署目录。
3. 导入 ZIP 后，从「游戏库」选择部署来源，再安装所需分组。部署会覆盖合法目标内的同名普通文件。
4. 游戏操作菜单中的「存档管理」可以备份、查看历史及恢复。恢复多卷会先检查所有目标。已有存档时整次停止。单卷可明确指定其他恢复目录。
5. 在左侧打开「云端备份」，点击「连接 Google Drive」并选择 Google OAuth 桌面客户端 JSON。steamX 会验证本机回环监听，再打开 Windows 默认浏览器。完成授权期间保持 steamX 运行。
6. 连接后，在「资产列表」查询、上传或下载文件，在「传输任务」查看进度和失败详情。通过「备份策略」配置备份范围及自动上传。展开「高级设置与诊断」并点击「运行诊断…」，可上传三份合成 ZIP，再下载比对 SHA-256。诊断文件保留在独立的云端文件夹。更换设备后须重新授权同一应用及 Google 账号。

## 数据存储和安全

默认数据保存在 `%LOCALAPPDATA%\ResourceManager`，包括 `manager.sqlite3`、原始 ZIP、解包缓存、封面和存档规则。存档 ZIP 保存在设置选定的备份目录。切换数据目录可通过应用内迁移完成，旧库保留用于校验及回退。

备份只读取源文件。每份 ZIP 记录原目录、相对路径及 SHA-256。恢复使用无覆盖写入和事务回滚。Steam 账号仅作为目录提示。规则和恢复边界见 [存档系统合同](SAVE_SYSTEM_CONTRACT.md)。

Google Drive 申请文件级 `drive.file` 权限。凭证和续传 URL 经 Windows DPAPI 加密。数据库快照可上传和另存，实际存档仍通过本地存档管理恢复。详见 [云端备份合同](CLOUD_BACKUP_CONTRACT.md)。

## 从源码运行

需要 Windows x64、Python 3.11。以下命令也适用于用自建的兼容版 Qt 替换依赖后运行。

```powershell
python -m pip install -r requirements.txt
.\scripts\get-ludusavi.ps1
python main.py
```

构建独立 EXE。

```powershell
python -m pip install -r requirements-build.txt
.\build.ps1
```

默认输出为 `dist\v0.7.2\steamX.exe`。构建会核对 Ludusavi 0.31.0 的 SHA-256。测试可在同一环境中执行 `python -m unittest discover -s tests -v`。

## 当前支持边界

- 存档自动发现依赖上游规则和本机可访问的 Windows 文件范围。未覆盖的游戏可手动设置路径。注册表存档和跨平台存档不在当前范围。
- Steam 元数据依赖公开服务，联网受阻时可继续管理本地资源。缺少可靠匹配时需要人工确认。
- 真实 Explorer 拖拽、Steam 生命周期交互及人工桌面体验仍需按实际设备验收。具体证据与限制随版本发布说明记录。

第三方许可及对应源码见 [第三方组件声明](docs/third-party/NOTICE.md)。项目自身尚未指定许可证。

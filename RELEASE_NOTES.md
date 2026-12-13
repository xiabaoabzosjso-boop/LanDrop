# LanDrop v1.2.0

Windows x64 预发行版 · v1.2.0-rc.1

LanDrop 让 Android 手机和电脑在同一个可信局域网里互传文件、照片、Markdown 和文字。电脑打开 LanDrop，手机扫码进入网页，无需安装手机应用。

## 本版更新

- 新增 Windows 桌面窗口、离线二维码、系统托盘和单实例恢复。可保存共享目录、网卡、端口、只读与启动偏好，也可随时更换访问口令。
- 增加中文安装向导和绿色版 ZIP，随附运行库、图标、网页和许可证。支持当前用户安装、可选快捷方式及卸载入口。
- 修复多个本机实例同时向同一目录提交同名文件的竞争问题，改进长文件名和剪贴板转义边界处理。网页在服务重启后重新同步权限。

## 选择文件

本地成品目录已包含两个软件包和校验清单。通过 GitHub 获取时，请在 [LanDrop 预发行版](https://github.com/xiabaoabzosjso-boop/LanDrop/releases/tag/v1.2.0-rc.1) 的 Assets 中选择一个软件包，并下载 SHA256SUMS.txt。程序窗口显示的版本为 1.2.0。

| 文件 | 大小（字节） | 用法 |
| --- | ---: | --- |
| `LanDrop-1.2.0-Windows-x64-Setup.exe` | 12,154,253 | 按向导为当前用户安装，按需选择桌面和开始菜单快捷方式 |
| `LanDrop-1.2.0-Windows-x64-Portable.zip` | 14,855,963 | 完整解压到可写目录，双击 `LanDrop-Portable\LanDrop.exe`，保留同级 `_internal` |

### SHA-256 校验

在文件所在目录用 PowerShell 运行所选文件对应的命令。逐位核对结果和下方清单。来源不明或结果不一致时不要运行。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '.\LanDrop-1.2.0-Windows-x64-Setup.exe'
Get-FileHash -Algorithm SHA256 -LiteralPath '.\LanDrop-1.2.0-Windows-x64-Portable.zip'
```

```text
9c5acc9dc345700807182df2337fb6cb07ca09d1d5c80f294994050031073217  LanDrop-1.2.0-Windows-x64-Setup.exe
e965650315448ccdf17cc608d87c1712493f948a7f3b08df8e97dac0b567e7ab  LanDrop-1.2.0-Windows-x64-Portable.zip
```

## 升级和保留数据

先完成传输并从托盘退出，备份共享目录和设置。安装版沿用已有安装位置。绿色版请解压到新目录，保留原目录内的 `landrop_shared` 和 `config\settings.json`，按需复制设置并重新选择原共享目录。不要把安装程序直接装进旧绿色版。

安装版默认把文件保存在 `%USERPROFILE%\LanDrop Shared`，设置保存在 `%LOCALAPPDATA%\LanDrop\settings.json`。切换版本不会自动迁移个人数据。

## 支持范围与已知限制

- Windows x64 包已在 Windows 11 上完成绿色版实测。安装器已编译并核对元数据与哈希。干净系统的安装、升级、卸载与重装尚待验证。
- Windows 10、无 Python 的独立环境、Ubuntu 源码运行、Android 真机扫码和跨设备网络仍待实测。手机网页已在桌面 Chrome 模拟视口中检查。
- 本版无数字签名。请遵循系统安全策略。应用只适用于可信局域网，使用 HTTP，没有端到端加密。二维码和链接含口令，获得访问权的人可以读取共享内容。只需提供下载时请开启只读模式。
- 默认关闭窗口会继续共享。要结束共享请点击“停止服务”或彻底退出。内存剪贴板会随服务停止而清空。

## 致谢与许可证

感谢 LanDrop 贡献者，以及 Python、Tcl/Tk、PyInstaller 和 Inno Setup 项目。LanDrop 按 MIT 许可证分发。项目及随附组件的许可声明见包内 LICENSE 和运行库中的许可文件。

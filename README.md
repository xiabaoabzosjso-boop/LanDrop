# <img src="landrop/assets/landrop.ico" width="36" alt=""> LanDrop v1.2.0

在电脑上启动 LanDrop，Android 手机用浏览器扫码连接，即可在同一局域网内双向传文件、原图、Markdown 和文字。手机无需安装应用。

**Windows x64 预发行版 · [v1.2.0-rc.1](https://github.com/xiabaoabzosjso-boop/LanDrop/releases/tag/v1.2.0-rc.1)**

[下载绿色版 ZIP（推荐）](https://github.com/xiabaoabzosjso-boop/LanDrop/releases/download/v1.2.0-rc.1/LanDrop-1.2.0-Windows-x64-Portable.zip) · [下载中文安装包](https://github.com/xiabaoabzosjso-boop/LanDrop/releases/download/v1.2.0-rc.1/LanDrop-1.2.0-Windows-x64-Setup.exe) · [SHA-256 校验清单](https://github.com/xiabaoabzosjso-boop/LanDrop/releases/download/v1.2.0-rc.1/SHA256SUMS.txt)

完整解压绿色版，打开 LanDrop-Portable 文件夹，双击 LanDrop.exe。请保留同级的 _internal 文件夹。两个 Windows 包均未签名，独立系统安装与卸载仍待验证。

仅在可信局域网中使用。连接采用 HTTP，没有端到端加密。访问链接和二维码包含口令，请勿公开。

[使用手册](docs/USER_GUIDE.md) · [安全与隐私](SECURITY.md) · [测试结果](docs/TEST_REPORT.md) · [版本记录](CHANGELOG.md) · [发行说明](RELEASE_NOTES.md)

## 界面

| Windows 控制窗口 | 手机浏览器（模拟竖屏） |
| --- | --- |
| <img src="docs/images/main.png" width="390" alt="Windows 绿色版主窗口"> | <img src="docs/images/web-mobile.png" width="245" alt="Chrome 390 像素宽视口，深色模式"> |

![电脑网页中的文件与剪贴板](docs/images/web-desktop.png)

图片来自隔离测试。灰色区域遮住了设备信息。图中二维码仅用于已关闭的本机测试，请扫自己电脑上正在运行的二维码。

## 选择版本

| 版本 | 如何启动 | 默认共享目录 |
| --- | --- | --- |
| Windows x64 安装版 | 运行 `LanDrop-1.2.0-Windows-x64-Setup.exe`，按中文向导安装 | `%USERPROFILE%\LanDrop Shared` |
| Windows x64 绿色版 | 完整解压 `LanDrop-1.2.0-Windows-x64-Portable.zip`，打开 `LanDrop-Portable\LanDrop.exe` | EXE 旁的 `landrop_shared` |
| Python 源码版 | 在项目根目录执行 `python -m landrop` | 当前工作目录下的 `landrop_shared` |

请从预发行版的 Assets 下载软件包。运行前按[发行说明](RELEASE_NOTES.md)核对 SHA-256。两个 Windows 包都自带运行环境，未签名。遇到系统拦截时请核实来源，遵循设备管理策略。

- 已在 Windows 11 x64 上运行源码和解压后的 EXE，并用本机 Chrome 测试桌面与手机视口。安装器已编译，真实安装、升级和卸载尚待隔离环境验收。
- 后端面向 Python 3.10+ 的 Windows 和 Ubuntu。Windows 10、无 Python 电脑、Ubuntu、Android 真机和跨设备网络尚待本轮实测。

## 第一次传文件

1. 让手机和电脑连接到同一个可信局域网。在桌面窗口查看共享目录，确认里面的文件都可以分享。要长期更改，请到“设置 → 存储”选择独立目录并保存。
2. 等状态变为“服务运行中”，在电脑上点“打开传输页面”。手机用相机或浏览器扫码。出现多个地址时，选手机能访问的网卡。显示“当前地址仅本机可用”时手机无法连接。
3. 在手机网页点“选择文件”上传一张照片。回到电脑点“打开共享目录”检查文件。反方向可把文件放进共享目录，在手机网页刷新后点“下载”。
4. 传输结束点“退出软件”，或在托盘右键选择“退出 LanDrop”。默认点窗口右上角的 × 会继续在后台共享。

## 日常使用

- **文件** 支持多选、拖放、粘贴、搜索、排序、列表与图片网格。每个页面同时上传两项，可取消和重试。重名会追加编号。图片支持 JPG、PNG、WEBP、GIF，纯文本预览前 512 KiB。可打包下载 ZIP 或单独计算 SHA-256。网页删除会影响电脑上的实际文件。
- **剪贴板** 在网页输入文本，点击发送或按 Ctrl+Enter。另一端可以复制、置顶或存为 Markdown。每条按 UTF-8 限制 1 MiB，最多 50 条。优先淘汰最早的未置顶项，全置顶时淘汰最早一项。停止服务后清空。
- **桌面与托盘** 同一个 Windows 会话只运行一个桌面实例。再次启动或双击托盘图标可恢复窗口。托盘不可用时关闭窗口会退出。命令行程序可以多开。
- **设置** 支持首选网卡、端口、共享目录、只读、启动后打开浏览器、关闭到托盘和主题。窗口的“更改共享目录”仅在本次有效。切换目录不搬移原文件。设置保存和重启前会显示提示。“设置 → 分享”可重新生成口令。版本信息见“设置 → 通用 → 关于 LanDrop”。
- **数据** 安装版设置在 `%LOCALAPPDATA%\LanDrop\settings.json`，绿色版在 EXE 旁的 `config\settings.json`，源码桌面版在项目根的 `config\settings.json`。控制台不读取桌面设置。升级前请备份共享文件和设置。

## 常见问题 FAQ

**手机连不上怎么办？** 检查电脑是否正在运行，重新扫当前二维码。确认两端不在互相隔离的访客网络中。检查所选 IPv4、实际端口及 Windows 防火墙对该应用的专用网络权限。仅在信任当前网络的情况下考虑授权。不要为排错关闭防火墙。

**开着 VPN、有多块网卡或使用手机热点时怎么办？** 选择与手机在同一网络的实际网卡。热点环境选电脑连接热点时取得的地址。避开代理和虚拟网卡。换网后重新扫码。

**上传失败或复制失败怎么办？** 检查只读状态、目录写权限和磁盘余量，逐项重试。HTTP 环境下网页会尝试兼容复制方式，仍失败时长按选择文本。更多步骤见[故障排查](docs/USER_GUIDE.md#常见问题)。

## 源码运行与配置

应用运行只依赖 Python 标准库。网页资源、字体回退和二维码生成均在本地。图形窗口要求 Python 安装带有 Tk。Windows 还可双击 `start.bat` 启动控制台并打开网页。按 Ctrl+C 停止控制台服务。

```powershell
python -m landrop --help
python -m landrop --port 0 --open
python -m landrop.desktop
```

每条启动命令独立运行。使用绿色版控制台时，将 `python -m landrop` 换为 `.\LanDrop-CLI.exe`。项目也提供 `pyproject.toml` 中的 `landrop` 命令入口。

| 参数 | 环境变量 | 行为 |
| --- | --- | --- |
| `--host` | `LANDROP_HOST` | 默认监听所有 IPv4 接口。仅本机调试用 `127.0.0.1` |
| `--port` | `LANDROP_PORT` | 默认 8000，被占用时依次尝试 8001 到 8020。0 由系统分配，显式指定冲突端口报错 |
| `--dir` | `LANDROP_DIR` | 指定共享目录。相对路径以启动时工作目录为准 |
| `--token` | `LANDROP_TOKEN` | 省略时随机生成，不要在命令记录或公开日志中保留固定口令 |
| `--ip` | `LANDROP_IP` | 选择二维码和访问链接使用的 IPv4 地址。桌面版检查本机网卡 |
| `--read-only` / `--no-read-only` | `LANDROP_READ_ONLY` | 只读时保留预览、下载、打包和哈希，阻止写入 |
| `--open` / `--no-open` | `LANDROP_OPEN`（仅桌面） | 绿色版控制台默认打开网页，桌面与源码控制台默认关闭 |
| `--config`（仅桌面） | `LANDROP_CONFIG` | 自定义设置文件路径，须与共享目录隔离 |
| `--no-qr` | 无 | 控制台不打印二维码，仍会输出完整连接信息 |

优先顺序为显式参数、非空环境变量、桌面设置、默认值。布尔变量可用 `1`、`true`、`yes` 开启。环境变量端口为 8000 时仍允许顺延，保存到设置里的具体端口按指定值绑定。

## 开发与验收

- `landrop/__main__.py` 解析启动参数。`server.py` 用 ThreadingHTTPServer 提供鉴权、接口和服务器发送事件（SSE）。连接中断时网页可退回轮询。
- `storage.py` 按 64 KiB 分块操作文件。上传先写同目录 `.part`，关闭句柄后分配唯一文件名并用 `os.replace` 提交。下载支持单段 Range，ZIP 使用临时文件。并发保护针对本机 LanDrop 实例。
- `network.py`、`qrcode_gen.py` 负责 IPv4 与二维码。`static/` 下的 HTML、CSS、JS 可直接运行。页面使用 Content-Security-Policy，用户文本通过安全 DOM 操作显示。
- `desktop.py`、`settings_dialog.py`、`config.py`、`service_controller.py`、`windows_tray.py`、`single_instance.py` 管理桌面和服务。`assets/` 放本地图标。
- `tests/` 存放标准库测试，`packaging/windows/` 存放入口、PyInstaller 配置、安装脚本和包验证逻辑，`scripts/` 存放 PowerShell 入口，`docs/` 收录手册、报告和截图。

```powershell
python -m unittest discover -s tests -v
python -m landrop --help
git diff --check
```

[CI](.github/workflows/ci.yml) 保留 Windows、Ubuntu 和 Python 3.10、3.12 矩阵。[绿色版构建验证](.github/workflows/windows-build.yml) 需手动触发，仅验证和打印哈希。没有自动发布步骤。远程测试进度可在 [Actions](https://github.com/xiabaoabzosjso-boop/LanDrop/actions) 查看。

### Windows x64 构建

准备带 Tk 的 x64 Python 3.13.13、PowerShell 7 和带简体中文语言文件的 Inno Setup 7.1.1。以下示例使用独立的构建环境，首次安装固定构建工具需访问软件源。用户运行发行包无需安装这些工具。每次构建使用新的输出目录。

```powershell
$work = Join-Path $PWD 'build'
$out = Join-Path $PWD ('dist\' + [guid]::NewGuid().ToString('N'))
$iscc = (Get-Command ISCC.exe -ErrorAction Stop).Source
python -m venv "$work\.venv"
& "$work\.venv\Scripts\python.exe" -m pip install -r .\packaging\windows\requirements-build.txt
.\scripts\build_installer.ps1 -WorkDir $work -OutputDir $out -ISCC $iscc -Desktop
.\scripts\verify_release.ps1 -WorkDir $work -OutputDir $out -Desktop
```

若 ISCC 未加入 PATH，直接给 `$iscc` 赋编译器完整路径。已有匹配的独立构建环境时可通过 `-BuildPython` 指定其 python.exe。只构建绿色版使用 `build_windows.ps1` 和 `verify_portable.ps1`，两者均接收 `-WorkDir`、`-OutputDir`。详细的实机和大文件步骤见[验收清单](docs/TEST_PLAN.md)。

## 贡献与许可

请用独立样本复现问题，说明环境和操作，附脱敏日志。改动时保留标准库运行约束、离线网页、流式读写和 Windows、Ubuntu 兼容性。提交前补充回归用例并运行全量测试。不要提交任务书、共享文件、配置和二进制产物。

LanDrop 使用 [MIT 许可证](LICENSE)。随包组件各自的声明见 `_internal\licenses` 和 `_internal\_tk_data\license.terms`。从 v1.1.0 及更早版本的变更可查阅 [CHANGELOG](CHANGELOG.md)。

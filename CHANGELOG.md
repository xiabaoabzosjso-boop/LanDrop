# Changelog

All notable changes to LanDrop are documented in this file.

## [1.2.0] - 预发行版 v1.2.0-rc.1

### 新增

- 提供 Windows x64 绿色版和简体中文安装向导，随包携带 Python、Tcl/Tk、静态网页和组件许可。安装器按当前用户注册卸载入口，可选择桌面和开始菜单快捷方式。
- 新增桌面控制窗口、关于信息、二维码、网卡选择、系统托盘和单实例恢复。可持久保存共享目录和启动偏好，切换只读或更新随机访问口令。
- 一键构建先跑测试再打包，校验发行内容、文件版本和 SHA-256。增加使用手册、安全说明和隔离环境验收清单。

### 改进

- 绿色版相对程序目录定位资源，安装版使用用户目录存放配置与共享文件。设置写入使用同目录临时文件和原子替换。保存前提示重启影响，托盘不可用时避免隐藏窗口。
- 不在浏览器本地存储中持久化随机口令。服务重启后重新同步权限，端口或口令变化时需重新连接。

### 修复

- 修复同机多个服务同时向一个目录写入时的重名竞争，按目录协调文件名分配和提交。
- 超长文件名截断为合法 UTF-8，并为重名编号和保留名称前缀留出空间。
- 修复大量 JSON 转义导致合法剪贴板文本被提前拒绝的问题，解码后仍执行 1 MiB 限制。
- 修复大小写重命名、非法临时文件名及磁盘空间不足时的错误处理。服务停止时中断活动连接并清理未完成的上传。

### Added
- The Windows desktop app runs once per session. Launch it again or double-click the notification icon to restore the window. Closing the window keeps sharing active by default. Use Exit to stop sharing.
- Desktop settings include network selection, storage, read-only sharing, access token rotation, startup preferences and the desktop theme. Saving requires confirmation and uses an atomic JSON file outside the shared folder.
- Portable verification covers the notification icon, background transfers, second launches, settings and five consecutive exits.

### Fixed
- Reconnecting browsers refresh sharing permissions even when the file revision has not changed. Random access tokens stay in page memory.

## [1.1.0] - 2026-12-05

### Added
- **Zero-Friction Startup (Port Auto-Fallback & Env Config)**:
  - Added `create_server(..., auto_port_fallback=False, max_port_tries=20)` in `landrop/server.py`. When `--port` is omitted (or `LANDROP_PORT` is unset/`8000`) and `8000` is occupied, LanDrop automatically tries `8001..8020` and announces the switched port in the terminal banner; explicit `--port <N>` (`N != 0`) exits cleanly on conflict, and `--port 0` continues to let the OS choose a free port.
  - Added environment variable support (`LANDROP_HOST`, `LANDROP_PORT`, `LANDROP_DIR`, `LANDROP_TOKEN`, `LANDROP_IP`, `LANDROP_READ_ONLY`) with strict precedence `CLI > env > defaults`, treating blank values as unset and rejecting invalid `LANDROP_PORT` with a clear error. Added `--no-read-only` to allow overriding `LANDROP_READ_ONLY` from CLI.
- **Clipboard Pinning & Eviction Protection**:
  - Added `pinned: bool = False` and thread-safe `ClipboardStore.toggle_pin()` with pinned-first, newest-created-first ordering in `list_items()`.
  - Upgraded the 50-item capacity limit to evict the oldest unpinned entry first (falling back to the oldest entry only if all 50 items are pinned).
  - Added `POST /api/clipboard/<id>/pin` (token-authenticated, `403` in read-only mode, `404` if missing, allows empty body / `Content-Length: 0`) with SSE `clipboard` broadcast, plus UI「置顶 / 取消置顶」button (hidden in read-only mode) and pinned visual badge.
- **File List / Thumbnail Grid Dual View**:
  - Added「列表 / 网格」view toggle persisted in `localStorage`. Grid mode renders lazy-loaded (`loading="lazy"`, `object-fit: cover`) thumbnails for whitelisted safe image formats (`.jpg`/`.jpeg`/`.png`/`.webp`/`.gif`, never `.svg`/`.html`) and clean type icons for non-images while retaining multi-select, preview, download, rename, SHA-256, and delete actions.
- **2-Concurrency Upload Queue Retry**:
  - Updated queued upload items to display「排队中」with direct cancel support, and added a「重试」button on failed or canceled upload cards that preserves the original `File` reference and enforces the 2-concurrent-upload cap.
- **Documentation**: Updated `README.md` to `v1.1.0` with environment variables, port auto-fallback, new UI guides, and a troubleshooting FAQ.

### Fixed
- **Windows Port Conflict Detection**: Set `LanDropServer.allow_reuse_address = (os.name != "nt")` so Windows `SO_REUSEADDR` no longer silently allows double-binding an already-listening port, making port occupation detection and auto-fallback reliable across Windows and Ubuntu.

## [1.0.0] - 2026-12-05

### Added
- **Security Response Headers & Strict CSP**: Attached `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer` to all HTTP responses, plus `Content-Security-Policy` (`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'`) on HTML responses.
- **Token Brute-Force Rate Limiting**: Added thread-safe per-client-IP authentication failure tracking in `LanDropServer` (up to 15 failures in a 60-second sliding window; further requests receive `429 Too Many Requests` with `Retry-After: 60` and `{"error": "too many failed attempts"}`, while a valid login clears the IP's failure record).
- **Read-Only Sharing Mode (`--read-only`)**: Added `--read-only` CLI flag and `read_only` server option. When enabled, `/api/info` reports `read_only: true`, all write/modify/delete APIs return `403 Forbidden` (`{"error": "read-only mode"}`) after authentication, and the web UI displays a「只读模式」badge while hiding upload/send/rename/save/delete controls and preserving browse, preview, download, ZIP bundle, copy, and SHA-256 verification.
- **Streaming File SHA-256 Verification**: Added `FileStore.compute_sha256` and `GET /api/files/<encoded_filename>/sha256` using 64 KiB (`65536` bytes) chunked reads, plus a「SHA-256」button and one-click hash copy in the web UI.
- **Release Documentation**: Added MIT `LICENSE`, `CHANGELOG.md`, and updated `README.md` for `v1.0.0`.

## [0.4.0] - 2026-12-05

### Added
- **Disk Space Guard (`507`) & Storage Stats**: Displayed file count, total bytes, and free disk space in the UI and `/api/info`; rejected uploads exceeding available disk space with `507 Insufficient Storage` before creating `.part` files.
- **Online File Rename**: Added `PATCH /api/files/<name>` and rename modal with strict filename validation, path confinement, and non-overwriting auto-numbering.
- **Save Clipboard as Markdown**: Added `POST /api/clipboard/<id>/save` and「存为 .md」action to write UTF-8 clipboard items atomically into the shared directory.
- **Browser Auto-Open & Packaging**: Added `--open` / `--no-open` CLI flags (enabled by default in `start.bat`) and zero-dependency PEP 621 `pyproject.toml`.

## [0.3.0] - 2026-12-05

### Added
- **Multi-NIC IP Ranking & Switcher**: Ranked detected IPv4 interfaces by LAN reachability (`192.168.0.0/16` > `10.0.0.0/8` > `172.16.0.0/12`), added `--ip` CLI override, and added a web UI NIC selector that dynamically refreshes `/api/qr.svg?ip=...`.
- **Batch Delete & Clipboard Clear**: Added `POST /api/files/batch-delete` and `DELETE /api/clipboard` with SSE sync broadcasts.
- **Safe URL Linkification & Theme Toggle**: Converted `http://` and `https://` URLs in clipboard cards into safe `<a>` nodes via pure DOM APIs and added light/dark theme switching with `localStorage` persistence.

## [0.2.0] - 2026-12-05

### Added
- **HTTP `Range` Resume (`206 Partial Content`)**: Added single-range byte serving (`bytes=start-end`, `bytes=start-`, `bytes=-suffix`) with `Accept-Ranges: bytes` and `416` handling.
- **Safe Inline Preview**: Added modal preview for whitelisted images and bounded 512 KiB text/code files while forcing dangerous active types (`.html`, `.svg`, `.js`) to `attachment`.
- **Search, Sort & Lossless ZIP Bundle**: Added real-time filename search, sorting, multi-select controls, and `POST /api/files/zip` streaming `ZIP_STORED` archives in 64 KiB chunks.

## [0.1.0] - 2026-12-05

### Added
- **Zero-Dependency HTTP Server & Auth**: Built `ThreadingHTTPServer` with random `secrets.token_urlsafe` token generation and `secrets.compare_digest` verification.
- **LAN Clipboard**: Added bounded 50-item / 1 MiB UTF-8 clipboard API and XSS-safe web UI with HTTP copy fallback.
- **64 KiB Streaming File Transfer**: Added chunked upload/download, atomic `.part` promotion via `os.replace`, filename sanitization, path traversal confinement, and duplicate auto-numbering.
- **Offline QR Code & SSE Live Sync**: Implemented pure-stdlib ISO/IEC 18004 QR code generator (terminal + SVG), `/api/events` SSE with polling fallback, `start.bat`, and Windows/Ubuntu GitHub Actions CI.

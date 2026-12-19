# Changelog

本项目遵循语义化版本。安卓 APK 与 Python 包版本号保持一致。

## 0.2.2 — 2026-12-19

### 新增

- **下载目录可配置**：「iCloud 下载目录」改为「输入框 + 选择按钮」。
  - 选择按钮调起系统 **SAF 目录选择器**（`ACTION_OPEN_DOCUMENT_TREE`），
    并调用 `takePersistableUriPermission` 持久化读写授权，重启后仍有效；
  - 选择结果从 `content://` 还原为真实绝对路径回填（`primary:` → `/storage/emulated/0/...`）；
  - 新增 `GET /api/dir/check` 与 `POST /api/dir/mkdir`：
    校验路径是否为绝对路径、是否存在、是否目录、是否可写、上级目录是否可写；
  - 缺失时提示「目录不存在，是否创建？」并提供「创建该目录」按钮（二次确认）；
  - 默认值仍为 `/sdcard/Pictures/iCloud`，可自由修改。
- WebView 补齐 `WebChromeClient.onShowFileChooser`，文件选择回调正确释放，
  避免回调泄漏导致页面卡死。

### 说明

- 传输仍读写真实文件路径，SAF 的 `content://` 只用于选择与授权；
- 保留 `MANAGE_EXTERNAL_STORAGE`，引擎不依赖 content 协议。

## 0.2.1 — 2026-12-19

### 新增

- **真实进度条**：`igsync/progress.py` 提供线程安全的 `ProgressReporter`，
  按 `scan / upload / download / verify` 四阶段上报 `current`、`total`、`filename`、
  `bytes_done`、`bytes_total`、`speed_bps`、`retry_count`、`backoff_sec`。
  300ms 节流，阶段切换与完成立即刷新；上报异常被吞掉，进度永远不会中断同步。
- 状态卡展示进度条、`i / N`、当前文件名、实时速度、重试次数与退避秒数；
  **预览模式同样显示扫描进度**。

### 修正

- 保留空间低于建议值 2048 MiB、以及超过当前可用空间，由「硬错误禁止保存」改为
  **警告但仍允许保存**，避免小空间设备无法配置。
- 空间不足禁用同步改为**按方向判定**：只在需要下载的范围上生效，
  「只上传本机照片」不再因下载空间不足被禁用。

### 校验

- 53 个离线测试全部通过，`ruff` 无告警；
- 本版本用于真机 P0-1 登录验证与进度条验证。

## 0.2.0 — 2026-12-19

### 新增

- **安卓 App（APK）**：图形界面登录（含 2FA / 2SA）、同步范围选择、预览/同步/自动同步、
  日志查看；前台服务常驻、开机自动恢复、下载后系统媒体扫描。
- 内嵌完整同步引擎与本机网页控制台（`127.0.0.1:8787`，一次性令牌）。
- `igsync web` 升级为完整控制台，不再只是登录页。
- 界面重构：Material 3 浅色/深色、账号状态胶囊、未登录门控、范围联动、
  目录快捷芯片与逐行校验、日志分级着色与一键脱敏复制。

### 修复

- 登录 `dlopen failed: library "libffi.so" not found` / `cannot locate symbol
  "ffi_type_sint8"`：`pyicloud → fido2 → cryptography → _cffi_backend` 需要
  `libffi.so`。打包内置 arm64 `libffi.so`，改用 `extractNativeLibs=true`
  并在启动时预加载。

### 校验

- 40 个离线测试通过；真实国区账号验证登录、全库索引与小批量上传。

## 0.1.0 — 2026-12-19

- 首个发布：双向同步引擎、内容哈希（SHA-256）去重、下载后字节级复核、
  断点重试、上传失败退避、状态库、本机登录页、CLI。
- 35 个离线测试；真实账号验证国区登录、全库索引与小批量上传。

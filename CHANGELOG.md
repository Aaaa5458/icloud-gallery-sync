# Changelog

本项目遵循语义化版本。安卓 APK 与 Python 包版本号保持一致。

## 0.2.3 — 2026-12-19

### 修复（P0）

- **登录 `dlopen failed: cannot locate symbol "ffi_type_sint8"` 根因定位并修复。**

  根因是**符号版本不匹配**，不是符号缺失：

  | | 要求 / 提供 |
  |---|---|
  | `_cffi_backend.so` 要求 | `LIBFFI_BASE_7.0`、`LIBFFI_CLOSURE_7.0` |
  | 内置 `libffi.so` 提供 | `LIBFFI_BASE_8.0/8.1`、`LIBFFI_CLOSURE_8.0` |

  动态链接器按「名字 + 哈希」匹配符号版本，要求的标签在提供方不存在，
  即使 `ffi_type_sint8` 存在且全局可见也会报找不到。

- 修复方式：`android/tools/patch_cffi_libffi_version.py` 把两处要求字符串
  **原地**改为 `8.0`（长度不变，不移动任何偏移），并按 ELF 标准哈希算法
  重算对应的 `vna_hash`。脚本幂等，已入库可复现。
- 核对结果：要求集合与提供集合**完全匹配，缺失为 0**。

### 新增

- **环境自检**（不依赖 Python `ctypes`）：
  - Java 侧记录 `System.loadLibrary("ffi")` 结果与 `nativeLibraryDir`，
    经静态字段供桥读取，作为主检；
  - Python 侧 `ctypes` 符号可见性探测作为次检（`_ctypes` 不依赖 libffi，
    已核实其 `DT_NEEDED` 无 `libffi`）；
  - 暴露到 `/api/status` 的 `selfcheck`，状态卡提供 **「环境自检」** 与
    **「复制诊断信息」**（含脱敏日志）按钮。
- `System.loadLibrary` 失败不再静默吞掉，写入 Logcat（标签 `igsync.shell`）。

### 调整（UI）

- **右上角胶囊成为账号入口**：
  - 未登录 → 「未登录」，点击展开登录卡并聚焦 Apple ID；
  - 已登录 → 绿点 + 脱敏 Apple ID（如 `z***@gmail.com`），点击弹账号菜单
    （账号会话状态 / 切换账号 / 退出登录）；
  - 等待 2FA → 「等待验证码」，点击聚焦验证码输入框。
- 登录成功后登录卡自动收起，账号信息只由胶囊承载。
- **状态卡去重**：移除「账号会话」「绑定账号」两个重复项，保留
  云端照片/视频、本地文件、已去重关联、剩余空间、上次同步、当前任务、进度条。
- 操作区移除「登录 / 换账号」「退出登录」两个大按钮，统一收进账号菜单。
- 门控保持不变：未登录时同步/预览/自动同步置灰并提示「请先登录 Apple 账号」。

### 校验

- **56 个离线测试全部通过**，`ruff` 无告警；
- JS 语法通过，元素 ID 与脚本引用零缺失，旧元素无残留引用；
- 补丁脚本幂等性与哈希算法已交叉验证（与 libffi 自带 `vd_hash` 逐项一致）。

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

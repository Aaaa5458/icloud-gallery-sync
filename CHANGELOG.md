# Changelog

本项目遵循语义化版本。安卓 APK 与 Python 包版本号保持一致。

## 0.3.31 — 2026-12-22

**核心**：按用户要求移除「云端」浏览功能，保留照片/视频双向同步、登录与全部设置。

### 移除
- 删除底部「云端」标签、概览页「查看 iCloud 里的内容」入口、云端清单/缩略图/全屏查看器页面与前端脚本样式。
- 删除 `/api/cloud`、`/api/cloud/thumb`、`/api/cloud/preview` 三个后端接口、`cloud_thumbs.py`、后端全库资源索引与按 URL 下载代码、状态库云端分层页查询及对应专属测试。
- CSP 撤掉仅用于查看器视频的 `media-src` 指令；新增回归测试确认界面与接口不再暴露云端浏览功能。
- 全量 221 项测试通过，ruff 全过；覆盖安装不丢登录与设置。

## 0.3.30 — 2026-12-22

**核心**：修复云端缩略图/大图逐张打 iCloud 导致的 20 秒超时与黑屏，改为一次全库索引 + 带超时的 CDN 下载。

### 修复
- 云端缩略图与大图不再每张发一次 CloudKit「按 ID 查询」（一屏 40 张曾产生 40+ 次往返，触发 `PyiCloudAPIResponseException` 限流，并把本地 HTTP 服务与浏览器连接池占死，导致概览页 20 秒超时、云端清单卡「正在读取云端清单…」、点击大图黑屏）。
- 改为一次遍历全库把资源 URL 缓存到内存（10 分钟 TTL，与同步引擎共享全库遍历），后续缩略图/大图直接按 URL 流式下载，零逐张查询。
- 资源下载加连接/读取超时（8s / 45s）与单张大小上限，避免单张卡死拖垮整页。
- 单张失败 60 秒退避 + 连续失败 6 张触发 30 秒全局熔断，iCloud 限流时保护 `/api/status`、`/api/cloud` 继续秒回。
- 全屏查看器加「正在加载」与超时/失败提示（含「点同步一次后本地查看」引导），不再黢黑一片；关闭/切换条目时清理定时器。

### 测试
- 新增 4 项回归：40 张缩略图只触发 1 次全库遍历且零按 ID 查询、按 URL 下载带超时与大小上限、单张失败退避、查看器加载/超时提示；全量 237 项通过，ruff 全过。

## 0.3.29 — 2026-12-22

**核心**：云端条目缩略图优先复用本地文件，新增点击全屏查看大图 / 视频。

### 修复

- **「已上传」条目不再空白占位**：云端缩略图改为优先读取状态库已关联的本地文件，
  刚上传、iCloud 端还没生成缩略图资源的照片也能立刻显示；本地文件按目录白名单
  校验，防止越权读取任意文件；
- **CSP 放行媒体**：HTML 响应新增 `media-src 'self' blob:`，使查看器里的视频可播放。

### 新增

- **点击云端条目全屏查看**：新增 `/api/cloud/preview?asset_id=` 接口，本地原图 /
  原视频优先，否则按需拉取 iCloud 原图；视频支持 HTTP Range 以便拖动进度；
  前端查看器支持左右切换、Esc / 物理返回键关闭、加载失败提示；
- **回归测试**：新增本地文件优先、越界路径拒绝、大图预览优先本地、视频 Range 等
  测试（共 233 项）。

## 0.3.28 — 2026-12-21

**核心**：上传恢复指纹校验、`uploaded_pending` 超时回退、去重策略可配置、控制台安全加固。

### 修复

- **意图认领 / 模糊恢复校验明确指纹**：`_claim_upload_intent` 与
  `_find_ambiguous_upload` 在文件名+大小命中后，若远端指纹是明确的
  md5/sha1/sha256 十六进制哈希且与本地内容不一致则跳过，避免把同名同大小但
  内容不同的远端照片误认领并永久漏同步；
- **`uploaded_pending` 24 小时超时回退**：上传被接受但长期未在云端认领时清掉
  `synced_sha256` 与 pending 状态重新上传；同步与预览结果给出剩余待确认数量；
- **空间保护逐项预算**：下载按可用空间逐项累计 `planned_bytes`，放不下的单个
  文件只跳过自身，不再整轮中止；无时间戳资产不再被 `download_since_days` 过滤；
- **`uploaded_pending` 认领后补发下载阶段完成事件**，通知栏/进度条不滞留；
- **Windows 保留文件名**（CON/NUL/COM1…）自动加 `_` 前缀；
- **Web 控制台安全加固**：令牌改地址栏 fragment 并通过 `/api/session` 换
  HttpOnly Cookie（旧 `?t=` 兼容）；HTML 响应带随机 nonce 的 CSP 与
  `X-Frame-Options: DENY`；POST 同源 Origin/Referer 校验；Host 白名单；令牌比较
  改用 `hmac.compare_digest`；
- **文档**：README 移除不可用的 wheel 下载指引，更新空间策略、配置表与 Android
  文档版本号。

### 新增 / 变更

- **`dedupe_mode: balanced | strict`**：默认保持「同名+同大小」兜底；`strict`
  改为仅按指纹/哈希判重，疑似重复继续上传并在预览/结果/CLI 计数；
- **`matched_by_name_size` 可见**：进入同步/预览结果、CLI 输出与控制台「上次结果」；
- **`links.linked_sha256` 参与远端匹配**：已知链接内容哈希加入远端指纹索引，
  避免重复上传已知云端内容；
- **回归测试**：新增指纹不一致不认领、`uploaded_pending` 超时回退、`strict`
  模式上传、同名同大小计数、`linked_sha256` 匹配、无时间戳资产、逐项空间预算、
  Windows 保留名、配置校验、CLI 提示与控制台 CSP/Origin/Host/fragment 换 Cookie
  等测试（共 229 项）。

## 0.3.27 — 2026-12-21

**核心**：数据完整性加固——状态库 schema 迁移、上传意图日志与崩溃恢复、本地文件重命名/移动识别。

### 修改

- **状态库版本迁移（SCHEMA_VERSION=2）**：`state.py` 建立 `MIGRATIONS` 逐级迁移框架，
  `PRAGMA user_version` 记录真实版本；打开旧库前用 `VACUUM INTO` 生成
  `state.sqlite3.bak-v{n}` 快照（权限 0600），单步事务失败回滚并报错；拒绝打开高于
  当前程序支持的库；只读连接兼容未迁移旧库；
- **上传意图与崩溃恢复**：上传前写入 `upload_state='uploading'` 与 `upload_started_at`；
  进程在「iCloud 已创建资产、本地尚未写入链接」窗口被杀后，下一轮按时间窗与
  文件名+大小找回资产并建立 `recovered` 链接，不重复上传；超过 15 分钟未确认且
  无法自动对齐时默认保守重传，新增 `strict_upload_recovery` 配置可改为跳过并提示；
- **重命名/移动识别**：`local_files` 记录 `dev/ino` 文件身份；改名/移动直接迁移原行，
  保留链接与同步状态，不再重复上传（含真实 iCloud 不透明指纹场景）；复制后删除原件
  （inode 变化）按已同步内容哈希复用旧行；改名同时修改内容则沿用同一行按新内容上传；
- **刚上传资产的认领**：新增上传意图索引，远端新资产与 `uploading` /
  `uploaded_pending` 意图匹配时直接建立链接，避免把刚上传成功的文件再完整下载；
- **测试**：新增迁移成功/失败回滚/高版本拒绝/只读兼容、重命名、复制删除、上传崩溃
  恢复、15 分钟阈值与严格恢复模式等 11 项回归测试（共 217 项）。

## 0.3.26 — 2026-12-21

**核心**：修复 0.3.25 权限已授予时启动白屏。

### 修复

- **启动白屏**：`UiEffects.fadeSwap()` 只在权限页不可见时才把 WebView 设为
  `VISIBLE`；权限已授予的设备启动时权限页仍可见，WebView 保持 `GONE`，
  淡入动画执行也看不到内容。改为在过渡开始前无条件将目标视图设为 `VISIBLE`，
  并补充回归测试防止再次出现。

## 0.3.25 — 2026-12-20

**核心**：应用美化与动效设计落地，Java ↔ Python（Chaquopy）原生接口收敛为分层门面。

### 修改

- **原生主题与自适应配色**：`colors.xml` 建立统一品牌色板（与 Dashboard 的 `--primary`
  对齐），新增 `values-night/` 暗色主题与配色，状态栏、导航栏、权限页随系统浅/深色自适应；
  权限引导页加入应用图标与副标题层次，文字色跟随主题属性，避免暗色下对比度不足；
- **原生动效与触觉反馈**：新增 `UiEffects.java`，按官方 `ViewPropertyAnimator` 规范实现
  权限页入场、权限页→Dashboard 交叉淡入淡出，并读取 `Settings.Global.ANIMATOR_DURATION_SCALE`
  尊重系统动画无障碍设置（关闭动画时直接切换、无等待）；`HapticFeedbackConstants.CONFIRM`
  / `VIRTUAL_KEY` 为授权、目录选择、返回交互提供轻量触觉反馈；新增 `res/anim/` Activity
  转场动画样式 `WindowAnim.Igsync`；
- **Dashboard 动效语言**：补充统一动效变量（`--ease-std`、`--dur-fast`、`--dur-med`）、
  视图切换淡入（`viewIn`）、云端缩略图加载完成淡入与骨架微光（`shimmer`），并加入
  `@media (prefers-reduced-motion: reduce)`；系统减少动效时不确定进度条改为静态可见态；
- **Android API 调用分层**：新增 `PyBridge.java` 统一封装 libffi 预加载、Python 运行时
  初始化（`Application Context`）、`igsync_app` 模块调用、异常隔离与日志，对外提供
  `startEngine` / `maybeAutoStart` / `stopSync` / `stopTransfersOnly` / `notificationState` /
  `autoSyncAllowed` 等语义化方法；`MainActivity`、`SyncService`、`SyncWorker` 不再散落
  `Python.getInstance().getModule(...)`，同时保留 `/api/status` 的 libffi 自检诊断字段。

## 0.3.24 — 2026-12-21

**核心**：按 Android 官方规范系统梳理并升级前台服务、后台调度、WebView、权限与网络安全接口。

### 修改

- **Android 15 `dataSync` 前台服务超时合规**：`SyncService` 实现 API 35 的
  `onTimeout(int, int)`，到时立即停止当前传输（保留 WorkManager 自动同步调度）、
  释放唤醒锁并 `stopForeground(STOP_FOREGROUND_REMOVE)` + `stopSelf()`，避免
  `RemoteServiceException` 崩溃；`startForeground()` 显式传入
  `FOREGROUND_SERVICE_TYPE_DATA_SYNC`；
- **通知栏停止同步**：新增 `Notification.Action` + `PendingIntent.getBroadcast`，
  动态注册仅本应用可见的 `RECEIVER_NOT_EXPORTED` 广播，不打开应用即可停止当前传输；
- **开机恢复合规**：`BootReceiver` 不再从 `BOOT_COMPLETED` 直接启动 `dataSync`
  前台服务（Android 15+ 禁止），改为 `SyncScheduler.scheduleOnBoot()` 以 `KEEP`
  策略恢复 WorkManager 周期任务；引擎启动时由 `ensure_auto_schedule()` 按当前设置
  精确对齐调度；
- **WorkManager 约束与网络判断**：充电限制下放到 `setRequiresCharging()`，避免无效唤醒；
  `SyncWorker` 判定不计费网络时同时要求 `NET_CAPABILITY_INTERNET` 与
  `NET_CAPABILITY_VALIDATED`；
- **WebView 安全与生命周期**：`shouldOverrideUrlLoading()` 只允许本机 Dashboard
  （`127.0.0.1`/`localhost`），外链交系统浏览器；`DirPickerBridge` 回调切回 UI 线程；
  新增 `androidBack()` 让物理返回键先关登录层/退回概览页，再经 `AndroidBridge.appFinish()`
  退出；`onDestroy()` 移除并 `destroy()` WebView 防内存泄漏；
- **网络安全配置**：以 `res/xml/network_security_config.xml` 取代全局
  `usesCleartextTraffic="true"`，明文仅限本机 Dashboard，与 iCloud 的通信仍强制 HTTPS；
- **权限与相册清单**：补齐 Android 13+ `READ_MEDIA_IMAGES` / `READ_MEDIA_VIDEO`
  细粒度媒体权限；用 `PowerManager.isIgnoringBatteryOptimizations()` 显示真实电池
  白名单状态；MediaStore 查询按 `DATE_ADDED DESC` 排序，与系统相册时间流一致；
- **测试与校验**：新增前台服务超时合规、通知动作、开机调度、WebView 安全与网络配置、
  Android 桥接等回归测试，共 203 项离线测试通过。

## 0.3.23 — 2026-12-21

**核心**：查清并收敛「待上传 143」的来源，修复「云端」页一直停在加载中。

### 修改

- **待上传严格来自当前上传来源**：`plan_once()` 在「仅上传系统相册内容」模式下，
  按 `gallery_media.txt` 当前清单严格过滤待上传项，并把清单外仍标 present 的旧本地记录
  收敛为 missing。旧版全目录扫描留下的 `local_files` 残留不再混进「待上传 N」或后续上传；
  清单尚未刷新出来时按空来源处理，绝不误报；
- **系统相册清单更贴近相册 App**：`GalleryMedia.java` 排除回收站（`IS_TRASHED`）、
  写入未完成（`IS_PENDING`）、应用私有目录（`Android/data|obb|media`）与系统缩略图目录，
  并对路径去重；
- **上传来源透明化**：`status()` 返回 `upload_source`（是否仅相册、相册清单项数、上传目录数），
  概览页与预览结果显示「仅系统相册清单 N 项」或「上传目录 N 个」，让「待上传 N」有据可查；
- **云端页不再无限加载**：`/api/cloud` 对任何异常统一回传 JSON 错误（避免空响应让 fetch 挂起），
  前端请求加 20 秒超时、错误就地显示在云端页；缩略图维持 2 并发队列并新增单张 15 秒超时
  释放槽位；`webui.status()` 也改为只读连接，与概览页计数保持一致；
- **测试与校验**：新增相册残留过滤、上传来源字段、云端异常 JSON、只读状态与非相册媒体过滤
  等回归测试，共 199 项离线测试通过。

## 0.3.22 — 2026-12-21

**核心**：修复横屏白屏、预览/同步期间云端清单一直转圈与进度不刷新。

### 修改

- **横屏不再白屏**：MainActivity 声明 `configChanges="orientation|screenSize|..."`
  并覆写 `onConfigurationChanged`，旋转屏幕时不再销毁重建 WebView，页面与当前视图保持不变；
- **状态库只读视图**：`State(readonly=True)` 用 `mode=ro` 连接，跳过 `PRAGMA journal_mode=WAL`、
  建表 DDL 与权限收紧等写操作。`status()` 状态轮询与 `GET /api/cloud` 云端清单改走只读连接，
  后台同步/预览持有写事务时不再互相阻塞——之前会因写锁卡住，表现为「正在读取云端清单…」
  一直转、预览进度条不刷新；云端清单文件尚不存在时直接返回空列表；
- **预览更明显**：预览运行时进度条标题明确显示「预览中（只读，不传输）」，
  扫描阶段给出「正在扫描本地与 iCloud 索引…」提示，不再只显示笼统的「扫描中」；
- **测试与校验**：新增写事务并发只读读取、云端清单只读连接、横屏配置与预览文案断言，
  共 194 项离线测试通过。

## 0.3.21 — 2026-12-21

**核心**：修复重启 App 后「云端」页缩略图全部显示灰色占位的问题。

### 修改

- 0.3.20 的缩略图请求依赖登录流程留在内存里的 API 对象；覆盖安装或重启 App 后，
  登录态是从磁盘 Cookie 恢复的，该对象为空，导致每张缩略图都被直接放弃。
  现在与同步引擎走同一条会话恢复路径（`PyiCloudBackend.connect()` 从 Cookie 重建服务），
  无需重新登录即可显示缩略图；
- 缩略图读取/下载失败原因写入日志页（INFO 级），便于定位单张失败是会话过期还是资源缺失；
- 新增「无内存 API 对象时仍能从会话恢复取图」回归测试，共 191 项离线测试通过。

## 0.3.20 — 2026-12-21

**核心**：「云端」页显示真实照片缩略图，不再只是一排灰色占位图标。

### 修改

- **云端缩略图**：新增 `GET /api/cloud/thumb?asset_id=...`，按需读取 iCloud 小尺寸图片
  资源（照片 `thumb`、视频封面 `thumb_image`，小原图兜底），通过图片魔数过滤视频等
  非图片字节；缩略图缓存在状态目录 `thumbs/`（最多 600 张自动清理旧文件），
  并限制同时最多 2 个远端下载、复用同一照片服务对象，避免并发打爆 iCloud；
  不下载原图、不新增原生图像库依赖；
- **界面**：云端列表每项显示 44px 缩略图（懒加载，失败回退占位图标），
  说明文案同步更新；
- **测试与校验**：新增缩略图缓存、视频字节跳过、未知资产拒绝与 HTTP 路由测试，
  共 190 项离线测试通过。

## 0.3.19 — 2026-12-21

**核心**：可随时停止正在进行的同步；上传来源可选「仅系统相册」；新增 iCloud 内容浏览入口。

### 修改

- **停止同步按钮**：概览页任务运行中显示「停止同步」，支持一次性同步、预览和自动同步。
  引擎在上传/下载每一项之间、扫描文件与刷新云端索引时检查停止信号，当前文件传完即停，
  未完成项留待下次继续；同步结果显示「已手动停止」；新增 `POST /api/stop`；
- **仅上传系统相册内容**：设置新增 `gallery_only` 开关。Android 侧通过
  `GalleryMedia.listPaths()` 查询 MediaStore 图片/视频路径并写入状态目录
  `gallery_media.txt`；引擎扫描上传来源时改用该清单，Pictures 等目录里的缓存图、表情、
  应用素材不再被扫描上传；清单里没有的旧上传行标记为 missing；桌面/清单不可用时跳过上传扫描
  并给出提示；
- **查看 iCloud 内容**：新增底部「云端」标签页与概览页「查看 iCloud 里的内容」入口。
  状态库新增分页查询 `list_remote_assets_page()`（支持媒体类型筛选、文件名搜索），
  接口 `GET /api/cloud` 返回文件名、类型、大小、拍摄时间、同步状态（仅云端 / 已下载 /
  本地已有 / 已上传），界面支持搜索、筛选与「加载更多」；
- **测试与校验**：新增同步中途停止、仅相册模式、云端清单分页筛选、界面入口与
  Android MediaStore 桥接断言，共 185 项离线测试通过。

## 0.3.18 — 2026-12-21

**核心**：上传前识别 iCloud 里已经存在的同名同大小照片，不再重复上传。

### 修改

- **上传去重兜底（指纹不透明）**：真实 iCloud 的 `resOriginalFingerprint` 多为不透明串，
  无法换算成本地 MD5 / SHA-1 / SHA-256，只靠内容指纹比对时，上传目录里与 iCloud 已有
  照片同名同大小的文件会被再次上传。现在 `reconcile_local` 与 `plan_once` 在指纹未命中
  时，再用「文件名（忽略大小写）+ 字节数」匹配云端资源（含实况视频资源），命中即建立
  `matched` 链接并标记已同步，不消耗下载流量；
- **防误判**：若远端指纹是明确的十六进制内容哈希且与本地不一致，或该云端资产已被另一个
  内容哈希不同的本地文件链接过，则不走同名同大小匹配，仍按新文件上传；状态库为
  `remote_resources` / `remote_assets` 增加 `(filename NOCASE, size)` 索引；
- **测试与校验**：新增同名同大小去重、明确哈希不同仍上传、实况视频大小写不敏感匹配、
  已链接内容不同不误跳，以及哈希判定单元测试，共 178 项离线测试通过。

## 0.3.17 — 2026-12-21

**核心**：让后台互传真正跑得住，并让通知栏显示实时上传/下载进度。

### 修改

- **通知栏实时进度**：`SyncService` 新增每秒轮询线程，读取 Python 侧紧凑状态
  `igsync_app.notification_state()`，按阶段更新常驻通知：
  - 上传：`相镜 · 正在上传 7 / 234` + 当前文件名 + 进度条；
  - 下载：`相镜 · 正在下载 12 / 50` + 当前文件名 + 下载速度 + 进度条；
  - 扫描清单 / 校验文件：对应标题 + 不确定进度条；
  - 空闲：`正在守护 iCloud 照片同步`；自动同步等待新照片时显示
    `自动同步运行中 · 等待新照片`；上次出错时提示点开应用查看；
  - 只在内容变化时更新通知（`setOnlyAlertOnce`），低重要性通道不响铃；点击通知回到应用；
- **后台保活加固**：清单显式声明 `stopWithTask="false"`，划掉任务后仍由
  `START_STICKY` 前台服务继续运行；传输/扫描阶段持有 `PARTIAL_WAKE_LOCK`
  （12 小时上限、空闲自动释放），避免息屏后 CPU 休眠导致互传中断；
  进入后台任务移除时的重启调用加了异常保护；
- **引擎进度收尾修正**：上传/下载结束时上报 `done=True`，通知栏和状态页才能从
  「上传中/下载中」回到守护态；下载阶段不再一开始就报「校验中」，拿到完整文件后
  才切到校验，通知栏的「下载中」与真实阶段一致；
- **测试与校验**：新增下载/上传完成标记、通知状态 JSON、安卓服务与清单断言，
  共 173 项离线测试通过，`ruff` 通过。

## 0.3.16 — 2026-12-20

**核心**：修复动图（GIF）被算成视频、日志页打开停在旧位置、以及登录失败红框只剩
「登录失败：」三个界面问题。

### 修改

- **媒体类型分类加固**：`_media_type_of()` 改为先看 `original` 资源的真实 UTI / 扩展名，
  再参考 `item_type`。pyicloud 的 `ITEM_TYPES` 白名单不包含 `com.compuserve.gif`、
  `com.adobe.dng-raw-image`、`public.avif`、`public.tiff`、`public.webp` 等，未知类型会
  回落成 `movie`，导致动图/ProRAW 被计入视频；现在按资源类型归类，动图与 RAW 仍算照片，
  实况照片仍算照片，真正的 MOV/MP4/M4V 仍算视频。重新同步/列目录后状态库里的旧
  `media_type` 会被更新，统计自动纠正；
- **日志自动显示最新**：新增 `scrollLogsToLatest()`，切到「日志」标签时补滚到底部
  （隐藏标签页期间追加日志时浏览器会忽略 scrollTop 赋值，所以要等显示后再滚一次）；
  停留在日志页且本来就在底部时继续自动跟随，上翻查看历史时不会被轮询拉回；
- **登录错误文案**：红框直接显示完整错误，不再按第一个「：」截断；`-900007` 给出
  区域/限流说明，底层异常为空时也补上可读兜底，不再出现空白的「登录失败：」；
- **测试与校验**：新增 GIF/DNG/AVIF/真实视频分类、空异常兜底、错误文案与日志滚动回归
  测试，共 169 项离线测试通过，`ruff` 通过。

## 0.3.15 — 2026-12-20

**核心**：修复 0.3.14 真机「验证码已提交，但会话未被 Apple 信任」——2FA 挑战建立后切国区
端点，把 idmsa 认证请求头一起改成了 `.com.cn`，Apple 校验不一致，`bridge/step/2` 与
`verify/trusteddevice/securitycode` 直接返回 401（空响应体），验证码再对也提交不上去。

### 真机日志定位

- 14:03:10 `bridge/step/0 = 200`（此时 `Origin` 与 `X-Apple-OAuth-Redirect-URI` 仍是
  `https://www.icloud.com`）；
- 14:03:26 `validate = 421 country=CN` 触发切域，同时改了 `_home_endpoint`、session 的
  `Origin`/`Referer`，并把 `X-Apple-OAuth-Redirect-URI` 变成 `https://www.icloud.com.cn`；
- 14:03:35 提交验证码：`bridge/step/2 = 401`（空响应体），随后回退的
  `verify/trusteddevice/securitycode` 也 401，最终只显示「会话未被信任」。

### 修改

- **固定挑战期认证头**：新增 `auth_challenge_pending()`、`capture_auth_context()`、
  `apply_pinned_auth_headers()`、`clear_auth_context()`；登录准备阶段在切区前快照
  `Origin`、`X-Apple-OAuth-Redirect-URI`、`User-Agent` 及 `scnt`、
  `X-Apple-ID-Session-Id`、`X-Apple-Auth-Attributes`（只记项数，不记值）；
- **只固定 idmsa 请求**：请求包装器对 `idmsa.apple.com`（bridge/step、securitycode、
  2sv/trust 等）套用快照头；setup/validate/accountLogin 仍按当前区域走 `.cn`，
  切区修复不受影响；
- **生命周期清理**：登录成功、取消或重置登录时清除快照，下次挑战重新采样；
- **诊断增强**：`2FA 提交异常` 日志现在打印脱敏后的异常文本与错误码（如 401），
  不再只留一个空冒号；
- **校验**：新增 4 个回归测试（快照固定、切区不污染 idmsa、非 idmsa 不注入、异常日志），
  共 164 项离线测试通过，`ruff` 与版本一致性检查通过。

## 0.3.14 — 2026-12-20

**核心**：「只下载最近 N 天」的 N 改为用户可自定义并持久化（1–3650 天，默认 30 天）；
所有设置改为自动保存，并在共享存储备份，覆盖更新或重装后不再被重置。

### 修改

- **N 可自定义**：设置页选项文字实时显示实际天数（如「只下载最近 30 天」），
  天数输入框支持 1–3650 天、默认 30 天；切换「全部 / 只下载图片 / 只上传」时
  仍记住用户设置的 N，切回按天模式无需重填；
- **新增 `recent_days` 配置项**：保存界面天数偏好，旧配置缺失时从
  `download_since_days` 自动迁移；`status` 接口一并返回，保存时校验 1–3650；
- **所有设置自动保存**：切换范围、修改天数/保留空间/下载目录/上传目录/快捷目录、
  开关自动同步与省电条件、调整间隔后 600ms 防抖自动写入 `config.json`，
  「保存设置」按钮保留；不再因为忘记点保存或更新后回退；
- **共享存储备份与恢复**：每次保存同步写入
  `/sdcard/Download/相镜设置备份.json`；应用启动时若私有配置缺失（卸载重装/清数据），
  自动从备份恢复账号、区域、同步范围、天数、目录、保留空间、自动同步条件等全部设置，
  登录 Cookie 仍只留在应用私有目录；
- **校验**：新增 5 个回归测试，共 174 个离线测试通过，`ruff` 与版本一致性检查通过。

## 0.3.13 — 2026-12-20

**核心**：0.3.12 已能检测出缺 `X-APPLE-WEBAUTH-TOKEN`，但真机上仍只看到「会话缺少信任票据」
提示——旧 cookie 文件缺票导致 Apple 的 `accountLogin = 200` 虽成功却 `hsaTrustedBrowser=false`，
票据无法自动补回（Apple 只对通过验证码的会话下发）。本版把「必须重新验证」做成明确状态与
一键流程，并在重新登录前清掉坏会话，确保新登录能真正拿到票并落盘。

### 修改

- **票据可用性按域校验**：新增 `_webauth_cookie_usable()`，不再只看 cookie jar 里有没有
  `X-APPLE-WEBAUTH-TOKEN`，而是确认它属于当前 setup 主机；残留的旧区域 `.icloud.com` 票据
  不会再被误判为可用；
- **恢复诊断补齐**：`recover_webauth_session()` 每一步（trust_session / accountLogin / www）
  后记录诊断（cookie 键名、是否 trusted、session data 关键键是否存在，均只记布尔）；
- **缺票状态明确化**：状态接口新增 `needs_relogin`，`last_error` 含「信任票据」时即使会话
  文件仍在，也显示「会话缺少 iCloud 信任票据」提示条并自动打开登录层；同步/预览/自动同步
  按钮禁用，避免反复撞 421；
- **一键重新登录**：告警条「重新登录」自动预填账号与已固化区域（国区 `cn`），提交登录前
  `drop_stale_untrusted_session()` 只删除缺少信任票据的坏会话文件，完好登录态不受影响；
  JS 登录层同步预填账号与区域，不再默认「自动」导致国区账号走错域；
- **登录成功清理旧错误**：`login` / `verify_2fa` / `verify_2sa` 成功后清空旧的缺票错误，
  状态页不再残留「需要重新验证」；
- **校验**：新增 4 个回归测试，共 153 个离线测试通过，`ruff` 与版本一致性检查通过。

## 0.3.12 — 2026-12-20

**核心**：修复「国区域路由已修好、`accountLogin = 200` 之后仍报 421」——真正缺的是
`X-APPLE-WEBAUTH-TOKEN` 信任票据（Apple 只对通过 2FA 的会话下发），且缺票错误被误显示成 421。

### 真机日志定位

- `validate` 421 响应体已能识别 `country=CN` 并切 `.cn`，`accountLogin` 拿到 200；
- 但 `_validate_token()` 在发请求前就因 cookie jar 缺 `X-APPLE-WEBAUTH-TOKEN` 直接失败，
  随后 pyicloud 误走 2FA 分支，在无密码的预览路径报 `No password set`；
- 代码把 `No password set` 映射成「照片库访问受限（421）」，掩盖了真正原因。

### 修复

- **信任票据恢复**：新增 `recover_webauth_session()`，缺票时按正规入口依次尝试
  `trust_session()`（`/2sv/trust` 是 Apple 重发 webauth 票的入口）→
  `_authenticate_with_token(require_trust=False)` → 访问 www.icloud.com(.cn) 兜底；
- **提前补票**：`create_service()` 在 `authenticate()` 之前先恢复票据；认证失败时若缺票，
  先补票再重放一次 authenticate；
- **不再误报 421**：`No password set` / `Missing X-APPLE-WEBAUTH-TOKEN` 现在明确提示
  「会话缺少信任票据，请退出登录后重新登录并在验证码步骤完成验证」，不会悄悄清登录态；
- **登录后确认票据**：`_finish()` 在测照片库前先 `ensure_web_session()` 补票；
- **国区登录更稳**：`auto` 模式下若落盘已确认国区，登录也从 `.cn` 起步，避免 302；
- **校验**：新增 3 个回归测试，共 149 个离线测试通过，`ruff` 与版本一致性检查通过。

## 0.3.11 — 2026-12-20

**核心**：修复 0.3.10 国区识别过晚的问题——`validate` 返回 421 时 pyicloud 把响应包成异常抛出，
响应体里的 `country=CN` 被吞，导致即使 302 已经切到 `.cn`，预览任务仍报「照片库访问受限（421）」、
扫描后一直空闲。同时优化状态提示与日志页排版。

- **提前识别国区**：`detect_partition()` 改读 `error.response`，从 421 响应体的 `country=CN`
  或 `domainToUse` 立即切到 `setup.icloud.com.cn` / `www.icloud.com.cn` 并同步请求头；
- **会话状态复用**：`_prepare_service_session()` 复用落盘 `domain_hint=cn`，配置 `auto` 时也直接走
  `.cn`，不再从裸 `setup.icloud.com` 起步吃 302/421；`_finish()` 登录后把 `region` 固化为 `cn`；
- **避免旧域分区串台**：切域后不再把旧域响应头的 `x-apple-user-partition` 套到新域主机；
  已确认区域后 `_alternate_setup_endpoint()` 跳过 `.com/.cn` 来回切换；
- **补全 Web 会话票据**：`create_service()` 认证成功后若缺 `X-APPLE-WEBAUTH-TOKEN`，
  访问 `www.icloud.com.cn` 补建 web 会话并落盘状态，消除 421「Missing X-APPLE-WEBAUTH-TOKEN cookie」；
- **界面排版**：长提示（421/会话过期）改为完整换行不再单行省略；补齐设置页两栏对齐；
  日志区放大可滚动高度、调小等宽字号、按钮均匀换行；底部导航留白避免裁切设置页末尾说明；
- **校验**：新增 2 个回归测试，共 146 个离线测试通过，`ruff` 与版本一致性检查通过。

## 0.3.10 — 2026-12-20

**核心**：修复国区账号 `accountLogin = 302 {"domainToUse":"iCloud.com.cn"}` 未被消费，
导致扫描后一直是空闲、读不到云端照片清单的问题。

- **消费 302 `domainToUse`**：`_wrap_request()` 同时覆盖正常返回与 pyicloud 抛异常
  （响应挂在 `error.response`）两条路径，解析 `domainToUse` / `Location`，自动把
  `_setup_endpoint`、`_home_endpoint`、`_is_china_mainland` 与 `Origin`/`Referer`
  一起切到正确区域，并保留 `p{N}-` 分区前缀；
- **切域后重放认证**：`_authenticate_with_domain_retry()` 在捕获 302 切域后重放一次
  `authenticate()`，避免本次登录/预览直接失败；
- **域与请求头同步**：`enforce_region_endpoint()` 与 `restore_session_state()` 不再只
  改 setup 端点，同时同步 home 端点和请求头，消除「域不匹配 → 302/421」的循环；
- **落盘持久化**：`session_state.json` 新增 `domain_hint`、`home_endpoint`、
  `china_mainland`，覆盖安装/重启后直接命中正确域；
- **校验**：新增 5 个回归测试，共 144 个离线测试通过，`ruff` 与版本一致性检查通过。

## 0.3.9 — 2026-12-20

**核心**：修复「点预览后 iCloud 照片/视频统计仍为 0」，以及干净构建丢失同步引擎。

### 预览统计为 0 的根因与修复

- **All Photos 静默空库回退**：pyicloud 迭代「所有照片」前先查云端 Hyperion
  计数端点拿总数，再以 `offset = len(album) - 1` 分页。该计数端点在部分账号/
  分区下返回 0（解析失败被吞成 0，不抛异常），导致清单为空、统计停在 0。
  现在 `list_assets()` 在「所有照片」为 0 项时自动回退到不依赖计数端点的
  「最近添加」索引（`startRank` 窗口分页）遍历全库；
- **照片/视频分列判定加固**：`_media_type_of()` 兼容 `movie`/`video`、
  文件名扩展名与 UTI，避免 item_type 缺失时视频全被算成照片；
- **空库提示与诊断**：首次列出 0 项打醒目 warning 并提示 `igsync reset-remote`；
  `/api/status` 新增 `remote_index`，状态卡区分「未读到云端清单」与「云端确实为空」；
- **登录后会话修复重试**：`_finish()` 补全 web 会话后重试 `sync_cursor()`，
  成功后清除误导性的「读取 iCloud 照片库失败」警告。

### 构建修复

- `android/app/build.gradle`：去掉配置阶段把 `src/igsync` 复制进 `build/` 的做法
  （`gradle clean` 会清空该目录导致 APK 丢引擎），改为让 Chaquopy 直接指向 `../src`。

### 校验

- 132 个离线测试通过，`ruff` 全过，JS 语法与版本一致性检查通过；
- `gradle clean assembleRelease` 干净构建核验通过，引擎 22 个 `.pyc` 完整入包。

## 0.3.8 — 2026-12-20

**核心**：预览/同步走 `create_service()` 新建服务，而分区切换与请求日志
之前**只作用于登录流程产出的 api 对象**，这条路完全没覆盖 ——
所以 accountLogin 仍打到裸 `setup.icloud.com` 并 421。

### 硬性 1 & 2：在 accountLogin 的真实调用点强制分区

`create_service()` 现在在调用 `authenticate()`（**真正发出 accountLogin 的
那一行**）之前，依次完成：

1. 套请求日志（完整 URL / 状态码 / partition 响应头）
2. 套稳定浏览器 UA
3. **按 region 强制端点**（国区 `.cn`，global 去 `.cn`）
4. **恢复落盘的 partition/endpoint**（优先于探测）
5. **探测 `x-apple-user-partition`**（**即使返回 421 也读响应头**）
6. 应用分区到 setup 端点

到这一步 URL 已不可能是裸主机。

### 硬性 1：会话状态持久化

`session_state.json` 与 cookie 一起落盘，记录 `setup_endpoint` /
`partition` / `region` / `original_endpoint`。
**覆盖安装、重启、预览恢复时复用**，不会退回默认 `setup.icloud.com`。
登录成功后由 `_finish()` 写入。

### 硬性 2：分区对所有请求生效

`apply_partition` 改写的是 pyicloud 拼 URL 的 `self._setup_endpoint`，
**accountLogin / validate / photos 全部走同一主机**，不是只包外层。

### 硬性 3：421 本质

分区/区域不对或 web 会话 cookie 不完整。已并行处理：
`/` → `/home` → `/photos` 会话序列、缺票补 `validate`/`webservices`、
cookie 键名与域诊断。若 pyicloud 老流程确实生成不了 token，
**浏览器 cookie 导入 / WebView 提取**作为兜底（方案已留，待确认后做）。

### 硬性 4：状态与验证

失败时保留明确错误与**诊断摘要**（setup/partition/region/票据），
badge 显示「出错」，不清回「空闲/0 项/尚无同步记录」。
APK 含 `VERSION=` / `ENGINE_PATH=` 启动日志。

**交付前已证明**（mock 断言）：
- 已登录预览**不调用 accountLogin**（次数为 0）
- accountLogin **必须使用分区/区域主机**
- 会话状态往返**不退回裸主机**
- 421 日志**含完整 URL 与 partition**

### 校验

**135 个离线测试通过**（+3），`ruff` 全过，版本五处对齐。

## 0.3.7 — 2026-12-20

**关键澄清**：v0.3.6 的代码**确实进了 APK**（`%s job started`、
`_diag_summary`、`BROWSER_UA` 均在 pyc 中），但真机一条都没显示 ——
问题不是「加文案」，而是**日志没到达 UI**。

### 根因：日志在 setLevel 之前发出，被 WARNING 吞掉

`_run` 的 `logger.info("job started")` 排在 `setLevel(INFO)` **前面**，
按 root 的 WARNING 阈值被丢弃；而同一 commit 的
`job plan ended with error` 排在 setLevel 之后所以可见。
这个「一半有一半没有」正是日志级别的特征。

**修复**：先放行级别再打日志（`igsync` 与 `igsync.appui` 一起设）。

### 让执行可被证明（清单1）

- **`igsync_app.start()` 启动必打 `VERSION=… ENGINE_PATH=…`**，
  真机一眼确认跑的是这次构建，而非旧 pyc / 旧桥接；
- **请求日志补响应体**（脱敏）：`accountLogin` 与任何非 200 都打印
  `└ 响应体：…`，之前只有 URL/状态码，看不到 421 的原因；
- **`connect()` 明确会话来源**：「复用登录会话，跳过 accountLogin」
  或「未复用登录会话，正在新建 service（可能重新 accountLogin）」。

### 核心阻塞：预览不应重新 accountLogin（清单3）

正常已登录时**只做会话校验与照片接口**，绝不重新 accountLogin。
新增断言测试：**已登录会话下点预览不得调用 `create_service`，
也不得再次 accountLogin**；accountLogin 必须打到分区/区域主机
（`p{N}-setup.icloud.com` 或 `.cn`），不能是裸 `setup.icloud.com`。

### 校验

- **132 个离线测试通过**（+2），`ruff` 全过；
- APK 探针确认 `VERSION`、`accountLogin 响应体`、`_diag_summary`、
  `request_raw`、`BROWSER_UA` 全部进包。

## 0.3.6 — 2026-12-20

点预览无反应、状态停「空闲」、日志停在 accountLogin。**两处缺口**。

### 缺口一：任务完全不可观测

`_run` 之前没有任何阶段日志，任务卡住时**看不出卡在哪**。
现在记录：**启动 → 连接 iCloud → 连接完成 → 扫描照片库 → 结束**，
任何异常都写进「上次结果」，并附 **421 诊断摘要**
（`setup=… partition=… region=… 已获票据=…`），
检测到未接受新条款时追加提示「请先在浏览器登录 icloud.com 检查并接受最新条款」。

### 缺口二：`request_raw` 这条路完全没日志

pyicloud 的请求走 `session.request` **和** `session.request_raw` 两条路，
而我只包装了 `request` —— **一整条请求路径没日志**，所以"无后续请求记录"。
现在两条都包装，并清掉了旧的重复包装代码。

### 其余按清单

- **web 会话强制补全**：`/` → `/home` → `/photos` 全程跟随重定向；
  每次请求后打印关键 cookie 存在性（只布尔）；
  仍缺票时补 `setup/ws/1/validate` 与 `webservices` 初始化；
- **User-Agent**：统一稳定浏览器 UA（Chrome/Safari on macOS），
  诊断记录当前 UA；
- **条款检查**：诊断含 `terms_pending`，受限时给出浏览器接受条款的提示；
- **分区前置**：`detect_partition`/`apply_partition` 在 accountLogin 之前 ✓，
  每步日志记完整 URL + 状态码 + 分区头。

### 校验

- **130 个离线测试通过**（+2），`ruff` 全过；
- 新增测试：UA 设置、`request` 与 `request_raw` 双路径均记录。

## 0.3.5 — 2026-12-20

2FA 已通过但仍 421。**根因是分区切换时序太晚**。

### 根因：accountLogin 在分区切换之前就发出去了

真机日志是铁证：
```
https://setup.icloud.com/setup/ws/1/accountLogin     ← 没有 pXX- 前缀
Saved session/cookies 后 job plan 421
```

分区探测/切换虽然实现了，但跑在 `connect()`（**登录之后**）。
而 `accountLogin` 是 **`trust_session()` 里**发的 —— 2FA 一通过就发，
**远早于** `connect()`。所以登录请求早就打到错误主机并 421 了。

### 修复：分区切换必须在 accountLogin 之前

1. **`_ensure_partition()`** 现在在 `login()` 里、以及
   **`verify_2fa()` 里 `trust_session()` 之前**调用 —— 保证端点在
   accountLogin 发出前就已正确；
2. **每步请求日志**：方法、**完整 URL**、HTTP 状态码、
   `x-apple-user-partition` 响应头（**不记 cookie/token 值**）——
   正是靠它发现那条无 pXX- 前缀的 accountLogin；
3. **region 强制**：选「中国大陆」强制 `setup.icloud.com.cn`，
   global 去掉 `.cn`，auto 交给分区探测 —— 国区账号打 .com 主机同样 421；
4. **`cookie_jar_report()`**：打印 cookie **键名与域**（不打印值），
   确认票能否发到 `pXX-ckdatabasews.icloud.com` / setup 端点；
5. **诊断字段**：`setup_endpoint`、`partition`、`web_tickets`、
   `web_session_codes`、`shard_tried`、`trusted_session`、**`region`**、
   **`cookie_jar`** 全部进「复制诊断信息」；
6. **421 时诊断摘要写进「上次结果」**：`setup=… partition=… region=… 已获票据=…`，
   不用再翻日志。

### 校验

- **128 个离线测试通过**（+5），`ruff` 全过；
- 新增测试：三种 region 的端点强制、cookie 报告不含值、
  分区处理先于业务请求。

## 0.3.4 — 2026-12-20

真机 2FA 验证码反复报错 + 倒计时位置。

### 一、验证码「总是错」的根因

**接口是对的**：pyicloud 走的是 `POST /verify/trusteddevice/securitycode`
（body `{"securityCode":{"code":"123456"}}`），正是 2FA 接口，
**不是** 2SA 的 `validateVerificationCode`。

**坑在返回值语义**：

```python
self.trust_session()
return not self.requires_2sa
```

`requires_2sa` 靠 `hsaTrustedBrowser` 判定，且**验证通过后不复位**。
所以「**码是对的，但会话未被 Apple 信任**」也会返回 False →
被我们的代码当成「验证码不正确」。**这才是反复报错的真因。**

**修复**：区分两种情况——

| 情况 | 提示 |
|---|---|
| 信任已建立仍返回 False | **码确实错** →「验证码不正确或已过期，请输入最新收到的验证码」 |
| 信任未建立 | **不是码错** →「验证码已提交，但会话未被 Apple 信任…请点重新发送」 |

### 二、其他按清单处理

1. **2FA/2SA 接口**：已核实走的是 2FA 接口 ✓
2. **挑战会话状态**：不在提交前重置/清空 session ✓
3. **重发即作废**：重发提示追加「**旧验证码已失效**，请输入最新收到的验证码」
4. **错误码日志**：`_submit_2fa_code` 失败时输出 Apple 原始错误
   （**-21669 = 验证码错误或过期**），pyicloud 吞异常只返回 False，这里补取
5. **PUT 确认通道**：pyicloud 的 bridge 路径已处理通道选择 ✓
6. **mode/channel**：SMS 路径已带 `mode`（push_mode 或 sms）✓

### 三、倒计时 UI 位置

- 60 秒倒计时**从顶部绿色提示条移到「重新发送」按钮正上方**；
- 倒计时进行中按钮保持禁用，**按钮下方显示「XXs 后可重发」**；
- 结束后按钮恢复可点、**倒计时文本消失**。

### 校验

- **123 个离线测试通过**（+4），`ruff` 全过；
- 新增测试：信任未建立**不得**报码错、真码错仍报、重发提示含旧码失效、
  错误码落日志；
- JS 语法通过、元素 ID 零缺失。

## 0.3.3 — 2026-12-20

按你的排查清单实现第 1、2 点（421 最核心路径）。

### 1. 账号分区探测（最高优先级）

**之前的问题**：分片探测是**盲试** p0/p1/p24..p26，碰运气。而 Apple 其实
**直接告诉**账号落在哪个分区 —— `setup/ws/1/validate` 响应头
**`x-apple-user-partition`**。路由错服务器正是 421 的头号原因。

- **`detect_partition()`**：POST validate 读该响应头。**即使响应体是 421，
  响应头仍带这个值**，所以不用等认证成功 —— 这正是我们要它的场景；
- **`apply_partition()`**：把 setup 端点改写为 `p{N}-setup.icloud.com`，
  国区账号保留 `.cn` 主机，并记录原端点与分区值供诊断；
- **`probe_shard_endpoint()`**：先用已知分区，只在未知或失败时才回退盲试。

### 2. Web 会话建立流程完善

- **完整会话序列**：`/` → `/home` → `/photos`，全程跟随重定向，
  让 Apple 逐站下发 `X-APPLE-WEBAUTH-*` 并由 `_save_session_data` 落盘；
- **每跳后打印 cookie 键名存在性**（绝不打印值）；
- **`verify_web_cookies()`**：确认三张票已写入 jar **并落盘**。

### 5. 诊断输出强化

「复制诊断信息」现在明确给出：
- `setup_endpoint`（当前使用的端点）
- `partition`（`x-apple-user-partition` 实际值）
- `web_tickets`（关键 cookie 键名是否存在，只布尔）
- 连同 `web_session_codes` / `shard_tried` / `trusted_session`

### 校验

- **119 个离线测试通过**（+5），`ruff` 全过；
- 新增测试：响应头读取（大小写不敏感、缺失）、.com/.cn 端点改写、
  cookie 存在性报告不含值。

### 待办（第 3、4 点）

- **备用认证模式**（手动注入浏览器 cookie）：实验性，需你确认后做；
- **User-Agent 测试**：需真机验证哪个 UA 不触发 421。

## 0.3.2 — 2026-12-20

**更正：0.3.1 并未真正修复日志竖排**，本版才是。感谢「你自己试试」——
正是自己跑真实渲染路径才暴露出来。

### 为什么 0.3.1 没修好

0.3.1 把原因归为 inline span，并用**手工拼接的 HTML** 验证，没走真实的
`appendLogs()` 路径，所以漏掉了真正的问题。

### 真正根因（computed style 实证）

日志框初始是 `<pre class="empty-log">`（空态居中占位），对应
`#log-box.empty-log { display:flex; align-items:center; justify-content:center }`。
`appendLogs()` 只清了 `textContent`，**没摘掉 `empty-log` class** →
日志框一直是 **flex 容器** → 每条日志成 **flex item 并排** → 竖列多列。

实测 computed style：
- 修复前：`log-box display=flex`，span `x=46/170/388`（并排）
- 修复后：`log-box display=block`，span `x=46, y=83→144→226, w=408`（垂直堆叠）

### 修复

1. `appendLogs()` 有内容即 `classList.remove("empty-log")`；
2. CSS 双保险：`:not(.empty-log)` 强制块级流 + 子项 `display:block`；
3. 去掉 `line-break:anywhere`（逐字符断行）。

### 验证（走真实渲染路径）

用真实 `appendLogs()` + computed style dump + 截图三重验证：
每条日志独立整行、垂直排列，长路径在自己行内换行，级别配色清晰。

### 校验

**114 个离线测试通过**，`ruff` 全过。

## 0.3.1 — 2026-12-20（未真正修复，已被 0.3.2 取代）

真机回归修复。

### 日志框文字竖排/多列错乱（真机实测发现）

**现象**：真机日志页所有日志被切成竖条、字符重叠、多行并排，完全无法阅读。

**根因**：`appendLogs()` 把每条日志包成 `<span>` 挂到 `<pre>` 上，但 span 是
**inline**。在 `<pre>` 里多个 inline span 共用一个文本流，当
`overflow-wrap:anywhere` 把超长无空格路径
（`/data/user/0/com.aaaa5458.icloudgallery/files/.config/igsync/cookies/...`）
逐段断开时，相邻行的碎片**交错挤进同一行**，就成了竖列。

**修复**：每条日志改 `display:block`，一行只能在**自己内部**换行、绝不会与
相邻条目并列；`word-break:normal` 让断行发生在合理位置，`line-break:anywhere`
仍允许超长路径必要处断开。

**验证**：用无头 Chromium 对**真实样式表 + 真机同构日志内容**截图，
日志框 / 上次结果 / 环境自检三个容器全部恢复正常纵向文本，
长路径在自己行内换行，级别配色清晰。

### 附：0.3.0 的横幅与登录态经真机确认正常

横幅已是中性「照片库访问受限（421）：可能原因…」（不含高级数据保护），
登录态保持，「上次出错」显示完整中性文案。

### 校验

- **114 个离线测试通过**，`ruff` 全过；
- 无头截图实证：状态卡片 / 上次结果 / 日志 / 环境自检布局全部正常。

## 0.3.0 — 2026-12-20（夜间自主长任务）

本次为夜间自主推进，含 #3（自动同步子开关 + WorkManager）故升 **0.3.0**。
共 12 个 commit，测试从 87 → **114**。

### P0-1 421 根因：pyicloud 从不打开 web 会话（最重要）

读完 pyicloud 登录链路后定位到真正缺口：

- `authenticate()` 只走 idmsa SRP+2FA 与 `setup/ws/1/accountLogin`；
  `_update_state()` 只拷贝 dsid 与 webservices，**不设 cookie**；
- `_home_endpoint`（www.icloud.com）**只用作 header 的 Origin/Referer，
  从不发请求**；
- `X-APPLE-WEBAUTH-TOKEN/-USER/ID-SESSION-TOKEN` 在 pyicloud 里**只读不写**，
  只能由 Apple 的 Set-Cookie 下发 —— 而 web 会话从没打开，票永远拿不到。

叠加 `session._raise_error` 会在 `requires_2sa` 为真时把缺票 421 翻译成
`PyiCloud2SARequiredException`，被我们当 auth error 清登录态 ——
**缺 web 票被误读成死会话**，这才是反复掉登录的真正链路。

**修复**：`establish_web_session()` 主动 GET web 首页（.com/.cn 按区域推断），
让 Apple 下发票并自动落盘；`ensure_web_session()` 先重放 accountLogin/trust
再回退到 web 访问。

### P0-2 分片端点探测

`probe_shard_endpoint()` 按 p0/p1/p24.. 有限候选试，找到可用分片就切换，
失败回滚原端点。诊断只含主机名与状态码。

### P0-3 2FA/2SA 门控

从 cookie 新建的服务若 2SA 未完成，挡住照片接口；登录流程交出的对象不受
残留标志影响。

### P0-4 文件权限与原子写入

新增 `src/igsync/security.py`：

- 状态库与 `-wal/-shm/-journal` 一律 0600；cookie/状态目录 0700/0600；
- `atomic_write_text`（临时文件 + fsync + rename），崩溃不落半截；
- 覆盖安装/重启后读状态时顺手收紧。

### P0-5/6 421 分类与诊断

- 421/缺票 → `BackendError`（保留登录态）；只有真 401/invalid token 清号；
- `/api/status` 新增 `web_home`、`web_session_codes`、`shard_tried`、
  `shard_redirected`、`trusted_session`，连同 cookie 键名/域/区域。

### P0-7 测试覆盖

421 保留登录态、401 清号、分片切换与回滚、web 会话补全、cookie 权限、
原子写入、脱敏规则。

### P0-8 WebView 登录兜底

**仅输出方案，未硬塞**（见 NIGHTLY_REPORT）：需自建 WebView 拦截 Set-Cookie，
风险在于 cookie 需写入 pyicloud 的 LWPCookieJar 且无法验证域归属，
建议作为可选实验入口而非默认路径。

### P1 #3 自动同步子开关 + WorkManager

- **子开关**：仅 Wi-Fi（手动也遵守，不烧流量）/ 仅充电（手动可无视）/
  定时 6·12·24h（归一化校验）；
- **混合架构**：WorkManager `PeriodicWorkRequest` 管周期与约束
  （UNMETERED + BATTERY_NOT_LOW），大文件传输仍由 `SyncService` 前台服务承载；
- **调度同步**：保存配置即注册/重排/取消，注销登录一并注销 worker；
- **引导**：Android 13+ 通知权限（原有）+ 电池优化白名单（新增）。

### P2 安全与 CI

- `security.redact()`：邮箱按 `z***@gmail.com`、token/cookie/密码键值对、
  长十六进制一律遮蔽；应用到原始鉴权错误、任务失败、登录失败日志；
- `scripts/check_version.py`：五处版本对齐检查，退出码非 0 表示不一致；
- `.github/workflows/ci.yml`：ruff / pytest / JS 语法 / 元素 ID 一致性 / 版本一致性。

### UI（设计研究驱动）

- **深色改 tonal elevation**：阴影在深色里不可见（HIG 材料研究），改用表面色；
- **深色蓝灰 #131418**：纯黑高对比对畏光/暗光不友好（ACM 低对比研究）；
- **无障碍焦点环**：`:focus-visible` 描边 + M3 按压状态层；
- 圆角对齐 M3 Medium（12px 控件 / 16px 卡片），统计数字等宽微调；
- 登录三处体验：受限横幅中性、重发 60s 倒计时冷却、登录 15/75s 进度提示。

### 校验

- **114 个离线测试通过**（87 → 114），`ruff` 全过；
- 版本一致性脚本通过；JS 语法与元素 ID 校验通过；
- APK 内 dex 探针：WorkManager/SyncWorker/SyncScheduler/通知权限/电池引导全过。

## 0.2.22 — 2026-12-20

按真机三张截图修登录流程的三处体验问题。

### 一、受限横幅不再误说「高级数据保护」

后端文案在 0.2.20 已改中性，但**HTML 横幅仍硬编码**
「照片库访问受限：可能开启了高级数据保护…」——用户没开 ADP 却被告知开了。

现改为：**「照片库访问受限（421）：可能原因 — Web 会话未完整建立、
账号分区不匹配、或 iCloud 网页访问开关未开启。
请点「重试」，并查看日志中的 cookie 诊断。」**

### 二、重发验证码：60 秒冷却 + 明确反馈

**问题**：点「重新发送」没有任何提示，不晓得有没有发、发没发；
而且可以连点，容易把 Apple 的发送限流触发。

- **后端 `resend_2fa` 加 60 秒冷却**：期内再点直接返回
  「请 N 秒后再重发验证码。」，并回传 `cooldown` 字段；
- **原生界面 + 网页版同步**：点击后按钮禁用并显示「发送中…」，
  成功后进入 **60s 倒计时**（`60s → 1s → 重新发送`），
  明确提示「验证码已重新发送，60 秒后可再次重发。」；
  失败则恢复按钮并显示真实错误；
- **取消登录会清掉冷却**，下一轮登录不受上一轮影响。

### 三、登录等待不再像卡死

**问题**：按钮只显示「登录中… 36s」，看不出是在跑还是挂了。

- 超过 **15 秒**：提示「正在验证账号（Apple 服务器较慢时可能要 30 秒以上）…
  若此账号需要验证码，登录完成后会自动跳到输入验证码。」
- 超过 **75 秒**：提示网络较慢、可取消后重试。

> 说明：登录阶段的等待是 Apple SRP 的网络往返，**无法跳过**（必须先验密码
> 才知道是否需要验证码）；一旦返回需要验证码，界面会**立即**跳到验证码输入。

### 校验

- **87 个离线测试全部通过**（+2），`ruff` 无告警；
- 新增测试：60 秒冷却窗口（期内拒绝并报剩余秒数、期满可再发）、
  取消登录清冷却；
- JS 语法通过、元素 ID 零缺失；冒烟确认横幅无 ADP 硬编码、
  冷却 JS 已入页、`cooldown` 字段回传。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.22。

## 0.2.21 — 2026-12-20

### 一、反复掉登录的根因（P0）

**真机现象**：登录成功 → 点预览 → 变未登录 /「会话已过期」。

**根因**：`connect()` 里对 `requires_2sa` 的检查**没有 `provided` 保护**。
登录流程交给引擎的对象刚完成 2FA，但 pyicloud 的 `requires_2sa`
在验证通过后**不复位**（`_is_mfa_required()` 含 `not is_trusted_session`，
未信任会话一直为真）→ 点预览抛 `AuthRequiredError` → 过期处理器
删 Cookie + 清 apple_id。**整个过程与 421 无关**。

**修复**：只对「从 cookie 新建」的会话要求完成二次验证；
登录流程交出来的对象不再判。

### 二、421 根因：web 会话补全

1. **`ensure_web_session()`**：缺 `X-APPLE-WEBAUTH-TOKEN` 时，
   重放 `accountLogin` / `trust` 交换各一次，绝不抛异常、绝不清登录态；
2. **`connect()`** 缺 token 时先补会话；**切换 .com/.cn 端点后再补一次**
   （只换端点不重发请求，cookie 不会出现）；
3. **`webui._finish()`** 登录成功后若缺 token，立即补全并重新落盘 ——
   第一张门票在第一次调接口之前就备好；
4. **原始错误落日志**：`_friendly_auth_error` 与 `_after_login_failure`
   先打印原始 421/401 文本再映射，真机可分辨两种错误；
5. **登录后 sync_cursor 失败的中性文案**：不再默认归因高级数据保护，
   列三种可能原因并指向 cookie 诊断。

### 三、复用失败分类（auth.create_service）

- 「Missing X-APPLE-WEBAUTH-TOKEN / No password set」= **会话没建好**
  → `BackendError`（保留登录态，进「照片库访问受限」）；
- 真 401 / token 失效 → `AuthRequiredError`（才允许清号）；
- 覆盖安装/重启后恢复 cookie 缺关键票时，同样保留登录态。

### 四、UI

- **未登录时「上次结果」不再留白**：显示「尚无同步记录 · 请先登录」。

### 校验

- **85 个离线测试全部通过**（+6），`ruff` 无告警；
- 新增测试：残留 `requires_2sa` 的 provided 对象不被清、缺 token 的
  provided 对象进库受限而非重新登录、`ensure_web_session` 成功与放弃、
  复用失败两分类。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.21。
（0.2.20 已发布中性 421 文案与端点切换，本版叠加其上的根因修复。）

## 0.2.20 — 2026-12-20

### 一、421 不再一律归因「高级数据保护」

**问题**：421 / Missing X-APPLE-WEBAUTH-TOKEN 被硬编码成
「可能开启了高级数据保护」——用户**根本没开 ADP**，提示纯属误导。

**修复**：

- **中性文案**：「照片库访问受限（421），可能原因：Web 会话未建立完整、
  账号分区不匹配、或 iCloud 网页访问开关未开启。
  请点重试，并查看日志中的 cookie 诊断。」
- **只有命中 ADP 特征**（`private db`、`advanced data protection`、
  `pcs access` 等）**才**提示高级数据保护；
- 新增测试锁定这个分流：普通 421 文案里**不能出现**「高级数据保护」，
  带 ADP 特征的才出现。

### 二、421 根因诊断与分区端点

1. **登录/2FA 后打印 cookie 键名与域**（0.2.19 已有，保留）——
   确认三个关键 cookie 是否真的存在；
2. **分区端点**：查证 `_setup_endpoints()` 只在初始化时按区域选一次
   `setup.icloud.com` 或 `setup.icloud.com.cn`，**pyicloud 完全没有分片处理**；
   `connect()` 发现缺 webauth cookie 时会**把 setup 端点在 .com / .cn
   之间切换一次**，切换后 cookie 若出现就沿用——
   账号分区不匹配（auto 选错主机）是 421 的常见根因，现在能自愈；
3. **2SA/2FA 状态**：`connect()` 在碰照片接口前检查 `requires_2sa`，
   不会带着未完成的二次验证去请求；
4. **诊断字段**：`/api/status` 新增 `setup_endpoint`（当前使用的端点）、
   `endpoint_switched`（是否触发分区切换）、`requires_2sa`，
   连同 `cookies`（逐键布尔 + 域 + 数量）与 `adp_suspected`，
   一次状态调用即可判断分区问题；
5. **保留登录态**：421 / 缺 token 一律 `BackendError`，
   只有真 401 / `Invalid authentication token` 才要求重新登录。

### 校验

- **79 个离线测试全部通过**，`ruff` 无告警；
- 测试锁定：普通 421 → 中性 `BackendError`（无「高级数据保护」字样）、
  ADP 特征 → ADP 文案、真 401 → `AuthRequiredError(RELOGIN_REQUIRED)`、
  无关异常原样返回；
- 冒烟确认 `cookies` / `setup_endpoint` / `endpoint_switched` /
  `requires_2sa` / `adp_suspected` 均在状态里。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.20。

## 0.2.19 — 2026-12-20

### P0：缺 webauth token 不再把用户退登录

**你诊断对了**，正是 v0.2.16 的前置检查：

```python
# 旧代码
if not self._webauth_cookie(api):
    raise AuthRequiredError(RELOGIN_REQUIRED)   # ← 缺 cookie 被当成会话失效
```

过期处理器**只看错误类型**，于是直接删 Cookie + 退登录 ——
**登录成功 → 点预览 → 立刻变未登录**，永远走不到 421 的「库受限」分支。

**修复**：

| 情况 | 现在的处理 |
|---|---|
| **缺 `X-APPLE-WEBAUTH-TOKEN` / 421** | `BackendError(照片库访问受限…)` —— **保留登录态**，禁用同步/预览 + iPhone 设置指引 + 重试 |
| **真正 401 / `Invalid authentication token` / `session_token` 过期** | `AuthRequiredError(RELOGIN_REQUIRED)` —— 清登录态 + 黄条 + 自动弹登录层 |
| **其他无关错误** | 原样返回，不吞 |

新增边界测试锁定三个方向。

### 二：X-APPLE-WEBAUTH-TOKEN 根因可见化

1. **登录/2FA 成功后立刻打印 cookie 键名与域**（**绝不打印值**），
   缺 `X-APPLE-WEBAUTH-TOKEN` / `X-APPLE-WEBAUTH-USER` /
   `X-APPLE-ID-SESSION-TOKEN` 任一时告警 ——
   「登录没建立完整 web 会话」从**第一次调接口才炸**变成**登录当刻可见**；
2. **Cookie 保存/恢复已核实**：pyicloud 的 `PyiCloudCookieJar` 用标准
   `LWPCookieJar`，**不按域过滤**（只清理 FMIP cookie），
   `.icloud.com` 域的关键 cookie 会随 `.cookiejar` 文件一起持久化，
   覆盖安装后可恢复；
3. **`/api/status` 新增 `cookies` 段**：逐键布尔、cookie 数量、域列表、
   账号区域，外加 `adp_suspected`（疑似高级数据保护限制），
   用于确认重启/覆盖安装后的恢复情况。

### 三：状态一致性

- **未登录时清掉残留的「会话已失效」结果**，不再与「请先登录」自相矛盾；
- 421/缺 token **不会**再自动退出登录；
- 确认为高级数据保护时**保留登录态**并显示
  「照片库访问受限，请在 iPhone 设置打开在网页上访问 iCloud 数据」+ 重试；
- 0.2.18 的横幅单行、日志块级断词、自检滚动区均保留。

### 校验

- **79 个离线测试全部通过**，`ruff` 无告警；
- 新增边界测试：421 → `BackendError`（非 `AuthRequiredError`）、
  401/token 过期 → `AuthRequiredError(RELOGIN_REQUIRED)`、无关异常原样返回；
- JS 语法通过，元素 ID 零缺失。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.19。

## 0.2.18 — 2026-12-19

### P0 一：421 不再被当成「登录失效」

**根因**：0.2.15 把 421 翻成了 `AuthRequiredError`，
而过期处理器只看错误类型就**清 Cookie + 退登录**——
于是「照片库访问受限」被误判成「会话死了」，用户刚登的号被自己删掉。

**修复**：

| 类型 | 处理 |
|---|---|
| **421 / Missing X-APPLE-WEBAUTH-TOKEN** | 改为 `BackendError`，文案 **「照片库访问受限：可能开启了高级数据保护。请在 iPhone『设置 → Apple 账号 → iCloud → 高级数据保护』打开『在网页上访问 iCloud 数据』，然后点『预览』重试。」** —— **保留登录态**，不触发清号 |
| **真正会话失效（401 / 会话无效）** | 仍是 `AuthRequiredError` → 清登录态 + 黄条 + 自动弹登录层 |

- **登录后强制持久化会话**：pyicloud 没有 `session.save()`（0.2.17 就发现
  调不到），改调 `_save_session_data()`，确保 `X-APPLE-WEBAUTH-TOKEN/USER`、
  `X-APPLE-ID-SESSION-TOKEN` 真正落盘；
- **受限时禁用同步/预览/自动同步**，门控提示显示「照片库访问受限，已暂停同步与预览」，
  顶部副标题改为「已登录，但照片库访问受限，同步与预览已暂停」，
  横幅给出 **「重试」** 按钮；
- **清除误导绿提示**：一旦出现 `last_error`，立刻清掉「预览已开始，稍后看
  「上次结果」。」这类绿色成功提示。

### P0 二：libffi 自检

0.2.17 新增的诊断（绝对路径 + `RTLD_GLOBAL`、`/proc/self/maps`、
`NEEDED/SONAME/RPATH/RUNPATH`、多副本枚举）**已在包内**
（`igsync_app.pyc` 已确认含 `_elf_dynamic`、`/proc/self/maps`、`RTLD_GLOBAL`）。
状态接口的 `selfcheck` 段也已带出这些字段，「环境自检」与「复制诊断信息」
均可看到。**自检长文本本轮加了独立滚动区**，不再挤压页面。

### P0 三：排版与状态

1. **日志框竖排/多列重叠** —— 根因是 `word-break: break-all` 把长行按字符断开。
   改为块级纵向布局 + `white-space:pre-wrap; word-break:break-word;
   overflow-wrap:anywhere`，`width:100%; box-sizing:border-box`，
   固定 `max-height` + `overflow-y:auto`，等宽字体；
2. **错误框** —— 保持 0.2.17 的「简洁中文摘要 + 查看详情折叠原始异常」；
3. **状态一致性** —— 副标题按真实状态（受限时不再说「可以预览」）、
   徽章与当前错误一致（有 `last_error` 即「出错」）、残留绿提示清除；
4. **黄色横幅不再跨 Tab 重复** —— 两个横幅都移进概览卡片内，压成单行
   （省略号截断 + 紧凑字号），其余 Tab 不再占块；
5. **自检/诊断长文本** —— 独立滚动区。

### 校验

- **78 个离线测试全部通过**，`ruff` 无告警；
- 新增/更新断言：421 必须是 `BackendError` **且不是** `AuthRequiredError`、
  二次验证仍是 `AuthRequiredError`、无关异常原样返回；
- 页面冒烟：横幅只在概览、顶部无横幅、4 Tab、登录浮层、日志块级断词、
  自检滚动区、`status.library_restricted` 均在。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.18。

## 0.2.17 — 2026-12-19

### P0 一：登录 `-900007`（Failed to initiate srp authentication）

- **先做了对比核查**：本轮没有改动任何 endpoint、headers、SRP 参数或区域参数
  （改动只有请求超时、会话复用、错误文案），**-900007 来自 Apple 侧**。
- **区域**：保持「自动 / 中国大陆 / 其他地区」三选一；区域相关失败给出明确提示
  —— 国区账号请显式选「中国大陆」，其他地区保持「自动」。
- **-900007 映射为友好中文**：说明可能是**区域不匹配、短时间内重试过于频繁、
  或 Apple 临时限制**，并给出下一步。
- **失败即清理 pending**：`_after_login_failure()` 调用 `reset_pending()`，
  不留下半截状态；命中 -900007 再进入 **60 秒冷却**，
  期间点击登录直接提示「登录过于频繁，请 N 秒后再试」，避免连续请求越试越死。
- **WebView 登录兜底**：**本版未实现**，评估结论见下。

> WebView 兜底评估：需要在应用内开 Apple 登录页、拦截回调、提取会话 Cookie
> 交给 Python，涉及 iOS 风格的 JS challenge 与跨进程 Cookie 注入，工作量与风险
> 都显著高于当前路径。鉴于 libffi 已修、-900007 属可重试的临时拒绝，
> **建议作为独立版本单独排期**，不塞进本轮。

### P0 二：libffi 自检自相矛盾

自检显示「`System.loadLibrary` 成功 + libffi.so 存在 87560 字节 + ctypes 正常，
但 `ffi_type_sint8` 不可见」。按要求重写：

- **绝对路径 + `RTLD_GLOBAL`**：`ctypes.CDLL(nativeLibraryDir/libffi.so, mode=RTLD_GLOBAL)`，
  不再只传裸的 `"libffi.so"`；
- **`/proc/self/maps`**：输出实际映射的 libffi 路径（去重）；
- **ELF 依赖**：新增纯 Python 的 `_elf_dynamic()`，解析
  `NEEDED / SONAME / RPATH / RUNPATH`，覆盖 `libffi.so` 与
  `_ctypes*.so`、`_cffi_backend*.so`；
- **多副本排查**：遍历 nativeLibraryDir 与 Chaquopy 数据目录，
  列出所有 `libffi.so*` 副本，确认加载的是哪一份；
- 诊断字段全部保留在 `/api/status.selfcheck`，一次即可看清是否命名空间隔离。

### P0 三：UI 细节

1. **剩余空间不再省略号截断**：同单位时合并为 `14.2 / 222.5 GiB`，
   数值单元格改用更紧凑字号；
2. **登录错误框**：红框里只留简洁中文摘要，原始异常/JSON 收进
   **「查看详情」折叠区**，不再直接铺满；
3. **登录输入框去掉浅蓝填充**：覆盖 `-webkit-autofill`，统一白底 + 细边框；
4. **日志空状态**：由黑色条里的 `…` 改为 **「暂无日志」** 居中空态（清空后同样）；
5. **保持 4 Tab 与底部登录浮层不变**。

### 校验

- **78 个离线测试全部通过**，`ruff` 无告警；
- 页面冒烟：空间格式、错误详情折叠、自动填充覆盖、日志空态、
  4 Tab、登录浮层均在；
- 自检在无 Java 桥的环境下降级正常（不崩溃，各字段有值）。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.17。

## 0.2.16 — 2026-12-19

### 修复：预览报 `No password set` —— 先按排查清单实检

| 排查项 | 实检结果 |
|---|---|
| `cookie_directory` 是否被改成临时/不可写路径 | 否。解析到 `…/.config/igsync/cookies`（安卓在 app 私有目录），存在且可写 |
| 启动是否误清空会话 | 否。`unlink()` 只在用户点「退出登录」；`reset_pending()` 只清内存里的 `self.api/stage`，不动文件 |
| 预览前是否缺少会话有效性验证 | **确实缺** —— `api.photos` 是**懒属性、不发请求**，"能取到对象"不代表会话可用，失败要等接口半路才暴露 |

### 修复

- `connect()` 现在在把服务交出去之前：检查 webauth cookie、拒绝仍在等待
  2SA 的会话，然后**真调一次 `sync_cursor()`**；
- 任何鉴权形状的失败统一收敛为 `RELOGIN_REQUIRED`
  （**「会话已失效，请重新登录。」**），让前端点亮**已有的黄色提示条**；
  与鉴权无关的错误仍原样抛出；
- 页面上出现新的 `session_notice` 时，**自动展开登录浮层并聚焦 Apple ID**，
  不再等用户自己去找右上角入口。

两个新测试覆盖：cookie 缺失时**在发起任何请求之前**就短路、
以及 421 鉴权失败映射为 `RELOGIN_REQUIRED`。**UI 与进度条逻辑未改动。**

### 校验

- **78 个离线测试全部通过**，`ruff` 无告警；
- 0.2.14 的登录分步、`requires_2fa` 误判修复与 0.2.15 的 cookie 自愈均保留。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.16。

## 0.2.15 — 2026-12-19

### 修复：`Missing X-APPLE-WEBAUTH-TOKEN cookie`（421）

真机现象：预览报
`Authentication required for Account. (421): {"error":"Missing X-APPLE-WEBAUTH-TOKEN cookie"}`。

**根因**：pyicloud 的 `_validate_token()` 硬性要求 `X-APPLE-WEBAUTH-TOKEN`，
但**登录流程从不校验 token**，于是没有任何环节检查它是否被捕获——
缺失要到真正调接口时才暴露。0.2.14 修掉 `requires_2fa` 误判后，
这个更底层的问题就露出来了。

**修复**：

- `PyiCloudBackend` 在碰接口前**检查该 cookie**；缺失时依次尝试
  `_authenticate_with_token()` 与 `trust_session()` 各一次重建，
  每步结果写进日志（`cookie 已恢复` / 失败原因）；
- `_finish` 在登录完成的那一刻**记录 cookie 是否存在**，
  日志直接显示「存在」或「缺失（后续接口可能报 421）」，
  不再只有事后失败；
- Apple 的英文鉴权错误翻译为
  **「会话凭证缺失或已失效（Apple 返回 421），请退出后重新登录。」**，
  与鉴权无关的错误原样返回，不吞成登录问题。

### 校验

- **76 个离线测试全部通过**，`ruff` 无告警；
- 新增 2 个用例：cookie 存在性判定（有 / 无 / 无 session 三种）、
  421 错误翻译与「非鉴权错误不被吞」的边界；
- 0.2.14 的登录分步与 `requires_2fa` 误判修复保持不变。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.15。

## 0.2.14 — 2026-12-19

### 修复：日志终于说出真相 —— `iCloud 会话需要二次验证`

0.2.13 打开的 pyicloud 诊断直接给出了答案：

```
[22:41:51] ✗ Session trust failed.
[22:41:58] job plan ended with error: iCloud 会话需要二次验证，请运行 `igsync login` 完成登录。
```

**根因**：pyicloud 的 `requires_2fa` 由 `_auth_data` 推导，
而 **`_auth_data` 在验证通过后从不清空**，所以这个标志永远为真。
`PyiCloudBackend.connect()` 拿登录流程交上来的对象又判了一次，
把**刚刚通过 2FA 的可用会话**判成「未完成二次验证」并抛错；
过期处理器再从消息里读到「登录」两个字，**把 Cookie 删掉**。

**修复**：该检查**只对从 Cookie 新建的服务生效** —— 那条路上撞到 2FA 墙
确实意味着会话不可用；而登录交出来的对象已经过了验证，不该再被判一次。

两个测试覆盖两条路径：提供已认证对象时**即使 `requires_2fa=True` 也能用**，
从 Cookie 建的服务**仍然拒绝未完成的挑战**。

### 调整：登录与验证码分两步

按反馈，验证码不再和账号表单堆在同一页：

- 进入验证码步骤时**收起账号表单**（Apple ID / 密码 / 区域 / 登录按钮 / 安全提示），
  输入框**顶到浮层最上方**，标题变为「输入验证码」；
- 点「取消」回到账号步骤，标题恢复「登录 Apple 账号」；
- 2SA 同样处理。

### 校验

- **74 个离线测试全部通过**，`ruff` 无告警；
- 新增 2 个用例（复用对象不被误判 / Cookie 路径仍拒绝未完成挑战）；
- JS 语法通过，元素 ID 零缺失，`login-creds` 确认包住整段账号表单，
  `setLoginStep` 5 个调用点。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.14。

## 0.2.13 — 2026-12-19

### 修复：登录成功，一点预览就说「会话已过期」

**根因**：`_finish()` 最后调用 `reset_pending()`，它把 `self.api = None` ——
**登录流程刚刚建好的那个已认证 `PyiCloudService` 被直接丢弃了**。
引擎于是只能拿 Cookie 重新协商，而这条路要求三件事同时成立：
`session_token` 存在、`_validate_token()` 成功、浏览器处于信任状态。
任一不满足就掉到密码登录，而我们**按设计不保存密码** → 报 `No password set`；
过期处理器再把它当成真过期，**把用户刚创建的 Cookie 删掉**——
于是「刚登录成功，一点预览就掉登录」。

**修复**：

- `LoginWebApp` 把该对象保留为 `authenticated_api`，
  `PyiCloudBackend` 接受它并**直接复用**，不再重新协商；
  应用重启后仍回退到 Cookie 路径；
- `_finish` 里已经把 `_password_raw` 置空，**密码依旧不落盘**，隐私语义不变；
- **pyicloud 的 logger 挂到控制台日志并在任务期间设为 DEBUG** ——
  会话复用失败的全部原因都在它的 debug 输出里，此前一条都看不到。

### 校验

- **72 个离线测试全部通过**，`ruff` 无告警；
- 新增用例：提供了已认证对象时 **`create_service` 绝不会被调用**
  （直接让它抛错来证明）；
- 71 → 72，其余为 0.2.11 / 0.2.12 的既有覆盖。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.13。

## 0.2.12 — 2026-12-19

### 修复：首次登录 SRP 400

真机现象：第一次点登录报
`Failed to initiate srp authentication.`（`PyiCloudAPIResponseException (400)`、
`code -900007`），**第二次就成了**。

**修复**：`create_service()` 在 SRP 发起失败后**等待 2 秒重试一次**。
判定用 `_is_transient_srp_error()`，只认消息里含 `srp` 或 `-900007` 的情况——
**密码错误和 2FA 挑战立即抛出，绝不重试**，避免重试加速账号锁定。

### 关于「刚登录就过期」

同一批反馈里的日志是：
`session expired, clearing it: 无法读取本地图片索引…` ——
**一条与会话毫无关系的错误触发了清号**，把刚建立的 Cookie 和绑定账号删掉了。

- 该文案**不在任何已发布构建里**（源码、APK 内全部 pyc、依赖包全搜过），
  它只作为用例出现在 `tests/test_appui.py`，是从真机截图抄下来的；
  日志里那条来自更新前的旧进程。
- **0.2.11 的关键字门控正是修这个**：只有错误确实指向会话/凭证才清号，
  其余只提示、不清号。
- 0.2.11 还包含：验证码不再被轮询清空、`验证并登录` 计时反馈、
  会话复用失败先重试一次。

### 校验

- **71 个离线测试全部通过**，`ruff` 无告警；
- 新增 3 个用例：瞬时判定（SRP/400 重试，密码错误与 2FA 不重试）、
  第二次尝试成功、**最多只重试一次**。

### 版本说明

**0.3.0 仍保留给「自动同步子开关 + WorkManager」**，本版为 0.2.12。

## 0.2.11 — 2026-12-19

### 修复：验证码输入框会自己清空

真机反馈：「输太慢了，验证码就没了、重置了」。

**根因**：`showTwoFactor()` 每次被调用都会清空输入框并抢焦点，
而**状态轮询每 3 秒就会调它一次**（只要还在等待验证码）——
用户正在输入的数字每 3 秒被抹一次。

**修复**：只在**真正进入等待态**时清空并聚焦；挑战消失后复位标记。
轮询走非 fresh 路径，只更新提示文案，不碰输入框。

### 修复：「验证并登录」点了没反应

请求期间没有任何反馈。现在与登录按钮一致：**显示已耗时秒数**
（`验证中… 12s`）并禁用自身，结束时恢复文案并解禁。

### 修复：刚登录成功就被判定「会话已过期」

两个原因叠加：

1. **会话文件可能还没写稳**——`create_service()` 现在在 `authenticate()`
   失败后**等待 1.5 秒重试一次**，再判定过期；
2. **任何 `AuthRequiredError` 都会清号**——`_expire_session` 现在受
   `_looks_like_session_error()` 门控，只有错误信息确实指向会话/凭证
   （会话、password、token、401、认证、cookie 等）才删除 Cookie 与绑定账号；
   JSON 解析失败、超时之类的瞬时错误**只提示、不清号**，
   否则刚登录就被退回重新登录。

### 校验

- **68 个离线测试全部通过**，`ruff` 无告警；
- 新增门控测试：4 条真正的会话错误要清号、4 条无关错误不清号；
- JS 语法通过，元素 ID 零缺失，`showTwoFactor` 三个调用点分别为
  fresh / 轮询非 fresh / 定义。

### 版本说明

0.2.10 用于设置页与过期提示；本版为 **0.2.11**。
**0.3.0 仍保留给「自动同步子开关 + WorkManager」**。

## 0.2.10 — 2026-12-19

### 新增：设置页

新增第四个标签页 **「设置」**，收纳常规应用该有的内容：

- **账号**：当前绑定账号、**＋ 添加账号**、**退出登录**
- **外观**：跟随系统 / 浅色 / 深色，存 `localStorage`；
  由 `<head>` 内的极小脚本先行应用，**切换与启动都不闪白**
- **关于**：版本（来自 `/api/status`）、开源地址、MIT 许可、隐私说明
  （密码只到本机 127.0.0.1，无遥测无上报）

### 修正：会话过期只躺在日志里

真机现象：任务全红，但账号胶囊仍是绿点「已登录」，只有翻日志才知道会话过期。

**修复**：`SyncController` 增加 `on_auth_error` 回调；任务以
`AuthRequiredError` 结束时，App 立即：

1. 删除会话 Cookie（`logout`）
2. 从配置里清掉 `apple_id`（保存）
3. 重置 `last_success`，写入 `session_notice`

于是 `session_exists` 变假 → **胶囊自动退回「未登录」、按钮自动置灰**，
同时概览顶部出现**警示横幅 +「重新登录」按钮**，点击直接打开登录浮层。
用户不再需要去日志里翻原因。

### 校验

- **67 个离线测试全部通过**，`ruff` 无告警；
- 页面冒烟 9/9：设置页、四个 tab、外观选项、会话横幅、
  head 先应用主题、`status` 带 `version` 与 `session_notice`；
- JS 语法通过（2 个脚本块），元素 ID 零缺失，tab 与 view 一一对应。

### 版本说明

0.2.9 用于预览会话复用修复；本版为 **0.2.10**。
**0.3.0 仍保留给「自动同步子开关 + WorkManager」**（原计划 #3）。

## 0.2.9 — 2026-12-19

### 修复：预览报 `No password set`

真机现象：点「预览」后状态变红，「上次出错」显示 `No password set`。

**根因**：`PyiCloudService` 在**构造函数里**就去读密码（keyring），
这一步发生在「尝试复用已保存会话」**之前**。而我们按设计不保存密码，
于是引擎路径（`password=None`）直接抛错——**即使有效的会话 Cookie 就在旁边**。

**修复**：`create_service` 在没有密码时用 `authenticate=False` 构造服务，
再自己调用 `authenticate()`，让它**优先复用 cookie 目录里的会话**；
会话过期时给出可读的「会话已过期或不可用，请重新登录」，
而不是莫名其妙的 `No password set`。登录路径（带密码）保持不变。

### 修正：按钮文案与头像

- **点预览却显示「同步中…」**——主按钮此前只看 `busy`，不区分任务类型。
  现在只有 `sync` / `auto` 才叫「同步中…」，`plan` 期间显示「预览中…」，
  只读扫描不再看起来像在传输。
- **头像黢黑**——`.avatar` 用 `background:var(--text)`，浅色模式下
  `--text:#141416` 就是纯黑。改用中性底色 + 细描边。

### 校验

- **67 个离线测试全部通过**，`ruff` 无告警；
- 新增 2 个用例覆盖 `create_service` 两条分支：
  无密码 → `authenticate=False` + 手动 `authenticate()` + 套用超时；
  带密码 → 一次性建服务、不额外 authenticate；
- JS 语法通过，元素 ID 与脚本引用零缺失。

### 版本说明

0.2.8 用于真机反馈的五项修正，本版为 **0.2.9**。

## 0.2.8 — 2026-12-19

### 修正（真机反馈）

- **快捷芯片与已配置目录对齐**：芯片选中态此前从不随配置渲染，导致
  「相机」「截屏」看着没选中其实已在列表里，点一下反而取消了。
  现在每次渲染都按 `upload_dirs` 推导 `.on` 状态。
- **上传目录不再重复显示**：原来文本框和下方逐行列表展示同一批路径，
  看起来像重复选项。移除逐行列表，只保留快捷芯片 + 文本框，
  校验结果在提示行给出。
- **登录提示更醒目**：浮层内的提示改为**带左边色条的横幅**，
  字号加大、独立底色，进行中 / 成功 / 出错三态可辨。
- **账号菜单**：「切换账号」改为 **「＋ 添加账号」**（与退出登录在语义上区分开），
  菜单头部显示完整账号地址。
- **状态卡**：原「云端照片/视频」单个数字改为
  **「所有项目」大字总数 + 下方小字「照片 N · 视频 N」分列**，
  由 `remote_assets.media_type` 的两条新计数查询支撑。
- **登录后自动建立索引**：登录成功即触发一次只读的 `plan` 任务拉取云端清单，
  计数不再是 0；期间状态显示「正在建立云端索引」。

### 说明

- **iCloud 头像**：pyicloud 未提供头像字段（`dsInfo` 只有 dsid / 语言 / hsaVersion），
  因此胶囊使用**由邮箱首字母生成的圆形头像**占位，而非伪造 iCloud 头像。
- **更新不会掉登录**：配置与会话 Cookie 存放在应用私有目录
  （`/data/data/<包名>/files/...`），覆盖升级不会清空；只有卸载才会。
  会话本身仍受 Apple 有效期约束，长期不活跃可能需要重新登录。

### 校验

- **65 个离线测试全部通过**，`ruff` 无告警；
- JS 语法通过，元素 ID 与脚本引用零缺失，`dirlist` 残留已清理；
- 页面冒烟 10/10 通过。

### 版本说明

0.2.7 用于会话判定与验证码时机，本版为 **0.2.8**。

## 0.2.7 — 2026-12-19

### 修复：未登录却能「退出登录」

真机现象：胶囊显示绿点「未绑定账号」、标题写「已登录」，账号菜单里
「退出登录」可点——但账号其实从没登录成功。

**根因**：`session_exists` 只看 Cookie 文件是否存在，而**密码验证阶段就会写
Cookie**。一次没走完的 2FA 因此被当成已登录会话。

**修复**：会话判定改为「Cookie 存在 **且** 已保存 `apple_id`」，
`apple_id` 只有登录真正完成时才落盘。半途状态不再亮绿点，
账号菜单也不会对未登录账号开放。

### 修复：验证码输入框出来太慢

真机现象：手机验证码都收到了，界面还停在「正在登录」。

**根因**：认证阶段 Apple 往往已经投递过验证码，但 `login()` 之后还**同步**
调用了一次 `request_2fa_code()`，响应必须再等一整轮网络才返回，
前端也就拿不到 `stage: "2fa"`。

**修复**：

- 识别到 2FA 挑战**立即返回**，补发改为后台线程执行；
  补发失败只记日志，界面上的「重新发送」仍可重试；
- 安全密钥账号优先给出「网页端无法完成」的明确引导，
  不再显示误导性的「已发送」；
- Apple 请求超时收紧为 **连接 10s / 读取 40s**；
- 等待期间标题显示「等待验证码，输入后即可完成登录。」

### 校验

- **65 个离线测试全部通过**，`ruff` 无告警；
- 新增 2 个用例：**响应先于补发达成**（断言 dispatch 线程已排队但尚未执行）、
  **仅有 Cookie 不算已登录**（补写 `apple_id` 后才算）；
- JS 语法通过，元素 ID 与脚本引用零缺失。

### 版本说明

0.2.6 用于登录超时上限，本版为 **0.2.7**。

## 0.2.6 — 2026-12-19

### 修复：登录请求无限挂起（验证码框出不来的真正原因）

真机现象：登录页一直停在「正在登录 Apple，请稍候…」，登录按钮保持禁用，
验证码输入框始终不出现。

**根因**：这不是渲染问题——按钮没恢复、消息没变化，说明 `/api/login` 的
Promise **从未 settle**。pyicloud 把所有请求的 `timeout` 默认成 `None`，
即**无限等待**；只要有一个 Apple 端点卡住，登录接口就永远不会返回，
前端也就永远拿不到 `stage: "2fa"`。

**修复：**

- 新增 `auth.apply_request_timeout()`，为 `session.request` 与
  `session.request_raw` 注入默认超时 **（连接 15s，读取 60s）**，
  由 `create_service` 对每个服务统一应用；
  - 调用方显式传入的 timeout 不被覆盖；
  - 重复应用幂等，不会层层包裹累加延迟；
  - 无 session 的对象安全跳过。
- 登录按钮在请求期间显示**已耗时秒数**（`登录中… 12s`），
  慢请求读起来是进度而不是卡死；结束时恢复文案并解禁。

### 校验

- **63 个离线测试全部通过**，`ruff` 无告警；
- 新增 `tests/test_auth_timeout.py` 4 个用例：默认超时注入、
  显式超时不被覆盖、重复应用幂等、缺 session 容错；
- 清理了写测试时产生的残缺重复文件 `tests/test_auth.py`；
- JS 语法通过，元素 ID 与脚本引用零缺失。

### 版本说明

0.2.5 用于验证码渲染修复，本版为 **0.2.6**。

## 0.2.5 — 2026-12-19

### 修复：验证码输入框不渲染

真机现象：Apple 已投递验证码，但页面没有出现验证码输入框。

**根因有两处叠加：**

1. **提示被遮罩盖住**——`#message` 位于「概览」视图，而登录浮层是
   `position:fixed` 的全屏遮罩。登录过程的错误与提示全部写进了一个
   用户看不到的节点，页面看起来「什么都没发生」。
2. **发码后丢失等待态**——`_request_two_factor` 在验证码可能已投递之后
   仍会抛 `WebError`（例如安全密钥账号），`login()` 整单失败、
   `stage` 不会被设置，前端自然没有可渲染的状态。

**修复：**

- `login()` 在验证码可能已发出后一律保留等待态，改为把原因作为引导文案返回，
  并附带 `method`（投递方式）；`status()` 同样上报 `method`。
- 新增按投递方式的默认提示表（设备推送 / 短信 / 安全密钥 / trusted_device），
  **保证任何情况下都有文案，不留白**。
- 登录浮层内新增独立消息行，`msg()` 在浮层打开时把消息写进浮层内，
  错误与提示在用户注视的位置可见。
- 新增 `showTwoFactor()` 作为唯一渲染入口：打开浮层、显示 6 位输入框、
  按投递方式套用文案、聚焦输入框；登录响应与状态轮询都走它。
- 2FA 与 2SA 仍按后端 `stage` 分别渲染，提交走 `/api/2fa` 与 `/api/2sa/verify`
  （Cookie 由 `credentials: "same-origin"` 随请求携带）。

### 校验

- **59 个离线测试全部通过**，`ruff` 无告警；
- 新增 3 个用例：投递方式随响应返回、**发码失败仍保留 stage**、
  任意投递方式下提示文案非空；
- JS 语法通过，元素 ID 与脚本引用零缺失。

### 版本说明

上一版号 0.2.4 已用于界面重构发布，本修复顺延为 **0.2.5**。

## 0.2.4 — 2026-12-19

### 重构：信息架构

- **登录改为独立底部弹层**：含标题、关闭按钮、Apple ID、密码、账号区域、
  主按钮「登录」、按需显示的 2FA / 2SA 区域与安全提示。
  不再页内展开或滚动定位；登录成功、点关闭、点遮罩、按 Esc 均可关闭，
  用户主动关闭后 2FA 轮询不会反复弹出。
- **单页拆为三视图**（底部导航，默认「概览」）：
  - **概览**：状态、进度条、上次结果、主操作（同步一次 / 预览）；
  - **同步设置**：范围单选、最近天数、保留空间、自动同步开关、
    下载目录、上传目录与快捷芯片、保存设置；
  - **日志**：日志框、清空显示、复制脱敏日志、环境自检、复制诊断信息。

### 重构：视觉去臃肿

- 状态改为 **2×2 网格 + 0.5px 细分隔线**，不再卡片套灰卡；
  上次同步与当前任务合并为一行文字，不套灰框。
- **每屏至多 1 个实心主按钮**，其余描边按钮；不再平铺 6 个按钮。
- **界面 chrome 只用黑白灰**，强调色仅用于主按钮、状态点、警告/错误与进度条；
  去掉大面积浅蓝底和蓝色文字芯片。
- 卡片圆角 16px、内部元素 8–12px，避免嵌套圆角；细边框 + 轻阴影，不用重灰底。
- 全页字号收敛为 4 级（20/16/14/12）；范围选项说明缩成一行，
  去掉多余说明与分隔线。
- 数字使用 tabular 等宽数字，剩余空间保持单行不换行。

### 保持不变

- 未登录门控、进度条、目录校验与 SAF 选择、2048 MiB 警告、
  只上传方向判定、脱敏日志、libffi 版本补丁、登录与同步引擎逻辑。

### 校验

- **56 个离线测试全部通过**，`ruff` 无告警；
- JS 语法通过，元素 ID 与脚本引用零缺失；
- 设计规范逐条核验通过（按钮层级、无嵌套灰卡、无蓝底、4 级字号、
  0.5px 分隔线、tabular 数字、三视图与三 tab 对应）。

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

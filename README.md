# 相镜 · iCloud Gallery Sync

[![tests](https://github.com/Aaaa5458/icloud-gallery-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/Aaaa5458/icloud-gallery-sync/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

把 iCloud 照片图库**双向、自动、按内容去重**地同步到 Android（或其他本机）文件夹：

- iCloud 的新照片、视频 → 下载到本机（默认 `/sdcard/Pictures/iCloud`）；
- 本机相机/截图目录里的新照片、视频 → 上传到 iCloud；
- 两个方向都只新增和更新，**不会自动删除任何一边的文件**；
- 同一份内容不会因为来回同步而重复上传或重复下载；
- 内存用量低、无数据库服务、无遥测，所有文件留在本机。

> 这是给「想用 Android 手机/一台常开的 Linux 机器镜像 iCloud 相册」的人做的
> 轻量同步守护进程，不是完整的 iCloud 客户端：备忘录、日历、iCloud Drive
> 等不在范围内。如果你需要这些，可以看看文末列出的其他开源项目。

## 当前状态

0.3.30：

- **云端浏览不再超时/黑屏（0.3.30）**：缩略图与大图改为一次全库索引复用资源 URL、
  带超时的流式下载与失败退避/熔断，避免逐张打 iCloud 触发限流；查看器增加加载中
  与超时/失败提示，概览页与云端清单保持秒回；
- **云端条目可点开查看（0.3.29）**：点任意云端条目全屏查看大图 / 视频，支持左右
  切换；缩略图优先复用本地已有文件，「已上传」但云端尚未生成缩略图的照片也能显示；
  大图按需加载、不改动原文件；
- **去重语义透明可配（0.3.28）**：新增 `dedupe_mode`（`balanced` 默认按「同名+
  同大小」兜底不透明指纹；`strict` 只在指纹/哈希一致时判重，疑似重复继续上传
  并在预览/结果/CLI 计数），`matched_by_name_size` 进入预览、同步结果与日志；
- **上传结果闭环与恢复更可靠（0.3.28）**：意图认领与模糊恢复都会校验远端明确
  指纹，内容哈希不一致绝不认领；`uploaded_pending` 超过 24 小时未认领自动回退
  重试；`links.linked_sha256` 参与远端匹配，避免已知内容重复上传；预览/结果显示
  待确认上传数量；
- **空间与边界修复（0.3.28）**：下载空间保护改为逐项预算，超大文件不再拖住整轮；
  无时间戳资产不被「最近 N 天」静默过滤；Windows 保留文件名自动加前缀；CLI
  暂缓下载时给出可操作提示；
- **控制台安全加固（0.3.28）**：首跳令牌改用地址栏 fragment 并 POST `/api/session`
  换 HttpOnly Cookie（旧 `?t=` 兼容）；HTML 响应带随机 nonce 的 CSP 与
  `X-Frame-Options: DENY`；POST 做同源 Origin/Referer 校验；Host 白名单与
  恒定时间令牌比较；
- **数据完整性加固（0.3.27）**：状态库引入逐级 `schema` 迁移（迁移前自动快照、失败回滚、
  拒绝高版本库）；上传前写入意图日志，崩溃窗口可自动找回刚创建的 iCloud 资产、不重复
  上传；记录 `dev/ino` 与内容哈希，本地文件重命名/移动（含复制后删原件）不再触发重传；
- **修复启动白屏（0.3.26）**：权限已授予时权限页→Dashboard 过渡会让 WebView
  保持不可见，启动后只剩空白；现已在过渡前无条件显示目标视图；
- **应用美化与动效（0.3.25）**：品牌色板与浅/深色主题自适应，权限引导页图标与层次优化；
  原生动效遵循系统动画时长偏好并辅以轻量触觉反馈，Dashboard 补全视图切换与云端缩略图淡入，
  尊重「减少动态效果」无障碍设置；
- **Android 原生 API 分层（0.3.25）**：Java ↔ Python（Chaquopy）调用统一收敛到 `PyBridge`，
  动效与触觉反馈收敛到 `UiEffects`，Activity / Service / Worker 只面向语义化接口；
- **对齐 Android 15/16 前台服务与后台规范（0.3.24）**：`dataSync` 前台服务
  实现 `onTimeout()` 超时优雅收尾（避免系统崩溃）、通知栏增加「停止同步」按钮、
  开机不再直接拉起 dataSync 前台服务而改用 WorkManager 周期调度；充电限制直接作为
  WorkManager 约束，网络判断增加已验证联网校验；
- **WebView 与网络安全加固（0.3.24）**：WebView 仅允许加载本机 Dashboard，外链交系统
  浏览器；JS 桥切回主线程、退出时销毁 WebView；明文 HTTP 仅限 `127.0.0.1`/`localhost`；
  补全 Android 13+ 细粒度媒体权限与电池优化白名单状态显示；返回键先退回概览页；
- **待上传来源透明、云端不再无限加载（0.3.23）**：开启「仅上传系统相册内容」时，
  待上传严格按当前系统相册清单统计并清理旧版全目录扫描残留，概览页与预览结果显示
  上传来源（清单项数 / 目录数）；系统相册清单会排除回收站、未写完与应用缓存；
  「云端」页读清单加超时、错误就地显示、缩略图 2 并发并带超时兜底，不再卡在「正在读取…」；
- **横屏不白屏、同步时页面不卡（0.3.22）**：旋转屏幕不再重建页面；
  状态轮询与云端清单改走只读数据库，同步/预览占锁时也能实时刷新；
  预览进度明确标注「只读，不传输」；
- **重启后云端缩略图仍可显示（0.3.21）**：登录态从磁盘 Cookie 自动恢复后，
  缩略图请求不再因缺少会话对象而全部落空；
- **云端显示缩略图（0.3.20）**：「云端」页每项显示真实照片缩略图（视频显示封面），
  按需加载 iCloud 小图并缓存，不下载原图；
- **随时停止同步（0.3.19）**：概览页在同步/自动同步/预览运行期间显示醒目的「停止同步」按钮，
  点击后当前文件传输完成即停止，剩余任务下次继续；自动同步也能随时停止；
- **只同步系统相册内容（0.3.19）**：同步设置新增「仅上传系统相册内容」开关，开启后上传来源
  改为 Android 系统相册（MediaStore）里的照片和视频，不再把 Pictures 等目录里的缓存图、
  表情、应用素材等杂项上传到 iCloud；
- **查看 iCloud 内容（0.3.19）**：新增「云端」标签页（概览页也有「查看 iCloud 里的内容」入口），
  可搜索文件名、按照片/视频筛选并分页浏览 iCloud 图库清单与每项的同步状态（仅云端 /
  已下载 / 本地已有 / 已上传），并按需显示缩略图（不下载原图）；
- **上传前按同名同大小去重（0.3.18）**：iCloud 返回的资源指纹（`resOriginalFingerprint`）
  往往是不透明串，无法直接与本地内容哈希比对，导致上传目录里与 iCloud 已有照片同名
  同大小的文件仍被重新上传。上传前新增「文件名（忽略大小写）+ 字节数」匹配，命中后
  直接建立链接并标记已同步，不再重复上传；若远端指纹或已链接内容明确不同则仍正常上传，
  避免同名但不同内容的照片被误跳过；
- **后台互传 + 通知栏实时进度（0.3.17）**：前台服务常驻并声明不随任务划掉退出，
  传输期间持有 CPU 唤醒锁（避免息屏后限速/挂起），划掉应用或锁屏后仍继续双向同步；
  通知栏实时显示「正在上传 7 / 234」「正在下载 12 / 50」、当前文件名、下载速度与进度条，
  空闲时显示守护 / 自动同步等待状态，点击通知回到应用；
- **动图/GIF 不再误算成视频（0.3.16）**：媒体类型优先看原始资源的真实 UTI 与扩展名，
  `com.compuserve.gif`（动图）、DNG（ProRAW）、AVIF、WebP、TIFF 等 pyicloud 白名单外
  的格式不再回落成 `movie` 被计入视频；实况照片仍算照片，真正的视频仍算视频；
- **日志打开即显示最新（0.3.16）**：切到「日志」标签会自动滚到最新一行，不再停留在
  打开页面时缓存的旧日志位置；查看历史时不会被轮询强制拉回；
- **登录失败原因完整显示（0.3.16）**：不再按第一个冒号截断错误文本（之前红框只剩
  「登录失败：」）；-900007 限流与空异常都有明确中文说明；
- **验证码提交 401 修复（0.3.15）**：登录 2FA 挑战建立后切到 `.cn` 时，固定 idmsa 认证头
  （`Origin`、`X-Apple-OAuth-Redirect-URI`、`scnt`、`X-Apple-ID-Session-Id` 等），
  不再因国区切域导致 `bridge/step` 与 `securitycode` 返回 401、验证码提交失败；
- **自定义最近天数 + 设置自动保存**：「只下载最近 N 天」的 N 可在界面自由设置
  （1–3650 天，默认 30 天，选项文字实时显示实际天数）；切换其他同步范围也会记住该天数。
  修改任意设置后自动保存，并在共享存储写入 `Download/相镜设置备份.json`，
  覆盖更新或重装后自动沿用原设置（账号、区域、范围、天数、目录、保留空间、自动同步条件全部保留）；
- **国区域路由与信任票据修复**：`validate` 421 响应体里的 `country=CN` 与
  `accountLogin` 302 `domainToUse` 都会被消费并切到 `.cn`；`X-APPLE-WEBAUTH-TOKEN`
  按 setup 域校验可用性，缺票时自动尝试 `trust_session()` / accountLogin 恢复；
  仍缺票时界面明确给出「重新登录」入口（预填账号与国区），登录前自动清掉缺票的坏会话，
  引导输入密码并完成验证码验证，避免反复 421；
- **照片统计读取修复**：All Photos 计数端点返回 0 时自动回退到「最近添加」索引
  拉取全库清单，解决「预览跑完照片/视频仍显示 0」；加固照片/视频分列判定；
  状态卡区分「未读到云端清单」与「云端为空」；干净构建（`gradle clean`）不再丢引擎；
- **安卓 App（APK）**：图形界面登录、同步范围选择、预览/同步/自动同步、日志，
  前台服务常驻、开机自动恢复、系统媒体扫描；内嵌完整同步引擎；
- 双向同步引擎、内容哈希去重、下载后字节级复核、断点重试、上传失败退避、状态库、
  本机网页控制台（`igsync web`）、CLI 已实现；
- **真实进度条**：扫描/上传/下载/校验四阶段进度回调，300ms 节流，状态卡显示
  i/N、当前文件名、实时速度、重试次数与退避秒数，预览同样显示扫描进度；
- **边界修正**：保留空间低于 2048 MiB 改为警告但仍允许保存；空间不足只在需要下载的
  方向上禁用同步，纯上传模式不受影响；
- **下载目录可配置**：输入框旁新增「选择」按钮，走系统 SAF 目录选择器并持久化授权，
  结果还原为真实路径回填；校验存在/可写，缺失时提示并可一键创建；
- **登录修复**：`libffi` 符号版本对齐（`LIBFFI_*_7.0` → `8.0`），消除
  `cannot locate symbol "ffi_type_sint8"`；新增环境自检与诊断信息导出；
- **账号入口**：右上角胶囊承担登录/账号菜单/等待验证码提示，状态卡去掉重复项；
- **界面重构**：拆为「概览 / 同步设置 / 日志」三视图底部导航，登录改为独立底部
  弹层；状态改 2×2 细分隔线网格，黑白灰 chrome，每屏至多一个实心主按钮；
- **验证码渲染修复**：登录提示改写在浮层内（原被遮罩盖住）；发码后不再丢失
  等待态；按投递方式给出引导文案，2FA / 2SA 分别渲染；
- **登录不再挂死**：pyicloud 请求默认无超时，现统一加上限（10s 连接 / 40s 读取），
  登录按钮同步显示已耗时；
- **未完成登录不再显示已登录**：会话判定改为「Cookie + 已保存 Apple ID」，
  半途的 2FA 不会再让胶囊亮绿点、也不会出现可点的「退出登录」；
- **验证码框更快出现**：认证阶段 Apple 已投递过码，补发改后台线程，
  识别到挑战立即返回渲染；安全密钥账号给出明确引导；
- **状态与目录修正**：所有项目显示总数并分列照片/视频；登录后自动建立云端索引；
  快捷芯片正确反映已配置目录；上传目录不再重复显示；登录提示改为醒目横幅；
  账号菜单改「＋ 添加账号」并显示头像占位；
- **预览不再报 No password set**：引擎改为优先复用已保存会话，过期给可读提示；
  按钮文案按任务类型区分（同步中 / 预览中），头像改用中性底色；
- **新增「设置」页**：账号管理、外观（跟随系统/浅色/深色）、关于与隐私说明；
- **会话过期主动提示**：任务遇到认证错误即清 Cookie 与绑定账号退回未登录，
  概览顶部给出警示横幅与「重新登录」按钮，不再只躺在日志里；
- **验证码不再被清空**：状态轮询不再重置正在输入的验证码；「验证并登录」
  增加耗时反馈；会话复用失败先重试一次，且只有真正的会话错误才清号；
- **首次登录 SRP 400 自动重试一次**：仅对瞬时的 SRP 发起失败重试，
  密码错误与 2FA 挑战立即抛出，不增加锁号风险；
- **预览复用登录刚建立的会话**：不再丢弃已认证对象去重协商 Cookie，
  避免「刚登录就过期」；pyicloud 会话诊断接入日志页便于定位；
- **不再误判已过 2FA 的会话**：`requires_2fa` 在 pyicloud 里不会复位，
  现在只对从 Cookie 新建的服务做该检查；登录与验证码改为两步浮层；
- **补齐 Apple webauth cookie**：登录从不校验 `X-APPLE-WEBAUTH-TOKEN`，
  缺失时自动尝试重建并在日志留痕；421 原始报错改为可读中文；
- **预览前先验会话**：`api.photos` 是懒属性不发请求，现在改为真调一次
  `sync_cursor()`，失败统一成「会话已失效，请重新登录」并自动弹出登录层；
- **-900007 冷却与解释**：登录失败清 pending 并冷却 60 秒，错误给出区域/限流
  说明；libffi 自检改用绝对路径并输出 maps 与 ELF 依赖；UI 细节修正；
- **421 不再当登录失效**：改判「照片库访问受限」并保留登录态，禁用同步/预览
  给出 iPhone 设置指引；日志改块级断词不再竖排；横幅只在概览单行显示；
- **缺 webauth token 不再退登录**：前置检查改抛 BackendError，只有真 401/
  会话失效才清号；登录后打印 cookie 键名与域，状态带 cookie 报告；
- **421 不再一律归因高级数据保护**：中性文案列三种可能原因，仅命中 ADP
  特征才提示；缺 cookie 时自动切换 .com/.cn setup 端点；状态带端点诊断；
- **反复掉登录根因修复**：登录对象的残留 requires_2sa 不再触发清号；
  缺 webauth token 时自动补全 accountLogin/trust 交换；原始 421/401 落日志；
- **登录三处体验修复**：受限横幅改中性（不再误说 ADP）；重发验证码加
  60 秒倒计时冷却与明确反馈；登录等待超 15/75 秒给出进度与超时提示；
- **421 根因修复**：补全 www.icloud.com web 会话（pyicloud 从不访问）；
  p{N}-setup 分片探测；cookie/状态库 0600 原子写入；日志脱敏；
- **自动同步子开关 + WorkManager（#3）**：仅 Wi-Fi / 仅充电 / 定时 6·12·24h；
  WorkManager 周期调度 + 前台服务混合架构；电池优化引导；
- **CI 与版本一致性检查**：ruff / pytest / JS / ID / 版本五处对齐；
- **日志框竖排修复**：每条日志改块级布局，长路径不再挤成竖列；
- WebView 配置 `onShowFileChooser` 文件选择回调；
- 53 个离线测试全部通过（用带内容寻址上传的模拟 iCloud 后端，覆盖下载、上传、重复内容、
  Live Photo 资源、删除墓碑、冲突命名、失败重试、空间保护、预览、控制台接口、
  进度上报节流与线程安全等）；
- 已用真实账号验证国区登录、全库索引和小批量上传（含一次 iCloud 返回 500 但实际已创建
  资产的歧义恢复）；下载方向目前只由模拟后端测试覆盖；
- Apple 的网页接口会变化，遇到问题请带上脱敏日志提 issue。

## 为什么不是另一个 AClouDroid / Skykeep？

这两个都是很完整的开源项目，如果目标只是「在 Android 上浏览 iCloud」，先看它们：

- [AClouDroid](https://github.com/CuteCatGYH/AClouDroid) — Android 上原生浏览 iCloud 照片、自动备份本地相册、Live Photo 转换等（GPL-3.0）。
- [Skykeep](https://github.com/YashwanthKamireddi/Skykeep) — Rust 引擎，iCloud 备忘录/提醒/日历/联系人/Drive/照片，桌面和 Android（GPL-3.0）。

本项目选的是另一条路：

- **只做照片和视频的文件夹镜像**，把 iCloud 图库落到一个普通本地目录，方便 Android 图库、
  Syncthing、备份脚本等直接消费；
- **对内容去重是核心约束**，不依赖文件名/时间戳：下载前后都用内容哈希核对，上传后把 iCloud
  返回的资产 ID 关联回本地文件；
- **很轻**：Python + SQLite + 一个文件锁；安卓有独立 App（APK），桌面是命令行 +
  本机网页控制台；也能在 Termux、Linux/macOS/Windows 上跑；
- **MIT 许可**，方便二次集成；
- 删除默认不传播，适合「云上留一份」的备份场景。

## 特性

| 特性 | 说明 |
| --- | --- |
| 双向同步 | iCloud → 本地，本地 → iCloud |
| 内容级去重 | 本地 SHA-256 / SHA-1 / MD5；Apple 指纹的常见编码匹配；下载后再用实际字节哈希复核；上传时 iCloud 端重复检测；上传结果歧义恢复 |
| 选择性与空间保护 | 只上传（不下载）、只下载图片、只下载最近 N 天；下载前检查空间，空间不足时跳过下载但仍上传，不会撑爆磁盘 |
| 断点安全 | 下载先写临时文件、校验后原子移动；失败自动重试并指数退避 |
| 断网安全 | 状态保存于 SQLite；网络恢复后从上次位置继续 |
| 删除墓碑 | 删除不会被自动同步到另一边，也不会被重新上传回来 |
| 本机控制台 | `igsync web` 在 127.0.0.1 提供完整控制台（登录/2FA、范围、预览、同步、日志）；安卓 App 内嵌同一控制台 |
| 不丢原图 | 默认下载 `original` 资源；保留原始文件名与扩展名；文件名冲突时自动加后缀 |
| 预览 | `igsync plan` 显示会下载/上传多少文件、多少字节，不实际传输 |
| Android 友好 | 自动发现 `/sdcard` 目录；尝试用 `termux-media-scan` 刷新图库索引 |
| 国区账号 | `--region cn` 使用 `icloud.com.cn` 端点 |

## 快速开始

要求：Python 3.10+；一个可登录 iCloud 网页版的 Apple 账号；账号已开启双重认证。

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install "git+https://github.com/Aaaa5458/icloud-gallery-sync.git"

igsync init --apple-id you@example.com --region cn
```


`region` 可选 `auto` / `cn` / `global`。中国大陆账号请显式使用 `cn`。`auto` 只是沿用
环境设置，不会自动识别账号的商店区域；国区账号选错区域时可能出现「登录成功后新进程
无法复用会话」。在 `igsync web` 页面里也请选择「中国大陆（iCloud.com.cn）」。

然后登录。推荐在手机/电脑浏览器里完成：

```bash
igsync web
```

打开它打印的 `http://127.0.0.1:8787/#t=…` 链接，输入 Apple ID 密码和 6 位验证码。
密码只提交给这个本机进程，不会写入配置、状态库或日志；成功后只保存 Apple 会话 Cookie。
没有浏览器的环境可以改用 `igsync login`（会要求输入密码和验证码；可加
`--remember-password` 存入系统密钥环，默认不存）。

先看一眼会做什么，再决定是否真的传输：

```bash
igsync plan
```

确认没有问题后执行一次，或常驻运行：

```bash
igsync sync     # 执行一轮扫描 + 同步后退出
igsync run      # 常驻：本地每 10 秒扫描，iCloud 每 15 秒拉取变更
```

常用检查：

```bash
igsync status
igsync doctor
igsync --config /path/to/config.json status
```

> 首次同步可能会下载/上传大量文件。建议先 `plan`，并给手机充上电、连上 Wi-Fi。

### 空间不够时

`plan` 会显示预计下载体积、剩余空间以及被筛选跳过的资源。可以在初始化时直接限制范围：

```bash
igsync init --upload-only               # 只上传本机照片，不下载 iCloud 内容
igsync init --download-since-days 30    # 只下载最近 30 天加入 iCloud 的媒体
igsync init --skip-videos               # 只下载图片（Live Photo 的动态部分也算视频）
igsync init --min-free-mb 1024          # 下载时至少给磁盘留出 1 GiB
```

真正执行下载时，引擎按「可用空间 - 保留空间」逐项安排本轮下载预算：放不下的单个文件只会延迟自身，其余能容纳的文件继续下载，上传照常进行；日志会说明暂缓原因，释放空间或缩小筛选范围后再次运行即可继续。

## 在 Android 上运行

### 方式一：直接安装 App（推荐）

从 [Releases](https://github.com/Aaaa5458/icloud-gallery-sync/releases) 下载
`icloud-gallery-sync-v0.3.30-arm64.apk` 并安装（需要允许「安装未知来源应用」）。
首次启动会引导你授权：

- **所有文件访问**：读写手机相册目录（`/sdcard/DCIM`、`/sdcard/Pictures`）；
- **通知**：显示同步运行状态。

授权后进入主界面：登录 Apple 账号（密码只在本机进程内使用）、选择同步范围、
点「预览」看将要传输什么，再点「同步一次」或「开始自动同步」。
打开应用后自动同步可在设置里开关；开启后重启手机也会自动恢复同步（前台服务）。
App 内嵌了完整的同步引擎和本机网页控制台，不依赖 Termux 或其他运行环境。
默认目录：下载到 `/sdcard/Pictures/iCloud`，上传 `DCIM/Camera` 等目录（可在界面修改）。
详见 [docs/ANDROID.md](docs/ANDROID.md)。

### 方式二：Termux 命令行

想用命令行或已有 Termux 环境也可以：

```bash
pkg install python termux-api
termux-setup-storage
python3 -m pip install "git+https://github.com/Aaaa5458/icloud-gallery-sync.git"
igsync init --apple-id you@example.com --region cn
igsync web
igsync run
```

离开 Termux 前执行 `termux-wake-lock`；重启自动启动可把
[`contrib/termux-boot.sh`](contrib/termux-boot.sh) 复制到 `~/.termux/boot/igsync.sh`
并安装 Termux:Boot。`termux-media-scan` 用来让下载的图片进入系统相册索引。

### 相册里看不到下载的文件？

文件已经写入 `/sdcard/Pictures/iCloud`（或你配置的目录），但 Android 的媒体索引是否
立即收录由系统决定。App 会主动调用系统媒体扫描，下载完成后一般很快出现在相册里；
Termux 下可用 `termux-media-scan`。个别机型仍需等待系统扫描或重启后出现。

## 配置

配置文件默认位于 `~/.config/igsync/config.json`（可用 `--config` 或
`IGSYNC_CONFIG` 覆盖）。`igsync init` 会写出默认值；也可以手工编辑。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `apple_id` | 空 | Apple ID 邮箱 |
| `region` | `auto` | `auto` / `cn` / `global`；国区账号用 `cn` |
| `mirror_dir` | Android：`/sdcard/Pictures/iCloud`；其他：`~/Pictures/iCloud` | iCloud 照片下载位置 |
| `upload_dirs` | Android：Camera 与 Screenshots | 要上传的本地目录；会跳过自身、隐藏目录和下载目录 |
| `cookie_dir` | `~/.config/igsync/cookies` | Apple 会话 Cookie 保存目录（不是配置秘密，但等同登录态） |
| `state_dir` | `~/.local/state/igsync` | SQLite 状态库和锁文件 |
| `poll_local_seconds` | `10` | 本地目录扫描间隔 |
| `poll_remote_seconds` | `15` | iCloud CloudKit 变更拉取间隔 |
| `settle_seconds` | `10` | 新文件静置多久才上传（防止上传正在写入的文件） |
| `folder_structure` | `year_month` | `year_month` 下载到 `YYYY/MM/`，或 `none` 平铺 |
| `download_media_types` | `["image","video"]` | 允许下载的媒体类型；设为 `[]` 表示只上传 |
| `download_since_days` | `null` | 只下载最近 N 天加入 iCloud 的照片/视频；`null` 为全部 |
| `min_free_bytes` | `536870912`（512 MiB） | 下载时至少保留的磁盘空间 |
| `android_media_scan` | `true` | 是否尝试执行 `termux-media-scan` 或 `am` 广播 |
| `media_scan_command` | `null` | 自定义扫描命令列表；支持 `{file}` 或 `{files}` 占位符 |
| `max_upload_attempts` | `5` | 单个文件上传失败最大重试次数，之后等文件内容变化才重试 |
| `strict_upload_recovery` | `false` | 上传结果未知且无法确认时：`false` 保守重传；`true` 跳过并提示人工确认 |
| `dedupe_mode` | `balanced` | 同名同大小兜底：`balanced` 自动判为已有；`strict` 只在指纹/哈希一致时判同，疑似重复继续上传并计数 |
| `log_level` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

## 去重与同步规则

1. **本地扫描**计算大小、mtime、SHA-256、SHA-1、MD5，并在 SQLite 中记录每个路径。
2. **iCloud 扫描**通过 CloudKit 变更令牌增量拉取新增/变化资产；首次运行会列出全库。
3. **匹配**：工具会按常见编码匹配 Apple 指纹。实测当前接口返回的指纹是 28 字符（21 字节）
   的不透明值，无法稳定对应到本地哈希，因此预匹配经常不会命中；这时就先下载到临时目录，
   再对实际字节做 SHA-256 比对，重复的直接丢弃。
4. **上传**前先查远端指纹/本地已关联内容；如果 Apple 判定为重复上传，会返回已有资产 ID，
   工具把它关联到当前本地文件。上传在服务端已成功但响应失败（例如 HTTP 500）时，下一次
   同步会按「同文件名 + 同大小 + 失败后不久新增」查找并恢复关联，避免重复上传。
5. **链接表**记录「本地文件 ↔ iCloud 资产/资源」；上传后 iCloud 报告的新资产不会再被
   当成待下载内容。删除后墓碑仍在，所以不会自动复活。
6. **Live Photo**：iCloud 的 Live Photo 会下载为对应的主图 + `original_video` 两个文件
   （保存在同一目录，文件名各按资源扩展名）。目前不会把 Android 的 Motion Photo 转换成
   Apple Live Photo；Android 动态照片上传后是静态图。普通照片和视频不受影响。
7. **重复的定义**：按文件字节完全一致。重新压缩、加滤镜、改分辨率的副本会被视为
   不同内容。预览的下载量可能偏高（指纹未识别时），但实际不会留下重复文件。

### 不做什么

- 不传播删除：本地删除不删 iCloud，iCloud 删除不删本地；避免任何一侧误删。
- 不同步相册分组、收藏、隐藏、编辑后的版本或共享相簿；只同步主图库原始资源。
- 不同步 iCloud Drive、备忘录、日历、联系人。
- 不导出 Apple 的原始编辑历史；需要编辑版本请使用 Apple 照片 App。

## 实时性与中断恢复

Apple 没有给这类工具提供可用的网页推送接口，所以是**准实时**：

- 本地变化：文件静置 `settle_seconds` 后，在下一轮本地扫描（默认 10 秒）被上传；
- iCloud 变化：每 `poll_remote_seconds`（默认 15 秒）用 CloudKit 变更令牌拉取；
  没有变化时响应很小；增量刷新用「最近添加」索引代替按 ID 全库扫描，避免新上传资产
  尚未进入索引时卡住；
- 下载先写临时文件，大小/哈希通过后再原子移动到目标路径；
- iCloud 变更游标保存于 SQLite；上传成功但资产尚未索引时，记入 `uploaded_pending`，
  等 iCloud 返回该资产后再关联；上传返回 5xx 时还会做一次窄范围的歧义恢复；
- 失焦或断网导致的失败按指数退避重试；
- `igsync reset-remote` 可强制下次重新列全库（保留本地文件与关联）。

## 隐私与安全

- 不联网上传到本项目作者或任何第三方服务器；数据只在你和 Apple 端点之间流动。
- 默认不保存 Apple ID 密码；只保存 Apple 网页会话 Cookie（等同于已登录的浏览器会话）。
  请把 `cookie_dir` 当作敏感目录，不要把它提交到 Git 或发给别人。
- `igsync web` 只监听 `127.0.0.1`，URL 带随机一次性令牌；页面用完后按 Ctrl+C 结束服务。
  不要把端口转发到公网。
- 若需要无人值守重登，可在终端里用 `igsync login --remember-password` 把密码放入系统
  密钥环（默认关闭）；在 Android 上系统密钥环不一定可用，此时只保留会话 Cookie。
- 使用第三方逆向的 iCloud 网页接口（通过 [pyicloud](https://github.com/timlaing/pyicloud)）。
  它可能违反 Apple 的条款，也可能被 Apple 的限制、改版或风控影响。请先备份重要照片，
  自行评估风险。
- Apple 高级数据保护（ADP）开启后，需要先在 iPhone 上打开「在网页上访问 iCloud 数据」。
- 使用安全密钥（FIDO2）的 Apple 账号暂不支持；普通密码 + 6 位验证码可以。

## 已知限制

- 安卓 App 目前只有 arm64 版本，界面为内嵌网页控制台（非原生控件）；
- 后台持续运行依赖 App 的前台服务，或 Termux / 一台常开主机；
- 下载后进系统相册依赖 Android 媒体扫描（见上文）；
- 只同步根图库，不含共享相簿、iCloud Drive 等；
- Live Photo 以两个文件保存，不生成 Android Motion Photo；
- 不传播删除；
- Apple 当前返回的是不透明指纹，无法可靠地在上传前/下载前按内容预判重复；正确性依赖上传端
  去重、下载后字节校验和歧义恢复，代价是可能多下载/多上传一点流量；
- Apple 网页接口是非官方协议，账号可能触发风控/验证，极端情况下接口可能不可用。

## 开发与测试

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e ".[dev]"
ruff check src tests
python -m pytest
```

测试不需要 Apple 账号和网络：`tests/fake_backend.py` 模拟一个按内容判断重复的 iCloud
后端，`tests/test_engine.py` 覆盖双向收敛、处理回环、Live Photo、删除墓碑、冲突命名、
失败重试、变更游标和预览等场景。

## 架构

```mermaid
flowchart LR
    subgraph Local["本机 / Android"]
        Cam["DCIM/Camera 等上传目录"]
        Mirror["Pictures/iCloud 下载目录"]
        State["SQLite: 文件、哈希、资产、链接、游标"]
        Engine["igsync 引擎 (Python)"]
        UI["网页控制台 / 安卓 App / CLI"]
        Engine --> State
        UI --> Engine
        Engine -->|"扫描/写入"| Cam
        Engine -->|"下载/原子移动"| Mirror
    end
    Engine <-->|"CloudKit 变更拉取 / 上传 / 下载"| Apple["iCloud 照片"]
```

## 类似项目

- [AClouDroid](https://github.com/CuteCatGYH/AClouDroid) — Android 原生 iCloud 客户端（照片、Drive、备忘录、日历等）。
- [Skykeep](https://github.com/YashwanthKamireddi/Skykeep) — iCloud 多服务双向同步（Rust + Tauri）。
- [icloud_photos_downloader](https://github.com/icloud-photos-downloader/icloud_photos_downloader) — 成熟的 iCloud 照片单向下载工具。

## 免责声明

本项目是第三方工具，与 Apple Inc. 没有关联，也未获其认可。Apple、iCloud、iPhone 等是
Apple Inc. 的商标。请确认你对账号和数据的使用符合适用条款。软件按 MIT 许可提供，不对
数据丢失或账号风控作任何担保；重要照片请先备份。

## License

[MIT](LICENSE)

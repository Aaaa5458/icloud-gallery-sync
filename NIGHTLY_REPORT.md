# 夜间自主长任务报告 — v0.3.0

**日期**：2026-12-20（夜间自主推进，无人工交互）
**结果**：#3（自动同步子开关 + WorkManager）**已完成** → 按约定升 **v0.3.0**
**测试**：87 → **114 通过**，`ruff` 全过，版本一致性脚本通过

---

## 一、已完成

### P0-1 ★ 421 根因（最重要）

**根因**：pyicloud **从不打开 icloud.com web 会话**。

| 环节 | 实情 |
|---|---|
| `authenticate()` | 只走 idmsa SRP+2FA + `setup/ws/1/accountLogin` |
| `_update_state()` | 只拷贝 dsid/webservices，**不设 cookie** |
| `_home_endpoint` | **只用作 header 的 Origin/Referer，从不发请求** |
| `X-APPLE-WEBAUTH-*` | pyicloud 里**只读不写**，只能由 Set-Cookie 下发 |

→ web 会话没打开，票永远拿不到 → 每次照片调用都 421。

**叠加**：`session._raise_error` 在 `requires_2sa` 为真时把缺票 421 翻成
`PyiCloud2SARequiredException` → 被当 auth error 清登录态 →
**缺票被误读成死会话**，这才是「反复掉登录」的真正链路。

**修复**：`establish_web_session()` 主动 GET web 首页（.com/.cn 按区域推断），
让 Apple 下发票并自动落盘。

### P0-2 分片端点探测

`probe_shard_endpoint()` 试 p0/p1/p24..，找到可用分片切换，失败回滚。

### P0-3 2FA/2SA 门控 · P0-4 权限与原子写入

- cookie 新建的服务若 2SA 未完成，挡住照片接口；
- 状态库/WAL 0600、cookie/状态目录 0700、`atomic_write_text` 崩溃不落半截。

### P0-5/6 分类与诊断

421/缺票 → `BackendError`（保留登录态）；只有真 401 清号。
`/api/status` 新增 `web_home`/`web_session_codes`/`shard_tried`/
`shard_redirected`/`trusted_session`。

### P1 ★ #3 自动同步子开关 + WorkManager（完成）

- **子开关**：仅 Wi-Fi（手动也遵守）/ 仅充电（手动可无视）/ 定时 6·12·24h；
- **混合架构**：WorkManager `PeriodicWorkRequest` 管周期+约束
  （UNMETERED + BATTERY_NOT_LOW），传输由 `SyncService` 前台服务承载；
- **调度同步**：保存即注册/重排/取消，注销登录一并注销 worker；
- **引导**：Android 13+ 通知权限（原有）+ 电池优化白名单（新增）。

### P2 安全与 CI

- `security.redact()`：邮箱 `z***@gmail.com`、token/cookie/密码、长十六进制遮蔽；
- `scripts/check_version.py`：五处版本对齐；`.github/workflows/ci.yml` 五项检查。

### UI（设计研究驱动）

深色 tonal elevation（阴影在深色不可见）、蓝灰低对比、无障碍焦点环、
M3 圆角/按压态、登录三处体验修复（中性横幅 / 60s 重发冷却 / 15·75s 进度）。

---

## 二、测试结果

| 项 | 结果 |
|---|---|
| pytest | **114 passed**（87 → 114，+27） |
| ruff | 全过 |
| JS 语法 + 元素 ID | 通过 |
| 版本一致性 | ✅ 五处对齐 |
| APK dex 探针 | WorkManager/SyncWorker/SyncScheduler/通知权限/电池引导 全过 |

---

## 三、待真机验证清单

> 以下都需要真机 + 真账号 + 验证码，已做好诊断钩子、mock 测试和说明后跳过。

| # | 验证项 | 可直接点击的步骤 | 观察点 |
|---|---|---|---|
| 1 | **421 根因修复** | 登录 → 点「预览」 | 是否还报「照片库访问受限」；日志看 `web 会话已建立` |
| 2 | **web 会话状态序列** | 登录后看「设置 → 复制诊断信息」 | `web_session_codes` 应为 `/:200,/home:200` |
| 3 | **分片探测** | 若 421 仍出现 | 日志「分片端点已切换：… → p24-setup…」 |
| 4 | **不再掉登录** | 登录 → 预览 → 退出重开 | 登录态应保持，不应变「未登录」 |
| 5 | **重发 60s 冷却** | 登录到验证码 → 点「重新发送」 | 按钮变 `60s→1s→重新发送`，提示「已重新发送」 |
| 6 | **横幅中性** | 若受限 | 横幅为「照片库访问受限（421）」**不含**「高级数据保护」 |
| 7 | **子开关** | 同步设置 → 打开「仅充电」→ 拔电 → 等 tick | 日志「未在充电，已按『仅充电』跳过」 |
| 8 | **WorkManager 调度** | 设置间隔 6h → 保存 → 设置→应用→电池 | 应看到周期任务；Doze 下可能延后 |
| 9 | **手动覆盖仅充电** | 拔电 → 点「同步一次」 | 应开始同步（提示忽略仅充电） |
| 10 | **权限引导** | 全新安装 → 首次启动 | 存储/通知权限面板 + 「关闭电池优化」按钮可点 |

---

## 四、已知限制

1. **SRP 登录等待无法跳过**：Apple 的 SRP 是网络往返，必须先验密码才知道
   是否需要验证码；界面只能在 15/75s 给进度与超时提示。
2. **分片候选有限**：只试 p0/p1/p24..p26，未覆盖全部分片；真机若仍 421，
   日志会给出尝试记录以便扩候选。
3. **WorkManager 受 Doze 影响**：周期可能延后，已在 UI 说明。
4. **WebView 登录兜底未实现**（见下）。

### P0-8 WebView 登录兜底方案（仅方案，未硬塞）

**目标**：用 WebView 登录 iCloud，拦截 Set-Cookie 拿到 webauth 票。

**方案**：
1. `WebViewClient.shouldOverrideUrlLoading` + `CookieManager` 拦截 `.icloud.com` 响应；
2. 把 `X-APPLE-WEBAUTH-TOKEN/-USER/ID-SESSION-TOKEN` 写入 pyicloud 的
   `PyiCloudCookieJar`（`jar.set_cookie()`）；
3. 作为**可选实验入口**（设置里显式开关），不作默认路径。

**风险**：
- 无法验证 cookie 的域归属（WebView 可能拿到非本账号的票）；
- WebView 与 requests 的 cookie 语义不完全一致（HttpOnly/Secure/SameSite）；
- 引入 WebView 登录会扩大攻击面（页面脚本可读 cookie）。

**结论**：建议作为实验功能而非默认；本次未实现，仅留方案。

---

## 五、Commit 清单

| Commit | 内容 |
|---|---|
| `33a6429` | 设计研究驱动的 UI 排版（M3/HIG） |
| `a4576ac` | ★ P0-1 web 会话建立（421 根因） |
| `19f7776` | P0-2 分片端点探测 |
| `812c265` | P0-4 权限与原子写入 |
| `f1e3b85` | P0-6 421 诊断增强 |
| `37d2f88` | P1 子开关约束策略 |
| `ec1db47` | P1 WorkManager 调度 |
| `1315867` | P1 子开关 UI |
| `3a149ec` | P1 调度与开关同步 |
| `e8cd677` | P1 电池优化引导 |
| `ba421ae` | P2 脱敏 + 版本脚本 + CI |
| （收口） | v0.3.0 版本 + CHANGELOG + 报告 |

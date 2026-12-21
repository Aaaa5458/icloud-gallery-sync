# 在 Android 上使用相镜

两种方式，推荐第一种：

| 方式 | 适合 | 说明 |
| --- | --- | --- |
| 安卓 App（APK） | 大多数人 | 独立应用，图形界面，前台服务常驻，开机自动恢复 |
| Termux 命令行 | 想用 CLI 或已有 Termux | 需要自己装 Python 依赖；用 `termux-wake-lock` 保活 |

## 方式一：安卓 App

### 安装

1. 从 [Releases](https://github.com/Aaaa5458/icloud-gallery-sync/releases) 下载
   `icloud-gallery-sync-v0.3.17-arm64.apk`（当前只提供 arm64 版本）；
2. 打开 APK 安装。系统会提示「不允许安装未知来源应用」，在设置里允许当前安装器即可；
3. 打开应用，按引导授予两组权限：

   - **所有文件访问**（Android 11+）：用于读写 `/sdcard/DCIM`、`/sdcard/Pictures`
     等相册目录。Android 10 及以下会请求传统的存储权限；
   - **通知**：显示同步运行状态（前台服务通知）。

### 首次使用

1. 登录 Apple 账号：点「登录 / 换账号」，填写 Apple ID 和密码。
   密码只在手机本机进程内使用，**不会**写入配置、状态库或日志；
   登录成功后只保存会话 Cookie。国区账号把区域选为「中国大陆」。
2. 设置同步范围：
   - **全部照片和视频**：双向全量（注意空间，全库可能远大于手机容量）；
   - **只下载图片**：跳过视频和 Live Photo 的动态部分；
   - **只下载最近 N 天**：天数可自行填写（1–3650 天，默认 30 天），选项文字会显示实际天数；
   - **只上传本机照片**：不下载 iCloud 内容，只把手机照片传上云。
3. 点「预览（不传输）」查看将要下载/上传多少文件、多少字节，以及剩余空间；
   修改任意设置会自动保存；设置同时备份到 `Download/相镜设置备份.json`，
   覆盖更新（或重装后重新授权）会自动沿用原设置；
4. 确认后点「同步一次」，或「开始自动同步」。

### 目录

默认值（可在界面修改）：

- iCloud 下载目录：`/sdcard/Pictures/iCloud`
- 上传目录：`/sdcard/DCIM/Camera`、`/sdcard/DCIM/Screenshots`、
  `/sdcard/Pictures/Screenshots`（存在的才加入）

下载按「年/月」分子目录，文件名冲突自动加 ` (2)` 后缀。

### 后台与自启

- 「开始自动同步」后，应用以前台服务运行，状态栏有常驻通知；
- 界面里的「打开应用后自动同步」开关控制每次启动是否自动开始；
- 勾选自动同步后，重启手机也会自动恢复同步；
- 部分厂商（vivo/OPPO/小米等）有激进的省电策略，请把相镜设为「后台不受限制」，
  否则同步可能被暂停。

### 相册里看不到下载的文件？

应用会主动调用系统媒体扫描，下载完成后一般很快出现在相册里。个别机型仍需
等待系统扫描或重启后出现。

## 方式二：Termux

1. 从 F-Droid 安装 Termux（建议同时装 Termux:API）。
2. 安装并初始化：

   ```bash
   pkg install python termux-api
   termux-setup-storage
   python3 -m pip install "git+https://github.com/Aaaa5458/icloud-gallery-sync.git"
   igsync init --apple-id you@example.com --region cn
   ```

3. 登录（有浏览器时推荐网页方式）：

   ```bash
   igsync web
   ```

   打开打印出来的 `http://127.0.0.1:8787/?t=…` 链接完成登录和 2FA。
   没有浏览器可用 `igsync login`（终端输入密码和验证码）。
4. 预览后同步：

   ```bash
   igsync plan      # 只预览，不传输
   igsync sync      # 同步一次
   igsync run       # 常驻
   ```

5. 保活与自启：离开 Termux 前执行 `termux-wake-lock`；取消 Termux 的电池优化；
   重启自动启动可把 [`contrib/termux-boot.sh`](../contrib/termux-boot.sh) 复制到
   `~/.termux/boot/igsync.sh` 并安装 Termux:Boot。

## 空间不够时

预览会显示待下载体积和剩余空间。可用界面或命令限制范围：

```bash
igsync init --upload-only               # 只上传
igsync init --download-since-days 30    # 只下载最近 30 天
igsync init --skip-videos               # 只下载图片
igsync init --min-free-mb 1024          # 至少给磁盘留 1 GiB
```

真正执行下载时，若待下载总量超过「可用空间 − 保留空间」，引擎会跳过这一轮下载
并继续上传，日志会说明原因；释放空间或缩小范围后再运行即可继续。

## 已知限制

- 只提供 arm64-v8a 版本（绝大多数现代手机）；
- 只同步根图库，不含共享相簿、iCloud Drive；
- Live Photo 下载为主图 + 视频两个文件，不生成 Android 动态照片；
- 删除不传播：本地删除不删 iCloud，iCloud 删除不删本地；
- Android 媒体索引由系统决定，个别机型入库稍慢。

## 从源码构建 APK（开发者）

```bash
# 需要 JDK 17、Android SDK（platform 35、build-tools 34）、Python 3.12
cd android
gradle assembleRelease        # 或 assembleDebug
```

- Chaquopy 会在构建时把 `src/igsync` 复制进 Python 包，并按
  `app/requirements-app.txt`（`--no-deps` + `app/wheels/`）安装依赖；
- `android/keystore.properties`（不入库）指向发布签名密钥；缺失时退回 debug 签名；
- 产物在 `app/build/outputs/apk/release/`。

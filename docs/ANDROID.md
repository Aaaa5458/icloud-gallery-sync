# Android 运行细节

## 选哪一种

| 环境 | 适合 | 关键点 |
| --- | --- | --- |
| DSH Go 本机 Ubuntu | 本项目当前的主要验证环境 | `/sdcard` 已可直接访问；`igsync web` 的 `127.0.0.1` 页面对手机浏览器可用；长时间同步需要 DSH Go 的后台运行保护 |
| Termux | 不想依赖 DSH Go、想要 Termux:Boot / termux-media-scan | 需要自己装 Python 依赖；要用 `termux-wake-lock` |
| 电脑 / NAS / 树莓派 | 希望 24×7 稳定运行 | 按 Linux/macOS/Windows 安装即可；再用 Syncthing 等和手机同步文件夹 |

## DSH Go

1. 在 DSH Go 的本机 Ubuntu 环境里安装：

   ```bash
   python3 -m venv ~/icloud-gallery-sync-venv
   . ~/icloud-gallery-sync-venv/bin/activate
   python3 -m pip install "git+https://github.com/Aaaa5458/icloud-gallery-sync.git"
   igsync init --apple-id you@example.com --region cn
   ```

   Android 会被自动识别，默认下载目录是 `/sdcard/Pictures/iCloud`，上传目录是存在的
   `DCIM/Camera`、`DCIM/Screenshots`、`Pictures/Screenshots`。用
   `igsync init --upload-dir /sdcard/DCIM/Camera --upload-dir /sdcard/Pictures/Screenshots`
   可以显式替换。

   中国区 Apple 账号请务必带 `--region cn`（或在网页登录页选择「中国大陆」）。`auto`
   不会自动判断商店区域，选错区域可能导致会话无法在新进程里复用。手机空间紧张时可以用
   `igsync init --upload-only`，或 `--download-since-days 30` / `--skip-videos` 控制下载范围。

2. 登录：

   ```bash
   igsync web
   ```

   在手机浏览器打开它输出的 `http://127.0.0.1:8787/?t=...`。如果手机浏览器无法打开
   `127.0.0.1`（多数情况下可以），请在同一个 Ubuntu 环境里用
   `igsync login`，或从电脑用 SSH 端口转发访问这个端口。

3. 先预览再同步：

   ```bash
   igsync plan
   ```

   这个命令会列出扫描结果和 iCloud 全库索引，并估算要下载/上传的文件数量和字节数。
   **它不会下载或上传任何文件**。确认后再：

   ```bash
   igsync sync
   ```

   如果 `plan` 提示待下载体积超过剩余空间，真正的 `sync` 会跳过下载并继续上传；这时缩小
   下载范围或释放空间后再运行。

4. 常驻：

   ```bash
   mkdir -p ~/.local/state/igsync
   nohup igsync run >> ~/.local/state/igsync/run.log 2>&1 &
   ```

   DSH Go 1.3.0 起在「设置」里有**后台运行保护**（默认关闭）。打开它，并在 Android
   的电池优化里允许 DSH Go 后台运行。DSH Go 的引擎被系统挂起时同步也会暂停，恢复后
   继续；要使重启手机也能自动运行，请用 Termux:Boot 或专机常驻。

5. 图库索引：DSH Go 的 proot 环境里 `/system/bin/am` 往往无法调用 Android 的
   `cmd`（binder 不在 proot 内），因此 `android_media_scan=true` 可能只打印一次警告。
   下载的文件仍会按路径写入 `/sdcard/Pictures/iCloud`；系统相册何时收录取决于 Android
   的媒体扫描。你可以先在文件管理里确认文件，或使用 Termux 配合 `termux-media-scan`。

### 在 DSH Go 里快速检查

```bash
igsync doctor
igsync status
tail -n 50 ~/.local/state/igsync/run.log
```

## Termux

1. 从 F-Droid 安装 Termux（建议同时装 Termux:API 和 Termux:Boot）。

   ```bash
   pkg update
   pkg install python termux-api
   termux-setup-storage
   ```

2. 安装项目。`pyicloud` 会安装 `cryptography`、`pydantic-core` 等依赖；在部分 Android
   设备上 pip 需要编译这些包，如果报错，先安装构建工具后重试：

   ```bash
   pkg install rust clang libffi openssl
   python -m pip install "git+https://github.com/Aaaa5458/icloud-gallery-sync.git"
   ```

3. 初始化、登录、预览、同步：

   ```bash
   igsync init --apple-id you@example.com --region cn
   igsync web
   igsync plan
   igsync sync
   ```

4. 常驻：

   ```bash
   termux-wake-lock
   nohup igsync run >> ~/.local/state/igsync/run.log 2>&1 &
   ```

   将 `contrib/termux-boot.sh` 复制为 `~/.termux/boot/igsync.sh` 并 `chmod +x`，安装
   Termux:Boot 后可以在重启后自动启动。Termux 的 `termux-media-scan` 会被自动调用，
   让下载的图片尽快进入系统相册。

5. 取消 Termux 的电池优化（系统设置里设成「不受限制」），否则后台可能被暂停。

## 在电脑 / NAS 上运行

在 Linux 上，`igsync run` 可以配合 `contrib/igsync.service` 作为 systemd 用户服务：

```bash
mkdir -p ~/.config/systemd/user
cp contrib/igsync.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now igsync.service
```

记得把 `ExecStart` 中的路径改成实际的 `igsync` 路径。常驻主机的另一大好处是：Android
上的照片可以通过 Syncthing/网络文件夹同步到这台主机，再上传 iCloud；iCloud 新照片也
可以同步回 Android，无需一直保持手机上的 proot 引擎运行。

## 只读检查 / 故障排查

```bash
igsync --verbose doctor
igsync --verbose plan
igsync --verbose sync
```

常见问题：

- **登录后马上提示需要重新登录**：会话 Cookie 没有持久化，检查 `cookie_dir` 是否可写；
  高级数据保护需要打开「在网页上访问 iCloud 数据」。
- **下载很多但相册里没有**：先确认文件在下载目录；Android 媒体索引未刷新时，参考上文
  使用 Termux 的 `termux-media-scan`。
- **某张图反复失败**：可能格式不在 Apple 支持的上传列表内；查看日志里的错误，
  单个文件失败不会阻塞其他文件。
- **想重新拉 iCloud 全量索引**：`igsync reset-remote`，然后 `igsync sync`。本地文件和
  关联关系不会丢。

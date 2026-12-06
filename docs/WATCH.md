# OpenCode Watch（手表）

在三星 Galaxy Watch（Wear OS）上使用你工作站上的 OpenCode。项目本身在 [wjxssb/watch](https://github.com/wjxssb/watch)，
在本仓库里是子模块 `watch/`（固定到一个发布标签）。完整的安装、使用和从源码构建见 [watch/docs/INSTALL.md](../watch/docs/INSTALL.md)，
功能列表见 [watch/README.md](../watch/README.md)。这里是概要。

## 需要什么

- **手表**：Wear OS 5 或更新（参考：Galaxy Watch8，Wear OS 6）。APK 有 `armeabi-v7a`（多数 Galaxy Watch 是 32 位用户空间）和 `arm64-v8a` 两种。
- **Tailscale 账号**：手表和工作站登录同一个账号。
- **工作站**：已经按 [WORKSTATION.md](WORKSTATION.md) 装好并在运行；Tailscale（`tailscale status` 正常）；[Bun](https://bun.sh)（网关用它运行；`install-pc.sh --check` 会告诉你缺不缺）。
- 可选：Sunshine（电脑游戏和整个桌面的串流）。

## 三步

1. **工作站上装网关**：

   ```bash
   cd opencode-stack/watch && scripts/install-pc.sh
   ```

   装 `opencode-watch-gateway.service`（端口 29380，只监听回环和本机 Tailscale 地址）、声音路由单元、`opencode-watch` 命令；
   `--check` 只检查，`--uninstall` 卸载，`--no-games` 不装游戏相关脚本。

2. **把 APK 装到手表**：从本仓库 [Releases](https://github.com/wjxssb/opencode-stack/releases) 下载对应 CPU 的 APK。手表上打开
   「开发者选项 → 无线调试」，在电脑上配对并安装：

   ```bash
   adb pair <手表IP>:<配对端口>
   ```

   ```bash
   adb connect <手表IP>:<端口>
   ```

   ```bash
   adb install -r opencode-watch-<版本>-armeabi-v7a.apk
   ```

   端口每次会变，找不到时：`avahi-browse -rtp _adb-tls-connect._tcp`。

3. **第一次打开**：手表上打开 OpenCode，用手机扫码登录 Tailscale（一次）；手表找到网关后显示 6 位配对码，电脑桌面弹出确认窗口，
   核对数字后点「批准」。没有桌面时：

   ```bash
   opencode-watch approve 123456
   ```

## 能做什么（概要）

- 会话：流式转录（Markdown、代码高亮、表格、LaTeX、图片）、思考与工具调用、子代理和后台脚本切换器、切模型/代理、撤销重做、分叉、压缩、Goal。
- 输入：语音或键盘，运行中插入或排队；斜杠命令、@文件、@子代理；从转录/文档/网页里选文字引用。
- 确认与表单：全屏确认（允许 / 拒绝 / 总是允许）、逐项回答表单；离开应用时走通知。
- 工作台：电脑上所有窗口的实时画面（只传表盘正在看的那一块），点按、转表圈滚动、缩放、输入；文件浏览与文档渲染；网页阅读视图；
  **每个窗口只出自己的声音**。
- 终端：电脑上的普通命令行。
- 游戏与整个桌面：Sunshine + 手表里内置的 Moonlight，一次一个游戏，加载完成才进入画面。

## 已知限制

- 手表的蓝牙控制器无法与部分 BLE HID 外设（Xbox 手柄、某些键盘）完成链路加密，这是手表固件的限制；把手柄/键盘连到电脑上。
- 手表锁屏放在充电座上时会断网。
- 第一次串流可能走 DERP 中继；网关会对新连上的手表触发一次 `tailscale ping --until-direct` 来尽快打通直连。
- 签名：Release 里的 APK 用 debug 密钥签名（侧载可用，不能上架）。自己构建见 `watch/docs/INSTALL.md` 第 7 节。

## 许可

手表项目是 GPL-3.0（内置了 Moonlight 的代码）。

# 常见问题

## 安装

**`content mismatch for …`**：下载的包坏了。删掉 `~/.cache/opencode-setup/packs/` 里对应的包再运行一次。

**退出码 75**：另一个安装或 `--verify` 正在运行。等它结束。

**退出码 3（unsafe path）**：安装过程中目标目录被换成了符号链接或被移走。检查报告里点名的路径，再运行一次；需要时 `--rollback`。

**`refused: hard link …`**：某个文件和家目录外的文件硬链接在一起，安装器不碰它。自己移走后再运行。

**中途断了**：直接再运行 `./install.sh`，会续装；或 `python3 -I tools/install.py --rollback` 撤销。

**没有画画（`gimp_*`）、视频（`kdenlive_*`）或媒体工具**：`stack-20261225` 到 `stack-20261226-3` 的安装脚本漏了启用它们的一步。更新仓库后再运行一次
`./install.sh`，或只补这一步：

```bash
python3 -I tools/setup-capabilities.py
```

关掉的不会自动打开，点名才会：`python3 -I tools/setup-capabilities.py kdenlive`。

**升级以后插件还是旧的**：`stack-20261226-3` 及更早的安装脚本，会把自己改写过的旧文件（包括 `opencode.jsonc`）当成已经装好。更新仓库后再运行一次
`./install.sh`。旧的 `opencode.jsonc` 会改名为 `opencode.jsonc.before-opencode-setup-<时间>` 保留，你自己加的设置要从里面搬过来。

## 启动

**`opencode` 连不上服务**：

```bash
systemctl --user status opencode.service
```

```bash
journalctl --user -u opencode.service -n 100
```

`opencode.service` 挂在桌面会话上（`graphical-session.target`）：登录桌面后才启动。没有桌面时可以手动 `systemctl --user start opencode.service`。

**每个请求都返回 500**：`opencode.jsonc` 用 `{file:…}` 引用的某个密钥文件不存在。运行 `python3 -I tools/keys.py` 看缺哪个。

**没有模型可用**：没装 `gpu-host` 时默认模型是 `zai-coding-plan/glm-5.3`，需要 `opencode auth login`。换别家见 [KEYS.md](KEYS.md)。

**`OpenCode observer policy could not be verified; service was not started.`**：代码助手核对的系统 Python / 库的哈希对不上
（Ubuntu 更新了 python3.12、libc6、zlib 或 expat）。`opencode.service` 每次启动前会自动重新核对；直接在终端里运行
`opencode`（不经服务）时，手动核对一次：

```bash
python3 -I tools/requalify-host.py
```

然后注销重新登录。

**状态里写着 UNPROTECTED**：`trc-exec` 没有 `cap_sys_ptrace`：

```bash
sudo setcap cap_sys_ptrace=p /usr/local/lib/opencode-trc/trc-exec
```

**沙箱里的命令失败（bwrap: setting up uid map / Permission denied）**：Ubuntu 24.04 默认限制非特权用户命名空间，需要
`/etc/apparmor.d/bwrap` 这个配置（安装器会装）：

```bash
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

## 代理浏览器

**`tier1-browser` 拒绝打开网页**：没有配对。登录桌面后运行 `python3 -I tools/pair-browser.py`。

**配对时说「先关掉代理浏览器窗口」**：一个没通过检查的代理浏览器窗口开着；关掉它再运行。

**某个网站被拒绝**：站点授权列表是空的，在浏览器发布目录的 `policy/spec/policy.json` 里加，或在对话里按提示授权。

## 侧栏 / 代理屏幕

**侧栏一片黑或打不开程序**：确认是 X11 会话（不是 Wayland），并且这几个服务在运行：

```bash
systemctl --user status opencode-browser-private-display opencode-agent-screens opencode-browser-private-wm
```

## 记忆

**记忆芯片显示 `!` 或召回为空**：检查嵌入服务：

```bash
systemctl --user status opencode-rag-cpu
```

新机器上记忆从空开始，聊过几轮之后才会有可召回的内容。

## GPU 节点

见 [GPU-NODE.md 第 10 节](GPU-NODE.md)。常见：SSH 别名不对（链路单元的实例名就是 `~/.ssh/config` 里的 Host）、令牌没复制（重新运行
`pair-workstation.sh`）、显存被别的进程占用。

## 手表

见 `watch/docs/INSTALL.md` 第 6 节。常见：网关没在跑（`opencode-watch status`）、电脑上 Tailscale 没登录、Sunshine 开机时端口被占
（重启 Sunshine；自愈定时器也会处理）。

## 自愈

`opencode-stack-heal.timer` 每 2 分钟拉起停掉的已启用单元。不想让它管某个单元时，把单元名写进 `~/.config/opencode-stack-heal/skip`（一行一个）。

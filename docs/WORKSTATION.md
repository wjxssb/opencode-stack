# 工作站安装

工作站是这套环境的主体：OpenCode Core、全部插件和服务都装在你的家目录里，少量系统文件装在 `/etc` 和 `/usr/local`。

## 1. 准备

- Ubuntu 24.04 x86_64，GNOME 桌面，**X11 会话**（登录界面右下角选「Ubuntu on Xorg」；代理屏幕和桌面查看依赖 X11）。
- 一个普通用户（任何用户名），有 sudo 权限。**不要用 root 运行安装器。**
- Google Chrome（代理浏览器用它）：从 <https://www.google.com/chrome/> 下载 `.deb`，`sudo apt install ./google-chrome-stable_current_amd64.deb`。
- 可选：docker（`github` MCP 用它）：`sudo apt install docker.io && sudo usermod -aG docker $USER`，重新登录。
- 磁盘：约 40 GB 空闲（下载的包缓存在 `~/.cache/opencode-setup/packs`，装完可以删）。

## 2. 安装

```bash
git clone --recurse-submodules https://github.com/wjxssb/opencode-stack.git
```

```bash
cd opencode-stack/workstation && ./install.sh
```

`install.sh` 依次：

1. **检查**：系统版本、架构、不是 root。
2. **apt 依赖**（[manifest/apt-packages.txt](../workstation/manifest/apt-packages.txt)，约 60 个包：zstd、bubblewrap、ffmpeg、tesseract、
   pandoc、xvfb、openbox、pipewire 工具、x11vnc 等），缺什么装什么；再用 pip 给系统 Python 装几个固定版本的包到 `~/.local`
   （[manifest/python-user.txt](../workstation/manifest/python-user.txt)：numpy、pypdf、reportlab、pymupdf、onnxruntime；GIMP 图像检查和 PDF 写作用）。
3. **`tools/install.py`**：
   - 从本仓库 Releases 下载需要的包（`pack-*.tar.zst`，按内容去重），逐个核对 sha256；
   - 按快照写回每个文件、目录、符号链接、硬链接（权限、修改时间一致），逐个核对；已存在而内容不同的文件改名为
     `*.before-opencode-setup-<时间>` 保留，不删除；
   - **改写成你的家目录和 uid**（见下文「换用户名」）；
   - 生成只连本机服务的口令（OpenCode 服务密码等），账号类 key 放占位值；
   - 为这台机器调整：没有 `gpu-host` 档就把模型换成云端 GLM、没有受保护的 Kernel 状态就用普通模式、没有 UTP 就关掉 `security` MCP；
   - 用 sudo 装系统文件：Kernel 的系统单元和 AppArmor 配置、bwrap 的 AppArmor 配置、`trc-exec`（并 `setcap cap_sys_ptrace=p`）；
   - `loginctl enable-linger`，`systemctl --user daemon-reload`；单元的 `*.wants` 链接随快照装回，下次登录自动启动；
   - 运行 `tools/requalify-host.py`：代码助手核对本机 python / node / 系统库的哈希，不一致时为这台机器生成一份新的核对清单
     （不改发布目录本身）；并给 `opencode.service` 加一个 drop-in，**每次启动前自动重新核对**——Ubuntu 更新 python3.12 / libc 之后
     服务不会因此拒绝启动；
   - 运行 `tools/setup-capabilities.py`：用随包的源码在这台机器上构建、测试并启用 GIMP、Kdenlive 和媒体工具（约半分钟）。GIMP 和 Kdenlive
     作为你会话里的程序运行，不在工具的沙箱里；运行安装脚本就表示同意这一点；
   - 最后整体校验一遍。
4. **大文件**：超过单个 Release 附件上限的模型（记忆用的 Qwen3-Embedding ONNX 权重约 2 GB）从 Hugging Face 的固定版本下载并核对 sha256
   （[manifest/externals.json](../workstation/manifest/externals.json)）。
5. **key 和登录**：列出还缺什么，在终端里可以直接引导你填（见 [KEYS.md](KEYS.md)）。

装完：

```bash
opencode auth login
```

**注销并重新登录桌面**（让用户服务拿到 DISPLAY），然后给代理浏览器配对一次：

```bash
python3 -I tools/pair-browser.py
```

```bash
python3 -I tools/pair-browser.py --check
```

返回 0 = 已配对且实时验证通过；2 = 文件一致但代理浏览器没在运行，未实时验证。

GIMP、Kdenlive 和媒体工具有没有启用（没启用时会说原因，去掉 `--check` 再运行一次就会补上）：

```bash
python3 -I tools/setup-capabilities.py --check
```

开始用：

```bash
opencode
```

## 3. 选项

```bash
python3 -I tools/install.py -h
```

| 选项 | 作用 |
|---|---|
| `--with gpu-host` | 加上本地大模型档（**只适用于两张 RTX 5070 Ti**，含改显卡电压和 PCIe ACS 的系统脚本） |
| `--only <组件,…>` | 只装某些组件（组件名见 `manifest/components.json`：`core`、`config`、`plugins`、`browser`、`screens`、`memory`、`kernel`、`capabilities`、`services`、`units`） |
| `--start` | 装完立即启动服务 |
| `--skip-system` / `--skip-services` | 不装系统文件 / 不碰 systemd |
| `--packs <目录>` | 用本地已经下载好的包（离线安装） |
| `--verify` | 只校验，不改任何东西 |
| `--rollback` | 撤销一次被中断的安装 |
| `--dry-run` | 只列出会做什么 |
| `--keep-local-model` | 没有 `gpu-host` 也保留本地模型的配置（本地模型由别处转发过来时用） |

退出码：0 成功；1 有问题（列在报告里）；3 因为路径不安全或安装中被改动而停止；75 另一个安装或校验正在进行。

## 4. 换用户名（重定位）

快照取自一台家目录 `/home/frank`、uid 1000 的机器。你可以用任何用户名、任何 uid 安装：

- 先按原样写入并核对每个文件，证明下载完整。
- 快照时标记出的、提到 `/home/frank`、`/run/user/1000`、`user@1000.service` 的文本文件（436 个：单元、配置、发布清单、启动脚本）
  改写成你的路径和 uid。
- 记录了这些文件 sha256 的清单（发布清单、绑定文件）重新封装：写入新的哈希，逐级向上直到不再变化。
- 绝对路径的符号链接指向你的家目录。
- 系统单元里的 `User=` 用 drop-in 换成你的用户名。
- 每个改动的前后哈希记在 `~/.local/state/opencode-setup/host-adjustments.json`，`--verify` 和以后重新安装都认这些改动。

二进制文件里出现的 `/home/frank`（3 个：编译时的源码路径）不改，不影响运行。

## 5. 校验、续装、回滚

```bash
python3 -I tools/install.py --verify
```

- 安装被打断（断电、Ctrl-C）：再运行一次 `./install.sh` 就会续装；或 `python3 -I tools/install.py --rollback` 撤销那次安装
  （删除新建的、放回改名的、恢复改过的权限和时间）。
- 每一步先写进 `~/.local/state/opencode-setup/install-journal.jsonl`。
- 写入不跟随符号链接（目录 fd + `openat2(RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS)` + `renameat2(RENAME_NOREPLACE)`），一次只允许一个安装。

## 6. 没有旧数据时的表现

这是一台新机器，你的会话、记忆、Trace 都从空开始：

| 部分 | 新机器上 |
|---|---|
| OpenCode、插件、MCP、文档、Blender | 正常 |
| GIMP、Kdenlive、媒体工具 | 安装的最后一步在这台机器上构建并启用；分析声音和视频内容还需要 GPU 节点 |
| 记忆 | 正常，从空开始积累 |
| Kernel / SuperTask | 普通模式（`cwk-plain.service`），侧栏和后台任务可用；SuperTask 的规范模式不可用 |
| 代理浏览器 | 配对后可用；站点授权列表是空的 |
| 语音输入、生成式出图 | 需要 GPU 节点 |
| `security` MCP（UTP） | 关闭（不在这套环境里） |
| `github` MCP | 需要 `gh auth login` 和 docker |

## 7. 卸载

用户服务：

```bash
systemctl --user disable --now opencode.service opencode-stack-heal.timer logcap.timer ocsvc-beside.path
```

其余单元同理（列表：`ls ~/.config/systemd/user/*.wants/`）。文件都在 `~/.local/share/opencode-*`、`~/.local/opt/`、`~/.config/opencode`
等位置，清单在 `workstation/manifest/index/*.jsonl.gz`。系统文件见 `workstation/manifest/components.json` 的 `system` 一节。

## 8. 维护者：怎么生成这个快照

在参考机上（需要和参考机相同的家目录）：

```bash
python3 -I tools/closure.py --components <私有快照的 components.json> --out closure.json
```

```bash
python3 -I tools/make_components.py --closure closure.json --private <私有快照的 components.json>
```

```bash
python3 -I tools/snapshot.py --tag stack-YYYYMMDD
```

- `closure.py` 从正在运行的东西出发（启用的用户单元和 drop-in、OpenCode 配置、PATH 上属于这套环境的命令），沿着文本里提到的家目录路径
  走，把每个命中扩到它所在的发布目录，直到不再有新的；注释、Markdown、日志、历史记录和「上一版」引用不跟。
- `make_components.py` 把结果按产品分组，套用 `curation.json` 的手工决定（收窄、丢弃、补充、发布替换）。
- `snapshot.py` 采集：密钥值比对和模式扫描、发布替换与重新封装、重定位标记、闭包检查（每个符号链接目标、配置和单元用到的每个路径
  都必须在快照里），然后打包。

# OpenCode GPU 节点（gpu-node）

本文档说明如何把一台带 NVIDIA 显卡的 Linux 机器装成 OpenCode 的 **GPU 节点**，再让日常使用 OpenCode 的工作站通过 SSH 连上它。所有文件在仓库的 `gpu-node/` 目录下。

- 目标系统：Debian 13 (trixie) 或 Ubuntu 24.04 (noble)，x86_64，一块 NVIDIA 显卡
- 参考机器：Debian 13，Tesla V100-SXM2-16GB，驱动 580.196.07，CUDA 工具链 12.9（本包的源码、锁文件和模型哈希都取自这台机器上正在运行的版本）
- 所有服务都是**用户级** systemd 单元（`systemctl --user`），以安装者本人的身份运行，不需要专用系统账号；只有安装系统软件包和开启 linger 时需要 sudo

---

## 1. 这个节点为 OpenCode 做什么

| 服务 | 单元 | 作用 | 模型 | OpenCode 里谁在用 |
| --- | --- | --- | --- | --- |
| 语音识别 ASR | `opencode-asr.service`（开机常驻） | 把麦克风的 16 kHz PCM 转成文字，流式出部分结果 | Qwen3-ASR-1.7B（fp16，GPU 唯一一档，没有 CPU 兜底）+ Silero VAD | 语音输入插件（voice） |
| 检索与文档解析 RAG | `opencode-rag.service`（开机常驻） | 文本嵌入、重排序、PDF/图片文档解析（版面 + OCR）、词级对齐、转写网关 | Qwen3-Embedding-0.6B、Qwen3-Reranker-0.6B、PP-DocLayoutV3、GLM-OCR（llama.cpp 运行的 f16 GGUF）、Qwen3-ForcedAligner-0.6B | 工程记忆（Memory）的召回与重排、文档读取 |
| 配图 Figures | `opencode-figures-comfy.service`（静态单元，按需启动） | 用 FLUX 3 Klein 生成或编辑一张图片 | FLUX 3 Image Klein int8 + Qwen3-VL-4B int8 文本编码器 + FLUX.2 VAE（在 ComfyUI 里） | figures 插件的 `generate`/编辑 |
| 日志上限 logcap | `logcap.timer` → `logcap.service`（每小时） | 给不会自己轮转的日志设硬上限（目前只有 RAG 的温度 CSV） | 无 | — |

工作原理一句话：两个常驻守护进程各自在 `/run/user/<uid>/` 下开一个 **Unix socket**（目录 0700，socket 0600），不开任何 TCP 端口；工作站用 `ssh -L` 把这两个 socket 转发到本机同名路径；客户端第一帧带上一个随机生成的 bearer token 认证。配图不走转发：工作站直接 `ssh <节点> python3 …/figgen.py`，figgen 在节点上临时拉起 ComfyUI（只监听节点自己的 127.0.0.1:8188），出图后空闲 10 分钟自动停掉。

三个服务共用一块卡，有明确的先后：**语音最优先**（常驻，约 3.4 GiB），检索常驻一小块（上限 3 GiB），文档解析和对齐按需加载，配图只用剩下的显存，并始终给其他服务留出 1.5 GiB。

---

## 2. 硬件与驱动

### 2.1 显存与内存

| 组成 | 显存 | 说明 |
| --- | --- | --- |
| ASR GPU worker | 上限 5,120 MiB，实测常驻约 3.4 GiB | `memory_cap_mib`，模型常驻（`idle_unload_s: 0`） |
| RAG 检索 worker | 上限 3,072 MiB，常驻 | 嵌入 + 重排 |
| RAG 解析 worker | 上限 7,000 MiB，按需 | PP-DocLayoutV3 + llama-server（GLM-OCR f16，2 个槽位，每槽 12,288 token），空闲 10 秒退出 |
| RAG 对齐 worker | 上限 3,072 MiB，按需 | Qwen3-ForcedAligner，空闲 30 秒卸载 |
| ComfyUI（配图） | 剩余部分，始终留 1.5 GiB | 文本编码器（约 4.6 GiB）和图像模型（约 6.1 GiB）轮流进卡，另一个留在内存 |

- **推荐 16 GiB 显存**（参考机器就是 16 GiB）。只装 `asr,rag` 时 12 GiB 可以跑，但文档解析会更常排队。安装器在显存明显不够时会警告。
- **内存建议 32 GB**：ASR 单元 `MemoryMax=8G`，RAG 单元 `MemoryMax=10G`，ComfyUI 出图时要把约 10 GB 的权重放在内存里轮换。
- **磁盘约 50 GiB**：模型约 23 GiB（见第 4 节），三个 Python 虚拟环境各约 7.5 GiB，llama.cpp 源码和构建约 0.5 GiB。

### 2.2 显卡要求

- 计算能力 **7.0 及以上**（Volta、Turing、Ampere、Ada、Hopper）。锁定的 PyTorch 是 `torch==2.14.0+cu126`，自带 CUDA 12.6 运行库（pip 的 `nvidia-*-cu12` 包），所以 **Python 推理只需要驱动，不需要系统 CUDA**。
- **其他显卡**：计算能力 10.x/12.x（Blackwell，例如 RTX 50 系列）不在 cu126 轮子的支持范围内。需要把三个锁文件换成 cu128 的 torch 构建并重新验证，本包没有做这件事，安装器遇到这类卡会警告。
- 多卡机器：用 `--gpu-uuid GPU-…` 指定一块（`nvidia-smi -L` 可以看到 UUID）。三个服务都只用这一块。

### 2.3 驱动

- 驱动版本 **≥ 560** 为宜（参考机 580.196.07）；525–559 只能靠 CUDA 小版本兼容运行，安装器会警告；低于 525 直接拒绝。
- Debian 13：在 `/etc/apt/sources.list.d/` 里给 Debian 源加上 `contrib non-free non-free-firmware`，然后 `sudo apt install nvidia-driver firmware-misc-nonfree`，或使用 NVIDIA 官方仓库的驱动；装好后重启，`nvidia-smi` 能看到卡即可。
- Ubuntu 24.04：`sudo ubuntu-drivers install` 或 `sudo apt install nvidia-driver-580`。

### 2.4 CUDA 工具链（只为编译 llama-server）

文档解析用的 GLM-OCR 跑在 llama.cpp 的 `llama-server` 上，安装器会在本机编译它，需要 `nvcc`：

- 用 **CUDA 12.x**（参考机 12.9.41）。**不要用 CUDA 13**：CUDA 13 已不再支持 Volta（sm_70），V100 编不出来。
- 发行版自带的 `nvidia-cuda-toolkit` 版本偏旧（Debian 13 为 12.4、Ubuntu 24.04 为 12.0），和系统默认 gcc（14 / 13）搭配会编译失败。建议从 NVIDIA 官方 apt 仓库安装 `cuda-toolkit-12-9`，它装在 `/usr/local/cuda`，安装器会自动找到 `/usr/local/cuda/bin/nvcc`。
- 暂时没有 nvcc 也可以先装：`./install.sh --no-build`，此时检索和语音都能用，只有文档解析不可用；装好 nvcc 后再运行一次 `./install.sh` 即可补上。

### 2.5 V100 的温度保护与节流（RAG 配置里的 `guard` / `pacing`）

参考机的 V100 是被动散热的 SXM2 卡，曾在长时间满载后**掉卡**（驱动不再应答）。因此两个守护进程都带一个温度守卫，RAG 还加了功率节流。这些数值在 `~/.config/opencode-rag/config.json` 和 `~/.config/opencode-asr/config.json` 里，可以按自己的卡调整：

- `guard`（ASR 和 RAG 都有）：每 10 秒读一次核心和显存温度，75 °C 以上改为每 2 秒。核心到 **86 °C** 或显存到 **84 °C** 进入 `HOT`：卸载 GPU 模型，请求得到 `GPU_HOT`；降到 **80 / 78 °C** 恢复。`nvidia-smi` 连续两次不应答进入 `LOST`：worker 立刻结束，请求得到 `GPU_LOST`，不会自动重载；连续三次正常应答后才回到 `OK`。守护进程本身从不碰 GPU，所以卡过热或丢失都不会让服务退出、也不会造成重启循环。
- `pacing`（RAG 的批量工作：建索引、解析、评测）：在一个滑动窗口内把**平均功率压在 200 W 以下**（批与批之间插入休息）；连续工作 **240 秒**后强制休息，直到核心回到 **60 °C**。由来：一次事故中卡在核心只有 68 °C、但功率持续 273–294 W 时掉卡，86 °C 的温度阈值根本没触发，所以只看温度不够。每次读数写入 `<prefix>/rag/logs/thermal/service.csv`，由 logcap 把它限制在 32 MiB。
- `margin_mib: 768`：RAG 加载一个 worker 前，要求空闲显存比需求多出 768 MiB。
- `foreign_allowance_mib: 256`：卡上"别人"（不是这两个服务的进程，比如你自己的训练）占用超过 256 MiB 时，RAG 不会去借整张卡，而是排队等待。外来进程永远不会被杀掉或打信号。
- `lease_policy: "never"`：RAG 不会为了大任务向语音守护进程借整张卡（借卡会让语音模型暂时卸载）。

主动散热的消费级显卡一般不需要这么保守，但保留这些默认值没有坏处。

配图脚本 `figgen.py` 自己也有一道温度门：卡温 ≥ 82 °C 时先等它降到 76 °C（最多 90 秒）再出图；另外它在检测到命令行里含有 `TRAINING` 常量（`figgen.py` 里，默认是一个不会匹配的占位名）的 Python 训练进程时拒绝出图——想让出图给你自己的训练任务让路，把它改成那个任务命令行里的一个词。

---

## 3. 安装

### 3.1 准备

1. 一个普通用户账号（任意用户名），能通过 SSH 密钥登录（后面工作站要用）。
2. 驱动已装好，`nvidia-smi` 正常；如需文档解析，再装好 CUDA 12.x 的 `nvcc`（见 2.4）。
3. 配图需要 FLUX 权重，它在 Hugging Face 上是**门控仓库**：登录 Hugging Face，打开 `black-forest-labs/flux-3-image-klein-comfy` 的页面，阅读并接受 FLUX Kommunity License，然后创建一个 read 权限的 token。安装时用环境变量 `HF_TOKEN` 提供，或者先 `hf auth login`（token 存在 `~/.cache/huggingface/token`）。不需要配图就用 `--only asr,rag,logcap`。

### 3.2 运行安装器

```bash
git clone <本仓库> opencode-stack && cd opencode-stack/gpu-node
./install.sh --dry-run          # 先看计划：会做什么、下载什么、写哪些文件，不做任何改动
HF_TOKEN=hf_xxx ./install.sh    # 正式安装（缺系统包时会用 sudo 调 apt）
```

也可以分两步：`sudo ./install.sh --deps-only` 只装系统包，然后以普通用户运行 `./install.sh`。不要以 root 身份做正式安装（安装器会拒绝），因为服务是安装者本人的 user 单元。

安装器做的事（按顺序）：

1. 检查系统版本、`nvidia-smi`（驱动版本、计算能力、显存）、所需工具、磁盘空间。只有一块卡时自动选中，多块卡时要求 `--gpu-uuid`。
2. 用 apt 安装缺少的包：`python3 python3-venv python3-dev git curl ca-certificates libsndfile1`，需要编译时再加 `build-essential cmake pkg-config`。
3. 把 `gpu-node/src/` 里的发布复制成**只读**的发布目录，并建 `current` 符号链接。
4. 按锁文件建三个虚拟环境（先装 `pip==26.3`，再 `pip install -r requirements.lock -c constraints.txt`，索引为 PyPI + `https://download.pytorch.org/whl/cu126`），装完逐项对比 `pip freeze` 和锁文件。
5. 下载模型：断点续传（`curl -C -`，中断后重新运行安装器即可接着下），每个文件都校验 sha256，不符就删除重下并报错。
6. 拉取 llama.cpp `b11988`（commit `abb76ab3…`）并按本机显卡的计算能力编译 `llama-server`；用 RAG 虚拟环境把 GLM-OCR 转成两个 f16 GGUF 文件（见 4.3）。
7. 拉取 ComfyUI `v0.44.0`（commit `2c75dc1b…`），把 FLUX 权重放到 `<prefix>/comfyui/models/flux3/` 并链接进 ComfyUI 的模型目录。
8. 生成 token（只在不存在时生成，`0600`，绝不打印、绝不覆盖）、生成配置（填入 GPU UUID、路径、socket、token 文件）、渲染 systemd 单元。
9. `systemctl --user daemon-reload`，尝试 `loginctl enable-linger`（让服务在没人登录时也运行；被拒绝时会提示你用 sudo 执行），启用并启动 `opencode-asr`、`opencode-rag`、`logcap.timer`。

### 3.3 选项

| 选项 | 作用 |
| --- | --- |
| `--prefix DIR` | 安装前缀，默认 `~/.local/share/opencode-gpu`。想放到大盘上可以用例如 `--prefix /srv/opencode-gpu`（目录需要你有写权限）。前缀在家目录下时，单元里写成 `%h/…` |
| `--only asr,rag,figures,logcap` | 只装其中几项（可逗号分隔或重复给出）。`rag` 依赖同一台机器上的 `asr`（共享显卡调度器、转写网关和对齐用的虚拟环境），单独装 `rag` 会被拒绝 |
| `--no-models` | 不下载、不转换、不检查模型；服务会被启用但不启动 |
| `--check` | 检查一个已有安装，见第 6 节；加 `--fast` 时模型只比对大小不算 sha256 |
| `--dry-run` | 只打印计划，不改动任何文件 |
| `--gpu-uuid GPU-…` | 指定显卡（多卡时必需） |
| `--no-build` | 不编译 llama.cpp（文档解析暂不可用） |
| `--no-venv` | 不建虚拟环境（测试用） |
| `--no-systemd` | 只写单元文件，不调用 systemctl / loginctl（容器里测试用） |
| `--skip-gpu-check` | 配合 `--gpu-uuid`，不调用 nvidia-smi（测试用） |
| `--no-apt` / `--deps-only` | 跳过系统包 / 只装系统包 |

### 3.4 装完之后的布局

```
<prefix>/                                   默认 ~/.local/share/opencode-gpu
  asr/release/asr-node-580533999022/        只读发布；release/current -> 它
  asr/venv/   asr/models/{qwen3-asr-1.7b, qwen3-forced-aligner-0.6b, silero-vad}
  rag/release/rag-node-272eb969727d/        只读发布；release/current -> 它
  rag/venv/   rag/models/{Qwen_Qwen3-Embedding-0.6B, Qwen_Qwen3-Reranker-0.6B,
                          PaddlePaddle_PP-DocLayoutV3_safetensors, zai-org_GLM-OCR, gguf/GLM-OCR}
  rag/build/llama.cpp-b11988/build/bin/llama-server
  rag/logs/thermal/service.csv
  comfyui/ComfyUI  comfyui/venv  comfyui/models/flux3  comfyui/{output,tmp,user}
  comfyui/opencode-figures/releases/0.1.10-a8113c1f4008/figgen.py   current -> 它
~/.config/opencode-asr/config.json          0600
~/.config/opencode-rag/config.json          0600
~/.config/opencode-gpu/gpu.env              CUDA_VISIBLE_DEVICES=<GPU UUID>
~/.config/opencode-gpu/install.json         前缀、组件、socket、token 路径（配对脚本读它）
~/.config/logcap/rules.json
~/.local/state/opencode-asr/{client,scheduler}.token    0600
~/.local/state/opencode-rag/client.token                0600
~/.local/state/opencode-rag/parse/          解析任务的工作目录（0700）
~/.local/share/logcap/current/logcap.py
~/.config/systemd/user/{opencode-asr,opencode-rag,opencode-figures-comfy,logcap}.service, logcap.timer
```

安装器可以重复运行：内容相同的文件不动；内容不同的已有文件先改名为 `<文件名>.bak-<时间戳>` 再写新的；被改动过的发布目录整个改名保留后重新安装；token 只创建不替换。

---

## 4. 模型

完整清单（每个文件的路径、大小、sha256、下载地址）在 `gpu-node/models.json`。sha256 是在参考机上逐个文件计算的；Hugging Face 上的公开仓库已与其 API 返回的 LFS 哈希和 git blob 逐个核对一致。

### 4.1 必需的模型

| 模型 | 服务 | 来源（Hugging Face 仓库 @ 修订） | 大小 | 许可 |
| --- | --- | --- | --- | --- |
| Qwen3-ASR-1.7B | asr | `Qwen/Qwen3-ASR-1.7B-hf` @ `bcd2b5b7` | 3.81 GiB | Apache-2.0 |
| Silero VAD v6.2.3 | asr | GitHub `snakers4/silero-vad` v6.2.3 的 `silero_vad.onnx` | 2.2 MiB | MIT |
| Qwen3-ForcedAligner-0.6B | rag（放在 asr 目录，用 asr 的虚拟环境运行） | `Qwen/Qwen3-ForcedAligner-0.6B-hf` @ `c07281df` | 1.72 GiB | Apache-2.0 |
| Qwen3-Embedding-0.6B | rag | `Qwen/Qwen3-Embedding-0.6B` @ `97b0c614` | 1.12 GiB | Apache-2.0 |
| Qwen3-Reranker-0.6B | rag | `Qwen/Qwen3-Reranker-0.6B` @ `e61197ed` | 1.12 GiB | Apache-2.0 |
| PP-DocLayoutV3 | rag | `PaddlePaddle/PP-DocLayoutV3_safetensors` @ `e4f489dc` | 0.12 GiB | Apache-2.0 |
| GLM-OCR（源权重） | rag | `zai-org/GLM-OCR` @ `2e85a628` | 2.47 GiB | MIT |
| GLM-OCR f16 GGUF + 视觉投影 | rag | 安装时由上一行转换生成 | 2.47 GiB | MIT |
| FLUX 3 Image Klein int8 + Qwen3-VL-4B int8 + FLUX.2 VAE | figures | `black-forest-labs/flux-3-image-klein-comfy` @ `9d36114c`（**门控**） | 10.27 GiB | **FLUX Kommunity License（非商用）** |

合计：asr 3.81 GiB，rag 9.04 GiB（含转换出的 GGUF），figures 10.27 GiB。

### 4.2 FLUX 的许可（请务必读）

FLUX 3 Klein 的权重采用 **FLUX Kommunity License v1.0**：

- 允许**非商业用途**（个人研究、学习、爱好项目，企业在非生产环境里的测试评估等）。
- 只有"合格用户"（本人连同关联方的年营收低于 **500 万美元**）才可以把**生成的图片**用于商业目的，并且要做内容过滤或人工审核，按法律要求标注 AI 生成。
- 权重本身不得用于商业用途；超出许可范围需要向 Black Forest Labs 单独申请商业授权。
- 这个仓库**不分发** FLUX 权重。安装器只是在你接受许可后用你自己的 Hugging Face token 下载，`LICENSE.md` 和 `NOTICE.md` 会一起放在 `<prefix>/comfyui/models/flux3/` 下。
- Hugging Face 对门控仓库不向匿名 API 公开 LFS 哈希，所以 FLUX 三个权重文件的 sha256 来自参考机上的副本（下载时与该仓库自带的文件清单一致）。

不接受这份许可就不要装 figures（`--only asr,rag,logcap`），其余功能不受影响。

### 4.3 GLM-OCR 的 GGUF 是本地转换的

参考机没有使用 `ggml-org/GLM-OCR-GGUF` 上现成的文件，而是用 llama.cpp `b11988` 的 `convert_hf_to_gguf.py` 从 `zai-org/GLM-OCR` 自己转换（文本模型 f16 + 视觉投影 f16）。安装器重复同样的步骤（在 CPU 上做，`CUDA_VISIBLE_DEVICES=` 为空）：

```
python convert_hf_to_gguf.py <prefix>/rag/models/zai-org_GLM-OCR --outtype f16 --outfile GLM-OCR-f16-local.gguf
python convert_hf_to_gguf.py <prefix>/rag/models/zai-org_GLM-OCR --mmproj --outtype f16 --outfile mmproj-GLM-OCR-f16-local.gguf
```

源目录名 `zai-org_GLM-OCR` 会写进 GGUF 的元数据，不要改名。相同的 llama.cpp 提交和相同的源修订**预期**能得到逐字节相同的文件，但这一点没有实际验证过；如果 sha256 和参考机不同，安装器给出警告并继续——模型照样能用，只是解析器身份（parser identity）不同，旧的解析检查点不会被复用。配置里的 `model_versions` 会按实际文件计算。

### 4.4 参考机上有、但不需要的模型

这些没有被线上配置加载，安装器不会下载，`models.json` 的 `optional_not_installed` 里有仓库和修订：FireRedASR2-AED、SenseVoiceSmall、whisper-large-v3、whisper-large-v3-turbo、X-ASR-zh-en（都是语音模型选型时测过的候选）；tessdata_fast 的 eng/chi_sim（已退役的 CPU 词框助手用的）；`ggml-org/GLM-OCR-GGUF` 的现成文件；FLUX 仓库里的 bf16/nvfp4/base 变体、提示词扩写模型和示例工作流。

---

## 5. 连接工作站

### 5.1 协议

| | ASR | RAG |
| --- | --- | --- |
| 节点上的 socket | `/run/user/<uid>/opencode-asr/asr.sock` | `/run/user/<uid>/opencode-rag/rag.sock` |
| 工作站上的 socket（转发后） | `/run/user/<本地uid>/opencode-asr/asr.sock` | `/run/user/<本地uid>/opencode-rag/rag.sock` |
| 帧格式 | 1 字节类型 + 4 字节大端长度 + 负载；`J` 为 UTF-8 JSON，`B` 为二进制（音频 / 文档） | 同左 |
| 认证 | 第一帧 `{"type":"hello","protocol":[1],"token":"…","role":"client"}`，5 秒内必须发出 | 第一帧 `{"type":"hello","protocol":[1],"token":"…","client":{…}}` |
| token 文件（节点） | `~/.local/state/opencode-asr/client.token`；另有 `scheduler.token`（只给节点上的 RAG 守护进程用来协调显卡，**不要**复制到工作站） | `~/.local/state/opencode-rag/client.token` |
| token 文件（工作站） | `~/.local/state/opencode-voice/asr.token` | `~/.local/state/opencode-rag/client.token` |
| 协议文档 | `<prefix>/asr/release/current/PROTOCOL.md` | `<prefix>/rag/release/current/PROTOCOL.md` 和 `API-1.2.md` |

token 是 32 字节随机数的 URL-safe 编码，文件权限必须是 0600（否则守护进程拒绝启动），比较用常数时间；token 错误得到 `UNAUTHORIZED` 并断开连接。守护进程的日志只记数字和 id，不记文本、音频、路径或 token。

配图不使用转发：工作站上的 figures worker 执行 `ssh -o BatchMode=yes <节点> python3 <runner>`，在标准输入写一个 JSON 请求，从标准输出读一个 JSON 结果（PNG 用 base64）。ComfyUI 的 8188 端口只在节点本机的 127.0.0.1 上，不需要也不应该转发。

### 5.2 配对步骤（在工作站上执行）

1. 在 `~/.ssh/config` 里给节点起个别名，并确认可以无交互登录：

   ```
   Host gpu
       HostName <节点的地址>
       User <节点上的用户名>
       IdentityFile ~/.ssh/id_ed25519
       ServerAliveInterval 15
   ```

   `ssh -o BatchMode=yes gpu true` 不报错即可。

2. 运行配对脚本：

   ```bash
   gpu-node/client-links/pair-workstation.sh gpu        # 先看一遍可以加 --dry-run
   ```

   它会：向节点询问运行时目录和安装清单；写 `~/.config/opencode-gpu-link/gpu.env`（`REMOTE_RUNTIME_DIR=…`）；通过 ssh 把两个 client token 复制进上表的工作站路径（0600，不在屏幕上显示）；安装 `opencode-asr-link@.service`、`opencode-rag-link@.service`（及其 drop-in）并启用 `opencode-asr-link@gpu`、`opencode-rag-link@gpu`；如果发现旧的单机版 `opencode-asr-link.service` / `opencode-rag-link.service` 已启用，会先停用它们（它们绑定同一个本地 socket）。

3. 配图：给 OpenCode（例如 `opencode.service` 的环境）设置脚本最后打印的两个变量：

   ```
   OPENCODE_FIGURES_HOST=gpu
   OPENCODE_FIGURES_RUNNER=<节点上的前缀>/comfyui/opencode-figures/current/figgen.py
   ```

### 5.3 链接单元的设计

- 模板实例名就是 ssh 别名（`%I`），单元里没有 IP、主机名或 uid；节点的 `/run/user/<uid>` 从 `~/.config/opencode-gpu-link/<别名>.env` 读取。
- `ssh -N -T -o BatchMode=yes -o ExitOnForwardFailure=yes -o StreamLocalBindUnlink=yes -o StreamLocalBindMask=0177 -L 本地socket:远端socket`：本地 socket 0600、目录 0700；启动前删除残留 socket。
- 每个连接单独转发，所以节点上的守护进程重启时链接不用断；链接断开后 2 秒起按倍数退避重连，最长 60 秒，永不放弃（`StartLimitIntervalSec=0`）。
- `opencode-rag-link@.service.d/preserve-dir.conf` 设置 `RuntimeDirectoryPreserve=yes`：如果某个客户端把 `/run/user/<uid>/opencode-rag` 目录 bind-mount 进容器，链接重启后目录身份不变，容器仍能看到新 socket。
- 同一时间只运行一个实例（所有实例绑定同一个本地路径）。

### 5.4 工作站上的 CPU 嵌入兜底（`opencode-rag-cpu.service`）

参考工作站另外跑着一个 CPU 版的 RAG（属于工作站层，不在本包里），它和 GPU 节点的关系是：

- 它说同一套协议（PROTOCOL.md 1.1 的 `embed` 和 `rerank`），监听工作站本地的 `/run/user/<uid>/opencode-rag-cpu/rag.sock`，有自己的 token。
- **嵌入**在工作站 CPU 上算：同一份 Qwen3-Embedding-0.6B 权重、同一个模型 id，模型身份（权重大小 + 前 1 MiB 哈希 + profile/max_len/dim）和 GPU 节点算出来的完全一致，启动时会核对，所以两边的向量可以混用，索引不会被别的模型的向量污染。
- **重排**转发给 GPU 节点（经 `opencode-rag-link@` 转发过来的 `rag.sock`，用 GPU 节点的 client token）：同一个重排模型在 CPU 上 20 段要 4–8 秒，太慢。
- 工程记忆（Memory）把 `ragSocket` 指向 CPU 这个 socket；文档解析和文档嵌入仍直接用 GPU 节点的 `rag.sock`。
- GPU 节点不在线时：嵌入照常（CPU），重排失败，Memory 不做重排继续工作。不跑这个兜底服务时，把 Memory 的 `ragSocket` 直接指向 GPU 节点转发过来的 `rag.sock` 即可。

### 5.5 工作站上与节点相关、但不属于 GPU 节点的东西

- `opencode-deb-model-link.service`：把工作站本地的模型端口（127.0.0.1:18080）反向转发到节点上，供另一套执行器（Kernel B）使用。GPU 节点的服务不需要它，不属于本包。
- `vision-node-link.service`（已停用）：旧的视觉节点链接（18300 端口），已退役。

---

## 6. 健康检查

```bash
./install.sh --check            # 发布文件、虚拟环境与锁、模型 sha256、配置、token 权限、单元、服务状态、socket 上的认证调用
./install.sh --check --fast     # 模型只比大小，几秒完成
systemctl --user status opencode-asr opencode-rag logcap.timer
nvidia-smi                      # 应看到 ASR worker 和 RAG worker 两个进程
```

手动调一次接口（在节点上）：

```bash
P=~/.local/share/opencode-gpu
cd $P/asr/release/current && $P/asr/venv/bin/python -m asrnode.client \
    --socket $XDG_RUNTIME_DIR/opencode-asr/asr.sock --token-file ~/.local/state/opencode-asr/client.token status
cd $P/rag/release/current && $P/rag/venv/bin/python -m ragnode.client \
    --socket $XDG_RUNTIME_DIR/opencode-rag/rag.sock --token-file ~/.local/state/opencode-rag/client.token embed 你好
echo '{"check": true}' | python3 $P/comfyui/opencode-figures/current/figgen.py   # 配图：卡的状态、能否开工，不启动任何东西
```

在工作站上：`ls -l $XDG_RUNTIME_DIR/opencode-{asr,rag}/` 应看到两个 socket；`systemctl --user status 'opencode-*-link@gpu'`。

## 7. 日志

- 两个守护进程：`journalctl --user -u opencode-asr -f`、`journalctl --user -u opencode-rag -f`，每行一个 JSON 事件（只有数字和 id）。守卫状态变化记为 `guard` 事件（`OK` / `HOT` / `LOST`）。
- 温度与功率：`<prefix>/rag/logs/thermal/service.csv`（时间、核心温度、显存温度、功率、显存占用、状态），由 logcap 限制在 32 MiB。
- logcap：`journalctl --user -u logcap`；规则在 `~/.config/logcap/rules.json`，可以加自己的规则（文件或目录两种，格式见 `logcap.py` 开头的说明）。
- ComfyUI：`journalctl --user -u opencode-figures-comfy`；figgen 出图后会删除 ComfyUI 的输入和输出文件，`<prefix>/comfyui/output` 不会越积越多。
- journald 本身的上限由系统设置（Debian/Ubuntu 默认已有上限）。

## 8. 升级与回滚

- 升级：拉取本仓库的新版本，重新运行 `./install.sh`。新发布装到新的版本目录，`current` 链接切过去，旧版本目录保留；配置有变化时旧配置保留为 `.bak-<时间戳>`；锁文件变化时虚拟环境会按新锁重装；改动过的服务会被重启。
- 回滚：`git checkout` 到旧版本的仓库再运行一次 `./install.sh`；或者手动把 `release/current` 指回旧目录、把 `.bak-` 配置改回原名，然后 `systemctl --user restart opencode-asr opencode-rag`。
- 模型只在 `models.json` 变化时才会重新下载；已校验过的文件靠 `.opencode-gpu-verified.json` 记录跳过，不会每次重算哈希。

## 9. 卸载

在节点上：

```bash
systemctl --user disable --now opencode-asr.service opencode-rag.service logcap.timer
systemctl --user stop opencode-figures-comfy.service 2>/dev/null
rm ~/.config/systemd/user/{opencode-asr,opencode-rag,opencode-figures-comfy,logcap}.service ~/.config/systemd/user/logcap.timer
systemctl --user daemon-reload
rm -rf ~/.local/share/opencode-gpu            # 或你用的 --prefix（含模型，约 50 GiB）
rm -rf ~/.config/opencode-asr ~/.config/opencode-rag ~/.config/opencode-gpu ~/.config/logcap \
       ~/.local/state/opencode-asr ~/.local/state/opencode-rag ~/.local/share/logcap
# 若开启 linger 只是为了这些服务：sudo loginctl disable-linger $USER
```

在工作站上：

```bash
systemctl --user disable --now opencode-asr-link@gpu opencode-rag-link@gpu
rm ~/.config/systemd/user/opencode-{asr,rag}-link@.service
rm -r ~/.config/systemd/user/opencode-rag-link@.service.d ~/.config/opencode-gpu-link
rm ~/.local/state/opencode-voice/asr.token ~/.local/state/opencode-rag/client.token
systemctl --user daemon-reload
```

## 10. 故障排查

| 现象 | 原因与处理 |
| --- | --- |
| 请求返回 `GPU_HOT` | 卡温超过阈值，模型已卸载；降到 80/78 °C 自动恢复。检查散热，必要时在配置里调低 `pacing.power_budget_w` |
| 请求返回 `GPU_LOST` | `nvidia-smi` 不应答。看 `nvidia-smi` 和 `sudo dmesg`（Xid 错误）；卡掉线通常需要重启机器 |
| 工作站上 `UNAUTHORIZED` | 两边 token 不一致（例如节点重装后生成了新 token）：在工作站重新运行 `pair-workstation.sh <别名>` |
| 工作站上没有 socket | `journalctl --user -u 'opencode-rag-link@<别名>'`：多半是 ssh 不能无交互登录，或节点上的服务没起来。节点重启后没人登录时服务不运行，说明 linger 没开：`sudo loginctl enable-linger <用户>` |
| 服务反复失败后停住 | 5 分钟内失败 5 次，systemd 不再重试：`journalctl --user -u opencode-asr -n 50` 找原因，修好后 `systemctl --user reset-failed opencode-asr && systemctl --user start opencode-asr` |
| 守护进程说 token 文件权限不对 | token 文件必须是 0600：`chmod 600 ~/.local/state/opencode-*/*.token` |
| pip 找不到某个版本 | 锁文件是在 Python 3.13.5 上生成的；`tests/check_locks.py` 确认每个固定版本在 3.13 和 3.12 都有 x86_64 轮子（或纯 Python 源码包），但没有在 Ubuntu 24.04 上实际装过一遍。把报错和 `python3 -V` 一起记下 |
| 下载 FLUX 时 401/403 | 没有接受许可或 token 没权限：在模型页接受许可，用 read token 设置 `HF_TOKEN`，重新运行（已下载的部分会续传） |
| `sha256 mismatch` | 下载的文件和记录不符，部分文件已删除；重新运行安装器。反复出现说明上游文件变了，请提 issue |
| GGUF 与参考机不同的警告 | 见 4.3，可以忽略 |
| 编译 llama.cpp 失败 | 确认 `nvcc --version` 是 12.x，并且支持系统的 gcc（见 2.4）；可以先 `--no-build` |
| 配图返回 `BUSY` | 另一张图正在生成，或 ComfyUI 被别的任务占住；稍后再试 |
| 8188 端口被占用 | 旧的常驻单元 `comfyui-flux.service` 还在运行；`opencode-figures-comfy.service` 带有 `Conflicts=comfyui-flux.service`，停用旧单元即可 |
| 多块显卡时报错 | 用 `--gpu-uuid` 指定一块 |

## 11. 已退役的部分（参考机上还在，但不打包）

- `comfyui-flux.service` 和 `comfyui-flux-watchdog.service`：常驻的 ComfyUI 和它的看门狗（API 无应答 180 秒就重启）。已被按需启动、空闲自停的 `opencode-figures-comfy.service` 取代，已禁用。
- `modelgate.service`：给研究任务分配模型槽位的网关（127.0.0.1:18894），已禁用退役。
- 旧的 `flux_generate.py`、`flux_mcp.py` 脚本：被 figures 插件的 `figgen.py` 取代。
- RAG 的 CPU 词框助手（Tesseract，`ragnode/word_geometry.py` 现在直接拒绝）和文档库（doclib）：已移除；词框改走 GPU 解析队列。
- 工作站上的 `vision-node-link.service`：旧视觉节点的链接，已停用。

## 12. 不在本包范围内

参考机上与 OpenCode 无关的服务不打包：paperless 等 homelab 服务、Tailscale 出口节点容器、playit 隧道、fail2ban / nftables 防火墙规则。

## 13. 来源与可复现性

- `gpu-node/src/`：每个线上发布的原样源码（不含虚拟环境、模型、数据、日志和评测输出）。`src/SOURCES.json` 记录每个组件的来源发布、提交号和每个文件的 sha256。仅有的改动是把私有信息（显卡 UUID、家目录路径、人名、本地项目路径）替换成占位符，位置都在注释、文档、示例配置和评测脚本里，服务运行时导入的代码一处未改；原始文件的 sha256 也记录在 `redactions` 里。
- 上游仓库：asr-node（提交 `58053399`）、rag-node（提交 `272eb969`）、figures 插件（提交 `f588bfd3`）都来自维护者的本地仓库，尚未公开；提交号记录在案，便于将来对应。
- `gpu-node/requirements/`：三个虚拟环境的锁文件和约束文件，已与线上虚拟环境的 `pip freeze` 逐项对比，差异见 `requirements/lock-report.json`（只有 pip 本身，以及 RAG 里从 llama.cpp 检出安装的 gguf）。
- 安装器测试：`gpu-node/tests/`。`static.sh` 做 shellcheck、语法、JSON、源码哈希、模板占位符、单元语法和隐私扫描；`docker-test.sh` 在一次性的 `debian:trixie` 容器里（内存上限 8 GiB，结束即删除；也可以传 `ubuntu:24.04` 作参数，两者都已通过）跑 dry-run、系统包安装、以普通用户的真实安装（跳过虚拟环境、模型和编译）、`--check`、幂等性、备份行为、`--only` 依赖关系，并用打包的假语音守护进程验证生成的 socket 和 token；`check_locks.py` 联网核对每个固定版本的轮子是否存在。容器里没有 GPU，所以 **GPU 推理没有在这些测试里验证**。

## 14. 许可

- 本仓库的代码：见仓库根目录的 LICENSE。
- 模型：Qwen3-ASR、Qwen3-ForcedAligner、Qwen3-Embedding、Qwen3-Reranker、PP-DocLayoutV3 为 Apache-2.0；GLM-OCR 为 MIT；Silero VAD 为 MIT；**FLUX 3 Klein 为 FLUX Kommunity License（非商用，门控，见 4.2）**。
- 第三方软件：ComfyUI 为 GPL-3.0，llama.cpp 为 MIT，PyTorch 为 BSD-3-Clause；Python 依赖各自的许可见其包元数据。

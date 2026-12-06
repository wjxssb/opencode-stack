# gpu-node：OpenCode 的 GPU 节点

把一台带 NVIDIA 显卡的 Debian 13 / Ubuntu 24.04 机器装成 OpenCode 的 GPU 节点：语音识别（Qwen3-ASR-1.7B）、检索与文档解析（Qwen3 嵌入/重排、PP-DocLayoutV3、GLM-OCR）、FLUX 3 Klein 配图，以及日志上限。工作站通过 SSH 转发的 Unix socket 使用这些服务。

```bash
./install.sh --dry-run        # 看计划，不改动任何东西
HF_TOKEN=hf_xxx ./install.sh  # 安装（FLUX 是门控模型，需要先在 Hugging Face 接受许可）
./install.sh --check          # 检查安装
client-links/pair-workstation.sh <ssh 别名>   # 在工作站上执行：配对
```

完整说明（硬件要求、温度保护、协议、配对、排错、许可）见 [`../docs/GPU-NODE.md`](../docs/GPU-NODE.md)。

| 路径 | 内容 |
| --- | --- |
| `install.sh`, `lib/gpunode.py` | 安装器（系统包 + 每用户安装、`--check`、`--dry-run`） |
| `src/` | 线上发布的原样源码；`src/SOURCES.json` 记录来源、提交号、每个文件的 sha256 和脱敏改动 |
| `requirements/` | 三个虚拟环境的锁文件与约束；`lock-report.json` 是与线上 `pip freeze` 的对比 |
| `models.json` | 每个模型文件的仓库、修订、大小、sha256、许可、是否门控 |
| `units/`, `config/` | systemd 用户单元和配置的模板（安装时填入前缀、GPU UUID、socket、token 路径） |
| `client-links/` | 工作站侧的链接单元模板（实例名为 ssh 别名）和配对脚本 |
| `tests/` | 静态检查、容器内安装测试、锁文件可安装性检查 |

FLUX 3 Klein 的权重采用 FLUX Kommunity License（非商用），本仓库不分发这些权重。

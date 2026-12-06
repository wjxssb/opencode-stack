---
description: 多模态生产任务（Mission）的状态树：Blender 几何 / V100 图像 / 视频 / 视觉验证 / Trace·Checkpoint·恢复
---

显示多模态生产任务的状态：$ARGUMENTS

1. 若 $ARGUMENTS 给了 workflow id（形如 wf_123），运行 `python3 -B ~/.local/share/opencode-mission/current/mission_view.py <workflow>`；没有给时，向用户要 workflow id。
2. 把输出原样放进代码块展示，然后用两三句话说明：哪一步在运行或失败、失败归因到哪一环（Blender 几何、相机、图像关键帧、视频模型、后处理）、下一步该做什么。
3. 视频一步标有 FIXTURE 时，明确告诉用户那是流程测试，不是真实视频推理。
4. 恢复：若任务中断，`python3 -B ~/.local/share/opencode-mission/current/mission.py resume <workflow>` 续跑；生产工具按幂等键重放，导出从最后完整的一帧继续。不要自己重新提交图像或视频作业。

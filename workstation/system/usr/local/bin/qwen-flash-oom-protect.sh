#!/bin/bash
# Keep the Qwen Flash (Strata) backend out of the kernel OOM killer's first choice: its server and engine run in the
# user unit qwen-flash.service (user manager oom_score_adj 100, which an unprivileged unit cannot lower), so this
# root loop pins every process of that cgroup to -900, as gpu-exclusive-guard did for the retired 27B container.
CG=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/qwen-flash.service/cgroup.procs
while true; do
  if [ -r "$CG" ]; then
    while read -r pid; do
      [ -w "/proc/$pid/oom_score_adj" ] && [ "$(cat /proc/$pid/oom_score_adj 2>/dev/null)" != "-900" ] && echo -900 > /proc/$pid/oom_score_adj 2>/dev/null
    done < "$CG"
  fi
  sleep 10
done

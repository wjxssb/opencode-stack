# Local inference production

Authoritative Gateway: `gateway/scripts/start-gateway`, listening on `127.0.0.1:18080`.
The `local-qwen-auto` OpenCode provider and the `27b-dense` / `flash-next` choices remain in place. The existing selector plugin invokes `/switch`; model-bearing inference requests use the same admission path.

NVIDIA is the startup default. Its existing frozen files, snapshot and `rollback/current` are unchanged. Flash starts only after a live Gateway supplies a fresh start intent, and its supervisor must acquire the existing `/home/frank/nvidia-dense-runtime/state/gpu.lock` before launching the server. Flash is a static service, with no boot enable link. It stops when the Gateway stops; restarting `nvidia-inference.target` brings the default NVIDIA endpoint back.

The Flash unit also requires `ConditionPathExists` for the start intent. A systemd restart propagated from its Gateway dependency therefore skips Flash when no fresh selection exists, leaving it inactive rather than attempting an unauthorized start and leaving a failed unit.

Flash status: **ENABLED_WITH_ACCEPTED_NUMERICAL_RISK**. See `flash/ACCEPTED_RISK.json` and the explicit user authorization it references. Historical segmented 16K/32K internal numerical differences remain unresolved; no model or kernel fix is claimed. Configuration, model references and SHA256 values are in `flash/profile.json`, `flash/configuration-audit.json` and `flash/inventory.json`.

All Flash libraries, models, writable caches and run output must remain on the WD filesystem. Model and Vision projector symlink targets under the WD recovery archive are protected production dependencies listed in the inventory. Do not delete those referenced model files. Each startup checks physical paths, runtime hashes, model size/mtime against the sealed inventory and the ELF loader; the supervisor checks live process mappings. Changed model files require a deliberate full rehash and new inventory.

Only one GPU backend owns the lease. The Gateway drains requests, stops the old service, verifies release, starts the selected service and verifies its served model ID before forwarding. A Flash startup failure is cleaned up and restores NVIDIA; desired state changes back to NVIDIA, preventing an automatic loop into the failed Flash start. Automatic runtime recovery continues after cooldown; a burst allows three attempts per five minutes, with failed attempts backing off from 30 to 300 seconds. The independent local-gpu-recovery service monitors transient GPU loss and hung backends, performs exact owned cleanup, and attempts a driver-requested reset only after acquiring the sole GPU lease with no remaining compute owner. Fresh CUDA/P2P checks and a 60-second idle interval precede readmission; Xid8 also waits 30 seconds and preserves its original incident. Only an explicit Reboot action / Xid154 Node Reboot latches this boot. Unsupported reset or a device that does not return remains visible as RETRY_WAIT; software recovery is not guaranteed for every physical fault. See recovery/README.md. The NVIDIA launcher wrapper extends host recovery admission only; its frozen 159 files and GPU payload remain unchanged.

Normal controls:

- Use the existing OpenCode model selector, or POST a model ID to `http://127.0.0.1:18080/switch`.
- `systemctl --user restart nvidia-inference.target` performs the service-level startup/default check.
- Do not enable Flash independently at boot or manually bypass its start-intent / lease gates.
- Do not change NVIDIA `rollback/current` to switch models.

The integration evidence lives in `/home/frank/dual-model-production-20260914`. Historical correctness closeouts remain separate and immutable. The final snapshot is `snapshots/flash-next-known-good-20260914` after integration acceptance completes.

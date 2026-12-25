// The fake speech recognition daemon of asr-node for the tests (python3 -m asrnode.fake: the whole protocol, scripted
// text, no model), each on its own socket and token in a temporary directory.
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import type { Endpoint } from "../client"

// Use the matching protocol fixture from this source distribution, including --speech.
const sibling = join(import.meta.dir, "..", "..", "..")
export const ASR_NODE = process.env.ASR_NODE ?? [join(sibling, "v100-unified-asr-node"), join(sibling, "asr-node")]
  .find(dir => existsSync(join(dir, "asrnode", "fake.py")))


export type Fake = Endpoint & { dir: string; stop(): void; /** Gone at once, as a lost link: its files stay. */ kill(): void }

export async function fake(args: string[] = [], script?: { final: string; draft?: string }[]): Promise<Fake> {
  if (!ASR_NODE) throw new Error("set ASR_NODE to the asr-node source with the speech fixture")
  const dir = mkdtempSync(join(tmpdir(), "voice-asr-"))
  const socket = join(dir, "asr.sock"), tokenFile = join(dir, "token")
  if (script) writeFileSync(join(dir, "script.json"), JSON.stringify({ segments: script }))
  const child = Bun.spawn(["python3", "-B", "-m", "asrnode.fake", "--socket", socket, "--token-file", tokenFile, "--new-token",
    ...(script ? ["--script", join(dir, "script.json")] : []), ...args], { cwd: ASR_NODE, stdout: "ignore", stderr: "ignore" })
  const end = Date.now() + 10_000
  while (!existsSync(socket)) {
    if (Date.now() > end || child.exitCode !== null) throw new Error("the fake daemon did not start")
    await Bun.sleep(20)
  }
  return { socket, tokenFile, dir, stop: () => { child.kill(); rmSync(dir, { recursive: true, force: true }) }, kill: () => { child.kill("SIGKILL") } }
}

/** What the fake's built-in script says, segment by segment (asrnode/fake.py DEFAULT_SCRIPT). */
export const SCRIPT = [
  "把 media-analysis 的模型换到 Debian 的 V100 上，",
  "然后给 OpenCode 加上语音输入。",
  "先跑一遍 checkpoint，再看 trace 里的 reviewer 结果。",
  "tmux 里的 Blender MCP 还连着吗？",
]

/** A weaker model's version of the same sentences, for a local daemon: the replacement by the strong one shows. */
export const WEAK = [
  { final: "把 media analysis 的模型换到 debian 的 v100 上" },
  { final: "然后给 open code 加上语音输入" },
  { final: "先跑一遍 check point 再看 trace 里的 reviewer 结果" },
  { final: "t mux 里的 blender mcp 还连着吗" },
]

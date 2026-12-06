// Install the BrowserSkill extension into the isolated managed Chrome profile. No TCP debug port; the user's own
// Chrome profiles are never opened.
// usage: node install_isolated_extension.mjs <chrome> <user-data-dir> <profile> <extension-dir> <expected-id> <mode>
//   mode "gui":    on the private display in $DISPLAY (run under install_isolated_extension_gui.py), Developer mode ->
//                  Load unpacked, which Chrome records persistently in the profile
//   mode "verify": headless, check that the installed extension starts without being loaded again
import { spawn, execFileSync } from "node:child_process"

const [chrome, root, profile, extension, expected, mode] = process.argv.slice(2)
const gui = mode === "gui"
const args = [
  ...(gui ? [] : ["--headless=new"]), "--no-first-run", "--no-default-browser-check", "--mute-audio",
  "--password-store=basic", "--remote-debugging-pipe", `--user-data-dir=${root}`, `--profile-directory=${profile}`,
  gui ? "chrome://extensions" : "about:blank",
]
const env = { ...process.env, LANGUAGE: "en", LANG: "C.UTF-8" }
if (!gui) { delete env.DISPLAY; delete env.WAYLAND_DISPLAY }
const child = spawn(chrome, args, { env, stdio: ["ignore", "ignore", process.env.CHROME_STDERR ? "inherit" : "ignore", "pipe", "pipe"] })
child.stdio[3].on("error", () => {})
child.stdio[4].on("error", () => {})
let seq = 0, buffer = ""
const pending = new Map()
child.stdio[4].on("data", (chunk) => {
  buffer += chunk.toString()
  for (let end; (end = buffer.indexOf("\0")) >= 0; ) {
    const message = JSON.parse(buffer.slice(0, end))
    buffer = buffer.slice(end + 1)
    if (message.id && pending.has(message.id)) { pending.get(message.id)(message); pending.delete(message.id) }
  }
})
const call = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
  const id = ++seq
  const timer = setTimeout(() => reject(new Error(`${method} timed out`)), 20000)
  pending.set(id, (m) => { clearTimeout(timer); m.error ? reject(new Error(`${method}: ${m.error.message}`)) : resolve(m.result) })
  child.stdio[3].write(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }) + "\0")
})
const wait = (ms) => new Promise((r) => setTimeout(r, ms))
const xdotool = (...a) => { try { return execFileSync("/usr/bin/xdotool", a, { env, encoding: "utf8", timeout: 30000 }).trim() } catch { return "" } }
const targetsOf = async (pred) => (await call("Target.getTargets")).targetInfos.find(pred)
let result
try {
  await wait(2000)
  if (gui) {
    // Chrome may open its New Tab page instead of the URL argument; navigate whichever page it opened.
    let page
    for (let i = 0; i < 100 && !page; i++) { page = await targetsOf((t) => t.type === "page"); if (!page) await wait(200) }
    if (!page) throw new Error("no page target")
    const sid = (await call("Target.attachToTarget", { targetId: page.targetId, flatten: true })).sessionId
    if (!page.url.startsWith("chrome://extensions")) { await call("Page.enable", {}, sid); await call("Page.navigate", { url: "chrome://extensions" }, sid); await wait(2500) }
    const js = (expression) => call("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true }, sid)
    await wait(1500)
    await js("chrome.developerPrivate.updateProfileConfiguration({inDeveloperMode:true})")
    await call("Runtime.evaluate", { expression: "window.__load=chrome.developerPrivate.loadUnpacked({failQuietly:true}).then(()=>'ok',e=>String(e))", userGesture: true }, sid)
    let dialog = ""
    for (let i = 0; i < 60 && !dialog; i++) { dialog = xdotool("search", "--onlyvisible", "--name", "Select").split("\n").filter(Boolean).at(-1) ?? ""; if (!dialog) await wait(500) }
    if (!dialog) {
      const windows = xdotool("search", "--onlyvisible", "--name", ".").split("\n").filter(Boolean).map((w) => xdotool("getwindowname", w))
      const state = (await js("Promise.race([window.__load,new Promise(r=>setTimeout(()=>r('pending'),250))])")).result.value
      throw new Error("folder chooser did not open; windows: " + JSON.stringify(windows) + " load: " + state)
    }
    xdotool("windowactivate", "--sync", dialog)
    xdotool("key", "ctrl+l")
    await wait(500)
    // In a select-folder chooser, a typed folder path plus Return selects that folder; Alt+S is its Select button.
    // The location entry's completion popup takes Return, so confirm with the dialog's own bottom-right Open button.
    xdotool("type", "--delay", "15", extension + "/")
    await wait(1200)
    const geometry = Object.fromEntries(xdotool("getwindowgeometry", "--shell", dialog).split("\n").map((l) => l.split("=")).map(([k, v]) => [k, Number(v)]))
    // First Open enters the typed folder, the second selects it (GTK select-folder behaviour); absolute coordinates.
    for (let i = 0; i < 2 && xdotool("search", "--onlyvisible", "--name", "Select"); i++) {
      xdotool("mousemove", String(geometry.X + geometry.WIDTH - 50), String(geometry.Y + geometry.HEIGHT - 29))
      await wait(300)
      xdotool("click", "1")
      await wait(2000)
    }
    let load = "pending"
    for (let i = 0; i < 40 && load === "pending"; i++) {
      load = (await js("Promise.race([window.__load,new Promise(r=>setTimeout(()=>r('pending'),250))])")).result.value
      if (load === "pending") await wait(500)
    }
    if (process.env.SHOT) try { execFileSync("/usr/bin/xwd", ["-root", "-silent", "-out", process.env.SHOT], { env, timeout: 20000 }) } catch {}
    const info = (await js(`chrome.developerPrivate.getExtensionInfo('${expected}').then(i=>({id:i.id,state:i.state,location:i.location}),e=>String(e))`)).result.value
    result = { status: info?.id === expected && info?.state === "ENABLED" ? "INSTALLED_PERSISTENT" : "NOT_INSTALLED", load, info }
  } else {
    let worker
    for (let i = 0; i < 100 && !worker; i++) {
      worker = await targetsOf((t) => t.type === "service_worker" && t.url.startsWith(`chrome-extension://${expected}/`))
      if (!worker) await wait(100)
    }
    result = { status: worker ? "VERIFIED_PERSISTED" : "NOT_PERSISTED", worker: worker?.url }
  }
} finally {
  child.kill("SIGTERM")
  await new Promise((r) => { const t = setTimeout(r, 8000); child.once("exit", () => { clearTimeout(t); r() }) })
  if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL")
}
console.log(JSON.stringify(result))
process.exit(result?.status === "INSTALLED_PERSISTENT" || result?.status === "VERIFIED_PERSISTED" ? 0 : 1)

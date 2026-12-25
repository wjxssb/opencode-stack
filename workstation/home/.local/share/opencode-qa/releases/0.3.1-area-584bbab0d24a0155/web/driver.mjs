// scene_audit driver: one visible Chrome on the agent's display, a fake clock, the probe injected first.
// Input: JSON on stdin. Output: JSON on stdout; pictures written to out_dir.
//   {url | file, out_dir, viewport:[w,h], dpr, times_ms:[...], seek_js?, wait_ms, settle_ms,
//    three:{views, pairs, allow, clearance, group_depth, exclude, closeups, budget_ms} | false,
//    svg:{selector, step, max_elements} | false, display, xauthority, chrome}
import { chromium } from 'playwright-core'
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const input = JSON.parse(fs.readFileSync(0, 'utf8'))
const out = input.out_dir
fs.mkdirSync(out, { recursive: true })
const log = []
const note = (s) => log.push(s)

const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp', '.glb': 'model/gltf-binary', '.gltf': 'model/gltf+json', '.wasm': 'application/wasm', '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.mp4': 'video/mp4', '.woff2': 'font/woff2' }
let server = null
let url = input.url
if (input.file) {
  // serve the file's folder (read-only, loopback, this run only): ES modules and fetch need http
  const root = path.resolve(input.serve_root || path.dirname(input.file))
  const realRoot = fs.realpathSync(root)
  server = http.createServer((req, res) => {
    let p
    try { p = path.resolve(root, '.' + decodeURIComponent(new URL(req.url, 'http://x').pathname)) } catch { res.writeHead(400).end(); return }
    // inside the served folder only: no sibling folder by prefix, no way out through a symbolic link (2026-12-06 review)
    const inside = (base, q) => { const rel = path.relative(base, q); return rel === '' || (rel !== '..' && !rel.startsWith('..' + path.sep) && !path.isAbsolute(rel)) }
    if (fs.existsSync(p) && fs.statSync(p).isDirectory()) p = path.join(p, 'index.html')
    let real
    try { real = fs.realpathSync(p) } catch { real = p }
    // the file that is read, after links, must be inside the served folder
    if (!inside(root, p) || !inside(realRoot, real)) { res.writeHead(403).end(); return }
    fs.readFile(p, (err, data) => {
      if (err) { res.writeHead(404).end(); return }
      res.writeHead(200, { 'content-type': MIME[path.extname(p).toLowerCase()] || 'application/octet-stream', 'cache-control': 'no-store' }).end(data)
    })
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  url = `http://127.0.0.1:${server.address().port}/${path.relative(root, path.resolve(input.file)).split(path.sep).map(encodeURIComponent).join('/')}`
}

const [vw, vh] = input.viewport || [1280, 720]
const browser = await chromium.launch({
  executablePath: input.chrome || '/usr/bin/google-chrome-stable',
  headless: false, // a visible window on the agent's own display (no headless programs on this host)
  env: { ...process.env, DISPLAY: input.display || ':418', ...(input.xauthority ? { XAUTHORITY: input.xauthority } : {}) },
  args: ['--no-first-run', '--no-default-browser-check', '--disable-extensions', `--window-size=${vw + 20},${vh + 140}`, '--window-position=30,30', '--class=opencode-qa-scene'],
})
const result = { url, times: [], errors: [], log }
try {
  const ctx = await browser.newContext({ viewport: { width: vw, height: vh }, deviceScaleFactor: input.dpr || 1 })
  await ctx.addInitScript({ path: path.join(here, 'probe.js') })
  const page = await ctx.newPage()
  page.on('pageerror', (e) => result.errors.push('page error: ' + e.message))
  page.on('console', (m) => { if (m.type() === 'error') result.errors.push('console: ' + m.text().slice(0, 300)) })
  await page.clock.install({ time: 0 })
  await page.goto(url, { waitUntil: 'load', timeout: 60000 })
  // let start-up code run on the fake clock (timers, first frames), and real time for module loads and textures
  await page.waitForTimeout(input.settle_ms ?? 800)
  await page.clock.runFor(input.wait_ms ?? 100)
  let now = input.wait_ms ?? 100
  result.three_present = await page.evaluate(() => window.__qa ? { scenes: window.__qa.scenes(), renderers: window.__qa.renderers() } : null)
  const times = [...new Set((input.times_ms || [0]).map(Number))].sort((a, b) => a - b)
  for (const t of times) {
    const target = (input.wait_ms ?? 100) + t
    if (input.seek_js) {
      await page.evaluate(([code, sec]) => { (0, eval)(`(t) => { ${code} }`)(sec) }, [input.seek_js, t / 1000])
      await page.clock.runFor(34)
    } else if (target > now) {
      await page.clock.runFor(target - now)
      now = target
    }
    // CSS and Web Animations are not on the fake clock: put them at the same time
    await page.evaluate((ms) => { for (const a of document.getAnimations()) { try { a.pause(); a.currentTime = ms } catch {} } }, t)
    const row = { t_ms: t }
    const shot = path.join(out, `page-t${String(t).padStart(6, '0')}.png`)
    await page.screenshot({ path: shot })
    row.page = shot
    if (input.three !== false && result.three_present?.scenes) {
      const o = input.three || {}
      row.audit = await page.evaluate((opts) => window.__qa.audit(opts), o)
      if (o.views !== false) {
        const v = await page.evaluate((opts) => window.__qa.views(opts), { views: o.views, exclude: o.exclude, distance_factor: o.distance_factor, focus: o.focus })
        if (v.views) {
          row.views = v.views.map((x) => { const f = path.join(out, `view-t${String(t).padStart(6, '0')}-${x.view.replace(/[^a-z0-9_.,-]/gi, '_')}.png`); fs.writeFileSync(f, Buffer.from(x.png.split(',')[1], 'base64')); return { view: x.view, png: f } })
        } else row.views_error = v
      }
      // close-ups at targets the caller ranked (second pass: same page, same fake time)
      row.closeups = []
      for (const c of (input.closeups || []).filter((c) => c.t_ms === t)) {
        const v = await page.evaluate((opts) => window.__qa.views(opts), { views: c.views || ['front', 'right', 'top', 'three_quarter'], target: c.centre, radius: c.radius, exclude: o.exclude })
        if (v.views) row.closeups.push({ id: c.id, a: c.a, b: c.b, centre: c.centre, pngs: v.views.map((x) => { const f = path.join(out, `closeup-${c.id}-t${String(t).padStart(6, '0')}-${x.view}.png`); fs.writeFileSync(f, Buffer.from(x.png.split(',')[1], 'base64')); return { view: x.view, png: f } }) })
      }
    }
    if (input.layout !== false) {
      const l = await page.evaluate((opts) => window.__qa ? window.__qa.layoutAudit(opts) : { error: 'the probe did not load on this page' }, input.layout || {})
      if (l && (l.texts !== undefined || l.error)) row.layout = l
    }
    if (input.svg !== false) {
      const s = await page.evaluate((opts) => window.__qa ? window.__qa.svgAudit(opts) : {}, input.svg || {})
      if (s.elements) row.svg = s
    }
    result.times.push(row)
  }
} catch (e) {
  result.fatal = String(e && e.stack || e).slice(0, 2000)
} finally {
  await browser.close().catch(() => {})
  if (server) server.close()
}
process.stdout.write(JSON.stringify(result))

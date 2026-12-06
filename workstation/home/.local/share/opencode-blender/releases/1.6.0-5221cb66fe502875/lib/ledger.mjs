// Evidence ledger: one JSONL line per Blender operation (never injected into the model wholesale), plus the full
// logs and the frames it references, content-addressed. Used for debugging, memory, handoff and recovery; the
// model gets a compact summary and can fetch a log by ref (blender_lookup kind:"log").
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createHash } from 'node:crypto'

export function defaultLedgerRoot() {
  return process.env.OBB_LEDGER_ROOT || path.join(process.env.XDG_DATA_HOME || path.join(os.homedir(), '.local/share'), 'opencode-blender')
}

const safe = (s) => String(s || 'nosession').replace(/[^A-Za-z0-9_.-]/g, '_').slice(0, 120)

export class Ledger {
  constructor({ root = defaultLedgerRoot(), frameKeep = 4000, frameBytes = 1536 * 1024 * 1024 } = {}) {
    this.root = root
    this.frameKeep = frameKeep
    this.frameBytes = frameBytes
    for (const d of ['ledger', 'frames', 'logs']) fs.mkdirSync(path.join(root, d), { recursive: true, mode: 0o700 })
    this.writes = 0
  }

  file(sessionID) {
    return path.join(this.root, 'ledger', `${safe(sessionID)}.jsonl`)
  }

  append(sessionID, row) {
    const line = JSON.stringify({ t: new Date().toISOString(), session: sessionID, ...row }) + '\n'
    fs.appendFileSync(this.file(sessionID), line, { mode: 0o600 })
    this.writes++
  }

  read(sessionID, { limit = 50 } = {}) {
    try {
      const lines = fs.readFileSync(this.file(sessionID), 'utf8').trim().split('\n').filter(Boolean)
      return lines.slice(-limit).map((l) => JSON.parse(l))
    } catch {
      return []
    }
  }

  saveLog(text) {
    if (!text) return null
    const sha = createHash('sha256').update(text).digest('hex').slice(0, 16)
    const p = path.join(this.root, 'logs', `${sha}.txt`)
    if (!fs.existsSync(p)) fs.writeFileSync(p, text, { mode: 0o600 })
    return `log:${sha}`
  }

  readLog(ref) {
    const m = /^log:([0-9a-f]{16})$/.exec(String(ref || ''))
    if (!m) return null
    try {
      return fs.readFileSync(path.join(this.root, 'logs', `${m[1]}.txt`), 'utf8')
    } catch {
      return null
    }
  }

  /** The ledger row of one edit transaction (any session; newest ledger files first), or null. */
  findTxn(txn) {
    if (!txn) return null
    const dir = path.join(this.root, 'ledger')
    let files
    try {
      files = fs.readdirSync(dir).map((f) => ({ p: path.join(dir, f), t: fs.statSync(path.join(dir, f)).mtimeMs })).sort((a, b) => b.t - a.t).slice(0, 40)
    } catch {
      return null
    }
    for (const f of files) {
      let text
      try { text = fs.readFileSync(f.p, 'utf8') } catch { continue }
      if (!text.includes(txn)) continue
      let hit = null
      for (const line of text.split('\n')) {
        if (!line.includes(txn)) continue
        try {
          const row = JSON.parse(line)
          if (row.txn === txn && (row.tool === 'blender_edit' || row.tool === 'blender_history')) hit = row
        } catch {}
      }
      if (hit) return hit
    }
    return null
  }

  readFrame(sha256) {
    if (!/^[0-9a-f]{64}$/.test(String(sha256 || ''))) return null
    for (const ext of ['png', 'jpg']) {
      try {
        return fs.readFileSync(path.join(this.root, 'frames', `${sha256}.${ext}`))
      } catch {}
    }
    return null
  }

  saveFrame(png, sha256, ext = 'png') {
    const p = path.join(this.root, 'frames', `${sha256}.${ext}`)
    if (!fs.existsSync(p)) {
      fs.writeFileSync(p, png, { mode: 0o600 })
      if (++this.writes % 50 === 0) this.prune()
    }
    return p
  }

  prune() {
    const dir = path.join(this.root, 'frames')
    const files = fs.readdirSync(dir).map((f) => {
      const p = path.join(dir, f)
      const st = fs.statSync(p)
      return { p, t: st.mtimeMs, size: st.size }
    }).sort((a, b) => b.t - a.t)
    let bytes = 0
    files.forEach((f, i) => {
      bytes += f.size
      if (i >= this.frameKeep || bytes > this.frameBytes) fs.rmSync(f.p, { force: true })
    })
  }
}

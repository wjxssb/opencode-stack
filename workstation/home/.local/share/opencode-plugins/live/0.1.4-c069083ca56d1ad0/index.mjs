// opencode-live: the agent's side of Live Mode. The Media Gateway holds a Live session's sources, measurements and
// voice; this plugin joins it to the OpenCode session it belongs to, so the agent itself works from the live stream:
//
//   - every model request of a session with Live on carries the current Live state (runtime frame "opencode-live"):
//     sources and freshness, whether the person is speaking, what the computer's sound said, measured changes and
//     V100 answers since the last request. The agent sees changes while it is still answering.
//   - the person's speech (a final transcript from the microphone, not the agent's own voice heard back) becomes the
//     person's message, with the live frame at the moment they stopped speaking: no resending of pictures or text.
//     It is delivered as a steer: a running turn hears it at its next step, an idle session takes it as its next input.
//   - a change the agent asked to watch for (live tool, action watch), or a V100 answer about one, wakes an idle
//     session with a host message marked [Live] (proactive guidance), rate-limited, never over the person's speech.
//   - when the person talks with it, the agent's answer is spoken as it streams (sentence by sentence through the
//     gateway's TTS); the person speaking over it stops the voice, and stops the turn if it was only talking.
//   - the live tool: look (the newest picture, refused when stale), watch (set what matters for the task, with a
//     reminder when nothing happens), recent (the measured events), frame (a kept frame by number).
//
// Hearing, speaking and turns are separate processes joined by events: application-level duplex, said as such.
import fs from "node:fs"
import { randomUUID } from "node:crypto"
import os from "node:os"
import path from "node:path"
import { RULES, ENDED, speechFrame, endHush, endedBy, Generations, isSpeech, isUnheard, busyLedger, damagedLedger, leased, liveOf, OVER, laterRun, holdProactive, liveOn, Pending, Recent, SpeechLedger, ToolCalls, utteranceKey, answerSentences, bargeStopsTurn, proactiveReady, replayKept, spokenLanguage, stalled, SOURCE, Speaker, compactEvent, frameValue, jsonValue, observationText, pickVisual } from "./live.mjs"

/** This bridge's run: its own answers are named by it, so that they are never another run's (Codex round 32). */
const BRIDGE_LIFE = randomUUID()
/** A bound that is never reached in use: what is kept is retired when its turn ends (Codex round 33: an LRU of 50 forgot the
 * failure of an answer still being spoken). */
const UNSAID_KEPT = 1000
/** Answers one of whose sentences was not spoken, until their turn has ended (Codex rounds 32 and 33). */
const unsaid = (s) => (s.unsaid ??= new Set())
const markUnsaid = (s, answer) => {
  const set = unsaid(s)
  set.delete(answer)
  set.add(answer)
  while (set.size > UNSAID_KEPT) set.delete(set.values().next().value)
}

/** How long a sentence waits while another process speaks for the agent: the gateway lets it once that one's voice has ended
 * and it said nothing for OWNER_S (10 s), or its voice has gone on for VOICE_STUCK_S (120 s). */
const SAY_WAIT_S = 135
const STATE = process.env.OPENCODE_LIVE_STATE || path.join(os.homedir(), ".local/state/opencode-live")
const LOG = path.join(STATE, "bridge.log")
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const now = () => Date.now() / 1000
const expand = (p) => (p && p.startsWith("~/") ? path.join(os.homedir(), p.slice(2)) : p)

function log(event, fields = {}) {
  try {
    fs.mkdirSync(STATE, { recursive: true, mode: 0o700 })
    const size = fs.existsSync(LOG) ? fs.statSync(LOG).size : 0
    if (size > 4 * 1024 * 1024) fs.renameSync(LOG, LOG + ".1")
    fs.appendFileSync(LOG, JSON.stringify({ at: new Date().toISOString(), event, ...fields }) + "\n", { mode: 0o600 })
  } catch {}
}

const PROACTIVE_GAP_S = 8
const LOOK_MAX_AGE_S = 2.5
const NOT_YET = { zh: "这句话还没送到 agent，正在重试：", en: "This has not reached the agent yet, trying again: " }
const UNWRITTEN = { zh: "你说的话现在记不下来，可能还没送到 agent；恢复后会接着送。", en: "What you say cannot be written down now and may not have reached the agent; it goes on once it can." }
const LOST = { zh: "记录你说的话的文件坏了，已换新的。刚才没得到回应的话请再说一遍。", en: "The file that kept what you said was damaged and has been replaced. Please repeat anything that got no answer." }
const VOICE_LOST = { zh: "另一个 OpenCode 窗口正在替 agent 说话，这次的回答没有读出来，请看文字。", en: "Another OpenCode window speaks for the agent: this answer was not read out; it is in the text." }
const VOICE_FAILED = { zh: "这次的回答没有读出来（语音现在不可用），请看文字。", en: "This answer was not read out (the voice is not available now); it is in the text." }
const SAY_AGAIN = { zh: "刚才那句我没听全，请再说一遍。", en: "I missed part of that. Please say it again." }

// Persist measurements and known codes only. A rejected capture never reached V100.
function captureDiagnostics(av) {
  const reasons = ["NO_FRAMES", "VIDEO_START", "VIDEO_END", "VIDEO_GAP", "BAD_CLOCK", "AUDIO_DRIFT"]
  const sync = {}
  for (const key of ["frameCount", "startGapMs", "endGapMs", "maxGapMs", "audioDeltaMs", "maxTransportMs"]) {
    const value = av.sync?.[key]
    if (Number.isSafeInteger(value) && value >= 0 && value <= 60000) sync[key] = value
  }
  return {
    by: av.job_id || av.state === "COMPLETED" ? "v100" : "gateway",
    ...(["UNSYNCED", "CLIP"].includes(av.state) && reasons.includes(av.reason) ? { reason: av.reason } : {}),
    ...(Object.keys(sync).length ? { sync } : {}),
    ...(av.state === "CLIP" && av.job_id && Number.isSafeInteger(av.portion?.startMs) &&
        Number.isSafeInteger(av.portion.endMs) && av.portion.startMs >= 0 &&
        av.portion.endMs - av.portion.startMs >= 500 && av.portion.endMs <= 60000
      ? { portion: { startMs: av.portion.startMs, endMs: av.portion.endMs } } : {}),
  }
}

export default {
  id: "opencode-live",
  async setup(ctx) {
    const opts = ctx.options ?? {}
    const base = String(opts.gateway ?? process.env.OPENCODE_LIVE_GATEWAY ?? "http://127.0.0.1:18470").replace(/\/$/, "")
    const tokenFile = expand(opts.tokenFile ?? process.env.OPENCODE_LIVE_TOKEN_FILE ?? "~/.local/state/opencode-media/gateway.token")
    const speak = opts.speak !== false
    let token
    const readToken = () => {
      try {
        const st = fs.statSync(tokenFile)
        if (st.mode & 0o077) throw new Error("the gateway token file is readable by others")
        token = fs.readFileSync(tokenFile, "utf8").trim()
      } catch (error) {
        token = undefined
        log("token_unreadable", { error: String(error?.message ?? error).slice(0, 120) })
      }
      return token
    }
    readToken()

    const call = async (method, p, body, { raw = false, timeout = 8000 } = {}) => {
      const ac = new AbortController()
      const timer = setTimeout(() => ac.abort(), timeout)
      try {
        const res = await fetch(base + p, {
          method,
          signal: ac.signal,
          headers: { Authorization: `Bearer ${token ?? readToken() ?? ""}`, ...(body ? { "Content-Type": "application/json" } : {}) },
          body: body ? JSON.stringify(body) : undefined,
        })
        if (res.status === 401) readToken()
        if (raw) return res
        const data = await res.json().catch(() => ({}))
        if (!res.ok) {
          const err = new Error(data?.error?.message ?? `gateway ${res.status}`)
          err.code = data?.error?.code ?? String(res.status)
          err.status = res.status
          throw err
        }
        return data
      } finally {
        clearTimeout(timer)
      }
    }
    // `run`: the run of Live (gateway: Live.begun) a request belongs to; asked after that run ended, the gateway refuses it
    const q = (sid, extra = {}, run) => "?" + new URLSearchParams({ session_id: sid, ...extra, ...(run ? { run } : {}) }).toString()
    // this bridge, to the gateway: of several that hold the conversation, one speaks for the agent (gateway: Live.mine)
    const partner = `bridge-${process.pid}-${Math.random().toString(36).slice(2, 8)}`

    /**
     * Everything Live does to the conversation (what the person said, something seen, stopping a turn) is done with a permit of
     * the run it belongs to. The gateway gives it, and answers the person's pause or stop only when none is out: so what
     * they ended starts nothing afterwards, however slow, stuck or cut off this side is. `act` gets a signal that ends with the
     * run or with the permit; whoever commits looks at it as they do. No gateway, no permit: nothing is done, nor with one that
     * came too late.
     */
    const permitted = async (sid, run, signal, act, ms = 3000) => {
      const asked = performance.now()
      const got = await call("POST", "/api/live/admit" + q(sid, { partner }, run), { ms })
      try {
        const mine = leased(signal, asked + got.ms)
        if (mine.aborted) throw Object.assign(new Error("the permit was over before anything was done"), { code: "LATE" })
        return await act(mine)
      } finally {
        call("POST", "/api/live/admitted", { permit: got.permit }).catch(() => {}) // else it ends by itself
      }
    }

    /** sid -> per-session bridge state */
    const sessions = new Map()
    const owned = new Map() // sid -> true/false: whether this server has that session (asked once)
    const disposables = []
    const stop = new AbortController()

    // a Live session is this server's when its OpenCode session is here; "no" is asked again after a while (a session
    // created a moment ago, or a failed read, must not stay "not ours")
    const ours = async (sid) => {
      const known = owned.get(sid)
      if (known && (known.yes || now() - known.at < 30)) return known.yes
      let yes = false
      try {
        const got = await ctx.session.get({ sessionID: sid })
        yes = !!(got?.data ?? got)
      } catch (error) {
        log("session_get_failed", { sid, error: String(error?.message ?? error).slice(0, 160) })
      }
      owned.set(sid, { yes, at: now() })
      if (owned.size > 2000) owned.delete(owned.keys().next().value)
      return yes
    }

    const fresh = () => ({
      view: undefined,
      viewAt: 0,
      busy: false,
      personSpeaking: false,
      draft: undefined,
      pending: new Pending(),
      lastProactive: 0,
      proactiveQueue: [],
      speaker: new Speaker(),
      speakingTurn: undefined,
      textMsg: undefined,
      reminder: undefined,
      sse: undefined,
      gen: new Generations(),
      asked: 0, // state reads sent, and the newest answered: a slow old answer does not undo a newer one
      read: 0,
      counts: { speech: 0, proactive: 0, spoken: 0, barge: 0, steer: 0 },
      tools: new ToolCalls(),
    })

    const refresh = async (sid, s) => {
      const n = ++s.asked
      try {
        const view = await call("GET", "/api/live/state" + q(sid))
        if (n < s.read) return s.view
        s.read = n
        // off, and maybe on again, since the last event: not judged by the state, which can be "on" both times
        if (view.run && s.run && view.run !== s.run && !laterRun(s.run, view.run)) s.gen.advance("live", "voice", "watch")
        else s.gen.advance(...endedBy(s.view, view))
        s.view = view
        if (view.run && !laterRun(s.run, view.run)) s.run = view.run
        s.viewAt = now()
      } catch (error) {
        if (error.status === 404 && n >= s.read) {
          s.read = n
          s.view = undefined
          s.gen.advance("live", "voice", "watch")
        }
      }
      return s.view
    }

    // -------------------------------------------------------------------------------- the gateway's events
    const listen = (sid, s) => {
      const ac = new AbortController()
      s.sse = ac
      ;(async () => {
        let delay = 500
        while (!ac.signal.aborted && !stop.signal.aborted) {
          try {
            const since = s.seen ?? (await ledgered(sid, s, () => ledger.seen(sid)))
            const res = await fetch(base + "/api/live/events" + q(sid, { partner, ...(since ? { since } : {}) }), {
              headers: { Authorization: `Bearer ${token ?? readToken() ?? ""}` },
              signal: ac.signal,
            })
            if (!res.ok || !res.body) throw new Error(`events ${res.status}`)
            const openedAt = now()
            const dec = new TextDecoder()
            let buf = ""
            for await (const chunk of res.body) {
              buf += dec.decode(chunk, { stream: true })
              let i
              while ((i = buf.indexOf("\n\n")) >= 0) {
                const block = buf.slice(0, i)
                buf = buf.slice(i + 2)
                const line = block.split("\n").find((l) => l.startsWith("data: "))
                if (!line) continue
                let ev
                try {
                  ev = JSON.parse(line.slice(6))
                } catch {
                  continue
                }
                const speech = isSpeech(ev) || isUnheard(ev)
                // the backlog the gateway replays on (re)connect: see replayKept (live.mjs)
                const kept = replayKept(ev, openedAt, speech && (await ledgered(sid, s, () => ledger.waiting(sid, utteranceKey(ev)))), since)
                if (speech && kept) await own(sid, s, ev)
                // read: the gateway is asked for what comes after it, so only once it is ours
                if (ev.run && ev.seq) s.seen = `${ev.run}:${ev.seq}`
                delay = 500
                if (!kept) continue
                // what an event ends, ends now; the events themselves are handled in order, and a slow one (a transcript
                // whose frame is fetched) keeps no pause behind it from being known (Codex round 39 on #101)
                const token = ends(sid, s, ev)
                s.events = (s.events ?? Promise.resolve()).then(() => onEvent(sid, s, ev, token)).catch((error) => log("event_failed", { sid, kind: ev.kind, error: String(error?.message ?? error).slice(0, 200) }))
              }
            }
          } catch (error) {
            if (ac.signal.aborted) return
            log("events_dropped", { sid, error: String(error?.message ?? error).slice(0, 120) })
          }
          await sleep(delay)
          delay = Math.min(delay * 2, 8000)
        }
      })()
    }

    /** What an event ends, the moment it is read; returns the token of whatever it starts. */
    const ends = (sid, s, ev) => {
      const off = ev.kind === "live" && ev.state && ev.state !== "on"
      if (off || laterRun(ev.run, s.run)) {
        if (ev.run) s.run = ev.run
        s.gen.advance("live", "voice", "watch")
        holdProactive(s) // paused: no reminder or queued observation wakes the agent (Codex round 9 on #101)
      } else if (ev.run && s.run && ev.run !== s.run) return OVER // told late, of a run that is known to be over
      s.run ??= ev.run
      if (ev.kind === "barge_in") {
        s.counts.barge++
        // the person talks over the agent: its voice already stopped (gateway); a turn that is only talking stops too
        if (bargeStopsTurn(s)) {
          permitted(sid, ev.run, s.gen.token("live").signal, (signal) => ctx.session.interrupt({ sessionID: sid }, { signal }))
            .then(() => log("barge_in_interrupt", { sid }))
            .catch((error) => log("barge_in_not_interrupted", { sid, error: String(error?.message ?? error).slice(0, 120) }))
        }
        // the rest of the interrupted answer stays unspoken, what is queued to send included; the next turn speaks again
        s.gen.advance("voice")
        s.hushed = true
        s.speaker = new Speaker()
      }
      if (["episode", "object", "change"].includes(ev.kind) && ev.attended) dropReminder(s) // "nothing has happened" is no longer true
      return s.gen.token("live")
    }

    const onEvent = async (sid, s, ev, token) => {
      switch (ev.kind) {
        case "speech":
          if (ev.source_kind === "microphone") {
            s.personSpeaking = ev.state === "start"
            if (!s.personSpeaking) s.draft = undefined
          }
          return
        case "transcript":
          if (!ev.final) {
            if (ev.source_kind === "microphone") s.draft = ev.text
            return
          }
          if (ev.source_kind === "system_audio") {
            if (ev.text && !ev.echo) s.pending.note("heard", { text: ev.text, at: ev.speech_to, by: ev.tier, note: "the computer's own sound, not the person" })
            return
          }
          if (ev.source_kind !== "microphone" || ev.echo) return
          if (isUnheard(ev)) return onSpeech(sid, s, ev, token)
          if (!isSpeech(ev)) return
          s.heardWords = [...(s.heardWords ?? []), ev.text].slice(-3)
          return onSpeech(sid, s, ev, token)
        case "voice":
          // sound was lost while nobody's sentence was known to be open: a whole one may be in it
          if (isUnheard(ev)) return onSpeech(sid, s, ev, token)
          // the gateway could not speak a sentence it had taken (Codex round 31): the rest of that answer is not sent, and the
          // panel says so of the sentence (the gateway's event); it already dropped what it had queued of it
          if (ev.state === "tts_failed" && typeof ev.turn === "string" && ev.turn) {
            log("say_failed_in_gateway", { sid, turn: ev.turn, error: String(ev.error ?? "").slice(0, 120) })
            // the agent is told too, once for that answer, as for a failure here (the gateway keeps the answer failed)
            if (!unsaid(s).has(ev.turn)) {
              markUnsaid(s, ev.turn)
              void telling(sid, { run: s.run }, { kind: "note", text: VOICE_FAILED[spokenLanguage(s.heardWords)], once: `unsaid ${sid} ${ev.turn}` }).catch((failed) =>
                log("say_failure_untold", { sid, code: failed?.code, error: String(failed?.message ?? failed).slice(0, 120) }),
              )
            }
          }
          return
        case "live":
          if (ev.state === "stopped") return untrack(sid, "stopped")
          await refresh(sid, s)
          return
        case "analysis":
          if (ev.state === "COMPLETED" || ev.state === "PARTIAL" || ev.text) {
            if (!token.holds()) return
            s.pending.note("analyses", compactEvent(ev, now()))
            if (ev.attended !== false) proactive(sid, s, ev, token)
          }
          return
        case "episode":
        case "object":
        case "change":
          if (ev.attended && token.holds()) {
            s.pending.note("seen", compactEvent(ev, now()))
            proactive(sid, s, ev, token)
          }
          return
        case "source":
        case "mode":
        case "control":
          await refresh(sid, s)
          // the person's microphone went (removed, muted, failed) mid-utterance: the gateway sends no speech end for it, so
          // nobody is speaking any more (Codex round 28 on #101: proactive delivery was held for good)
          if (s.personSpeaking && !(s.view?.sources ?? []).some((x) => x.kind === "microphone" && !x.muted)) {
            s.personSpeaking = false
            s.draft = undefined
            log("speaking_ended_by_source", { sid })
          }
          return
      }
    }

    // -------------------------------------------------------------------------------- the person's words
    // `at`: the kept frame of that moment (epoch s); else the newest no older than maxAge
    const frameURI = async (sid, src, maxAge, at, run) => {
      const query = Number.isFinite(at) ? { source_id: src.id, at: String(at) } : { source_id: src.id, max_age: String(maxAge) }
      const res = await call("GET", "/api/live/frame" + q(sid, query, run), undefined, { raw: true })
      if (!res.ok) return undefined
      const buf = Buffer.from(await res.arrayBuffer())
      return {
        uri: `data:image/jpeg;base64,${buf.toString("base64")}`,
        capturedAt: Number(res.headers.get("x-captured-at")),
        ageMs: Number(res.headers.get("x-age-ms")),
        seq: Number(res.headers.get("x-seq")),
      }
    }

    // the person's words reach the agent exactly once: see SpeechLedger
    fs.mkdirSync(STATE, { recursive: true, mode: 0o700 })
    const ledger = new SpeechLedger(path.join(STATE, "speech.db"))
    /**
     * Everything that is asked of the ledger. Another process has it for a moment: it is asked again, and everything else here goes
     * on. It cannot be had (a full disk, no right to it): that is thrown, whoever asked does it again later, and the person of the
     * Live (`s`) is told, once, until it works again. Its file is damaged: it is put aside for a new one, and they are told that what
     * they last said may be lost. `quiet`: who asked says itself what it means that it failed.
     */
    const ledgered = async (sid, s, what, quiet = false) => {
      for (const until = now() + 3; ; ) {
        try {
          const got = what()
          if (s) s.ledgerFailed = false
          return got
        } catch (error) {
          if (busyLedger(error) && now() < until && !stop.signal.aborted) {
            await sleep(50)
            continue
          }
          log("ledger_failed", { sid, error: String(error?.message ?? error).slice(0, 160) })
          // the ledger's own file, not its lock (which says LEDGER_LOCK), is put aside; one that cannot be is said as unwritten
          let aside = false
          if (damagedLedger(error))
            try {
              aside = ledger.putAside()
            } catch (failed) {
              log("ledger_not_put_aside", { error: String(failed?.message ?? failed).slice(0, 160) })
            }
          if (aside) log("ledger_put_aside", { file: ledger.file })
          if (s && (aside || (!quiet && !s.ledgerFailed))) {
            s.ledgerFailed = !aside
            tell(sid, { run: s.run }, { kind: "note", text: (aside ? LOST : UNWRITTEN)[spokenLanguage(s.heardWords)] })
          }
          if (!aside) throw error
        }
      }
    }
    const ledgerSays = (sid, what, otherwise) => ledgered(sid, sessions.get(sid), what).catch(() => otherwise)
    /** Take what the person said. It cannot be written down: it is not taken (throws), the events are read again from before it
     * until it can, and the person sees meanwhile that it has not got through. */
    const own = async (sid, s, ev) => {
      try {
        if ((await ledgered(sid, s, () => ledger.own(sid, ev), true)) === "full") {
          log("speech_refused", { sid, utterance: ev.utterance, why: "too many wait for Core" })
          tell(sid, ev, { kind: "undelivered", text: ev.text })
        }
        s.untaken = undefined
      } catch (error) {
        s.seen = `${ev.run}:${ev.seq - 1}`
        const key = utteranceKey(ev)
        if (s.untaken !== key)
          tell(sid, ev, { kind: "note", text: isUnheard(ev) ? SAY_AGAIN[spokenLanguage(s.heardWords)] : NOT_YET[spokenLanguage([ev.text])] + ev.text })
        s.untaken = key
        throw new Error(`not written down: ${error?.message ?? error}`)
      }
    }
    const telling = (sid, ev, what) => call("POST", "/api/live/event" + q(sid, {}, ev.run), { ...what, utterance: ev.utterance, by: "agent" })
    const tell = (sid, ev, what) => telling(sid, ev, what).catch(() => {})

    /** What the person said did not come through whole: they are asked to say it again, the agent is not given a part as all.
     * In writing once, whoever tries it and however often (`once`: the gateway's), and aloud with it. */
    const deliverUnheard = async (sid, s, ev, token) => {
      if (!token.holds()) return "paused since"
      log("speech_incomplete", { sid, utterance: ev.utterance, lost_s: ev.incomplete?.lost_s ?? ev.lost_s })
      const text = SAY_AGAIN[spokenLanguage(s.heardWords)]
      const told = await telling(sid, ev, { kind: "note", text, once: `unheard ${utteranceKey(ev)}` }).catch((error) => {
        if (ENDED.includes(error?.code)) return { over: error.code }
        throw error
      })
      if (told.over) return told.over
      if (told.seq && token.holds() && speak && hearing(s)) say(sid, s, text, undefined)
    }

    const onSpeech = async (sid, s, ev, token) => {
      const key = utteranceKey(ev)
      const again = (retry) => {
        if (!stop.signal.aborted && sessions.get(sid) === s)
          setTimeout(() => sessions.get(sid) === s && onSpeech(sid, s, ev, token).catch(() => {}), retry * 1000)
      }
      try {
        const got = await ledgered(sid, s, () => ledger.begin(sid, key))
        if (got.skip) return log("speech_skipped", { sid, utterance: ev.utterance, why: got.skip })
        const held = isUnheard(ev) ? await deliverUnheard(sid, s, ev, token) : await deliverSpeech(sid, s, ev, got.id, token)
        // paused since: the words are dropped, not kept for later (the person turned Live off)
        await ledgered(sid, s, () => ledger.done(sid, key, held ? "over" : "done"), true)
        if (held) log("speech_held", { sid, utterance: ev.utterance, state: held })
      } catch (error) {
        const retry = ledger.failed(sid, key)
        log("speech_failed", { sid, utterance: ev.utterance, error: String(error?.message ?? error).slice(0, 200), retry_s: retry })
        again(retry)
      }
    }

    /** Undefined once Core has it, else why it goes nowhere: the run it was said in is over. */
    const deliverSpeech = async (sid, s, ev, messageID, token) => {
      const over = () => (token.holds() ? undefined : "paused since")
      const permit = (act, ms) =>
        permitted(sid, ev.run, token.signal, act, ms).catch((error) => {
          if (over() || ENDED.includes(error?.code)) return { over: over() ?? error.code }
          throw error
        })
      await refresh(sid, s)
      if (over()) return over()
      if (!liveOn(s.view)) return s.view.state
      const view = s.view
      const src = pickVisual(view?.sources)
      // A turn may be delivered long after capture. Request the original run and reject frames
      // outside this utterance, even if the ring has moved on to the next speaker.
      const camera = !!ev.av && src?.kind === "camera"
      const span = ev.speech_to - ev.speech_from
      // frame_near looks backwards. A single surviving frame can fall in
      // the last few milliseconds. Never let a boundary frame cross turns.
      const times = camera && span > 0
        ? [ev.speech_from + span * .08, ev.speech_from + span * .5, ev.speech_to - .0005] : [ev.speech_to]
      const frames = src ? (await Promise.all(times.map(at => frameURI(sid, src, 3, at, ev.run).catch(() => undefined))))
        .filter(f => f && (!camera || (f.capturedAt >= ev.speech_from && f.capturedAt < ev.speech_to)))
        .filter((f, i, all) => all.findIndex(other => other.seq === f.seq) === i) : []
      const got = frames.at(-1)
      const when = speechFrame(got, ev.speech_to)
      const shot = when ? got : undefined
      const pictures = camera ? frames : shot ? [shot] : []
      // a turn that has shown nothing for a long time (a model thinking on and on: 712 s in one step on 12-11) would hold the
      // person's words until its step ends: stop it and answer them in a fresh turn
      // and a turn waiting on a question card is waiting for exactly these words: the person answers by voice
      if (stalled({ busy: s.busy, toolRunning: s.tools.running, toolNames: s.tools.runningNames, startedAt: s.turn?.started, activeAt: s.turn?.active, now: now() })) {
        log("stalled_turn_interrupted", { sid, tools: s.tools.running ? s.tools.runningNames : undefined, quiet_s: Math.round(now() - (s.turn?.active ?? s.turn?.started ?? now())) })
        const stopped = await permit((signal) => ctx.session.interrupt({ sessionID: sid }, { signal }).catch(() => {}))
        if (stopped?.over) return stopped.over
        for (let i = 0; i < 40 && s.busy; i++) await new Promise((r) => setTimeout(r, 50))
      }
      // A steer reaches a running turn at its next step and an idle session as its next input, so it is right whatever this
      // bridge believes about the session (Live may have come on mid-turn: Codex round 26 on #101).
      const delivery = "steer"
      const sent = now()
      // The analysis belongs to this idempotent prompt. A transient context hook can run for
      // a different turn or after the user closed the camera, so never consume it from that hook.
      const put = await permit((signal) => ctx.session.prompt({
        id: messageID,
        sessionID: sid,
        text: ev.text,
        ...(pictures.length ? { files: pictures.map(f => ({
          uri: f.uri,
          name: camera ? `视频关键帧 +${(f.capturedAt - ev.speech_from).toFixed(2)}s.jpg` :
            `实时画面 ${src.kind} ${new Date(f.capturedAt * 1000).toLocaleTimeString("zh-CN", { hour12: false })}.jpg`,
          description: camera ? `Camera frame ${f.seq} at +${(f.capturedAt - ev.speech_from).toFixed(3)}s in this utterance` :
            `Live ${src.kind} frame ${f.seq}, ${when.description || `captured ${(f.ageMs / 1000).toFixed(1)} s before it was attached`}`,
        })) } : {}),
        metadata: {
          "opencode.live": {
            kind: "speech",
            utterance: ev.utterance,
            ...(ev.av ? { av: {
              state: ev.av.state, from: ev.speech_from, to: ev.speech_to, ...captureDiagnostics(ev.av),
              ...(ev.av.job_id ? { job: ev.av.job_id } : {}),
              ...(["COMPLETED", "CLIP"].includes(ev.av.state) && ev.av.text?.trim() ? { text: ev.av.text.slice(0, 1600) } : {}),
              frames: pictures.map(f => Math.round((f.capturedAt - ev.speech_from) * 1000)),
            } } : {}),
            asr: { tier: ev.tier, model: ev.model, fallback_reason: ev.fallback_reason ?? undefined },
            speech_to: ev.speech_to,
            final_at: ev.final_at,
            sent_at: Math.round(sent * 1000) / 1000,
            frame: shot ? { source: src.id, kind: src.kind, seq: shot.seq, captured_at: shot.capturedAt, of: when.when } : undefined,
          },
        },
        delivery,
      }, { signal }), 3000 * (1 + ledger.tried(sid, utteranceKey(ev)))) // a slow Core gets longer at the next attempt
      if (put?.over) return put.over
      s.counts.speech++
      s.lastCause = { kind: "speech", utterance: ev.utterance, sent_at: sent, speech_to: ev.speech_to, final_at: ev.final_at }
      if (delivery === "steer") s.counts.steer++
      log("speech_turn", { sid, utterance: ev.utterance, delivery, tier: ev.tier, frame: !!shot, final_to_prompt_ms: Math.round((now() - ev.final_at) * 1000) })
    }

    // -------------------------------------------------------------------------------- proactive guidance
    const proactive = (sid, s, ev, token) => {
      s.proactiveQueue.push({ ...ev, token })
      if (s.proactiveQueue.length > 10) s.proactiveQueue.shift()
      flushProactive(sid, s).catch(() => {})
    }
    const flushProactive = async (sid, s) => {
      if (!s.proactiveQueue.length) return
      const mode = s.view?.mode
      if (mode === "observe") return // observe: the agent sees it in the frame of its next request, nothing wakes it
      const ready = await proactiveReady({
        busy: s.busy,
        personSpeaking: s.personSpeaking,
        view: s.view,
        refresh: () => refresh(sid, s),
        sinceLastS: now() - s.lastProactive,
        gapS: PROACTIVE_GAP_S,
        current: () => ({ busy: s.busy, personSpeaking: s.personSpeaking }),
      })
      s.proactiveQueue = s.proactiveQueue.filter((e) => e.token.holds())
      if (sessions.get(sid) !== s || !s.proactiveQueue.length) return
      if (s.view?.mode === "observe") return // switched to observe while the state was read
      if (ready.held) {
        holdProactive(s)
        log("proactive_held", { sid, state: ready.held })
        return
      }
      if (!ready.go) {
        clearTimeout(s.proactiveTimer)
        s.proactiveTimer = setTimeout(() => flushProactive(sid, s).catch(() => {}), ready.waitS * 1000)
        return
      }
      const events = s.proactiveQueue.splice(0)
      s.lastProactive = now()
      s.lastCause = { kind: "observation", events: events.map((e) => `${e.kind}:${e.seq}`), event_t: Math.max(...events.map((e) => Number(e.t ?? e.to ?? 0))), sent_at: now() }
      s.counts.proactive++
      permitted(sid, s.run, AbortSignal.any(events.map((e) => e.token.signal)), (signal) => ctx.session.synthetic({
          sessionID: sid,
          text: observationText(events, now(), spokenLanguage(s.heardWords)),
          description: "◉ Live 观察",
          metadata: { "opencode.live": { kind: "observation", events: events.map((e) => e.seq), sent_at: now() } },
          delivery: "queue",
          resume: true,
          resumePolicy: "unless-interrupted",
        }, { signal }))
        .then(() => log("proactive_turn", { sid, events: events.map((e) => `${e.kind}:${e.seq}`) }))
        .catch((error) => log("proactive_failed", { sid, error: String(error?.message ?? error).slice(0, 200) }))
    }

    // -------------------------------------------------------------------------------- tracking sessions
    const track = async (sid) => {
      if (sessions.has(sid) || !(await ours(sid))) return
      const s = fresh()
      sessions.set(sid, s)
      await refresh(sid, s)
      listen(sid, s)
      log("track", { sid })
      // what was said and not yet admitted when this bridge (or the one before it) ended
      for (const ev of await ledgerSays(sid, () => ledger.owed(sid), [])) {
        const token = !ev.run || !s.run || ev.run === s.run ? s.gen.token("live") : OVER
        s.events = (s.events ?? Promise.resolve()).then(() => onSpeech(sid, s, ev, token)).catch(() => {})
      }
    }
    // A watch's reminder, armed or already queued: both go when the watch is cleared or replaced, or when something it
    // watched for happened (a queued reminder of a cleared watch told the agent to keep after a goal it had dropped:
    // Codex round 30 on #101).
    const dropReminder = (s) => {
      if (s.reminder) clearTimeout(s.reminder.timer)
      s.reminder = undefined
      s.gen.advance("watch")
      s.proactiveQueue = s.proactiveQueue.filter((e) => e.token.holds())
    }

    /** `over`: Live itself ended (not only this bridge): what was said in it goes nowhere any more. */
    const untrack = async (sid, over) => {
      const s = sessions.get(sid)
      if (s) {
        s.sse?.abort()
        clearTimeout(s.proactiveTimer)
        if (s.reminder) clearTimeout(s.reminder.timer)
        s.gen.advance("live", "voice", "watch")
        sessions.delete(sid)
        log("untrack", { sid, counts: s.counts })
      }
      // not now: it is asked again with the next look at which Lives there are
      if (over) {
        const n = await ledgerSays(sid, () => ledger.cancel(sid, over === "stopped" && s?.run ? liveOf(s.run) : undefined), 0)
        if (n) log("speech_cancelled", { sid, utterances: n, why: over })
      } else if (s?.seen) await ledgerSays(sid, () => ledger.seen(sid, s.seen))
    }
    let pollFailed
    ;(async () => {
      while (!stop.signal.aborted) {
        try {
          const got = await call("GET", "/api/live/sessions", undefined, { timeout: 3000 })
          const on = new Set()
          for (const x of got.sessions ?? []) {
            if (x.state === "stopped") continue
            on.add(x.session_id)
            await track(x.session_id)
          }
          for (const sid of new Set([...sessions.keys(), ...(await ledgerSays(undefined, () => ledger.sessions(), []))])) if (!on.has(sid)) await untrack(sid, "gone")
          if (pollFailed) log("gateway_poll_ok", { after: pollFailed })
          pollFailed = undefined
        } catch (error) {
          const why = String(error?.message ?? error).slice(0, 160)
          if (pollFailed !== why) log("gateway_poll_failed", { error: why })
          pollFailed = why
        }
        await sleep(1000)
      }
    })()

    // -------------------------------------------------------------------------------- the agent's turns
    ;(async () => {
      let delay = 250
      while (!stop.signal.aborted) {
        try {
          for await (const event of ctx.event.subscribe({ signal: stop.signal })) {
            delay = 250
            const type = event?.type ?? ""
            const data = event.properties ?? event.data ?? {}
            const s = data.sessionID ? sessions.get(data.sessionID) : undefined
            if (!s) continue
            const sid = data.sessionID
            // what follows new words of the person's answers them: it is spoken (the interrupted answer's rest is not)
            if (endHush(s, type)) log("hush_ended", { sid, by: type })
            // A new interaction: what the person (or anyone but the session itself) sent is delivered. The voice's no-repeat
            // window is per interaction: asked again, the same answer is spoken again; a model looping on one line within an
            // interaction (or on its own synthetic turns) is still heard once (Codex round 28 on #101).
            if (type === "session.inbox.enqueued" && data?.inboxID && data?.item?.type && data.item.type !== "user") {
              s.ownInbox ??= new Set()
              s.ownInbox.add(data.inboxID)
              if (s.ownInbox.size > 200) s.ownInbox.delete(s.ownInbox.values().next().value)
            }
            if (type === "session.inbox.delivered" && !s.ownInbox?.has(data?.inboxID)) s.said = undefined
            if (type === "session.execution.started") {
              s.busy = true
              s.speaker = new Speaker()
              s.turn = { started: now(), cause: s.lastCause, text: undefined, said: undefined }
              s.lastCause = undefined
              log("turn_started", { sid, cause: s.turn.cause })
            } else if (type.startsWith("session.execution.")) {
              if (s.turn) log("turn_ended", { sid, how: type.slice("session.execution.".length), cause: s.turn.cause, seconds: Math.round((now() - s.turn.started) * 1000) / 1000 })
              s.turn = undefined
              s.busy = false
              s.tools.clear()
              s.speakingTurn = undefined
              // its answers are done: what failed of them is let go once what was sent of them has gone
              s.sayChain = (s.sayChain ?? Promise.resolve()).then(() => unsaid(s).clear())
              // Stopped (by the person in Core, or by Live itself): its answer stops speaking too. What is still waiting
              // here is dropped and the gateway cancels what it has; the next execution speaks again (Codex round 31 on #101).
              if (type === "session.execution.interrupted") {
                s.gen.advance("voice")
                s.hushed = true
                call("POST", "/api/live/hush" + q(sid), { why: `interrupted:${String(data?.reason ?? "")}`.slice(0, 60) }).catch((error) =>
                  log("hush_failed", { sid, error: String(error?.message ?? error).slice(0, 120) }),
                )
                log("speech_stopped_by_interrupt", { sid, reason: data?.reason })
              }
              flushProactive(sid, s).catch(() => {})
            } else if (!s.busy && (type === "session.text.delta" || type.startsWith("session.reasoning.") || type.startsWith("session.tool."))) {
              // Live came on (or the bridge reloaded) while a turn was already running: its start went by unseen, its work
              // shows it is running (Codex round 26 on #101)
              s.busy = true
              s.turn ??= { started: now(), cause: undefined, text: undefined, said: undefined, joined: true }
              log("turn_joined", { sid, by: type })
            }
            if (type === "session.tool.input.started") s.tools.input(data?.id, data?.name)
            else if (type === "session.tool.called") s.tools.called(data?.id)
            else if (type === "session.tool.success" || type === "session.tool.failed") s.tools.settled(data?.id)
            if (s.turn && (type === "session.text.delta" || type.startsWith("session.tool."))) s.turn.active = now()
            if (type === "session.text.delta" && s.turn && !s.turn.text) {
              s.turn.text = now()
              log("turn_first_text", { sid, cause: s.turn.cause, ms_from_start: Math.round((s.turn.text - s.turn.started) * 1000) })
            }
            // An answer is spoken from its beginning or not at all: a turn this bridge joined running (Live came on, or the
            // bridge was loaded again, in the middle of it) is not spoken; what it lost of that answer before, nobody here
            // knows (Codex round 33: a reloaded bridge spoke the rest of an answer one of whose sentences had failed)
            if (speak && (type === "session.text.delta" || type === "session.text.ended") && hearing(s)) {
              if (s.turn?.joined) {
                if (!s.turn.unspoken) log("say_skipped_joined_turn", { sid, turn: data.assistantMessageID }), (s.turn.unspoken = true)
              } else for (const sentence of answerSentences(s, type, data)) say(sid, s, sentence, data.assistantMessageID)
            }
          }
        } catch (error) {
          if (stop.signal.aborted) break
          log("core_events_failed", { error: String(error?.message ?? error).slice(0, 200) })
        }
        // What went by while the stream was gone is not known: an answer running now may have begun, or failed, unseen. It
        // is not spoken; the next turn seen from its start is (Codex round 34)
        for (const [sid, s] of sessions)
          if (s.turn && !s.turn.joined) {
            s.turn.joined = true
            log("turn_continuity_lost", { sid })
          }
        await sleep(delay)
        delay = Math.min(delay * 2, 10_000)
      }
    })()
    // the answer is spoken when the person talks with the agent: a microphone source is on and not muted
    const hearing = (s) => s.view?.state === "on" && (s.view?.sources ?? []).some((x) => x.kind === "microphone" && !x.muted)
    const say = (sid, s, text, turn) => {
      s.said ??= new Recent(60)
      if (!s.said.fresh(text, now())) {
        s.counts.repeat = (s.counts.repeat ?? 0) + 1
        return log("say_repeat_skipped", { sid, text: text.slice(0, 60) })
      }
      s.counts.spoken++
      if (s.turn && !s.turn.said) {
        s.turn.said = now()
        log("turn_first_say", { sid, cause: s.turn.cause, ms_from_start: Math.round((s.turn.said - s.turn.started) * 1000), chars: text.length })
      }
      // One sentence after another: the gateway queues what each request brings in the order the requests are handled, so a
      // second sentence sent while the first is still on its way could be spoken first (Codex round 15 on #101).
      // A barge-in (the voice's generation) drops what is still waiting here: the gateway cancels only what it already has (Codex round 16).
      const token = s.gen.token("voice")
      const run = s.run
      // An answer one of whose sentences could not be said is not said further, and the person is told so, once; the answers
      // after it are said (Codex round 30: the whole voice was dropped, later answers with it, and only one kind of failure told)
      // speech of no answer (the bridge's own prompts) is each its own (Codex round 31)
      // unique across this bridge's restarts too (Codex round 32: a restarted bridge's "own 1" was taken for an earlier one)
      const answer = turn ?? `own ${BRIDGE_LIFE} ${(s.ownSaid = (s.ownSaid ?? 0) + 1)}`
      s.sayChain = (s.sayChain ?? Promise.resolve()).then(() => {
        // What may not be spoken is still handed to the gateway, which says of each sentence that it was not (Codex round 32:
        // dropped here, the person was told of the first sentence only); the gateway itself refuses the rest of an answer it failed
        // Another process of the person's that speaks for the agent here may have stopped answering: the gateway lets this one
        // speak once that one has said nothing for a while, and the sentence goes then; it is not dropped on the first refusal.
        const once = async (since) => {
          if (!token.holds()) return log("say_dropped", { sid, text: text.slice(0, 60) })
          try {
            await call("POST", "/api/live/say" + q(sid, { partner }, run), { text, turn: answer, ...(unsaid(s).has(answer) ? { failed_before: true } : {}) })
          } catch (error) {
            if (error?.code === "OTHER" && now() - since < SAY_WAIT_S && !stop.signal.aborted && token.holds())
              return new Promise((r) => {
                const t = setTimeout(r, 250)
                token.signal.addEventListener("abort", () => (clearTimeout(t), r()), { once: true }) // a barge-in ends the wait at once
              }).then(() => once(since))
            log("say_failed", { sid, code: error?.code, error: String(error?.message ?? error).slice(0, 120) })
            // The rest of this answer is not said without what came before it; the person is told that it was not read out,
            // whatever the reason (the answer itself is in the text)
            if (token.holds()) {
              markUnsaid(s, answer)
              const words = (error?.code === "OTHER" ? VOICE_LOST : VOICE_FAILED)[spokenLanguage(s.heardWords)]
              await telling(sid, { run }, { kind: "note", text: words, once: `unsaid ${sid} ${answer}` }).catch((failed) =>
                log("say_failure_untold", { sid, code: failed?.code, error: String(failed?.message ?? failed).slice(0, 120) }),
              )
            }
          }
        }
        return once(now()).finally(() => {
          if (!turn) unsaid(s).delete(answer)     // one of the bridge's own: said once, nothing comes after it
        })
      })
    }

    // -------------------------------------------------------------------------------- what every request carries
    disposables.push(
      await ctx.session.hook("context", async (event) => {
        const s = sessions.get(event.sessionID)
        const on = !!s && s.view?.state === "on"
        if (!on) {
          if (event.tools && "live" in event.tools) {
            delete event.tools.live
            if (event.withheld) event.withheld.live = "Live is not on in this session (the person starts it from the Live panel)"
          }
          return
        }
        if (now() - s.viewAt > 0.5) await refresh(event.sessionID, s)
        // turned off while it was read: this request carries no scene and no tool of it
        if (s.view?.state !== "on") {
          if (event.tools) delete event.tools.live
          if (event.withheld) event.withheld.live = "Live is not on in this session (the person starts it from the Live panel)"
          return
        }
        if (Array.isArray(event.system)) event.system.push({ type: "text", text: RULES })
        if (event.runtimeContext?.version === 1 && Array.isArray(event.runtimeContext.entries)) {
          // a runtime entry must be a JSON value (Core's schema refuses undefined fields and fails the whole turn)
          event.runtimeContext.entries.push({ source: SOURCE, kind: "state", value: jsonValue(frameValue(s.view, s, now())) })
          s.pending = new Pending()
          // what this request carries the agent now knows: no [Live] turn later for the same changes (a stale wake-up
          // after the agent already verified them is noise). A reminder is kept: it is about nothing having happened.
          s.proactiveQueue = s.proactiveQueue.filter((e) => e.kind === "reminder")
        }
      }),
    )

    // -------------------------------------------------------------------------------- the live tool
    disposables.push(
      await ctx.tool.transform((editor) => {
        editor.add({
          name: "live",
          description:
            "Live Mode, while the person has it on: look = the newest picture of a live source (camera, screen, window, tab, agent desktop, video) with when it was captured; it refuses a picture older than max_age_s, because an old frame is not the scene now. watch = say what matters for your current task (goal; kinds transient|motion|change|audio; region [x,y,w,h] in that source's pixels; temporal: send a motion worth it to the V100 video model) so those changes wake you as [Live] messages; remind_after_s wakes you when nothing happened. recent = the measured events since a seq. frame = a kept frame by seq (history). Live never starts from here: the person starts it in the Live panel.",
          input: {
            type: "object",
            properties: {
              action: { type: "string", enum: ["look", "watch", "recent", "frame"], default: "look" },
              source: { type: "string", description: "Source id or kind (camera, screen, desktop...); look: \"all\" for one picture of each visual source. Default: the one a person most likely shows (camera first)." },
              max_age_s: { type: "number", minimum: 0.2, maximum: 30, description: "look: refuse a picture older than this (default 2.5)." },
              goal: { type: "string", maxLength: 400, description: "watch: what you are waiting for, for the current step." },
              kinds: { type: "array", items: { type: "string", enum: ["transient", "motion", "change", "audio"] } },
              region: { type: "array", items: { type: "integer" }, minItems: 4, maxItems: 4 },
              temporal: { type: "boolean" },
              remind_after_s: { type: "number", minimum: 5, maximum: 600 },
              clear: { type: "boolean", description: "watch: clear the watch." },
              since_seq: { type: "integer" },
              seq: { type: "integer", description: "frame: the frame number (from an event's frames)." },
            },
            additionalProperties: false,
          },
          output: { type: "object", additionalProperties: true },
          options: { codemode: false, permission: "live" },
          async execute(input, host) {
            const sid = host.sessionID
            const s = sessions.get(sid)
            if (!s || s.view?.state !== "on") throw new Error("Live is not on in this session; the person starts it from the Live panel.")
            const action = input.action ?? "look"
            const view = (await refresh(sid, s)) ?? s.view
            const token = s.gen.token("live")
            const run = s.run
            const still = () => {
              if (s.view?.state !== "on" || !token.holds()) throw new Error("Live was paused or stopped meanwhile; the person starts it from the Live panel.")
            }
            still()
            const visual = (view.sources ?? []).filter((x) => x.kind !== "microphone" && x.kind !== "system_audio")
            const find = (want) => visual.find((x) => x.id === want) ?? visual.find((x) => x.kind === want)
            if (action === "look") {
              const maxAge = input.max_age_s ?? LOOK_MAX_AGE_S
              const picks = input.source === "all" ? visual.slice(0, 3) : [input.source ? find(input.source) : pickVisual(visual)].filter(Boolean)
              if (!picks.length) throw new Error(`No visual source${input.source ? ` "${input.source}"` : ""} in Live now. Sources: ${visual.map((x) => `${x.id} (${x.kind})`).join(", ") || "none"}.`)
              const content = []
              const meta = []
              for (const src of picks) {
                const shot = await frameURI(sid, src, maxAge, undefined, run).catch(() => undefined)
                if (!shot) {
                  meta.push({ source: src.id, kind: src.kind, refused: `no picture newer than ${maxAge} s` })
                  continue
                }
                meta.push({ source: src.id, kind: src.kind, label: src.label, seq: shot.seq, captured_at: shot.capturedAt, age_ms: shot.ageMs })
                content.push({ type: "file", uri: shot.uri, mime: "image/jpeg", name: `live-${src.kind}-${shot.seq}.jpg` })
              }
              still()
              const out = { looked: meta, evidence: "current (as of captured_at)", as_of: now() }
              return { title: "Live look", output: out, content: [{ type: "text", text: JSON.stringify(out) }, ...content] }
            }
            if (action === "watch") {
              if (!input.clear && !input.goal) throw new Error("watch needs the goal you are waiting for (or clear: true).")
              const spec = input.clear
                ? null
                : Object.fromEntries(Object.entries({ goal: input.goal, kinds: input.kinds, region: input.region, temporal: input.temporal, source: input.source ? find(input.source)?.id ?? input.source : undefined }).filter(([, v]) => v !== undefined))
              dropReminder(s) // from here on the watch before is over
              const watch = s.gen.token("live", "watch")
              const out = await call("POST", "/api/live/attend" + q(sid, {}, run), { spec })
              still()
              // another watch, or what it waits for, came while this one was being set: no reminder of it
              if (!input.clear && input.remind_after_s && watch.holds()) {
                const goal = input.goal
                const after = input.remind_after_s
                s.reminder = {
                  timer: setTimeout(() => {
                    s.reminder = undefined
                    if (watch.holds()) proactive(sid, s, { kind: "reminder", seq: 0, t: now(), goal, remind_after_s: after }, watch)
                  }, after * 1000),
                }
              }
              return { title: "Live watch", output: { ...out, remind_after_s: input.remind_after_s ?? null }, content: JSON.stringify({ ...out, next: "Changes that match come as [Live] messages (or in the runtime frame while you work)." }) }
            }
            if (action === "recent") {
              const got = await call("GET", "/api/live/attended" + q(sid, { since: String(input.since_seq ?? 0), limit: "40" }))
              still()
              const t = now()
              const out = { events: (got.events ?? []).map((e) => compactEvent(e, t)), last_seq: got.last_seq, not_attended: got.not_attended, attention: got.attention }
              return { title: "Live events", output: out, content: JSON.stringify(out) }
            }
            if (action === "frame") {
              if (!input.seq) throw new Error("frame needs seq.")
              const src = input.source ? find(input.source) : pickVisual(visual)
              const res = await call("GET", "/api/live/frame" + q(sid, { seq: String(input.seq), ...(src ? { source_id: src.id } : {}) }, run), undefined, { raw: true })
              if (!res.ok) throw new Error(`frame ${input.seq} is not kept any more (the ring keeps about 20 s)`)
              const buf = Buffer.from(await res.arrayBuffer())
              still()
              const out = { seq: input.seq, source: res.headers.get("x-source"), captured_at: Number(res.headers.get("x-captured-at")), evidence: "history, not the scene now" }
              return { title: "Live frame", output: out, content: [{ type: "text", text: JSON.stringify(out) }, { type: "file", uri: `data:image/jpeg;base64,${buf.toString("base64")}`, mime: "image/jpeg", name: `live-frame-${input.seq}.jpg` }] }
            }
            throw new Error(`unknown action ${action}`)
          },
        })
      }),
    )

    log("setup", { gateway: base, speak })
    return async () => {
      stop.abort()
      await Promise.all([...sessions.keys()].map((sid) => untrack(sid)))
      ledger.close()
      for (const d of disposables.reverse()) {
        try {
          if (typeof d === "function") await d()
          else await d?.dispose?.()
        } catch {}
      }
    }
  },
}

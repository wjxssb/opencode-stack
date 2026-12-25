// The user's Wear OS watch as a page of the side panel: its live screen under mouse and keyboard, and the same for the agent.
import { isAbsolute, resolve } from "node:path"
import { EMPTY, share, Trouble } from "./service.js"

const text = (value) => (typeof value === "string" && value.trim() ? value.trim() : undefined)
const number = (value) => (typeof value === "number" && Number.isFinite(value) ? value : undefined)
const called = (app) => app?.name || app?.package || "an app"
/** As the user reads it, in their sentence. */
const named = (app) => (app?.name || app?.package ? `“${app.name || app.package}”` : "应用")
const CODE = "code"
const ADDRESS = "address"

const VERBS = [
  {
    name: "connect",
    about:
      'finds the user\'s own watch and shows it; everything else here does so by itself. {device?}: "emulator", or a serial, for another one; "" for the user\'s again. {wait?} seconds',
    press: { label: "连接手表", icon: "radio" },
  },
  { name: "wake", about: "lights its screen; a touch does so too", press: { label: "点亮屏幕" } },
  { name: "launcher", about: "shows its list of apps", press: { label: "应用列表", icon: "app" } },
  {
    name: "open",
    about:
      '{app, extras?}: opens an app by its name (“天气”) or package; without app the one worked on before. extras: words given to it at its start, {"page": "settings"}',
  },
  { name: "apps", about: "the apps on it, by name and package", reads: true },
  {
    name: "install",
    about:
      "{apk, open?}: puts an app on it from a file, or from a folder (the newest one this watch can run), and opens it. One signed with another key is not replaced",
  },
  { name: "stop", about: "{app?}: ends an app; never a part of the system" },
  {
    name: "logs",
    about:
      "{app?, minutes?, level?, find?, lines?}: what an app wrote into the log; level error, warn, info or debug; app “*”: the whole watch",
    reads: true,
  },
  {
    name: "crash",
    about: "{app?}: why an app went away: how it ended, its crashes, what it wrote down itself",
    reads: true,
  },
  { name: "pair", about: "the first time with this computer: the six digits the watch shows", theirs: true },
  { name: "cancel", about: "ends a search that is under way", press: { label: "不找了", icon: "stop" } },
  { name: "leave", about: "lets go of it", press: { label: "断开", icon: "close" } },
]

/** In a line, as the user reads it. */
const line = (now) => {
  if (!now.on) return "没有连接"
  return [now.name, now.battery === null ? undefined : `${now.battery} %${now.charging ? "，在充电" : ""}`]
    .filter(Boolean)
    .join(" · ")
}
const told = (now) => {
  if (now.busy) return `The watch is being looked for (${now.says}).`
  if (!now.on)
    return [
      now.known
        ? `The user's watch${now.name ? ` (${now.name})` : ""} is not connected now${now.code ? `: ${now.says}${now.detail ? `, ${now.detail}` : ""}` : ""}. connect finds it.`
        : "No watch was ever connected here.",
      ...(now.others.length ? ['An emulated one runs on this computer: connect {"device": "emulator"}.'] : []),
    ].join(" ")
  const how = [
    now.battery === null ? undefined : `${now.battery} % full${now.charging ? ", charging" : ""}`,
    now.lit ? "screen on" : "screen dark (a touch lights it)",
    now.locked ? "LOCKED: only the user can open it" : undefined,
  ]
  return `${now.emulator ? "An emulated watch, not the user's own" : now.name}: ${how.filter(Boolean).join(", ")}.`
}
const rows = (now) => {
  if (now.on)
    return now.locked && now.lit
      ? [{ title: "锁着", detail: "在画面里输入密码，或在手表上解开；这一页现在只给你看", icon: "lock" }]
      : []
  return [
    ...(now.busy || (now.known && !["nowhere", "unauthorized"].includes(now.code))
      ? []
      : [
          {
            title: "第一次和这台电脑连接",
            detail: "填手表上显示的 6 位数字",
            icon: "lock",
            does: { verb: "pair", input: {} },
          },
        ]),
    ...now.others.map(({ serial }) => ({
      title: "模拟的手表",
      detail: serial,
      icon: "watch",
      does: { verb: "connect", input: { device: serial } },
    })),
  ]
}
const glass = (now) => {
  if (now.on && now.lit) return { on: true, ...(now.says ? { says: now.says } : {}) }
  return {
    on: false,
    says: now.says,
    detail: now.detail || (!now.on && !now.busy && !now.code ? now.name : ""),
    busy: now.busy,
    ...(now.busy ? {} : { does: { verb: now.on ? "wake" : "connect", input: {} } }),
  }
}

export default {
  id: "watch",
  setup: async (ctx) => {
    const { service, leave } = share()
    /** What the watch says it is wrong with it, as the panel takes it: to the agent, and to the user in their words. */
    const asked = async (call, what, given) => {
      try {
        return await service.ask(what, given, call.signal)
      } catch (error) {
        if (error instanceof Trouble) throw call.refuse(error.code, error.message, error.said)
        throw error
      }
    }
    const done = (did, said, more) => ({ did, said, change: () => service.now(), ...(more ? { told: more } : {}) })
    const act = {
      connect: async (input, call) => {
        const now = await asked(call, "connect", {
          ...(typeof input.device === "string" ? { device: input.device } : {}),
          ...(number(input.wait) ? { wait: input.wait } : {}),
        })
        return done(`connected to ${now.emulator ? "an emulated watch" : now.name}`, `连上 ${now.name}`)
      },
      wake: async (_, call) => {
        await asked(call, "wake")
        return done("lit its screen", "点亮屏幕")
      },
      launcher: async (_, call) => {
        await asked(call, "apps_page")
        return done("showed its list of apps", "打开应用列表")
      },
      open: async (input, call) => {
        const extras = typeof input.extras === "object" && input.extras ? input.extras : undefined
        const { app, told } = await asked(call, "open", { app: text(input.app), ...(extras ? { extras } : {}) })
        return done(`opened ${called(app)}`, `打开${named(app)}`, told)
      },
      apps: async (_, call) => {
        const { apps } = await asked(call, "apps")
        const names = (some) => some.map((app) => (app.name ? `${app.name} (${app.package})` : app.package)).join("\n")
        const own = apps.filter((app) => !app.system)
        return {
          did: `read its ${apps.length} apps`,
          said: `看了 ${apps.length} 个应用`,
          told: `Put on it by the user:\n${names(own) || "(none)"}\n\nCame with it:\n${names(apps.filter((app) => app.system))}`,
        }
      },
      install: async (input, call) => {
        const file = text(input.apk)
        if (!file)
          throw call.refuse(
            "no_apk",
            'Say what to install: {"apk": a package, or the folder it was built into}.',
            "没有说装哪个",
          )
        const path = isAbsolute(file) || file.startsWith("~") ? file : resolve(ctx.location.directory, file)
        const { app, told, opened } = await asked(call, "install", { path, open: input.open !== false })
        return done(`installed ${called(app)}`, `${opened ? "装上并打开" : "装上"}${named(app)}`, told)
      },
      stop: async (input, call) => {
        const { app } = await asked(call, "stop", { app: text(input.app) })
        return done(`stopped ${called(app)}`, `关掉${named(app)}`)
      },
      logs: async (input, call) => {
        const { app, told } = await asked(call, "logs", {
          app: text(input.app),
          minutes: number(input.minutes),
          level: text(input.level),
          find: text(input.find),
          lines: number(input.lines),
        })
        return {
          did: `read the log of ${app ? called(app) : "the whole watch"}`,
          said: `看了${app ? named(app) : "手表"}的日志`,
          told,
        }
      },
      crash: async (input, call) => {
        const { app, told } = await asked(call, "crash", { app: text(input.app) })
        return { did: `read why ${called(app)} went away`, said: `查了${named(app)}为什么退出`, told }
      },
      pair: async (_, call, hand) => {
        const said = await hand.ask?.({
          title: "手表上显示的数字",
          button: "连接",
          fields: [
            {
              key: CODE,
              type: "string",
              title: "数字",
              description: "手表：设置 → 开发者选项 → 无线调试 → 配对新设备",
              required: true,
              placeholder: "123456",
            },
            { key: ADDRESS, type: "string", title: "地址", placeholder: "平常不用填；找不到手表时照它上面的抄" },
          ],
        })
        if (!said) throw call.refuse("not_told", "The digits were not given.", "没有填")
        const now = await asked(call, "pair", {
          code: String(said[CODE] ?? "").replace(/\s/g, ""),
          address: String(said[ADDRESS] ?? "").trim(),
        })
        return done(`paired with ${now.name}`, `和 ${now.name} 配好了`)
      },
      cancel: async (_, call) => {
        await asked(call, "leave")
        return done("ended the search", "不找了")
      },
      leave: async (_, call) => {
        await asked(call, "leave")
        return done("let go of it", "断开手表")
      },
    }

    const page = await ctx.panel.board({
      info: {
        name: "watch",
        title: "watch",
        about:
          "the user's Wear OS watch, live: see its screen, touch it, open, install and debug apps on it. It is found and lit by itself when something is done there",
        words: "手表 galaxy watch wear os adb 表盘 应用",
        icon: "watch",
        key: "s",
        verbs: VERBS,
      },
      touches: "device",
      empty: EMPTY,
      line,
      told,
      head: (now) => (now.on ? { title: now.name, detail: line(now).split(" · ").slice(1).join(" · ") } : undefined),
      rows,
      can: (now) => (now.busy ? ["cancel"] : now.on ? [...(now.lit && !now.locked ? ["launcher"] : []), "leave"] : []),
      keep: ({ others: _, ...now }) => ({ ...now, others: [] }),
      unseen: (now) =>
        now.on && now.locked
          ? "The watch is locked: only the user opens it, on the watch or in its page in the side panel. Ask them, or go on with something else."
          : undefined,
      act: ({ verb, input, hand }, call) => act[verb](input, call, hand),
      follow: ({ signal }) => service.follow(signal),
      screen: {
        shape: "round",
        wheel: "转动表圈",
        types: true,
        keys: [
          { name: "home", label: "主页", side: "right" },
          { name: "back", label: "返回", side: "right" },
        ],
        glass,
        film: (show, { signal }) => service.film(show, signal),
        touch: (touches, { by }, call) => asked(call, "touch", { touches, by }).then(() => undefined),
        inside: async (call) => {
          const { elements } = await asked(call, "written")
          return elements && { words: [], elements }
        },
      },
    })
    const unhear = service.hear((now) => void page.put(now).catch(() => {}))
    if (service.now() !== EMPTY) await page.put(service.now())
    return () => {
      unhear()
      leave()
    }
  },
}

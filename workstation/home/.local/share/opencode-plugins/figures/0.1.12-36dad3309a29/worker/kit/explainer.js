// Explainer kit runtime. A module calls Explainer.define({ controls, steps, render }) once; the kit draws the page
// around it (title, option pills, caption, previous/next) and answers the renderer that turns it into frames.
(() => {
  const SVG = "http://www.w3.org/2000/svg"
  const set = (node, props) => {
    const html = !(node instanceof SVGElement)
    for (const [key, value] of Object.entries(props || {})) {
      if (value === undefined || value === null || value === false) continue
      if (key === "style" && typeof value === "object") Object.assign(node.style, value)
      // kit.h("div", { display: "flex", gap: "8px" }) means style: an HTML element has no such attributes.
      else if (html && key !== "class" && key !== "text" && !key.startsWith("on") && !key.startsWith("data-") && !key.startsWith("aria-") && key in document.body.style && !(key in node))
        node.style[key] = typeof value === "number" && !/^(opacity|zIndex|fontWeight|flex|flexGrow|flexShrink|order|lineHeight)$/.test(key) ? `${value}px` : String(value)
      else if (key === "class") node.setAttribute("class", value)
      else if (key === "text") node.textContent = String(value)
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2).toLowerCase(), value)
      else node.setAttribute(key, String(value))
    }
    return node
  }
  const fill = (node, children) => {
    for (const child of children.flat(Infinity)) {
      if (child === undefined || child === null || child === false) continue
      node.append(child instanceof Node ? child : document.createTextNode(String(child)))
    }
    return node
  }
  // SVG's own element names: kit.h("svg") and kit.h("rect") make SVG elements, which is what anyone writing them means
  // (an <svg> made as an HTML element shows nothing).
  const SVG_TAGS = new Set(["svg", "g", "rect", "circle", "ellipse", "line", "polyline", "polygon", "path", "text", "tspan",
    "defs", "marker", "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern", "use", "symbol", "foreignObject", "title"])
  // Elements made during one render(): one it built and never put anywhere is put on an otherwise empty stage (seen:
  // an <svg> drawn in full, then only the caption returned, which left the frame empty).
  let made = null
  const note = (node) => (made && made.push(node), node)
  const h = (tag, props, ...children) =>
    note(fill(set(SVG_TAGS.has(tag) && tag !== "title" ? document.createElementNS(SVG, tag) : document.createElement(tag), props), children))
  const s = (tag, props, ...children) => note(fill(set(document.createElementNS(SVG, tag), props), children))
  const into = (parent, node) => (parent ? parent.appendChild(node) : node)
  let graphWarned = false, looseWarned = false, crossWarned = false, strayWarned = false
  // A per-cell option is a function of (r, c, v) or one value for every cell (seen 2026-12-07: tone: "green" failed
  // with "tone is not a function" and cost a round).
  const perCell = (option) => (typeof option === "function" ? option : option === undefined || option === null ? undefined : () => option)
  const TONES = { grid: ["blue", "blue-dim", "green", "green-dim", "amber", "red", "purple", "ghost"], graph: ["blue", "blue-dim", "green", "green-dim", "amber", "red", "purple", "ghost"] }
  const toneWarned = new Set()
  // A tone the kit does not know draws plain: said once per name, with the ones it knows.
  const known = (where, tone) => {
    if (tone === undefined || tone === null || tone === false || tone === "") return undefined
    const name = String(tone)
    if (!TONES[where].includes(name) && !toneWarned.has(where + name)) {
      toneWarned.add(where + name)
      console.warn(`kit.${where}: tone "${name}" is not one of ${TONES[where].join(", ")}; it is drawn plain`)
    }
    return name
  }

  const kit = {
    h, s,
    /** The stage's width in px, on the page and in a frame alike: size a layout against it. */
    width: 836,
    /** A horizontal group; children that should share the width evenly get class "x-fill". */
    row: (parent, props) => into(parent, h("div", { ...props, class: `x-row ${props?.class || ""}` })),
    col: (parent, props) => into(parent, h("div", { ...props, class: `x-col ${props?.class || ""}` })),
    label: (parent, text) => into(parent, h("div", { class: "x-label", text })),
    note: (parent, text) => into(parent, h("div", { class: "x-note", text })),
    /**
     * A matrix of rounded cells. values: 2-D array (a flat array is one row). tone(r, c, v): "blue" | "blue-dim" |
     * "green" | "green-dim" | "amber" | "red" | "purple" | "ghost" | undefined (plain). text(r, c, v): what the cell
     * shows (default v). pop(r, c, v): true for a cell that should animate in on the page. tone, text and pop may
     * also be one value for every cell. size: cell edge in px; gap in px.
     */
    grid(parent, { values, size = 72, gap = 8, tone, text, pop, title, font }) {
      tone = perCell(tone), text = perCell(text), pop = perCell(pop)
      if (!Array.isArray(values)) throw new Error(`kit.grid: values must be an array of rows (or one flat row), not ${values === null ? "null" : typeof values}`)
      values = values.some((row) => Array.isArray(row)) ? values.map((row) => [].concat(row)) : [values]
      const box = h("div", { class: "x-col", style: { gap: "0" } })
      if (title) kit.label(box, title)
      const columns = Math.max(...values.map((row) => row.length))
      const grid = h("div", { class: "x-grid", style: { gridTemplateColumns: `repeat(${columns}, ${size}px)`, gap: `${gap}px` } })
      values.forEach((row, r) =>
        row.forEach((value, c) => {
          const shown = text ? text(r, c, value) : value
          grid.append(
            h("div", {
              class: `x-cell${pop && pop(r, c, value) ? " x-pop" : ""}`,
              "data-tone": tone ? known("grid", tone(r, c, value)) : undefined,
              style: { width: `${size}px`, height: `${size}px`, fontSize: `${font || Math.round(size * 0.42)}px` },
              text: shown === undefined || shown === null ? "" : shown,
            }),
          )
        }),
      )
      box.append(grid)
      return into(parent, box)
    },
    /**
     * A node-link diagram on a width x height canvas (SVG units; it scales to the stage's width).
     * nodes: [{ id, x, y, label = id, tone = "blue", shape = "circle" | "box", r = 36, w, h, tag, tagTone }]
     *   tag: text under the node (a string, or several lines as an array). tones: the grid's (blue blue-dim green green-dim amber red purple ghost).
     * edges: [[fromId, toId] | { from, to, dashed, label, curve }]  (curve: pixels the line bows upward)
     */
    graph(parent, { width = 800, height = 300, nodes = [], edges = [] }) {
      // Never drawn larger than its own units: a narrow tall diagram stretched to the stage's width became several screens tall
      // (a 273 x 1464 chain came out 4,491 px, cut at the frame's end). At most its own width, and no taller than 1,200 px.
      const svg = s("svg", { class: "x-graph", viewBox: `0 0 ${width} ${height}`, role: "img", style: { maxWidth: `${Math.round(width * Math.min(1, 1200 / height))}px`, marginInline: "auto" } })
      const by = Object.fromEntries(nodes.map((node) => [node.id, node]))
      // Said once per page, with where the nodes are: a module whose positions came out wrong (seen: every node at
      // x = -37 from an indexOf that never matched) otherwise shows a cut-off frame and no clue.
      const outside = nodes.filter((node) => !(node.x >= 0 && node.x <= width && node.y >= 0 && node.y <= height))
      if (outside.length && !graphWarned) {
        graphWarned = true
        const one = outside.length === 1
        const where = outside.slice(0, 4).map((node) => `${node.id} at (${Math.round(node.x)}, ${Math.round(node.y)})`).join(", ")
        console.warn(`kit.graph: ${one ? "node" : "nodes"} ${where}${outside.length > 4 ? ", …" : ""} ${one ? "lies" : "lie"} outside its ${width} × ${height} box (x runs 0 to width, y 0 to height): ${one ? "it is" : "they are"} drawn past the diagram's edge and may be cut off`)
      }
      // A line ends at the rim of the nodes it joins, so it never runs through a node drawn without a fill.
      const rim = (node, toward) => {
        const dx = toward.x - node.x, dy = toward.y - node.y
        const length = Math.hypot(dx, dy) || 1
        const reach = node.shape === "box"
          ? Math.min(Math.abs(dx) > 0.001 ? (node.w || 150) / 2 / (Math.abs(dx) / length) : Infinity, Math.abs(dy) > 0.001 ? (node.h || 64) / 2 / (Math.abs(dy) / length) : Infinity)
          : node.r || 36
        return { x: node.x + (dx / length) * Math.min(reach, length / 2), y: node.y + (dy / length) * Math.min(reach, length / 2) }
      }
      // A node a line runs through looks joined to it (seen: p5's lines to p7 and p8 ran through p6, so no one could
      // tell which token each reached): said once per page, with the first few.
      const inside = (node, point, slack) => node.shape === "box"
        ? Math.abs(point.x - node.x) < (node.w || 150) / 2 * slack && Math.abs(point.y - node.y) < (node.h || 64) / 2 * slack
        : Math.hypot(point.x - node.x, point.y - node.y) < (node.r || 36) * slack
      const crossed = []
      for (const edge of edges) {
        const item = Array.isArray(edge) ? { from: edge[0], to: edge[1] } : edge
        const from = by[item.from], to = by[item.to]
        if (!from || !to) continue
        const bow = Number(item.curve) || 0
        const mx = (from.x + to.x) / 2, my = (from.y + to.y) / 2 - bow
        const a = rim(from, bow ? { x: mx, y: my - bow } : to), b = rim(to, bow ? { x: mx, y: my - bow } : from)
        svg.append(s("path", { class: `x-edge${item.dashed ? " x-dashed" : ""}`, d: bow ? `M ${a.x} ${a.y} Q ${mx} ${my - bow} ${b.x} ${b.y}` : `M ${a.x} ${a.y} L ${b.x} ${b.y}` }))
        if (item.label) svg.append(s("text", { class: "x-edge-label", x: mx, y: my - 14, text: item.label }))
        const along = Array.from({ length: 33 }, (_, index) => {
          const t = index / 32
          return { x: (1 - t) * (1 - t) * a.x + 2 * (1 - t) * t * mx + t * t * b.x, y: (1 - t) * (1 - t) * a.y + 2 * (1 - t) * t * (bow ? my - bow : my) + t * t * b.y }
        })
        const through = nodes.filter((node) => node !== from && node !== to && along.some((point) => inside(node, point, 0.8)))
        if (through.length) crossed.push(`${from.id} → ${to.id} through ${through.map((node) => node.id).join(", ")}`)
      }
      if (crossed.length && !crossWarned) {
        crossWarned = true
        console.warn(`kit.graph: ${crossed.length === 1 ? "a line runs" : `${crossed.length} lines run`} through a node it does not join (${crossed.slice(0, 3).join("; ")}${crossed.length > 3 ? "; …" : ""}): move the nodes off the line or bow it with curve`)
      }
      for (const node of nodes) {
        const r = node.r || 36
        const group = s("g", { class: "x-node", "data-tone": known("graph", node.tone) || "blue" })
        if (node.shape === "box") {
          const w = node.w || 150, hh = node.h || 64
          group.append(s("rect", { x: node.x - w / 2, y: node.y - hh / 2, width: w, height: hh, rx: 14 }))
        } else group.append(s("circle", { cx: node.x, cy: node.y, r }))
        group.append(s("text", { x: node.x, y: node.y + 1, text: node.label ?? node.id, style: node.fontSize ? { fontSize: `${node.fontSize}px` } : undefined }))
        svg.append(group)
        const below = node.y + (node.shape === "box" ? (node.h || 64) / 2 : r)
        ;[].concat(node.tag || []).forEach((line, index) =>
          svg.append(s("text", { class: "x-tag", "data-tone": node.tagTone, x: node.x, y: below + 52 + index * 38, text: line })),
        )
      }
      return into(parent, svg)
    },
  }

  const state = { module: undefined, values: {}, step: 0, playing: undefined }
  const options = (control) => (control.options || []).map((option) => (typeof option === "object" ? { value: String(option.value), label: String(option.label ?? option.value) } : { value: String(option), label: String(option) }))
  const controls = () => (state.module.controls || []).map((control) => ({ id: String(control.id), label: String(control.label ?? control.id), options: options(control) }))
  const count = (values) => {
    const steps = state.module.steps
    const value = typeof steps === "function" ? steps(values) : steps
    return Math.max(1, Math.min(64, Math.floor(Number(Array.isArray(value) ? value.length : value) || 1)))
  }
  const page = {}

  function draw() {
    const total = count(state.values)
    state.step = Math.max(0, Math.min(total - 1, state.step))
    page.stage.replaceChildren()
    const built = (made = [])
    // What render() put on the page and took off again (graph-steps measures text in a hidden box) was meant to go.
    const watch = new MutationObserver(() => {})
    watch.observe(document.documentElement, { childList: true, subtree: true })
    let caption, removed
    try {
      caption = state.module.render(page.stage, { step: state.step, steps: total, values: { ...state.values }, data: window.EXPLAINER_DATA ?? {}, kit })
    } finally {
      made = null
      removed = new Set(watch.takeRecords().flatMap((record) => [...record.removedNodes]))
      watch.disconnect()
    }
    const loose = built.filter((node) => !node.parentNode && !removed.has(node) && (node.childElementCount || node.textContent.trim()))
    if (loose.length && (page.stage.childElementCount || page.stage.textContent.trim())) {
      // Built and never put anywhere while the rest is on the stage (seen 2026-12-07: chips made with kit.h for a
      // row that stayed empty; the frames came out "drawn small" and the model went looking for why).
      if (!strayWarned) {
        strayWarned = true
        const names = [...new Set(loose.map((node) => `<${node.tagName.toLowerCase()}${typeof node.className === "string" && node.className.trim() ? "." + node.className.trim().split(/\s+/)[0] : ""}>`))].slice(0, 3).join(", ")
        const sample = loose.map((node) => node.textContent.replace(/\s+/g, " ").trim()).find(Boolean)
        console.warn(`render() built ${loose.length} element${loose.length === 1 ? "" : "s"} (${names}${sample ? `, "${sample.slice(0, 24)}"` : ""}) and never put ${loose.length === 1 ? "it" : "them"} on the page, so ${loose.length === 1 ? "it is" : "they are"} not shown: kit.h only makes an element; append it (parent.append(kit.h(...))) or pass it as a child (kit.h("div", {}, child))`)
      }
    } else if (loose.length) {
      page.stage.append(...loose)
      if (!looseWarned) {
        looseWarned = true
        const names = [...new Set(loose.map((node) => `<${node.tagName.toLowerCase()}>`))].slice(0, 3).join(", ")
        console.warn(`render() built ${names} and never put it on the stage; the kit put it there (write stage.append(...) next time)`)
      }
    }
    const [title, ...body] = String(caption ?? "").split("\n")
    page.caption.replaceChildren(...(title ? [h("div", { class: "x-caption-title", text: title })] : []), ...(body.length ? [h("div", { class: "x-caption-body", text: body.join("\n") })] : []))
    page.count.textContent = `${state.step + 1}/${total}`
    page.foot.hidden = total < 2
    page.previous.disabled = state.step === 0
    page.next.disabled = state.step === total - 1
    for (const button of page.controls.querySelectorAll(".x-option")) button.setAttribute("aria-pressed", String(state.values[button.dataset.control] === button.dataset.value))
    return String(caption ?? "")
  }
  const go = (step) => { state.step = step; draw() }

  function mount() {
    const title = document.title
    // The module's own styles stay (they were in the body, which the card replaces); other markup it put outside
    // render() would vanish, so the page says so.
    for (const style of document.body.querySelectorAll("style, link[rel=stylesheet]")) document.head.append(style)
    const leftover = [...document.body.children].filter((node) => !["SCRIPT", "TEMPLATE"].includes(node.tagName))
    if (leftover.length)
      console.warn(`markup outside render() is not shown (${leftover.map((node) => node.tagName.toLowerCase() + (node.id ? "#" + node.id : "")).join(", ")}): draw everything into the stage render() is given`)
    page.stage = h("div", { class: "x-stage" })
    page.caption = h("div", { class: "x-caption" })
    page.count = h("span", { class: "x-count" })
    page.previous = h("button", { class: "x-nav", onclick: () => go(state.step - 1) }, "‹", h("span", { text: document.documentElement.lang.startsWith("zh") ? "上一步" : "Back" }))
    page.next = h("button", { class: "x-nav x-primary", onclick: () => go(state.step + 1) }, h("span", { text: document.documentElement.lang.startsWith("zh") ? "下一步" : "Next" }), "›")
    page.foot = h("div", { class: "x-foot" }, page.previous, page.count, page.next)
    page.controls = h("div", { class: "x-controls" })
    for (const control of controls()) {
      state.values[control.id] = control.options[0]?.value
      page.controls.append(
        h("div", { class: "x-control" }, h("span", { class: "x-control-label", text: control.label }),
          h("div", { class: "x-options" }, control.options.map((option) =>
            h("button", { class: "x-option", "data-control": control.id, "data-value": option.value, text: option.label,
              onclick: () => { state.values[control.id] = option.value; state.step = 0; draw() } })))),
      )
    }
    const card = h("div", { class: "x-card" },
      h("div", { class: "x-head" }, h("div", { class: "x-title", text: title }), h("div", { class: "x-badge", text: state.module.badge || "" })),
      page.controls, page.stage, page.caption, page.foot)
    document.body.replaceChildren(card)
    page.card = card
    document.addEventListener("keydown", (event) => {
      if (event.key === "ArrowRight") go(state.step + 1)
      else if (event.key === "ArrowLeft") go(state.step - 1)
      else if (event.key === " ") {
        event.preventDefault()
        if (state.playing) { clearInterval(state.playing); state.playing = undefined }
        else state.playing = setInterval(() => go((state.step + 1) % count(state.values)), 1600)
      }
    })
    draw()
    // An animation (play: milliseconds per frame) runs by itself on the page; a click on the stage or the space key
    // pauses and resumes it.
    const play = Number(state.module.play)
    if (Number.isFinite(play) && play > 0) {
      const toggle = () => {
        if (state.playing) { clearInterval(state.playing); state.playing = undefined }
        else state.playing = setInterval(() => go((state.step + 1) % count(state.values)), Math.max(60, Math.min(2000, play)))
      }
      page.stage.addEventListener("click", toggle)
      toggle()
    }
  }

  // Helpers a module writes outside render() reach the kit by this name as well.
  window.kit = kit
  window.Explainer = {
    kit,
    define(module) {
      if (state.module) throw new Error("Explainer.define was called twice")
      if (!module || typeof module.render !== "function") throw new Error("Explainer.define needs a render(stage, context) function")
      state.module = module
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount)
      else mount()
    },
    /** For the frame renderer: what there is to capture. */
    describe() {
      if (!state.module) throw new Error("the page never called Explainer.define({ ... })")
      const list = controls()
      let variants = [{}]
      for (const control of list) variants = variants.flatMap((values) => control.options.map((option) => ({ ...values, [control.id]: option.value })))
      const play = Number(state.module.play)
      return { title: document.title, badge: state.module.badge || "", controls: list, variants: variants.map((values) => ({ values, steps: count(values) })),
        play: Number.isFinite(play) && play > 0 ? Math.max(60, Math.min(2000, Math.round(play))) : null }
    },
    /** For the frame renderer: draw one step of one variant as a frame and say where it is. */
    async show(values, step, height) {
      document.body.classList.add("x-capture")
      // Every frame of an explainer has one size: the tallest step's, so stepping never moves what is below it.
      page.card.style.minHeight = height ? `${height}px` : ""
      state.values = { ...values }
      state.step = step
      const caption = draw()
      await document.fonts.ready
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      const box = page.card.getBoundingClientRect()
      const empty = !page.stage.childElementCount && !page.stage.textContent.trim()
      return { caption, x: box.x, y: box.y, width: box.width, height: box.height, empty, ...(height ? { texts: texts(box), cut: cutBoxes(box) } : {}) }
    },
  }

  /**
   * The text the module drew on the stage, as laid out: where each piece is on the card, its colour, opacity and
   * size, and whether a box's edge (overflow) or the card's cuts it off. The renderer measures what is behind it in
   * the frame itself.
   */
  function texts(card) {
    const found = []
    const lines = linePoints()
    const walker = document.createTreeWalker(page.stage, NodeFilter.SHOW_TEXT)
    for (let node = walker.nextNode(); node && found.length < 300; node = walker.nextNode()) {
      const element = node.parentElement
      const text = node.textContent.replace(/\s+/g, " ").trim()
      if (!text || !element) continue
      const style = getComputedStyle(element)
      if (style.visibility !== "visible" || style.display === "none") continue
      const svg = element instanceof SVGElement
      const range = document.createRange()
      range.selectNodeContents(node)
      const rects = (svg ? [element.getBoundingClientRect()] : [...range.getClientRects()]).filter((rect) => rect.width >= 1 && rect.height >= 1)
      if (!rects.length) continue
      let alpha = 1
      for (let at = element; at && at !== page.card; at = at.parentElement) alpha *= Number(getComputedStyle(at).opacity)
      if (!(alpha >= 0.05)) continue
      found.push({
        text: text.slice(0, 48),
        rects: rects.slice(0, 4).map((rect) => [rect.x - card.x, rect.y - card.y, rect.width, rect.height]),
        color: svg ? style.fill : style.color,
        alpha,
        size: parseFloat(style.fontSize) || 0,
        clipped: cutOff(element, rects),
        covered: coveredBy(element, rects),
        crossed: crossedBy(lines, rects),
      })
    }
    return found
  }

  /**
   * Points along every line, polyline, polygon and path of the stage's drawings that is stroked and seen, in the page's
   * coordinates, about 3 CSS px apart. Seen 2026-11-23: an attention fan's dotted lines drawn to the centre of each
   * label, so every label had a line through it; a point test inside the text misses lines that thin.
   */
  function linePoints() {
    const points = []
    for (const shape of page.stage.querySelectorAll("line, polyline, polygon, path")) {
      if (points.length > 30000 || typeof shape.getTotalLength !== "function") continue
      const style = getComputedStyle(shape)
      if (style.stroke === "none" || !(parseFloat(style.strokeWidth) > 0) || style.visibility !== "visible" || !(Number(style.strokeOpacity) * Number(style.opacity) >= 0.2)) continue
      const matrix = shape.getScreenCTM()
      let length = 0
      try { length = shape.getTotalLength() } catch { continue }
      if (!matrix || !(length > 0)) continue
      const step = Math.max(3, length / 400)
      for (let at = 0; at <= length; at += step) {
        const point = shape.getPointAtLength(at)
        const seen = new DOMPoint(point.x, point.y).matrixTransform(matrix)
        points.push([seen.x, seen.y])
      }
    }
    return points
  }

  /** Whether lines of a drawing run through this text: points of them well inside its boxes (a line ending at its
   *  edge, or passing beside it, is fine). */
  function crossedBy(points, rects) {
    let inside = 0
    for (const rect of rects.slice(0, 4)) {
      const dx = rect.width * 0.12, dy = rect.height * 0.2
      for (const [x, y] of points)
        if (x > rect.x + dx && x < rect.right - dx && y > rect.y + dy && y < rect.bottom - dy) inside++
    }
    return inside >= 3
  }

  /**
   * Boxes and shapes the edge of the frame cuts off: an element drawn with a fill or a border (or a shape of a drawing)
   * that reaches past the card. Seen 2026-11-23: the "输入" box of a pipeline row half outside the frame; only text was
   * checked for being cut off.
   */
  function cutBoxes(card) {
    const found = []
    for (const element of page.stage.querySelectorAll("*")) {
      if (found.length >= 8) break
      const rect = element.getBoundingClientRect()
      if (rect.width < 2 || rect.height < 2 || rect.right <= card.x || rect.x >= card.right || rect.bottom <= card.y || rect.y >= card.bottom) continue
      if (rect.x >= card.x - 2 && rect.y >= card.y - 2 && rect.right <= card.right + 2 && rect.bottom <= card.bottom + 2) continue
      if (!drawn(element)) continue
      found.push(named(element))
    }
    return found
  }

  /** Whether an element shows as a box or a shape of its own: a fill, a border, a picture, or a drawing's shape. */
  function drawn(element) {
    if (element instanceof SVGSVGElement || element instanceof SVGGElement) return false
    if (element instanceof SVGElement) {
      const style = getComputedStyle(element)
      return style.visibility === "visible" && Number(style.opacity) > 0.05 && (style.fill !== "none" || style.stroke !== "none")
    }
    if (element instanceof HTMLImageElement || element instanceof HTMLCanvasElement) return true
    const style = getComputedStyle(element)
    if (style.visibility !== "visible" || !(Number(style.opacity) > 0.05)) return false
    const channels = (style.backgroundColor.match(/rgba?\(([^)]*)\)/) || [, ""])[1].split(/[\s,/]+/).filter(Boolean)
    const fill = channels.length > 3 ? parseFloat(channels[3]) : channels.length ? 1 : 0
    const border = ["Top", "Right", "Bottom", "Left"].some((side) => parseFloat(style[`border${side}Width`]) > 0 && style[`border${side}Style`] !== "none")
    return fill >= 0.2 || border || style.backgroundImage !== "none"
  }

  /**
   * What is drawn over this text, if anything: points inside it where the page's topmost element is neither the text's
   * own element nor one around or inside it, and draws something there (a fill, a picture, a shape, other text).
   * Seen 2026-11-23: a grid of token boxes laid over a row of labels ("MLP" under "p2"); text compared only with text
   * missed it, since the labels' and the boxes' words did not meet.
   */
  function coveredBy(element, rects) {
    let hits = 0, total = 0, by = ""
    for (const rect of rects.slice(0, 4)) {
      for (const [fx, fy] of [[0.5, 0.5], [0.2, 0.3], [0.8, 0.3], [0.2, 0.7], [0.8, 0.7]]) {
        total++
        const top = document.elementsFromPoint(rect.x + rect.width * fx, rect.y + rect.height * fy)[0]
        if (!top || top === element || element.contains(top) || top.contains(element) || !drawsOver(top)) continue
        hits++
        by = by || named(top)
      }
    }
    return total && hits / total >= 0.4 ? by : ""
  }

  /** Whether an element hides what is under it: a fill, a picture, a shape of a drawing, or words of its own. */
  function drawsOver(element) {
    if (element instanceof HTMLImageElement || element instanceof HTMLCanvasElement || element instanceof HTMLVideoElement) return true
    if (element instanceof SVGElement && !(element instanceof SVGSVGElement)) return true
    const style = getComputedStyle(element)
    const channels = (style.backgroundColor.match(/rgba?\(([^)]*)\)/) || [, ""])[1].split(/[\s,/]+/).filter(Boolean)
    const fill = channels.length > 3 ? parseFloat(channels[3]) : channels.length ? 1 : 0
    return fill * Number(style.opacity) >= 0.4 || style.backgroundImage !== "none" || Boolean((element.textContent || "").trim())
  }

  function named(element) {
    const text = (element.textContent || "").replace(/\s+/g, " ").trim()
    if (text) return JSON.stringify(text.slice(0, 24))
    const kind = typeof element.className === "string" && element.className.trim() ? "." + element.className.trim().split(/\s+/)[0] : ""
    return `<${element.tagName.toLowerCase()}${kind}>`
  }

  /** Whether a box that clips what overflows it (or the card) leaves part of these text boxes outside. */
  function cutOff(element, rects) {
    for (let at = element; at && at !== document.body; at = at.parentElement) {
      const style = getComputedStyle(at)
      if (at !== page.card && style.overflowX === "visible" && style.overflowY === "visible") continue
      const box = at.getBoundingClientRect()
      if (rects.some((rect) => rect.x < box.x - 1 || rect.y < box.y - 1 || rect.right > box.right + 1 || rect.bottom > box.bottom + 1)) return true
      if (at === page.card) return false
    }
    return false
  }
})()

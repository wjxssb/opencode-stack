// Explainer kit runtime. A module calls Explainer.define({ controls, steps, render }) once; the kit draws the page
// around it (title, option pills, caption, previous/next) and answers the renderer that turns it into frames.
(() => {
  const SVG = "http://www.w3.org/2000/svg"
  // The least and most of a list of any length, and of a few more numbers: spreading data into Math.min/Math.max overflows the stack
  // past ~100,000 values (review codex-10, finding 3), so no list of data is spread into a call.
  // Like Math.min/Math.max (numbers coerced, NaN wins), over a list of any length and then a few more numbers.
  const extreme = (pick) => (list, ...more) => {
    let found
    for (const part of [list, more]) for (const item of part) {
      const value = +item
      if (Number.isNaN(value)) return NaN
      if (found === undefined || pick(value, found)) found = value
    }
    return found === undefined ? pick(1, 0) ? -Infinity : Infinity : found
  }
  const least = extreme((a, b) => a < b), most = extreme((a, b) => a > b)
  // A number the module gives by name is a finite number, or the call stops naming it: NaN compared false everywhere and drew a
  // wrong scale with nothing said (review codex-10, finding 2).
  // a list given with a hole in it ([a, , b]) has its hole as undefined: every check and every drawing then meets the hole as a value that is
  // missing, never steps over it (review codex-38, finding 1: filter, flat and forEach skip holes, and a missing sample was joined across)
  const dense = (value) => Array.isArray(value) ? Array.from(value, dense)
    : value && typeof value === "object" && Object.getPrototypeOf(value) === Object.prototype ? Object.fromEntries(Object.entries(value).map(([k, v]) => [k, dense(v)])) : value
  const KINDS = ["line", "points", "area", "step", "bars"]
  const givenNumber = (where, name, value) => {
    // left out is undefined; null is a number that was lost (JSON writes NaN and Infinity as null), so it is named too (review codex-11, finding 1)
    if (value === undefined) return undefined
    const number = typeof value === "number" ? value : typeof value === "string" && value.trim() !== "" ? Number(value) : NaN
    if (!Number.isFinite(number)) throw new Error(`kit.${where}: ${name} is ${typeof value === "string" ? JSON.stringify(value) : String(value)}, not a finite number`)
    return number
  }
  // where an svg shape is: a number lost on the way (null from JSON, NaN, false, "") is named, never drawn at 0 or left out to 0
  // (review codex-37, finding 1: a measurement of null was drawn at zero)
  const PLACES = new Set(["cx", "cy", "r", "rx", "ry", "x", "y", "x1", "y1", "x2", "y2", "width", "height"])
  const set = (node, props) => {
    const html = !(node instanceof SVGElement)
    for (const [key, value] of Object.entries(props || {})) {
      if (!html && PLACES.has(key) && value !== undefined && (value === null || value === false || (typeof value === "number" && !Number.isFinite(value)) || (typeof value === "string" && !/\S/.test(value))))
        throw new Error(`kit.s("${node.localName}"): ${key} is ${typeof value === "string" ? JSON.stringify(value) : String(value)}, not a number`)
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
  let graphWarned = false, looseWarned = false, crossWarned = false, strayWarned = false, plotCount = 0
  const plotWarned = new Set()
  // One rule for every id the kit looks a thing up by (a rect for an overlap, a node for an edge, a control for its value). An id is a
  // string that is not empty or a finite number, keyed as text (1 and "1" are one id); null, undefined, "", NaN or an object is no id
  // and names nothing. A lookup is made from every item, hidden ones too; an id given to more than one item names nothing either. A
  // reference to no id, to an id given twice or to an id nothing has is said, and never resolved to anything (reviews codex-65 and
  // codex-66, finding 1: a hidden copy of rect "a", and then two rects of id null, made the overlap of a and b worked out from the
  // copy, an IoU of 0.20 or 0.11 where it is 1/3 or 1/4, unsaid).
  const idOf = (value) => (typeof value === "string" && value !== "") || (typeof value === "number" && Number.isFinite(value)) ? String(value) : null
  const lookup = (items, idOfItem) => {
    const by = new Map(), twice = new Set()
    for (const item of items) {
      const id = item ? idOf(idOfItem(item)) : null
      if (id === null) continue
      if (by.has(id)) twice.add(id)
      by.set(id, item)
    }
    return {
      twice,
      /** The item `ref` names, or why it names none. */
      find(ref) {
        const id = idOf(ref)
        if (id === null) return { why: `${ref === undefined ? "undefined" : JSON.stringify(ref)} is no id (an id is a string or a number)` }
        if (twice.has(id)) return { why: `${JSON.stringify(ref)} is the id of more than one` }
        return by.has(id) ? { item: by.get(id) } : { why: `nothing has the id ${JSON.stringify(ref)}` }
      },
    }
  }
  const listed = (ids) => [...ids].map((id) => JSON.stringify(id)).join(", ")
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

  // The live page answers the pointer (frames never see it): over a plot, a guide at the pointer with each series'
  // value there, or the nearest point's coordinates; the readout stays inside the plot.
  // A number given is said as it was given; a number read back from where the pointer is, with as many digits as that place
  // needs (review codex-4, finding 6: 10001 on [10000, 10002] was said as 10000).
  // Where a value lies along an axis (0 at its low end, 1 at its high end) and back: the one place every placement, read-back,
  // outside-the-domain and tick check asks. On a log axis it is worked as the logarithm of a ratio, through log1p and expm1 where
  // the two are close, so values 1e-5 apart at 1e9 stand where they are (review codex-17, finding 2: subtracting rounded logarithms
  // put a midpoint 77 px off), and the outside check is made in the axis's own units (finding 1: a linear slack let 0.001 on a log
  // axis from 1 be clipped unsaid).
  const logRatio = (a, b) => { const r = a / b; return r > 0.5 && r < 2 ? Math.log1p((a - b) / b) / Math.LN10 : Math.log10(r) }
  const fraction = (scale, value) => (scale.log ? (value > 0 ? logRatio(value, scale.low) / logRatio(scale.high, scale.low) : NaN) : (value - scale.low) / (scale.high - scale.low))
  const along = (scale, at) => (at <= 0 ? scale.low : at >= 1 ? scale.high
    : scale.log ? scale.low + scale.low * Math.expm1(at * logRatio(scale.high, scale.low) * Math.LN10) : scale.low + at * (scale.high - scale.low))
  const placeOf = fraction
  const given = (spec) => (value) => (typeof spec.format === "function" ? String(spec.format(value)) : String(value))
  const readBack = (spec, scale) => (value) => {
    if (typeof spec.format === "function") return String(spec.format(value))
    for (let p = 4; p <= 17; p++) { const said = String(+value.toPrecision(p)); if (Math.abs(placeOf(scale, +said) - placeOf(scale, value)) <= 1e-4) return said }
    return String(value)
  }
  function readout(svg, { left, top, plotW, plotH, width, X, Y, down, sx, sy, x, y, groups, boxes = [] }) {
    if (!groups.length && !boxes.length) return
    const fx = given(x), fy = given(y), rx = readBack(x, X), ry = readBack(y, Y)
    const invertY = (py) => invert(Y, down ? (py - top) / plotH : (top + plotH - py) / plotH)
    const invert = along  // the ends read back as they are given
    // where the drawn line is at the pointer, read back: interpolated as it is drawn, on log axes too (review codex-1, finding 8)
    // the segments as they are drawn, in their order (review codex-2, finding 8: sorting the points made segments nobody drew); where
    // more than one runs at the pointer, the one nearest it
    // A step's vertical legs are segments too, and on a vertical segment the dot stands where the pointer is, read back from there
    // (review codex-3, finding 6): the value said is always the one at the dot.
    const valueAt = ({ points, kind }, px, py) => {
      const at = points.map((point) => [sx(point[0]), sy(point[1]), point[1]])
      // a lone point of a line is where it is: met only by a pointer over it, as a segment's end is (review codex-13, finding 3)
      if (at.length === 1) return Math.abs(at[0][0] - px) <= 0.5 ? [at[0][1], at[0][2], true] : null
      const segments = kind === "step" ? at.slice(1).flatMap((b, i) => [[at[i], [b[0], at[i][1], at[i][2]]], [[b[0], at[i][1], at[i][2]], b]]) : at.slice(1).map((b, i) => [at[i], b])
      let best = null
      for (const [a, b] of segments) {
        if (px < Math.min(a[0], b[0]) - 0.5 || px > Math.max(a[0], b[0]) + 0.5) continue
        let found
        // vertical only where its ends share their x (a step's leg, two samples at one x): a steep segment under half a pixel wide is
        // read where the line is, never at the pointer's height (review codex-38, finding 2)
        if (b[0] === a[0]) {  // vertical: as high as the pointer, within the segment
          const y = Math.min(Math.max(py, Math.min(a[1], b[1])), Math.max(a[1], b[1]))
          found = y === a[1] ? [a[1], a[2], true] : y === b[1] ? [b[1], b[2], true] : [y, invertY(y)]
        } else if (a[1] === b[1]) found = [a[1], a[2], true]  // level: the value it was given
        else {
          // the dot where the line is; its value the given one at an end only where the two cannot be told apart on the axis (review
          // codex-6, finding 3: snapping half a pixel to an end said 0 at the middle of a steep segment)
          // within the segment only: the half pixel the pointer may stand past an end is not more line (review codex-7, finding 3)
          const along = Math.min(1, Math.max(0, (px - a[0]) / (b[0] - a[0])))
          const y = a[1] + (b[1] - a[1]) * along, value = invertY(y)
          const end = [a, b].find((e) => Math.abs(placeOf(Y, value) - placeOf(Y, e[2])) <= 1e-4)
          found = end ? [y, end[2], true] : [y, value]
        }
        if (!best || Math.abs(found[0] - py) < Math.abs(best[0] - py)) best = found
      }
      return best
    }
    const layer = s("g", { class: "x-plot-hover" })
    const hit = s("rect", { class: "x-plot-hit", x: left, y: top, width: plotW, height: plotH })
    HITS.add(hit)
    svg.append(hit, layer)
    const continuous = groups.filter((item) => !item.shape && ["line", "area", "step"].includes(item.kind))
    hit.addEventListener("pointerleave", () => layer.replaceChildren())
    hit.addEventListener("pointermove", (event) => {
      const box = svg.getBoundingClientRect()
      const scale = width / box.width
      // the pointer in the plot's own units through the svg's whole screen matrix (its viewBox, its alignment in a box of another shape, any
      // transform), not a scale of its width (review codex-43, finding 2: a taller box put 30 px of alignment above the plot, and the readout
      // read another point)
      const ctm = svg.getScreenCTM()
      const at = ctm && ctm.inverse ? new DOMPoint(event.clientX, event.clientY).matrixTransform(ctm.inverse()) : null
      const px = at && Number.isFinite(at.x) ? at.x : (event.clientX - box.left) * scale, py = at && Number.isFinite(at.y) ? at.y : (event.clientY - box.top) * scale
      layer.replaceChildren()
      const lines = []
      let gx = px
      // What the pointer is on is read first: a point within reach (of a series of points, a shape, a lone point of a line), then a box
      // it is inside; only off them does the guide read the lines across (review codex-16, finding 3: one line in a plot made its points
      // and boxes unreadable). A series hidden in the legend is not read.
      const shown = (item) => !item.group.classList.contains("x-off")
      const lone = (item) => continuous.includes(item) && item.points.length < 2
      let best = null
      for (const item of groups) {
        if (!shown(item) || (continuous.includes(item) && !lone(item))) continue
        for (const point of item.points) {
          const d = Math.hypot(sx(point[0]) - px, sy(point[1]) - py)
          if (d < 28 && (!best || d < best.d)) best = { d, point, item }
        }
      }
      const under = best ? null : boxes.filter(({ own }) => px >= own[0] && px <= own[2] && py >= own[1] && py <= own[3])
        .sort((a, b) => (a.own[2] - a.own[0]) * (a.own[3] - a.own[1]) - (b.own[2] - b.own[0]) * (b.own[3] - b.own[1]))[0]
      if (best) {
        gx = sx(best.point[0])
        layer.append(s("circle", { class: "x-plot-ring", "data-tone": best.item.tone, cx: gx, cy: sy(best.point[1]), r: 9 }))
        lines.push([best.item.tone, `${best.item.item.label ? best.item.item.label + "  " : ""}(${fx(best.point[0])}, ${fy(best.point[1])})`])
      } else if (under) {
        // Over a box: its corners, its size and its area, the smallest box the pointer is in first.
        const r = under.rect, w = Math.abs(r.x2 - r.x1), h = Math.abs(r.y2 - r.y1)
        layer.append(s("rect", { class: "x-plot-ring", "data-tone": under.tone, x: under.own[0] - 4, y: under.own[1] - 4, width: under.own[2] - under.own[0] + 8, height: under.own[3] - under.own[1] + 8, rx: 6 }))
        if (under.label) lines.push([under.tone, String(under.label)])
        lines.push([undefined, `(${fx(Math.min(r.x1, r.x2))}, ${fy(Math.min(r.y1, r.y2))}) – (${fx(Math.max(r.x1, r.x2))}, ${fy(Math.max(r.y1, r.y2))})`])
        // a size is a length of each axis, not a place on it: an axis's format is for places (a date, an offset), so a length is said in
        // its lengthFormat, or as a number where the axis has no format; the area only where both lengths are plain numbers of the data
        // (review codex-20, finding 3: "1 m × 1 m = 10000")
        const length = (spec, value) => (typeof spec.lengthFormat === "function" ? String(spec.lengthFormat(value)) : typeof spec.format === "function" ? null : String(value))
        const lw = length(x, w), lh = length(y, h), plain = typeof x.lengthFormat !== "function" && typeof y.lengthFormat !== "function"
        if (lw !== null && lh !== null) lines.push([undefined, plain ? `${lw} × ${lh} = ${String(w * h)}` : `${lw} × ${lh}`])
        else if (lw !== null || lh !== null) lines.push([undefined, lw !== null ? `width ${lw}` : `height ${lh}`])
      } else {
        const across = continuous.filter((item) => shown(item) && !lone(item))
        if (!across.length) return
        const value = invert(X, Math.min(1, Math.max(0, (px - left) / plotW)))
        layer.append(s("line", { class: "x-plot-guide", x1: px, x2: px, y1: top, y2: top + plotH }))
        lines.push([undefined, rx(value)])
        for (const item of across) {
          const found = valueAt(item, px, py)
          if (found === null || !Number.isFinite(found[1])) continue
          layer.append(s("circle", { class: "x-plot-dot", "data-tone": item.tone, cx: px, cy: found[0], r: 5 }))
          // a value the data gives (a level, a step's plateau, a lone point, an end) is said as given; one between them, read back
          // (review codex-5, finding 4: a level line at 10001 was said as 10000)
          lines.push([item.tone, `${item.item.label ? item.item.label + "  " : ""}${found[2] ? fy(found[1]) : ry(found[1])}`])
        }
        if (lines.length < 2) return
      }
      // The box stays inside the plot: long lines wrap to its room, and after the side is chosen both coordinates are held within
      // the plot (review codex-8, finding 3: a long label put the box 77 px left of the card).
      // every width is measured, set in the readout's own font: estimates by script ran Hangul and wide Latin past the figure (reviews
      // codex-33, finding 4, and codex-34, finding 3)
      const ruler = s("text", {}), rulerBox = s("g", { class: "x-plot-tip" })
      rulerBox.setAttribute("visibility", "hidden"), rulerBox.append(ruler), layer.append(rulerBox)
      const widths = new Map()
      const measure = (text) => {
        if (!widths.has(text)) { ruler.textContent = text; widths.set(text, ruler.getComputedTextLength()) }
        return widths.get(text)
      }
      // The box's frame is the plot when the whole readout fits in it; otherwise the whole figure, which is drawn around the plot anyway
      // (reviews codex-10 to codex-12: a strip of a plot ran the box outside it, gave it a negative width, or cut a coordinate short).
      const rowsIn = (space) => Math.floor((space - 8 - 12) / 20)
      const roomIn = (space) => Math.max(80, Math.min(360, space - 8)) - 24
      const wrapLine = (text, room) => {
        const parts = []
        // at a space where the line has one, so a word is never cut in two; a word longer than the line (or text without spaces, as
        // in Chinese) is broken where it fills it
        let part = ""
        for (const ch of [...text]) {
          if (part && ch !== " " && measure(part + ch) > room) {
            const space = part.lastIndexOf(" ")
            if (space > 0) parts.push(part.slice(0, space)), (part = part.slice(space + 1))
            else parts.push(part), (part = "")
          }
          part += ch
        }
        parts.push(part)
        return parts
      }
      const wrap = (room) => lines.flatMap(([tone, text], i) => wrapLine(text, room).map((piece) => [tone, piece, i]))
      const figureH = svg.viewBox.baseVal.height
      const inPlot = plotW - 8 >= 80 && wrap(roomIn(plotW)).length <= rowsIn(plotH)
      const [frameX, frameY, frameW, frameH] = inPlot ? [left, top, plotW, plotH] : [0, 0, width, figureH]
      if (rowsIn(frameH) < 1 || frameW - 8 < 80) return rulerBox.remove()
      const wrapped = wrap(roomIn(frameW))
      // Past what even the figure holds, whole values are dropped from the end, never part of one, and how many is said (review codex-9,
      // finding 4: six series ran 42 px below the plot; codex-12, finding 4: "(1, 0.1 (+2)").
      const fit = rowsIn(frameH)
      if (wrapped.length > fit) {
        const keep = fit - 1
        let rows = 0, last = -1
        for (const [, , i] of wrapped) if (i !== last) { const size = wrapped.filter((row) => row[2] === i).length; if (rows + size > keep) break; rows += size; last = i }
        // the line that counts them is wrapped like the rest, and the values kept make room for all of it (review codex-13, finding 5)
        const note = (hidden, space = fit - rows) => {
          const long = wrapLine(`+${hidden} more${svg.querySelector(".x-plot-legend") ? ": hide series in the legend" : ""}`, roomIn(frameW))
          return long.length <= space ? long : wrapLine(`+${hidden} more`, roomIn(frameW))
        }
        while (rows > 0 && rows + note(new Set(wrapped.slice(rows).map((row) => row[2])).size).length > fit) {
          const last = wrapped[rows - 1][2]
          while (rows > 0 && wrapped[rows - 1][2] === last) rows--
        }
        const hidden = new Set(wrapped.slice(rows).map((row) => row[2])).size
        wrapped.splice(rows, wrapped.length - rows, ...note(hidden).map((piece) => [undefined, piece, -1]))
      }
      const w = Math.min(frameW - 8, most(wrapped.map(([, text]) => measure(text))) + 24)
      rulerBox.remove()
      const h = wrapped.length * 20 + 12
      const side = gx + 14 + w > frameX + frameW ? gx - 14 - w : gx + 14
      const bx = Math.min(Math.max(side, frameX + 4), frameX + frameW - w - 4)
      const by = Math.max(frameY + 4, Math.min(py - h / 2, frameY + frameH - h - 4))
      const tip = s("g", { class: "x-plot-tip" })
      tip.append(s("rect", { x: bx, y: by, width: w, height: h, rx: 8 }))
      wrapped.forEach(([tone, text, i], row) => tip.append(s("text", { x: bx + 12, y: by + 22 + row * 20, "data-tone": tone, class: i || !continuous.length ? undefined : "x-plot-tip-head", text })))
      layer.append(tip)
    })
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
      const columns = most(values.map((row) => row.length))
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
      const nodeIds = lookup(nodes, (node) => node.id)
      const noIds = nodes.filter((node) => node && node.id !== undefined && idOf(node.id) === null)
      if (noIds.length) console.warn(`kit.graph: ${noIds.length > 1 ? `${noIds.length} nodes have ids` : "a node has id"} ${listed(new Set(noIds.map((node) => node.id)))}, which is no id (an id is a string or a number): give ${noIds.length > 1 ? "each" : "it"} an id of its own`)
      if (nodeIds.twice.size) console.warn(`kit.graph: node id${nodeIds.twice.size > 1 ? "s" : ""} ${listed(nodeIds.twice)} ${nodeIds.twice.size > 1 ? "are each" : "is"} given to more than one node (as text: 1 and "1" are one id): give each node an id of its own; an edge to it is not drawn`)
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
        const ends = [nodeIds.find(item.from), nodeIds.find(item.to)]
        if (!ends[0].item || !ends[1].item) {
          console.warn(`kit.graph: edge ${listed([item.from, item.to]).replace(", ", " → ")} is not drawn: ${ends.filter((end) => end.why).map((end) => end.why).join("; ")}`)
          continue
        }
        const [from, to] = ends.map((end) => end.item)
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
    /**
     * A plot on axes, every mark at its own coordinates: curves, points, areas, bars, and shapes (boxes, arrows,
     * reference lines, polygons, labels). The axes, ticks, grid, legend and margins are worked out for you.
     * x, y: { domain: [min, max] (default: what the data spans), label, ticks: count | [values], log, format(v) }
     * series: [{ points: [[x, y], …], kind: "line" | "points" | "area" | "step" | "bars", tone, label, dashed, width }]
     * shapes: [{ type: "rect", x1, y1, x2, y2, id, fill } | { type: "point", x, y } | { type: "arrow", from: [x, y], to: [x, y] }
     *   | { type: "hline", y } | { type: "vline", x } | { type: "polygon", points } | { type: "text", x, y, text }
     *   | { type: "overlap", of: [idA, idB] }]  each with tone, label, dashed; an overlap's label may say {iou} and {area}.
     * equal: one unit is as long across as down (geometry). down: y grows downward from the top (image coordinates).
     * Returns the <svg>; svg.sx(x) and svg.sy(y) give the place of a value, svg.iou(idA, idB) the overlap of two rects.
     */
    plot(parent, { width = 836, height = 460, x = {}, y = {}, series = [], shapes = [], equal = false, down = false, grid = true, legend, title } = {}) {
      width = givenNumber("plot", "width", width), height = givenNumber("plot", "height", height)
      for (const [name, value] of [["series", series], ["shapes", shapes]])
        if (!Array.isArray(value)) throw new Error(`kit.plot: ${name} is ${value === null ? "null" : typeof value}: give a list, or leave it out`)
      for (const [name, value] of [["x", x], ["y", y]])
        if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`kit.plot: ${name} is ${JSON.stringify(value)}: give { domain, label, ticks, log }, or leave it out`)
      ;[x, y, series, shapes] = [x, y, series, shapes].map(dense)
      // A plot computes with numbers from 1e-100 to 1e100 in size, and 0: within these, every span, ratio, product (an area, an IoU)
      // and tolerance it works out is held by a number, so it is drawn and read right. Beyond them it is said where, not drawn wrong
      // (reviews codex-3 to codex-16 found, one by one, places where 1e308 overflowed or 5e-324 underflowed). A person reads such
      // data in a unit (1e300 m, 1e-200 s) named in the axis label anyway.
      const sized = (where, value) => {
        if (Array.isArray(value)) return value.forEach((item, index) => sized(`${where}[${index}]`, item))
        if (value && typeof value === "object") return Object.entries(value).forEach(([key, item]) => sized(`${where}.${key}`, item))
        if (typeof value === "number" && Number.isFinite(value) && value !== 0 && !(Math.abs(value) >= 1e-100 && Math.abs(value) <= 1e100))
          throw new Error(`kit.plot: ${where} is ${value}: a plot computes with numbers from 1e-100 to 1e100 in size (and 0); give the data in a unit that brings it into that range, and name the unit in the axis label`)
      }
      sized("x", { domain: x.domain, ticks: x.ticks }), sized("y", { domain: y.domain, ticks: y.ticks }), sized("series", series), sized("shapes", shapes)
      for (const [name, spec] of [["x", x], ["y", y]]) {
        if (spec?.domain === undefined) continue
        if (!Array.isArray(spec.domain) || spec.domain.length !== 2)
          throw new Error(`kit.plot: ${name}.domain is ${JSON.stringify(spec.domain)}; give [min, max], or leave it out for what the data spans`)
        // both ends by index: forEach skips a hole ([, 100], Array(2)) (review codex-12, finding 1)
        for (const i of [0, 1])
          if (givenNumber("plot", `${name}.domain[${i}]`, spec.domain[i]) === undefined) throw new Error(`kit.plot: ${name}.domain[${i}] is missing, not a finite number`)
          else sized(`${name}.domain[${i}]`, Number(spec.domain[i]))  // the number it is taken as, a string's too (review codex-17, finding 3)
      }
      const warn = (text) => { if (!plotWarned.has(text)) { plotWarned.add(text); console.warn(`kit.plot: ${text}`) } }
      const finite = (value) => typeof value === "number" && Number.isFinite(value)
      const xs = [], ys = []
      series.forEach((item, index) => {
        // a number given for how a series is drawn is a finite number above 0, or the call stops naming it: NaN fell back to the
        // default unsaid (review codex-21, finding 5)
        // normalised once (a numeric string is its number), then held to the same range as every number of the plot (review codex-24,
        // finding 4: "1e101" passed where 1e101 was refused)
        for (const key of ["width", "r"]) {
          const value = givenNumber("plot", `series[${index}].${key}`, item[key])
          if (value === undefined) continue
          if (!(value > 0)) throw new Error(`kit.plot: series[${index}].${key} is ${item[key]}: give a number above 0`)
          sized(`series[${index}].${key}`, value)
        }
        // a kind not drawn here is named, not drawn as a line (review codex-39, finding 3: "bar" drew a line and no bars, unsaid)
        if (item.kind !== undefined && !KINDS.includes(item.kind))
          throw new Error(`kit.plot: series[${index}].kind is ${JSON.stringify(item.kind)}: give one of ${KINDS.map((k) => JSON.stringify(k)).join(", ")}${item.kind === "bar" ? ' ("bars" draws bars)' : ""}`)
        const points = Array.isArray(item.points) ? item.points : []
        if (!Array.isArray(item.points)) warn(`series ${item.label || index} has no points (points: [[x, y], …], computed in code)`)
        const bad = points.filter((point) => !Array.isArray(point) || !finite(point[0]) || !finite(point[1]))
        if (bad.length) warn(`series ${item.label || index} has ${bad.length} ${bad.length > 1 ? "points that are" : "point that is"} not two finite numbers (first: ${JSON.stringify(bad[0])}): they are left out`)
        for (const point of points) if (Array.isArray(point) && finite(point[0]) && finite(point[1])) xs.push(point[0]), ys.push(point[1])
      })
      // Bars stand on their baseline and are as wide as they are drawn: an automatic domain holds both (review codex-3, finding 5: the
      // lowest bar of 2, 3, 4 had no height, and the outer two were cut in half at the axis).
      // One spacing for all bars of the plot, used both for how wide they are drawn and for the room an automatic domain leaves at its
      // ends (review codex-4, finding 2: each series had its own); on a log y axis room below the lowest bar, which would have no height.
      const barPoints = series.filter((item) => item.kind === "bars" && Array.isArray(item.points))
        .flatMap((item) => item.points.filter((point) => Array.isArray(point) && finite(point[0]) && finite(point[1])))
      const barAcross = [...new Set(barPoints.map((point) => point[0]).filter((value) => !x.log || value > 0))].sort((a, b) => a - b)
      const barStep = x.log ? least(barAcross.slice(1).map((value, i) => value / barAcross[i]), 10)
        : least(barAcross.slice(1).map((value, i) => value - barAcross[i]), barAcross.length > 1 ? Infinity : 1)
      if (barAcross.length) {
        if (!Array.isArray(y.domain) && !y.log) ys.push(0)
        const lowest = least(barPoints.map((point) => point[1]).filter((value) => value > 0))
        if (!Array.isArray(y.domain) && y.log && Number.isFinite(lowest)) ys.push(lowest / 10)
        if (!Array.isArray(x.domain)) xs.push(...(x.log ? [barAcross[0] / Math.sqrt(barStep), barAcross[barAcross.length - 1] * Math.sqrt(barStep)]
          : [barAcross[0] - barStep / 2, barAcross[barAcross.length - 1] + barStep / 2]))
      }
      // Every shape checked once, before it counts for the domain or is painted: one that cannot be drawn where its numbers are is
      // named and left out, never dropped unsaid or let through to fail later (review codex-8, finding 2: a point at Infinity vanished
      // unsaid; a polygon with no points yet threw).
      const pair = (point) => Array.isArray(point) && finite(point[0]) && finite(point[1])
      const wrong = (shape) => {
        if (!shape || typeof shape !== "object") return "is not an object"
        const fields = (...names) => names.filter((name) => !finite(shape[name]))
        switch (shape.type) {
          case "rect": { const bad = fields("x1", "y1", "x2", "y2"); return bad.length ? `has ${bad.join(", ")} not finite numbers` : null }
          case "point": case "text": { const bad = fields("x", "y"); return bad.length ? `has ${bad.join(", ")} not finite numbers` : null }
          case "hline": return finite(shape.y) ? null : "has y not a finite number"
          case "vline": return finite(shape.x) ? null : "has x not a finite number"
          case "arrow": return pair(shape.from) && pair(shape.to) ? null : "needs from and to as [x, y], finite numbers"
          case "polygon": {
            const points = Array.isArray(shape.points) ? shape.points : []
            if (points.length < 3) return `has ${points.length} point${points.length === 1 ? "" : "s"}; a polygon needs 3 or more`
            const bad = points.filter((point) => !pair(point))
            return bad.length ? `has ${bad.length} point${bad.length > 1 ? "s" : ""} not two finite numbers (first: ${JSON.stringify(bad[0])})` : null
          }
          case "overlap": return Array.isArray(shape.of) && shape.of.length === 2 ? null : "needs of: [idA, idB]"
          default: return `has type ${JSON.stringify(shape.type)}, not rect, point, text, arrow, hline, vline, polygon or overlap`
        }
      }
      shapes = (Array.isArray(shapes) ? shapes : []).filter((shape, index) => {
        const why = wrong(shape)
        if (why) warn(`shape ${shape && shape.id !== undefined ? JSON.stringify(shape.id) : index}${shape && shape.label ? ` ("${shape.label}")` : ""} ${why}: it is left out`)
        return !why
      })
      const rects = []  // { id, box } of every rect drawn, hidden ones too
      shapes.forEach((shape, index) => {
        const r = shape ? givenNumber("plot", `shapes[${index}].r`, shape.r) : undefined
        if (r === undefined) return
        if (!(r > 0)) throw new Error(`kit.plot: shapes[${index}].r is ${shape.r}: give a number above 0`)
        sized(`shapes[${index}].r`, r)
      })
      for (const shape of shapes) {
        if (shape.type === "rect") {
          if (![shape.x1, shape.y1, shape.x2, shape.y2].every(finite)) { warn(`rect ${shape.id || shape.label || ""} needs four numbers x1, y1, x2, y2`); continue }
          if (shape.x1 > shape.x2 || shape.y1 > shape.y2) warn(`rect ${shape.id || shape.label || "without an id"} has x1 > x2 or y1 > y2: its corners were swapped`)
          const box = { x1: Math.min(shape.x1, shape.x2), x2: Math.max(shape.x1, shape.x2), y1: Math.min(shape.y1, shape.y2), y2: Math.max(shape.y1, shape.y2) }
          rects.push({ id: shape.id, box })
          xs.push(box.x1, box.x2), ys.push(box.y1, box.y2)
        } else if (shape.type === "point" || shape.type === "text") finite(shape.x) && finite(shape.y) && (xs.push(shape.x), ys.push(shape.y))
        else if (shape.type === "arrow") for (const end of [shape.from, shape.to]) Array.isArray(end) && (xs.push(end[0]), ys.push(end[1]))
        else if (shape.type === "polygon") for (const point of shape.points || []) xs.push(point[0]), ys.push(point[1])
        else if (shape.type === "hline" && finite(shape.y)) ys.push(shape.y)
        else if (shape.type === "vline" && finite(shape.x)) xs.push(shape.x)
      }
      /* Exact numbers: { n: BigInt, e } is n * 2^e. Every finite number is one exactly; sums, differences and products of them are exact. */
      const exact = {
        zero: { n: 0n, e: 0 },
        of(value) {
          if (value === 0) return { n: 0n, e: 0 }
          const view = new DataView(new ArrayBuffer(8)); view.setFloat64(0, value)
          const bits = view.getBigUint64(0), sign = bits >> 63n ? -1n : 1n, field = Number((bits >> 52n) & 0x7ffn), fraction = bits & 0xfffffffffffffn
          return field === 0 ? { n: sign * fraction, e: -1074 } : { n: sign * (fraction | 0x10000000000000n), e: field - 1075 }
        },
        align(p, q) { const e = Math.min(p.e, q.e); return [p.n << BigInt(p.e - e), q.n << BigInt(q.e - e), e] },
        add(p, q) { const [a, b, e] = exact.align(p, q); return { n: a + b, e } },
        sub(p, q) { const [a, b, e] = exact.align(p, q); return { n: a - b, e } },
        mul(p, q) { return { n: p.n * q.n, e: p.e + q.e } },
        /** p / q rounded once to the nearest number: 64 bits of quotient and a sticky bit for what is left, so the one rounding is right */
        ratio(p, q) {
          if (p.n === 0n) return 0
          const negative = (p.n < 0n) !== (q.n < 0n), a = p.n < 0n ? -p.n : p.n, b = q.n < 0n ? -q.n : q.n
          const shift = Math.max(0, 66 + b.toString(2).length - a.toString(2).length)
          const top = a << BigInt(shift)
          let whole = top / b, sticky = top % b === 0n ? 0n : 1n, power = p.e - q.e - shift - 1
          // a quotient longer than a number holds is cut to 66 bits first, what is cut off kept in the sticky bit: converted whole it would
          // be Infinity before its power brings it back (review codex-51, finding 2: areas of 5e199 and 1e200 came out as Infinity)
          const extra = whole.toString(2).length - 66
          if (extra > 0) {
            if (whole & ((1n << BigInt(extra)) - 1n)) sticky = 1n
            whole >>= BigInt(extra), power += extra
          }
          let value = Number((whole << 1n) | sticky)
          while (power > 0) { const step = Math.min(power, 1000); value *= 2 ** step; power -= step }
          while (power < 0) { const step = Math.max(power, -1000); value *= 2 ** step; power -= step }
          return negative ? -value : value
        },
        number(p) { return exact.ratio(p, { n: 1n, e: 0 }) },
      }
      const rectIds = lookup(rects, (rect) => rect.id)
      const noIds = rects.filter((rect) => rect.id !== undefined && idOf(rect.id) === null)
      if (noIds.length) warn(`${noIds.length > 1 ? `${noIds.length} rects have ids` : "a rect has id"} ${listed(new Set(noIds.map((rect) => rect.id)))}, which is no id (an id is a string or a number): give ${noIds.length > 1 ? "each" : "it"} an id of its own, or none`)
      if (rectIds.twice.size) warn(`rect id${rectIds.twice.size > 1 ? "s" : ""} ${listed(rectIds.twice)} ${rectIds.twice.size > 1 ? "are each" : "is"} given to more than one rect, hidden ones included (as text: 1 and "1" are one id): give each rect an id of its own; an overlap of it is not worked out`)
      /** Why two rects named have no overlap worked out, or null when they both name one rect. */
      const unnamed = (a, b) => [rectIds.find(a), rectIds.find(b)].filter((end) => end.why).map((end) => end.why).join("; ") || null
      const overlapOf = (a, b) => {
        if (unnamed(a, b)) return null
        const one = rectIds.find(a).item.box, two = rectIds.find(b).item.box
        const box = { x1: Math.max(one.x1, two.x1), y1: Math.max(one.y1, two.y1), x2: Math.min(one.x2, two.x2), y2: Math.min(one.y2, two.y2) }
        // The ratio is worked out exactly and rounded once: every corner is a number held exactly as an integer times a power of two, so the
        // sides, areas, overlap and union are exact too (BigInt), and only their ratio is rounded to the nearest number. Rounding on the way
        // lost what told the boxes apart: the sum of two areas (review codex-49, finding 2) and then the product of a side (review codex-50,
        // finding 2: widths .01 and .010000000000000002 at a height of 1.7 both made an area of .017, and an IoU of exactly 1).
        const side = (low, high) => { const d = exact.sub(exact.of(high), exact.of(low)); return d.n > 0n ? d : exact.zero }
        const areaOf = (r) => exact.mul(side(r.x1, r.x2), side(r.y1, r.y2))
        const overlapExact = exact.mul(side(box.x1, box.x2), side(box.y1, box.y2))
        const unionExact = exact.sub(exact.add(areaOf(one), areaOf(two)), overlapExact)
        const area = exact.number(overlapExact), union = exact.number(unionExact)
        const iou = unionExact.n > 0n ? exact.ratio(overlapExact, unionExact) : NaN
        // a ratio below the smallest normal number keeps fewer digits than a number has: said, not given as if it were right (review
        // codex-19, finding 2: 7.29e-324 came out as 4.94e-324)
        if (!Number.isFinite(iou) || !Number.isFinite(area) || !Number.isFinite(union) || (iou === 0) !== (area === 0) || (iou !== 0 && Math.abs(iou) < 2.2250738585072014e-308))
          warn(`overlap of ${a} and ${b}: its ratio cannot be held in a number at this size: scale the boxes`)
        return { ...box, area, union, iou }
      }
      // Ticks given that the axis cannot put where their number is (not a finite number, not above 0 on a log axis, outside the
      // domain) are named, not dropped unsaid (review codex-7, finding 4).
      const givenTicks = (spec, name, low, high, log) => {
        const kept = [], left = []
        for (const value of spec.ticks) {
          const where = finite(value) && (!log || value > 0) ? fraction({ low, high, log }, value) : NaN
          ;(where >= -1e-9 && where <= 1 + 1e-9 ? kept : left).push(value)
        }
        if (left.length) warn(`${left.length} of the ticks given on ${name} cannot stand on it (${left.slice(0, 3).map(String).join(", ")}${left.length > 3 ? ", …" : ""}): ${log ? "a log axis holds numbers above 0 within its domain" : "ticks are finite numbers within the domain"}; they are left out`)
        return kept
      }
      const axis = (spec, values, name) => {
        const log = !!spec.log
        // a count given is a count, on a log axis as on any: null (a count JSON lost) or words are named, never taken for the
        // default (reviews codex-27 and codex-28, finding 5 and 4)
        const given = Array.isArray(spec.ticks) ? undefined : givenNumber("plot", `${name}.ticks`, spec.ticks)
        if (given !== undefined && !(given >= 1 && given <= 200)) throw new Error(`kit.plot: ${name}.ticks is ${given}: give a count from 1 to 200, or the list of ticks`)
        // an automatic domain holds the ticks given as well as the data
        if (!Array.isArray(spec.domain) && Array.isArray(spec.ticks)) values = [...values, ...spec.ticks.filter((value) => finite(value) && (!log || value > 0))]
        let [low, high] = Array.isArray(spec.domain) && spec.domain.length === 2 ? spec.domain.map(Number) : [least(values), most(values)]
        if (!finite(low) || !finite(high)) [low, high] = [0, 1]
        if (low > high) {  // review codex-2, finding 3: a log domain given high to low was replaced by another one, unsaid
          warn(`${name}.domain runs from ${low} down to ${high}: it is drawn from ${high} up to ${low}${name === "y" ? " (for y downward, give down: true)" : ""}`)
          ;[low, high] = [high, low]
        }
        if (Array.isArray(spec.domain)) {
          // in the axis's own units: a log axis's slack is a ratio (values not above 0 are named on their own below)
          const outside = values.filter((value) => { const where = log && !(low > 0) ? NaN : fraction({ low, high, log }, value); return where < -1e-9 || where > 1 + 1e-9 })
          if (outside.length) warn(`${outside.length} ${outside.length > 1 ? "values" : "value"} on ${name} ${outside.length > 1 ? "lie" : "lies"} outside its domain [${low}, ${high}] (first: ${outside[0]}): ${outside.length > 1 ? "they are" : "it is"} cut off at the axis`)
        }
        if (log) {
          // every positive value where it is (review codex-1, finding 4: below 1e-12 they were moved together, unsaid)
          const positive = values.filter((value) => value > 0)
          const below = values.filter((value) => value <= 0).length
          if (below) warn(`${below} ${below > 1 ? "values" : "value"} on the log ${name} axis ${below > 1 ? "are" : "is"} not above 0: ${below > 1 ? "they are" : "it is"} left out`)
          if (!(low > 0)) {
            low = positive.length ? least(positive) : high > 0 ? high / 1000 : 1
            if (Array.isArray(spec.domain)) warn(`a log ${name} axis starts above 0: its domain starts at ${low}`)
          }
          if (!(high > low)) [low, high] = high * 10 <= Number.MAX_VALUE ? [low, low * 10] : [low / 10, low]  // finite either way (review codex-2, finding 7)
          if (!Array.isArray(spec.domain)) {  // an automatic log axis runs from a power of ten to a power of ten: its ends are ticks, nothing touches them
            const down = 10 ** Math.floor(Math.log10(low) + 1e-9), up = 10 ** Math.ceil(Math.log10(high) - 1e-9)
            if (down > 0 && Number.isFinite(up) && up > down) [low, high] = [down, up]
          }
          const ticks = []
          const first = Math.floor(Math.log10(low)), last = Math.min(first + 400, Math.ceil(Math.log10(high)))
          // compared as powers, where nothing overflows (review codex-3, finding 9: 10 ** 309 <= MAX_VALUE * 1.001 held, as Infinity)
          // a power is a tick where it falls inside the axis, judged along the axis: a domain far narrower than a power of ten puts the
          // nearest power a whole axis away, however close its logarithm (review codex-27, finding 4: 1e9 on 1000000001..1000000002)
          // along the axis as the axis places it (fraction: logRatio, exact near 1), never by subtracting logarithms, which rounds a
          // domain 1e90·(1 + 1e-14) to 1e90·(1 + 1e-12) into one that holds 1e90 (review codex-29, finding 2)
          const along = (value) => fraction({ low, high, log: true }, value)
          for (let power = first; power <= last; power++) if (Number.isFinite(10 ** power) && along(10 ** power) >= -1e-9 && along(10 ** power) <= 1 + 1e-9) ticks.push(10 ** power)
          // fewer than two powers of ten inside: its ends say where it runs too, each away from a power already there
          if (ticks.length < 2) for (const end of [low, high]) if (ticks.every((tick) => Math.abs(along(tick) - along(end)) > 0.08)) ticks.push(end)
          ticks.sort((a, b) => a - b)
          // as many as asked (ticks: a count), ten at the most when none is: every k-th power from the first, the ends of a thin axis kept
          // (review codex-38, finding 3: 201 powers on 1e-100 .. 1e100 with ticks: 3)
          const want = Math.max(1, given === undefined ? 10 : Math.round(given))
          const step = Math.ceil((ticks.length - 1) / want)
          const thinned = ticks.length - 1 > want ? ticks.filter((_, i) => i % step === 0) : ticks
          return { low, high, log, ticks: Array.isArray(spec.ticks) ? givenTicks(spec, name, low, high, true) : thinned }
        }
        // a constant is given room relative to its size, so the room is there at any size (review codex-39, finding 1: ±1 around 1e18 is
        // no room at all, and every tick was NaN)
        if (low === high) { const room = Math.max(1, Math.abs(low) / 10); low -= room, high += room }
        if (!(high > low) || !Number.isFinite(high - low)) throw new Error(`kit.plot: the ${name} axis has no room between ${low} and ${high}: give ${name}.domain`)
        const count = given === undefined ? 5 : Math.round(given)
        const raw = (high - low) / Math.max(1, count)
        const magnitude = 10 ** Math.floor(Math.log10(raw))
        const step = [1, 2, 2.5, 5, 10].map((factor) => factor * magnitude).find((value) => value >= raw * 0.999) || 10 * magnitude
        if (!Array.isArray(spec.domain)) low = Math.floor(low / step + 1e-9) * step, high = Math.ceil(high / step - 1e-9) * step
        let ticks = Array.isArray(spec.ticks) ? givenTicks(spec, name, low, high, false) : []
        if (!ticks.length) {
          // counted from the first, never summed: a step below what a number at this size can hold would never move on (review codex-1, finding 6)
          const first = Math.ceil(low / step - 1e-9), count = Math.min(200, Math.floor(high / step + 1e-9) - first)
          // at a number's full precision (15 places clear only the noise of the multiplication), and only where it falls inside the
          // axis: 12 places moved 1000000000016's tick to 1000000000020, a third of an axis outside (review codex-30, finding 2)
          for (let i = 0; i <= count; i++) ticks.push(Math.abs(first + i) < 1e-9 ? 0 : +((first + i) * step).toPrecision(15))
          ticks = ticks.filter((tick) => { const at = fraction({ low, high, log: false }, tick); return at >= -1e-9 && at <= 1 + 1e-9 })
          ticks = [...new Set(ticks)]
          if (ticks.length < 2 || !(high > low) || low + step === low) {
            warn(`the values on ${name} differ by less than a number of their size can show apart (${low} to ${high}): give ${name}.domain, or plot the differences`)
            ticks = [low]
          }
        }
        return { low, high, log, ticks, step }
      }
      const X = axis(x, xs.length ? xs : [0, 1], "x"), Y = axis(y, ys.length ? ys : [0, 1], "y")
      // a tick says the number it stands at, all of it (review codex-1, finding 5: a tick at 0.125 said 0.1, one at 20000 said 1e4)
      const plain = (value) => (Math.abs(value) >= 1e6 || (value !== 0 && Math.abs(value) < 1e-4) ? value.toExponential().replace(/\.?0+e/, "e").replace("e+", "e") : String(value))
      const format = (spec, scale) => (value) => (typeof spec.format === "function" ? String(spec.format(value)) : scale.label(value))
      // The labels of an axis tell its ticks apart, each saying the number it stands at: fixed decimals where they do, else as few
      // significant digits as do (review codex-2, finding 2: every tick of [0, 1e-7] said 0.000000).
      // Given ticks too, and log axes (review codex-3, finding 4: two given ticks 5e-13 apart both said 1). A power of ten on a log axis
      // far from 1 says 1e<power>.
      for (const [scale, spec, name] of [[X, x, "x"], [Y, y, "y"]]) {
        const sorted = [...new Set(scale.ticks)].sort((a, b) => a - b)
        const gap = scale.step || least(sorted.slice(1).map((v, i) => v - sorted[i]).filter((d) => d > 0), Infinity)
        // every label, the short ones and the last resort alike, stands where its number is drawn (review codex-5, finding 1: a lone tick at
        // 1000000.0001 said 1e6, a quarter of the axis away): 1e<power> only where it does, and the last resort the number as it is given
        const near = (v, said) => Math.abs(placeOf(scale, Number(said)) - placeOf(scale, v)) <= 1e-4
        const power = (v) => { const p = Math.round(Math.log10(v)); return scale.log && v > 0 && (v >= 1e6 || v < 1e-3) && near(v, `1e${p}`) ? `1e${p}` : null }
        const digits = scale.step ? Math.max(0, -Math.floor(Math.log10(scale.step) + 1e-9)) + (String(scale.step / 10 ** Math.floor(Math.log10(scale.step))).includes(".") ? 1 : 0) : null
        const ways = [...(digits !== null && digits <= 6 && Math.abs(scale.high) < 1e6 && Math.abs(scale.low) < 1e6 ? [(v) => v.toFixed(digits)] : []),
          ...Array.from({ length: 17 }, (_, p) => (v) => power(v) || (v === 0 ? "0" : plain(+v.toPrecision(p + 1))))]
        // a label stands where the number it says would be drawn, within a ten-thousandth of the axis (review codex-4, finding 4)
        const fits = (way) => new Set(sorted.map(way)).size === sorted.length && sorted.every((v) => near(v, way(v)))
        scale.label = ways.find(fits) || ((v) => power(v) || String(v))
        if (typeof spec.format !== "function" && !fits(scale.label))
          warn(`the ticks on ${name} cannot be told apart by their numbers: give ${name}.format, or plot the differences`)
      }
      const fx = format(x, X), fy = format(y, Y)
      // Text is measured before it is placed: a CJK character is about one em wide, a Latin one a little over half.
      const measure = (text, size) => [...String(text)].reduce((sum, char) => sum + (/[⺀-鿿가-힯＀-￯　-〿]/.test(char) ? 1.02 : /[A-Z0-9MW@%]/.test(char) ? 0.64 : 0.56) * size, 0)
      const named = series.filter((item) => item.label)
      const showLegend = legend ?? named.length > 1
      const tickWidth = most(Y.ticks.map((value) => measure(fy(value), 13)), 10)
      // The y axis's name stands level above it (a turned name is read sideways, and CJK turned is hard to read).
      const pad = { top: (title ? 34 : 12) + (showLegend ? 30 : 0) + (y.label ? 26 : 0) + 10, right: 28, bottom: 34 + (x.label ? 26 : 0), left: tickWidth + 18 }
      let plotW = width - pad.left - pad.right, plotH = height - pad.top - pad.bottom
      // within the plot's range of numbers, spans and places are plain differences
      const span = (scale) => (scale.log ? logRatio(scale.high, scale.low) : scale.high - scale.low)
      const at = fraction
      if (equal) {
        const unit = Math.min(plotW / span(X), plotH / span(Y))
        plotW = unit * span(X), plotH = unit * span(Y)
        // at one unit, an axis whose span is far smaller than the other's is drawn flat: said, not drawn as a line nobody can read
        for (const [name, size] of [["x", plotW], ["y", plotH]])
          if (!(size >= 4 && Number.isFinite(size))) throw new Error(`kit.plot: with equal, the ${name} axis is ${size.toPrecision(2)} px long, too short to read: its span is too small next to the other's at one unit; leave equal out or give the axes comparable spans`)
      }
      // An axis narrower than numbers tell apart at its length: next to its far end, two numbers that follow each other stand more than a
      // pixel apart, so a place between them cannot be read or said (review codex-18, finding 3: on [1, 1 + 2^-52] the middle read 1).
      for (const [name, scale, length] of [["x", X, plotW], ["y", Y, plotH]]) {
        const far = Math.max(Math.abs(scale.low), Math.abs(scale.high)), ulp = far > 0 ? 2 ** (Math.floor(Math.log2(far)) - 52) : Number.MIN_VALUE
        const apart = scale.log ? (length * ulp) / (scale.high * Math.LN10 * logRatio(scale.high, scale.low)) : (length * ulp) / (scale.high - scale.low)
        if (apart > 1) warn(`the ${name} axis [${scale.low}, ${scale.high}] is narrower than numbers tell apart at this size: numbers that follow each other stand ${apart.toFixed(1)} px apart, so a place between them cannot be read; widen the domain, or give the values less a common offset and name it in the axis label`)
      }
      const left = pad.left + (width - pad.left - pad.right - plotW) / 2, top = pad.top
      const sx = (value) => left + at(X, value) * plotW
      const sy = (value) => (down ? top + at(Y, value) * plotH : top + plotH - at(Y, value) * plotH)
      // data-x-plot: where a kit plot came from, kept by any copy of it (a copy is said, not passed over: plotAreas)
      const svg = s("svg", { class: "x-plot", "data-x-plot": "", viewBox: `0 0 ${width} ${height}`, role: "img", style: { maxWidth: `${width}px`, marginInline: "auto" } })
      const clip = `x-plot-clip-${++plotCount}`
      const clipShape = s("rect", { x: left - 2, y: top - 2, width: plotW + 4, height: plotH + 4 })
      const defs = s("defs", {}, s("clipPath", { id: clip }, clipShape))
      svg.append(defs)
      if (title) svg.append(s("text", { class: "x-plot-title", x: left, y: 22, text: title }))
      const ground = s("g", { class: "x-plot-axes" })
      for (const value of X.ticks) {
        const px = sx(value)
        if (grid) ground.append(kitMade(GRIDS, s("line", { class: "x-plot-grid", x1: px, x2: px, y1: top, y2: top + plotH })))
        ground.append(s("text", { class: "x-plot-tick", x: px, y: top + plotH + 20, "text-anchor": "middle", text: fx(value) }))
      }
      for (const value of Y.ticks) {
        const py = sy(value)
        if (grid) ground.append(kitMade(GRIDS, s("line", { class: "x-plot-grid", x1: left, x2: left + plotW, y1: py, y2: py })))
        ground.append(s("text", { class: "x-plot-tick", x: left - 8, y: py + 4.5, "text-anchor": "end", text: fy(value) }))
      }
      ground.append(s("line", { class: "x-plot-axis", x1: left, x2: left + plotW, y1: top + plotH, y2: top + plotH }))
      ground.append(s("line", { class: "x-plot-axis", x1: left, x2: left, y1: top, y2: top + plotH }))
      if (x.label) ground.append(s("text", { class: "x-plot-label", x: left + plotW / 2, y: height - 10, "text-anchor": "middle", text: x.label }))
      if (y.label) ground.append(s("text", { class: "x-plot-label", x: Math.max(4, left - tickWidth - 8), y: top - 16, text: y.label }))
      svg.append(ground)
      const marks = s("g", { "clip-path": `url(#${clip})` })
      const tops = s("g")
      // a dot whose centre lies in the plot is drawn whole, on its edge too; what runs outside the plot stays cut at its edge
      const loose = s("g")
      // the names of series and shapes, and their leaders, stand in a layer of their own: a name is not data, and a plot whose
      // marks are all hidden is bare though its names show (review codex-15, finding 1). A text shape is data and stays in tops.
      const notes = s("g")
      PLOT_DATA.set(svg, [marks, loose, tops]), PLOT_AREA.set(svg, { x: left, y: top, width: plotW, height: plotH }), PLOTS_DRAWN.push(svg)
      // the plot's own clip, as the kit draws it: what it cuts off is the kit's drawing, no mark lost (plotReference draws it again)
      KIT_CLIPS.set(marks, { clip: clipShape.parentNode, html: clipShape.parentNode.outerHTML, rect: [left - 2, top - 2, plotW + 4, plotH + 4] })
      const whole = (cx, cy) => cx >= left - 0.5 && cx <= left + plotW + 0.5 && cy >= top - 0.5 && cy <= top + plotH + 0.5
      svg.append(marks, loose, tops, notes)
      // Labels are placed one by one, each where it covers no earlier label, no tick and no axis.
      const taken = [...X.ticks.map((value) => [sx(value) - measure(fx(value), 13) / 2 - 2, top + plotH + 6, measure(fx(value), 13) + 4, 18]),
        ...Y.ticks.map((value) => [left - 8 - measure(fy(value), 13) - 2, sy(value) - 9, measure(fy(value), 13) + 4, 18])]
      // ...and where no curve, edge or reference line of the plot runs through it: every drawn line is kept as segments.
      const segments = []
      // only the part inside the plot is where a label could meet it, and only that is looked at (review codex-1, finding 7: a point a
      // million units off the plot made 191 million samples)
      const inside = ([x1, y1, x2, y2]) => {
        let t0 = 0, t1 = 1
        const dx = x2 - x1, dy = y2 - y1
        for (const [p, q] of [[-dx, x1 - left], [dx, left + plotW - x1], [-dy, y1 - top], [dy, top + plotH - y1]]) {
          if (p === 0) { if (q < 0) return null; continue }
          const r = q / p
          if (p < 0) t0 = Math.max(t0, r)
          else t1 = Math.min(t1, r)
          if (t0 > t1) return null
        }
        return [x1 + dx * t0, y1 + dy * t0, x1 + dx * t1, y1 + dy * t1]
      }
      const along = (points) => {
        for (let i = 1; i < points.length; i++) {
          const piece = [...points[i - 1], ...points[i]].every(Number.isFinite) && inside([...points[i - 1], ...points[i]])
          if (piece) segments.push(piece)
        }
      }
      const outline = (x1, y1, x2, y2) => along([[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]])
      let dots = null
      const crossing = (box) => {
        if (!dots) {
          dots = []
          for (const [x1, y1, x2, y2] of segments) {
            const n = Math.max(1, Math.ceil(Math.hypot(x2 - x1, y2 - y1) / 4))
            for (let i = 0; i <= n; i++) dots.push([x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n])
          }
        }
        return dots.some(([px, py]) => px > box[0] - 2 && px < box[0] + box[2] + 2 && py > box[1] - 2 && py < box[1] + box[3] + 2)
      }
      const free = (box) => box[0] >= left + 2 && box[1] >= top + 2 && box[0] + box[2] <= left + plotW - 2 && box[1] + box[3] <= top + plotH - 2 &&
        !taken.some((other) => box[0] < other[0] + other[2] && other[0] < box[0] + box[2] && box[1] < other[1] + other[3] && other[1] < box[1] + box[3]) &&
        !crossing(box)
      const queue = []
      const label = (...args) => queue.push(args)
      // A label is put at the first free place: beside its anchor where the caller prefers, then on rings further out
      // (with a leader line back to what it names). A box's label never sits inside another box: it would read as that
      // box's name.
      const areas = []
      const inOther = (box, allow) => allow !== undefined && areas.some((area) => !allow.includes(area.id) &&
        box[0] < area.box[2] - 2 && area.box[0] + 2 < box[0] + box[2] && box[1] < area.box[3] - 2 && area.box[1] + 2 < box[1] + box[3])
      const place = (text, px, py, tone, prefer = ["ne", "nw", "se", "sw", "e", "w", "n", "s"], leader = false, { box: own, allow, data = false, item } = {}) => {
        const layer = data ? tops : notes
        const mark = (node) => (item && (node.setAttribute("data-item", item[0]), node.setAttribute("data-name", item[1])), node)
        const size = 14, w = measure(text, size) + 8, h = 20, gap = 10
        const compass = { ne: [px + gap, py - gap - h], nw: [px - gap - w, py - gap - h], se: [px + gap, py + gap], sw: [px - gap - w, py + gap],
          e: [px + gap + 2, py - h / 2], w: [px - gap - 2 - w, py - h / 2], n: [px - w / 2, py - gap - h - 4], s: [px - w / 2, py + gap + 4] }
        const candidates = []
        if (own) {
          const [x1, y1, x2, y2] = own
          candidates.push([x1, y1 - h - 5], [x2 - w, y1 - h - 5], [x1, y2 + 5], [x2 - w, y2 + 5], [x1 + 7, y1 + 6], [x2 - w - 7, y1 + 6], [x1 + 7, y2 - h - 6], [x2 - w - 7, y2 - h - 6])
        }
        for (const name of prefer) candidates.push(compass[name])
        const near = candidates.length
        for (let radius = 30; radius <= 340; radius += 16)
          for (let k = 0; k < 16; k++) {
            const angle = -Math.PI / 2 + (k % 2 ? 1 : -1) * Math.ceil(k / 2) * Math.PI / 8
            candidates.push([px + radius * Math.cos(angle) * 1.4 - w / 2, py + radius * Math.sin(angle) - h / 2])
          }
        // A leader from the anchor to a label further out must not run through another label or a tick.
        const reaches = ([bx, by], i) => {
          if (i < near && !leader) return true
          const cx = bx + w / 2, cy = by + h / 2
          const ex = Math.max(bx, Math.min(px, bx + w)), ey = Math.max(by, Math.min(py, by + h))
          if (Math.hypot(cx - px, cy - py) <= 26) return true
          for (let k = 1; k < 24; k++) {
            const qx = px + (ex - px) * k / 24, qy = py + (ey - py) * k / 24
            if (taken.some((other) => qx > other[0] && qx < other[0] + other[2] && qy > other[1] && qy < other[1] + other[3])) return false
          }
          return true
        }
        let index = candidates.findIndex(([bx, by], i) => free([bx, by, w, h]) && !inOther([bx, by, w, h], allow) && reaches([bx, by], i))
        if (index < 0) index = candidates.findIndex(([bx, by], i) => free([bx, by, w, h]) && reaches([bx, by], i))
        let box
        if (index < 0) {
          box = [Math.min(Math.max(2, compass.ne[0]), width - w - 2), Math.min(Math.max(2, compass.ne[1]), height - h - 2), w, h]
          warn(`no free place for the label "${text}": it may cover another label or a line; shorten it or give the plot more room`)
        } else box = [...candidates[index], w, h]
        taken.push(box)
        const cx = box[0] + box[2] / 2, cy = box[1] + box[3] / 2
        if ((leader || index >= near) && Math.hypot(cx - px, cy - py) > 26) {
          const ex = Math.max(box[0], Math.min(px, box[0] + box[2])), ey = Math.max(box[1], Math.min(py, box[1] + box[3]))
          layer.append(mark(s("line", { class: "x-plot-leader", "data-tone": tone, x1: px, y1: py, x2: ex, y2: ey })))
        }
        layer.append(mark(s("text", { class: "x-plot-text", "data-tone": tone, x: cx, y: cy + 5, "text-anchor": "middle", text })))
      }
      const toneOf = (item, index) => known("grid", item.tone) || ["blue", "amber", "green", "purple", "red"][index % 5]
      const groups = [], hoverBoxes = []
      series.forEach((item, index) => {
        const tone = toneOf(item, index)
        const points = (item.points || []).filter((point) => Array.isArray(point) && finite(point[0]) && finite(point[1]) && (!X.log || point[0] > 0) && (!Y.log || point[1] > 0))
        if (!points.length) {
          if (Array.isArray(item.points)) warn(`series ${item.label || index} has no point it can draw: nothing of it is shown`)
          return
        }
        const kind = item.kind || "line"
        // every series and every shape is a data item of its own: the frame check sees each one, not only the plot's data as a whole
        // (review codex-18, finding 1: a second series hidden by a style passed because the first one showed)
        const name = item.label ? `series "${item.label}"` : `series ${index + 1}`
        const group = s("g", { class: "x-plot-series", "data-item": `series:${index}`, "data-name": name }), free = s("g", { class: "x-plot-series", "data-item": `series:${index}`, "data-name": name })
        marks.append(group), loose.append(free)
        groups[index] = { group, item, points, tone, kind, free }
        const dot = (cx, cy, r) => (whole(cx, cy) ? free : group).append(s("circle", { class: "x-plot-dot", "data-tone": tone, cx, cy, r }))
        // drawn at the places sx and sy give, unrounded: the readout reads back the line as drawn (review codex-39, finding 4: a path
        // rounded to 0.01 px stood 28 px from the value read on a segment 0.02 px wide)
        const path = points.map((point, i) => `${i ? "L" : "M"} ${sx(point[0])} ${sy(point[1])}`).join(" ")
        const base = sy(Y.log ? Y.low : Math.min(Math.max(0, Y.low), Y.high))
        const screen = points.map((point) => [sx(point[0]), sy(point[1])])
        if (kind === "line" || kind === "area") along(screen)
        if (kind === "step") along(screen.flatMap((point, i) => (i ? [[point[0], screen[i - 1][1]], point] : [point])))
        if (kind === "area") {
          const fill = s("path", { class: "x-plot-area", "data-tone": tone, d: `${path} L ${sx(points[points.length - 1][0])} ${base} L ${sx(points[0][0])} ${base} Z` })
          // an area with nothing between its line and its base (one point, or every point on the base) fills nothing: no mark to be seen,
          // as a bar of 0 is none; its line and dots are (review codex-26, finding 4; codex-27: its outline lay on the axis)
          // only what provably fills nothing: every point at one x, or every point on the base. An area is never summed by its signed
          // size, where lobes above and below the base cancel (review codex-28, finding 2: a fill crossing zero was taken for none)
          if (screen.every(([x]) => Math.abs(x - screen[0][0]) < 0.01) || screen.every(([, y]) => Math.abs(y - base) < 0.01)) ZERO.add(fill)
          group.append(fill)
        }
        if (kind === "bars") {
          // as wide as the nearest two bars of the plot lie apart where they are drawn, on a log axis too (review codex-1, finding 9)
          const at0 = barAcross[0], apart = Math.abs((X.log ? sx(at0 * barStep) : sx(at0 + barStep)) - sx(at0))
          const barW = Math.max(3, Math.min(apart, plotW / 4) * 0.7)
          for (const [vx, vy] of points) {
            const bar = s("rect", { class: "x-plot-bar", "data-tone": tone, "data-x": vx, "data-y": vy, x: sx(vx) - barW / 2, y: Math.min(sy(vy), base), width: barW, height: Math.abs(base - sy(vy)) })
            // a bar of 0 stands at its base with no height: the kit's own zero, not a mark to be seen (review codex-21, finding 3)
            if (!(Math.abs(base - sy(vy)) > 0)) ZERO.add(bar)
            group.append(bar)
            taken.push([sx(vx) - barW / 2, Math.min(sy(vy), base), barW, Math.abs(base - sy(vy))])
          }
        } else if (kind === "points") for (const [vx, vy] of points) {
          const r = item.r === undefined ? 5 : Number(item.r)
          dot(sx(vx), sy(vy), r)
          taken.push([sx(vx) - r - 1, sy(vy) - r - 1, 2 * r + 2, 2 * r + 2])
        }
        else {
          const d = kind === "step" ? points.map((point, i) => i ? `H ${sx(point[0])} V ${sy(point[1])}` : `M ${sx(point[0])} ${sy(point[1])}`).join(" ") : path
          group.append(s("path", { class: `x-plot-line${item.dashed ? " x-dashed" : ""}`, "data-tone": tone, d, style: item.width !== undefined ? { strokeWidth: `${Number(item.width)}px` } : undefined }))
          if (points.length === 1) {  // one point of a line is a dot, not an empty path (review codex-1, finding 10)
            dot(sx(points[0][0]), sy(points[0][1]), 5)
            taken.push([sx(points[0][0]) - 6, sy(points[0][1]) - 6, 12, 12])
          }
        }
        if (item.label && !showLegend) {
          const last = points[points.length - 1]
          label(item.label, sx(last[0]), sy(last[1]), tone, ["w", "nw", "sw", "n", "s"], true)
        }
      })
      const shapeName = (shape, index) => (shape.label || shape.text ? `${shape.type || "shape"} "${shape.label || shape.text}"` : `shape ${index + 1} (${shape.type})`)
      for (const [index, shape] of shapes.entries()) {
        // what this shape draws is marked as its item, whichever way the iteration ends
        const counts = [marks, loose, tops].map((layer) => layer.childElementCount)
        try {
        if (shape.hidden) continue  // named for what refers to it (an overlap), not painted in this step (review codex-4, finding 7)
        const tone = known("grid", shape.tone) || "amber"
        const dashed = shape.dashed ? " x-dashed" : ""
        if (shape.type === "rect" && [shape.x1, shape.y1, shape.x2, shape.y2].every(finite)) {
          const x1 = sx(Math.min(shape.x1, shape.x2)), x2 = sx(Math.max(shape.x1, shape.x2)), y1 = sy(Math.min(shape.y1, shape.y2)), y2 = sy(Math.max(shape.y1, shape.y2))
          marks.append(s("rect", { class: `x-plot-shape${dashed}${shape.fill === false ? " x-hollow" : ""}`, "data-tone": tone, x: Math.min(x1, x2), y: Math.min(y1, y2), width: Math.abs(x2 - x1), height: Math.abs(y2 - y1), rx: 3 }))
          const own = [Math.min(x1, x2), Math.min(y1, y2), Math.max(x1, x2), Math.max(y1, y2)]
          outline(...own)
          hoverBoxes.push({ own, tone, label: shape.label || shape.id, rect: shape })
          areas.push({ id: shape.id ?? `#${areas.length}`, box: own })
          if (shape.label) label(shape.label, own[0], own[1], tone, [], false, { box: own, allow: [shape.id ?? `#${areas.length - 1}`] })
        } else if (shape.type === "overlap") {
          // an IoU said with places enough that an overlap is never said as none, nor a near-whole one as whole (review codex-39, finding 2)
          const iouText = (v) => {
            if (v === 0 || v === 1) return String(v)
            for (let d = 2; d <= 20; d++) { const s = v.toFixed(d); if (Number(s) !== 0 && Number(s) !== 1) return s }
            // nearer 0 or 1 than 20 places tell: the number as it round-trips, which is never 0 or 1 (review codex-40, finding 1)
            return String(v)
          }
          const box = overlapOf(...shape.of)
          if (!box) {
            const why = unnamed(...shape.of)
            // an id given twice is said once, for the rect
            if (!(why || "").split("; ").every((part) => / is the id of more than one$/.test(part))) warn(`overlap of ${JSON.stringify(shape.of)} is not worked out: ${why || "name two rects by their id"}`)
            continue
          }
          if (box.area > 0) marks.append(s("rect", { class: "x-plot-overlap", "data-tone": tone, x: sx(box.x1), y: Math.min(sy(box.y1), sy(box.y2)), width: sx(box.x2) - sx(box.x1), height: Math.abs(sy(box.y2) - sy(box.y1)) }))
          if (shape.label) {
            const text = String(shape.label).replace(/\{iou\}/g, Number.isFinite(box.iou) ? iouText(box.iou) : "?").replace(/\{area\}/g, String(+box.area.toPrecision(4))).replace(/\{union\}/g, String(+box.union.toPrecision(4)))
            // what an overlap works out (its IoU, its area) is data, though it is text: a plot of an overlap of 0 shows only it (review codex-16, finding 1)
            label(text, sx((box.x1 + box.x2) / 2), (sy(box.y1) + sy(box.y2)) / 2, tone, ["n", "s"], true, { allow: shape.of, data: true, item: [`shape:${index}`, shapeName(shape, index)] })
          }
        } else if (shape.type === "point" && finite(shape.x) && finite(shape.y)) {
          tops.append(s("circle", { class: "x-plot-dot", "data-tone": tone, cx: sx(shape.x), cy: sy(shape.y), r: shape.r || 6 }))
          groups.push({ group: tops, item: { label: shape.label }, points: [[shape.x, shape.y]], tone, kind: "points", shape: true })
          taken.push([sx(shape.x) - 7, sy(shape.y) - 7, 14, 14])
          if (shape.label) label(shape.label, sx(shape.x), sy(shape.y), tone)
        } else if (shape.type === "arrow" && Array.isArray(shape.from) && Array.isArray(shape.to)) {
          along([[sx(shape.from[0]), sy(shape.from[1])], [sx(shape.to[0]), sy(shape.to[1])]])
          const [ax, ay, bx, by] = [sx(shape.from[0]), sy(shape.from[1]), sx(shape.to[0]), sy(shape.to[1])]
          tops.append(s("line", { class: `x-plot-arrow${dashed}`, "data-tone": tone, x1: ax, y1: ay, x2: bx, y2: by }))
          // its head is a mark of its own, drawn and registered with the arrow, never a marker painted from the defs: an arrow whose
          // head is hidden or taken off is an arrow with a mark missing, not a line (review codex-62, finding 2). The shape is the
          // marker's it replaces: 7 stroke widths (2.5) across 10 units, its tip 1 unit past the end, its base 9 units back.
          const length = Math.hypot(bx - ax, by - ay)
          if (length > 0) {
            const unit = 0.7 * 2.5, [ux, uy] = [(bx - ax) / length, (by - ay) / length], [nx, ny] = [-uy * 5 * unit, ux * 5 * unit]
            const [tx, ty, cx, cy] = [bx + ux * unit, by + uy * unit, bx - ux * 9 * unit, by - uy * 9 * unit]
            tops.append(s("path", { class: "x-plot-head", "data-tone": tone, d: `M ${cx + nx} ${cy + ny} L ${tx} ${ty} L ${cx - nx} ${cy - ny} Z` }))
          }
          if (shape.label) label(shape.label, (sx(shape.from[0]) + sx(shape.to[0])) / 2, (sy(shape.from[1]) + sy(shape.to[1])) / 2, tone, ["n", "s", "ne", "nw", "se", "sw"])
        } else if (shape.type === "hline" && finite(shape.y)) {
          marks.append(s("line", { class: `x-plot-ref${dashed}`, "data-tone": tone, x1: left, x2: left + plotW, y1: sy(shape.y), y2: sy(shape.y) }))
          along([[left, sy(shape.y)], [left + plotW, sy(shape.y)]])
          if (shape.label) label(shape.label, left + plotW - 4, sy(shape.y), tone, ["nw", "sw", "w"])
        } else if (shape.type === "vline" && finite(shape.x)) {
          marks.append(s("line", { class: `x-plot-ref${dashed}`, "data-tone": tone, x1: sx(shape.x), x2: sx(shape.x), y1: top, y2: top + plotH }))
          along([[sx(shape.x), top], [sx(shape.x), top + plotH]])
          if (shape.label) label(shape.label, sx(shape.x), top + 6, tone, ["se", "sw", "e", "w"])
        } else if (shape.type === "polygon" && Array.isArray(shape.points)) {
          along([...shape.points, shape.points[0]].map((point) => [sx(point[0]), sy(point[1])]))
          marks.append(s("polygon", { class: `x-plot-shape${dashed}`, "data-tone": tone, points: shape.points.map((point) => `${sx(point[0])},${sy(point[1])}`).join(" ") }))
          if (shape.label) { const p = shape.points[0]; label(shape.label, sx(p[0]), sy(p[1]), tone) }
        } else if (shape.type === "text" && finite(shape.x) && finite(shape.y)) label(String(shape.text ?? shape.label ?? ""), sx(shape.x), sy(shape.y), shape.tone ? tone : undefined, ["e", "ne", "se", "w", "n", "s"], false, { data: true, item: [`shape:${index}`, shapeName(shape, index)] })
        } finally {
          ;[marks, loose, tops].forEach((layer, at) => { for (const node of [...layer.children].slice(counts[at])) node.setAttribute("data-item", `shape:${index}`), node.setAttribute("data-name", shapeName(shape, index)) })
        }
      }
      for (const args of queue) place(...args)
      // what the plot drew, item by item, kept apart from the page: an item whose nodes are later removed is still checked, and found
      // drawn nowhere (review codex-19, finding 1: removing a series took it out of the check)
      // and how many marks each is drawn with: one mark removed of a series is a part of it missing (review codex-20, finding 1)
      const drawn = new Map()
      for (const layer of [marks, loose, tops]) for (const node of layer.querySelectorAll("[data-item]")) {
        const key = node.getAttribute("data-item"), entry = drawn.get(key) || { key, name: node.getAttribute("data-name"), marks: 0, nodes: [], leaves: [] }
        // a bar or area the kit drew at 0 is no mark to be seen: not counted when drawn, so its removal is no mark missing (review
        // codex-33, finding 3)
        // each node and mark is kept by its identity: a mark moved anywhere in the svg is still the item's (review codex-35, finding 1:
        // a circle raised to the svg's end left its group and was counted missing, and stayed in the "no data" frame)
        const own = leaves(node)
        entry.marks += own.filter((leaf) => !ZERO.has(leaf)).length
        entry.nodes.push(node)
        for (const leaf of own) entry.leaves.push(leaf)  // one by one: a series of 150 000 marks is no argument list (review codex-36, finding 1)
        drawn.set(key, entry)
      }
      PLOT_ITEMS.set(svg, [...drawn.values()])
      if (showLegend && named.length) {
        let lx = left
        series.forEach((item, index) => {
          if (!item.label) return
          const tone = toneOf(item, index)
          const ly = (title ? 34 : 12) + 14
          // On the live page a click on a legend entry dims its series and back, to follow one line among several.
          const key = s("g", { class: "x-plot-key-item", onclick: () => {
            const off = !key.classList.contains("x-off")
            key.classList.toggle("x-off", off)
            groups[index]?.group.classList.toggle("x-off", off)
            groups[index]?.free?.classList.toggle("x-off", off)
          } })
          const keyHit = s("rect", { class: "x-plot-hit", x: lx - 6, y: ly - 13, width: 30 + measure(item.label, 14) + 12, height: 26 })
          HITS.add(keyHit)
          key.append(keyHit,
            // the key looks like the series: a dot for points, a block for bars, a line for the rest
            item.kind === "points" ? s("circle", { class: "x-plot-dot", "data-tone": tone, cx: lx + 11, cy: ly, r: 5 })
              : item.kind === "bars" ? s("rect", { class: "x-plot-bar", "data-tone": tone, x: lx + 4, y: ly - 7, width: 14, height: 14, rx: 2 })
                : s("line", { class: `x-plot-line x-plot-key${item.dashed ? " x-dashed" : ""}`, "data-tone": tone, x1: lx, x2: lx + 22, y1: ly, y2: ly }),
            s("text", { class: "x-plot-legend", x: lx + 30, y: ly + 5, text: item.label }))
          svg.append(key)
          lx += 30 + measure(item.label, 14) + 26
        })
        if (lx > width) warn("the legend is wider than the plot: shorten the series labels")
      }
      // a plot with nothing on it is not a figure, whatever its axes fill (review codex-11, finding 2)
      readout(svg, { left, top, plotW, plotH, width, X, Y, down, sy, sx, x, y, groups: groups.filter(Boolean), boxes: hoverBoxes })
      // the helpers a module places its own marks with take only a number on the axis: a value lost on the way (null, false, "", NaN)
      // or one a log axis cannot hold is named, never placed at 0 (review codex-37, finding 1)
      const helper = (name, scale, place) => (value) => {
        const number = value === undefined ? NaN : givenNumber("plot", `svg.${name}'s value`, value)
        if (!Number.isFinite(number)) throw new Error(`kit.plot: svg.${name} was given ${String(value)}, not a finite number`)
        if (scale.log && !(number > 0)) throw new Error(`kit.plot: svg.${name}(${number}) on a log axis, which holds only numbers above 0`)
        // the same range the data is held to (review codex-40, finding 2)
        sized(`svg.${name}'s value`, number)
        // and the axis's domain: a mark placed beyond it is drawn off the plot, where no check sees it (review codex-43, finding 1)
        const slack = (scale.log ? Math.log10(scale.high / scale.low) : scale.high - scale.low) * 1e-9
        const along = scale.log ? Math.log10(number / scale.low) : number - scale.low, span = scale.log ? Math.log10(scale.high / scale.low) : scale.high - scale.low
        if (along < -slack || along > span + slack) warn(`svg.${name}(${number}) lies outside the ${name === "sx" ? "x" : "y"} axis (${scale.low} to ${scale.high}): a mark placed there is off the plot; widen ${name === "sx" ? "x" : "y"}.domain or leave the value out`)
        return place(number)
      }
      svg.sx = helper("sx", X, sx), svg.sy = helper("sy", Y, sy)
      svg.iou = (a, b) => overlapOf(a, b)?.iou ?? NaN
      // Every mark measured where it was drawn against the numbers it stands for: what lies in the domain lies in the plot, a bar
      // whole and with a height where its value is not the baseline. Any number a case above did not foresee is said, not drawn
      // wrong unsaid (reviews codex-3 and codex-4: one case at a time was found otherwise).
      {
        const inside = (scale, value) => value >= scale.low && value <= scale.high && (!scale.log || value > 0)
        const baseValue = Y.log ? Y.low : Math.min(Math.max(0, Y.low), Y.high)
        const off = []
        groups.forEach((g) => {
          if (!g || g.shape) return
          for (const [vx, vy] of g.points) {
            if (!inside(X, vx) || !inside(Y, vy)) continue
            const px = sx(vx), py = sy(vy)
            if (![px, py].every(Number.isFinite) || px < left - 0.5 || px > left + plotW + 0.5 || py < top - 0.5 || py > top + plotH + 0.5) off.push(`(${vx}, ${vy})`)
          }
        })
        for (const bar of marks.querySelectorAll(".x-plot-bar")) {
          const [bx, by, bw, bh] = ["x", "y", "width", "height"].map((key) => +bar.getAttribute(key)), vy = +bar.dataset.y, vx = +bar.dataset.x
          if (!inside(X, vx) || !inside(Y, vy)) continue
          if (![bx, by, bw, bh].every(Number.isFinite) || bx < left - 0.5 || bx + bw > left + plotW + 0.5 || (bh < 1 && vy !== baseValue)) off.push(`bar (${vx}, ${vy})`)
        }
        if (off.length) warn(`${off.length} ${off.length > 1 ? "marks are" : "mark is"} not drawn whole where ${off.length > 1 ? "their numbers are" : "its numbers are"} (first: ${off[0]}): give x.domain and y.domain that hold them with room, or plot the differences`)
      }
      // What the kit drew that is not data: axes, ticks, grid, title, legend, the live-only layers, and the labels and leaders it placed
      // (its own, as they are now: nothing a module adds later is among them). The marks are read without these (FURNITURE): they lie
      // under the data or are placed clear of it, and are checked on their own (texts by the text checks).
      const furniture = [...tops.querySelectorAll(".x-plot-text, .x-plot-leader")]
      for (const child of svg.children) {
        if (child === defs || child === marks || child === loose || child === tops) continue
        if (child === ground || child === notes) furniture.push(...child.children)
        else furniture.push(child)
      }
      FURNITURE.set(svg, furniture)
      return into(parent, svg)
    },
    /**
     * A matrix coloured by value: a heat map with its row and column names, each cell's number in the colour that
     * reads on it, and a scale bar from min to max. values: 2-D array of numbers. rows, cols: names (optional).
     * tone: "blue" | "green" | "amber" | "red" | "purple" | "diverging" (blue below the middle, red above). min, max:
     * the scale's ends (default: the data's). digits: decimals shown (default: 0 for integers, else enough to tell the scale's tenths apart, 2 at the least). mark: [[r, c], …]
     * cells outlined. size: cell edge in px (default: what fits the stage). Returns the element.
     */
    // A list a module's data gives by name: what is left out takes the module's default, and anything else that is not a list is named,
    // never read as "left out" (review codex-13, finding 1: `series: null` drew the shared series, `values: null` kept the last matrix).
    list(name, value, fallback = []) {
      if (value === undefined) return fallback
      if (!Array.isArray(value)) throw new Error(`data ${name} is ${value === null ? "null" : JSON.stringify(value)?.slice(0, 60) ?? typeof value}: give a list, or leave it out`)
      return value
    },
    // The versions of a library module's data (data.variants, a list or an object): each label a string, each label its own, and a
    // version asked for that is not there is an error, never the first one in its place (review codex-5, finding 2: under 2026 the
    // frames held 2025's numbers, because a numeric label spread over the string one).
    versions(data) {
      const given = Array.isArray(data.variants) ? data.variants.map((item, index) => [item && item.label, item, index])
        : data.variants && typeof data.variants === "object" ? Object.entries(data.variants).map(([label, item], index) => [label, item, index]) : null
      if (!given) {
        // only a list or an object of versions is read; anything else given is named, not read as no versions (review codex-15, finding 2)
        if (data.variants !== undefined) throw new Error(`data.variants is ${data.variants === null ? "null" : JSON.stringify(data.variants) ?? typeof data.variants}: give a list of versions or an object of them by label, or leave variants out`)
        return null
      }
      if (!given.length) throw new Error("data.variants is empty: give at least one version, or leave variants out")
      // a version is an object or a list (its steps); anything else is named, never an empty version that takes the shared data
      // (review codex-14, finding 2: variants { B: null } drew the shared matrix)
      for (const [label, item, index] of given)
        if (!item || typeof item !== "object")
          throw new Error(`data.variants ${Array.isArray(data.variants) ? `[${index}]` : `"${label}"`} is ${item === null ? "null" : JSON.stringify(item) ?? typeof item}: give an object (what differs in that version) or a list of its steps`)
      const list = given.map(([label, item, index]) => ({ ...(Array.isArray(item) ? { steps: item } : item), label: String(label ?? index + 1) }))  // a version given as a list is its steps
      const seen = new Set()
      for (const item of list) {
        if (seen.has(item.label)) throw new Error(`two versions in data.variants are called "${item.label}": give each its own label`)
        seen.add(item.label)
      }
      return {
        list,
        control: (name) => ({ id: "version", label: name || "版本", options: list.map((item) => item.label) }),
        of(values) {
          const found = list.find((item) => item.label === String(values.version))
          if (!found) throw new Error(`there is no version "${values.version}" in data.variants (there are ${list.map((item) => `"${item.label}"`).join(", ")})`)
          return found
        },
      }
    },
    heatmap(parent, { values, rows, cols, tone = "blue", min, max, digits, mark = [], size, title, scale = true, text } = {}) {
      const warn = (message) => { if (!plotWarned.has(message)) { plotWarned.add(message); console.warn(`kit.heatmap: ${message}`) } }
      if (!Array.isArray(values) || !values.length) throw new Error("kit.heatmap: values must be a 2-D array of numbers")
      ;[values, rows, cols, mark] = [values, rows, cols, mark].map(dense)
      values = values.some((row) => Array.isArray(row)) ? values.map((row) => [].concat(row)) : [values]
      const columns = most(values.map((row) => row.length))
      if (values.some((row) => row.length !== columns)) warn(`rows have different lengths (${values.map((row) => row.length).join(", ")}): short rows are left empty at the end`)
      if (rows && rows.length !== values.length) warn(`${rows.length} row ${rows.length === 1 ? "name" : "names"} for ${values.length} rows`)
      if (cols && cols.length !== columns) warn(`${cols.length} column ${cols.length === 1 ? "name" : "names"} for ${columns} columns`)
      const flat = values.flat().filter((value) => typeof value === "number" && Number.isFinite(value))
      // nothing to draw is said, not drawn as a scale from Infinity to -Infinity (review codex-2, finding 10)
      if (!columns || !flat.length) throw new Error(`kit.heatmap: values has no ${columns ? "number" : "column"} to draw (${JSON.stringify(values).slice(0, 40)})`)
      if (flat.length < values.flat().length) warn(`${values.flat().length - flat.length} cell${values.flat().length - flat.length > 1 ? "s are" : " is"} not a number: drawn empty`)
      min = givenNumber("heatmap", "min", min), max = givenNumber("heatmap", "max", max), size = givenNumber("heatmap", "size", size), digits = givenNumber("heatmap", "digits", digits)
      const low = min ?? least(flat), high = max ?? most(flat)
      // within the scale's own size, however small it is (review codex-2, finding 5: 1e-12 hid values of 1e-15 twice the maximum)
      // within a part of the range's own width, and what a number at this size cannot hold apart (review codex-3, finding 1: a slack of the
      // ends' size let 1e9 + 2 pass a maximum of 1e9 + 1)
      // within a billionth of the range's own width (review codex-4, finding 1); a range too narrow for numbers of its size is said
      const slack = 2e-9 * (high / 2 - low / 2)
      if (high > low && high / 2 - low / 2 <= 32 * Number.EPSILON * Math.max(Math.abs(high), Math.abs(low)))
        warn(`min ${low} … max ${high} is too narrow for numbers of this size to be told apart: colours may not follow the values; give values relative to min`)
      const beyond = flat.filter((value) => value < low - slack || value > high + slack)
      if (beyond.length) warn(`${beyond.length} value${beyond.length > 1 ? "s lie" : " lies"} outside min ${low} … max ${high}: shown at the scale's end`)
      // places enough to tell the scale's tenths apart (two at the least for fractions): 0.001 … 0.004 was shown as 0.00 everywhere
      // (review codex-33, finding 2); places asked that make the scale's ends one number, or a value not 0 read 0, are said
      const tenth = (high - low) / 10
      if (digits === undefined) digits = flat.every((value) => Number.isInteger(value)) ? 0
        : Math.min(8, Math.max(2, tenth > 0 ? Math.ceil(-Math.log10(tenth)) : 2))
      if (high > low && low.toFixed(digits) === high.toFixed(digits))
        warn(`min ${low} … max ${high} read alike at ${digits} decimal place${digits === 1 ? "" : "s"}: the numbers say nothing of the colours; give more digits, or values relative to min`)
      else if (!text && flat.some((value) => value !== 0 && Number(value.toFixed(digits)) === 0))
        warn(`a value that is not 0 reads 0 at ${digits} decimal place${digits === 1 ? "" : "s"}; give more digits`)
      const css = getComputedStyle(document.documentElement)
      const rgb = (name) => {
        const value = css.getPropertyValue(name).trim()
        const hex = value.match(/^#([0-9a-f]{6})$/i)
        return hex ? [0, 2, 4].map((i) => parseInt(hex[1].slice(i, i + 2), 16)) : [128, 128, 128]
      }
      const known_ = ["blue", "green", "amber", "red", "purple", "diverging"]
      if (!known_.includes(tone)) warn(`tone "${tone}" is not one of ${known_.join(", ")}; blue is used`), tone = "blue"
      const lum = (c) => { const f = (v) => ((v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4); return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]) }
      const mix = (a, b, t) => a.map((value, i) => Math.round(value + (b[i] - value) * t))
      // The far end is the hue at full strength, a little lighter on a dark card, so that small differences still show.
      const card = rgb("--card"), dark = lum(card) < 0.2
      const strong = (name) => (dark ? mix(rgb(name), [255, 255, 255], 0.18) : rgb(name))
      const ends = tone === "diverging" ? [strong("--blue-line"), strong("--red-line")] : [null, strong(`--${tone}-line`)]
      // where a value lies, from differences; halves only where the span overflows (review codex-6, finding 5: halving made subnormal
      // values one colour)
      const span = high - low, halves = !Number.isFinite(span)
      const unit = (value) => (high > low ? Math.min(1, Math.max(0, halves ? (value / 2 - low / 2) / (high / 2 - low / 2) : (value - low) / span)) : 0.5)
      const colourAt = (t) => {
        return tone === "diverging" ? (t < 0.5 ? mix(card, ends[0], (0.5 - t) * 2) : mix(card, ends[1], (t - 0.5) * 2)) : mix(card, ends[1], 0.1 + t * 0.9)
      }
      const colour = (value) => colourAt(unit(value))
      const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05) }
      const inks = [[23, 23, 27], [243, 243, 246]]
      const head = Math.max(0, ...(rows || []).map((name) => [...String(name)].reduce((sum, ch) => sum + (/[⺀-鿿＀-￯]/.test(ch) ? 14 : 8), 0))) + (rows ? 14 : 0)
      const cell = size || Math.max(30, Math.min(72, Math.floor((kit.width - head - 4 * columns) / columns)))
      if (cell < 34 && !size) warn(`${columns} columns leave ${cell} px per cell: show a part of the matrix (a slice) or fewer columns`)
      const font = Math.max(11, Math.min(18, Math.round(cell * (digits > 1 ? 0.3 : 0.36))))
      const box = h("div", { class: "x-col x-heat", style: { gap: "10px", alignItems: "center" } })
      if (title) kit.label(box, title)
      const table = h("div", { class: "x-heat-grid", style: { gridTemplateColumns: `${rows ? `${head}px ` : ""}repeat(${columns}, ${cell}px)` } })
      if (cols) {
        if (rows) table.append(h("div"))
        cols.forEach((name, c) => table.append(h("div", { class: "x-heat-col", "data-c": c, text: name })))
      }
      const marked = new Set(mark.map((pair) => `${pair[0]},${pair[1]}`))
      values.forEach((row, r) => {
        if (rows) table.append(h("div", { class: "x-heat-row", "data-r": r, text: rows[r] ?? "" }))
        for (let c = 0; c < columns; c++) {
          const value = row[c]
          const ok = typeof value === "number" && Number.isFinite(value)
          const fill = ok ? colour(value) : card
          const ink = ratio(inks[0], fill) >= ratio(inks[1], fill) ? inks[0] : inks[1]
          const shown = text ? text(r, c, value) : ok ? value.toFixed(digits) : ""
          table.append(h("div", { class: `x-heat-cell${marked.has(`${r},${c}`) ? " x-heat-mark" : ""}`, text: shown, "data-r": r, "data-c": c,
            "data-tip": `${rows ? rows[r] ?? r : `行 ${r + 1}`} → ${cols ? cols[c] ?? c : `列 ${c + 1}`}：${ok ? String(value) : "—"}`,
            style: { width: `${cell}px`, height: `${cell}px`, fontSize: `${font}px`, background: `rgb(${fill.join(",")})`, color: `rgb(${ink.join(",")})` } }))
        }
      })
      box.append(table)
      // On the live page the cell under the pointer names its row, its column and its exact value, and its row and
      // column names light up.
      const tip = h("div", { class: "x-heat-tip" })
      const unlit = () => { for (const lit of table.querySelectorAll(".x-lit")) lit.classList.remove("x-lit") }
      table.addEventListener("pointerover", (event) => {
        const cell = event.target.closest?.(".x-heat-cell")
        unlit()
        if (!cell) return tip.remove()
        for (const name of table.querySelectorAll(`.x-heat-row[data-r="${cell.dataset.r}"], .x-heat-col[data-c="${cell.dataset.c}"]`)) name.classList.add("x-lit")
        cell.classList.add("x-lit")
        tip.textContent = cell.dataset.tip
        table.append(tip)
        // it wraps to the stage's width and is held inside it: a long name beside a full-precision value ran 117 px past the table's
        // edge (review codex-35, finding 3)
        const stage = (page.stage || document.body).getBoundingClientRect(), grid = table.getBoundingClientRect()
        tip.style.maxWidth = `${Math.max(120, Math.min(360, stage.width - 8))}px`
        const half = tip.offsetWidth / 2, centre = cell.offsetLeft + cell.offsetWidth / 2
        tip.style.left = `${Math.min(Math.max(centre, stage.left - grid.left + 4 + half), stage.right - grid.left - 4 - half)}px`
        tip.style.top = `${cell.offsetTop - 8}px`
      })
      table.addEventListener("pointerleave", () => { tip.remove(); unlit() })
      if (scale) {
        const stops = Array.from({ length: 11 }, (_, i) => `rgb(${colourAt(i / 10).join(",")}) ${i * 10}%`).join(", ")  // review codex-4, finding 8
        box.append(h("div", { class: "x-heat-scale" }, h("span", { text: low.toFixed(digits) }), h("div", { class: "x-heat-bar", style: { background: `linear-gradient(90deg, ${stops})` } }), h("span", { text: high.toFixed(digits) })))
      }
      return into(parent, box)
    },
  }

  const state = { module: undefined, values: {}, step: 0, playing: undefined }
  const options = (control) => (control.options || []).map((option) => (typeof option === "object" ? { value: String(option.value), label: String(option.label ?? option.value) } : { value: String(option), label: String(option) }))
  const controls = () => {
    const list = (state.module.controls || []).map((control) => ({ id: String(control.id), label: String(control.label ?? control.id), options: options(control) }))
    const unnamed = (state.module.controls || []).filter((control) => idOf(control?.id) === null)
    if (unnamed.length) throw new Error(`Explainer.define: a control has id ${unnamed[0]?.id === undefined ? "undefined" : JSON.stringify(unnamed[0].id)}, which is no id: give each control an id (a string or a number)`)
    const { twice } = lookup(state.module.controls || [], (control) => control.id)
    if (twice.size) throw new Error(`Explainer.define: control id${twice.size > 1 ? "s" : ""} ${[...twice].map((id) => JSON.stringify(id)).join(", ")} ${twice.size > 1 ? "are each" : "is"} given to more than one control (as text: 1 and "1" are one id): give each control an id of its own (one value is kept per id, so the two would switch together)`)
    return list
  }
  const count = (values) => {
    const steps = state.module.steps
    const value = typeof steps === "function" ? steps(values) : steps
    return Math.max(1, Math.min(64, Math.floor(Number(Array.isArray(value) ? value.length : value) || 1)))
  }
  const page = {}

  // The kit plots that were under the stage at any moment of a drawing, from its mutation records: the page now, then each record undone,
  // last first (what it added taken out of its target, what it removed put back), each state's parents looked at for every plot the
  // records name. A node a record never moved keeps the parent it has now.
  function onStageOnce(records) {
    const plots = new Set()
    const note = (node) => {
      if (node.nodeType !== 1) return
      if (PLOT_DATA.has(node)) plots.add(node)
      node.querySelectorAll("svg").forEach((svg) => PLOT_DATA.has(svg) && plots.add(svg))
    }
    records.forEach((record) => (record.addedNodes.forEach(note), record.removedNodes.forEach(note)))
    if (!plots.size) return []
    const parent = new Map(), up = (node) => (parent.has(node) ? parent.get(node) : node.parentNode)
    const under = (node) => { for (let at = node; at; at = up(at)) if (at === page.stage) return true; return false }
    const seen = new Set(), look = () => plots.forEach((svg) => !seen.has(svg) && under(svg) && seen.add(svg))
    look()
    for (let i = records.length - 1; i >= 0 && seen.size < plots.size; i--) {
      const record = records[i]
      record.addedNodes.forEach((node) => parent.set(node, null))
      record.removedNodes.forEach((node) => parent.set(node, record.target))
      look()
    }
    return [...plots].filter((svg) => seen.has(svg))
  }

  function draw() {
    const total = count(state.values)
    state.step = Math.max(0, Math.min(total - 1, state.step))
    page.stage.replaceChildren()
    PLOTS_DRAWN = []  // the plots this drawing makes, kept apart from the page: one hidden or removed after is still known (review codex-22, finding 2)
    const built = (made = [])
    // What render() put on the page and took off again (graph-steps measures text in a hidden box) was meant to go.
    const watch = new MutationObserver(() => {})
    watch.observe(document.documentElement, { childList: true, subtree: true })
    let caption, removed
    try {
      caption = state.module.render(page.stage, { step: state.step, steps: total, values: { ...state.values }, data: window.EXPLAINER_DATA ?? {}, kit })
    } finally {
      made = null
      const records = watch.takeRecords()
      watch.disconnect()
      removed = new Set(records.flatMap((record) => [...record.removedNodes]))
      // a kit plot made once and put on the stage by this drawing is this drawing's, even when it is taken off again before the check: it is
      // judged (said as gone), never passed over (review codex-41, finding 1). Whether it was ever on the stage is read from the history
      // itself: the page as it is now, then each change undone in turn, so every state the page went through is looked at (review codex-42,
      // findings 1 and 2: a container emptied after it left the stage hid its plot; a measuring box off the stage, once removed, was taken
      // for the stage's)
      onStageOnce(records).forEach((svg) => PLOTS_DRAWN.includes(svg) || PLOTS_DRAWN.push(svg))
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
        // never while a frame is taken or checked: a step that moves on mid-check replaces the plot being judged (review codex-31, finding 3)
        else state.playing = setInterval(() => { if (!document.body.classList.contains("x-capture")) go((state.step + 1) % count(state.values)) }, Math.max(60, Math.min(2000, play)))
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
    /** For the frame renderer: hide one data item of a kit plot (a series, a shape), or show it again. */
    async plotItem(plot, key, shown) {
      const svg = [...page.stage.querySelectorAll("svg")][plot]
      for (const node of svg?.querySelectorAll(`[data-item="${CSS.escape(key)}"]`) || []) shown ? unhide(node) : hide(node)
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return true
    },
    /** For the frame renderer: of one kit plot, show only the marks named (ids from its listing; [] shows none), or every one (null);
     * with `except`, every mark but those named. */
    async plotMarks(plot, ids, except = false) {
      const svg = [...page.stage.querySelectorAll("svg")][plot], list = svg && MARK_LIST.get(svg)
      if (list) {
        const keep = new Set((ids || []).flatMap((id) => list.groups.get(id) || []))
        for (const leaf of list.all) ids === null || keep.has(leaf) !== except ? unhide(leaf) : hide(leaf)
      }
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return true
    },
    /** For the frame renderer: one kit plot's furniture (FURNITURE: what the kit drew that is not data) taken out of the picture, or put
     * back. Its data is then read as it is drawn, with whatever else the page put over or around it. */
    async plotFurniture(plot, shown) {
      const svg = [...page.stage.querySelectorAll("svg")][plot], list = svg && MARK_LIST.get(svg)
      // A label the kit places for the data is drawn with a halo in the card's colour, which shows over a mark and over nothing else:
      // for this reading it is drawn in the label's own colour, so where it lies over a mark it is seen as data over data (a label the
      // kit places, the declared exception), never as a cover. Nothing else is recoloured: a module's own shape in the card's colour
      // stays what it is. Its style is put back whole.
      if (shown) {
        for (const node of (svg && FURNITURE.get(svg)) || []) unhide(node)
        for (const [node, saved] of HALOS) putBackStyle(node, saved)
        HALOS.clear()
      } else {
        for (const node of (list?.all || []).filter((leaf) => leaf.matches(".x-plot-text"))) {
          HALOS.set(node, node.getAttribute("style"))
          node.style.setProperty("stroke", getComputedStyle(node).fill, "important")
        }
        for (const node of (svg && FURNITURE.get(svg)) || []) hide(node)
      }
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return true
    },
    /** For the frame renderer: a reference stage filled with one colour (`colour`, null to take it away), to see that nothing of the
     * page reaches what is drawn on a stage: the screenshot must come back that colour at every pixel. A clip, mask, filter, opacity
     * or blend on the root that every stage sits under, or anything drawn over the stages, shows as another colour there (review
     * codex-64, finding 2). */
    async referenceCalibrate(colour) {
      CALIBRATION?.remove()
      CALIBRATION = null
      if (colour === null) return
      const { host, shadow, width, height } = referenceStage()
      const fill = document.createElement("div")
      fill.style.cssText = `position: absolute; left: 0; top: 0; width: ${width}px; height: ${height}px; background: ${colour}`
      shadow.append(fill)
      CALIBRATION = host
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    },
    /** For the frame renderer: one kit plot's marks named (ids from its listing) drawn again by construction, as the kit means them,
     * on a stage of their own over the page (null: that stage taken away). The stage is a shadow root on the document's root element,
     * which no stylesheet of the page reaches, its host held in place by its own !important style: on a ground of the card's colour,
     * each mark is a new shape of its own geometry (its attributes), painted with its computed paint (colours, widths, dashes, caps,
     * joins, its fill and stroke opacities), placed by its own screen matrix so it lands on the pixels it is drawn on, and cut by
     * nothing but the clip the kit means for it (the plot's clip for its clipped layer, as the kit recorded it, else the card's box).
     * No clip, mask, filter, opacity, viewport, cover or rule of the page exists there (review codex-63: a reference made by hiding
     * what the page draws kept what the page's own rules or structure kept: a cover held visible by a stylesheet, a nested viewport).
     * Returns the ids of marks that could not be drawn so (no screen matrix, a matrix that does not land where the mark is, paint that
     * is not plain): those are not measurable. */
    async plotReference(plot, ids) {
      REFERENCE?.remove()
      REFERENCE = null
      if (ids === null) return []
      const svg = [...page.stage.querySelectorAll("svg")][plot], list = svg && MARK_LIST.get(svg)
      const NS = "http://www.w3.org/2000/svg"
      const { host, shadow, width, height, screen } = referenceStage()
      const stage = document.createElementNS(NS, "svg")
      stage.setAttribute("width", width), stage.setAttribute("height", height), stage.style.cssText = "position: absolute; left: 0; top: 0; display: block; overflow: hidden"
      stage.append(...cardGround(width, height)), shadow.prepend(stage)
      REFERENCE = host
      const failed = [], roots = new Map()
      const matrix = (m) => `matrix(${m.a} ${m.b} ${m.c} ${m.d} ${m.e} ${m.f})`
      // the clip the kit means for a mark: the plot's recorded clip in its marks layer's own user space, or the card's box on the
      // screen; as a clipPath on this stage, one per layer and drawing
      const card = page.card.getBoundingClientRect(), meant = new Map()
      const clipOf = (leaf) => {
        let layer = leaf.parentElement
        while (layer && !KIT_CLIPS.has(layer)) layer = layer.parentElement
        if (!meant.has(layer || null)) {
          const at = layer?.getScreenCTM()
          meant.set(layer || null, layer && at ? [KIT_CLIPS.get(layer).rect, at] : [[card.left, card.top, card.width, card.height], null])
        }
        return layer || null
      }
      const clipFor = (layer, { svg: drawing, back, clips }) => {
        if (clips.has(layer)) return clips.get(layer)
        const [box, at] = meant.get(layer)
        const path = document.createElementNS(NS, "clipPath"), rect = document.createElementNS(NS, "rect"), id = `x-reference-clip-${roots.size}-${clips.size}`
        path.id = id, path.setAttribute("clipPathUnits", "userSpaceOnUse")
        ;["x", "y", "width", "height"].forEach((key, k) => rect.setAttribute(key, box[k]))
        rect.setAttribute("transform", matrix(at ? back.multiply(at) : back))
        path.append(rect), drawing.append(path)
        const group = document.createElementNS(NS, "g")
        group.setAttribute("clip-path", `url(#${id})`), drawing.append(group)
        clips.set(layer, group)
        return group
      }
      // read every mark first, then draw them all, then see where each landed: reading the page between drawings would lay it out
      // again for each of 150 000 marks
      const marks = []
      for (const id of ids) {
        for (const leaf of (list?.groups.get(id) || [])) {
          if (leaf.localName === "text") continue
          const at = leaf.getScreenCTM?.(), outer = outermost(leaf)
          if (!buildable(leaf) || !at || !outer) { failed.push(id); break }
          const style = getComputedStyle(leaf)
          marks.push({ id, leaf, at, outer, layer: clipOf(leaf), paint: PAINT.map((name) => [name, style.getPropertyValue(name)]), box: leaf.getBoundingClientRect() })
        }
      }
      const drawings = new Map()
      for (const mark of marks) if (!drawings.has(mark.outer)) drawings.set(mark.outer, referenceRoot(shadow, roots, mark.outer, screen))
      for (const mark of marks) {
        const drawing = drawings.get(mark.outer)
        if (!drawing) { failed.push(mark.id); continue }
        const shape = mark.shape = document.createElementNS(NS, mark.leaf.localName)
        for (const name of SHAPES[mark.leaf.localName]) if (mark.leaf.hasAttribute(name)) shape.setAttribute(name, mark.leaf.getAttribute(name))
        for (const [name, value] of mark.paint) shape.style.setProperty(name, value)
        shape.setAttribute("transform", matrix(drawing.back.multiply(mark.at)))
        clipFor(mark.layer, drawing).append(shape)
      }
      // each lands where the mark is drawn, or it is no reference: its box on the screen is the mark's, to a pixel
      for (const { id, shape, box: b } of marks) {
        if (!shape) continue
        const a = shape.getBoundingClientRect()
        if ([a.left - b.left, a.top - b.top, a.right - b.right, a.bottom - b.bottom].some((d) => !(Math.abs(d) <= 1))) failed.push(id)
      }
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return [...new Set(failed)]
    },
    /** For the frame renderer: take every kit plot's data out of the picture, or put it back. */
    /** For the frame renderer: the glyphs of every text texts() measured taken out of the picture (shown false) and put back. Only the
     * glyphs: an SVG text and what is in it is hidden; an HTML text's letters are made transparent, its box, border and background left
     * as they are. The frame taken without them is what each text is read against, pixel by pixel, so whatever decides how a text looks
     * (opacity on it or any group, fill, stroke, paint-order, a halo, a filter, a blend) is measured as it shows, never worked out from
     * styles (review codex-48 to 53: six rounds of styles composited by hand, each missing a way the page composites). */
    async textsShown(shown, only = null) {
      // a decoration (underline, line-through) is left as it is: a line under letters is no letter, and must not vouch for them (review
      // codex-54, finding 1); an SVG text's decoration goes with it and is not measured apart
      const glyphs = { svg: [["visibility", "hidden"]], html: [["-webkit-text-fill-color", "transparent"], ["-webkit-text-stroke-color", "transparent"],
        ["text-shadow", "none"]] }
      // `only`: the one text (its index in texts()' elements) taken out, for a text whose box meets another's: with all taken out at
      // once, what differs in its box would be the other text's glyphs as well
      for (const element of only === null ? TEXT_ELEMENTS : [TEXT_ELEMENTS[only]].filter(Boolean)) {
        for (const node of [element, ...element.querySelectorAll("*")]) {
          const props = [...glyphs[node instanceof SVGElement ? "svg" : "html"]]
          // a background painted through the letters (background-clip: text) is their paint, and goes with them; a background that
          // fills the box stays (review codex-55, finding 2)
          // Each layer has its own clip: only the layers clipped to the text go (review codex-56, finding 4: "text, text" was missed);
          // the colour is painted under the last layer, with its clip
          if (!(node instanceof SVGElement) && !shown && !TEXT_HIDDEN.has(node)) {
            const style = getComputedStyle(node)
            const clips = topLevel(style.webkitBackgroundClip || style.backgroundClip).map((clip) => clip.trim())
            if (clips.includes("text")) {
              const images = topLevel(style.backgroundImage)
              props.push(["background-image", images.map((image, index) => clips[index % clips.length] === "text" ? "none" : image.trim()).join(", ")])
              if (clips[(images.length - 1) % clips.length] === "text") props.push(["background-color", "transparent"])
            }
          }
          if (!shown) {
            if (TEXT_HIDDEN.has(node)) continue
            TEXT_HIDDEN.set(node, node.getAttribute("style"))
            for (const [name, value] of props) node.style.setProperty(name, value, "important")
          } else if (TEXT_HIDDEN.has(node)) {
            putBackStyle(node, TEXT_HIDDEN.get(node))
            TEXT_HIDDEN.delete(node)
          }
        }
      }
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return true
    },
    /** For the frame renderer: the measured texts named (indexes in texts()' nodes; texts whose boxes do not meet, so no text's ink is
     * read as another's) drawn again by construction, over the page with every text's glyphs taken out (textsShown(false)), on a
     * stage of its own that no stylesheet or structure of the page reaches (a shadow root on the document's root element, its host
     * held in place by its own !important style), or (null) that stage taken away and the glyphs put back.
     * The texts' ink there is what a person is meant to read; ink of it that does not show in the frame as composed is cut, whatever
     * cut it: a clip, a mask, a nested viewport, something over it (review codex-63: references made by opening or hiding what the
     * page draws kept what its own rules or structure kept). An SVG text is its <text> again, its positions and computed type and
     * paint, placed by its own screen matrix; an HTML text is each word again, in its computed type and paint, at the box layout
     * gives its first letter, carried by the same matrix as its letters (glyphBoxes). Each must land where it is drawn, every letter
     * in its own box to a pixel; the texts (indexes in texts()' nodes) that do not, or that are drawn with something the stage cannot
     * draw (a text path, a paint server), are returned: they are not measurable. */
    async textReference(nodes) {
      TEXT_REFERENCE?.remove()
      TEXT_REFERENCE = null
      // the texts as the page draws them, every time: the last batch left them out of the picture, and a text read out of it would be
      // drawn again transparent, and no ink of it could be lost
      await Explainer.textsShown(true)
      if (nodes === null) return []
      const wanted = new Set(nodes)
      const NS = "http://www.w3.org/2000/svg"
      const { host, shadow, screen } = referenceStage()
      const html = document.createElement("div")
      html.style.cssText = "position: absolute; left: 0; top: 0; width: 0; height: 0; overflow: visible"
      shadow.append(html)
      TEXT_REFERENCE = host
      const failed = new Set(), built = new Map(), roots = new Map()
      const matrix = (m) => `matrix(${m.a} ${m.b} ${m.c} ${m.d} ${m.e} ${m.f})`
      const plain = (paint) => paint === "none" || /^rgba?\([^()]*\)$/.test(paint || "")
      // how faint the page means a text, as the product of the opacities on it and round it: a text dimmed on purpose is read by the
      // legibility check at the contrast it is shown at, never taken here for one cut (only what is taken from its letters is)
      const faded = (element) => { let alpha = 1; for (let at = element; at && at.nodeType === 1; at = at.parentElement) alpha *= Number(getComputedStyle(at).opacity); return alpha }
      // to a device pixel: each letter is then read at the place, a device pixel round, where it shows (explain._text_cut)
      const near = (a, b) => [a.left - b.left, a.top - b.top, a.right - b.right, a.bottom - b.bottom].every((d) => Math.abs(d) <= 1 / devicePixelRatio)
      if (!screen) { for (const index of wanted) failed.add(index); return [...failed] }
      TEXT_NODES.forEach((node, index) => {
        if (!wanted.has(index)) return
        const element = node.parentElement
        try {
          // what paints its letters must be drawn again in full, or it is no reference: a background clipped to the text (on it or on
          // any box round it, whose background paints the text inside it) is laid out against that box, and is not drawn again here
          for (let at = element; at && at.nodeType === 1; at = at.parentElement) {
            const own = getComputedStyle(at)
            if (/\btext\b/.test(own.backgroundClip || "") || /\btext\b/.test(own.webkitBackgroundClip || "")) throw new Error("painted by a background")
          }
          if (element instanceof SVGElement) {
            const text = element.closest("text"), outer = text && outermost(text), drawing = outer && referenceRoot(shadow, roots, outer, screen)
            if (!text || !drawing || element.closest("textPath")) throw new Error("no text to draw again")
            if (!built.has(text)) {
              const at = text.getScreenCTM()
              if (!at) throw new Error("no screen matrix")
              const copy = text.cloneNode(true)
              const pairs = [[text, copy], ...[...text.querySelectorAll("*")].map((one, k) => [one, copy.querySelectorAll("*")[k]])]
              for (const [one, two] of pairs) {
                if (!["text", "tspan"].includes(one.localName)) throw new Error("not a plain text")
                for (const name of [...two.getAttributeNames()]) if (!TEXT_PLACE.includes(name)) two.removeAttribute(name)
                const style = getComputedStyle(one)
                if (!plain(style.fill) || !plain(style.stroke)) throw new Error("painted with a server")
                for (const name of [...textType(style), ...TEXT_SVG_PAINT]) two.style.setProperty(name, style.getPropertyValue(name))
                const lang = one.closest("[lang]")?.getAttribute("lang")
                if (lang) two.setAttribute("lang", lang)
              }
              copy.setAttribute("transform", matrix(drawing.back.multiply(at)))
              copy.style.setProperty("opacity", String(faded(text)))
              drawing.svg.append(copy)
              // every letter of it where it is drawn, to a device pixel: its box in its text's user space, carried to the screen by its
              // text's matrix, the page's and the stage's alike (a box round the whole text is worked out by the browser one way for a
              // text under a CSS transform and another for one under an SVG transform, two pixels apart under scale(1, 3))
              const lands = () => {
                const one = text.getScreenCTM(), two = copy.getScreenCTM(), count = text.getNumberOfChars()
                if (!one || !two || count !== copy.getNumberOfChars()) return false
                for (let k = 0; k < count; k++) {
                  const e = text.getExtentOfChar(k), f = copy.getExtentOfChar(k)
                  for (const [u, v] of [[0, 0], [1, 0], [0, 1], [1, 1]]) {
                    const a = new DOMPoint(e.x + u * e.width, e.y + v * e.height).matrixTransform(one), b = new DOMPoint(f.x + u * f.width, f.y + v * f.height).matrixTransform(two)
                    if (!(Math.abs(a.x - b.x) <= 1 / devicePixelRatio && Math.abs(a.y - b.y) <= 1 / devicePixelRatio)) return false
                  }
                }
                return true
              }
              let landed = false
              try { landed = lands() } catch { landed = false }
              built.set(text, landed)
            }
            if (!built.get(text)) throw new Error("does not land where it is drawn")
            return
          }
          // HTML: each run of letters set side by side (a word, or each part of one that layout breaks onto another line or spaces
          // apart, as Chinese text is broken anywhere and justified) at its first letter's box, as layout puts it (every transform
          // round it set aside), carried by the matrix of a probe in the letters' own element
          const content = node.textContent, words = []
          for (const match of content.matchAll(/\S+/g)) {
            const letters = []
            let at = match.index
            for (const one of match[0]) letters.push([at, one]), at += one.length
            words.push(letters)
          }
          if (!words.length) return
          const style = getComputedStyle(element)
          const turned = []
          for (let at = element; at && at.nodeType === 1; at = at.parentElement) {
            const own = getComputedStyle(at)
            if ([own.transform, own.rotate, own.scale, own.translate, own.offsetPath].some((value) => value && value !== "none")) turned.push([at, at.getAttribute("style")])
          }
          const box = (start, end) => { const range = document.createRange(); range.setStart(node, start); range.setEnd(node, end); return range.getBoundingClientRect() }
          const boxes = () => words.map((letters) => letters.map(([at, one]) => box(at, at + one.length)))
          const drawn = boxes()
          let laid = drawn, frame = screen
          if (turned.length) {
            const probe = document.createElementNS(NS, "svg")
            probe.setAttribute("width", "0"), probe.setAttribute("height", "0")
            probe.style.cssText = ["position: absolute", "display: block", "width: 0", "height: 0", "margin: 0", "padding: 0", "border: 0", "transform: none",
              "translate: none", "rotate: none", "scale: none", "offset-path: none"].map((rule) => `${rule} !important`).join("; ")
            element.append(probe)
            try {
              const at = probe.getScreenCTM()
              if (!at) throw new Error("no screen matrix")
              for (const [one] of turned) {
                one.style.setProperty("transform", "matrix(1, 0, 0, 1, 0, 0)", "important")
                for (const name of ["rotate", "scale", "translate", "offset-path"]) one.style.setProperty(name, "none", "important")
              }
              let origin
              try {
                laid = boxes()
                const o = probe.getBoundingClientRect()
                origin = [o.x, o.y]
              } finally { for (const [one, value] of turned) putBackStyle(one, value) }
              laid = laid.map((letters) => letters.map((r) => new DOMRect(r.x - origin[0], r.y - origin[1], r.width, r.height)))
              frame = screen.multiply(at)
            } finally { probe.remove() }
          }
          const holder = document.createElement("div")
          holder.style.cssText = `position: absolute; left: 0; top: 0; width: 0; height: 0; overflow: visible; transform-origin: 0 0; transform: matrix(${[frame.a, frame.b, frame.c, frame.d, frame.e, frame.f].join(", ")}); opacity: ${faded(element)}`
          html.append(holder)
          const vertical = !style.writingMode.startsWith("horizontal")
          const lang = element.closest("[lang]")?.getAttribute("lang")
          const seen = (r) => r.width > 0 && r.height > 0
          const beside = (r, last) => vertical
            ? Math.abs(r.left - last.left) <= 1 && (Math.abs(r.top - last.bottom) <= 1 || Math.abs(r.bottom - last.top) <= 1)
            : Math.abs(r.top - last.top) <= 1 && (Math.abs(r.left - last.right) <= 1 || Math.abs(r.right - last.left) <= 1)
          const runs = []
          words.forEach((letters, k) => {
            let run = null, last = null
            letters.forEach((_, n) => {
              const r = laid[k][n]
              if (!seen(r)) { if (run) run.to = n + 1; return }
              if (run && last && beside(r, last)) run.to = n + 1
              else runs.push(run = { k, from: n, to: n + 1 })
              last = r
            })
          })
          runs.forEach(({ k, from, to }) => {
            const letters = words[k].slice(from, to), first = laid[k][from], start = letters[0][0]
            const word = letters.map(([, one]) => one).join("")
            const span = document.createElement("span")
            for (const name of [...textType(style), ...TEXT_HTML_PAINT]) span.style.setProperty(name, style.getPropertyValue(name))
            span.style.setProperty("position", "absolute"), span.style.setProperty("white-space", "pre"), span.style.setProperty("margin", "0")
            span.style.setProperty("padding", "0"), span.style.setProperty("border", "0")
            span.style.setProperty("left", `${first.x}px`), span.style.setProperty("top", `${first.y}px`)
            span.style.setProperty("line-height", `${vertical ? first.width : first.height}px`)
            if (lang) span.setAttribute("lang", lang)
            span.textContent = word
            holder.append(span)
            // every letter of it in the box it is drawn in, to a device pixel
            const text = span.firstChild
            letters.forEach(([at, one], n) => {
              const range = document.createRange(); range.setStart(text, at - start); range.setEnd(text, at - start + one.length)
              const a = range.getBoundingClientRect(), b = drawn[k][from + n]
              if (b.width > 0 && b.height > 0 && !near(a, b)) throw new Error("a letter does not land where it is drawn")
            })
          })
        } catch { failed.add(index) }
      })
      await Explainer.textsShown(false)
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return [...failed]
    },
    async plotData(shown) {
      page.stage.querySelectorAll("svg").forEach((svg) => {
        for (const layer of PLOT_DATA.get(svg) || []) shown ? unhide(layer) : hide(layer)
        // and every item it drew, wherever in the svg it now is: a series moved out of its layer is still data (review codex-34, finding 2)
        const drawn = PLOT_ITEMS.get(svg) || [], keys = new Set(drawn.map(({ key }) => key))
        const nodes = new Set([...drawn.flatMap((item) => [...item.nodes, ...item.leaves]).filter((node) => svg.contains(node)),
          ...[...svg.querySelectorAll("[data-item]")].filter((node) => keys.has(node.getAttribute("data-item")))])
        for (const node of nodes) shown ? unhide(node) : hide(node)
      })
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return true
    },
    /** For the frame renderer: draw one step of one variant as a frame and say where it is. */
    async show(values, step, height) {
      document.body.classList.add("x-capture")
      if (state.playing) { clearInterval(state.playing); state.playing = undefined }  // a capture is still: nothing plays under it
      // Every frame of an explainer has one size: the tallest step's, so stepping never moves what is below it.
      page.card.style.minHeight = height ? `${height}px` : ""
      state.values = { ...values }
      state.step = step
      const caption = draw()
      await document.fonts.ready
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      const box = page.card.getBoundingClientRect()
      const empty = !page.stage.childElementCount && !page.stage.textContent.trim()
      return { caption, x: box.x, y: box.y, width: box.width, height: box.height, empty, ...(height ? { texts: texts(box), cut: cutBoxes(box), plots: plotAreas() } : {}) }
    },
  }

  /**
   * The text the module drew on the stage, as laid out: where each piece is on the card, its colour, opacity and
   * size, and whether a box's edge (overflow) or the card's cuts it off. The renderer measures what is behind it in
   * the frame itself.
   */
  // How much smaller or larger than its own font size a text is drawn: the least scale of whatever transforms it on the way to the screen
  // (an svg's viewBox fitted to a narrower stage, a CSS scale on any element above it). A size is said as it is seen (review codex-27,
  // finding 2: a plot 1672 wide fitted to the stage drew its 13 px ticks at 6.5 px, and said 13)
  // How much smaller or larger than its own font size a text is drawn: the least singular value of everything that maps it to the
  // screen (an svg's viewBox fitted to the stage, CSS zoom, rotate, scale and transform on it or any element above it, to the root),
  // composed first, so transforms that undo each other leave it as it was (reviews codex-27 to codex-31). A text under a 3D transform or
  // a perspective has no one size on the screen: it is said as such (null), never guessed.
  const singular = ({ a, b, c, d }) => {
    const sum = a * a + b * b + c * c + d * d, det = a * d - b * c
    return Math.sqrt(Math.max(0, (sum - Math.sqrt(Math.max(0, sum * sum - 4 * det * det))) / 2))
  }
  function drawnScale(element) {
    const chain = []
    for (let at = element; at; at = at.parentElement) chain.unshift(at)
    for (const at of chain) {
      const style = getComputedStyle(at)
      const words = (value) => (value || "none").trim().split(/\s+/)
      if ((style.perspective && style.perspective !== "none") || style.transformStyle === "preserve-3d") return null
      if (style.transform && style.transform !== "none" && !new DOMMatrix(style.transform).is2D) return null
      if (words(style.translate).length > 2 || words(style.scale).length > 2 || (style.rotate !== "none" && !/^-?[\d.]+deg$/.test((style.rotate || "none").trim()) && style.rotate)) return null
    }
    if (element instanceof SVGGraphicsElement) {
      const m = element.getScreenCTM()
      return m ? singular(m) : 1
    }
    let composed = new DOMMatrix()
    for (const at of chain) {
      const style = getComputedStyle(at)
      const zoom = parseFloat(style.zoom)
      if (zoom > 0 && zoom !== 1) composed = composed.scale(zoom, zoom)
      // CSS applies translate, rotate, scale, then transform; only the linear part matters for size
      const turn = /^(-?[\d.]+)deg$/.exec((style.rotate || "").trim())
      if (turn) composed = composed.rotate(parseFloat(turn[1]))
      if (style.scale && style.scale !== "none") {
        const [sx, sy = sx] = style.scale.trim().split(/\s+/).slice(0, 2).map(parseFloat)
        if (Number.isFinite(sx) && Number.isFinite(sy)) composed = composed.scale(sx, sy)
      }
      if (style.transform && style.transform !== "none") composed = composed.multiply(new DOMMatrix(style.transform))
    }
    return singular(composed)
  }

  /** An element's inline style put back exactly as it was before a measurement changed it: its whole style attribute, so no
   * longhand behind a shorthand is lost (review codex-59, finding 1: a mask-image set on its own was dropped when the mask
   * shorthand was put back, and the plot checks then saw a plot unmasked). A measurement runs between two frames, with no
   * code of the module in between, so nothing else changed the attribute meanwhile. */
  /** The card's ground as a person sees it, opaque, as rectangles of `width` x `height`: white, then every background from the page's
   * down to the card's own, each in its own colour (any CSS colour, its alpha as it is). */
  function cardGround(width, height) {
    const NS = "http://www.w3.org/2000/svg", colours = []
    for (let at = page.card; at; at = at.parentElement) colours.push(getComputedStyle(at).backgroundColor)
    return ["white", ...colours.reverse()].map((colour) => {
      const rect = document.createElementNS(NS, "rect")
      rect.setAttribute("width", width), rect.setAttribute("height", height), rect.setAttribute("fill", colour)
      return rect
    })
  }

  /** A reference stage: a shadow root over the whole page, above everything, that no stylesheet, clip, mask, cover or viewport of the
   * page reaches. `screen`: the matrix that carries the screen (client px) into it, so what is drawn on it at a place on the screen
   * lands there whatever the root's own transform or scale (null when it has none to undo). */
  function referenceStage() {
    const NS = "http://www.w3.org/2000/svg", root = document.documentElement
    const width = Math.max(root.scrollWidth, document.body?.scrollWidth || 0), height = Math.max(root.scrollHeight, document.body?.scrollHeight || 0)
    const host = document.createElement("x-figures-reference")
    const place = { all: "initial", display: "block", position: "absolute", left: "0px", top: "0px", width: `${width}px`, height: `${height}px`, margin: "0px",
      "z-index": "2147483647", visibility: "visible", opacity: "1", "pointer-events": "none", transform: "none", filter: "none", "clip-path": "none", mask: "none",
      contain: "strict", overflow: "visible" }
    for (const [name, value] of Object.entries(place)) host.style.setProperty(name, value, "important")
    const shadow = host.attachShadow({ mode: "closed" })
    const probe = document.createElementNS(NS, "svg")
    probe.setAttribute("width", "0"), probe.setAttribute("height", "0"), probe.style.cssText = "position: absolute; left: 0; top: 0; display: block"
    shadow.append(probe), root.append(host)
    const at = probe.getScreenCTM()
    probe.remove()
    const screen = at && Math.abs(at.a * at.d - at.b * at.c) > 1e-9 ? at.inverse() : null
    return { host, shadow, width, height, screen }
  }

  /** On a reference stage (a shadow root over the page, `screen` the matrix from the screen into it), the drawing an element of the
   * page's svg `outer` is drawn again in: an svg of its own of the same size and viewBox, carried onto `outer` on the screen by CSS
   * as `outer` is, so the browser sets both alike: on the pixel grid (an svg at 0.4 px is drawn a pixel over from the same shapes in one
   * at 0: a move alone is made by its place, to the fraction of a pixel), and its letters at the size they are laid out at (a text
   * under a CSS scale is laid out at another size than one under the same scale in its svg's transform, its letters 2 px apart under
   * scale(1, 3)). With the matrix that carries `outer`'s user space into it. One per outer svg; null when it has no screen matrix. */
  function referenceRoot(shadow, roots, outer, screen) {
    if (roots.has(outer)) return roots.get(outer)
    const NS = "http://www.w3.org/2000/svg", svg = document.createElementNS(NS, "svg"), at = outer.getScreenCTM(), own = getComputedStyle(outer)
    let root = null
    if (at && screen) {
      for (const name of ["viewBox", "preserveAspectRatio"]) if (outer.hasAttribute(name)) svg.setAttribute(name, outer.getAttribute(name))
      svg.style.cssText = `position: absolute; left: 0; top: 0; display: block; overflow: visible; margin: 0; padding: 0; border: 0; width: ${own.width}; height: ${own.height}; transform-origin: 0 0`
      shadow.append(svg)
      const bare = svg.getScreenCTM()
      if (bare) {
        const lift = screen.multiply(at).multiply(bare.inverse()).multiply(screen.inverse())
        if ([lift.a - 1, lift.b, lift.c, lift.d - 1].every((d) => Math.abs(d) < 1e-9)) svg.style.left = `${lift.e}px`, svg.style.top = `${lift.f}px`
        else svg.style.transform = `matrix(${[lift.a, lift.b, lift.c, lift.d, lift.e, lift.f].join(", ")})`
        const into = svg.getScreenCTM()
        root = into ? { svg, back: into.inverse(), clips: new Map() } : null
      }
    }
    roots.set(outer, root)
    return root
  }
  const outermost = (element) => { let top = element instanceof SVGSVGElement ? element : element.ownerSVGElement; while (top?.ownerSVGElement) top = top.ownerSVGElement; return top }

  function putBackStyle(node, value) {
    if (value === null) node.removeAttribute("style")
    else if (node.getAttribute("style") !== value) node.setAttribute("style", value)
  }

  const TEXT_ELEMENTS = [], TEXT_NODES = [], TEXT_HIDDEN = new Map()  // the texts the last texts() measured (elements, text nodes); what textsShown(false) changed on each node
  let TEXT_REFERENCE = null  // the stage textReference draws the texts on, apart from the page
  // what a text is drawn again with (textReference): where an SVG text's letters go (its attributes), its type, and its paint
  const TEXT_PLACE = ["x", "y", "dx", "dy", "rotate", "textLength", "lengthAdjust", "xml:space"]
  // its type: every font longhand the browser computes for it (a variant such as tabular figures as much as the family), and how
  // its letters are spaced, shaped, decorated and set
  const TEXT_TYPE_ALSO = ["letter-spacing", "word-spacing", "text-transform", "text-rendering", "-webkit-font-smoothing", "writing-mode", "text-orientation",
    "direction", "unicode-bidi", "text-decoration-line", "text-decoration-style", "text-decoration-color", "text-decoration-thickness", "text-underline-offset",
    "text-underline-position", "text-emphasis-style", "text-emphasis-color", "text-emphasis-position", "-webkit-locale", "text-spacing-trim", "text-autospace"]
  const textType = (style) => [...[...style].filter((name) => name.startsWith("font")), ...TEXT_TYPE_ALSO]
  const TEXT_SVG_PAINT = ["fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-dasharray", "stroke-dashoffset", "stroke-linecap",
    "stroke-linejoin", "stroke-miterlimit", "paint-order", "text-anchor", "dominant-baseline", "alignment-baseline", "baseline-shift", "white-space", "display", "visibility"]
  const TEXT_HTML_PAINT = ["color", "-webkit-text-fill-color", "-webkit-text-stroke-width", "-webkit-text-stroke-color", "paint-order", "text-shadow"]
  const HALOS = new Map()  // a kit label's own style while plotFurniture draws its halo in its text colour, to put back whole
  let REFERENCE = null  // the stage plotReference draws a plot's marks on, apart from the page
  let CALIBRATION = null  // the stage referenceCalibrate fills with one colour

  /** Which way a text runs on the screen, "x" or "y", from where its first and last letters are drawn (so a rotation, a vertical writing
   * mode or a transform on any ancestor is counted); null for a single letter. Not from its box: a "…" or a "−" is taller than wide
   * (review codex-54, finding 2). */
  function writingAlong(node) {
    const content = node.textContent
    const first = content.search(/\S/), last = content.length - 1 - [...content].reverse().join("").search(/\S/)
    if (first < 0 || last <= first) return null
    const centre = (at) => { const range = document.createRange(); range.setStart(node, at); range.setEnd(node, at + 1)
      const box = range.getBoundingClientRect(); return [box.x + box.width / 2, box.y + box.height / 2] }
    const [a, b] = [centre(first), centre(last)]
    const dx = Math.abs(b[0] - a[0]), dy = Math.abs(b[1] - a[1])
    return dx === 0 && dy === 0 ? null : dx >= dy ? "x" : "y"
  }

  /** For each of a text node's line boxes, which way it runs ("x", "y", or null for a line of one letter): from the first and the
   * last letter whose centre lies in that box. A long text past LETTERS letters falls back to its first and last letters. */
  function lineAlongs(node, rects) {
    const LETTERS = 800, content = node.textContent
    if (content.length > LETTERS) return rects.map(() => writingAlong(node))
    const ends = rects.map(() => null)
    for (let at = 0; at < content.length; at++) {
      if (/\s/.test(content[at])) continue
      const range = document.createRange(); range.setStart(node, at); range.setEnd(node, at + 1)
      const box = range.getBoundingClientRect(), x = box.x + box.width / 2, y = box.y + box.height / 2
      const index = rects.findIndex((rect) => x >= rect.x - 0.5 && x <= rect.right + 0.5 && y >= rect.y - 0.5 && y <= rect.bottom + 0.5)
      if (index < 0) continue
      ends[index] = ends[index] ? [ends[index][0], [x, y]] : [[x, y], [x, y]]
    }
    return ends.map((pair) => {
      if (!pair) return null
      const dx = Math.abs(pair[1][0] - pair[0][0]), dy = Math.abs(pair[1][1] - pair[0][1])
      return dx === 0 && dy === 0 ? null : dx >= dy ? "x" : "y"
    })
  }

  /** A rectangle's corners, in order round it, each carried by `map`. */
  const quadOf = (x, y, width, height, map) => [[x, y], [x + width, y], [x + width, y + height], [x, y + height]].map(map)

  /** Whether the upright box of a quadrilateral is the box the browser says it draws (within a pixel each side): a map that gives back
   * every box the browser draws is the map it draws with. */
  function fits(corners, rect, slack = 1) {
    const xs = corners.map(([x]) => x), ys = corners.map(([, y]) => y)
    return Math.abs(least(xs) - rect.left) <= slack && Math.abs(most(xs) - rect.right) <= slack
      && Math.abs(least(ys) - rect.top) <= slack && Math.abs(most(ys) - rect.bottom) <= slack
  }

  /** How a point of a drawing gets to the screen: the matrix the browser itself composes for an SVG element (getScreenCTM: its own
   * transforms and every transform around it, SVG and CSS, an HTML box's included), with how far it stretches at most. Never fitted
   * or worked out from styles (review codex-60, finding 1: a turn and scale fitted to letters' centres, which lie on one line, could
   * not see a scaleY(3) across it). Checked before it is used: carried by it, the element's own box must land where the browser
   * draws it; where it does not (a 3D transform, a perspective: no flat matrix carries them) there is no map, and what was to be
   * measured through it is said as not measurable. */
  function screenMap(element, probe = element) {
    const matrix = probe.getScreenCTM?.()
    if (!matrix || ![matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f].every(Number.isFinite)) return null
    const map = ([x, y]) => { const p = new DOMPoint(x, y).matrixTransform(matrix); return [p.x, p.y] }
    if (probe === element) {
      let box
      try { box = element.getBBox() } catch { return null }
      if (!fits(quadOf(box.x, box.y, box.width, box.height, map), element.getBoundingClientRect())) return null
    }
    const sum = matrix.a ** 2 + matrix.b ** 2 + matrix.c ** 2 + matrix.d ** 2, det = matrix.a * matrix.d - matrix.b * matrix.c
    return { map, stretch: Math.sqrt((sum + Math.sqrt(Math.max(0, sum * sum - 4 * det * det))) / 2) }
  }

  /** The screen quadrilateral of each letter (not white space) of a text node, at most 800, its corners in order round it: a
   * letter's own shape on the screen, never the upright box around it, which a turned label fills with its neighbours (review
   * codex-59, finding 2). An SVG letter's extent is carried to the screen by the text's own matrix (screenMap). An HTML letter's box
   * is read where layout puts it (every transform around it set aside) and carried by the matrix of a probe drawn in the letter's
   * own element: the browser's composition of every transform around it, a scale across the line as much as one along it (review
   * codex-60, finding 1). Each letter so carried must land in the box the browser draws it in; null when one does not, or no map
   * can be had: the text cannot be measured, and is said so. */
  function glyphBoxes(node, element) {
    const content = node.textContent, letters = []
    for (let at = 0; at < content.length && letters.length < 800; at++) if (!/\s/.test(content[at])) letters.push(at)
    if (element instanceof SVGTextContentElement) {
      let offset = 0
      for (const child of element.childNodes) { if (child === node) break; offset += child.textContent.length }
      const screen = screenMap(element)
      if (!screen) return null
      return letters.flatMap((at) => {
        let extent
        try { extent = element.getExtentOfChar(offset + at) } catch { return [] }
        return [quadOf(extent.x, extent.y, extent.width, extent.height, screen.map)]
      })
    }
    const boxes = () => letters.map((at) => { const range = document.createRange(); range.setStart(node, at); range.setEnd(node, at + 1); return range.getBoundingClientRect() })
    const drawn = boxes()
    const kept = drawn.map((box, index) => [box, index]).filter(([box]) => box.width > 0 && box.height > 0)
    const turned = []
    for (let at = element; at && at.nodeType === 1; at = at.parentElement) {
      const style = getComputedStyle(at)
      if ([style.transform, style.rotate, style.scale, style.translate, style.offsetPath].some((value) => value && value !== "none")) turned.push([at, at.getAttribute("style")])
    }
    if (!turned.length) return kept.map(([box]) => quadOf(box.x, box.y, box.width, box.height, (point) => point))
    // the probe: an empty drawing out of the flow (it moves no letter), at its place in the letters' own element
    const probe = document.createElementNS(SVG, "svg")
    probe.setAttribute("width", "0"), probe.setAttribute("height", "0"), probe.setAttribute("aria-hidden", "true")
    probe.style.cssText = ["position: absolute", "display: block", "width: 0", "height: 0", "margin: 0", "padding: 0", "border: 0", "transform: none",
      "translate: none", "rotate: none", "scale: none", "offset-path: none"].map((rule) => `${rule} !important`).join("; ")
    element.append(probe)
    try {
      const screen = screenMap(element, probe)
      if (!screen) return null
      // every transform around set aside, as an identity: a box with a transform keeps what it holds positioned in it
      for (const [at] of turned) {
        at.style.setProperty("transform", "matrix(1, 0, 0, 1, 0, 0)", "important")
        for (const name of ["rotate", "scale", "translate", "offset-path"]) at.style.setProperty(name, "none", "important")
      }
      let laid, origin
      try {
        laid = boxes()
        const box = probe.getBoundingClientRect()
        origin = [box.x, box.y]
      } finally { for (const [at, value] of turned) putBackStyle(at, value) }
      const quads = kept.map(([box, index]) => [box, quadOf(laid[index].x - origin[0], laid[index].y - origin[1], laid[index].width, laid[index].height, screen.map)])
      return quads.every(([box, corners]) => fits(corners, box)) ? quads.map(([, corners]) => corners) : null
    } finally { probe.remove() }
  }

  /** The clip a plot mark is meant to be drawn within, on the screen: the plot's own (`clip`) for a mark of the kit's clipped marks
   * layer, else the card (a dot whose centre is in the plot is drawn whole in its unclipped layer). */
  function meantClip(leaf, clip) {
    for (let at = leaf.parentElement; at; at = at.parentElement) if (KIT_CLIPS.has(at)) return clip
    const card = page.card.getBoundingClientRect()
    return { left: card.left, top: card.top, right: card.right, bottom: card.bottom }
  }

  /** Whether a mark can be drawn again, by construction, as the kit means it (plotReference): a shape of its own geometry (path, line,
   * polyline, polygon, rect, circle, ellipse) painted with plain colours. One that paints with something it refers to (a marker, a
   * pattern or gradient, context paint), or that is no such shape (<use>, an image, a foreignObject), cannot: it is not measurable,
   * and its placement is withheld (review codex-62: registration is complete, or the mark is said not measurable). */
  const SHAPES = { path: ["d"], line: ["x1", "y1", "x2", "y2"], polyline: ["points"], polygon: ["points"], rect: ["x", "y", "width", "height", "rx", "ry"],
    circle: ["cx", "cy", "r"], ellipse: ["cx", "cy", "rx", "ry"] }
  const PAINT = ["fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-dasharray", "stroke-dashoffset",
    "stroke-linecap", "stroke-linejoin", "stroke-miterlimit", "paint-order", "shape-rendering", "vector-effect"]
  function buildable(leaf) {
    if (!(leaf.namespaceURI === "http://www.w3.org/2000/svg" && SHAPES[leaf.localName])) return false
    const style = getComputedStyle(leaf), plain = (paint) => paint === "none" || /^rgba?\([^()]*\)$/.test(paint || "")
    return plain(style.fill) && plain(style.stroke) && ![style.markerStart, style.markerMid, style.markerEnd].some((value) => value && value !== "none")
  }

  // A mark's course is measured in pieces: along a stroke one every STEP px of the screen, over a fill tiles TILE px square, at most
  // PIECES for a mark (longer or larger ones in fewer, larger pieces).
  const STEP = 2, TILE = 4, PIECES = 4000

  /** A plot mark under a clip or mask as the kit means it drawn, for the renderer to read its ink along: runs of pieces on the
   * screen (quadrilaterals, in order along the mark), its stroke followed along its length a piece every STEP px as wide as it
   * paints, its fill (or picture) in rows of tiles, only within the plot's own clip `clip` (what the kit cuts off is not the mark's).
   * Words are read by the text checks. {unmeasured: true} where no matrix carries it to where it is drawn (screenMap). */
  function courseOf(leaf, clip, pad) {
    if (leaf.localName === "text") return {}
    if (!buildable(leaf)) return { unmeasured: true }
    const screen = screenMap(leaf)
    if (!screen) return { unmeasured: true }
    const style = getComputedStyle(leaf), runs = [], { map, stretch } = screen
    const within = ([x, y]) => x >= clip.left && x <= clip.right && y >= clip.top && y <= clip.bottom
    const paints = (paint, opacity) => Boolean(paint) && paint !== "none" && Number(opacity) > 0
    if (paints(style.stroke, style.strokeOpacity) && leaf instanceof SVGGeometryElement) {
      // a geometry with no course (an empty path, a rectangle of no size) has no point along it: nothing of a stroke to follow
      let total = 0, at = null
      try { total = leaf.getTotalLength(); leaf.getPointAtLength(0); at = (t) => { const p = leaf.getPointAtLength(t); return map([p.x, p.y]) } } catch {}
      const count = at ? Math.max(1, Math.min(PIECES, Math.ceil((total * stretch) / STEP))) : 0, apart = (total * stretch) / Math.max(1, count)
      let run = []
      for (let k = 0; k < count; k++) {
        const a = at((total * k) / count), b = at((total * (k + 1)) / count)
        const length = Math.hypot(b[0] - a[0], b[1] - a[1])
        // a piece that leaps (a path's move to its next part) or lies outside the plot's clip ends the run it is in
        if (length > 3 * apart + 1 || !within([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2])) { if (run.length) runs.push(run); run = []; continue }
        const [ux, uy] = length > 1e-9 ? [(b[0] - a[0]) / length, (b[1] - a[1]) / length] : [1, 0], [nx, ny] = [-uy * pad, ux * pad]
        const [sx, sy, ex, ey] = [a[0] - ux * 0.5, a[1] - uy * 0.5, b[0] + ux * 0.5, b[1] + uy * 0.5]
        run.push([[sx + nx, sy + ny], [ex + nx, ey + ny], [ex - nx, ey - ny], [sx - nx, sy - ny]])
      }
      if (run.length) runs.push(run)
    }
    const area = leaf instanceof SVGImageElement || leaf instanceof SVGUseElement || (paints(style.fill, style.fillOpacity) && leaf.localName !== "line")
    if (area) {
      let box
      try { box = leaf.getBBox() } catch { box = null }
      if (box && box.width > 0 && box.height > 0) {
        let across = Math.max(1, Math.ceil((box.width * stretch) / TILE)), down = Math.max(1, Math.ceil((box.height * stretch) / TILE))
        const shrink = Math.sqrt(Math.min(1, PIECES / (across * down)))
        across = Math.max(1, Math.floor(across * shrink)), down = Math.max(1, Math.floor(down * shrink))
        for (let j = 0; j < down; j++) {
          let run = []
          for (let i = 0; i < across; i++) {
            const corners = quadOf(box.x + (box.width * i) / across, box.y + (box.height * j) / down, box.width / across, box.height / down, map)
            const centre = [corners.reduce((sum, [x]) => sum + x, 0) / 4, corners.reduce((sum, [, y]) => sum + y, 0) / 4]
            if (!within(centre)) { if (run.length) runs.push(run); run = []; continue }
            run.push(corners)
          }
          if (run.length) runs.push(run)
        }
      }
    }
    return { runs }
  }

  /** Marks judged together (fine, or very many) under a clip or mask: their box on the screen in rows of tiles, within the plot's clip. */
  function tiles(box, clip) {
    const [x1, y1] = [Math.max(box[0], clip.left), Math.max(box[1], clip.top)], [x2, y2] = [Math.min(box[0] + box[2], clip.right), Math.min(box[1] + box[3], clip.bottom)]
    if (!(x2 > x1 && y2 > y1)) return []
    let across = Math.max(1, Math.ceil((x2 - x1) / TILE)), down = Math.max(1, Math.ceil((y2 - y1) / TILE))
    const shrink = Math.sqrt(Math.min(1, PIECES / (across * down)))
    across = Math.max(1, Math.floor(across * shrink)), down = Math.max(1, Math.floor(down * shrink))
    const w = (x2 - x1) / across, h = (y2 - y1) / down
    return Array.from({ length: down }, (_, j) => Array.from({ length: across }, (_, i) => quadOf(x1 + i * w, y1 + j * h, w, h, (point) => point)))
  }

  function texts(card) {
    const found = []
    TEXT_ELEMENTS.length = 0
    TEXT_NODES.length = 0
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
      let alpha = 1
      for (let at = element; at && at !== page.card; at = at.parentElement) alpha *= Number(getComputedStyle(at).opacity)
      if (!(alpha >= 0.05)) continue
      if (!rects.length) {
        // a text with no box a pixel wide and tall is no text to read, unless a transform squeezed it there: then it is a text made
        // too small to read, said as such, not passed over (review codex-33, finding 1: scale(1 .01), scale(0 1))
        // a text inside a subtree hidden with display: none is no text drawn at all (review codex-35, finding 2)
        if (element.checkVisibility && !element.checkVisibility()) continue
        const scale = drawnScale(element), font = parseFloat(style.fontSize) || 0
        if (!(font > 0) || (scale !== null && font * scale >= 1)) continue
        // under a perspective or a 3D transform its size cannot be told: said as such (review codex-34, finding 1)
        if (scale === null) {
          const rect = element.getBoundingClientRect()
          found.push({ text: text.slice(0, 48), rects: [[rect.x - card.x, rect.y - card.y, rect.width, rect.height]], thin: true, size: 0, flat: false })
          continue
        }
        const rect = element.getBoundingClientRect()
        found.push({ text: text.slice(0, 48), rects: [[rect.x - card.x, rect.y - card.y, rect.width, rect.height]], thin: true,
          ...(scale > 1e-6 ? { size: font * scale } : { size: 0, collapsed: true }) })
        continue
      }
      TEXT_ELEMENTS.includes(element) || TEXT_ELEMENTS.push(element)
      TEXT_NODES.push(node)
      found.push({
        text: text.slice(0, 48),
        element: TEXT_ELEMENTS.indexOf(element),
        node: TEXT_NODES.length - 1,
        along: writingAlong(node),
        // every fragment: each line of a text is measured (review codex-56, finding 2: a clipped second line went unseen)
        rects: rects.slice(0, 64).map((rect) => [rect.x - card.x, rect.y - card.y, rect.width, rect.height]),
        // which way each of those lines runs, from the letters drawn in it alone: a move from one line to the next is no direction
        // (review codex-57, finding 2: "READABLE\n0" was taken to run down, and its two lines were read as one)
        alongs: svg ? [writingAlong(node)] : lineAlongs(node, rects.slice(0, 64)),
        // its colour, as the page gives it; how it reads is measured in the frame by pixels (textsShown), not worked out from its styles
        color: svg ? style.fill : style.color,
        // a text squeezed to nothing in some direction is said as such: a size of 0 is no unknown size (review codex-32, finding 1)
        ...(() => { const scale = drawnScale(element), font = parseFloat(style.fontSize) || 0
          return scale === null ? { size: 0, flat: false } : font > 0 && !(scale > 1e-6) ? { size: 0, collapsed: true } : { size: font * scale } })(),
        clipped: cutOff(element, rects),
        // each letter's own box: a letter is cut when it loses its ink against the text drawn again (textReference), whatever its
        // neighbours keep (review codex-58, finding 1: a masked decimal point was 12 of 7,618 ink pixels of its label); a text whose
        // letters cannot be carried to where they are drawn is said as not measurable, never passed (review codex-60, finding 1)
        ...(() => {
          const glyphs = glyphBoxes(node, element)
          return glyphs ? { glyphs: glyphs.map((corners) => corners.map(([x, y]) => [x - card.x, y - card.y])) } : { unmeasured: true }
        })(),
        covered: coveredBy(element, rects),
        effect: paintedOver(element),
        crossed: crossedBy(lines, rects, element),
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
    // the colour the kit draws its grid in, as the page has it now
    const probe = document.createElement("span")
    probe.style.color = "var(--line)"
    page.card.append(probe)
    const gridColour = getComputedStyle(probe).color
    probe.remove()
    for (const shape of page.stage.querySelectorAll("line, polyline, polygon, path")) {
      if (points.length > 30000 || typeof shape.getTotalLength !== "function") continue
      const style = getComputedStyle(shape)
      // A plot's grid runs faint behind its labels by design. Only a line the kit drew as one, in its axes, as thin and in the colour
      // the kit gave it, is passed over, and only for text painted over it (crossedBy): never a line by its name (review codex-6,
      // finding 2), never one recoloured or raised over the labels (review codex-7, finding 2).
      const grid = GRIDS.has(shape) && shape.closest(".x-plot-axes") && parseFloat(style.strokeWidth) <= 1.5 && style.stroke === gridColour ? shape : null
      if (style.stroke === "none" || !(parseFloat(style.strokeWidth) > 0) || style.visibility !== "visible" || !(Number(style.strokeOpacity) * Number(style.opacity) >= 0.2)) continue
      const matrix = shape.getScreenCTM()
      let length = 0
      try { length = shape.getTotalLength() } catch { continue }
      if (!matrix || !(length > 0)) continue
      const step = Math.max(3, length / 400)
      for (let at = 0; at <= length; at += step) {
        const point = shape.getPointAtLength(at)
        const seen = new DOMPoint(point.x, point.y).matrixTransform(matrix)
        points.push([seen.x, seen.y, grid])
      }
    }
    return points
  }

  /** Whether lines of a drawing run through this text: points of them well inside its boxes (a line ending at its
   *  edge, or passing beside it, is fine). */
  function crossedBy(points, rects, element) {
    let inside = 0
    for (const rect of rects.slice(0, 4)) {
      const dx = rect.width * 0.12, dy = rect.height * 0.2
      for (const [x, y, grid] of points)
        if (!(grid && grid.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING) && x > rect.x + dx && x < rect.right - dx && y > rect.y + dy && y < rect.bottom - dy) inside++
    }
    return inside >= 3
  }

  /**
   * Boxes and shapes the edge of the frame cuts off: an element drawn with a fill or a border (or a shape of a drawing)
   * that reaches past the card. Seen 2026-11-23: the "输入" box of a pipeline row half outside the frame; only text was
   * checked for being cut off.
   */
  // Whether a kit plot's data can be seen is judged by pixels, not by reasoning about styles: the renderer takes the frame once more with
  // every plot's data layers out of the picture (display: none, which nothing inside can undo) and compares the plot areas. Whatever
  // hides the data (a style sheet, a clip, a mask, a filter, something painted over it) leaves the two the same (reviews codex-12 to
  // codex-14: each judgement by layout missed another way of hiding it).
  function areaOnScreen(svg, pad = 0) {
    const area = PLOT_AREA.get(svg), m = svg.getScreenCTM()
    if (!area || !m) return svg.getBoundingClientRect()
    const corners = [[area.x - pad, area.y - pad], [area.x + area.width + pad, area.y - pad], [area.x - pad, area.y + area.height + pad], [area.x + area.width + pad, area.y + area.height + pad]]
      .map(([x, y]) => new DOMPoint(x, y).matrixTransform(m))
    const xs = corners.map((p) => p.x), ys = corners.map((p) => p.y), x = Math.min(...xs), y = Math.min(...ys)
    return { x, y, left: x, top: y, width: Math.max(...xs) - x, height: Math.max(...ys) - y, right: Math.max(...xs), bottom: Math.max(...ys) }
  }

  function plotAreas() {
    // every plot this drawing made, as registered when it was made: one that is no longer on the stage, or has no box there, is said
    // as gone (review codex-22, finding 2: a second plot set to display: none left the check with it)
    // and every kit plot on the stage now, however it got there: a plot made once and put back on each drawing is not made again,
    // and was in no check (review codex-25, finding 1)
    const out = [], onStage = [...page.stage.querySelectorAll("svg")]
    const plots = [...new Set([...PLOTS_DRAWN, ...onStage.filter((svg) => PLOT_DATA.has(svg))])]
    plots.forEach((svg, n) => {
      const index = onStage.indexOf(svg), name = svg.querySelector(".x-plot-title")?.textContent || `plot ${n + 1}`
      // the plot area as drawn, through the svg's screen matrix: never the box of a live-only layer, which a module may hide without changing
      // a pixel (review codex-44, finding 1: a hover target set to display: none made the whole plot "gone")
      const box = index < 0 || !svg.getClientRects().length ? null : areaOnScreen(svg)
      // and the plot's own clip on the screen (its area and 2 units round it, as the kit clips its marks): a mark is measured inside it
      const clip = box && areaOnScreen(svg, 2)
      if (box && box.width >= 1 && box.height >= 1) out.push({ name, x: box.x, y: box.y, width: box.width, height: box.height, index, clip: [clip.x, clip.y, clip.width, clip.height], items: plotItems(svg, box, clip) })
      else out.push({ name, gone: true })
    })
    // a copy of a kit plot (cloneNode, innerHTML) carries its data-x-plot and is no plot of the kit's: it has no data layers or items to
    // judge, so it is said, never passed over (review codex-26, finding 1). A module's own svg is its own, whatever attributes it uses
    // (review codex-27, finding 3: one with data-item was taken for a copy)
    onStage.filter((svg) => !PLOT_DATA.has(svg) && svg.hasAttribute("data-x-plot")).forEach((svg, n) => {
      out.push({ name: svg.querySelector(".x-plot-title")?.textContent || `plot copy ${n + 1}`, copy: true })
    })
    return out
  }

  // The data items of a plot (each series, each shape) and where each is drawn within the plot; a series hidden in the legend is left out
  // (hidden there by the person, not by the module). An item whose box is empty is drawn nowhere: it is reported as unseen with no box.
  function plotItems(svg, area, clip) {
    // every item the plot drew, as registered when it was drawn; its nodes are looked for now, in the whole svg (a node moved is still
    // its node). Each mark of it is a part with its own box, and the renderer judges each part drawn alone: every other mark of the
    // plot hidden, compared with every mark hidden. A sibling's pixels never stand for a mark (review codex-21, findings 2 and 4: an
    // area's own boundary vouched for its hidden fill; a hidden line was judged with the data over it). A mark gone, or moved wholly out
    // of the plot, is counted (finding 1). A bar the kit drew at 0 is not a mark to be seen (finding 3). A mark under a pixel, and every
    // mark of a plot of more than MANY, is judged with the rest of its item: one such mark alone shows nothing a person could see.
    const registered = PLOT_ITEMS.get(svg) || []
    const found = new Map(registered.map(({ key, name, marks }) => [key, { key, name, marks, own: [], fine: [], left: 0, gone: 0, outside: 0, off: false }]))
    const all = []
    // whose each mark is: first every mark the item was drawn with, wherever in the svg it now is; then a mark found under one of an
    // item's nodes that no item was drawn with. A mark moved into another series stays its own series' (review codex-36, finding 2).
    const owner = new Map(), drawnWith = new Set()
    for (const item of registered) for (const leaf of item.leaves) if (svg.contains(leaf)) owner.set(leaf, item.key), drawnWith.add(leaf)
    for (const node of svg.querySelectorAll("[data-item]")) {
      const key = node.getAttribute("data-item")
      if (found.has(key)) for (const leaf of leaves(node)) if (!owner.has(leaf)) owner.set(leaf, key)
    }
    const marksOf = new Map(registered.map(({ key }) => [key, []]))
    for (const [leaf, key] of owner) marksOf.get(key).push(leaf)
    for (const item of registered) {
      const entry = found.get(item.key)
      // every item drawn is judged, whatever classes it has: a frame is drawn fresh, so a series the person hid in the legend is never
      // in one, and a module's own .x-off is no reason to pass a hidden series over (review codex-24, finding 3)
      for (const leaf of marksOf.get(item.key)) {
        all.push(leaf)
        if (!ZERO.has(leaf) && drawnWith.has(leaf)) entry.left++
        const rect = leaf.getBoundingClientRect()
        if (ZERO.has(leaf) && !(rect.width > 0.01 && rect.height > 0.01)) continue
        const { pad, alone } = paintOf(leaf, svg)
        // a mark with no extent of its own still paints where its stroke reaches (a line of two equal points, its round cap: review
        // codex-22, finding 3); one with neither is drawn nowhere
        // a mark judged alone is judged by its pixels even with no extent: how far it paints cannot be told (review codex-26, finding 3:
        // a round cap 10% wide was said to be drawn nowhere)
        if (!alone && !(rect.width > 0 || rect.height > 0) && !(pad > 1)) { entry.gone++; continue }
        // a mark whose reach cannot be told is judged by its pixels over the whole plot, wherever its geometry lies: what it paints may
        // be in the plot though its box is not (review codex-32, finding 2: a point moved out, its shadow drawn back where it was)
        let x1 = Math.max(area.left, rect.left - pad), y1 = Math.max(area.top, rect.top - pad), x2 = Math.min(area.right, rect.right + pad), y2 = Math.min(area.bottom, rect.bottom + pad)
        if (!(x2 > x1 && y2 > y1)) {
          if (!alone) { entry.outside++; continue }
          ;[x1, y1, x2, y2] = [area.left, area.top, area.right, area.bottom]
        }
        // a mark whose reach cannot be told is never one of the fine marks judged together: its box says nothing of how far it paints
        // and where it is meant to show: in the plot's clip if the kit drew it in its clipped layer, else wherever it reaches in the
        // figure (a dot on the plot's edge is drawn whole, its half outside the plot as much its own: review codex-61, finding 2)
        const own = [rect.left - pad, rect.top - pad, rect.width + 2 * pad, rect.height + 2 * pad], meant = meantClip(leaf, clip)
        ;(alone || (rect.width + 2 * pad - 2 >= 1 && rect.height + 2 * pad - 2 >= 1) ? entry.own : entry.fine).push([leaf, [x1, y1, x2 - x1, y2 - y1], alone, pad, own, meant])
      }
    }
    const shown = [...found.values()]
    const many = shown.reduce((sum, entry) => sum + entry.own.length, 0) > MANY
    const groups = new Map(), union = (boxes) => {
      const x1 = least(boxes.map((b) => b[0])), y1 = least(boxes.map((b) => b[1])), x2 = most(boxes.map((b) => b[0] + b[2])), y2 = most(boxes.map((b) => b[1] + b[3]))
      return [x1, y1, x2 - x1, y2 - y1]
    }
    const items = shown.map(({ key, name, marks, own, fine, left, gone, outside }) => {
      const parts = []
      const together = many ? [...own, ...fine] : fine
      const bounds = (meant) => ({ bounds: [meant.left, meant.top, meant.right - meant.left, meant.bottom - meant.top] })
      if (!many) for (const [leaf, box, alone, pad, , meant] of own) {
        const id = `m${groups.size}`
        groups.set(id, [leaf])
        // every mark is read along its course in the frame as composed (not only one under a clip or mask): whatever lies over it
        parts.push({ id, box, ...(alone ? { alone: true } : {}), ...courseOf(leaf, meant, pad), ...bounds(meant) })
      }
      // marks judged together are judged alone as a group when any of them paints out of reach of its box (a plot of more than MANY)
      if (together.length) {
        const id = `g${groups.size}`, box = union(together.map(([, box]) => box))
        groups.set(id, together.map(([leaf]) => leaf))
        parts.push({ id, box, together: together.length, ...(together.some(([, , alone]) => alone) ? { alone: true } : {}),
          ...(together.some(([leaf]) => !buildable(leaf)) ? { unmeasured: true } : {}),
          ...(() => {
            // the marks' own reach, not cut to the plot; within the plot's clip only if every one of them is the kit's clipped layer's
            const meant = together.reduce((wide, [, , , , , one]) => ({ left: Math.min(wide.left, one.left), top: Math.min(wide.top, one.top),
              right: Math.max(wide.right, one.right), bottom: Math.max(wide.bottom, one.bottom) }), { left: Infinity, top: Infinity, right: -Infinity, bottom: -Infinity })
            return { runs: tiles(union(together.map(([, , , , own]) => own)), meant), ...bounds(meant) }
          })() })
      }
      return { key, name, marks, missing: Math.max(0, marks - left) + gone, outside, parts }
    })
    MARK_LIST.set(svg, { all, groups })
    return items
  }

  /** How far past its geometry a mark paints, in px, and whether that cannot be told. The reach is worked out only for a mark drawn
   * by nothing but its geometry, its stroke and its transform; anything else that can move paint, on the mark or anywhere above it
   * (a filter on a group, the plot's svg or the page; a marker; an outline or shadow of the mark or of a group whose box follows its
   * marks; a stroke that does not scale with its mark), makes it a mark judged in a batch of its own. Reviews codex-22 to codex-24
   * each found one more such property left out of a list of what moves paint; this asks instead whether anything but the plain
   * drawing is there. */
  function paintOf(leaf, svg) {
    // the stroke's reach in px is its width times the most the mark's transform stretches any direction (the larger singular value
    // of the whole matrix: review codex-23, finding 1), and never less than its geometry shows it is stretched on the page
    const style = getComputedStyle(leaf), ctm = leaf.getScreenCTM?.()
    const most = ctm ? (() => { const s = ctm.a ** 2 + ctm.b ** 2 + ctm.c ** 2 + ctm.d ** 2, det = ctm.a * ctm.d - ctm.b * ctm.c; return Math.sqrt((s + Math.sqrt(Math.max(0, s * s - 4 * det * det))) / 2) })() : 1
    let shown = 1
    try { const box = leaf.getBBox(), rect = leaf.getBoundingClientRect(); shown = Math.max(box.width > 0 ? rect.width / box.width : 1, box.height > 0 ? rect.height / box.height : 1) } catch {}
    const scale = Math.max(most || 1, shown || 1)
    // a stroke width the reach is worked out from is a plain length in px; a percentage or an expression is the viewport's or the
    // page's to resolve, and a mark drawn with one is judged alone (review codex-25, finding 2: "10%" was read as 10 px)
    const plainWidth = /^\d*\.?\d+(e[+-]?\d+)?px$/i.test(style.strokeWidth.trim())
    const width = style.stroke !== "none" && plainWidth ? parseFloat(style.strokeWidth) : 0
    const reach = style.strokeLinejoin.startsWith("miter") && leaf.localName !== "circle" && leaf.localName !== "ellipse" ? Math.max(Math.SQRT2, parseFloat(style.strokeMiterlimit) || 4) : Math.SQRT2
    const set = (value) => value && value !== "none" && value !== "normal"
    const decorated = (s) => (set(s.outlineStyle) && parseFloat(s.outlineWidth) > 0) || set(s.boxShadow)
    // on the mark itself: anything that paints past its geometry and stroke, or a stroke that keeps its width when the mark is scaled
    let alone = (style.stroke !== "none" && !plainWidth) || set(style.filter) || decorated(style) || set(style.textShadow) || parseFloat(style.webkitTextStrokeWidth) > 0
      || [style.markerStart, style.markerMid, style.markerEnd].some(set) || set(style.vectorEffect) || set(style.backdropFilter)
    // above it, to the page's root: a filter anywhere moves what is drawn inside it; a group's outline or shadow follows its marks
    // (an outline on the svg or an HTML box above it stays where it is whatever is hidden, the same with each mark and with none)
    for (let at = leaf.parentElement; !alone && at; at = at.parentElement) {
      const s = getComputedStyle(at)
      alone = set(s.filter) || (at instanceof SVGElement && at !== svg && decorated(s)) || set(s.backdropFilter) || /matrix3d|perspective/.test(s.transform) || set(s.perspective)
    }
    return { pad: (width * scale / 2) * reach + 1, alone }
  }

  /** The marks a node is drawn with: itself, if it is one, and every one inside it. */
  const MARKS = "circle, ellipse, rect, path, line, polyline, polygon, text, image, use"
  // (words with no letters, and a path with no course, only a move to its one point (a line of one point, drawn by its dot), draw
  // nothing whatever is done to them, and are not counted)
  const marksSomething = (leaf) => (leaf.localName === "text" ? leaf.textContent.trim() !== ""
    : leaf.localName === "path" ? !/^\s*(M[^A-Za-z]*)?$/i.test(leaf.getAttribute("d") || "") : true)
  const leaves = (node) => [...(node.matches(MARKS) ? [node] : []), ...node.querySelectorAll(MARKS)].filter(marksSomething)

  function cutBoxes(card) {
    const found = []
    for (const element of page.stage.querySelectorAll("*")) {
      if (found.length >= 8) break
      const rect = clipped(element)
      if (rect.width < 2 || rect.height < 2 || rect.right <= card.x || rect.x >= card.right || rect.bottom <= card.y || rect.y >= card.bottom) continue
      if (rect.x >= card.x - 2 && rect.y >= card.y - 2 && rect.right <= card.right + 2 && rect.bottom <= card.bottom + 2) continue
      if (!drawn(element)) continue
      found.push(named(element))
    }
    return found
  }

  /** The id a url(…) reference names in this document, however it is written (#c, or this page's address and #c), else null
   *  (review codex-7, finding 5: an absolute address of this page was taken for no clip). */
  function sameDocument(value) {
    const raw = ((value || "").match(/^url\(\s*(["']?)(.*)\1\s*\)$/) || [])[2]
    if (!raw) return null
    try {
      // a fragment is the id as written when it does not decode (review codex-8, finding 4: "#c%" threw and stopped every check)
      if (raw.startsWith("#")) { const id = raw.slice(1); try { return id ? decodeURIComponent(id) : null } catch { return id } }
      const url = new URL(raw, document.baseURI), here = new URL(location.href)
      url.hash.length > 1 || (() => { throw 0 })()
      const target = url.hash
      url.hash = "", here.hash = ""
      if (url.href !== here.href) return null
      try { return decodeURIComponent(target.slice(1)) } catch { return target.slice(1) }
    } catch { return null }
  }

  /** The part of an element that shows: its box, within every clip path drawn around it (a plot's line that runs past the axis is
   * cut at the plot's edge, not at the card's). */
  function clipped(element) {
    const box = element.getBoundingClientRect()
    let [x, y, right, bottom] = [box.x, box.y, box.right, box.bottom]
    for (let at = element; at instanceof SVGElement; at = at.parentElement) {
      // the clip in effect, CSS included (review codex-6, finding 1: clip-path: none in a style was overruled by the attribute)
      const id = sameDocument(getComputedStyle(at).clipPath)
      const clip = id && document.getElementById(id), matrix = clip && at.getScreenCTM()
      // Only a clip whose shapes stand where getBBox says: no transform on it or them, no clip of its own, user units. Any other clip is
      // left out, so the box counts whole: a cut is reported rather than hidden (review codex-3, findings 3 and 7).
      // One rectangle, whoever drew it, checked for every way CSS moves it as well (review codex-4, finding 3: a CSS translate moved a
      // clip unseen; review codex-5, finding 3: an ordinary clip of a module's own was not measured, and its box was said to be cut).
      const shape = clip && clip.children.length === 1 && clip.firstElementChild instanceof SVGRectElement ? clip.firstElementChild : null
      const plain = (node) => { const style = getComputedStyle(node); return !node.hasAttribute("transform") && !node.hasAttribute("clip-path") && ["transform", "translate", "rotate", "scale"].every((key) => [undefined, "", "none"].includes(style[key])) && (!style.offsetPath || style.offsetPath === "none") }
      // whitespace between elements and units named as the default are an ordinary clip (review codex-6, finding 4)
      if (!shape || !matrix || (clip.getAttribute("clipPathUnits") ?? "userSpaceOnUse") !== "userSpaceOnUse" || !plain(clip) || !plain(shape)) continue
      const shapes = [shape]
      const corners = shapes.flatMap((child) => {
        const b = child.getBBox()
        return [[b.x, b.y], [b.x + b.width, b.y], [b.x, b.y + b.height], [b.x + b.width, b.y + b.height]].map(([px, py]) => new DOMPoint(px, py).matrixTransform(matrix))
      })
      if (!corners.length) continue
      x = Math.max(x, least(corners.map((p) => p.x))), y = Math.max(y, least(corners.map((p) => p.y)))
      right = Math.min(right, most(corners.map((p) => p.x))), bottom = Math.min(bottom, most(corners.map((p) => p.y)))
    }
    return { x, y, right, bottom, width: Math.max(0, right - x), height: Math.max(0, bottom - y) }
  }

  /** Whether an element shows as a box or a shape of its own: a fill, a border, a picture, or a drawing's shape. */
  function drawn(element) {
    if (element instanceof SVGSVGElement || element instanceof SVGGElement) return false
    if (element instanceof SVGElement) {
      const style = getComputedStyle(element)
      if (style.visibility !== "visible" || !(Number(style.opacity) > 0.05)) return false
      // a picture, another drawing used here or HTML inside the drawing shows whatever fill and stroke it inherits (review codex-1, finding 3)
      if (element instanceof SVGImageElement || element instanceof SVGUseElement || element instanceof SVGForeignObjectElement || style.filter !== "none") return true
      return style.fill !== "none" || style.stroke !== "none"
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
        // The first element at that point that is the text's own or draws something: a layer that only takes the
        // pointer (a plot's hover area, fill and stroke "none") lies over the text and hides nothing.
        const top = document.elementsFromPoint(rect.x + rect.width * fx, rect.y + rect.height * fy)
          .find((item) => item === element || element.contains(item) || item.contains(element) || (!pointerOnly(item) && drawsOver(item)))
        if (!top || top === element || element.contains(top) || top.contains(element)) continue
        hits++
        by = by || named(top)
      }
    }
    return total && hits / total >= 0.4 ? by : ""
  }

  const HITS = new WeakSet(), GRIDS = new WeakSet()  // what the kit itself made: its pointer layers, its grid lines
  const PLOT_AREA = new WeakMap()  // a kit plot's svg -> its plot area in its own units, as drawn
  const KIT_CLIPS = new WeakMap()  // a kit plot's marks layer -> the clip the kit drew it with: its clipPath, as made, and its rectangle
  const FURNITURE = new WeakMap()  // a kit plot's svg -> what the kit drew in it that is not data, as it drew it
  const PLOT_DATA = new WeakMap(), PLOT_ITEMS = new WeakMap()  // a kit plot's svg -> the layers its data is drawn in; -> the items it drew
  const kitMade = (set, element) => (set.add(element), element)
  // The renderer hides a node for a frame and puts back the page's own inline display after, whatever it was (it never clears a page's
  // own display: none, which would show what the page hid).
  const HIDDEN = new WeakMap()
  const ZERO = new WeakSet(), MARK_LIST = new WeakMap(), MANY = 2000
  let PLOTS_DRAWN = []  // the kit's zero bars; a plot's svg -> its marks as last listed
  const hide = (node) => { if (!HIDDEN.has(node)) HIDDEN.set(node, [node.style.getPropertyValue("display"), node.style.getPropertyPriority("display")]); node.style.setProperty("display", "none", "important") }
  const unhide = (node) => { if (!HIDDEN.has(node)) return; const [value, priority] = HIDDEN.get(node); HIDDEN.delete(node); value ? node.style.setProperty("display", value, priority) : node.style.removeProperty("display") }

  /** The kit's own layers that only take the pointer (a plot's hover area): they draw nothing, by the kit's own making. Nothing else is
   * passed over for what its fill or stroke says (review codex-2, finding 4: a filter paints with fill and stroke none). */
  function pointerOnly(element) {
    // only the rectangles the kit made for the pointer, never one a module named so (review codex-4, finding 5)
    if (!HITS.has(element)) return false
    const style = getComputedStyle(element)  // and only while it paints nothing (review codex-3, finding 2: one filled white hid a label)
    const none = (paint, opacity) => paint === "none" || /rgba\([^)]*,\s*0\)$/.test(paint) || Number(opacity) === 0
    // every way it could paint: fill, stroke, a filter, an outline, a shadow (review codex-20, finding 2: an inset outline covered a label)
    const outline = style.outlineStyle === "none" || parseFloat(style.outlineWidth) === 0 || none(style.outlineColor, 1)
    return style.filter === "none" && none(style.fill, style.fillOpacity) && none(style.stroke, style.strokeOpacity) && outline && style.boxShadow === "none"
  }

  /** What, on the text or any element it is in, makes what it shows other than its colour on what lies under it: a filter (an feFlood
   * paints over everything in its group, a brightness(0) turns any colour black) or a blend mode. Its look cannot be told from styles, so it
   * is said, never measured as if plain (review codex-46, finding 1: a group's flood filter erased its label, and the label's own colour
   * passed against white). A drop shadow alone only adds paint around it, and is left to the contrast check. */
  function paintedOver(element) {
    // through the document root: a filter on the card, the body or the page itself changes the text as much (review codex-47, finding 1)
    for (let at = element; at && at.nodeType === 1; at = at.parentElement) {
      const style = getComputedStyle(at)
      const filter = style.filter && style.filter !== "none" && style.filter.replace(/drop-shadow\((?:[^()]|\([^()]*\))*\)/g, "").trim()
      if (filter) return `filter ${style.filter}`.slice(0, 80)
      if (style.mixBlendMode && style.mixBlendMode !== "normal") return `blend mode ${style.mixBlendMode}`
    }
    return ""
  }

  /** Whether an element paints nothing at all, whatever its fill: an opacity of 0 on it or on any element it is in (opacity multiplies down
   * the tree and is not inherited, so each one is read), or visibility hidden (review codex-45, finding 1: a pointer target filled white at
   * opacity 0 was said to cover a label its pixels left as they were). */
  function paintsNothing(element) {
    if (["hidden", "collapse"].includes(getComputedStyle(element).visibility)) return true
    let opacity = 1
    for (let at = element; at && at.nodeType === 1; at = at.parentElement) opacity *= Number(getComputedStyle(at).opacity)
    return opacity <= 0.001
  }

  /** Whether an element hides what is under it: a fill, a picture, a shape of a drawing, or words of its own. */
  function drawsOver(element) {
    if (paintsNothing(element)) return false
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

  /** A comma-separated CSS list split at its top level only: the commas inside a gradient's parentheses stay in it. */
  function topLevel(value) {
    // quoted strings (a data URL's own parentheses and commas) and escapes are not the list's (review codex-57, finding 3)
    const parts = [], text = value || ""
    let depth = 0, start = 0, quote = null
    for (let i = 0; i < text.length; i++) {
      const c = text[i]
      if (c === "\\") { i++; continue }
      if (quote) { if (c === quote) quote = null; continue }
      if (c === '"' || c === "'") quote = c
      else if (c === "(") depth++
      else if (c === ")") depth = Math.max(0, depth - 1)
      else if (c === "," && depth === 0) { parts.push(text.slice(start, i)); start = i + 1 }
    }
    if (text) parts.push(text.slice(start))
    return parts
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

---
name: illustrate
description: 'Explain with pictures: put found, generated or annotated pictures and stepped interactive explainers into an answer, and mark up or retouch a picture the user sent. Use when an explanation is easier to see than to read (a structure, a pipeline, an algorithm step by step, a curve or distribution, a heat map, boxes and coordinates, a before/after, where something is in a picture), when the user asks for a picture, a diagram, an animation or a demo, or sends a picture and asks about or for changes to it.'
---

# Explain with pictures

An answer can hold pictures and stepped explainers between its paragraphs. The terminal draws them in place.

## Putting a figure in the answer

Every figure tool saves a file and tells you its path. In the answer, write the figure on a line of its own with a
blank line before and after:

    ![What the picture shows · where it is from](/path/the/tool/returned.png)

- The caption is read under the picture: say what to look at, and credit a picture that is not yours
  (`· cv-tricks.com`, `· NASA, public domain, Wikimedia Commons`).
- Two to four pictures on one line stand side by side: `![原图](a.png) ![标注后](b.png)`.
- A path ending in `.explainer.json` (from `explainer_render`) is a stepped explainer; it stands alone on its line.
- Only local files are drawn. A remote URL stays a link: bring it in with `figure_add` first.
- Write around the figure: one sentence before it saying what it is for, and the explanation after it referring to
  what is visible (the numbered pins, the highlighted box, step 3).
- One good figure beats three. Do not illustrate what a sentence already makes clear.
- Show a found picture only if it shows what the answer is about. If the search finds nothing that does, say so in
  one sentence and draw the thing as an explainer instead; never present a picture of something else as the thing.

## Which picture: choose by the shape of the idea

Decide first what the reader has to see, then take the form that shows exactly that. A flow chart is the right
picture only for order and dependency; most other ideas look wrong as boxes in a line. Several forms are open to you,
mix them in one answer when the explanation has several parts (a diagram for the structure, then a stepped explainer
for the one step that is hard), and say in a sentence what to look at in each.

| The idea is about | Show it as | With |
|---|---|---|
| Order, dependency, data flow, a pipeline, calls between parts | a flow chart or sequence diagram | ```` ```mermaid ```` `flowchart LR`/`TD`, `sequenceDiagram` (no tool) |
| States and what moves between them | a state diagram | ```` ```mermaid ```` `stateDiagram-v2` |
| Events in time, phases, a schedule, a branch history | a timeline, a Gantt chart, a commit graph | ```` ```mermaid ```` `timeline`, `gantt`, `gitGraph` |
| The same graph changing (a forward pass, then the gradients flowing back; a token moving through a pipeline) | a stepped graph | `explainer_render { module: "graph-steps", data }` |
| Space and geometry: boxes that overlap, regions, coordinates, distances, vectors and angles, receptive fields, anchors, a crop | the shapes drawn where they are, on axes | `plot-steps` with `shapes` (`rect`, `point`, `arrow`, `polygon`, `overlap` whose label says `{iou}`, computed by the kit), `equal: true`, `down: true` for image coordinates; in your own module `kit.plot` |
| Arrays, matrices, grids, tensors, memory | cells, coloured by role | `array-steps` for an array changing; `kit.grid` in a module |
| Values in a grid: attention, a confusion matrix, a kernel, a DP table, quantization buckets | a heat map: colour by value, the number in each cell, row and column names, a scale | `heatmap-steps` (steps outline cells with `mark`); in your own module `kit.heatmap` |
| Trees and hierarchies | a tree | `tree-steps`; a static hierarchy as ```` ```mermaid ```` `flowchart TD` |
| Numbers against numbers: a curve, a distribution, ROC/PR, a trade-off, a learning-rate schedule, a before/after measure | a plot with named axes and units, ticks, a legend or labels at the lines | `plot-steps` with `series` (points computed in code); in your own module `kit.plot` (`kind`: line, points, area, step, bars; `hline`/`vline` for a threshold) |
| An algorithm or operation on a small worked example | the example, step by step | `array-steps`, `tree-steps`, `graph-steps`, or your own module; a library module if one covers it (`list: true`) |
| Motion: a wave, a pendulum, an orbit, an easing curve | an animation | a module with `play` |
| Options compared on several properties | a table | a Markdown table (no tool) |
| A formula and where its parts come from | the formula, then its parts | LaTeX (`$…$`, `$$…$$`, `\underbrace{…}_{…}`), and a diagram beside it if the parts flow into each other |
| A real thing: a device, a place, a paper's figure, a screenshot | the real picture | `figure_find` then `figure_add { pick }` (or `{ choose }` to let the user pick); a picture its site will not hand over: the agent browser, below |
| Parts of a picture: where to look, what is which | the picture marked up | `figure_annotate` (numbered pins, boxes, arrows, spotlight) |
| An evocative scene nobody has drawn; a changed version of a picture | a generated picture | `figure_generate` |
| A sketch the user will move around and edit: a system on a whiteboard, zones and boxes they rearrange | an editable canvas | the `draw` tools (Excalidraw, watched at http://127.0.0.1:3271): look at it with its screenshot after drawing, export PNG and bring it in with `figure_add` to show it in the answer |
| A poster, a composite, several text layers or masks | a layered design | the GIMP tools |

Placing graph nodes by hand is what goes wrong (overlapping boxes, labels on lines): for a graph, let `graph-steps`
or Mermaid place them. Placing shapes by their own coordinates is right when the coordinates are the content: a
box at (x1, y1, x2, y2), a point on a curve. Compute every coordinate and value in code, never by eye.

What makes a figure right, not just neat:
- Numbers come from computation: points of a curve, cells of a table, intersections and IoU are computed (in the
  module, or in the shell and passed as data), never typed in. Check what must hold before drawing it (a row of
  attention sums to 1, a probability lies in [0, 1], x1 < x2) and throw an error when it does not.
- One name and one colour per thing across the whole answer: if the text writes $z_1 = W_1 x + b_1$ and draws the
  gradient red, the figure says `z₁`, not `layer1_out`, and the gradient is red there too.
- A plot names both axes, with units, and says which line is which (a legend, or the name at the line).
- Three or four colours with a meaning each (the tones below), not one per element.

When the user asks for a kind of picture, make that kind. When a sentence or a short list says it as clearly, write
the sentence: one good figure beats three.

A picture the user attached is named in the conversation by a handle, `media:<hash>`. Pass that handle as `image`,
`source` or a reference. The original is never changed: every tool writes a new file. `figure_add` with no
`source` lists the pictures this session already has, each with its line ready for the answer.

## Finding a picture (`figure_find`)

1. `query` says what the picture should show, in a few words (any language). It reads the pages a web search finds
   for it, the PDFs among them included (a paper's figures come out of the paper itself, drawn sharp), and the
   pictures in office files and e-books. `pages` reads the pages or files you name instead: one you already know shows
   it, a paper's PDF, or the user's own document by its path or `media:<hash>`.
2. Choose from the sheet yourself: the picture that shows exactly what the answer explains and stays readable at
   answer size (a large one; one marked "small" looks small in the answer): a clean diagram for a mechanism, a photo
   for a real object. Pass over screenshots of pages, pictures with a watermark across them, covers and title cards.
3. `figure_add { pick: <number> }` brings it in with its credit and what its source says about it (a figure's full
   caption, a diagram's legend): explain from that, it is more exact than guessing from the picture. Look at what it
   shows you; if it is not right, take another number. Numbers run on across this session's finds.
4. When several pictures fit equally well and the choice is a matter of taste (style, language of the labels, level
   of detail), or the user asked to choose, let them: `figure_add { choose: [3, 5, 8], question: "用哪张图？" }` shows
   them those pictures to pick from, and brings in the one they pick. Never ask in words which one they want.
5. The caption credits the site: `![编码器（左）和解码器（右） · jalammar.github.io](…)`.

## When a site will not hand a picture over: look like a person, in the agent browser

A site may refuse a tool's download (403, hotlink protection), limit it (429), draw the picture with a script (a
chart, a canvas, an SVG built on the page), or show it only inside the page. The agent browser (`web_*` tools, on the
user's agent screen) still sees it as a person does. `figure_find` and `figure_add` name the page when this happens.

1. `web_open { url: <the page> }`, then look: `web_screenshot { lease }`. Read what is there before choosing.
2. Anything small or soft, zoom instead of guessing: `web_screenshot { lease, view_id, region: [x, y, w, h], scale: 3 }`
   draws that part of the page again with 3 times the device pixels (real detail, not an enlargement; up to 4). For
   the picture itself, `web_snapshot` names its ref and `web_screenshot { lease, ref, crop: "element", scale: 3 }`
   takes just it, sharp. If the whole page is drawn small on the agent screen, `web_view { lease, zoom: 150, reason }`
   (or the screen's resolution and scale) makes it larger for you and the user alike; say why in `reason`.
3. Choose the clearest: the whole picture, nothing cut off, nothing over it (a pop-up, a cookie bar: close it first).
4. `figure_add { source: "media:<hash>", credit: "<site>, screenshot of <page>" }` with the handle the screenshot's
   note names, copied exactly (12 characters after `media:`; a handle written from memory finds nothing). From
   there it is a picture like any other: mark it (`figure_annotate`), explain from it, show it.
5. Check what `figure_add` shows you against the page before you mark it: a screenshot is only as right as the area
   you chose. A Note that a side of it "cuts through what is drawn" means part of the picture is missing there: take
   the screenshot again a little larger on that side.

## Marking up a picture (`figure_annotate`)

Positions are 0-1000 across the width and the height, (0, 0) at the top left; a box is `[x1, y1, x2, y2]`.

1. Look at the picture. On a photo with a few large things you can place marks directly. On a diagram, a tall
   or wide picture, small parts or several close together, first call `figure_annotate { image, guide: true }` and
   read the positions off the ruler grid it returns: positions estimated without it drift.
2. Call it on the original with **all the marks of the figure in one call** (each call draws on the picture you
   name; marks from separate calls do not add up). After a guide call you can leave `image` out: it is the picture
   the guide was made from. Typical teaching set: a `box` or `ellipse` (`dash: true` for "roughly here") with a
   short `label` around each thing, `point`s with `n: 1, 2, 3` when the text will walk through parts in order, one
   `arrow` for "this leads here", `spotlight` to dim everything except the region under discussion, `zoom` to
   enlarge a small detail, `blur` or `pixelate` over anything private.
3. Look at the result it shows you, mark by mark: is each one on the thing its label names? A mark that misses
   its target is worse than none: adjust and call again. If you cannot tell where a part is (an unfamiliar
   schematic), do not guess a position: mark what you can see for certain and explain the rest in words.
4. Read its Notes. On a diagram, a page or a chart the tool sees what positions read off the grid get wrong: a box
   outline that runs over words or shapes, or a crop edge that cuts through them (it gives the box that takes them
   in and, where there is one, the box that leaves them out: you know which the box is meant for), a label that
   covers part of the picture (an arrow gets a `from` with room for its label), a side of the picture that cuts
   something off. Use the numbers it gives rather than reading the grid again, and call again. While a Note about
   a mark or the crop stands, the result gives no line for the answer: the figure is ready when a call comes back
   without one.

Keep labels to a few words (Chinese or English) and put the explanation in the answer's text. Use one colour per
meaning (red for the problem, green for the fix), not one per mark.

When you hide something (`blur`, `pixelate`: addresses, keys, faces, names), never write what you hid anywhere in
the answer, not even to list what was covered: say what kind of thing was hidden ("the two email addresses and the
API key"), and check the result that nothing of it is still readable. Not: "owner email: name@example.com → hidden";
that line puts back in the answer what the picture no longer shows. Put a box over each field: a box that cuts
through text, or stops just short of it, grows to the text's ends by itself (the result says so); no measuring is
needed.

Retouching is `ops`, applied in order before the marks: `crop`, `resize`, `rotate`, `flip`, `adjust`
(brightness / contrast / saturation / sharpness are multipliers: 1 = unchanged, 1.15 = 15% more; gamma), `auto`
(contrast, white_balance, levels), `grayscale`, `blur` (with a `radius`: softer), `sharpen`, `pad`, `round` (corner
radius in pixels). Hiding a region is the same in either list: `blur` or `pixelate` with only a `box`. Frames, arrows,
pins and notes are marks, never ops. A
retouch result gives you a ready before/after line: put it in the answer as it is (with captions in the user's
language); the terminal shows the two side by side, so never build a comparison picture yourself. For a change of
content (remove an object, another background, another style) use `figure_generate` with the picture as a
reference. For layered design work (posters, several text layers, masks) the GIMP tools are the right place.

## Generating and editing (`figure_generate`)

The model is FLUX 3 Klein on the V100: about 20 s for a small picture, 40 s for 1024 px, 90 s for an edit. It shares
the card with speech recognition, so one picture at a time; if it answers that the card is busy or hot, say so and
go on without the picture.

- Write the prompt as one full caption of the finished picture: subject, setting, materials, style ("flat vector
  illustration", "watercolour", "photograph, shallow depth of field"), light, framing, background. A short prompt
  gives a generic picture. English works best.
- It cannot spell. Ask for "no text, no labels", then put exact labels on with `figure_annotate`; ask for a plain,
  uncluttered area where the labels will go ("plain background on the right third").
- It does not draw exact diagrams (a network architecture, a chart with real numbers, a formula). Those are
  explainers.
- Editing: look at the picture first (`read` it), then pass it in `references` and write an instruction, not a
  caption of the scene: what changes, each thing named by what is visible, and last what stays. "Add snow falling
  outside the window and put a red knitted scarf on the cat. Keep the cat, its pose, the windowsill, the light and
  the framing." 50-150 words, English. Text that is in the picture and must stay is quoted word for word. Several
  references combine ("the person from picture 1 in the room from picture 2"). An edit keeps its picture's
  proportions; a picture this tool made (about 1 megapixel, sides on the 16 px grid) comes back in its own size, so
  before and after line up.
- Look at what comes back before you use it. If it is wrong, change the prompt and try once more; say so if it
  still is not right rather than showing a wrong picture.

## Writing an explainer (`explainer_render`)

An explainer walks through a mechanism in steps, with option pills that switch between variants (stride 1 or 2,
before or after). You write a module; the tool wraps it in the kit, renders every step of every option combination
to frames, and returns a sheet of the frames for you to check. In the terminal the person steps through the frames
(‹ ›, play, the options) and can open the live page.

Everything you need to write a module is in this text. `explainer_render { list: true }` lists the library:
each module's data, an example, and the one file it is written in, should you want to see how it draws; there is
nothing else to look for on disk.

For a document, a slide, a paper or a report rather than this terminal: `theme: "light"` draws it white, and
`still: true` (or a step number) saves that frame as a PNG of its own; the result gives the line for it.

On the live page (the person opens it from the terminal) a plot answers the pointer: the value of every line at the
pointer, the coordinates of the nearest point, the corners and area of a box; a click on a legend entry dims its
line. A heat map names the cell under the pointer with its exact value. Say so when the reader will want to read
values off it.

The library already has modules you render with your own `data` instead of writing code. For anything they cover,
use them and write no module: data cannot have a syntax error, and they look right (hand-written modules for these
are where the wrong captions, misplaced pointers and broken traces came from).
- `array-steps`: an array (or rows) changing step by step: sorting, partitioning, binary search, two pointers, sliding
  windows. `data: { steps: [{ values: [5,3,8], tones: {"2": "amber"}, pointers: {"i": 0, "j": 2}, caption: "title\nexplanation" }], legend: "…" }`
  Each step holds the whole array as it stands after that step.
- `graph-steps`: any graph laid out for you (computation graphs, pipelines, data flow, state machines, dependencies),
  once or step by step. `data: { nodes: [{ id, label, tone? }], edges: [{ from, to, label?, dashed? }], direction?: "LR" | "TB",
  steps?: [{ tones: { id: tone }, values: { id: "text under the label" }, edges: { "from>to": tone }, labels: { "from>to": "text on the arrow" }, flow?: "back", caption: "title\nexplanation" }], legend? }`
  Each step says only what it shows on top of the plain graph; the boxes keep their places. `flow: "back"` points
  the highlighted arrows backward (gradients). Without `steps`, one frame of the whole graph. A residual or skip
  connection is one more edge (`dashed: true`): the module routes it around the boxes.
- `tree-steps`: a binary tree growing or being searched (BST insertion, heaps), laid out for you.
  `data: { steps: [{ nodes: [{ id: 50 }, { id: 30, parent: 50, side: "L", tone: "green" }], path: [50, 30], caption: "…" }] }`
  Each step lists the whole tree as it stands (every node with its `parent` and `side`, the new one `tone: "green"`),
  not only what changed; `path` is the ids the step walked, root first. Nodes keep their places from step to step.
- Both take versions to switch between in place of `steps`: `variants: { "Lomuto": { steps: […] }, "Hoare": { steps: […] } }`,
  with `choice: "写法"` naming the switch.
- `plot-steps`: numbers and shapes on axes, step by step: curves, distributions, schedules, and geometry at its own
  coordinates. `data: { x: { label, domain?, log? }, y: { … }, series: [{ id, label, points: [[x, y], …], kind?, tone?, dashed? }],
  shapes: [{ id, type: "rect", x1, y1, x2, y2, label } | { type: "overlap", of: ["a", "b"], label: "IoU = {iou}" } | { type: "point" | "arrow" | "hline" | "vline" | "polygon" | "text", … }],
  equal?, down?, steps?: [{ show: [ids], tones: { id: tone }, shapes: [extra], caption }] }`. A series or shape with no
  `id` is in every step; `show` lists the ids a step shows. A box a step does not show still counts for an overlap that
  names it: `show: ["iou"]` shows the overlap alone. (In `kit.plot` itself, a shape with `hidden: true` does the same.)
- `heatmap-steps`: a matrix coloured by value, step by step. `data: { values: [[…]], rows, cols, tone?: "blue" | … | "diverging",
  min?, max?, digits?, legend?, steps?: [{ values?, mark: [[r, c], …], caption }] }`. A step without `values` keeps
  the matrix before it. Keep a panel to 12 × 12 or less; show a slice of a larger one.
- `transposed-conv`: transposed convolution, one input cell per step, stride 1 or 2 (`data: { input: [[…]], kernel: [[…]] }`,
  2-D lists of numbers)
- `git-rebase`: a branch replayed onto main in three steps (before, replaying, after).
  `data: { base: ["A","B","C","D"], fork: 1, branch: ["X","Y"], main: "main", feature: "feature" }`: `base` is main's
  commits oldest first, `fork` the index in `base` the branch starts from (B is 1), `branch` the branch's own commits,
  `main` and `feature` the two branch names.
- `data` is JSON itself (an object), never a string of JSON.

Work the steps out first (every value, every pointer), check them, then pass them as data. A long trace is
easiest to get right with a few lines of code in the shell, printed as the JSON you pass.

Modules saved in earlier sessions are listed by `explainer_render { list: true }`. A module you write that would be
useful again: add `save_as` and `about`.

### The module

`html` is a fragment: optional `<style>`, optional markup, and one `<script>`:

```html
<script>
Explainer.define({
  badge: "Kernel 2×2，全为 1",                       // optional chip beside the title
  // play: 70,                                      // an animation: milliseconds per frame, plays by itself
  controls: [                                       // optional; each is a row of pills, the first option is the default
    { id: "stride", label: "Stride", options: [{ value: "1", label: "1（有重叠）" }, { value: "2", label: "2（无重叠）" }] },
  ],
  steps: (values) => 4,                             // how many steps for these option values (a number or a function)
  render(stage, { step, steps, values, data, kit }) {
    // Draw step `step` (0-based) into `stage`, an empty <div> 836 px wide. Called again for every step and option.
    // `data` is the JSON passed as the tool's `data` ({} when none was given): read it with defaults.
    // Return the caption: first line = the step's title, the rest = one or two sentences.
    return `第 ${step + 1} 步：…\n这一步发生了什么。`
  },
})
</script>
```

An animation is a module whose steps are frames: add `play: 70` (milliseconds per frame) and draw each frame from
`step` (a pendulum at angle θ(step), a wave at phase φ(step)); 24 to 48 frames make one smooth loop. It plays by
itself in the terminal and on the page. Draw the motion yourself this way rather than with a script in the shell.

Rules that keep it working:
- `render` draws the whole step from `step` and `values` alone, every time (the stage is emptied before each call).
  No state carried between calls, no timers, no randomness.
- Draw everything into `stage`. Markup you put outside `render` is not shown; your `<style>` is kept and applies.
- `kit` is there everywhere (also in your own helper functions); `kit.h("svg")`, `kit.h("rect")` and the other SVG
  element names make SVG elements.
- Self-contained: no network, no external scripts, fonts or images (anything from outside is blocked and reported).
- At most 16 option combinations, 64 frames in all. Four to eight steps is what people follow; an animation
  can use up to 64 frames.
- Every step should change something visible, and the caption should say what changed and why.
- Use the kit's colours (below) so it looks like the rest; do not set page backgrounds or fonts.

### The kit (`kit` in render)

Build steps from `kit.grid` (arrays, matrices, memory, tables of numbers) and `kit.graph` (trees, graphs, commit
histories, pipelines) where they fit: they already look like the rest, in every theme, with no CSS of your own.
Write your own markup and `<style>` only for what neither can show.

- `kit.width` — the stage's width in px (836). Size layouts against it.
- `kit.row(parent, props?)`, `kit.col(parent, props?)` — a horizontal group (children spread across the width) and
  a vertical one; both return the new element. `kit.label(parent, text)`, `kit.note(parent, text)`.
- `kit.grid(parent, { values, size, gap, title, tone, text, pop })` — a matrix of rounded cells. `values` is a 2-D
  array (a flat array is one row); `size` the cell edge in px; `tone(r, c, v)` returns a tone for that cell; `text(r, c, v)` what it shows
  (default the value); `pop(r, c, v)` true for cells that should animate in on the live page. `tone`, `text` and
  `pop` may also be one value for every cell (`tone: "green"`).
- `kit.graph(parent, { width, height, nodes, edges })` — a node-link diagram in coordinates you give (it scales to
  the stage). For a graph whose places you would have to work out, use the `graph-steps` module instead: placing
  boxes by hand is where overlapping boxes and labels came from. `nodes: [{ id, x, y, label, tone, shape: "circle" | "box", r, w, h, tag, tagTone }]` (`tag`: text
  under the node, a string or an array of lines). `edges: [[from, to] | { from, to, dashed, label, curve }]`.
- `kit.plot(parent, { x, y, series, shapes, equal, down, legend, title, width, height })` — a plot on axes: it works
  out the ticks, grid, margins and legend, keeps every label clear of lines and other labels, and warns (the render
  lists it) about a point outside an axis's `domain`, a value that is not a finite number, a log axis at or below 0.
  `x`/`y`: `{ label, domain: [min, max], ticks: count | [values], log, format(v), lengthFormat(d) }`: `format`
  says a place on the axis, `lengthFormat` a length along it (a box's width in the readout; without it an axis with a
  `format` says no length, and an area is said only in the data's own numbers). `series` and `shapes` as in
  `plot-steps` above. Returns the `<svg>`: `svg.sx(x)`, `svg.sy(y)` give a value's place, `svg.iou("a", "b")` the
  IoU of two rects.
- `kit.heatmap(parent, { values, rows, cols, tone, min, max, digits, mark, size, title, scale })` — a heat map: each
  number in the colour that reads on its cell, row and column names, a scale bar; warns about ragged rows, names that
  do not match and values outside min…max.
- `kit.h(tag, props, ...children)` and `kit.s(tag, props, ...children)` build any HTML or SVG element
  (`props.text`, `props.class`, `props.style` as an object, `on…` handlers; everything else is an attribute). They
  only make it: put it somewhere (`row.append(kit.h(...))`, or as a child of another `kit.h`).

Tones: `blue` (the thing being read or the active input), `blue-dim` (inputs not active now), `green` (what this
step wrote), `green-dim` (written by earlier steps), `amber` (under comparison, pending), `red` (wrong, removed),
`purple` (a second kind of thing), `ghost` (gone or not yet there). No tone = neutral. Graph nodes take the same
tones.

CSS variables for your own markup: `--text`, `--muted`, `--faint`, `--line`, `--card`, `--raised`, `--cell`, and
per colour `--blue`, `--blue-soft`, `--blue-line`, `--blue-deep` (likewise green, amber, red, purple). `--X-soft` is
a quiet background that the page's text reads on, and `--X-deep` a text colour of that hue that reads on it, in
either theme.

Text in a script is inside string quotes: for quotation marks inside the text write 「」 or “”, not `"` in a
`"…"` string (it ends the string; the renderer makes such quotes curly when that is all that is wrong, and says so).

### A complete small module

```html
<script>
// Binary search for data.target in data.values.
Explainer.define({
  steps: () => trace().length,
  render(stage, { step, kit }) {
    const { values, target } = input()
    const { low, high, mid, found } = trace()[step]
    kit.grid(stage, {
      values: [values], size: Math.floor((kit.width - 8 * (values.length - 1)) / values.length), gap: 8,
      tone: (r, c) => (c === mid ? (found ? "green" : "amber") : c < low || c > high ? "ghost" : "blue-dim"),
    })
    return found
      ? `第 ${step + 1} 步：找到了\n位置 ${mid} 的值就是 ${target}。`
      : `第 ${step + 1} 步：看中间的 ${values[mid]}\n${values[mid]} ${values[mid] < target ? "小于" : "大于"} ${target}，所以只留${values[mid] < target ? "右" : "左"}半边。`
  },
})
function input() { return window.EXPLAINER_DATA || { values: [1, 3, 5, 7, 9, 11, 13], target: 11 } }
function trace() {
  const { values, target } = input(), out = []
  let low = 0, high = values.length - 1
  while (low <= high) {
    const mid = (low + high) >> 1, found = values[mid] === target
    out.push({ low, high, mid, found })
    if (found) break
    if (values[mid] < target) low = mid + 1
    else high = mid - 1
  }
  return out
}
</script>
```

### Checking

The tool shows you every different frame (each step under each option) and lists what a person would see wrong
in them: text hidden under something drawn over it (a grid laid over a row of labels), text too faint against
what is behind it (white on a pale chip), a line drawn through a label (end lines at a label's edge, not its
centre), a box cut off by the edge of the frame, a step drawn small in a mostly empty frame (draw it larger: the
terminal shows the frame at its own width), text cut off or tiny, lines through nodes, errors the page raised. A
person looks at every step and option, so look at every frame yourself too: every step differs from the one
before, nothing is cut off or overlapping, numbers are right (compute them in code, do not type them), captions
match what is highlighted. While problems are listed the result gives no line for the answer: fix the module
(move what overlaps, give text a colour that stands out from its own box) and render again until none is.

In the answer the explainer is the explanation: the person steps through it. Say in a sentence or two what to
watch for (the step where the key thing happens, what an option changes), not every step again in words: the
frames carry their own titles and notes.

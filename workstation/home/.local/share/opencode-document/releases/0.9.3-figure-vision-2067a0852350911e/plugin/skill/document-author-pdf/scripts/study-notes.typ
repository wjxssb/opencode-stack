// study-notes.typ — reusable typst building blocks for turning scraped notes / quiz banks into a clean PDF, so a
// document_author call feeds structured data instead of hand-rolling 180 lines of layout. Same rule as the plugin's
// report-helpers.typ: typst can't import /skills (the compile root is /work), so COPY the #let functions you need
// into the top of your script. Pair with:  #set text(font: "Noto Serif CJK SC")  for any CJK.
//
// Covers the common "scrape → study PDF" shape the Practice Quiz run needed:
//   cover(title, subtitle)          a title block with a rule
//   meta-table((("k","v"),...))     the source/scope/date/legend box
//   ref-table(headers, rows)        a styled reference table (teal header, zebra rows, ragged narrow cells)
//   quiz-heading("Practice Quiz 3", 25)
//   question(n, text, options)      one Q with its options; the correct option highlighted green with a check
//                                   options = ((letter, text, correct?), ...)
// All colours and sizes are plain tokens you can override. Nothing here needs a @preview package.

#let sn-accent = rgb("#15485b")
#let sn-correct-fill = rgb("#e7f6ec")
#let sn-correct-line = rgb("#1f8f4e")

#let cover(title, subtitle: none) = {
  block(width: 100%, inset: 0pt)[
    #text(size: 22pt, weight: "bold")[#title]
    #if subtitle != none { v(2pt); text(size: 14pt, fill: luma(90))[#subtitle] }
    #v(8pt)
    #line(length: 100%, stroke: 1pt + sn-accent)
  ]
  v(4pt)
}

#let meta-table(pairs) = {
  block(fill: luma(247), inset: 10pt, radius: 3pt, width: 100%)[
    #set text(size: 9.5pt)
    #table(columns: (auto, 1fr), stroke: none, column-gutter: 10pt, row-gutter: 4pt,
      ..pairs.map(((k, v)) => ([*#k*], [#v])).flatten())
  ]
  v(10pt)
}

#let ref-table(headers, rows) = {
  let n = headers.len()
  table(columns: n, inset: 6pt, align: left + horizon,
    stroke: 0.5pt + luma(200),
    fill: (x, y) => if y == 0 { sn-accent } else if calc.even(y) { luma(248) } else { white },
    table.header(..headers.map(h => text(fill: white, weight: "bold")[#h])),
    ..rows.flatten().map(c => [#c]))
}

#let quiz-heading(title, count) = heading(level: 2)[#title（#count 题）]

#let question(n, body, options) = block(breakable: false, above: 0.9em, below: 0.6em, width: 100%)[
  #text(weight: "bold")[Q#n.] #body
  #v(2pt)
  #set text(size: 10pt)
  #for (letter, text-body, correct) in options [
    #if correct [
      #block(fill: sn-correct-fill, inset: (x: 6pt, y: 3pt), radius: 2pt, width: 100%,
        stroke: (left: 2pt + sn-correct-line))[
        #text(fill: sn-correct-line, weight: "bold")[#letter.] #text-body
        #h(1fr) #text(fill: sn-correct-line, weight: "bold")[✓ Correct]]
    ] else [
      #block(inset: (x: 6pt, y: 3pt), width: 100%)[#text(fill: luma(70))[#letter.] #text-body]
    ]
  ]
]

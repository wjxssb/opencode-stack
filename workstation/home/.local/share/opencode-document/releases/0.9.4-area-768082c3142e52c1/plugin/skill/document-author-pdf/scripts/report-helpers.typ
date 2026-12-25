// 自写受审模板函数：中文报告常用排版。typst 不能 import /skills（编译根
// 是 /work）——把需要的 #let 函数**复制进脚本开头**再使用。
// 每个函数在 tests/integration/author.test.js 有 DOC_E2E 冒烟测试。

// 键值表（两列：项目/内容）：#kv-table((("试件", "P-001"), ("结论", "合格")))
#let kv-table(pairs) = table(
  columns: (auto, 1fr),
  ..pairs.map(((k, v)) => ([#k], [#v])).flatten(),
)

// 提示框：#note-box("注意", [正文内容])
#let note-box(title, body) = block(
  fill: luma(245), inset: 8pt, radius: 2pt, width: 100%,
  table(
    columns: (2pt, auto), stroke: none,
    fill: (x, y) => if x == 0 { teal } else { luma(245) },
  )[
  ][
    [*#title*\ #body]
  ],
)

// 带注记的行间公式（居中公式 + 右侧小注）：
// #eq-block([由能量守恒], $ E = m c^2 $)
#let eq-block(notes, expr) = grid(
  columns: (1fr, auto, 1fr),
  [], align(center, expr), align(right, text(fill: luma(100), size: 9pt, notes)),
)

// 页眉页脚（用于 #show: page-header-footer.with("检测报告", "第 X 页")）
#let page-header-footer(header-text, footer-text, body) = {
  set page(
    header: align(right, text(size: 9pt, fill: luma(100), header-text)),
    footer: align(center, text(size: 9pt, fill: luma(100), footer-text)),
  )
  body
}

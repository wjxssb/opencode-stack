# pdf 常用任务参考（typst）

相对本文件所在目录（base directory）用 read 工具读取本参考。
`scripts/report-helpers.typ` 提供 4 个常用函数——**typst 编译根是 /work，
不能 import /skills**，把函数定义复制进脚本开头再使用。

## 中文排版
- 必须显式设置字体（默认回退是 IPAGothic/UKai，不是 Noto）：
  `#set text(font: "Noto Serif CJK SC", size: 11pt)`
- 标题字号随 heading 层级自动；改基础字号用上面的 size。
- 段首缩进：`#set par(first-line-indent: 2em, justify: true)`。
- 粗体/斜体：`*粗体*` `_斜体_`（中文斜体由字体合成，效果一般）。

## 表格
```typst
#table(
  columns: 3,
  table.header([试件], [厚度 mm], [结论]),
  table.hline(),
  [P-001], [12.5], [合格],
)
```
- 列宽：`columns: (auto, 1fr, 2cm)`；跨列：`table.cell(colspan: 2)[..]`。
- 键值表直接用 report-helpers.typ 的 `#kv-table`。

## 公式
- 行内 `$x^2$`；块级 `$ x^2 + y^2 = z^2 $`（首尾带空格）。
- 常用：`integral_0^1`、`sum_(i=1)^n`、`frac(a,b)` 或 `a/b`、`dif x`、
  `matrix(1, 2; 3, 4)`、`cases(x^2 & "if" x > 0, 0 & "else")`。
- typst math 只覆盖常用子集；不确定的符号先在冒烟里试一次。

## 页眉页脚
```typst
#show: page-header-footer.with("检测报告", "第 X 页")   // 先复制 report-helpers.typ
// 或手写：
#set page(header: [...], footer: [...])
```
- 页码：`context counter(page).display("1/1", both: true)`。

## 图片（经 inputs 传入）
inputs: ["/path/图.png"] → `#image("in/图.png", width: 80%)`

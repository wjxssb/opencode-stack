# typst 基础（本项目沙箱）

- 标题：`= 一级`、`== 二级`、`=== 三级`
- 列表：`- 项目`
- 表格：`#table(columns: 2)[A][B][C][D]`
- 公式：行内 `$x^2$`；块级 `$ x^2 + y^2 = z^2 $`
- 分页：`#pagebreak()`
- 图片：`#image("in/名字.png")`（图片经 inputs 传入，落在本项目 /in）
- 中文与英文混排直接书写；**中文必须显式
  `#set text(font: "Noto Serif CJK SC")`**（默认回退是 IPAGothic/UKai，
  不是 Noto）
- 禁止 `#import "@preview/..."`（包缓存为空，会失败）

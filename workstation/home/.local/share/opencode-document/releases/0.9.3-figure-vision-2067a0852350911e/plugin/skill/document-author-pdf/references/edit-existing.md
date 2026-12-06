# 编辑已有 PDF

相对本文件所在目录（base directory）用 read 工具读取本参考。

## 原则
PDF 是最终格式，**不能原位改写**。本技能的"编辑"= 提取内容 → 修改脚本 →
重新生成新 PDF（typst 源码重新排版）。

## 流程
1. 若有 typst/脚本源码：直接改脚本，`document_author` 重跑
   （`overwrite: true`，旧文件自动备份到 ~/backups/controlled-writes）。
2. 若只有 PDF：用 document_read / document_extract 取出文字与表格 →
   整理进新的 typst 脚本 → 生成新 PDF（写到新路径，不要覆盖原件）。
3. 如实告知用户：重新生成可能改变原排版的分页/字体细节。

## 局部替换（仅文本、同页同长度）——不推荐
`inputs: [原.pdf]` + pdftk/qpdf 类工具在本沙箱**不可用**；不要尝试在
脚本里改 PDF 字节流。任何内容修改都走"重新生成"。

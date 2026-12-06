---
description: 结构化解析或检索本地文档（PDF/Word/PPT/Excel/EPUB/Notebook，利用 document-router）
agent: build
---

请对以下文档进行结构化阅读/解析/检索：$ARGUMENTS

## 执行指令
1. 严禁使用内置 read 或 shell cat 直接读取二进制文档。
2. 先调用 `document_inspect` 查看文档结构、总页数及目录大纲。
3. 若需查找特定内容，优先使用 `document_search`（支持语义+关键词混合检索），定位后再使用 `document_read` 按页窗口精准读取。
4. 如需在回答中引用原文，先通过 `document_cite` 验证引文准确性。

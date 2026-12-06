---
name: document-router
description: 读取、查找、引用、比较、转换、分析本地文档（PDF/docx/pptx/xlsx/epub/ipynb/图片/扫描件/文件夹/网页上的 PDF，任意页数）。当用户要读取、检查、搜索（含按意思找）、提取（表格/图片/公式/章节/工作表/幻灯片）、引用、比较两个版本、转换格式（含扫描件转可搜索 PDF、PDF 转 Word）或统计分析文档内容时使用。二进制文档不要用内置 read。沙箱隔离、无网络、无 GPU。
metadata:
  version: 0.4.0
  tools:
    - document_inspect
    - document_read
    - document_search
    - document_extract
    - document_cite
    - document_analyze
    - document_status
    - document_compare
    - document_convert
---

# document-router（本地文档读取）

PDF/Office/图片等二进制文档用 `document_*`。内置 `read` 读到 PDF/Word/PowerPoint/Excel/EPUB/notebook 时
也会自动转给 document_read（PDF 的 offset/limit = 页）；需要 view/query/cursor 等选项时直接用 document_read。
`webfetch` 抓到 PDF/Office 链接会把文件存到本地并用 document_read 读出，结果里给出本地路径。
所有解析在 bwrap 沙箱中运行（无网络、无 GPU），CPU-only MinerU 4.0.7。
拖入或粘贴 PDF 时，不支持原生 PDF 的模型会拿到文本及选择性页图（仅视觉模型）；
长 PDF 先读前 4 页，每次请求所有这类附件合计最多 4 张、4 MiB 页图。
纯文本 PDF 不自动附无助于判断的图片；需要核查版面、颜色、曲线或细字时自行选页看图。

## 工具

- `document_inspect {path}`：结构总览，包括页数、PDF 书签目录、需 OCR 的页、幻灯片/工作表、
  notebook 的单元格统计。**未读过的文档先 inspect。**
  - 几千页的 PDF 也会在几秒内返回：页数、书签、文本层先出来；
    版面分析（表格/图/公式统计）在后台继续，结果里写明已分析的页数。
- `document_read {path, range?, query?, locator?, cursor?, view?, tier?}`：
  带 `[doc:…/page:n/block:k]` locator 的正文。
  - 按页窗口读取：每次只解析本次返回的页，任意长度的 PDF 都一样快；
    没读完时给 `next` 游标，带同样的 range/query 加 `cursor` 续读。
  - `query`：按章节标题读（先查 PDF 书签，再查版面标题）。读小说某一章直接用章节名。
  - `range`：PDF 的页；EPUB 的章节、pptx 的幻灯片、notebook 的单元格也用 range 选。
  - `view:"auto"`（默认）：正文，外加文本表达不全的页（表格、图、公式、扫描/OCR 页）
    的**页面图片**；仅当当前模型能看图时才附图，每次最多 4 张。
    输出里的 `more pages with visual content` 列出其余这类页。
  - `view:"image"`：直接给页面图片，每次最多 20 页（JPEG 100 DPI；PDF；装了 LibreOffice 时 docx/pptx/xlsx 也支持）。
  - `.ipynb`：单元格连同输出（文本、报错、图片）一起返回；能看图的模型拿到输出图片。
  - `view:"both"`：正文 + 窗口内每一页的页面图（≤20 页；PDF），版面和文字都要看时用。
  - 图片文件按 Claude 的限制准备：长边 ≤2000 px、≤3.75 MB。
  - 图片文件（png/jpg…）：能看图的模型直接拿到图片本身；需要文字时用 `view:"text"`（走 OCR）。
- `document_search {path, query, recursive?, mode?}`：在**一个文档或整个文件夹**里检索，返回带 locator 的片段。
  - 默认 `mode:"hybrid"`：关键词 BM25 + 本地多语言向量（CPU）融合——换了说法、跨中英文也能找到；
    `mode:"keyword"` 只要精确词，`mode:"semantic"` 只按意思。
  - query 可以是一个问题（"怎样消除残留磁性"）。
  - 先搜到位置，再用 `document_read {locator}` 读全文。
  - 大 PDF 用文本层检索全书（几千页也在秒级）；结果显示 `index partial` 时稍后再调用一次，
    后台会继续建索引。
- `document_extract {path, kind, …}`：取单个对象，
  kind ∈ table / figure / equation / page / section / block / slide / sheet
  （sheet 加 `format:"csv"` 取单元格）。
- `document_cite {path, quote, locator?}`：**逐字引用原文之前先校验**；多条引文用 `quotes: [...]` 一次校验（≤20）。
  - 返回原文精确片段和正确的 locator；
  - 结果是 NOT FOUND 时不要当原文引用，改为转述。
- `document_analyze {script, inputs}`：只读 python 分析（pandas / matplotlib /
  openpyxl / pdfplumber）。
  - 输入文件在 `/in/<文件名>`；
  - 输出 print 摘要（≤16 KB）；图表 `plt.savefig("/out/x.png")`，最多 4 张图会附给模型；
  - 不写宿主文件。统计、汇总、对比、画图用它。
- `document_compare {a, b}`：两个版本的差异（任意格式组合：docx↔docx、PDF↔PDF、docx↔导出的 PDF），
  逐条列出修改/新增/删除，两侧都有 locator，行内 `[-删-]{+增+}`。审合同、比版本用它，不要自己逐段对读。
- `document_convert {path, to, output?}`：格式转换并写文件（与 document_author 相同的写入安全与质检）：
  Office→pdf/docx/xlsx/pptx（LibreOffice）、md/html↔docx/odt/epub（pandoc）、md→pdf、
  **PDF→docx/md/html**（走页面管线，表格和扫描页 OCR 都保留）、**扫描 PDF/图片→可搜索 PDF**（`to:"searchable_pdf"`，中文可用）、xlsx→csv。
- `document_status`：版本、沙箱自检、缓存、近期作业、能力（语义检索/图片 OCR/pandoc）。
- Office 内容完整呈现（document_read 直接给出）：
  - Word **修订**显示为 `<del author="…">旧</del><ins author="…">新</ins>`，**批注**为紧跟锚点的
    `[comment n · 作者 · 日期 · reply to m · resolved] on "锚点": 内容` 块，页眉/页脚/脚注带 `[header]`/`[footer]`/`[footnote]` 标签；
    结果头部 `review:` 行汇总修订与批注数量。引用修订过的句子时，cite 会说明匹配的是接受后还是原文。
  - PowerPoint **演讲者备注**为 `[speaker notes]` 块；隐藏页、幻灯片批注都会标出。
  - Excel **每个工作表一页**，单元格显示为 `值 [=公式]`；文件里没有缓存结果的公式由 LibreOffice 现算并注明；
    日期显示为 ISO 日期；图表给出数据表，单元格批注、合并单元格、隐藏表都会列出。
  - 不能看图的模型：页面里图表/示意图中的文字会以 "Text inside figures (OCR…)" 附在正文后。

## 推荐流程

1. 单个文档：inspect → read（长文档用 range / query（章节名）/ locator 分块读；截断时用 `cursor` 续读，不要整篇重读）。
   校验自己生成的 PDF（页数、目录、抽查几页）：inspect 看页数和书签 → read 抽查 → view:"image" 看版面。
   不要为此另装 pypdf 等工具；需要脚本时用 document_analyze（已带 pypdf/pdfplumber）。
2. 一批文档或文件夹：search → read {locator}。
3. 表格或数据要算数：extract（`format:"csv"`）或 analyze；不要心算大表。
4. 回答中逐字引用原文：cite 校验通过后再写，并附 locator。
5. 视觉结论：先看对应页图；小字或局部细节不清时，用现有 Visual 工具对该页请求区域放大。
   使用工具返回的来源、页码和区域证据；不要从 OCR 文本推断颜色、曲线、版面关系。

## 关键语义

- `tier`：
  - `auto`（默认）：flash 优先；质量门对无文本层、乱码或图片为主的页自动回退 basic OCR；
  - `flash`：只取文本层，快；
  - `basic`：OCR，慢。
  - **standard / advanced / VLM 被有意禁用，永远不要请求。**
- 表格页用 flash（basic 不识别表格）。
- 需要公式 LaTeX 精度时，对该页显式 `tier:"basic"`。
- 扫描件里的表格没有可用的文本抽取路径：
  - 模型能看图时看 auto/image 附带的页面图；
  - 不能看图时如实告知用户。
- 单次结果上限 25000 token（按当前模型的分词器计算，与 Claude Code 的 Read 相同）；`limit` 可以更小。
  locator 从输出**原样复制**，不要自己拼。
- 明确的 range/章节放不进一次结果时，全文会自动存成 Markdown 文件，结果里给出路径和行数：
  用内置 read（offset/limit）按顺序分段读或 grep；汇总前说明读了哪部分。
  `export:true` 强制保存（不给 range 时存整本）。
- 同一请求的结果还在上下文里时，再读会只返回一句"未变化"提示（节省上下文）；
  确实需要重新拿到内容时加 `fresh:true`。
- locator 的 tier 可能是 `text`（poppler 文本层）、`flash`（版面分析）或 `basic`（OCR）；
  同一页之后可能升级到更好的层，旧 locator 仍可用于读取该页。
- MinerU/OCR 是定位与检索辅助，文字抽取成功不等于该页已经视觉核查。
  `images_attached` 说明实际附图页；`image_evidence` 记录来源路径/源 hash、页码、图片 hash、
  `bbox` 及坐标空间（整页图为渲染图像素坐标）。引用具体视觉判断时注明文件、页码；
  需要可核查的局部判断时保留 Visual 返回的区域证据。普通文字回答不必堆放全部 hash。
  未附图页、`visual_pages_pending` 或截断范围按未检查处理；总结范围要与实际读过的页一致。
- 结果里的 `pending`/`layout analysis pending` 表示该页还在后台分析，先用文本层；
  `document_status {path}` 可看后台进度。
- 后台索引完成时，会话里会出现一条 `<document-index … state="done">` 通知（不打断当前任务）；之后检索/统计即覆盖全书。
- 错误码：
  - 重试无意义：SECRET_PATH / TOO_LARGE / UNSUPPORTED_FORMAT / ENCRYPTED / OFFICE_RENDER_UNAVAILABLE；
  - PARSE_FAILED / TIMEOUT 可重试一次；
  - INTERNAL_ERROR 不要重试，如实报告。

## 安全边界

- 秘密路径（SSH 密钥、凭据等）会被拒绝，不要尝试绕过。
- 不在沙箱外运行 mineru；不为"修复"失败而启用 GPU / VLM / 远程推理。

> 制作或编辑文档（docx/pptx/xlsx/pdf）时，改用 document-author-* 技能。

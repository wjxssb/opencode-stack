---
name: document-router
description: 读取、查找、引用、比较、转换、分析本地文档（PDF、Word/Excel/PowerPoint 各版本及模板与宏文件、OpenDocument 与 Flat ODF、WPS、RTF、EPUB、OFD、邮件 eml、SVG/Visio 图、notebook、各种图片含 AVIF/JPEG 2000/HEIC、扫描件、文件夹、网页上的文档，任意页数）。当用户要读取、检查、搜索（含按意思找）、提取（表格/图片/公式/章节/工作表/幻灯片）、引用、比较两个版本、转换格式（含扫描件转可搜索 PDF、PDF 转 Word）或统计分析文档内容时使用。二进制文档不要用内置 read。本机解码和渲染保持沙箱隔离；文档模型通过认证 RPC 在 Debian V100 执行。
metadata:
  version: 0.7.2
  tools:
    - document_inspect
    - document_read
    - document_locate
    - document_search
    - document_extract
    - document_cite
    - document_analyze
    - document_status
    - document_verify_layout
    - document_compare
    - document_convert
---

# document-router（本地文档读取）

PDF/Office/图片等二进制文档用 `document_*`。格式按文件内容判断，不看扩展名：改了扩展名的文件按真实格式读；
扩展名像文档、内容不是（如 Graphviz 的 .dot、gettext 的 .pot）时，内置 `read` 照常按文本读。
内置 `read` 读到下表的文档时会自动转给 document_read（PDF 的 offset/limit = 页）；需要 view/query/cursor 等选项时直接用 document_read。

| 类别 | 格式 |
|---|---|
| Word | docx dotx docm dotm doc dot rtf；WPS 文字 wps wpt（按 Word 97 二进制读）；Works wps |
| Excel | xlsx xltx xlsm xltm xlsb xls xlt；WPS 表格 et ett；csv tsv |
| PowerPoint | pptx ppsx potx pptm ppsm potm ppt pot pps；WPS 演示 dps dpt |
| OpenDocument | odt ott odm fodt；ods ots fods；odp otp fodp；odg otg fodg |
| 版式与电子书 | pdf ofd epub |
| 图形 | svg vsdx vsdm vstx vsd vst（经 PDF 读，矢量文字保留为文字） |
| 图片 | png jpg jpeg jpe gif tif tiff webp bmp jp2 jpx j2k j2c jpc avif heic heif |
| 其他 | eml（邮件正文与附件清单；附件需另存后单独读）、mhtml mht、html htm shtml xhtml、ipynb |
| 不支持（会说明原因和替代办法） | xps oxps、djvu djv、mobi azw azw3 prc、chm、pages numbers key、caj kdh nh、msg、odf |

模板、宏文件、Flat ODF、Works、xlsb、图形、邮件和 AVIF/HEIC/JPEG 2000 会先在同一沙箱里转成标准格式再读，结果里
`normalized` 写明来源格式和转换工具；宏不会进入转换后的副本。透明背景图会先铺白底再识别文字。
加密 PDF：无需打开密码（只有权限限制）的照常读，`document_inspect` 列出权限，复制或改写时遵守；
需要打开密码的返回 ENCRYPTED，向用户要密码，不要猜。
`webfetch` 抓到 PDF/Office 链接会把文件存到本地并用 document_read 读出，结果里给出本地路径。
PDF/图片默认 quality=full：每页执行 Debian V100 版面、OCR、表格与公式分析，文字层仅为辅助证据。V100 不可用时明确失败或待处理，不回退本机 CPU 模型。本机文件解码、PNG 渲染、坐标变换与 Office 确定性解析仍在无网络、无 GPU 的 bwrap 沙箱执行。
拖入或粘贴 PDF 时，不支持原生 PDF 的模型会拿到文本及选择性页图（仅视觉模型）；
长 PDF 先读前 4 页，每次请求所有这类附件合计最多 4 张、4 MiB 页图。
纯文本 PDF 不自动附无助于判断的图片；需要核查版面、颜色、曲线或细字时自行选页看图。

## 图文核查与放大（同一入口）

最终视觉裁定由具备图像输入能力的主模型亲自看图完成（`document_read` 加 `view:"image"`）。OCR、文本抽取、像素测量和几何检查仅作证据，不能代替视觉裁定。附件已返回或声明支持图像，也不等于已经看过对应像素。

无需再搭一条 OCR/VLM 管线。主模型不能看图、模型不可用或页图/局部仍待查看时，保留 `NOT_PROVEN`，不得给视觉 GO。工具本身从不作视觉终审。最终模型结论须绑定本轮成品 SHA、所看页码及全景/局部图像 SHA，并列出未看的部分；重编译后重新验收。

先 inspect 定位，再直接调用可见的 `document_read`。只读子代理也可直接调用读取、提取、检索、比较、分析等只读工具；写文件的 author/convert 不开放给只读角色。不要用 read.image 代替 PDF 参数。

```json
{"path":"/absolute/source.pdf","range":"8,16-17","view":"both","image_format":"png","regions":[{"page":8,"region":[0.1,0.2,0.7,0.45],"dpi":600}]}
```

一次返回带页码的正文、整页全景及指定高清局部。`dpi`/`image_format` 可用于 image 或 both；单独裁一页仍用 `view:"image",range:"8",region:[…]`。坐标为旋转后显示页的归一化左上右下，DPI 72–600。像素上限取当前模型声明的视觉能力（`capabilities.vision`）：整页全景不超过其 overviewSide（未声明时 2000 px），局部 `region` 最大到其 maxSide 与 maxPixels（未声明时 2000 px），结果的 `image_limits` 写明本次上限；实际 DPI 会注明，细字应缩小区域从原 PDF 重渲染。单张图超出字节预算时返回 TOO_LARGE 并给出同 DPI 的分块调用，不静默缩小。不能恢复原扫描件中不存在的细节。

每张 PDF 页图在结果的 `Views` 里各占一行：页码、所看区域（整页为 `[0,0,1,1]`）、请求与实际 DPI（因像素上限被降低时会注明上限）、输出像素、每 PDF 点的像素数，以及该区域内最小常见字高折合多少图像像素。视觉模型大约能读清 9 像素高的字；低于此值的那一行直接给出下一步调用：整页全景能放下时提高 `dpi`，只有局部上限放得下时给出 `region:[0,0,1,1]`，都放不下时给出可直接传入的 `region` 分块。没有文本层的页（扫描件）字号未知，用更高 DPI 的 `region` 看细节。看不清就照该行重新取图，不要对着模糊的图猜。每次放大、换区域时用 `reason` 写明原因（要确认什么、为何放大），它随调用记录并回显在 `Views` 首行。

要找某个词、数字或短语在页面上的确切位置，用 `document_locate`，把返回的 `region` 和 `dpi` 原样传给 `document_read view:"image"`：

```json
{"path":"/absolute/source.pdf","query":["应付金额","Total due"],"range":"3-9","reason":"核对合计金额所在的表格行"}
```

查看 `images_attached` / `image_evidence` 中实际输出的页码、区域、尺寸与 SHA。每次图像原始字节总量限 7.5 MiB（base64 ≤10 MiB）；未输出的请求在 `visual_requests_pending` 提供可直接重发的精确调用，未附整页在 `visual_pages_pending`。文本 `next` 与图像待办分别推进；局部图不等于整页覆盖。公式、手写、颜色、留白结论须核对对应像素，不可因文字可推导而跳过用户要求的看图。检查排版时看各页全景和分栏留白，再细读；留白测量仅是提示，不是审美结论。

“是否排满、是否漏栏”不要靠视觉估百分比，也不要临时重写像素脚本。复用只读 `document_verify_layout`：绑定本轮成品的完整 `expected_sha256`、`expected_pages`，给出每页各栏正文的归一化 `box:[左,上,右,下]`，明确排除页眉/页脚。每个区域同时指定 `min_bottom_reach`、`min_row_coverage`、`max_blank_band`，分别约束触底、有效行覆盖和最大连续空带；仅有底部分隔线不能算填满。所有预期页都必须有区域，逐栏结果不可只报平均数。阈值来自实际排版要求，不可为了通过而放宽；尚未定义测量区域和标准时，先澄清或明确记录假设，不给“满版”结论。

`PASS_REQUIREMENTS` 只证明所声明的像素占用要求，不证明公式正确、文字清晰、内容完整或审美。仍用 `document_read view:"both"` 检查全部受影响页和高清局部。每次重新编译都重新绑定成品 SHA，保留验证契约和结果，禁止把上一版验证结果用于新文件。测量 DPI 72–300、每页最多 1600 万像素；资源超限返回 `NOT_MEASURED`，不会静默降低精度或当作通过。普通高清看图仍支持 600 DPI 局部重渲染。

## 工具

- `document_inspect {path}`：结构总览，包括页数、PDF 书签目录、需 OCR 的页、幻灯片/工作表、
  notebook 的单元格统计。**未读过的文档先 inspect。**
  - 几千页的 PDF 也会在几秒内返回：页数、书签、文本层先出来；
    版面分析（表格/图/公式统计）在后台继续，结果里写明已分析的页数。
- `document_read {path, range?, query?, locator?, cursor?, view?, tier?, reason?}`：
  带 `[doc:…/page:n/block:k]` locator 的正文。
  - 按页窗口读取：每次只解析本次返回的页，任意长度的 PDF 都一样快；
    没读完时给 `next` 游标，带同样的 range/query 加 `cursor` 续读。
  - `query`：按章节标题读（先查 PDF 书签，再查版面标题）。读小说某一章直接用章节名。
  - `range`：PDF 的页；EPUB 的章节、pptx 的幻灯片、notebook 的单元格也用 range 选。
  - `view:"auto"`（默认）：只给文字（文本层；没有可用文本层的页才 OCR），不附页面图。
    要看某页就自己要像素：`view:"image"`（PNG 用 `image_format:"png"`，配 `dpi`/`region`）或 `view:"both"`。
  - `view:"image"`：直接给页面图片，每次最多 20 页（默认 PNG 150 DPI；PDF；装了 LibreOffice 时 docx/pptx/xlsx 也支持）。
    Office 页与 PDF 页一样接受 `dpi`、`image_format`、单页 `region`，同受每次 7.5 MiB 图像预算约束；放不下的页列在 `visual_requests_pending`。
  - `.ipynb`：单元格连同输出（文本、报错、图片）一起返回；能看图的模型拿到输出图片（超出图像上限的按上限缩小后附上，不再略去；每次最多 4 张、7.5 MiB）。
  - `view:"both"`：正文 + 窗口内每一页的页面图（≤20 页；PDF，受图像总预算约束；待办明确返回），版面和文字都要看时用。
  - 图片文件按当前模型的视觉上限准备：整张图长边不超过其 overviewSide（未声明时 2000 px），单张不超过其字节预算（默认 3.75 MiB）。
    无损 PNG 放得下就发 PNG；放不下改发同尺寸 JPEG（质量 90、4:4:4 色度），仍放不下才缩小，结果写明编码与原因，不会因字节数丢图。
    `view:"image", region:[左,上,右,下]`（显示方向图片的比例坐标）从原图像素裁出再按 maxSide 显示，用于看清局部。
  - 图片文件（png/jpg…）：能看图的模型直接拿到图片本身；需要文字时用 `view:"text"`（走 OCR）。
- `document_locate {path, query, range?, ocr?, limit?, reason?}`：**只读**，PDF 页面上的精确定位。
  - `query` 是一个字符串或最多 8 个字符串；匹配不分大小写，忽略空格与换行，可跨相邻单词和行，中文按字匹配。
  - 每个匹配给出页码、匹配到的文字、`box`（显示页的归一化 `[左,上,右,下]`，左上角为原点，与 `document_read` 的 `region` 同一坐标）、
    PDF 点坐标、来源（`text-layer` 或 `ocr`，OCR 附置信度），以及加了边距的 `region` 和建议 `dpi`。
  - 有文本层的页查文本层；没有文本层的页默认用 OCR（`ocr:"auto"`，每次最多新识别 8 页，结果会列出未识别的页）；
    `ocr:"never"` 只查文本层，`ocr:"always"` 对有文本层的页也做 OCR（图中文字、文本层有误时）。
  - `limit` 是返回的匹配总数（默认 20，最多 100），多个 query 轮流分配；每个 query 的匹配总数始终完整给出。
  - 仅支持 PDF；其他格式先用 `document_convert` 转成 PDF。按意思找段落仍用 `document_search`。
- `document_search {path, query, recursive?, mode?}`：在**一个文档或整个文件夹**里检索，返回带 locator 的片段。
  - 默认 `mode:"hybrid"`：关键词 BM25 + 本地多语言向量（CPU）融合——换了说法、跨中英文也能找到；
    `mode:"keyword"` 只要精确词，`mode:"semantic"` 只按意思。
  - query 可以是一个问题（"怎样消除残留磁性"）。
  - 先搜到位置，再用 `document_read {locator}` 读全文。
  - 大 PDF 用文本层检索全书（几千页也在秒级）；结果显示 `index partial` 时稍后再调用一次，
    后台会继续建索引。
- `document_extract {path, kind, …}`：取单个对象，
  kind ∈ table / figure / equation / page / section / block / slide / sheet
  （sheet 加 `format:"csv"` 取单元格；figure 加 `include_image:true` 附图形本身：版面框略加边距，
  按当前模型像素上限所允许的最高 DPI 渲染为无损 PNG；没有版面框时才附整页并注明）。
- `document_cite {path, quote, locator?}`：**逐字引用原文之前先校验**；多条引文用 `quotes: [...]` 一次校验（≤20）。
  - 返回原文精确片段和正确的 locator；
  - 结果是 NOT FOUND 时不要当原文引用，改为转述。
- `document_analyze {script, inputs}`：只读 python 分析（pandas / matplotlib /
  openpyxl / pdfplumber）。
  - 输入文件在 `/in/<文件名>`；
  - 输出 print 摘要（≤16 KB）；图表 `plt.savefig("/out/x.png")`（默认 200 dpi），最多 4 张图会附给模型；
    超出模型图像上限的图按上限适配（PNG 放不下改同尺寸 JPEG 质量 90、4:4:4，仍放不下才缩小）后附上，不因体积丢弃；每次合计 7.5 MiB；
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
5. 视觉结论：先看对应页图；小字或局部细节不清时，按结果 `Views` 行给出的调用提高 DPI 或分块重看，
   要看某段文字所在位置先 `document_locate` 再按返回的 `region` 取图；非 PDF 的画面仍用现有 Visual 工具放大。
   使用工具返回的来源、页码和区域证据；不要从 OCR 文本推断颜色、曲线、版面关系。

## 关键语义

- 对外只有 `quality:"full"`。旧 `tier:auto|flash|basic` 仅兼容映射到同一完整解析路径；不要请求 standard/advanced/vlm/remote。
- 文字、表格和公式都走 V100；存在文字层也不能跳过结构分析。原生文字保留为辅助证据，冲突必须报告。
- 当前会话能接收图片时直接检查 PNG；纯文本会话说明无法看图并保留 `NOT_PROVEN`，不安装专门视觉模型，也不在 V100 常驻视觉权重。
- 扫描页定位复用已有 OCR 结构块，不加载额外定位模型。返回 block_envelope 时是完整块范围，不是字词紧框；原生 PDF 文字层仍保留词级位置。
- 任意无文字区域可直接用 normalized `region` 或 `read.image.regions` 裁剪（TIFF、JPEG 2000、AVIF、HEIF 由 document_read 先转换，`read.image` 会转去 document_read 给出全图，放大改用 document_read 的 `region`）。`read` 必须保留顶层 path，image.regions[].scale 优先于 image.scale；EXIF 显示方向的原图像素是栅格区域的坐标基准。
- 查看不清或边缘截断时扩大或平移区域重读；结构框与像素边界检查仅为定位证据，不代替实际视觉判断。有界重读仍不满足时保留未解决状态。
- 单次结果上限 25000 token（按当前模型的分词器计算，与 Claude Code 的 Read 相同）；`limit` 可以更小。
  locator 从输出**原样复制**，不要自己拼。
- 明确的 range/章节放不进一次结果时，全文会自动存成 Markdown 文件，结果里给出路径和行数：
  用内置 read（offset/limit）按顺序分段读或 grep；汇总前说明读了哪部分。
  `export:true` 强制保存（不给 range 时存整本）。
- 同一请求的结果还在上下文里时，再读会只返回一句"未变化"提示（节省上下文）；
  确实需要重新拿到内容时加 `fresh:true`。
- 新 locator 的 tier 是 `full`；历史 `text/flash/basic` locator 保留回溯兼容；
  同一页之后可能升级到更好的层，旧 locator 仍可用于读取该页。
- OCR 是定位与检索辅助，文字抽取成功不等于该页已经视觉核查。
  `images_attached` 说明实际附图页；`image_evidence` 记录来源路径/源 hash、页码、图片 hash、
  `bbox` 及坐标空间（整页图为渲染图像素坐标）。引用具体视觉判断时注明文件、页码；
  需要可核查的局部判断时保留 Visual 返回的区域证据。普通文字回答不必堆放全部 hash。
  未附图页、`visual_pages_pending` 或截断范围按未检查处理；总结范围要与实际读过的页一致。
- 结果里的 `pending`/`layout analysis pending` 表示该页尚未完成完整分析；不能把辅助文字层当作已完成的 full 结果；
  `document_status {path}` 可看后台进度。
- 后台索引完成时，会话里会出现一条 `<document-index … state="done">` 通知（不打断当前任务）；之后检索/统计即覆盖全书。
- 错误码：
  - 重试无意义：SECRET_PATH / TOO_LARGE / UNSUPPORTED_FORMAT / ENCRYPTED / UNSAFE_CONTAINER / OFFICE_RENDER_UNAVAILABLE；
    UNSAFE_CONTAINER 是压缩包有越界路径、重复条目或解压炸弹，原样告诉用户，不要设法绕过；
  - PARSE_FAILED / TIMEOUT 可重试一次；
  - INTERNAL_ERROR 不要重试，如实报告。

## 安全边界

- 秘密路径（SSH 密钥、凭据等）会被拒绝，不要尝试绕过。
- 不执行本机 MinerU/CPU OCR，不绕过 V100 认证、文件授权、资源限制或 bwrap 隔离。PDF 页的 PNG 超出单图预算时按返回的分块调用取更小的显式局部，不静默转 JPEG 或按字节预算缩小；图片文件按上文先转同尺寸 JPEG 再缩小，并在结果中写明。

> 制作或编辑文档（docx/pptx/xlsx/pdf）时，改用 document-author-* 技能。

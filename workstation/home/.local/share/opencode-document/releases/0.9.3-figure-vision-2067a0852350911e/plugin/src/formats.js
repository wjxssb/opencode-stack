// The one list of document formats. Detection (format.js), the host `read`/attachment routing (hostroute.js), conversion
// sources (convert-tool.js, convert.js), rendering (quality.js) and search (search.js) all derive from it, so a format is
// added, or refused, in one place.
//
// A format is identified by content. Its `as` is the canonical format the readers downstream take (`format.format` and
// `format.ext`, which names the staged copy MinerU parses): byte-compatible variants such as a Word 97 template or an ODF
// template are read as their canonical format directly. Templates and macro-enabled OOXML/ODF packages are not: MinerU's
// readers check the declared content type and refuse them ("is not a Word file, content type is …", measured 2026-11-07),
// so they are converted like the formats no reader takes; a macro-enabled file's macros do not survive that copy. A format no reader here takes is first converted to a canonical one
// (`normalize`), once per source hash, by LibreOffice or ImageMagick in the same sandbox as every other parse; the result
// says so. A format nothing here reads is refused with what it is and what to do (`unsupported`).
//
// `status` is what the audit corpus proved (2026-11-07): `tested` means real producer output passed the format matrix;
// `compatible` means only binary-compatible content was available (no genuine sample of that producer).

const word = { family: 'word' };
const sheet = { family: 'sheet' };
const slides = { family: 'slides' };

export const FORMATS = {
  // Word processing
  docx: { ...word, label: 'Word document', exts: ['docx'], as: 'docx', status: 'tested' },
  dotx: { ...word, label: 'Word template', exts: ['dotx'], as: 'docx', normalize: { engine: 'lo', to: 'docx' }, status: 'tested' },
  docm: { ...word, label: 'Word macro-enabled document', exts: ['docm'], as: 'docx', macros: true, normalize: { engine: 'lo', to: 'docx' }, status: 'tested' },
  dotm: { ...word, label: 'Word macro-enabled template', exts: ['dotm'], as: 'docx', macros: true, normalize: { engine: 'lo', to: 'docx' }, status: 'compatible' },
  doc: { ...word, label: 'Word 97-2003 document', exts: ['doc'], as: 'doc', status: 'tested' },
  dot: { ...word, label: 'Word 97-2003 template', exts: ['dot'], as: 'doc', status: 'tested' },
  wps: { ...word, label: 'WPS Writer document (Word-binary compatible)', exts: ['wps', 'wpt'], as: 'doc', status: 'compatible', note: 'read as Word 97 binary: Kingsoft-only features may be missing' },
  works: { ...word, label: 'Microsoft Works document', exts: ['wps'], as: 'docx', normalize: { engine: 'lo', to: 'docx' }, status: 'compatible' },
  rtf: { ...word, label: 'Rich Text', exts: ['rtf'], as: 'rtf', status: 'tested' },
  odt: { ...word, label: 'OpenDocument text', exts: ['odt'], as: 'odt', status: 'tested' },
  ott: { ...word, label: 'OpenDocument text template', exts: ['ott'], as: 'odt', normalize: { engine: 'lo', to: 'odt' }, status: 'tested' },
  odm: { ...word, label: 'OpenDocument master document', exts: ['odm'], as: 'odt', normalize: { engine: 'lo', to: 'odt' }, status: 'compatible' },
  fodt: { ...word, label: 'Flat OpenDocument text', exts: ['fodt'], as: 'odt', normalize: { engine: 'lo', to: 'odt' }, status: 'tested' },
  // Spreadsheets
  xlsx: { ...sheet, label: 'Excel workbook', exts: ['xlsx'], as: 'xlsx', status: 'tested' },
  xltx: { ...sheet, label: 'Excel template', exts: ['xltx'], as: 'xlsx', status: 'tested' },
  xlsm: { ...sheet, label: 'Excel macro-enabled workbook', exts: ['xlsm'], as: 'xlsx', macros: true, status: 'tested' },
  xltm: { ...sheet, label: 'Excel macro-enabled template', exts: ['xltm'], as: 'xlsx', macros: true, status: 'compatible' },
  xlsb: { ...sheet, label: 'Excel binary workbook', exts: ['xlsb'], as: 'xlsx', normalize: { engine: 'lo', to: 'xlsx' }, status: 'compatible' },
  xls: { ...sheet, label: 'Excel 97-2003 workbook', exts: ['xls'], as: 'xls', status: 'tested' },
  xlt: { ...sheet, label: 'Excel 97-2003 template', exts: ['xlt'], as: 'xls', status: 'tested' },
  et: { ...sheet, label: 'WPS Spreadsheets workbook (Excel-binary compatible)', exts: ['et', 'ett'], as: 'xls', status: 'compatible', note: 'read as Excel 97 binary: Kingsoft-only features may be missing' },
  ods: { ...sheet, label: 'OpenDocument spreadsheet', exts: ['ods'], as: 'ods', status: 'tested' },
  ots: { ...sheet, label: 'OpenDocument spreadsheet template', exts: ['ots'], as: 'ods', normalize: { engine: 'lo', to: 'ods' }, status: 'tested' },
  fods: { ...sheet, label: 'Flat OpenDocument spreadsheet', exts: ['fods'], as: 'ods', normalize: { engine: 'lo', to: 'ods' }, status: 'tested' },
  csv: { ...sheet, label: 'Comma-separated values', exts: ['csv'], as: 'csv', text: true, status: 'tested' },
  tsv: { ...sheet, label: 'Tab-separated values', exts: ['tsv'], as: 'tsv', text: true, status: 'compatible' },
  // Presentations
  pptx: { ...slides, label: 'PowerPoint presentation', exts: ['pptx'], as: 'pptx', status: 'tested' },
  ppsx: { ...slides, label: 'PowerPoint show', exts: ['ppsx'], as: 'pptx', normalize: { engine: 'lo', to: 'pptx' }, status: 'tested' },
  potx: { ...slides, label: 'PowerPoint template', exts: ['potx'], as: 'pptx', normalize: { engine: 'lo', to: 'pptx' }, status: 'tested' },
  pptm: { ...slides, label: 'PowerPoint macro-enabled presentation', exts: ['pptm'], as: 'pptx', macros: true, status: 'tested' },
  ppsm: { ...slides, label: 'PowerPoint macro-enabled show', exts: ['ppsm'], as: 'pptx', macros: true, normalize: { engine: 'lo', to: 'pptx' }, status: 'compatible' },
  potm: { ...slides, label: 'PowerPoint macro-enabled template', exts: ['potm'], as: 'pptx', macros: true, normalize: { engine: 'lo', to: 'pptx' }, status: 'compatible' },
  ppt: { ...slides, label: 'PowerPoint 97-2003 presentation', exts: ['ppt'], as: 'ppt', status: 'tested' },
  pot: { ...slides, label: 'PowerPoint 97-2003 template', exts: ['pot'], as: 'ppt', status: 'tested' },
  pps: { ...slides, label: 'PowerPoint 97-2003 show', exts: ['pps'], as: 'ppt', status: 'tested' },
  dps: { ...slides, label: 'WPS Presentation (PowerPoint-binary compatible)', exts: ['dps', 'dpt'], as: 'ppt', status: 'compatible', note: 'read as PowerPoint 97 binary: Kingsoft-only features may be missing' },
  odp: { ...slides, label: 'OpenDocument presentation', exts: ['odp'], as: 'odp', status: 'tested' },
  otp: { ...slides, label: 'OpenDocument presentation template', exts: ['otp'], as: 'odp', normalize: { engine: 'lo', to: 'odp' }, status: 'tested' },
  fodp: { ...slides, label: 'Flat OpenDocument presentation', exts: ['fodp'], as: 'odp', normalize: { engine: 'lo', to: 'odp' }, status: 'tested' },
  // Fixed layout and books
  pdf: { family: 'pdf', label: 'PDF', exts: ['pdf'], as: 'pdf', status: 'tested' },
  epub: { family: 'book', label: 'EPUB', exts: ['epub'], as: 'epub', status: 'tested' },
  ofd: { family: 'pdf', label: 'OFD', exts: ['ofd'], as: 'ofd', status: 'compatible' },
  // Drawings, read through a PDF LibreOffice renders (vector text stays text)
  odg: { family: 'drawing', label: 'OpenDocument drawing', exts: ['odg', 'otg'], as: 'pdf', normalize: { engine: 'lo', to: 'pdf' }, status: 'compatible' },
  fodg: { family: 'drawing', label: 'Flat OpenDocument drawing', exts: ['fodg'], as: 'pdf', normalize: { engine: 'lo', to: 'pdf' }, status: 'compatible' },
  vsdx: { family: 'drawing', label: 'Visio drawing', exts: ['vsdx', 'vsdm', 'vstx'], as: 'pdf', normalize: { engine: 'lo', to: 'pdf' }, status: 'compatible' },
  vsd: { family: 'drawing', label: 'Visio 2003-2010 drawing', exts: ['vsd', 'vst'], as: 'pdf', normalize: { engine: 'lo', to: 'pdf' }, status: 'compatible' },
  svg: { family: 'drawing', label: 'SVG', exts: ['svg'], as: 'pdf', normalize: { engine: 'lo', to: 'pdf' }, text: true, status: 'tested' },
  // Images
  png: { family: 'image', label: 'PNG', exts: ['png'], as: 'image', ext: 'png', status: 'tested' },
  jpg: { family: 'image', label: 'JPEG', exts: ['jpg', 'jpeg', 'jpe'], as: 'image', ext: 'jpg', status: 'tested' },
  gif: { family: 'image', label: 'GIF', exts: ['gif'], as: 'image', ext: 'gif', status: 'tested' },
  tiff: { family: 'image', label: 'TIFF', exts: ['tif', 'tiff'], as: 'image', ext: 'tiff', status: 'tested' },
  // a TIFF of several images (a scan, a fax) is a paged document: read as a PDF of one page per image, OCR'd like any scan
  tiff_pages: { family: 'image', label: 'Multi-page TIFF', exts: [], internal: true, as: 'pdf', normalize: { engine: 'image', to: 'pdf' }, status: 'tested' },
  webp: { family: 'image', label: 'WebP', exts: ['webp'], as: 'image', ext: 'webp', status: 'tested' },
  bmp: { family: 'image', label: 'BMP', exts: ['bmp'], as: 'image', ext: 'bmp', status: 'tested' },
  jp2: { family: 'image', label: 'JPEG 2000', exts: ['jp2', 'jpx'], as: 'image', ext: 'png', normalize: { engine: 'image', to: 'png' }, status: 'tested' },
  j2k: { family: 'image', label: 'JPEG 2000 codestream', exts: ['j2k', 'j2c', 'jpc'], as: 'image', ext: 'png', normalize: { engine: 'image', to: 'png' }, status: 'tested' },
  avif: { family: 'image', label: 'AVIF', exts: ['avif'], as: 'image', ext: 'png', normalize: { engine: 'image', to: 'png' }, status: 'tested' },
  heic: { family: 'image', label: 'HEIF/HEIC', exts: ['heic', 'heif'], as: 'image', ext: 'png', normalize: { engine: 'image', to: 'png' }, status: 'compatible' },
  // Text-like documents
  html: { family: 'web', label: 'HTML', exts: ['html', 'htm', 'shtml', 'xhtml'], as: 'html', text: true, status: 'compatible' },
  mhtml: { family: 'web', label: 'MHTML web archive', exts: ['mhtml', 'mht'], as: 'mhtml', text: true, status: 'compatible' },
  eml: { family: 'mail', label: 'E-mail message (RFC 5322)', exts: ['eml'], as: 'html', normalize: { engine: 'mail', to: 'html' }, text: true, status: 'tested' },
  notebook: { family: 'notebook', label: 'Jupyter notebook', exts: ['ipynb'], as: 'notebook', native: true, text: true, status: 'tested' },
};

/** Formats recognized by content that nothing here can read: what each is and what to do instead. */
export const UNSUPPORTED = {
  xps: { label: 'XPS / OpenXPS', exts: ['xps', 'oxps'], reason: 'no XPS renderer is installed (LibreOffice does not import XPS)', instead: 'print it to PDF from the XPS Viewer, or install ghostxps' },
  djvu: { label: 'DjVu', exts: ['djvu', 'djv'], reason: 'no DjVu decoder is installed (djvulibre)', instead: 'convert it with ddjvu -format=pdf, or install djvulibre-bin' },
  mobi: { label: 'Kindle MOBI/AZW', exts: ['mobi', 'azw', 'azw3', 'prc'], reason: 'no MOBI reader is installed (Calibre)', instead: 'convert it to EPUB with Calibre ebook-convert' },
  chm: { label: 'Compiled HTML Help', exts: ['chm'], reason: 'no CHM decoder is installed (chmlib)', instead: 'extract it with 7z or archmage and read the HTML' },
  iwork: { label: 'Apple Pages/Numbers/Keynote', exts: ['pages', 'numbers', 'key'], reason: 'iWork packages store content in Apple IWA archives, which nothing here decodes', instead: 'export it to PDF, Word, Excel or PowerPoint from the Apple app' },
  caj: { label: 'CNKI CAJ', exts: ['caj', 'kdh', 'nh'], reason: 'CAJ is a proprietary CNKI format with no open decoder here', instead: 'download the PDF version from CNKI, or print to PDF from CAJViewer' },
  msg: { label: 'Outlook message', exts: ['msg'], reason: 'Outlook .msg is a compound file no reader here decodes', instead: 'save it as .eml from Outlook' },
  odf_formula: { label: 'OpenDocument formula', exts: ['odf'], reason: 'formula documents have no text to read', instead: 'embed it in a text document and export to PDF' },
};

export const formatOf = (id) => FORMATS[id];

/** Every extension a format can carry, read or refused. */
export const DOCUMENT_EXTS = new Set([...Object.values(FORMATS), ...Object.values(UNSUPPORTED)].flatMap((f) => f.exts));
/** Extensions of formats read by the page pipeline (not images, not plain text, not notebooks). */
export const PIPELINE_EXTS = new Set(Object.values(FORMATS).filter((f) => f.family !== 'image').flatMap((f) => f.exts));
export const IMAGE_EXTS = new Set(Object.values(FORMATS).filter((f) => f.family === 'image').flatMap((f) => f.exts));
/** Canonical formats LibreOffice renders and converts from (convert.js, quality.js, convert-tool.js). */
export const OFFICE_CANONICAL = new Set(['docx', 'doc', 'rtf', 'odt', 'xlsx', 'xls', 'ods', 'pptx', 'ppt', 'odp']);
/** Extensions whose content LibreOffice opens directly, by the formats whose canonical form it renders, plus those it normalizes. */
export const LO_SOURCE_EXTS = new Set(Object.values(FORMATS).filter((f) => OFFICE_CANONICAL.has(f.as) || f.normalize?.engine === 'lo').flatMap((f) => f.exts));

export const ODF_MIMETYPES = {
  'application/vnd.oasis.opendocument.text': 'odt',
  'application/vnd.oasis.opendocument.text-template': 'ott',
  'application/vnd.oasis.opendocument.text-master': 'odm',
  'application/vnd.oasis.opendocument.spreadsheet': 'ods',
  'application/vnd.oasis.opendocument.spreadsheet-template': 'ots',
  'application/vnd.oasis.opendocument.presentation': 'odp',
  'application/vnd.oasis.opendocument.presentation-template': 'otp',
  'application/vnd.oasis.opendocument.graphics': 'odg',
  'application/vnd.oasis.opendocument.graphics-template': 'odg',
  'application/vnd.oasis.opendocument.formula': 'odf_formula',
  'application/epub+zip': 'epub',
};
export const FLAT_ODF = { 'application/vnd.oasis.opendocument.text': 'fodt', 'application/vnd.oasis.opendocument.spreadsheet': 'fods', 'application/vnd.oasis.opendocument.presentation': 'fodp', 'application/vnd.oasis.opendocument.graphics': 'fodg' };

/** The OOXML main part's content type, by what it says the package is. */
export const OOXML_MAIN = {
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml': 'docx',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml': 'dotx',
  'application/vnd.ms-word.document.macroEnabled.main+xml': 'docm',
  'application/vnd.ms-word.template.macroEnabledTemplate.main+xml': 'dotm',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml': 'xlsx',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml': 'xltx',
  'application/vnd.ms-excel.sheet.macroEnabled.main+xml': 'xlsm',
  'application/vnd.ms-excel.template.macroEnabled.main+xml': 'xltm',
  'application/vnd.ms-excel.sheet.binary.macroEnabled.main': 'xlsb',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml': 'pptx',
  'application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml': 'ppsx',
  'application/vnd.openxmlformats-officedocument.presentationml.template.main+xml': 'potx',
  'application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml': 'pptm',
  'application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml': 'ppsm',
  'application/vnd.ms-powerpoint.template.macroEnabled.main+xml': 'potm',
  'application/vnd.ms-visio.drawing.main+xml': 'vsdx',
  'application/vnd.ms-visio.drawing.macroEnabled.main+xml': 'vsdx',
  'application/vnd.ms-visio.template.main+xml': 'vsdx',
  'application/vnd.ms-package.xps-fixeddocumentsequence+xml': 'xps',
  'application/vnd.ms-package.xps-fixeddocument+xml': 'xps',
  'application/oxps': 'xps',
};

/** MIME types a download or an attachment may carry, by format. */
export const MIME_FORMAT = {
  'application/pdf': 'pdf',
  'application/msword': 'doc',
  'application/vnd.ms-excel': 'xls',
  'application/vnd.ms-powerpoint': 'ppt',
  'application/rtf': 'rtf', 'text/rtf': 'rtf',
  'application/epub+zip': 'epub',
  'application/x-ipynb+json': 'notebook',
  'message/rfc822': 'eml',
  'image/svg+xml': 'svg',
  'image/avif': 'avif', 'image/jp2': 'jp2', 'image/heic': 'heic', 'image/heif': 'heic',
  'application/vnd.ms-xpsdocument': 'xps', 'application/oxps': 'xps',
  'image/vnd.djvu': 'djvu', 'application/x-mobipocket-ebook': 'mobi', 'application/vnd.ms-htmlhelp': 'chm',
  'application/vnd.ms-outlook': 'msg', 'application/vnd.visio': 'vsd',
  'application/wps-office.wps': 'wps', 'application/wps-office.et': 'et', 'application/wps-office.dps': 'dps',
  ...Object.fromEntries(Object.entries(OOXML_MAIN).filter(([, id]) => FORMATS[id]).map(([ct, id]) => [ct.replace(/\.main(\+xml)?$/, ''), id])),
  ...Object.fromEntries(Object.entries(ODF_MIMETYPES).filter(([, id]) => FORMATS[id])),
};

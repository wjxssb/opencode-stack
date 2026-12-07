"""Pictures on a web page: which of a page's pictures could illustrate an answer, best first.

A page is read once, as a browser with scripts off gets it: its <img>, <picture> and og:image pictures with the words
around them (alt text, the figure's caption, the link a picture sits in). Decoration is left out (logos, icons,
avatars, tracking pixels, navigation, sidebars); what remains is ranked by where it sits (a captioned figure in the
article first) and by how well its words match what the answer needs.
"""
from __future__ import annotations

import re, urllib.parse
from html.parser import HTMLParser

# A picture whose address or class says it is decoration. Words, not substrings: "silicon" is not an icon.
JUNK = re.compile(r'(?<![a-z])(logo|logos|icon|icons|favicon|sprite|avatar|badge|emoji|gravatar|pixel|spacer|blank|placeholder|loader|'
                  r'loading|spinner|advert|ads|adserver|banner|button|btn|share|sharing|social|tracking|beacon|rating|subscribe|'
                  r'newsletter|cookie|captcha|qrcode|qr-code|wechat|weixin)(?![a-z])', re.I)
JUNK_HOSTS = ('doubleclick.net', 'google-analytics.com', 'googletagmanager.com', 'googlesyndication.com', 'facebook.com',
              'facebook.net', 'scorecardresearch.com', 'quantserve.com', 'gravatar.com', 'stats.wp.com', 'pixel.wp.com',
              'feedburner.com', 'adsrvr.org', 'amazon-adsystem.com', 'criteo.com', 'outbrain.com', 'taboola.com')
# Where a picture sits: decoration around the article, or the article itself.
DECOR = re.compile(r'(?<![a-z])(nav|navbar|menu|footer|header|masthead|sidebar|side-bar|comment|comments|related|share|sharing|social|'
                   r'advert|ads|promo|breadcrumb|breadcrumbs|author|byline|avatar|widget|cookie|newsletter|subscribe|toolbar|'
                   r'banner|popup|modal|login|signup)(?![a-z])', re.I)
CONTENT = re.compile(r'(?<![a-z])(content|article|post|entry|markdown|story|document|main|body|prose|figure|chapter|section|'
                     r'mw-parser-output|ltx_page_main|bd-article|rst-content|page-content|post-content|entry-content)(?![a-z])', re.I)
DECOR_TAGS = {'nav', 'header', 'footer', 'aside', 'form', 'menu', 'button'}
CONTENT_TAGS = {'article', 'main', 'figure'}
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
QUIET = {'script', 'style', 'template', 'svg', 'math', 'noembed', 'iframe'}
PICTURE_EXT = re.compile(r'\.(png|jpe?g|gif|webp|svg)$', re.I)
# A link to a wiki's file page ends in .png too, but it is a page about the picture, not the picture.
FILE_PAGE = re.compile(r'/wiki/(File|Image|Datei|Fichier|Archivo|文件|ファイル):|[?&]title=(File|Image):', re.I)
LAZY_SOURCES = ('data-src', 'data-original', 'data-lazy-src', 'data-lazy', 'data-url', 'data-hi-res-src', 'data-full-src',
                'data-large-file', 'data-orig-file', 'data-medium-file')
SRCSETS = ('srcset', 'data-srcset', 'data-lazy-srcset')
HIRES_SOURCES = ('data-orig-file', 'data-large-file', 'data-full-src', 'data-hi-res-src', 'data-zoom-src', 'data-zoom-image',
                 'data-full', 'data-large', 'data-original-src')
RESIZED = re.compile(r'-\d{2,4}x\d{2,4}(\.(?:png|jpe?g|gif|webp))$', re.I)
# A placeholder by its whole file name ("blank.gif", "1x1.png", "lazyload.svg"): not "1x1-convolution.png" or
# "semi-transparent.png", which are pictures of something.
PLACEHOLDER = re.compile(r'^data:|(?:^|/)(?:blank|spacer|transparent|pixel|1x1|grey|gray|empty)\.(?:gif|png|svg|jpe?g|webp)(?:[?#]|$)'
                         r'|(?:^|/)(?:placeholder|loading|loader|lazy[-_]?load(?:er)?)(?:[-_.][a-z0-9]{1,12})?\.(?:gif|png|svg|jpe?g|webp)(?:[?#]|$)'
                         r'|[?&]placeholder', re.I)
# Words that mark a picture as the site's furniture even in its alt text ("arXiv logo"); the other JUNK words in alt
# text name real subjects too ("Multi-object tracking pipeline", "HTTP cookie flow", "Pixel shuffle layer").
STRONG_JUNK = re.compile(r'(?<![a-z])(logo|logos|icon|icons|favicon|avatar|badge|emoji|gravatar|sprite|spinner|loader)(?![a-z])', re.I)
MAX_PER_PAGE = 40


def _number(value) -> int | None:
    match = re.match(r'\s*(\d{1,5})(\.\d+)?\s*(px)?\s*$', str(value or ''))
    return int(match.group(1)) if match else None


def _srcset(value: str) -> list[tuple[str, float]]:
    """Each picture a srcset offers with its width (or density times 1000), as the HTML standard reads it: an address
    is a run of non-space characters (it may hold commas), its descriptors run to the next comma. Read by splitting
    at ", ", "a.jpg 400w,b.jpg 800w" gave the first address labelled with the last width."""
    found, text, at = [], value or '', 0
    while at < len(text):
        while at < len(text) and (text[at].isspace() or text[at] == ','):
            at += 1
        start = at
        while at < len(text) and not text[at].isspace():
            at += 1
        url, descriptor = text[start:at], ''
        if url.endswith(','):
            url = url.rstrip(',')
        else:
            comma = text.find(',', at)
            comma = len(text) if comma < 0 else comma
            descriptor, at = text[at:comma].strip().lower(), comma + 1
        if not url:
            continue
        size = 0.0
        if descriptor:
            last = descriptor.split()[-1]
            try:
                size = float(last[:-1]) * (1 if last.endswith('w') else 1000 if last.endswith('x') else 0)
            except ValueError:
                size = 0.0
        found.append((url, size))
    return found


def _largest(entries: list[tuple[str, float]], cap: float = 2000) -> str | None:
    """The largest offered picture no wider than `cap` (a 4000-pixel original is not needed for an answer)."""
    fitting = [entry for entry in entries if entry[1] <= cap] or entries
    return max(fitting, key=lambda entry: entry[1])[0] if fitting else None


def _words(text: str) -> set[str]:
    """Words to compare a query with: Latin words of three letters or more (a plural counts as its singular), and
    pairs of CJK characters."""
    text = (text or '').lower()
    words = {word[:-1] if len(word) > 4 and word.endswith('s') and not word.endswith('ss') else word for word in re.findall(r'[a-z0-9]{3,}', text)}
    for run in re.findall(r'[㐀-鿿]+', text):
        words.update(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return words - {'the', 'and', 'for', 'with', 'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'image', 'images', 'img', 'figure', 'fig',
                    'diagram', 'picture', 'photo', 'http', 'https', 'www', 'com', 'org', 'html', 'thumb', 'upload', 'wikipedia', 'commons'}


class _Page(HTMLParser):
    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.stack: list[tuple[str, str | None]] = []  # open elements and what kind of place each is
        self.quiet = 0
        self.title, self._in_title = '', False
        self.meta: dict[str, str] = {}
        self.pictures: list[dict] = []
        self.figures: list[dict] = []  # open <figure>s: the pictures in each and its caption
        self.caption_depth = 0
        self.links: list[str | None] = []
        self.sources: list[list[tuple[str, float]]] = []  # srcsets of an open <picture>'s <source>s

    # --- the place a picture sits in
    def _place(self) -> str | None:
        kinds = {kind for _, kind in self.stack}
        return 'decor' if 'decor' in kinds else 'content' if 'content' in kinds else None

    @staticmethod
    def _kind(tag: str, attrs: dict) -> str | None:
        if tag in ('html', 'body'):
            return None  # a body's classes describe the whole page ("has-sidebar"), not a place on it
        words =' '.join(filter(None, (attrs.get('class'), attrs.get('id'), attrs.get('role')))).replace('_', '-')
        if tag in DECOR_TAGS or attrs.get('role') in ('navigation', 'banner', 'contentinfo', 'complementary') or DECOR.search(words):
            return 'decor'
        if tag in CONTENT_TAGS or attrs.get('role') == 'main' or CONTENT.search(words):
            return 'content'
        return None

    def _url(self, value: str | None) -> str | None:
        value = (value or '').strip()
        if not value or value.startswith(('data:', 'blob:', 'javascript:', '#')):
            return None
        url = urllib.parse.urljoin(self.base, value)
        return url if url.startswith(('http://', 'https://')) else None

    # --- parsing
    def handle_starttag(self, tag, attrs):
        attrs = {name: value or '' for name, value in attrs}
        if tag in QUIET:
            self.quiet += 1
            self.stack.append((tag, None))
            return
        if tag == 'base' and attrs.get('href'):
            self.base = urllib.parse.urljoin(self.base, attrs['href'])
        if tag == 'title':
            self._in_title = True
        if tag == 'meta':
            key = (attrs.get('property') or attrs.get('name') or attrs.get('itemprop') or '').lower()
            if key and attrs.get('content') and key not in self.meta:
                self.meta[key] = attrs['content']
        if tag == 'link' and 'image_src' in (attrs.get('rel') or '').lower() and attrs.get('href'):
            self.meta.setdefault('image_src', attrs['href'])
        if tag == 'picture':
            self.sources.append([])
        if tag == 'source' and self.sources and (attrs.get('srcset') or attrs.get('data-srcset')):
            kind = (attrs.get('type') or '').lower()
            if not kind or kind in ('image/webp', 'image/png', 'image/jpeg', 'image/gif'):
                self.sources[-1].extend(_srcset(attrs.get('srcset') or attrs.get('data-srcset')))
        if tag == 'img':
            self._picture(attrs)
        if tag == 'figcaption':
            self.caption_depth += 1
        if tag in VOID:
            return
        if tag == 'figure':
            self.figures.append({'pictures': [], 'caption': ''})
        if tag == 'a':
            href = attrs.get('href') or ''
            self.links.append(href if PICTURE_EXT.search(href.split('?')[0].split('#')[0]) and not FILE_PAGE.search(href) else None)
        self.stack.append((tag, self._kind(tag, attrs)))

    def handle_endtag(self, tag):
        if not any(open_tag == tag for open_tag, _ in self.stack):
            return
        while self.stack:
            open_tag, _ = self.stack.pop()
            if open_tag in QUIET:
                self.quiet = max(0, self.quiet - 1)
            elif open_tag == 'a' and self.links:
                self.links.pop()
            elif open_tag == 'figure' and self.figures:
                figure = self.figures.pop()
                caption = re.sub(r'\s+', ' ', figure['caption']).strip()
                for index in figure['pictures']:
                    self.pictures[index]['figure'] = True
                    if caption:
                        self.pictures[index]['caption'] = caption[:300]
            elif open_tag == 'picture' and self.sources:
                self.sources.pop()
            if open_tag == tag:
                break
        if tag == 'figcaption':
            self.caption_depth = max(0, self.caption_depth - 1)
        if tag == 'title':
            self._in_title = False

    def handle_data(self, data):
        if self.quiet:
            return
        if self._in_title:
            self.title += data
        if self.caption_depth and self.figures:
            self.figures[-1]['caption'] += data

    def _picture(self, attrs: dict) -> None:
        if len(self.pictures) >= MAX_PER_PAGE * 3 or self.quiet:
            return
        offered = []
        for name in SRCSETS:
            if attrs.get(name):
                offered += _srcset(attrs[name])
        if self.sources:
            offered += self.sources[-1]
        src = attrs.get('src') or ''
        lazy = next((attrs[name] for name in LAZY_SOURCES if attrs.get(name) and not PLACEHOLDER.search(attrs[name])), None)
        chosen = _largest(offered) if offered else None
        # The full picture where the page names it: a gallery's or a zoom viewer's original, WordPress's original of
        # a resized copy ("diagram-1024x576.png" is "diagram.png" made smaller).
        full = [attrs[name] for name in HIRES_SOURCES if attrs.get(name) and not PLACEHOLDER.search(attrs[name])]
        shown = chosen or lazy or src
        resized = RESIZED.search((shown or '').split('?')[0])
        if resized:
            full.append(RESIZED.sub(r'\1', shown.split('?')[0]))
        urls = []
        link = next((href for href in reversed(self.links) if href), None) if self.links else None
        for candidate in (link, *full, chosen, lazy, None if PLACEHOLDER.search(src) else src):
            url = self._url(candidate)
            if url and url not in urls:
                urls.append(url)
        if not urls:
            return
        width, height = _number(attrs.get('width')), _number(attrs.get('height'))
        style = attrs.get('style') or ''
        width = width or _number((re.search(r'(?<![-a-z])width:\s*([\d.]+px)', style) or [None, None])[1])
        words = ' '.join(filter(None, (attrs.get('alt'), attrs.get('title'), attrs.get('aria-label'))))
        decoration = ' '.join(filter(None, (attrs.get('class'), attrs.get('id'), urls[0].split('?')[0]))).replace('_', '-')
        # Judged against the query later (a page about pixel shuffling shows "pixel-shuffle.png"): the words that mark
        # furniture in the class, id or address, and the few that do so in alt text too (a site's mark is often named
        # only there: "arXiv logo").
        junk = {word.lower() for word in JUNK.findall(decoration)} | {word.lower() for word in STRONG_JUNK.findall(words)}
        self.pictures.append({'urls': urls, 'alt': re.sub(r'\s+', ' ', words).strip()[:300], 'width': width, 'height': height,
                              'place': self._place(), 'figure': bool(self.figures), 'junk': sorted(junk),
                              'linked': bool(link), 'order': len(self.pictures),
                              # Wikipedia says how wide the file itself is: its sharpest standard rendering can be asked for.
                              'file_width': _number(attrs.get('data-file-width'))})
        if self.figures:
            self.figures[-1]['pictures'].append(len(self.pictures) - 1)


#  A preview picture named like the site's card for every page (og.png, og-default.svg, share-card.jpg), not this page's.
GENERIC_CARD = re.compile(r'(^|[-_./])(og|ogimage|og-image|default|social|share|sharing|card|twitter-card|cover|banner|logo|site-image|placeholder)([-_.]|$)', re.I)


def _social(page: _Page) -> list[dict]:
    """The page's own preview picture (og:image and the like): often its lead figure, sometimes a title card."""
    found = []
    for key in ('og:image', 'og:image:url', 'og:image:secure_url', 'twitter:image', 'twitter:image:src', 'image', 'image_src'):
        url = page._url(page.meta.get(key))
        if url and GENERIC_CARD.search(urllib.parse.unquote(url.split('?')[0].rsplit('/', 1)[-1])):
            continue
        if url and all(url not in item['urls'] for item in found):
            found.append({'urls': [url], 'alt': page.meta.get('og:image:alt') or page.meta.get('twitter:image:alt') or '', 'width': None,
                          'height': None, 'place': None, 'figure': False, 'junk': [], 'linked': False, 'order': 10_000, 'social': True})
    return found[:1]


def pictures(document: str, base: str, query: str = '') -> dict:
    """The page's title and its pictures worth considering, best first: each with the addresses to try (the full
    picture first), the words that describe it, and its score."""
    page = _Page(base)
    try:
        page.feed(document)
        page.close()
    except Exception:  # a page so broken the parser gives up keeps what was read before
        pass
    wanted = _words(query)
    title = re.sub(r'\s+', ' ', page.meta.get('og:title') or page.title or '').strip()
    seen, kept = set(), []
    for item in page.pictures + _social(page):
        url = item['urls'][0]
        host = urllib.parse.urlsplit(url).hostname or ''
        if (item['junk'] and _words(' '.join(item['junk'])) - wanted) or any(host == bad or host.endswith('.' + bad) for bad in JUNK_HOSTS) \
                or re.search(r'\.(ico|cur)(\?|$)', url, re.I):
            continue
        if (item['width'] and item['width'] < 80) or (item['height'] and item['height'] < 80):
            continue
        key = url.split('#')[0]  # the full address: /_next/image?url=a and ?url=b are two pictures
        if key in seen:
            # The same picture again (a lazy copy in <noscript>, the og:image of a figure): the figure's context wins.
            for other in kept:
                if other['urls'][0].split('#')[0] == key:
                    other['figure'] = other['figure'] or item['figure']
                    other['caption'] = other.get('caption') or item.get('caption')
            continue
        seen.add(key)
        kept.append(item)
    for item in kept:
        text = ' '.join(filter(None, (item.get('caption'), item['alt'], urllib.parse.unquote(item['urls'][0].split('?')[0].rsplit('/', 1)[-1]))))
        score = 0.0
        item['overlap'] = len(wanted & _words(text))
        score += 3 if item['figure'] else 0
        score += 1 if item.get('caption') else 0
        score += {'content': 2, 'decor': -4}.get(item['place'] or '', 0)
        score += min(3, item['overlap'])
        if (item['width'] or 0) >= 400 or (item['height'] or 0) >= 300:
            score += 1
        if item.get('social'):
            score -= 0.5
        item['score'] = score
        item['text'] = (item.get('caption') or item['alt'] or '').strip()
    kept.sort(key=lambda item: (-item['score'], item['order']))
    # A paper's landing page names its PDF for scholarly search engines; the paper's figures are in it, sharper than
    # any picture of them on the page.
    pdf = page._url(page.meta.get('citation_pdf_url'))
    return {'title': title[:160], 'site_name': (page.meta.get('og:site_name') or '').strip()[:80], 'pictures': kept[:MAX_PER_PAGE],
            'pdf': pdf if pdf and re.match(r'^https?://', pdf, re.I) else None}

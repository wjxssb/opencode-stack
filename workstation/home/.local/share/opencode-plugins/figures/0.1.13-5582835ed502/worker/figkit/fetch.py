"""Pictures from elsewhere: the pictures on web pages (the pages a web search finds for the answer, or pages named),
freely licensed ones on Wikimedia Commons, or one picture brought in by its address or path.

Nothing here follows a link into the local network, sends a cookie or a credential, or keeps a file that is not a
picture the terminal can draw. Only Wikimedia's hosts hear who runs this (the plugin's `contact` option), as their
policy asks of programs; no other site does.
"""
from __future__ import annotations

import contextlib, hashlib, html, http.client, io, ipaddress, json, os, re, socket, ssl, sys, time, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageStat

# Pillow refuses a picture over twice this many pixels outright (DecompressionBombError): a small PNG can unpack to
# gigabytes. Larger pictures than any screen shows are not needed here.
Image.MAX_IMAGE_PIXELS = 50_000_000

from . import docs
from . import pages as page_reader
from . import store, svg
from .store import FigureError

VERSION = '0.1.6'
AGENT = f'opencode-figures/{VERSION} (local assistant; pictures for explanations)'
MAX_BYTES = 25 * 1024 * 1024
MAX_LOCAL = 40 * 1024 * 1024
PAGE_BYTES = 6 * 1024 * 1024
DOC_BYTES = 40 * 1024 * 1024  # a PDF, an office file or an e-book read for its pictures
DOC_TYPES = re.compile(r'application/(?:x-)?pdf|application/epub\+zip|officedocument|opendocument', re.I)
DOC_FILES = re.compile(r'\.(pdf|docx|pptx|xlsx|odt|odp|ods|odg|epub)([?#]|$)', re.I)
FOUND_BYTES = 12 * 1024 * 1024
SVG_BYTES = 4 * 1024 * 1024
TIMEOUT_S = 20
COMMONS = 'https://commons.wikimedia.org/w/api.php'
FONT = '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'
PAGE_ACCEPT = 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.5'
PICTURE_ACCEPT = 'image/avif;q=0,image/webp,image/png,image/jpeg,image/gif,image/svg+xml;q=0.8,*/*;q=0.1'
WIKIMEDIA = ('wikimedia.org', 'wikipedia.org', 'wikidata.org', 'mediawiki.org', 'wiktionary.org', 'wikibooks.org',
             'wikiversity.org', 'wikisource.org', 'wikiquote.org', 'wikinews.org', 'wikivoyage.org')


def _wikimedia(host: str) -> bool:
    host = (host or '').lower().rstrip('.')
    return any(host == name or host.endswith('.' + name) for name in WIKIMEDIA)


def contact() -> str | None:
    """Who runs this, for Wikimedia (the plugin's `contact` option): an email address, a web page or a wiki user."""
    value = re.sub(r'[\x00-\x1f\x7f()]', ' ', os.environ.get('OPENCODE_FIGURES_CONTACT') or '')
    value = re.sub(r'\s+', ' ', value).strip()[:200]
    return value or None


def agent(host: str) -> str:
    """The User-Agent sent to `host`. Wikimedia asks programs for "<client>/<version> (<contact>) <library>/<version>"
    and may block one that gives no way to reach whoever runs it; the contact goes to Wikimedia's hosts only."""
    who = contact()
    if who and _wikimedia(host):
        return (f'opencode-figures/{VERSION} ({who}; pictures for explanations in a local assistant) '
                f'Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}')
    return AGENT


# Core's list (net/public-destination.ts): this machine, its networks (the tailnet's 100.64/10 among them), cloud
# metadata, documentation and reserved ranges. Python's own flags are checked as well.
BLOCKED = [ipaddress.ip_network(network) for network in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16', '172.16.0.0/12', '192.0.0.0/24',
    '192.0.2.0/24', '192.168.0.0/16', '198.18.0.0/15', '198.51.100.0/24', '203.0.113.0/24', '224.0.0.0/4', '240.0.0.0/4',
    '::/128', '::1/128', '100::/64', '2001:db8::/32', 'fc00::/7', 'fe80::/10', 'fec0::/10', 'ff00::/8')]
NAT64 = bytes.fromhex('0064ff9b0000000000000000')


def _blocked(address: str) -> bool:
    ip = ipaddress.ip_address(address.split('%')[0])
    inner = None
    if ip.version == 6:
        # IPv4 carried inside an IPv6 address (mapped, compatible, NAT64, 6to4) reaches the IPv4 host.
        packed = ip.packed
        inner = ip.ipv4_mapped or (ipaddress.IPv4Address(packed[12:]) if packed[:12] in (bytes(12), NAT64) else None) \
            or (ipaddress.IPv4Address(packed[2:6]) if packed[:2] == b'\x20\x02' else None)
    if inner is not None and _blocked(str(inner)):
        return True
    return any(ip in network for network in BLOCKED if network.version == ip.version) or ip.is_private or ip.is_loopback \
        or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def _public(host: str) -> list[str]:
    """The addresses to connect to for a host that is, and resolves only to, public addresses (IPv4 first). The request
    then goes to those very addresses: a name that resolved to a public address here cannot answer with a private one
    when the connection is made (DNS rebinding)."""
    try:
        addresses = [info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
    except (socket.gaierror, UnicodeError, OSError):
        raise FigureError(f'The host {host} could not be found.', 'external')
    if not addresses:
        raise FigureError(f'The host {host} could not be found.', 'external')
    for address in addresses:
        if _blocked(address):
            raise FigureError(f'{host} is not a public web address; pictures and pages are only fetched from the public web.')
    return sorted(dict.fromkeys(addresses), key=lambda address: ':' in address)


def _connected(addresses: list[str], port: int, timeout: float) -> socket.socket:
    """A connection to the first of the checked addresses that answers (a host may list an IPv6 address this network
    cannot reach)."""
    last = None
    for address in addresses:
        try:
            return socket.create_connection((address, port), timeout)
        except OSError as error:
            last = error
    raise last or OSError('no address to connect to')


_TLS = ssl.create_default_context()


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, addresses: list[str], timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._addresses = addresses

    def connect(self):
        self.sock = _connected(self._addresses, self.port, self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, addresses: list[str], timeout: float):
        super().__init__(host, port, timeout=timeout, context=_TLS)
        self._addresses = addresses

    def connect(self):
        # Connected to a checked address; the certificate is still checked against the host's name.
        self.sock = self._context.wrap_socket(_connected(self._addresses, self.port, self.timeout), server_hostname=self.host)


def _uri(url: str) -> str:
    """An address as HTTP sends it: a non-ASCII host in IDNA, spaces and other characters in the path and query
    percent-encoded (pages write "/img/my diagram.png" or "图1.png"; a model writes "https://zh.wikipedia.org/wiki/心脏"),
    no fragment."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.username or parts.password or not parts.hostname:
        return url.strip()  # refused by the caller, with its reason
    host = parts.hostname
    if not host.isascii():
        try:
            host = host.encode('idna').decode('ascii')
        except UnicodeError:
            raise FigureError(f'{parts.hostname} is not a valid host name.')
    try:
        port = parts.port
    except ValueError:
        raise FigureError(f'{url} has an invalid port.')
    netloc = (f'[{host}]' if ':' in host else host) + (f':{port}' if port else '')
    path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=~-._")
    query = urllib.parse.quote(parts.query, safe="=&%:@!$'()*+,;/?~-._")
    return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, path, query, ''))


def _read(response, cap: int, deadline: float) -> bytes:
    chunks, size = [], 0
    while True:
        if time.time() > deadline:
            raise FigureError('The download took too long.', 'external')
        chunk = response.read(65536)
        if not chunk:
            return b''.join(chunks)
        size += len(chunk)
        if size > cap:
            raise FigureError(f'The file is larger than {cap // (1024 * 1024)} MB.')
        chunks.append(chunk)


# Hosts that limit how fast one machine may fetch: requests to them are spaced out across every worker process,
# and a refusal is remembered so that later calls neither hammer the host nor wait for nothing.
PACED = {'upload.wikimedia.org': 0.6}
# Names one site serves its pictures under count as one: a limit on one is a limit on the site, not a host to switch.
SITES = {'upload.wikimedia.org': 'wikimedia', 'thumb.wikimedia.org': 'wikimedia', 'commons.wikimedia.org': 'wikimedia-api'}
# Wikimedia's robot policy: at most two media downloads at once from one client (every worker process together).
SLOTS = {'wikimedia': 2}


def _site(host: str) -> str:
    return SITES.get(host, host)


LIMIT_MEMORY_S = (20, 900)  # the shortest and longest a refusal is remembered
AGAIN_WITHIN_S = 600  # a refusal this soon after the last limit ran out is the same limit, still going (seen: Wikimedia
                      # kept refusing for over ten minutes while it said 120 s each time)
WAIT_IN_CALL_S = 15  # a limit about to run out is waited out inside the call instead of refused


def _host_file(host: str, kind: str) -> Path:
    folder = store.root() / 'hosts'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f'{_site(host)}.{kind}'


def _limit(host: str) -> tuple[float, float, bool]:
    """The host's remembered limit: when it ends, how long it was, and whether it came again at once."""
    try:
        fields = _host_file(host, 'limited').read_text().split()
        return float(fields[0]), float(fields[1]) if len(fields) > 1 else 0.0, fields[2:3] == ['again']
    except (OSError, ValueError, IndexError):
        return 0.0, 0.0, False


def limited_for(host: str) -> float:
    """Seconds the host is still known to refuse this machine; 0 when it is not."""
    return max(0.0, _limit(host)[0] - time.time())


def _remember_limit(host: str, retry_after: str | None) -> float:
    """Remember a refusal for as long as the host asked. A host that refuses again as soon as its last limit ran out
    keeps a longer window than it says (seen: Wikimedia said 120 s three times in a row while a model waited each one
    out), so each such refusal is remembered twice as long as the last."""
    try:
        asked = float(retry_after or 0)
    except ValueError:
        asked = 0.0
    until, last, _ = _limit(host)
    if until > time.time():
        # A parallel call was refused first and its limit is still running: the same limit, not a new one.
        return until - time.time()
    again = last > 0 and time.time() - until < AGAIN_WITHIN_S
    seconds = max(LIMIT_MEMORY_S[0], min(LIMIT_MEMORY_S[1], max(asked or 60.0, 2 * last if again else 0.0)))
    store.write_atomic(_host_file(host, 'limited'), f'{time.time() + seconds} {seconds}{" again" if again else ""}'.encode())
    return seconds


def _pace(host: str) -> None:
    """Wait until this host's last request (from any process) is at least its gap ago."""
    gap = PACED.get(host) or next((PACED[name] for name, site in SITES.items() if site == _site(host) and name in PACED), None)
    if not gap:
        return
    import fcntl
    with open(_host_file(host, 'pace'), 'a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.seek(0)
        try:
            last = float(lock.read() or 0)
        except ValueError:
            last = 0.0
        wait = last + gap - time.time()
        if wait > 0:
            time.sleep(min(wait, gap))
        lock.seek(0)
        lock.truncate()
        lock.write(str(time.time()))


@contextlib.contextmanager
def _slot(host: str, until: float | None = None):
    """Hold one of the site's download slots for the length of a request (none needed for most sites); give up
    waiting for one at two minutes or at `until`, whichever comes first."""
    count = SLOTS.get(_site(host))
    if not count:
        yield
        return
    import fcntl
    deadline = min(time.time() + 120, until or float('inf'))
    while True:
        for index in range(count):
            handle = open(_host_file(host, f'slot{index}'), 'a+')
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                continue
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
            return
        if time.time() > deadline:
            raise FigureError(f'{host} has had two downloads from this machine running for two minutes; try again shortly.', 'held')
        time.sleep(0.1)


def _limited(host: str) -> FigureError:
    left = max(1, round(limited_for(host)))
    span = f'{left} more seconds' if left < 90 else f'{round(left / 60)} more minutes'
    again = _limit(host)[2]
    told = (f'{host} refused this machine again right after its last limit ran out, so waiting does not help: about {span} '
            'now. ' if again else f'{host} is limiting this machine for about {span}. Do not wait for it: ')
    return FigureError(told + 'use a picture from another site (figure_find searches the web pages about the topic; '
                       'figure_add takes a picture\'s URL) or one already in this session, or draw it yourself with '
                       'explainer_render.', 'external', 429)


REQUEST_S = 60  # the longest one request may take, its download included


def _refused_for_tests() -> set[str]:
    """Testing only: hosts that refuse every request as a site that blocks programs does (403), so the agent browser's
    route for such pictures can be tried end to end (ops/e2e_figures.py --refuse-hosts). Unset, nothing is refused."""
    return {host.strip().lower() for host in os.environ.get('OPENCODE_FIGURES_REFUSE_HOSTS', '').split(',') if host.strip()}


def _exchange(parts, addresses: list[str], headers: dict, timeout: float):
    """One GET to the checked addresses: the connection (the caller closes it) and its response."""
    connection_class = _PinnedHTTPS if parts.scheme == 'https' else _PinnedHTTP
    connection = connection_class(parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80), addresses, timeout)
    try:
        connection.request('GET', urllib.parse.urlunsplit(('', '', parts.path or '/', parts.query, '')), headers=headers)
        return connection, connection.getresponse()
    except BaseException:
        connection.close()
        raise


def _request(url: str, accept: str, limit, referer: str | None = None, timeout: float = TIMEOUT_S, deadline: float | None = None):
    """GET with every hop checked; returns the body, the final URL and the response's headers. `limit` is a byte count,
    or a function of the response's content type that gives one (a PDF may be larger than a page). The whole request,
    download included, ends by `deadline` (at most REQUEST_S from now)."""
    deadline = min(deadline or float('inf'), time.time() + REQUEST_S)
    for _ in range(7):
        url = _uri(url)
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            raise FigureError('The address must be a plain http(s) URL without a user name or password.')
        host = parts.hostname
        if host.lower() in _refused_for_tests():
            raise FigureError(f'The server answered 403 for {url}.', 'external', 403)
        addresses = _public(host)
        left = limited_for(host)
        if left > WAIT_IN_CALL_S or left > deadline - time.time():
            raise _limited(host)
        if left:
            store.progress(f'waiting {round(left)} s for {host}')
            time.sleep(left)
        _pace(host)
        headers = {'User-Agent': agent(host), 'Accept': accept}
        if referer and referer.startswith(('http://', 'https://')):
            # A picture is asked for the way the page's own reader asks for it: some sites refuse a picture asked
            # for without its page.
            headers['Referer'] = referer
        try:
            with _slot(host, deadline):
                connection, response = _exchange(parts, addresses, headers, max(1.0, min(timeout, deadline - time.time())))
                try:
                    location = response.getheader('Location')
                    if response.status in (301, 302, 303, 307, 308) and location:
                        url = urllib.parse.urljoin(url, location)
                        continue
                    if response.status == 429:
                        # Waiting here would hold the call for minutes (Wikimedia said 600 s): remember it, say so now.
                        _remember_limit(host, response.getheader('Retry-After'))
                        raise _limited(host)
                    if response.status >= 300:
                        raise FigureError(f'The server answered {response.status} for {url}.', 'external', response.status)
                    cap = limit(response.getheader('Content-Type') or '') if callable(limit) else limit
                    declared = response.getheader('Content-Length') or ''
                    if declared.isdigit() and int(declared) > cap:
                        raise FigureError(f'The file is larger than {cap // (1024 * 1024)} MB.')
                    return _read(response, cap, deadline), url, response.headers
                finally:
                    connection.close()
        except FigureError:
            raise
        except (OSError, http.client.HTTPException, ValueError, UnicodeError) as error:
            # A refused or reset connection, a bad certificate, a malformed answer: the address could not be read.
            raise FigureError(f'Could not fetch {url}: {error or type(error).__name__}.', 'external')
    raise FigureError('Too many redirects.')


def _get(url: str, accept: str, limit: int, referer: str | None = None, timeout: float = TIMEOUT_S, deadline: float | None = None) -> tuple[bytes, str]:
    """GET with every hop checked; returns the body and the final URL."""
    data, final, _ = _request(url, accept, limit, referer, timeout, deadline)
    return data, final


def _is_svg(data: bytes) -> bool:
    head = data[:4096].lstrip(b'\xef\xbb\xbf \t\r\n').lower()
    return (head.startswith(b'<svg') or (head.startswith((b'<?xml', b'<!--', b'<!doctype svg')) and b'<svg' in head)) and b'<html' not in head


def _is_html(data: bytes) -> bool:
    head = data[:2048].lstrip(b'\xef\xbb\xbf \t\r\n').lower()
    return head.startswith((b'<!doctype html', b'<html')) or b'<head' in head[:600] or b'<body' in head[:1200]


def _checked(data: bytes, origin: str) -> tuple[str, str, int, int]:
    kind = store.sniff(data)
    if not kind:
        raise FigureError(f'{origin} is not a PNG, JPEG, GIF, WebP or SVG picture.')
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            image.verify()
    except Image.DecompressionBombError:
        raise FigureError(f'{origin} is too large to show (over {2 * Image.MAX_IMAGE_PIXELS // 1_000_000} million pixels).')
    except Exception:
        raise FigureError(f'{origin} looks like a picture but cannot be decoded.')
    if width * height > 80_000_000:
        raise FigureError(f'{origin} is {width} x {height} pixels, too large to show.')
    return kind[0], kind[1], width, height


DARK = (24, 26, 30)


def _see_through(image: Image.Image) -> bool:
    return image.mode in ('RGBA', 'LA', 'PA') or 'transparency' in image.info


def _ground(image: Image.Image) -> tuple[int, int, int]:
    """The background a see-through picture was drawn for, judged by its thin strokes (lines, arrows, text drawn
    straight on the background): dark strokes were drawn for a white page, light ones for a dark page. Filled shapes
    carry their own contrast and are left out of the judgement: their edges decided it wrongly both ways on a light- and
    a dark-theme sequence diagram (boxes outnumbered the lines that then vanished)."""
    from PIL import ImageChops, ImageFilter
    small = image.convert('RGBA')
    small.thumbnail((600, 600))
    opaque = small.getchannel('A').point(lambda value: 255 if value > 160 else 0)
    # An opening (erode, then dilate) keeps only shapes thicker than a few pixels; what it takes away is the strokes.
    strokes = ImageChops.subtract(opaque, opaque.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5)))
    if ImageStat.Stat(strokes).sum[0] / 255 < 50:
        return (255, 255, 255)  # nothing thin drawn on the clear parts: nothing to lose on white
    return DARK if ImageStat.Stat(small.convert('L'), mask=strokes).mean[0] > 160 else (255, 255, 255)


def _backed(image: Image.Image, ground: tuple[int, int, int] | None = None) -> Image.Image:
    """A picture with transparency on the background it was drawn for (see _ground): on a terminal of either colour,
    lines drawn on a clear background could otherwise vanish."""
    if not _see_through(image):
        return image if image.mode in ('RGB', 'L') else image.convert('RGB')
    rgba = image.convert('RGBA')
    board = Image.new('RGBA', rgba.size, (ground or _ground(rgba)) + (255,))
    board.alpha_composite(rgba)
    return board.convert('RGB')


def _flattened(data: bytes, ext: str, mime: str) -> tuple[bytes, str, str, str | None]:
    """A web picture's bytes, with any transparency filled (see _backed), and which fill: 'white' or 'dark'. Moving
    pictures are left as they are here and filled frame by frame."""
    with Image.open(io.BytesIO(data)) as image:
        if getattr(image, 'n_frames', 1) > 1 or not _see_through(image):
            return data, ext, mime, None
        if image.mode in ('RGBA', 'LA') and image.getchannel('A').getextrema()[0] == 255:
            return data, ext, mime, None  # an alpha channel with nothing see-through in it
        ground = _ground(image)
        flat = _backed(image, ground)
    out = io.BytesIO()
    flat.save(out, 'PNG', optimize=True)
    return out.getvalue(), 'png', 'image/png', 'dark' if ground == DARK else 'white'


def _picked(session: str, number) -> dict:
    """A picture one of this session's figure_find calls showed, by its number (numbers run on across finds)."""
    try:
        number = int(str(number).strip().lstrip('#'))
    except ValueError:
        raise FigureError('pick is the number of a picture figure_find showed (1, 2, 3, ...).')
    record = store.session_dir(session) / 'found' / 'find.json'
    if not record.is_file():
        raise FigureError('pick names a picture figure_find showed, but figure_find has not run in this session yet: call figure_find first.')
    shown = json.loads(record.read_text(encoding='utf-8')).get('results') or []
    for item in shown:
        if item.get('n') == number:
            return item
    if not shown:
        raise FigureError("This session's figure_find calls showed no pictures, so there is nothing to pick.")
    numbers = sorted(item.get('n') or 0 for item in shown)
    raise FigureError(f"No picture {number}: this session's finds showed pictures {numbers[0]} to {numbers[-1]}.")


def add(session: str, source: str, name: str | None = None, credit: str | None = None, pick=None) -> dict:
    """Copy a picture into the session's figures. `source`: an http(s) URL or a local path; `pick`: the number of a
    picture the session's last figure_find showed (its credit comes with it)."""
    source = (source or '').strip()
    if pick is None and re.fullmatch(r'#?\d{1,2}', source):
        pick = source  # "3": the number figure_find showed
    chosen = _picked(session, pick) if pick is not None and str(pick).strip() != '' else None
    if chosen:
        source = chosen['url']
        credit = credit or chosen.get('credit')
        name = name or chosen.get('name')
    web = bool(re.match(r'^https?://', source, re.I))
    kept = store.session_dir(session) / chosen['file'] if chosen and chosen.get('file') else None
    if kept and kept.is_file():
        data, origin, facts = kept.read_bytes(), source, {'source': source}
    elif chosen and chosen.get('kind') == 'document':
        # A figure drawn out of a document has no address of its own to fetch it from again.
        raise FigureError(f"Picture {chosen.get('n')} came out of a document and is no longer kept here; run figure_find again.")
    elif web:
        try:
            data, final = _fetch_picture(source, chosen.get('page') if chosen else None)
        except FigureError as error:
            if error.kind in ('external', 'held'):
                # The site would not hand the file over (refused, rate-limited, too slow), but a browser still shows
                # it: the page it is on, for a look and a sharp screenshot (the plugin names the calls).
                error.browser = {'page': (chosen or {}).get('page') or source, 'picture': source, **({'status': error.status} if error.status else {})}
            raise
        origin, facts = final, {'source': final, **({'requested': source} if final != source else {})}
    else:
        path = Path(source[7:] if source.startswith('file://') else source).expanduser()
        if not path.is_file():
            raise store.missing(source, path)
        if path.stat().st_size > MAX_LOCAL:
            raise FigureError(f'{path.name} is larger than {MAX_LOCAL // (1024 * 1024)} MB.')
        data, origin, facts = path.read_bytes(), str(path), {'source': str(path)}
        name = name or path.stem
    if chosen:
        facts.update(page=chosen.get('page'), picked=chosen.get('n'))
        for key in ('about', 'where', 'document', 'drawn_from'):
            if chosen.get(key):
                facts[key] = chosen[key]
    known = store.faults_of(data)  # a verdict on these bytes holds for what they become here (flattened, drawn from SVG)
    if _is_svg(data):
        drawn = svg.rasterize([data], strict=True)[0] if len(data) <= SVG_BYTES else None
        if not drawn:
            raise FigureError(f'{origin} is an SVG that could not be drawn{" (larger than 4 MB)" if len(data) > SVG_BYTES else ""}; '
                              'use a PNG or JPEG version of it.')
        data, facts['drawn_from'] = drawn, 'svg'
    elif _is_html(data):
        raise FigureError(f'{origin} is a web page, not a picture: figure_find {{ pages: ["{origin}"] }} shows the pictures on it, '
                          'numbered; then figure_add { pick: <number> }.')
    ext, mime, width, height = _checked(data, origin)
    web = web or bool(chosen)
    if web:
        data, ext, mime, filled = _flattened(data, ext, mime)
        if filled:
            facts['filled'] = filled
    if not name and facts['source'].startswith('http'):
        # A Commons rendering is named "1280px-Title.png": the width is not part of the name.
        name = re.sub(r'^\d+px-', '', Path(urllib.parse.unquote(urllib.parse.urlsplit(facts['source']).path)).stem)
    moving = _animation(session, data, name, credit, {**facts, **({'faults': known} if known else {})}, flatten=web) if ext in ('gif', 'webp') else None
    if moving:
        return {**moving, 'width': width, 'height': height, 'bytes': len(data), 'mime': mime, 'credit': credit, 'faults': known, **facts}
    out = store.new_path(session, name, ext)
    store.write_atomic(out, data)
    faults = max(known, store.faults_of(data))  # a picture this tool found wrong when it made it stays not ready, however it is brought in
    store.record(session, out, 'added', credit=credit, faults=faults or None, **facts)
    return {'path': str(out), 'width': width, 'height': height, 'bytes': len(data), 'mime': mime, 'credit': credit, 'faults': faults, **facts}


MAX_ANIMATION_FRAMES = 48


def _animation(session: str, data: bytes, name: str | None, credit: str | None, facts: dict, flatten: bool = False) -> dict | None:
    """A moving picture as frames the terminal can play: a folder of PNGs and a manifest, like an explainer's.

    Returns None for a still picture. A long animation keeps every n-th frame (and n times the pace), so it plays
    at its own speed with at most MAX_ANIMATION_FRAMES frames. A web animation's see-through parts are filled white.
    """
    with Image.open(io.BytesIO(data)) as image:
        count = getattr(image, 'n_frames', 1)
        if count < 2:
            return None
        every = max(1, -(-count // MAX_ANIMATION_FRAMES))
        folder = store.new_path(session, name, 'explainer', 'animation', folder=True)
        (folder / 'frames').mkdir()
        steps, durations, ground = [], [], None
        for index in range(0, count, every):
            image.seek(index)
            durations.append(image.info.get('duration') or 100)
            frame = image.convert('RGBA')
            if flatten:
                ground = ground or _ground(frame)  # one background for every frame
                frame = _backed(frame, ground)
            frame.thumbnail((960, 960), Image.LANCZOS)
            file = f'frames/f{len(steps):03d}.png'
            frame.save(folder / file, 'PNG')
            steps.append({'frame': file})
    title = (name or 'animation').replace('-', ' ')
    manifest = {'kind': 'opencode.explainer/v1', 'title': title, 'controls': [], 'variants': [{'values': {}, 'steps': steps}],
                'interval': max(80, min(2000, round(sum(durations) / len(durations) * every))), 'autoplay': True}
    path = folder / f'{folder.name}.explainer.json'
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
    store.write_atomic(folder / f'original.{store.sniff(data)[0]}', data)
    store.record(session, path, 'animation', credit=credit, frames=len(steps), of=count, **facts)
    return {'path': str(path), 'animation': {'frames': len(steps), 'of': count, 'interval_ms': manifest['interval']}, 'first_frame': str(folder / steps[0]['frame']),
            'middle_frame': str(folder / steps[len(steps) // 2]['frame'])}


_COMMONS_FILE = re.compile(r'^https?://upload\.wikimedia\.org/wikipedia/([a-z0-9-]+)/([0-9a-f])/([0-9a-f]{2})/([^/?#]+)$', re.I)


def _wikimedia_renderings(url: str) -> list[str]:
    """Wikimedia serves programs its standard-width renderings and rate-limits downloads of original files (an
    original fetched here got 429 for ten minutes). An original-file URL is taken as its renderings, largest first;
    an SVG's rendering is a PNG."""
    match = _COMMONS_FILE.match(url.split('?')[0])
    if not match:
        return [url]
    project, a, ab, name = match.groups()
    tail = '.png' if name.lower().endswith('.svg') else ''
    return [f'https://upload.wikimedia.org/wikipedia/{project}/thumb/{a}/{ab}/{name}/{width}px-{name}{tail}' for width in (1280, 960, 500)]


# Wikimedia asks programs to take pictures as renderings at these widths rather than the original files.
STANDARD_WIDTHS = (1280, 960, 500, 330, 250, 120)


def _standard(url: str) -> str:
    """A Wikimedia rendering at the nearest standard width at or below the one asked: its pages ask for any width
    (440 px, 660 px), and its policy asks programs for the standard ones."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != 'upload.wikimedia.org' or '/thumb/' not in parts.path:
        return url
    head, _, last = parts.path.rpartition('/')
    match = re.match(r'^((?:[a-z0-9]+-)*?)(\d+)px-(.+)$', last)  # "440px-X.png", "page1-1500px-D.pdf.jpg"
    if not match:
        return url
    width = next((size for size in STANDARD_WIDTHS if size <= int(match.group(2))), STANDARD_WIDTHS[-1])
    return urllib.parse.urlunsplit(parts._replace(path=f'{head}/{match.group(1)}{width}px-{match.group(3)}', query=''))


def _fetch_picture(url: str, referer: str | None = None) -> tuple[bytes, str]:
    candidates = [_standard(candidate) for candidate in _wikimedia_renderings(url)]
    extra = {'referer': referer} if referer else {}
    for index, candidate in enumerate(candidates):
        try:
            return _get(candidate, PICTURE_ACCEPT, MAX_BYTES, **extra)
        except FigureError as error:
            # A rendering wider than the original does not exist (400/404): the next, smaller one does.
            if error.status in (400, 404) and index < len(candidates) - 1:
                continue
            raise
    raise FigureError(f'No rendering of {url} could be fetched.', 'external')


def _plain(text: str | None, limit: int = 160) -> str:
    text = html.unescape(re.sub(r'<[^>]+>', '', text or '')).strip()
    text = re.sub(r'\s+', ' ', text)
    return text[: limit - 1] + '…' if len(text) > limit else text


def _rendering(info: dict) -> str:
    """The URL to fetch for a found picture: a standard-width rendering, never the original file."""
    url = (info.get('thumburl') or '').split('?')[0]
    if '/thumb/' in url:
        return url
    match = re.match(r'(https://upload\.wikimedia\.org/wikipedia/commons)/([0-9a-f]/[0-9a-f]{2})/([^/?#]+)$', (info.get('url') or '').split('?')[0])
    # A rendering as wide as the original is the original: take the next standard width below it.
    width = next((size for size in STANDARD_WIDTHS if size < (info.get('width') or 0)), None)
    if not match or not width:
        return url
    return f'{match[1]}/thumb/{match[2]}/{match[3]}/{width}px-{match[3]}'


# Words that say "a picture" rather than what is in it: Commons matches every word of a query, so they only shrink it.
_GENERIC = {'diagram', 'diagrams', 'picture', 'pictures', 'image', 'images', 'illustration', 'photo', 'photograph', 'figure',
            'schematic', 'chart', 'model', 'architecture', 'structure', 'overview', 'animation', 'animated', 'gif', 'png',
            'svg', 'drawing', 'of', 'the', 'a', 'an', 'and', 'with', 'in', 'for', 'showing', 'shows'}


def _broader(query: str) -> list[str]:
    """Shorter forms of a query, most specific first: without generic words, then its first two remaining words."""
    words = query.split()
    specific = [word for word in words if word.lower().strip('.,;:()') not in _GENERIC]
    forms = []
    for form in (' '.join(specific), ' '.join(specific[:2])):
        if form and form.lower() != query.lower() and form not in forms:
            forms.append(form)
    return forms


def _search(query: str, count: int, deadline: float | None = None) -> list[dict]:
    params = {
        'action': 'query', 'format': 'json', 'generator': 'search', 'gsrnamespace': '6', 'gsrlimit': str(count),
        'gsrsearch': f'{query} filetype:bitmap|drawing', 'prop': 'imageinfo', 'iiprop': 'url|size|mime|extmetadata',
        'iiurlwidth': '1280', 'iiextmetadatafilter': 'LicenseShortName|Artist|ImageDescription|Credit',
    }
    body, _ = _get(f'{COMMONS}?{urllib.parse.urlencode(params)}', 'application/json', 4 * 1024 * 1024, deadline=deadline)
    pages = (json.loads(body).get('query') or {}).get('pages') or {}
    return sorted(pages.values(), key=lambda item: item.get('index', 0))


def _commons(query: str, limit: int, deadline: float | None = None) -> dict:
    """Search Wikimedia Commons: freely licensed pictures with their author and licence. A query that finds fewer
    than a few pictures is widened by itself (seen: "Transformer model architecture diagram encoder decoder" found
    one unrelated diagram, where "Transformer encoder decoder" finds the real one)."""
    store.progress('searching Wikimedia Commons')
    pages, searched = _search(query, limit * 2, deadline), [query]
    for form in _broader(query):
        if len(pages) >= min(4, limit) or (deadline and deadline - time.time() < 5):
            break
        seen = {page.get('title') for page in pages}
        pages += [page for page in _search(form, limit * 2, deadline) if page.get('title') not in seen]
        searched.append(form)
    results = []
    for page in pages:
        info = (page.get('imageinfo') or [{}])[0]
        if not info.get('thumburl') or info.get('mime', '').split('/')[0] != 'image':
            continue
        meta = info.get('extmetadata') or {}
        author = _plain((meta.get('Artist') or {}).get('value'), 80) or 'unknown'
        license = _plain((meta.get('LicenseShortName') or {}).get('value'), 40) or 'see page'
        title = re.sub(r'^File:', '', page.get('title', ''))
        # A rendering at most 1280 px wide (a PNG for an SVG, the original format otherwise): its size is what comes.
        url = _rendering(info)
        width, height = info.get('width') or 0, info.get('height') or 0
        rendered = re.search(r'/(\d+)px-[^/]+$', url)
        if rendered and width and int(rendered.group(1)) < width:
            width, height = int(rendered.group(1)), round(height * int(rendered.group(1)) / width)
        results.append({
            'kind': 'commons',
            'title': title,
            'url': url,
            'page': info.get('descriptionurl'),
            'width': width, 'height': height,
            'license': license, 'author': author,
            'description': _plain((meta.get('ImageDescription') or {}).get('value')),
            # The description in full for figure_add: a numbered diagram's legend is there (seen: a model fetched the
            # file page twenty times, retyping its name wrong, to learn what the numbers mark).
            'about': _plain((meta.get('ImageDescription') or {}).get('value'), 1500) or None,
            'site': 'Wikimedia Commons',
            'credit': f'{author[:60]}, {license}, Wikimedia Commons',
            'name': re.sub(r'\.[a-z]{3,4}$', '', title, flags=re.I),
        })
        if len(results) >= limit:
            break
    return {'searched': searched, 'results': results}


VIDEO_HOSTS = ('youtube.com', 'youtu.be', 'vimeo.com', 'tiktok.com', 'bilibili.com', 'douyin.com')
BOT_CHECK = re.compile(r'checking your browser|just a moment|attention required|are you a robot|verify you are human|captcha|'
                       r'access denied|security check|安全验证|人机验证', re.I)
PER_PAGE = 4


def _readable(url) -> bool:
    """A search result worth reading for pictures: a web page or a document with pictures in it (PDF, office file,
    e-book), not an archive, a recording or a video site's player page."""
    if not isinstance(url, str) or not re.match(r'^https?://', url, re.I):
        return False
    host = (urllib.parse.urlsplit(url).hostname or '').lower()
    if any(host == name or host.endswith('.' + name) for name in VIDEO_HOSTS):
        return False
    return not re.search(r'\.(zip|gz|tgz|rar|7z|mp4|mp3|m4a|wav|webm|mov|avi|mkv|exe|dmg|iso|doc|xls|ppt)([?#]|$)', url, re.I)


# An arXiv paper's abstract page or HTML version: its figures are in its PDF, drawn sharper there.
ARXIV = re.compile(r'^https?://(?:www\.|export\.)?(?:arxiv\.org|ar5iv\.labs\.arxiv\.org|ar5iv\.org)/(?:abs|html|pdf)/'
                   r'([a-z\-]+(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})(v\d+)?(?:\.pdf)?/?(?:[?#].*)?$', re.I)


def _paper_pdf(url: str) -> str | None:
    match = ARXIV.match(url)
    return f'https://arxiv.org/pdf/{match.group(1)}{match.group(2) or ""}' if match else None


def _page_limit(url: str):
    """The most a page may be: a document (by its address or its content type) up to DOC_BYTES."""
    return lambda kind: DOC_BYTES if DOC_TYPES.search(kind) or DOC_FILES.search(url) else PAGE_BYTES


def _site_name(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or '').lower()
    return re.sub(r'^(www|m)\.', '', host)


def _why(error: FigureError) -> str:
    if error.status == 429:
        return 'it is limiting this machine'
    if error.status in (401, 403):
        return f'it refused a program ({error.status})'
    if error.status:
        return f'it answered {error.status}'
    return str(error)[:120]


def _decode(data: bytes, headers) -> str:
    charset = headers.get_content_charset() if hasattr(headers, 'get_content_charset') else None
    if not charset:
        match = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', data[:4096], re.I)
        charset = match.group(1).decode('ascii', 'ignore') if match else 'utf-8'
    try:
        return data.decode(charset, errors='replace')
    except LookupError:
        return data.decode('utf-8', errors='replace')


def _page_pictures(url: str, query: str, follow: bool = True, deadline: float | None = None) -> dict:
    """One page's pictures worth considering, best first, or a document's (a PDF's figures, an office file's or an
    e-book's pictures); or why it could not be read. A paper's landing page is read as its PDF."""
    url = _paper_pdf(url) or url
    try:
        data, final, headers = _request(url, PAGE_ACCEPT, _page_limit(url), timeout=12, deadline=deadline)
    except FigureError as error:
        return {'url': url, 'refused': _why(error)}
    kind = (headers.get('Content-Type') or '').split(';')[0].strip().lower()
    if store.sniff(data) or _is_svg(data):
        # The address is a picture itself.
        return {'url': final, 'title': '', 'site': _site_name(final), 'pictures': [
            {'urls': [final], 'text': '', 'score': 0, 'order': 0, 'direct': data}]}
    document = docs.kind_of(data, kind)
    if document:
        return _document_pictures(data, document, query, final, _site_name(final), deadline)
    if kind and 'html' not in kind and 'xml' not in kind:
        return {'url': final, 'refused': f'it is neither a web page nor a document figure_find reads ({kind})'}
    found = page_reader.pictures(_decode(data, headers), final, query)
    if follow and found.get('pdf') and found['pdf'] != final:
        # A paper's landing page names its PDF: the paper's figures are there, sharper than any picture of them here.
        paper = _page_pictures(found['pdf'], query, follow=False, deadline=deadline)
        if paper.get('pictures'):
            return {**paper, 'title': paper.get('title') or found['title']}
    if BOT_CHECK.search(found['title']) and not found['pictures']:
        # The site shows a check that a person is reading instead of the page. It is not answered or worked around.
        return {'url': final, 'refused': 'it shows a check that a person is reading, not the page'}
    return {'url': final, 'title': found['title'], 'site': _site_name(final), 'pictures': found['pictures']}


def _document_pictures(data: bytes, document: str, query: str, origin: str, site: str, deadline: float | None = None) -> dict:
    try:
        found = docs.pictures(data, document, query, origin, deadline)
    except FigureError as error:
        return {'url': origin, 'refused': str(error)[:200]}
    if not found['pictures']:
        return {'url': origin, 'refused': f"it is a {found['kind']} with no pictures that could be taken out" + (f" ({found['note']})" if found['note'] else '')}
    return {'url': origin, 'title': found['title'], 'site': site, 'pictures': found['pictures'], 'document': found['kind'], 'note': found['note']}


def _local(page: str) -> Path | None:
    """A page named as a file on this machine (an absolute path, ~/..., file://...; an attachment's media: handle
    reaches here as its file)."""
    if page.startswith('file://'):
        page = urllib.parse.unquote(urllib.parse.urlsplit(page).path)
    if not page.startswith(('/', '~')):
        return None
    return Path(page).expanduser()


def _file_pictures(path: Path, query: str, deadline: float | None = None) -> dict:
    """A document or picture on this machine: the user's own PDF, deck or e-book, or a picture."""
    origin = str(path)
    if not path.is_file():
        return {'url': origin, 'refused': 'there is no file there'}
    if path.stat().st_size > DOC_BYTES:
        return {'url': origin, 'refused': f'it is larger than {DOC_BYTES // (1024 * 1024)} MB'}
    data = path.read_bytes()
    if store.sniff(data) or _is_svg(data):
        return {'url': origin, 'title': path.name, 'site': path.name, 'pictures': [
            {'urls': [path.as_uri()], 'text': path.stem, 'score': 0, 'order': 0, 'direct': data}]}
    document = docs.kind_of(data)
    if not document:
        why = 'a web page saved as a file (its pictures are not read; give its address instead)' if _is_html(data) else \
            'not a PDF, an office document, an e-book or a picture'
        return {'url': origin, 'refused': f'it is {why}'}
    return _document_pictures(data, document, query, path.as_uri(), path.name, deadline)


TILE = 800  # px: a found picture's tile, for the sheet the model chooses from and the user's picker
FIND_PIXELS = 40_000_000  # a found picture larger than this is left out: decoding it costs too much memory


def _tile(image: Image.Image, side: int = TILE) -> Image.Image:
    tile = _backed(image.copy() if image.mode == 'P' else image)
    tile = tile.convert('RGB')
    tile.thumbnail((side, side), Image.LANCZOS)
    return tile


def _described(item: dict, data: bytes) -> dict | None:
    """A downloaded candidate's facts and its tile, or None for what is not a picture worth decoding. The picture is
    decoded once, at a reduced size where its format allows (JPEG), and everything is judged on a copy of at most
    1200 pixels: several full-size copies of a large picture in parallel threads ran to gigabytes."""
    kind = store.sniff(data)
    if not kind:
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            size, frames = image.size, getattr(image, 'n_frames', 1)
            if size[0] * size[1] > FIND_PIXELS:
                return None
            image.draft('RGB', (1200, 1200))
            small = image.copy()
        small.thumbnail((1200, 1200), Image.LANCZOS)
        # Barely there on any background: a decorative overlay drawn at a few percent opacity (seen: a template
        # site's line art at alpha 43 of 255).
        faint = _see_through(small) and small.convert('RGBA').getchannel('A').getextrema()[1] < 96
        tile = _tile(small)
    except Exception:
        return None
    return {**item, 'data': data, 'ext': kind[0], 'width': size[0], 'height': size[1], 'frames': frames, 'tile': tile, 'faint': faint}


def _sharper(url: str, file_width: int | None = None) -> list[str]:
    """The renderings of a Wikimedia picture to ask for, sharpest first. An original is asked for as its standard
    renderings (an original download is what Wikimedia limits first: seen when a Commons file page linked its picture
    to the original). A page's small rendering (a 220 px thumbnail, its 440 px srcset entry) is asked for as the
    widest standard rendering the file has, when the page says how wide the file is (Wikipedia does)."""
    renderings = _wikimedia_renderings(url)
    if renderings != [url]:
        return [_standard(address) for address in renderings]
    asked = _standard(url)
    parts = urllib.parse.urlsplit(asked)
    match = re.match(r'^((?:[a-z0-9]+-)*?)(\d+)px-(.+)$', parts.path.rpartition('/')[2]) if parts.hostname == 'upload.wikimedia.org' else None
    if not match or not file_width:
        return [asked]
    head = parts.path.rpartition('/')[0]
    # A rendering as wide as the file is the file itself: the widths below it.
    wider = [urllib.parse.urlunsplit(parts._replace(path=f'{head}/{match.group(1)}{width}px-{match.group(3)}'))
             for width in STANDARD_WIDTHS if int(match.group(2)) < width < file_width and width >= 500]
    return wider[:1] + [asked]


def _download(url: str, referer: str | None, session: str | None, file_width: int | None = None, deadline: float | None = None) -> bytes:
    """One found picture's bytes: from what this session already downloaded, else from the web (a Wikimedia picture
    as its sharpest standard rendering, see _sharper)."""
    folder = store.session_dir(session) / 'found' if session else None
    key = hashlib.sha1(url.encode()).hexdigest()[:16]
    if folder and folder.is_dir():
        for kept in folder.glob(f'{key}.*'):
            return kept.read_bytes()
    addresses = _sharper(url, file_width)
    for index, address in enumerate(addresses):
        try:
            return _get(address, PICTURE_ACCEPT, FOUND_BYTES, referer=referer, timeout=15, deadline=deadline)[0]
        except FigureError as error:
            if error.status in (400, 404, 500) and index < len(addresses) - 1:
                continue  # a rendering wider than the original does not exist: the next, smaller one does
            raise
    raise FigureError(f'No rendering of {url} could be fetched.', 'external')


def _take(item: dict, deadline: float, session: str | None = None) -> dict | None:
    """Download one candidate (its full picture first, then the other addresses it has) and say what it is; None if
    nothing of it is a picture."""
    direct = item.pop('direct', None)
    refused = None
    for url in item['urls']:
        if time.time() > deadline:
            return None
        try:
            data = direct or _download(url, item.get('page'), session, item.get('file_width'), deadline)
        except FigureError as error:
            direct = None
            if error.kind in ('external', 'held') and refused is None:
                refused = {'unfetched': True, 'page': item.get('page'), 'picture': url, **({'status': error.status} if error.status else {})}
            continue
        direct = None
        if _is_svg(data):
            if len(data) <= SVG_BYTES:
                return {**item, 'url': url, 'svg': data}
            continue
        described = _described({**item, 'url': url}, data)
        if described:
            return described
    # Every address refused by its site: not nothing, a picture the browser can still show (named in the result).
    return refused


def _worth_showing(item: dict) -> bool:
    """Not decoration after all (an icon, a rule, a blank placeholder) now that its real size is known."""
    width, height = item['width'], item['height']
    # A strip far wider than tall is a rule or a banner, unless it is large: a pipeline or a timeline is drawn wide.
    if min(width, height) < 120 or max(width, height) < 200 or max(width, height) > (8 if max(width, height) >= 1200 else 5) * min(width, height):
        return False
    if item.get('social') and max(width, height) <= 400:
        return False  # a page's small preview picture is the site's mark (seen: an app's logo as a health page's og:image)
    if item.get('faint'):
        return False
    grey = item['tile'].convert('L')
    if max(ImageStat.Stat(grey).stddev) < 4.0:
        return False  # one flat colour: a placeholder
    # No dark ink anywhere: light grey line art on white reads as nothing in an answer (a photo, a diagram with text
    # or a drawing on a dark ground always has some). The darkest half percent decides: a line diagram's thin dark
    # lines are few, and a smaller share failed a light-theme sequence diagram.
    histogram, total, seen = grey.histogram(), grey.width * grey.height, 0
    for level, count in enumerate(histogram):
        seen += count
        if seen >= total * 0.005:
            return level <= 160
    return True


def _title(item: dict) -> str:
    """What a found picture shows, as far as its page says: its caption or alt text, else its file name made
    readable; nothing for a name that is only a path or a hash."""
    text = (item.get('text') or '').strip()
    if text and not re.fullmatch(r'\S*[/\\.]\S*', text):
        return text[:120]
    name = urllib.parse.unquote((text or item['url']).split('?')[0].rstrip('/').rsplit('/', 1)[-1])
    name = re.sub(r'\.[a-z0-9]{2,4}$', '', name, flags=re.I)
    if re.fullmatch(r'[0-9a-f]{12,}|[0-9a-z]{20,}|\d+', name, re.I):
        return ''
    return re.sub(r'[-_]+', ' ', name).strip()[:120]


def _ahash(tile: Image.Image) -> int:
    """An average hash on a 16 x 16 grid: the same picture at another size or on another page has nearly the same
    one. 8 x 8 was too coarse: two steps of one diagram (the same layout, other details) came out equal."""
    small = tile.convert('L').resize((16, 16), Image.BILINEAR)
    values = list(small.getdata())
    mean = sum(values) / len(values)
    return sum(1 << index for index, value in enumerate(values) if value > mean)


def _same_picture(one: int, other: int) -> bool:
    return bin(one ^ other).count('1') <= 12  # of 256


def _from_pages(targets: list[str], query: str, limit: int, report: dict, session: str | None = None, deadline: float | None = None) -> list[dict]:
    store.progress(f"reading {len(targets)} page{'s' if len(targets) != 1 else ''}")
    deadline = deadline or time.time() + FIND_S

    def read_one(target: str) -> dict:
        try:
            path = _local(target)
            return _file_pictures(path, query, deadline) if path else _page_pictures(target, query, deadline=deadline)
        except FigureError as error:
            return {'url': target, 'refused': str(error)[:200]}
        except Exception as error:
            # One page's surprise (a broken document, an address no library expected) costs that page only.
            return {'url': target, 'refused': f'it could not be read ({type(error).__name__})'}

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        outcomes = list(pool.map(read_one, targets))
    read = []
    for outcome in outcomes:
        if outcome.get('refused'):
            report['refused'].append({'page': outcome['url'], 'why': outcome['refused']})
        else:
            report['pages'].append({'page': outcome['url'], 'title': outcome['title'], 'site': outcome['site'], 'pictures': len(outcome['pictures']),
                                    **({'document': outcome['document']} if outcome.get('document') else {}),
                                    **({'note': outcome['note']} if outcome.get('note') else {})})
            read.append(outcome)
    # The best of each page first, then the second best of each: one page full of pictures does not crowd out the rest.
    # A document named on its own gives all it has (a paper's every figure).
    per_page = limit if len(read) == 1 else PER_PAGE
    candidates = []
    for rank in range(per_page):
        for outcome in read:
            if rank < len(outcome['pictures']):
                candidates.append({**outcome['pictures'][rank], 'page': outcome['url'], 'page_title': outcome['title'], 'site': outcome['site'],
                                   'document': outcome.get('document')})
    # Pictures whose words match the query (caption, alt text, file name) before those whose words do not (seen: a
    # page about Transformers also showed BERT's masking and a terminal printout). Where no picture's words can
    # match (a Chinese query, English pages), the order stays as it was.
    candidates.sort(key=lambda item: -min(1, item.get('overlap', 0)))
    candidates = candidates[:max(2 * limit, 12)]
    if not candidates:
        return []
    store.progress(f"loading {len(candidates)} pictures")
    loads_until = min(deadline - 5, time.time() + 45)

    def take(item: dict) -> dict | None:
        try:
            return _take(item, loads_until, session)
        except Exception:
            return None  # one picture's surprise costs that picture only

    with ThreadPoolExecutor(max_workers=6) as pool:
        taken = [item for item in pool.map(take, candidates) if item]
    for item in [item for item in taken if item.get('unfetched')]:
        if item.get('page') and not any(seen['page'] == item['page'] for seen in report.setdefault('unfetched', [])) and len(report['unfetched']) < 6:
            report['unfetched'].append({key: item[key] for key in ('page', 'picture', 'status') if item.get(key)})
    taken = [item for item in taken if not item.get('unfetched')]
    drawings = [item for item in taken if 'svg' in item]
    if drawings:
        store.progress(f"drawing {len(drawings)} SVG picture{'s' if len(drawings) != 1 else ''}")
        for item, png in zip(drawings, svg.rasterize([item['svg'] for item in drawings], deadline=deadline - 3)):
            described = _described(item, png) if png else None
            item.clear()
            item.update(described or {'bad': True})
            if described:
                item['drawn_from'] = 'svg'
    kept, hashes = [], []
    for item in taken:
        if item.get('bad') or 'tile' not in item or not _worth_showing(item):
            continue
        mark = _ahash(item['tile'])
        twin = next((index for index, other in enumerate(hashes) if _same_picture(mark, other)), None)
        if twin is not None:
            # The same picture again (another size of it, on another page, in the paper's PDF): the sharper one stays.
            if item['width'] * item['height'] > kept[twin]['width'] * kept[twin]['height']:
                kept[twin] = item
            continue
        hashes.append(mark)
        kept.append(item)
        if len(kept) >= limit:
            break
    results = []
    for item in kept:
        if item.get('where'):
            # A document's figure: named by where it is ("page 3, Figure 2"), its caption in full for the answer.
            stem = re.sub(r'[^0-9A-Za-z一-鿿]+', '-', item['where']).strip('-').lower()
        else:
            file_name = urllib.parse.unquote(item['url'].split('?')[0].rstrip('/').rsplit('/', 1)[-1])
            stem = re.sub(r'\.[a-z0-9]{2,4}$', '', file_name, flags=re.I)
        about = (item.get('text') or '').strip()
        results.append({'kind': 'document' if item.get('where') else 'web', 'title': _title(item), 'url': item['url'], 'page': item['page'],
                        'page_title': item.get('page_title') or '', 'site': item['site'], 'width': item['width'], 'height': item['height'],
                        'credit': item['site'], 'animated': item['frames'] > 1, 'drawn_from': item.get('drawn_from'), 'name': stem[:40] or None,
                        'where': item.get('where'), 'document': item.get('document'),
                        # What its page or document says of it, kept for figure_add: a numbered diagram's legend, a
                        # figure's full caption (seen: a model fetched a Commons page twenty times for a legend).
                        'about': about if len(about) > len(_title(item)) else None,
                        '_data': item['data'], '_ext': item['ext'], '_tile': item['tile']})
    return results


FIND_S = 90  # one figure_find ends by this, with what it has (the plugin stops the worker at 120 s)
KEEP_FOUND = 96  # pictures of a session's finds kept for picking


def _remember(session: str, query: str, results: list[dict]) -> None:
    """Number this find's pictures after every picture this session's earlier finds showed, and keep them for
    figure_add { pick }, with what was downloaded (a pick fetches nothing again). Numbers are never reused: two finds in
    one turn, or a find that failed halfway, cannot make a pick mean another picture than the one the model saw."""
    import fcntl
    folder = store.session_dir(session) / 'found'
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / 'find.lock', 'a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = folder / 'find.json'
        try:
            earlier = json.loads(record.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            earlier = {}
        shown = earlier.get('results') or []
        start = max((item.get('n') or 0 for item in shown), default=0) + 1
        listing = []
        for number, item in enumerate(results, start):
            item['n'] = number
            item['line'] = _line(item)
            entry = public(item)
            if item.get('_data') is not None:
                file = f"found/{hashlib.sha1(item['url'].encode()).hexdigest()[:16]}.{item['_ext']}"
                store.write_atomic(store.session_dir(session) / file, item['_data'])
                entry['file'] = file
            listing.append(entry)
        finds = (earlier.get('finds') or []) + [{'query': query, 'at': time.time(), 'first': start, 'last': start + len(results) - 1}]
        store.write_atomic(record, json.dumps({'finds': finds[-24:], 'results': (shown + listing)[-KEEP_FOUND:]}, ensure_ascii=False).encode())


def _line(item: dict) -> str:
    """The line the model reads for one found picture (the sheet shows the same number)."""
    size = f"{item.get('width')}x{item.get('height')}"
    if item['kind'] == 'commons':
        return (f"{item['n']}. {item['title']} — Wikimedia Commons, {size}, {item.get('license')}, by {item.get('author')}"
                + (f" — {item['description']}" if item.get('description') else ''))
    where = f", {item['where']} of the {item['document']}" if item.get('where') and item.get('document') else ''
    page = f' ("{item["page_title"][:70]}")' if item.get('page_title') and not where else ''
    small = ', small' if max(item.get('width') or 0, item.get('height') or 0) < 600 else ''
    return (f"{item['n']}. {item.get('title') or '(no caption)'} — {item['site']}{page}{where}, {size}{small}"
            + (', moving' if item.get('animated') else '') + (', drawn from SVG' if item.get('drawn_from') == 'svg' else ''))


def public(item: dict) -> dict:
    return {key: value for key, value in item.items() if not key.startswith('_') and value is not None}


def find(query: str, limit: int = 8, pages=None, web=None, web_note: str | None = None, commons_only: bool = False,
         session: str | None = None) -> dict:
    """Pictures for an answer, numbered: those on the web pages a search found (`web`, from the plugin) or on the
    pages named (`pages`: web pages, PDFs, office files, e-books, or such files on this machine), best first; freely
    licensed ones from Wikimedia Commons fill in when the web gave few (or are all there is, with `commons_only` or
    without a web search). Everything ends within FIND_S, with what was found by then."""
    deadline = time.time() + FIND_S
    query = (query or '').strip()
    given = [pages] if isinstance(pages, str) else pages or []
    named = [page.strip() for page in given if isinstance(page, str) and (re.match(r'^https?://', page.strip(), re.I) or _local(page.strip()))]
    if not query and not named:
        raise FigureError('query is empty')
    limit = max(1, min(12, int(limit or 8)))
    report = {'pages': [], 'refused': [], 'unfetched': []}
    targets = named[:4] if named else [] if commons_only else [item.get('url') for item in (web or []) if _readable(item.get('url'))][:5]
    results = _from_pages(targets, query, limit, report, session, deadline) if targets else []
    searched, commons_note = [], None
    if query and (commons_only or (not named and len(results) < 3)) and deadline - time.time() > 8:
        try:
            commons = _commons(query, limit if commons_only else max(1, limit - len(results)), deadline)
            searched, results = commons['searched'], results + commons['results']
        except FigureError as error:
            if not results:
                raise
            commons_note = str(error)
    if session:
        _remember(session, query, results)
    else:
        for number, item in enumerate(results, 1):
            item['n'] = number
            item['line'] = _line(item)
    sources = sorted({item['site'] for item in results}, key=lambda site: site == 'Wikimedia Commons')
    return {'query': query, 'searched': searched, 'source': ', '.join(sources) or 'nothing found', 'results': results,
            'pages': report['pages'], 'refused': report['refused'], 'unfetched': report['unfetched'], 'web_note': web_note, 'commons_note': commons_note}


SHEET_MOST = 12
COMMONS_PREVIEWS = 4  # each is a request Wikimedia counts toward its limit
SHEET_WIDTH = 1800
FONT_REGULAR = '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'


def _preview(url: str, side: int = 500) -> Image.Image:
    """A Commons picture's standard 500 px rendering (or its own, smaller one), kept on disk: a repeated search fetches
    nothing again."""
    small = re.sub(r'/(\d+)px-', lambda match: f'/{min(side, int(match.group(1)))}px-', url)
    cache = store.root() / 'cache' / 'previews' / (hashlib.sha1(small.encode()).hexdigest() + '.jpg')
    if cache.is_file():
        data = cache.read_bytes()
    else:
        data, _ = _get(small, 'image/*', 4 * 1024 * 1024)
        image = _backed(Image.open(io.BytesIO(data))).convert('RGB')
        image.thumbnail((side, side), Image.LANCZOS)
        out = io.BytesIO()
        image.save(out, 'JPEG', quality=90, subsampling=0)
        data = out.getvalue()
        cache.parent.mkdir(parents=True, exist_ok=True)
        store.write_atomic(cache, data)
    return Image.open(io.BytesIO(data)).convert('RGB')


def _font(path: str, size: int):
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def _label(item: dict) -> str:
    """What the sheet says under a picture: where it is from, where in its document, how many pixels it has."""
    parts = [item.get('site') or '', item.get('where') or '', f"{item.get('width')}×{item.get('height')}"]
    if max(item.get('width') or 0, item.get('height') or 0) < 600:
        parts.append('small')
    return ' · '.join(part for part in parts if part)


def _fitted(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + '…', font=font) > width:
        text = text[:-1]
    return text + '…'


def _draw_sheet(tiles: list[tuple[dict, Image.Image]], width: int = SHEET_WIDTH) -> bytes:
    """The numbered sheet the model chooses from. Each picture as large as the sheet allows (two or three to a row),
    never enlarged past its own size (a small picture looks small: it would look so in the answer); under it a strip
    with its number, where it is from and its size. A number painted on the picture hid what was under it."""
    count = len(tiles)
    columns = 1 if count == 1 else 2 if count <= 4 else 3
    gap, strip = 18, 54
    cell = (width - gap * (columns + 1)) // columns
    cell_height = round(cell * (0.62 if columns == 1 else 0.75))
    rows = -(-count // columns)
    sheet = Image.new('RGB', (width, gap + rows * (cell_height + strip + gap)), (28, 30, 36))
    draw = ImageDraw.Draw(sheet)
    number_font, label_font = _font(FONT, 30), _font(FONT_REGULAR, 25)
    for slot, (item, image) in enumerate(tiles):
        x = gap + (slot % columns) * (cell + gap)
        y = gap + (slot // columns) * (cell_height + strip + gap)
        draw.rectangle((x, y, x + cell - 1, y + cell_height - 1), fill=(42, 45, 53))
        picture = image.copy()
        picture.thumbnail((cell, cell_height), Image.LANCZOS)
        sheet.paste(picture, (x + (cell - picture.width) // 2, y + (cell_height - picture.height) // 2))
        top = y + cell_height + 9
        badge = str(item['n'])
        badge_width = max(46, round(draw.textlength(badge, font=number_font)) + 22)
        draw.rounded_rectangle((x, top, x + badge_width, top + 38), 9, fill=(239, 68, 68))
        draw.text((x + badge_width / 2, top + 19), badge, font=number_font, fill='white', anchor='mm')
        draw.text((x + badge_width + 12, top + 19), _fitted(draw, _label(item), label_font, cell - badge_width - 14),
                  font=label_font, fill=(226, 228, 233), anchor='lm')
    out = io.BytesIO()
    sheet.save(out, 'JPEG', quality=90, subsampling=0)
    return out.getvalue()


def sheet(results: list[dict], width: int = SHEET_WIDTH) -> tuple[bytes | None, str | None]:
    """Every picture figure_find found, numbered as in its list, on one sheet (at most SHEET_MOST): web and document
    pictures from what was downloaded, Commons ones from their 500 px renderings (at most COMMONS_PREVIEWS)."""
    tiles, note, asked = [], None, 0
    for item in results[:SHEET_MOST]:
        if item.get('_tile') is not None:
            tiles.append((item, item['_tile']))
            continue
        if note and 'limiting' in note:
            continue
        if asked >= COMMONS_PREVIEWS:
            note = note or f'Pictures from {item["n"]} on are not on the sheet; the list describes them.'
            continue
        asked += 1
        try:
            image = _preview(item['url'])
        except FigureError as error:
            if error.status == 429:
                note = str(error)
            continue
        except Exception:
            continue
        tiles.append((item, image))
    if len(results) > SHEET_MOST and not note:
        note = f'The sheet shows the first {SHEET_MOST}; the others are described in the list.'
    if not tiles:
        return None, note
    return _draw_sheet(tiles, max(900, min(2400, int(width or SHEET_WIDTH)))), note


def choices(session: str, numbers) -> list[dict]:
    """Pictures this session's finds showed, by number, as files a picker can draw for the user: what the find
    downloaded, or for a Commons picture (which a find only previews) its 500 px rendering, fetched now."""
    found = []
    for number in numbers:
        item = _picked(session, number)
        path = store.session_dir(session) / item['file'] if item.get('file') else None
        if not (path and path.is_file()):
            if item.get('kind') == 'document':
                raise FigureError(f"Picture {item.get('n')} came out of a document and is no longer kept here; run figure_find again.")
            path = store.session_dir(session) / 'found' / f"preview-{item['n']}.jpg"
            if not path.is_file():
                out = io.BytesIO()
                _preview(item['url']).save(out, 'JPEG', quality=90, subsampling=0)
                store.write_atomic(path, out.getvalue())
        found.append({'n': item['n'], 'path': str(path), 'title': item.get('title') or '', 'label': _label(item)})
    return found

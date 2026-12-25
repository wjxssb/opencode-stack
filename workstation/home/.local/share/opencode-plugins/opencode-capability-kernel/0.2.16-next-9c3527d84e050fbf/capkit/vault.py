"""A password or key that only its person knows and a capability needs again and again: kept in the system keyring.

The sandbox shows no keyring and no D-Bus. A capability that names what it keeps (permissions.secrets in capability.json,
which the user is asked about like network) is started by edge.py, outside its sandbox: that holds the keyring's side
of a nameless socket pair and answers for those names of that capability alone. Nothing else in the sandbox or outside can
ask there, and nothing is written to a file. Tests get an empty place of their own, which is forgotten with them.

In the capability:
    from capkit import vault
    vault.put("pin", typed)   # typed by the person on a page of the capability, never handed in as a tool's argument
    vault.get("pin")          # str, or None while there is none
    vault.drop("pin")
    vault.get("pin:R5CX12")   # the same, for one device or account: "pin" in permissions.secrets covers every "pin:…"
A value that was put or got, kept or not, is struck out of everything that leaves the sandbox: edge.py holds the other end of the capability's
output and of its log, so it does not matter who in there writes, in which language or in how many pieces. `Server` does the same for the files
it writes. What a program makes of the value (encoded, reversed, one digit at a time) nobody can know for it: that a program which has a secret
could pass it on in such a form is part of what the person is asked.

The one rule of what leaves (review 41b, finding 4; it replaces the rule of review 40b, which let a short value stand inside a longer run of
its kind, `123` in `01234`, and did not note a blank one at all):
- every nonempty value offered, kept or refused, whatever its length and whether or not it is all spaces and line breaks, is told to the edge
  before it is judged (`note`); from then on it never stands as itself in what leaves;
- in a text (a line of a log, a name, text or number of a message) it is struck out wherever it stands, inside a longer number too, as it is
  and as a reader reads it back (`scrub`, `scrub_text`): `01234` with `123` refused leaves as `0•••4`. A refused `1` takes every 1 out:
  the capability's to avoid by not offering one;
- each way out is one sequence, whatever pieces it is written in and by whom (`Guard`): what would stand there only across what went before
  (lines that are judged one at a time, a run of empty lines that is a refused "\n\n\n\n") is struck out in what has not gone yet. A log
  gives up its layout for that; the line breaks of a value made of line breaks are struck out of it;
- what is written is the authority (review 42b, findings 3 and 4): every text that goes out of a way out, whoever made it (the capability,
  or the edge: the protocol's version, the host's ids and progress tokens, the line break that ends a message, a notice), is looked at as the
  reader gets it, after what went before (`Guard._go`), and is not written while one of them stands in it as itself or as JSON or a URL
  writes it (`_hit`). Nothing is exempt because the edge wrote it or the host gave it: until 0.2.13 the protocol's words and the host's
  numbers went out as they were, so that a refused "2.0" left in every "jsonrpc":"2.0", and a PIN equal to the number of a request left in
  its answer;
- a message keeps its form, or does not go: it is written in the first of its forms (`renderings`: the same JSON with other spaces between
  its parts) in which none of them stands, its fields never struck out where the protocol reads them; where none would do (across its JSON,
  or in one of the protocol's words of the capability's choosing: a method, a key the host reads), it is withheld and that is said: an
  answer to the host becomes an error that says so, a request of the capability's own is answered so to the capability, anything else is
  named on the log (edge.py);
- where no message can be written at all, the capability is stopped and that is said (edge.sever): when what is offered stands in every
  form of every answer (`carried`: "2.0", "jsonrpc", "result", a line break, a letter of them...), or in the number of a request of the
  host, its answer cannot be written in any form. Such a value is refused as a secret (SECRET_IN_PROTOCOL; one kept before is not given,
  KEPT_IN_PROTOCOL), but it was offered all the same, and the capability has it: rather no answer than that one;
- bytes that a message carries (a picture, a sound, a file's blob, as base64) are looked through for every one of them, whatever its length,
  blank too, as UTF-8 and UTF-16 (`holds`), and the base64 itself as text: bytes that hold one are not handed out, and that is said in their
  place. A short one is in nearly every picture: a capability that offers one has its pictures withheld (review 42b, finding 4: a refused
  `123` was looked for only from 4 characters on, and left in ff 31 32 33 00).

The way to the keyring's side and back (finding 13): one JSON message a SOCK_SEQPACKET packet, whose length the kernel keeps and hands over
with it; a packet is at most MAX bytes, checked before it is sent, either way; a longer one that comes is seen as cut (MSG_TRUNC) and answered
as such; every question is answered or the socket is closed, and nobody waits longer than WAIT for an answer."""
import codecs
import json
import os
import re
import select
import socket
import threading
import time
from urllib.parse import quote

FD = "OPENCODE_CAP_VAULT_FD"
OF = re.compile(r"[a-z0-9_-]+:[A-Za-z0-9._:-]{1,64}")  # one of the named, for one device or account
LIMIT = 4096  # characters of one secret
LEAST = 4  # a new one shorter than this is not kept (it is struck out all the same, wherever it stands)
MAX = 65536  # bytes of one packet, either way: what a kernel up to 0.2.11 reads at once (each side of a version keeps its own client)
WAIT = 90.0  # seconds an answer may take: a locked keyring asks its person itself, for a minute (Keyring.patiently)
_lock = threading.Lock()
_said: set[str] = set()
_sock = None
_seq = 0


class VaultError(Exception):
    """The keyring cannot be used now (locked, or none here), the name is not one of permissions.secrets, or the value cannot be kept.
    `code` names which."""

    def __init__(self, message: str, code: str = "VAULT_ERROR"):
        super().__init__(message)
        self.code = code


def _socket():
    global _sock
    if _sock is None:
        if FD not in os.environ:
            raise VaultError("this capability names no secrets: list them in permissions.secrets of capability.json", "VAULT_NONE")
        fd = int(os.environ[FD])
        os.set_inheritable(fd, False)  # programs the capability starts do not get it
        _sock = socket.socket(fileno=fd)
    return _sock


def packet(message: dict) -> bytes:
    return json.dumps(message).encode()


def _ask(**message):
    """The answer to one question, within WAIT. An answer that comes late to a question given up on is known by its number and passed over."""
    global _seq
    with _lock:
        sock = _socket()
        _seq += 1
        message["seq"] = seq = _seq
        data = packet(message)
        if len(data) > MAX:
            raise VaultError(f"the question is longer than {MAX} bytes: it was not asked", "VAULT_PACKET_TOO_LONG")
        end = time.monotonic() + WAIT

        def ready(write=False):  # the socket stays as it is (blocking): a client of the capability's own may share it
            poll = select.poll()
            poll.register(sock, select.POLLOUT if write else select.POLLIN)
            if not poll.poll(max(0, int((end - time.monotonic()) * 1000))):
                raise TimeoutError
        try:
            ready(write=True)
            sock.send(data)
            while True:
                ready()
                data, _, flags, _ = sock.recvmsg(MAX + 1)
                if not data:
                    raise VaultError("the keyring's side is gone", "VAULT_GONE")
                if flags & socket.MSG_TRUNC or len(data) > MAX:
                    raise VaultError(f"the keyring's side answered with more than {MAX} bytes", "VAULT_UNREADABLE")
                try:
                    answer = json.loads(data)
                except ValueError:
                    raise VaultError("the keyring's side answered what cannot be read", "VAULT_UNREADABLE") from None
                if not isinstance(answer, dict):
                    raise VaultError("the keyring's side answered what cannot be read", "VAULT_UNREADABLE")
                if answer.get("seq", seq) == seq:  # one without a number: an edge up to 0.2.11, which answers in turn
                    break
        except TimeoutError:
            raise VaultError(f"the keyring's side did not answer within {WAIT:.0f} s", "VAULT_NO_ANSWER") from None
        except OSError as e:
            raise VaultError(f"the keyring's side cannot be reached: {type(e).__name__}", "VAULT_GONE") from None
    if "error" in answer:
        raise VaultError(str(answer["error"]), str(answer.get("code") or "VAULT_ERROR"))
    return answer.get("value")


def get(name: str) -> str | None:
    value = _ask(op="get", name=name)
    if isinstance(value, str):
        note(value)
    return value


def put(name: str, value: str) -> None:
    """Kept by name. Whatever is offered is told to the keyring's side before it is judged, which strikes it out of all that leaves from then on
    (review 39b, finding 5; review 40b, finding 6: `123` was refused and then left whole): the capability has it, and may say it while it says
    it was not kept. One too long to be asked about whole is told by a part of it (`piece`), which is enough: where the whole would stand, the
    part stands too and is struck out (review 40b, finding 13)."""
    if not isinstance(value, str):
        raise VaultError("a secret is a text", "SECRET_NOT_TEXT")
    told = piece(value)
    if told is not None:
        note(told)
    message = {"op": "put", "name": name, "value": value}
    if len(packet({**message, "seq": 0})) + 32 > MAX:
        if told is not None:
            _ask(op="said", value=told)
        why = fits(value) or ("SECRET_NAME_TOO_LONG", "the name is too long")
        raise VaultError(why[1], why[0])
    _ask(**message)


def drop(name: str) -> None:
    _ask(op="drop", name=name)


# ---------------------------------------------------------------------- what is struck out
def blank(value: str) -> bool:
    """No character but spaces and line breaks."""
    return not value or value.isspace()


def piece(value) -> str | None:
    """What of an offered value the edge is told: all of it; of one longer than LIMIT, LIMIT characters of it from its first that is not a
    space (where the whole stands this part stands too); None for one that is no text or is empty."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) <= LIMIT:
        return value
    start = len(value) - len(value.lstrip())
    return value[start:start + LIMIT] if start < len(value) else value[:LIMIT]


def note(value) -> bool:
    """From now on it never stands as itself in what leaves this process (and, at the edge, the sandbox): every nonempty text (see the top)."""
    if not isinstance(value, str) or not value:
        return False
    _said.add(value)
    return True


def fits(value) -> tuple[str, str] | None:
    """Why a value cannot be kept as a secret (a code and what to tell the person), or None."""
    if not isinstance(value, str):
        return "SECRET_NOT_TEXT", "a secret is a text"
    if blank(value):
        return "SECRET_BLANK", "a secret needs a character that is not a space or a line break"
    if carried(value):
        return "SECRET_IN_PROTOCOL", ("a secret cannot be a part of what every message of the protocol carries (its words, its version, a line break): "
                                      "nothing could go out without it, so the capability is stopped; choose another")
    if len(value) < LEAST:
        return "SECRET_TOO_SHORT", f"a secret is a text of {LEAST} to {LIMIT} characters: this one is too short"
    if len(value) > LIMIT:
        return "SECRET_TOO_LONG", f"a secret is a text of {LEAST} to {LIMIT} characters: this one is too long"
    if "\n" in value and not any(len(part) >= LEAST for part in value.split("\n")):
        return "SECRET_SHORT_LINES", f"a secret with line breaks needs a line of at least {LEAST} characters"
    return None


def forms(value: str) -> set[str]:
    """It as it is, and as JSON and a URL write it: what a reader of what leaves reads back as it."""
    out = {value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]}
    try:
        out |= {quote(value), quote(value, safe="")}
    except UnicodeEncodeError:  # a lone surrogate: no URL writes it
        pass
    return {f for f in out if f}


def _anchored(value: str) -> dict[str, int]:
    """For text that goes out by lines: the lines of a value that holds a line break, each where it must stand for the value to be whole
    across lines judged one at a time. Its lines of LEAST or more are struck out wherever they stand. Blank lines are passed over: one line
    of it that is not blank, struck out, is enough to keep it from standing whole (and Guard sees to the rest)."""
    out, parts = {}, value.split("\n")
    for i, part in enumerate(parts):
        if blank(part):
            continue
        if len(part) >= LEAST:
            out[re.escape(part)] = len(part)
        else:
            out[("^" if i else "") + re.escape(part) + ("$" if i < len(parts) - 1 else "")] = len(part)
    return out


_compiled = (None, None, None, (), False)  # what it was made for, and the expressions: replaced whole, never changed in place (threads read it)


def _rules(lines: bool):
    """One expression for all of them, the longest first; with `lines`, for a text whose start and end are those of its lines."""
    return _made()[2 if lines else 1]


def _made():
    global _compiled
    said = frozenset(_said)  # taken whole at once: the edge's keyring thread adds while others read
    made = _compiled
    if made[0] != said:
        whole = {re.escape(form): len(form) for value in said for form in forms(value)}
        by_lines = dict(whole)
        for value in said:
            if "\n" in value:
                by_lines.update(_anchored(value))
        make = lambda alts: re.compile("|".join(sorted(alts, key=lambda a: -alts[a])), re.M) if alts else None  # noqa: E731
        written = tuple(sorted({form for value in said for form in forms(value)}, key=len, reverse=True))
        made = _compiled = (said, make(whole), make(by_lines), written, any(carried(v) for v in said))
    return made


def shows(text: str) -> bool:
    """Whether one of them stands in the text as itself, or as JSON or a URL writes it (forms)."""
    return bool(_said) and _hit(text, 0) is not None


def exposed(text: str) -> bool:
    """Whether one of them stands in the text as itself."""
    return any(v in text for v in tuple(_said))


def scrub(text: str, lines: bool = False) -> str:
    """The text without any secret this process has handled. Rather a number too many struck out (one sees that it was) than a secret left in.
    `lines`: the text is a line (or lines) of a stream, so that its start and end are those of lines (see the top)."""
    rules = _rules(lines) if _said else None
    return rules.sub("•••", text) if rules else text


LITERAL = re.compile(r'"((?:[^"\\\n]|\\.){1,4096})"')
ESCAPED = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|[0-7]{3}|U[0-9a-fA-F]{8})|%[0-9a-fA-F]{2}|&#?\w{1,8};")


def readings(text: str, depth: int = 2) -> set[str]:
    """What a text says when what is written in it with escapes is read: JSON strings, \\u and \\x escapes, %xx, &…;. Twice over."""
    import html
    from urllib.parse import unquote
    out, todo = set(), [text]
    for _ in range(depth):
        nxt = []
        for s in todo:
            if not ESCAPED.search(s) and "\\" not in s:
                continue
            for m in LITERAL.finditer(s):
                try:
                    nxt.append(json.loads(f'"{m.group(1)}"'))
                except ValueError:
                    pass
            try:
                nxt.append(codecs.decode(s.encode("utf-8", "surrogateescape"), "unicode_escape"))
            except (UnicodeDecodeError, ValueError):
                pass
            nxt += [unquote(s), html.unescape(s)]
        todo = [s for s in nxt if s not in out and s != text]
        out.update(todo)
    return out


def reach() -> int:
    """How long any of them can be, written any way scrub_text reads (an escape is at most 12 characters a character, twice over)."""
    return max((12 * len(v) + 16 for v in tuple(_said)), default=0)


def scrub_text(text: str, lines: bool = False) -> str:
    """A text that leaves: struck out where one stands as it is; withheld whole where one stands written another way, which a reader would read
    back (2026-12-14, sixth review: "\\u0061bc123" in a log is the secret abc123)."""
    if not _said:
        return text
    plain = scrub(text, lines)
    if any(scrub(s, lines) != s for s in readings(plain)):
        return notice()
    return plain


WITHHELD = "[withheld: it held one of the secrets this capability keeps, or it could not be read to tell]"


def holds(b64: str) -> bool:
    """Whether bytes given as base64 hold a secret: bytes that are text are read as text; all bytes are looked through for every one of them as
    it is, in UTF-8 or UTF-16, whatever its length and blank too (vault, at the top: review 42b, finding 4). The base64 itself, as text, is
    looked at where it is written (Guard). Bytes that cannot be read count as holding one."""
    import base64
    import binascii
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return True
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None and scrub_text(text) != text:
        return True
    return any(form in data for value in tuple(_said) for form in _encoded(value))


def _encoded(value: str) -> tuple[bytes, ...]:
    return tuple(value.encode(code, "surrogatepass") for code in ("utf-8", "utf-16-le", "utf-16-be"))


def _carried_bytes(x):
    """Every run of bytes (base64) anywhere in a message: what holds() looks through."""
    if isinstance(x, dict):
        yield from _binary(x)
        for v in x.values():
            yield from _carried_bytes(v)
    elif isinstance(x, list):
        for v in x:
            yield from _carried_bytes(v)


def _binary(x: dict) -> list[str]:
    """The bytes (base64) a part of a message carries: a picture's or a sound's data, a file's blob."""
    resource = x.get("resource") if isinstance(x.get("resource"), dict) else x
    return [p for p in (x.get("data") if x.get("type") in ("image", "audio") else None, resource.get("blob")) if isinstance(p, str)]


COMPACT = (",", ":")


def notice() -> str:
    """What says that something was withheld, in words that hold none of them."""
    return next((t for t in (WITHHELD, "withheld", "•••") if not shows(t)), "")


# The forms in which a message may be written: the same JSON, with other spaces between its parts and around it (a reader of the protocol
# reads them all as the same message: one a line, whitespace between the tokens). The first is how the edge writes when nothing is in the way.
SHAPES = tuple((pad, seps) for seps in ((",", ":"), (", ", ": "), (" ,", " :"), (" , ", " : ")) for pad in ("", " "))


def renderings(x):
    """A message, written in each of its forms in turn (SHAPES), each with the line break that ends it."""
    for pad, seps in SHAPES:
        yield pad + json.dumps(x, ensure_ascii=False, separators=seps) + pad + "\n"


def carried(value) -> bool:
    """Whether the protocol itself carries it: it stands in every form of an answer the edge can write (a result, or the error that says what
    was withheld), whatever the host's number. Such a value can never be kept out of what leaves while anything is said (vault, at the top)."""
    if not isinstance(value, str) or not value:
        return False
    fs = forms(value)
    seen = lambda text: any(f in text for f in fs)  # noqa: E731
    id_ = next((i for i in range(10) if not seen(str(i))), 0)
    words = next((t for t in (WITHHELD, "withheld", "•••") if not seen(t)), "")
    return any(all(seen(r) for r in renderings({"jsonrpc": "2.0", "id": id_, **kind}))
               for kind in ({"result": {}}, {"error": {"code": -32000, "message": words}}))


def bound() -> bool:
    """Whether one of them is carried by the protocol itself (carried): then nothing can be written at all."""
    return _made()[4] if _said else False


def clean(x):
    """The same data without them: in its texts, its names, and where one is given as a number. Bytes that hold one are not handed out."""
    if not _said:
        return x
    if isinstance(x, dict):
        bytes_ = _binary(x)
        if any(holds(p) or shows(p) for p in bytes_):
            return {"type": "text", "text": notice()}
        return {clean(k) if isinstance(k, str) else k: v if isinstance(v, str) and v in bytes_ else clean(v) for k, v in x.items()}
    if x is True or x is False or x is None:
        return x
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if type(x) in (int, float):
        return "•••" if scrub(repr(x)) != repr(x) or any(v.isdecimal() and int(v) == x for v in tuple(_said)) else x
    return scrub_text(x) if isinstance(x, str) else x


LINE = 1 << 16  # a line of a log longer than this goes out in parts


class Stream:
    """Every way out of a capability that keeps secrets is one of these: its answers and its log at the edge (edge.py), a server's own
    stream in the sandbox (Log). What comes in pieces of any size goes out by lines, each judged whole when it has ended and passed on at once:
    nothing waits for the next line (2026-12-15, ninth review, finding 6), and a line's start and end are those of a line, so that a secret
    over a line break is struck out by its lines (`_anchored`) wherever the pieces were cut.

    emit: where what may go goes (a text): for a log, a Guard's put. judge: what a whole line, without its line break, goes out as (default: a
    line of a log); None when it has seen to the line itself (edge.py: a message withheld, a line that is no message).
    frame: for messages, the most bytes of one; a longer one is not passed on and `overlong` is called. Without a frame (a log) a line
    longer than LINE goes out in parts: what lies around each cut, as far as one of the secrets can reach written any way, is looked at as
    one text and stays back until the next part has come (2026-12-14, seventh review, finding 4)."""

    def __init__(self, emit, judge=None, frame=None, overlong=None):
        self.emit, self.frame, self.overlong = emit, frame, overlong
        self.judge = judge or (lambda line: scrub_text(line, lines=True))
        self.decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")
        self.held, self.size, self.bytes, self.stopped = [], 0, 0, False

    def feed(self, data) -> bool:
        """False once it has stopped (a message longer than its frame)."""
        if self.stopped:
            return False
        if isinstance(data, bytes):
            nl = data.rfind(b"\n")
            self.bytes = len(data) - nl - 1 if nl >= 0 else self.bytes + len(data)
            if self.frame is not None and self.bytes > self.frame:
                self.stopped, self.held, self.size = True, [], 0
                self.overlong()
                return False
            text = self.decoder.decode(data)
        else:
            text = data
        if not _said and self.frame is None:  # a log with nothing to strike out: as it comes, with what waited (messages go whole: judge)
            if self.held or text:
                self.emit("".join(self.held) + text)
            self.held, self.size = [], 0
            return True
        if "\n" in text:
            lines = text.split("\n")
            lines[0] = "".join(self.held) + lines[0]
            rest = lines.pop()
            self.held, self.size = ([rest] if rest else []), len(rest)
            for line in lines:
                said = self.judge(line)
                if said is not None:
                    self.emit(said + "\n")
        elif text:
            self.held.append(text)
            self.size += len(text)
        if self.frame is None:
            self._parts()
        return True

    def _parts(self) -> None:
        span = reach()
        if self.size < LINE + 2 * span:
            return
        held = "".join(self.held)
        while len(held) >= LINE + 2 * span:
            cut = len(held) - 2 * span  # what may still be the start of one stays back, with as much before it
            if scrub_text(held[cut - span:]) != held[cut - span:]:
                self.emit(notice() + " ")  # one stands across the cut, written some way: all of it so far is held back
                cut = len(held)
            else:
                self.emit(scrub_text(held[:cut], lines=True))
            held = held[cut:]
        self.held, self.size = ([held] if held else []), len(held)

    def end(self) -> None:
        """The rest, when nothing more comes."""
        rest = "".join(self.held) + (self.decoder.decode(b"", True) if not self.stopped else "")
        self.held, self.size = [], 0
        if rest and not self.stopped:
            said = self.judge(rest) if _said or self.frame is not None else rest
            if said is not None:
                self.emit(said)


class Guard:
    """One way out, as its reader gets it, and the one authority on what is written there: all that is written to it, by any writer, in any
    pieces, is one sequence, and nothing is written in which one of them would stand, as itself or as JSON or a URL writes it, alone or with
    what went before (`_go`; review 41b, finding 4: a refused "\\n\\n\\n\\n" left as four empty lines, each clean on its own; review 42b,
    finding 3: what the edge wrote of its own, "jsonrpc":"2.0" and the host's numbers, was written as it was).
    `put`: a text, struck out where it would make one whole with what went before (`unseen`).
    `frame`: a message, in the first of its forms that may go (renderings), with none of them in the bytes it carries; False when none may,
    and then nothing was written: the message is the caller's to withhold. Its fields are never struck out where the protocol reads them.
    `verbatim`: a text as it is, while there is nothing to strike out. `close`: nothing more goes (edge.sever)."""

    def __init__(self, write):
        self.write, self.tail, self.lock, self.closed = write, "", threading.Lock(), False

    def put(self, text: str) -> None:
        with self.lock:
            for _ in range(4):  # one noted while it was struck out is struck out too
                if self._go(unseen(self.tail, text)):
                    return

    def frame(self, x) -> bool:
        with self.lock:
            if self.closed or _said and any(holds(p) for p in _carried_bytes(x)):
                return False
            return any(self._go(text) for text in renderings(x))

    def verbatim(self, text: str) -> bool:
        with self.lock:
            return not _said and self._go(text)

    def close(self) -> None:
        with self.lock:
            self.closed = True

    def _go(self, text: str) -> bool:
        if self.closed:
            return False
        if not text:
            return True
        if _said and _hit(self.tail + text, len(self.tail)) is not None:
            return False
        self.write(text)
        keep = max([LIMIT * 12, *map(len, _made()[3])]) - 1  # as far back as one can reach, written any way (and one noted later)
        self.tail = text[-keep:] if len(text) >= keep else (self.tail + text)[-keep:]
        return True


def _hit(s: str, after: int) -> tuple[int, int] | None:
    """The first place where one of them stands whole in `s`, as itself or as JSON or a URL writes it (forms), and ends past `after`; of two
    that start there, the longer."""
    best = None
    for form in _made()[3]:
        i = s.find(form, max(0, after - len(form) + 1))
        if i >= 0 and (best is None or i < best[0] or i == best[0] and i + len(form) > best[1]):
            best = (i, i + len(form))
    return best


def unseen(tail: str, text: str) -> str:
    """`text` such that, written after `tail`, none of them stands whole where it was not before: what of one lies in `text` is struck out,
    and a line break it ends with is kept where it is not all of it (a log keeps its lines where it can). A value the strokes themselves make
    again ("•") leaves nothing of the text but a stroke, or nothing."""
    if not _said or not text:
        return text
    for _ in range(64):
        hit = _hit(tail + text, len(tail))
        if hit is None:
            return text
        a, b = max(hit[0], len(tail)) - len(tail), hit[1] - len(tail)
        text = text[:a] + "•••" + ("\n" if b - a > 1 and text[b - 1] == "\n" else "") + text[b:]
    return next((t for t in ("•••\n" if text.endswith("\n") else "•••", "") if _hit(tail + t, len(tail)) is None), "")


class Log:
    """A stream that strikes them out: a server's stderr and stdout in the sandbox, by lines (Stream)."""

    def __init__(self, stream):
        self.stream, self.lock = stream, threading.Lock()
        self.lines = Stream(Guard(stream.write).put)

    def write(self, text):
        with self.lock:
            self.lines.feed(text)
        return len(text)

    def flush(self):
        with self.lock:
            self.stream.flush()

    def close(self):
        with self.lock:
            self.lines.end()
            self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


# ---------------------------------------------------------------------- outside the sandbox
class Memory(dict):
    def put(self, name, value):
        self[name] = value

    def drop(self, name):
        self.pop(name, None)


class Keyring:
    """The Secret Service of the user's login, through libsecret. A locked one asks its person itself, for a minute."""

    def __init__(self, capability, registry):
        import gi
        gi.require_version("Secret", "1")
        from gi.repository import Gio, GLib, Secret
        self.S, self.Gio, self.GLib = Secret, Gio, GLib
        kind = Secret.SchemaAttributeType.STRING
        self.schema = Secret.Schema.new("ai.opencode.Capability", Secret.SchemaFlags.NONE, {"capability": kind, "registry": kind, "name": kind})
        self.of = lambda name: {"capability": capability, "registry": registry, "name": name}
        self.label = lambda name: f"OpenCode: {name} of {capability}"

    def patiently(self, call, *given):
        """The call, given up after a minute. Its timer ends with it: left to run out, the timers of a page that asked every second filled the
        unit's 64 tasks, and the capability died of "can't start new thread" again and again (2026-12-14)."""
        c = self.Gio.Cancellable()
        timer = threading.Timer(60, c.cancel)
        timer.daemon = True
        timer.start()
        try:
            return call(*given, c)
        finally:
            timer.cancel()
            timer.join()

    def get(self, name):
        return self.patiently(self.S.password_lookup_sync, self.schema, self.of(name))

    def put(self, name, value):
        if not self.patiently(self.S.password_store_sync, self.schema, self.of(name), self.S.COLLECTION_DEFAULT, self.label(name), value):
            raise RuntimeError("the keyring did not take it")

    def drop(self, name):
        self.patiently(self.S.password_clear_sync, self.schema, self.of(name))


def answer(store, names, message):
    name, op = message.get("name"), message.get("op")
    if name not in names and not (OF.fullmatch(str(name)) and name.split(":")[0] in names):
        return {"error": f"{name!r} is not in permissions.secrets ({', '.join(names)})", "code": "SECRET_NOT_NAMED"}
    try:
        if op == "get":
            # One kept before the rule (shorter than LEAST, or of short lines) is given too: it is struck out of all it says (see the top)
            # (2026-12-14, fifth review: refusing it left the person with a PIN they could not type in again). A blank one cannot be struck
            # out (review 40b, finding 6): it is not given, and the person is asked for a new one.
            value = store().get(name)
            if isinstance(value, str) and value and blank(value):
                return {"error": f"what is kept as {name!r} has no character but spaces and line breaks: it cannot be struck out of what "
                        "leaves, so it is not given; put a new one", "code": "KEPT_BLANK"}
            if carried(value):  # given, nothing could go out any more (vault, at the top)
                return {"error": f"what is kept as {name!r} is a part of what every message of the protocol carries: it cannot be kept out of "
                        "what leaves, so it is not given; put a new one", "code": "KEPT_IN_PROTOCOL"}
            return {"value": value}
        if op not in ("put", "drop"):
            return {"error": f"unknown request {op!r}", "code": "VAULT_UNKNOWN_REQUEST"}
        if op == "put" and fits(message.get("value")):  # whoever asks: a version keeps its own client
            code, why = fits(message.get("value"))
            return {"error": why, "code": code}
        store().put(name, message["value"]) if op == "put" else store().drop(name)
        return {"value": None}
    except Exception as e:  # noqa: BLE001 - said to the capability, without the value
        return {"error": f"the system keyring cannot be used now: {type(e).__name__}: {str(e)[:200]}", "code": "KEYRING_UNAVAILABLE"}


VALUE = re.compile(rb'"value"\s*:\s*"')


def _salvaged(data: bytes) -> str | None:
    """The start of the value in a question that was cut (a client up to 0.2.11 sends any length): enough of it to strike out the whole."""
    m = VALUE.search(data)
    if not m:
        return None
    rest = data[m.end():].decode("utf-8", "ignore")
    try:
        return json.JSONDecoder().raw_decode('"' + rest)[0]
    except ValueError:
        pass
    for cut in range(len(rest), max(-1, len(rest) - 16), -1):  # cut inside an escape: back to where one begins
        try:
            return json.loads('"' + rest[:cut] + '"')
        except ValueError:
            continue
    return None


def heard(data: bytes, flags: int, store, names) -> dict:
    """The answer to one packet that came to the keyring's side. Every value offered is noted before anything is judged (review 40b, finding 6),
    of a question too long to have come whole as far as it came (finding 13)."""
    if flags & socket.MSG_TRUNC or len(data) > MAX:
        cut = _salvaged(data[:MAX])
        if cut is not None:
            note(piece(cut) or "")
        return {"error": f"the question was longer than {MAX} bytes: a secret is a text of {LEAST} to {LIMIT} characters", "code": "VAULT_PACKET_TOO_LONG"}
    try:
        asked = json.loads(data)
    except ValueError:
        return {"error": "the question cannot be read", "code": "VAULT_UNREADABLE"}
    if not isinstance(asked, dict):
        return {"error": "the question cannot be read", "code": "VAULT_UNREADABLE"}
    told = piece(asked.get("value"))
    if told is not None:
        note(told)
    if asked.get("op") == "said":
        said = {"value": None}
    else:
        said = answer(store, names, asked)
    if isinstance(said.get("value"), str):  # known here before the capability has it
        note(said["value"])
    if "seq" in asked:
        said["seq"] = asked["seq"]
    return said


def reply(said: dict) -> bytes:
    """The packet of an answer, never longer than MAX: what the other side can read whole."""
    data = packet(said)
    if len(data) <= MAX:
        return data
    return packet({k: v for k, v in {"error": f"what is kept is longer than the {MAX} bytes an answer can carry: put a new one", "code": "KEPT_TOO_LONG",
                                     "seq": said.get("seq")}.items() if v is not None})

#!/usr/bin/env python3
"""The sandbox's edge for a capability that keeps secrets: what it answers passes here, outside its sandbox.

    edge.py [--carry <fd,fd>] --secrets <capability> <registry> <name,name> keyring|memory -- program…

--carry: descriptors the fence hands the sandbox's start through the edge (viewfs.viewed: what bwrap binds by its descriptor, and the way
`viewfs.enter` hands back a view it mounts in the sandbox's own namespaces): given to the program, and closed here once it started. Each is
closed before the capability runs (bwrap closes what it binds; enter what it sends): none reaches it (review 44b, finding 8: the edge passed
only its own, and a view the host could not mount never started a capability that keeps secrets).

It holds the keyring's side of capkit.vault. A value that went through, kept or not, is struck out of every line that leaves, whoever in there
wrote it, and a picture, a sound or a file that holds it is not handed out (2026-12-14, fourth review: an image's bytes were passed as they were).
Its answers and its log go through one filter (vault.Stream) into one sequence each (vault.Guard), under one rule of what leaves (vault, at
the top): no value offered, kept or refused, short or blank, stands there as itself, in what the capability wrote or in what the edge wrote
of its own (the protocol's words, the host's numbers); what is written is the authority (vault.Guard). A message that cannot keep its form
without one is withheld, and that is said; where nothing can be written without one, the capability is stopped, and that is said (sever).
What a program makes of a value (encoded, compressed, split) cannot be told from what it is: the person is told so when they are asked.

What a version runs cannot change under a call: it runs copies (closure.py). (Until 0.2.4 this edge compared them while calls ran.)"""
import json
import os
import socket
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from capkit import vault  # noqa: E402

out_lock = threading.Lock()


def say(out, text: str) -> None:
    """Nobody may be reading any more; the capability does not stop for that."""
    try:
        with out_lock:
            out.write(text.encode(errors="surrogateescape"))
            out.flush()
    except OSError:
        pass


# The two ways out, each one sequence under the one rule (vault, at the top; vault.Guard): what the host reads (messages, and lines that are
# none) and the log. Every byte that leaves the edge goes through one of them.
OUT = vault.Guard(lambda text: say(sys.stdout.buffer, text))
ERR = vault.Guard(lambda text: say(sys.stderr.buffer, text))
TO_CAPABILITY = {"sink": None, "lock": threading.Lock()}  # the capability's stdin: what the host asks, and what the edge answers it itself


HOST = {"ids": set(), "tokens": set(), "open": set()}  # the numbers the host gave: what it asked under, the progress it asked to hear of;
# open: what it asked and has had no answer to yet
STOPPED = threading.Event()  # the capability was stopped by the edge: what the host asks is answered here
SEVERED = threading.Event()  # nothing could be written any more without one of the secrets: nothing more is (sever)
SEVER = 65  # the edge's status when it stopped the capability so
CHILD = {"p": None, "lock": threading.Lock()}


def requests(source, sink) -> None:
    """What the host asks, on to the capability: the numbers it gives are noted, so that only those go back as they are (cleaned)."""
    try:
        for raw in iter(source.readline, b""):
            try:
                m = json.loads(raw)
            except ValueError:
                m = None
            for x in (m if isinstance(m, list) else [m]):
                if isinstance(x, dict):
                    if "method" in x and "id" in x:
                        HOST["ids"].add(json.dumps(x["id"]))
                        HOST["open"].add(json.dumps(x["id"]))
                        if STOPPED.is_set():
                            ended(x["id"])
                        else:
                            speakable()
                    token = ((x.get("params") or {}).get("_meta") or {}).get("progressToken") if isinstance(x.get("params"), dict) and isinstance(x["params"].get("_meta"), dict) else None
                    if token is not None:
                        HOST["tokens"].add(json.dumps(token))
            with TO_CAPABILITY["lock"]:
                sink.write(raw)
                sink.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            sink.close()
        except OSError:
            pass


FRAME = 64 << 20  # the longest message passed on: a longer one ends the capability
LINE = vault.LINE  # a log line longer than this goes out in parts


def error(id_, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": -32000, "message": message}}


def ended(id_, why=f"it wrote a message longer than {FRAME >> 20} MB") -> bool:
    """An error to a request of the host, that the capability was stopped; in fewer words where those would carry one of the secrets; nothing
    where its own number does (then the host learns it when the edge has ended)."""
    HOST["open"].discard(json.dumps(id_))
    return OUT.frame(error(id_, f"the capability was stopped: {why}")) or OUT.frame(error(id_, vault.notice()))


def sever(why: str) -> None:
    """Nothing can be written any more without one of the secrets (vault, at the top): every request of the host that is still open and can
    be answered is answered with an error that says so, nothing more goes to the host, the log says why, and the capability is stopped; the
    edge ends with SEVER. Rather no answer than one that carries it (review 42b, finding 3: "jsonrpc":"2.0" left with a refused "2.0")."""
    with CHILD["lock"]:
        if SEVERED.is_set():
            return
        SEVERED.set()
        STOPPED.set()
    for id_ in list(HOST["open"]):
        ended(json.loads(id_), why)
    OUT.close()
    ERR.put(f"edge.py: the capability was stopped: {why}\n")
    if CHILD["p"] is not None:
        try:
            CHILD["p"].kill()
        except OSError:
            pass


def speakable() -> None:
    """Whether the edge can still answer: not when one of the secrets is carried by every message of the protocol (vault.carried), nor when
    it stands in the number of a request of the host, which its answer must carry. Asked whenever a value is noted or the host asks."""
    if vault.bound():
        sever("it was given, as a secret, a text that every message of the protocol carries (its words, its version, a line break): nothing "
              "it says could go out without it. Start it again, and give it a secret that is no part of the protocol")
    elif any(vault.shows(json.dumps(json.loads(i), ensure_ascii=False)) for i in list(HOST["open"])):
        sever("one of the secrets it was given stands in the number of a request of the host, which the answer must carry: it cannot be "
              "answered without it. Start it again")


def stop(child) -> None:
    """A capability that writes a message longer than FRAME is stopped, at once, and every request of the host that has no answer gets an
    error: nothing waits for its end, and none is left unanswered whatever the message held (2026-12-15, review 39b, finding 8: it was read
    past up to its line break, which may never come, and only the request whose id stood in its first 4 KB was answered)."""
    STOPPED.set()
    for id_ in list(HOST["open"]):
        ended(json.loads(id_))
    if child is not None:  # its program is killed; the edge ends when it has ended (main)
        try:
            child.kill()
        except OSError:
            pass


def through(source, stream) -> None:
    """All that comes from one of the capability's outputs, through the one filter of every way out (vault.Stream)."""
    try:
        while part := os.read(source.fileno(), 65536):
            if not stream.feed(part):
                return
    except OSError:
        pass
    stream.end()


def messages(source, out, child=None) -> None:
    """The capability's answers, one a line, each passed on as soon as it has come and judged by itself. A message keeps its form and its id;
    what is in it is cleaned. One longer than FRAME stops the capability (stop)."""
    def overlong():
        ERR.put(f"edge.py: the capability wrote a message longer than {FRAME >> 20} MB: it was stopped, and what was asked of it answered as an error\n")
        stop(child)
    through(source, vault.Stream(OUT.put, judge=_message, frame=FRAME, overlong=overlong))


def log(source, out) -> None:
    """What it writes to its log, cleaned line by line, each line as soon as it has come (vault.Stream: the same filter as its answers), into
    the one sequence of the log (ERR)."""
    through(source, vault.Stream(ERR.put))


KNOWN = {"notifications/progress", "notifications/message", "notifications/cancelled", "notifications/resources/updated",
         "notifications/resources/list_changed", "notifications/tools/list_changed", "notifications/prompts/list_changed", "ping",
         "sampling/createMessage", "roots/list", "elicitation/create"}  # what a message of the protocol is: says nothing of a secret


def _message(line: str) -> None:
    """One line of its answers, without its line break, written to the host here (OUT): as it is while there is nothing to strike out;
    otherwise a message is cleaned as what it is, never by how it looks ("d\\u0061ta" is "data", 2026-12-14, fifth review), and goes out as
    JSON the edge writes, in a form in which none of the secrets stands (OUT.frame); one that cannot is withheld (withheld). A line that is no
    message goes on as a line of text, in the one sequence of what the host reads (OUT.put)."""
    if SEVERED.is_set():
        return None
    if OUT.verbatim(line + "\n"):
        try:  # what it answered is answered: not again when the capability is stopped
            m = json.loads(line)
        except ValueError:
            return None
        for x in (m if isinstance(m, list) else [m]):
            answered(x)
        return None
    try:
        m = json.loads(line)
    except ValueError:
        m = None
    if isinstance(m, dict):
        send(m)
    elif isinstance(m, list):  # a batch: as one, or else each of it by itself
        outs = [cleaned(x) if isinstance(x, dict) else vault.clean(x) for x in m]
        if outs and all(o is not None for o in outs) and OUT.frame(outs):
            for x in m:
                answered(x)
        else:
            for x in m:
                if isinstance(x, dict):
                    send(x)
                else:
                    ERR.put("edge.py: a part of a batch of the capability that is no message was not passed on\n")
    else:
        OUT.put(vault.scrub_text(line, lines=True) + "\n")
    return None


def answers(m) -> bool:
    """Whether it is an answer to a request of the host."""
    return isinstance(m, dict) and "id" in m and ("result" in m or "error" in m) and json.dumps(m["id"]) in HOST["ids"]


def answered(m) -> None:
    if answers(m):
        HOST["open"].discard(json.dumps(m["id"]))


def send(m: dict) -> None:
    """One message of the capability to the host: cleaned, and written in a form that may go (OUT.frame), or withheld."""
    out = cleaned(m)
    if out is not None and OUT.frame(out):
        answered(m)
    else:
        withheld(m)


def cleaned(m: dict) -> dict | None:
    """All of a message is cleaned, its numbers too; None when it cannot go out in its form (vault, at the top). What is not struck out, because
    the protocol reads it as it is, is the edge's own: the protocol's version, the same in every message; the id of what the host asked (an
    answer, or the request a cancellation names) and the progress token it asked under (2026-12-14, sixth review: a token the capability
    chose carried a secret out, put back after cleaning); and the name of one of the protocol's methods in which none of the secrets stands.
    None of these is exempt from what is written (OUT.frame: review 42b, finding 3): a message in which one would stand does not go. A method
    that one stands in is the capability's choice, and the message is withheld: struck out, it would be no message of the protocol."""
    owned = {"jsonrpc": "2.0"} if m.get("jsonrpc") == "2.0" else {}
    if m.get("method") in KNOWN and not vault.exposed('"method":' + json.dumps(m["method"])):
        owned["method"] = m["method"]
    answer = "id" in m and ("result" in m or "error" in m) and json.dumps(m["id"]) in HOST["ids"]
    if answer:
        owned["id"] = m["id"]
    content = {k: v for k, v in m.items() if k not in owned}
    params, given = m.get("params"), {}
    if isinstance(params, dict):
        if "progressToken" in params and json.dumps(params["progressToken"]) in HOST["tokens"]:
            given["progressToken"] = params["progressToken"]
        if "requestId" in params and json.dumps(params["requestId"]) in HOST["ids"]:
            given["requestId"] = params["requestId"]
        if given:
            content["params"] = {k: v for k, v in params.items() if k not in given}
    out = {vault.clean(k) if isinstance(k, str) else k: vault.clean(v) for k, v in content.items()}
    if "method" in m and "method" not in owned and out.get("method") != m["method"]:
        return None
    if given and isinstance(out.get("params"), dict):
        out["params"].update(given)
    return {**owned, **out}


def withheld(m: dict) -> None:
    """A message that cannot go out in its form, and says so: an answer to the host becomes an error to its request; a request of the
    capability's own is answered so to the capability; anything else is named on the log. Nothing of what it held goes with it."""
    said = vault.notice()
    if answers(m):
        HOST["open"].discard(json.dumps(m["id"]))
        if not OUT.frame(error(m["id"], said)):
            sever("its answer to a request of the host could not be written in any form without one of the secrets it was given")
        return None
    if "method" in m and "id" in m and TO_CAPABILITY["sink"] is not None:
        try:
            with TO_CAPABILITY["lock"]:
                TO_CAPABILITY["sink"].write((json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32000, "message": said}}) + "\n").encode())
                TO_CAPABILITY["sink"].flush()
        except (OSError, ValueError):
            pass
    ERR.put(f"edge.py: a message of the capability was not passed on: {said}\n")
    return None


def keyring(here, capability, registry, names, where) -> None:
    """The keyring's side: one answer to every packet (vault.heard), never longer than the other side reads (vault.reply). Whatever goes wrong
    here the socket is closed, so that the capability is told its side is gone instead of waiting for good (review 40b, finding 13: a packet
    longer than 64 KB was cut, its JSON failed, and this thread ended without an answer while the capability waited)."""
    held = []

    def store():
        if not held:
            held.append(vault.Memory() if where == "memory" else vault.Keyring(capability, registry))
        return held[0]
    try:
        while True:
            try:
                data, _, flags, _ = here.recvmsg(vault.MAX + 1)
            except InterruptedError:
                continue
            if not data:
                return
            try:
                said = vault.heard(data, flags, store, names.split(","))
            except Exception as e:  # noqa: BLE001 - answered, without what was asked
                said = {"error": f"the keyring's side failed: {type(e).__name__}", "code": "VAULT_FAILED"}
            here.send(vault.reply(said))
            speakable()
    except OSError:  # the capability's side is gone
        pass
    except BaseException as e:  # noqa: BLE001
        ERR.put(f"edge.py: the keyring's side ended: {type(e).__name__}\n")
    finally:
        here.close()


def main(argv) -> int:
    options, program = argv[:argv.index("--")], argv[argv.index("--") + 1:]
    carry = []
    if options[:1] == ["--carry"]:
        try:
            carry = [int(x) for x in options[1].split(",")]
            for fd in carry:
                if fd < 3:
                    raise ValueError(fd)
                os.fstat(fd)
        except (IndexError, ValueError, OSError):
            sys.stderr.write(f"edge.py: not started: what it is to carry to the sandbox is not there ({' '.join(options[:2])})\n")
            return 2
        options = options[2:]
    secrets = options[options.index("--secrets") + 1:][:4] if "--secrets" in options else None
    if options != (["--secrets", *secrets] if secrets else []) or secrets is not None and len(secrets) != 4:  # nothing it is asked to do goes undone
        sys.stderr.write(f"edge.py: not started: it does not know {' '.join(options)!r} (a launcher of another kernel?)\n")
        return 2
    if not program or not os.path.isabs(program[0]):  # outside the sandbox: never found on a search path (2026-12-15, review 41b, finding 2)
        sys.stderr.write(f"edge.py: not started: it starts a program only by its absolute path, not {program[:1]!r}\n")
        return 2
    given, env, here = [], dict(os.environ), None
    if secrets:
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        given, env[vault.FD] = [there.fileno()], str(there.fileno())
    child = subprocess.Popen(program, pass_fds=[*given, *carry], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for fd in carry:  # the sandbox's start has them; the edge keeps none
        os.close(fd)
    with CHILD["lock"]:
        CHILD["p"] = child
    if SEVERED.is_set():
        child.kill()
    TO_CAPABILITY["sink"] = child.stdin
    threading.Thread(target=requests, args=(sys.stdin.buffer, child.stdin), daemon=True).start()
    if secrets:
        there.close()
        threading.Thread(target=keyring, args=(here, *secrets), daemon=True).start()
    out = sys.stdout.buffer
    leaving = [threading.Thread(target=messages, args=(child.stdout, out, child), daemon=True), threading.Thread(target=log, args=(child.stderr, sys.stderr.buffer), daemon=True)]
    for t in leaving:
        t.start()
    code = child.wait()
    for t in leaving:
        t.join(5)  # something it started may hold the other end longer than it lived
    return SEVER if SEVERED.is_set() else code


if __name__ == "__main__":
    ended = main(sys.argv[1:])
    with out_lock:
        sys.stdout.flush()
        sys.stderr.flush()
    os._exit(ended & 0xFF)  # a thread may wait for the host's next line for good

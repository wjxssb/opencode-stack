"""Reference client for PROTOCOL.md (asyncio, standard library only).

    python3 -m asrnode.client --socket S --token-file T stream clip.wav [--realtime]
    python3 -m asrnode.client --socket S --token-file T oneshot clip.wav
    python3 -m asrnode.client --socket S --token-file T status
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import wave
from typing import Any

from . import __version__
from . import protocol as P


class AsrError(Exception):
    def __init__(self, message: dict[str, Any]):
        super().__init__(f"{message.get('code')}: {message.get('message')}")
        self.code = message.get("code")
        self.retryable = bool(message.get("retryable"))
        self.fatal = bool(message.get("fatal"))
        self.message = message


class AsrClient:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.welcome: dict[str, Any] = {}
        self.identities: dict[str, dict[str, Any]] = {}

    @classmethod
    async def connect(cls, socket: str, token: str, role: str = "client", protocol: list[int] | None = None,
                      name: str = "asrnode-client") -> "AsrClient":
        reader, writer = await asyncio.open_unix_connection(socket)
        self = cls(reader, writer)
        await self.send({"type": "hello", "protocol": protocol or list(P.PROTOCOL_MAJORS), "token": token,
                         "role": role, "client": {"name": name, "version": __version__}})
        message = await self.recv(timeout=10)
        if message is None:
            raise ConnectionError("closed before welcome")
        if message["type"] == "error":
            await self.close()
            raise AsrError(message)
        self.welcome = message
        return self

    async def send(self, message: dict[str, Any]) -> None:
        self.writer.write(P.encode_json(message))
        await self.writer.drain()

    async def send_audio(self, pcm: bytes) -> None:
        self.writer.write(P.encode_audio(pcm))
        await self.writer.drain()

    async def recv(self, timeout: float | None = None) -> dict[str, Any] | None:
        """Next JSON message, or None when the server closed the connection."""
        try:
            frame = await asyncio.wait_for(P.read_frame(self.reader), timeout)
        except (ConnectionError, P.ProtocolError):
            return None
        if frame is None:
            return None
        message = P.parse_json(frame[1])
        if message["type"] == "identity" and message.get("digest"):
            self.identities[message["digest"]] = message
        return message

    async def request(self, message: dict[str, Any], answer: str, timeout: float = 30) -> dict[str, Any]:
        await self.send(message)
        deadline = time.monotonic() + timeout
        while True:
            reply = await self.recv(deadline - time.monotonic())
            if reply is None:
                raise ConnectionError("closed")
            if reply["type"] == "error":
                raise AsrError(reply)
            if reply["type"] == answer:
                return reply

    async def stream(self, pcm: bytes, realtime: bool = False, speed: float = 0.0, frame_ms: int = P.FRAME_MS,
                     on_message: Any = None, **start: Any) -> list[dict[str, Any]]:
        """Run one session over `pcm`; return every message up to and including `end`."""
        await self.send({"type": "start", **start})
        messages: list[dict[str, Any]] = []
        ended = asyncio.Event()

        async def reader() -> None:
            while True:
                message = await self.recv()
                if message is None:
                    break
                message["_t"] = time.monotonic()
                messages.append(message)
                if on_message:
                    on_message(message)
                if message["type"] == "end" or (message["type"] == "error" and message.get("fatal")):
                    break
            ended.set()

        task = asyncio.get_running_loop().create_task(reader())
        step = frame_ms * P.BYTES_PER_MS
        pace = 1.0 if realtime else speed
        began = time.monotonic()
        for index, offset in enumerate(range(0, len(pcm), step)):
            if ended.is_set():
                break
            await self.send_audio(pcm[offset:offset + step])
            if pace:
                delay = began + (index + 1) * frame_ms / 1000 / pace - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            elif index % 16 == 0:
                await asyncio.sleep(0)
        if not ended.is_set():
            await self.send({"type": "stop"})
        await task
        return messages

    async def transcribe(self, pcm: bytes, timeout: float = 120, **params: Any) -> dict[str, Any]:
        audio = {"format": "pcm_s16le", "sample_rate": P.SAMPLE_RATE, "channels": 1, "bytes": len(pcm)}
        await self.send({"type": "transcribe", "audio": audio, **params})
        step = 32768
        for offset in range(0, len(pcm), step):
            await self.send_audio(pcm[offset:offset + step])
        deadline = time.monotonic() + timeout
        while True:
            reply = await self.recv(deadline - time.monotonic())
            if reply is None:
                raise ConnectionError("closed")
            if reply["type"] == "error":
                raise AsrError(reply)
            if reply["type"] == "result":
                return reply

    async def close(self) -> None:
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


def read_wav(path: str) -> bytes:
    with wave.open(path, "rb") as handle:
        if (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) != (P.SAMPLE_RATE, 1, 2):
            raise SystemExit(f"{path}: need 16 kHz mono 16-bit PCM WAV")
        return handle.readframes(handle.getnframes())


async def _main(args: argparse.Namespace) -> int:
    token = P.read_token_file(args.token_file)
    client = await AsrClient.connect(args.socket, token, role=args.role)

    def show(message: dict[str, Any]) -> None:
        message = {k: v for k, v in message.items() if k != "_t"}
        print(json.dumps(message, ensure_ascii=False), flush=True)

    try:
        if args.command == "stream":
            vocabulary = args.vocabulary.split(",") if args.vocabulary else []
            await client.stream(read_wav(args.wav), realtime=args.realtime, speed=args.speed, on_message=show,
                                language=args.language, vocabulary=vocabulary, tier=args.tier)
        elif args.command == "oneshot":
            show(await client.transcribe(read_wav(args.wav), language=args.language, tier=args.tier,
                                         allow_fallback=args.allow_fallback))
        elif args.command == "status":
            show(client.welcome)
            show(await client.request({"type": "status"}, "status"))
        elif args.command == "lease-acquire":
            show(await client.request({"type": "lease_acquire", "gpu_uuid": args.gpu_uuid, "holder": args.holder,
                                       "ttl_ms": args.ttl_ms}, "lease"))
        elif args.command == "lease-release":
            show(await client.request({"type": "lease_release", "lease": args.lease}, "lease"))
    except AsrError as exc:
        show(exc.message)
        return 2
    finally:
        await client.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="asrnode.client")
    ap.add_argument("--socket", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--role", default="client", choices=["client", "scheduler"])
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("stream", "oneshot"):
        sp = sub.add_parser(name)
        sp.add_argument("wav")
        sp.add_argument("--language", default="auto")
        sp.add_argument("--tier", default="auto" if name == "stream" else "gpu")
        if name == "stream":
            sp.add_argument("--realtime", action="store_true")
            sp.add_argument("--speed", type=float, default=0.0, help="x real time (0 = as fast as possible)")
            sp.add_argument("--vocabulary", default="", help="comma-separated terms")
        else:
            sp.add_argument("--allow-fallback", action="store_true")
    sub.add_parser("status")
    sp = sub.add_parser("lease-acquire")
    sp.add_argument("--gpu-uuid", required=True)
    sp.add_argument("--holder", default="manual")
    sp.add_argument("--ttl-ms", type=int, default=600_000)
    sp = sub.add_parser("lease-release")
    sp.add_argument("lease")
    return asyncio.run(_main(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())

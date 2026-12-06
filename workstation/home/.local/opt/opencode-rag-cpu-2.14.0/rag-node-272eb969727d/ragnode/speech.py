"""Reuse the installed ASR daemon and its reference client; no model in this gateway."""
from __future__ import annotations

import asyncio
import hashlib
import os
import sys

from . import protocol as P


async def transcribe(config, msg, pcm):
    if not config.get("client_source") or not config.get("client_token_file"):
        raise P.ProtocolError("UNSUPPORTED_OPERATION", "speech gateway is not configured")
    if (not pcm or len(pcm) % 2 or len(pcm) > 120 * 32000 or msg.get("bytes") != len(pcm)
            or msg.get("sha256") != hashlib.sha256(pcm).hexdigest()):
        raise P.ProtocolError("CHECKSUM_MISMATCH", "need bounded 16kHz mono signed 16-bit PCM and its digest")
    # This immutable package is already used by the live speech daemon. Only
    # its stdlib protocol/client modules are imported into the gateway.
    source = os.path.realpath(os.path.expanduser(config["client_source"]))
    if source not in sys.path:
        sys.path.insert(0, source)
    from asrnode.client import AsrClient, AsrError
    from asrnode import protocol as A
    token = P.read_token_file(os.path.expanduser(config["client_token_file"]))
    client = None
    try:
        client = await asyncio.wait_for(AsrClient.connect(config["socket"], token, name="v100-unified-speech"), 10)
        tier = next((t for t in client.welcome.get("tiers", []) if t["tier"] == "gpu"), {})
        digest = tier.get("identity")
        if not digest or (msg.get("expect") is not None and msg["expect"] != digest):
            raise P.ProtocolError("MODEL_MISMATCH", model=digest)
        result = await asyncio.wait_for(client.transcribe(pcm, timeout=180, tier="gpu", allow_fallback=False,
                    segmentation="vad", language=msg.get("language", "auto"), vocabulary=msg.get("vocabulary", [])), 190)
        identities = result.get("identities", {})
        for key, record in identities.items():
            if key != record.get("digest") or A.identity_digest(record) != key:
                raise P.ProtocolError("MODEL_MISMATCH", "invalid speech identity")
        for segment in result.get("segments", []):
            if segment.get("identity") != digest or segment.get("fallback") or digest not in identities:
                raise P.ProtocolError("MODEL_MISMATCH", "speech model changed during request")
        if result.get("pcm_sha256") != msg["sha256"] or result.get("timestamp_basis") != "vad_segment_bounds":
            raise P.ProtocolError("CHECKSUM_MISMATCH", "speech result is not bound to the submitted PCM")
        return {**result, "protocol": {"major": P.PROTOCOL_MAJOR, "minor": P.PROTOCOL_MINOR}, "method": "speech.transcribe", "model": digest,
                "receipt": hashlib.sha256((msg["sha256"] + digest).encode()).hexdigest()}
    except AsrError as exc:
        raise P.ProtocolError(exc.code if exc.code in P.ERRORS else "UPSTREAM_UNAVAILABLE", upstream_code=exc.code) from None
    except (OSError, ConnectionError, asyncio.TimeoutError):
        raise P.ProtocolError("UPSTREAM_UNAVAILABLE") from None
    finally:
        if client:
            await client.close()

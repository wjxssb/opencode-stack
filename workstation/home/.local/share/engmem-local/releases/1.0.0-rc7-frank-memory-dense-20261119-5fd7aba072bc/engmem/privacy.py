"""Secret/privacy policy applied BEFORE anything reaches durable memory storage.

Design rules
- Redaction runs in the normalizer, so the canonical outbox, Hindsight, the SOP
  registry and every derived view only ever see redacted content.
- A redacted value is replaced by ``[REDACTED:<kind>:<tag>]``. The tag is an HMAC
  (local 0600 key) prefix, so equal secrets can be correlated during an audit
  without the stored data enabling a dictionary attack on short passwords.
- Whole-content exclusion (sensitive files, private blocks) keeps only length,
  SHA256 and the reason; the body is never written.
- Identifiers this system itself relies on (ses_/msg_/evt_/ev_/blob_ IDs, hex
  digests) are not secrets and are never rewritten.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
from pathlib import Path

POLICY_VERSION = "engmem-privacy/2"

# Ordered: specific token formats before generic assignments.
_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b")),
    ("api_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
]
# Value-only redaction: group 1 is kept, group 2 is the secret.
_VALUE_PATTERNS = [
    ("auth_header", re.compile(r"(?i)(\bauthorization\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=-]+)")),
    ("bearer", re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]+)")),
    # A scheme starts at a token boundary. Without this boundary, a long
    # non-URL output line retries its entire remaining suffix at every byte.
    ("url_password", re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://[^\s:/@]+:)([^\s@/]+)(?=@)")),
    ("assignment", re.compile(
        r"(?i)(\b(?![A-Z0-9_.-]*_TOKENS\b)[A-Z0-9_.-]*(?:PASSWORD|PASSWD|PASSPHRASE|SECRET|TOKEN(?!IZER)|API[_ -]?KEY|ACCESS[_ -]?KEY|PRIVATE[_-]?KEY|CLIENT[_-]?SECRET|CREDENTIALS?|AUTH[_-]?KEY)[A-Z0-9_.-]*[\"']?\s*[:=]\s*)"
        r"(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;}]+)")),
]
# Digests of owner strings whose value patterns matched nothing (pure, process-local).
_NO_VALUE_FINDINGS = set()
# A JSON boolean/null literal is never a credential. Treating one as
# a secret (e.g. "tokenizer_fallback": false matches TOKEN) redacted it in place
# and then echo-redacted every later `false` in the session, corrupting evidence.
_LITERAL_VALUE = re.compile(r"(?i)^[\"']?(?:true|false|null|none|undefined)[\"']?$")
# A bare echo is redacted wherever the value stands alone, so a value that is an ordinary token of engineering text
# corrupts every occurrence of that token. 2026-10-30: one learned secret '1' rewrote 127.0.0.1:29374, the version
# directory 0.3.3.1-88c383324c004e98, TRACE_ADVERSARIAL=1 and "1,974" in stored memories. A single character, and a
# number, address or version (digits and . , : _ + -) shorter than _MIN_NUMERIC_ECHO, is not echo-protected; the field
# or assignment that holds it is still redacted in place.
_NUMERIC_VALUE = re.compile(r"[0-9.,:_+-]+")
_MIN_NUMERIC_ECHO = 8


def _echo_protected(item):
    return len(item) >= 2 and not (len(item) < _MIN_NUMERIC_ECHO and _NUMERIC_VALUE.fullmatch(item))


_SECRET_KEY = re.compile(r"(?i)(password|passwd|passphrase|secret|token(?!izer)|api[_-]?key|access[_-]?key|private[_-]?key|credential|authorization|cookie|session[_-]?key)")
_SAFE_KEY = re.compile(r"(?i)^(tokens?|token_?(count|budget|cap|usage)|max_?tokens|.*_tokens|input|output|reasoning|cache)$")
_ID_PREFIX = re.compile(r"^(?:ses|msg|evt|ev|blob|prt|call|chatcmpl|toolu|job|att|task|actor|wait|op|doc|skl|sop)_[A-Za-z0-9_-]+$")
_CANDIDATE = re.compile(r"[A-Za-z0-9+/_=-]{40,}")

SENSITIVE_PATH = re.compile(
    r"(?i)(?:^|[/\\\s'\"=])(?:\.env(?:\.[\w.-]+)?|\.netrc|\.pgpass|\.git-credentials|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|"
    r"[\w.-]*\.(?:pem|key|p12|pfx|keystore|jks|token)|credentials?(?:\.json)?|service-local\.json|auth\.json|"
    r"[\w.-]*secrets?[\w.-]*\.(?:json|ya?ml|env|txt|toml))(?:$|[\s'\"])"
    r"|(?:^|/)(?:\.ssh|secrets?|\.gnupg|\.password-store)/")

PRIVATE_BLOCK = re.compile(r"(?is)<private>.*?(?:</private>|\Z)|<!--\s*private\s*-->.*?(?:<!--\s*/private\s*-->|\Z)")
PRIVATE_MESSAGE = re.compile(r"(?is)^\s*(?:/private\b|#private\b|\[private\])")


_MARKER = re.compile(r"\[REDACTED:[a-z_]+:[0-9a-f]{12}\]")


def _outside(pattern, repl, text):
    """Apply a substitution only to text between existing redaction markers."""
    parts, last = [], 0
    for m in _MARKER.finditer(text):
        parts.append(pattern.sub(repl, text[last:m.start()]))
        parts.append(m.group(0))
        last = m.end()
    parts.append(pattern.sub(repl, text[last:]))
    return "".join(parts)


def _entropy(text: str) -> float:
    counts = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


class Redactor:
    def __init__(self, key: bytes):
        if len(key) < 16:
            raise ValueError("redaction key too short")
        self._key = key
        self.policy_version = POLICY_VERSION
        self._known_secrets = set()

    def learn(self, value, key='', _secret=False):
        """Owner bytes only, ephemeral per-session lexicon; never serialize it.

        Pre-scan the whole owner snapshot before normalizing any message so a
        bare echo is protected even when it precedes a later credential field.
        An excessive lexicon fails capture rather than dropping protections.
        """
        secret = _secret or bool(key and _SECRET_KEY.search(key) and not _SAFE_KEY.match(key))
        if isinstance(value, dict):
            for k, v in value.items(): self.learn(v, k, secret)
        elif isinstance(value, list):
            for v in value: self.learn(v, key, secret)
        elif isinstance(value, str):
            found = [value] if secret else []
            clean = hashlib.blake2b(value.encode("utf-8", "surrogatepass"), digest_size=16).digest()
            if clean not in _NO_VALUE_FINDINGS:
                for _, pattern in _VALUE_PATTERNS:
                    found.extend(match.group(2).strip('\"\'') for match in pattern.finditer(value))
                if len(found) == bool(secret):
                    # Only finding-free digests are remembered; no secret
                    # outlives this session's lexicon.
                    if len(_NO_VALUE_FINDINGS) >= 100_000:
                        _NO_VALUE_FINDINGS.clear()
                    _NO_VALUE_FINDINGS.add(clean)
            for item in found:
                if _echo_protected(item) and not _MARKER.fullmatch(item) and not _LITERAL_VALUE.match(item):
                    self._known_secrets.add(item)
            if len(self._known_secrets) > 4096:
                raise ValueError('owner_secret_lexicon_limit')

    def include(self, secrets):
        """Add values another learn() of this session's owner bytes found."""
        self._known_secrets.update(s for s in secrets if _echo_protected(s))
        if len(self._known_secrets) > 4096:
            raise ValueError('owner_secret_lexicon_limit')

    def scoped(self):
        return Redactor(self._key)

    @classmethod
    def from_file(cls, path: str | Path):
        path = Path(path)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(os.urandom(32))
        if path.stat().st_mode & 0o077:
            raise PermissionError("redaction key must be private (0600)")
        return cls(path.read_bytes())

    def tag(self, secret: str) -> str:
        return hmac.new(self._key, secret.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:12]

    def _mark(self, kind: str, secret: str, findings: list) -> str:
        t = self.tag(secret)
        findings.append({"kind": kind, "tag": t, "length": len(secret)})
        return f"[REDACTED:{kind}:{t}]"

    def text(self, value: str, findings: list | None = None) -> str:
        findings = [] if findings is None else findings
        if not value:
            return value
        out = _outside(PRIVATE_BLOCK, lambda m: self._mark("private_block", m.group(0), findings), value)
        for kind, pattern in _PATTERNS:
            out = _outside(pattern, lambda m, k=kind: self._mark(k, m.group(0), findings), out)
        for kind, pattern in _VALUE_PATTERNS:
            out = _outside(pattern, lambda m, k=kind: m.group(0) if _LITERAL_VALUE.match(m.group(2))
                           else m.group(1) + self._mark(k, m.group(2), findings), out)
        for secret in sorted(self._known_secrets, key=len, reverse=True):
            pattern = re.compile(r'(?<!\w)' + re.escape(secret) + r'(?!\w)')
            out = _outside(pattern, lambda m: self._mark('credential_echo', m.group(0), findings), out)

        def generic(m):
            s = m.group(0)
            if (s.startswith("REDACTED") or _ID_PREFIX.match(s) or re.fullmatch(r"[0-9a-fA-F]+", s)
                    or "/" in s and s.count("/") > 2 or s.count("_") + s.count("-") >= 2):
                return s
            classes = sum(bool(re.search(p, s)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
            if classes == 3 and _entropy(s) >= 4.5:
                return self._mark("high_entropy", s, findings)
            return s
        return _outside(_CANDIDATE, generic, out)

    def value(self, value, findings: list | None = None, key: str = "", _secret=False):
        """Recursively redact structured tool arguments/results."""
        findings = [] if findings is None else findings
        secret = _secret or bool(key and _SECRET_KEY.search(key) and not _SAFE_KEY.match(key))
        if isinstance(value, dict):
            return {k: self.value(v, findings, k, secret) for k, v in value.items()}
        if isinstance(value, list):
            return [self.value(v, findings, key, secret) for v in value]
        if secret and value is not None:
            if isinstance(value, str) and _MARKER.fullmatch(value):
                return value
            return self._mark("secret_field", str(value), findings)
        if isinstance(value, str):
            return self.text(value, findings)
        return value

    @staticmethod
    def sensitive_paths(arguments) -> list[str]:
        """Paths/commands that indicate the tool output is secret material."""
        hits = []

        def walk(v):
            if isinstance(v, dict):
                for x in v.values():
                    walk(x)
            elif isinstance(v, list):
                for x in v:
                    walk(x)
            elif isinstance(v, str) and SENSITIVE_PATH.search(v):
                hits.append(SENSITIVE_PATH.search(v).group(0).strip(" '\"=/\\"))
        walk(arguments)
        return hits

    @staticmethod
    def private_message(text: str) -> bool:
        return bool(text and PRIVATE_MESSAGE.match(text))


def excluded_placeholder(reason: str, original) -> dict:
    raw = original if isinstance(original, str) else repr(original)
    return {"excluded": True, "reason": reason, "policy": POLICY_VERSION,
            "length": len(raw), "sha256": hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()}

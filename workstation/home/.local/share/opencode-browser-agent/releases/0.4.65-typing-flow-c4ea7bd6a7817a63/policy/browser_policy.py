"""BrowserPolicy MVP — pure-function evaluator (ADR-002/003).

decision = f(tier, domain_class, action_class, ctx)

Verdicts: allow | ask | human | deny (never silently upgrade to allow).
Fail-closed: missing/corrupt spec -> tier0 only, with the built-in conservative defaults
(never a blanket allow); tier1/2 -> deny. Unknown actions, unparseable or non-http(s) URLs
and evaluator errors -> deny.

Protocol invariants are NOT expressible here: validate() rejects unknown keys (so no
allow_dangerous_* escape hatch), pins each tier to its profile (the autonomous tiers can
never bind the user profile), and evaluate() hard-codes the invariant floors
(credential-sensitive/payment -> human, destructive -> deny, delete -> at least ask, sensitive domains -> ask/deny,
tier2 borrow -> human/deny). A spec can only make things stricter, never looser.
2026-11-09: "delete" (removing something the user can lose: a message, a file, a subscription) is asked each time
(Claude in Chrome and Gemini ask before deletions; refusing them outright left the user clicking by hand);
"destructive" is now an account's own deletion or closing, still denied. Cart edits are not deletions at all.

Verdicts name who may act (Decision.control): allow = ALLOW_AUTOMATION, ask = ALLOW_WITH_CONFIRMATION,
human = REQUIRE_USER_CONTROL (a handoff to the user: login, CAPTCHA, 2FA, consent), deny = DENY.
Research handoff (2026-10-19): tier1 `public_read` opens public internet hosts for read/navigate (never this
machine, the LAN or a sensitive class); tier2 (the user's own profile) automates read/navigate only inside one
lease's granted site (ctx["grant"], the source that needed the user); outside it tier2 stays human/deny.
Round 5 (2026-10-26): a site the spec lists as authenticated (a course site) is grantable in tier2 like a public one —
the user is signed in there, the agent profile is not; a course's external tool (LTI launch) is a page, not a sign-in.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urlsplit

TIERS = ("tier0", "tier1", "tier2")
TIER_PROFILE = {"tier0": "runtime", "tier1": "dedicated-agent", "tier2": "user"}
DOMAIN_CLASSES = ("public", "authenticated-normal", "authenticated-academic", "email", "financial",
                  "admin", "sso", "credential-management", "unknown")
AUTHENTICATED_CLASSES = ("authenticated-normal", "authenticated-academic")
ACTION_CLASSES = ("read", "navigate", "write", "submit", "upload", "download",
                  "credential-sensitive", "payment", "delete", "destructive")
OPTIONAL_DEFAULTS = ("delete",)  # added later: a spec without it gets the built-in default (ask), never looser
SENSITIVE_CLASSES = ("email", "financial", "admin", "sso", "credential-management")

ALLOW, ASK, HUMAN, DENY = "allow", "ask", "human", "deny"
VERDICTS = (ALLOW, ASK, HUMAN, DENY)
# Who may act, by verdict: the agent on its own, the agent after the user confirms, only the user (a handoff:
# login, CAPTCHA, 2FA, consent), or nobody.
CONTROL = {ALLOW: "ALLOW_AUTOMATION", ASK: "ALLOW_WITH_CONFIRMATION", HUMAN: "REQUIRE_USER_CONTROL", DENY: "DENY"}
_STRENGTH = {ALLOW: 0, ASK: 1, HUMAN: 2, DENY: 3}

_BROWSER_KEYS = {"policy_version", "feature_flag", "max_audit_bytes", "help_request_timeout_ms",
                 "tiers", "sensitive_domains", "authenticated_domains", "action_defaults"}
# Risk order used to escalate a requested action by what its URL actually does (never to lower it).
_ACTION_RISK = {"read": 0, "navigate": 0, "download": 1, "write": 2, "upload": 2, "submit": 3,
                "credential-sensitive": 4, "payment": 4, "delete": 4, "destructive": 5}
_SEG = r"(?:/|$|\?|#|\.)"
_URL_ACTION_PATTERNS = (  # checked against lower-cased path+query; first match in this order wins
    ("destructive", re.compile(r"/(?:delete|destroy|remove|unenroll|deactivate|deactivate_account)" + _SEG)),
    ("payment", re.compile(r"/(?:checkout|payment|payments|pay|billing|purchase)" + _SEG)),
    # Not external_tools/lti: a course tool's launch signs nobody in by hand, it is the page the user works on (the
    # tool's video list); as a sign-in it was refused to open and never counted as finished after a handoff.
    ("credential-sensitive", re.compile(r"/(?:login|logout|signin|sign_in|signout|sign_out|password|passwords|"
                                        r"two_factor|mfa|2fa|otp|oauth|oauth2|saml|sso|auth|account|security|"
                                        r"authorize|consent|communication)" + _SEG)),
    ("submit", re.compile(r"/(?:take|submit|submissions|submission|attempts|attempt|start_quiz|conversations|"
                          r"messages|compose|reply|entries|post|publish|enroll|confirm)" + _SEG)),
    ("write", re.compile(r"/(?:edit|new|create|update|settings|preferences)" + _SEG)),
    ("upload", re.compile(r"/(?:upload|uploads)" + _SEG)),
    ("download", re.compile(r"/download" + _SEG + r"|[?&]download(?:_frd)?=1")),
)
# Outside a listed account site (public hosts, on any tier) a path names an action only where a GET itself acts on
# any site: a sign-in flow or a sign-out, an OAuth/SAML request, an account deletion, a download, a tokened confirm or
# unsubscribe link. A page ABOUT payments, messages, settings or uploads is read (2026-10-26 audit: 53 of 53 docs and
# blog pages were refused at open, 16 reported as a sign-in step). Path only: a query names other pages.
_PUBLIC_URL_PATTERNS = (
    ("destructive", re.compile(r"/(?:account|accounts|profile|user|users|me)/(?:[^/]+/)?(?:delete|destroy|deactivate)"
                               r"(?:/|$|\.)")),
    ("credential-sensitive", re.compile(r"/(?:login|logout|signin|sign_in|signout|sign_out)(?:/|$|\.)")),
    ("download", re.compile(r"/download(?:/|$)")),
)
_AUTH_REQUEST_PATH = re.compile(r"/(?:authorize|auth|oauth|oauth2|saml|sso)(?:/|$)")
_AUTH_REQUEST_QUERY = re.compile(r"(?:^|&)(?:client_id|response_type|samlrequest)=")
_DOWNLOAD_QUERY = re.compile(r"(?:^|&)download(?:_frd)?=1(?:&|$)")
_TOKEN_LINK = re.compile(r"/(?:confirm|unsubscribe)(?:/|$|\.)")
_TIER_KEYS = {"enabled", "profile", "allowed_domains", "domain_overrides", "public_read", "loopback_read"}


@dataclass(frozen=True)
class Decision:
    verdict: str
    reason: str
    tier: str
    domain: str
    domain_class: str
    action_class: str
    policy_version: str

    @property
    def ok(self) -> bool:
        return self.verdict == ALLOW

    @property
    def control(self) -> str:
        return CONTROL.get(self.verdict, "DENY")


class SpecError(Exception):
    pass


def load_spec(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        spec = json.load(fh)
    validate(spec)
    return spec


def _keys(obj, allowed: set, where: str) -> None:
    if not isinstance(obj, dict):
        raise SpecError(f"{where} must be an object")
    for key in obj:
        if str(key).startswith("allow_dangerous"):
            raise SpecError(f"protocol invariants cannot be relaxed by spec: {where}.{key}")
        if key not in allowed:
            raise SpecError(f"unknown key {where}.{key}")


def _strings(value, where: str) -> None:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise SpecError(f"{where} must be a list of non-empty strings")


def validate(spec: dict) -> None:
    """Structural validation equivalent to schema/policyspec.schema.json (zero-dependency core).

    Unknown keys are rejected at every level, so an escape hatch or a misspelled (and therefore
    silently ignored) restriction cannot load.
    """
    _keys(spec, {"spec_version", "browser"}, "spec")
    if spec.get("spec_version") != "1":
        raise SpecError("spec_version must be '1'")
    b = spec.get("browser")
    if not isinstance(b, dict):
        raise SpecError("missing browser section")
    _keys(b, _BROWSER_KEYS, "browser")
    for req in ("policy_version", "feature_flag", "tiers", "sensitive_domains", "action_defaults"):
        if req not in b:
            raise SpecError(f"browser.{req} required")
    if not isinstance(b["policy_version"], str) or not b["policy_version"]:
        raise SpecError("browser.policy_version must be a non-empty string")
    if not isinstance(b["feature_flag"], bool):
        raise SpecError("browser.feature_flag must be a boolean")
    for key, minimum in (("max_audit_bytes", 1048576), ("help_request_timeout_ms", 1000)):
        if key in b and (type(b[key]) is not int or b[key] < minimum):
            raise SpecError(f"browser.{key} must be an integer >= {minimum}")
    tiers = b["tiers"]
    _keys(tiers, set(TIERS), "browser.tiers")
    for t in TIERS:
        if t not in tiers:
            raise SpecError(f"browser.tiers.{t} required")
        tcfg = tiers[t]
        _keys(tcfg, _TIER_KEYS, f"browser.tiers.{t}")
        if not isinstance(tcfg.get("enabled"), bool):
            raise SpecError(f"browser.tiers.{t}.enabled must be a boolean")
        if tcfg.get("profile") != TIER_PROFILE[t]:
            raise SpecError(f"browser.tiers.{t}.profile must be {TIER_PROFILE[t]!r}")
        if "allowed_domains" in tcfg:
            _strings(tcfg["allowed_domains"], f"browser.tiers.{t}.allowed_domains")
        if "public_read" in tcfg and (t != "tier1" or not isinstance(tcfg["public_read"], bool)):
            raise SpecError(f"browser.tiers.{t}.public_read is a tier1 boolean")
        if "loopback_read" in tcfg and (t != "tier1" or not isinstance(tcfg["loopback_read"], bool)):
            raise SpecError(f"browser.tiers.{t}.loopback_read is a tier1 boolean")
        overrides = tcfg.get("domain_overrides", {})
        if not isinstance(overrides, dict) or any(v not in VERDICTS for v in overrides.values()):
            raise SpecError(f"browser.tiers.{t}.domain_overrides values must be verdicts")
    sensitive = b["sensitive_domains"]
    _keys(sensitive, set(SENSITIVE_CLASSES), "browser.sensitive_domains")
    for cls, domains in sensitive.items():
        _strings(domains, f"browser.sensitive_domains.{cls}")
    authenticated = b.get("authenticated_domains", {})
    _keys(authenticated, set(AUTHENTICATED_CLASSES), "browser.authenticated_domains")
    for cls, domains in authenticated.items():
        _strings(domains, f"browser.authenticated_domains.{cls}")
    defaults = b["action_defaults"]
    _keys(defaults, set(ACTION_CLASSES), "browser.action_defaults")
    for a in ACTION_CLASSES:
        if a in OPTIONAL_DEFAULTS and a not in defaults:
            continue
        if defaults.get(a) not in VERDICTS:
            raise SpecError(f"action_defaults.{a} invalid")


def _split(host: str) -> tuple[str, str]:
    """'name:port' -> (name, port); bracketed IPv6 kept intact."""
    if host.startswith("["):
        name, _, rest = host.partition("]")
        return name + "]", rest[1:] if rest.startswith(":") else ""
    name, _, port = host.partition(":")
    return name, port


def _matches(host: str, entry: str) -> bool:
    """entry 'name' matches name and its subdomains on any port; 'name:port' matches exactly."""
    entry = entry.lower().rstrip(".")
    name, _ = _split(host)
    if _split(entry)[1]:
        return host == entry
    return name == entry or name.endswith("." + entry)


def classify_domain(host: str, spec: Optional[dict] = None) -> str:
    """Map a normalized host (url_host output) to a domain class using the spec's sensitive lists."""
    if not host:
        return "unknown"
    host = host.lower()
    browser = (spec or {}).get("browser") or {}
    for lists in (browser.get("sensitive_domains") or {}, browser.get("authenticated_domains") or {}):
        for cls, domains in lists.items():
            if any(_matches(host, d) for d in domains):
                return cls
    return "public"


_PRIVATE_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".intranet", ".home.arpa", ".corp", ".home")


def is_private_host(host: str) -> bool:
    """Loopback, LAN, link-local, carrier-grade NAT and single-label names: this machine and its network, which the
    public-web grants never cover (they stay ask/deny). A pure name check; a public name that resolves to a private
    address (DNS rebinding) is not caught here."""
    name, _ = _split((host or "").lower())
    name = name.strip("[]").rstrip(".")
    if not name or name == "localhost" or name.endswith(_PRIVATE_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return "." not in name  # single-label names resolve through local search domains
    return not ip.is_global or ip in ipaddress.ip_network("100.64.0.0/10")


def is_loopback_host(host: str) -> bool:
    """This machine only (localhost, *.localhost, 127.0.0.0/8, ::1): a developer's own pages, which the agent browser
    reads now that it is the only browser (2026-11-07: the headless local-browser that used to serve them is retired).
    The LAN and other private names stay outside public_read."""
    name, _ = _split((host or "").lower())
    name = name.strip("[]").rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def site_of(host: str) -> str:
    """The grant scope of a host: the host without its port and without a leading www."""
    name, _ = _split((host or "").lower())
    return name[4:] if name.startswith("www.") and name.count(".") > 1 else name


def url_scope(dclass: str) -> str:
    """'account' on a listed authenticated site (a course site: its GETs can act in the user's course, the full list
    applies, on every tier); 'public' elsewhere (only the GET shapes that act on any site)."""
    return "public" if dclass == "public" else "account"


def classify_url_action(url: str, requested: str, scope: str = "account") -> str:
    """Escalate a requested action by what the URL itself does (a GET can start a quiz, log out or
    download). Only ever raises risk; unknown requests are returned unchanged."""
    if requested not in _ACTION_RISK:
        return requested
    try:
        parts = urlsplit(str(url).replace("\\", "/"))
        target = (unquote(parts.path) + ("?" + unquote(parts.query) if parts.query else "")).lower()
        path, query = unquote(parts.path).lower(), unquote(parts.query).lower()
    except ValueError:
        return requested
    if scope == "public":
        found = next((a for a, pattern in _PUBLIC_URL_PATTERNS if pattern.search(path)), None)
        if found is None and _AUTH_REQUEST_PATH.search(path) and _AUTH_REQUEST_QUERY.search(query):
            found = "credential-sensitive"
        if found is None and _DOWNLOAD_QUERY.search(query):
            found = "download"
        if found is None and query and _TOKEN_LINK.search(path):
            found = "submit"
        return found if found and _ACTION_RISK[found] > _ACTION_RISK[requested] else requested
    for action, pattern in _URL_ACTION_PATTERNS:
        if pattern.search(target):
            return action if _ACTION_RISK[action] > _ACTION_RISK[requested] else requested
    return requested


def url_host(url: str) -> str:
    """Normalized 'host' or 'host:port' the way a browser resolves it; '' if not http(s).

    Mirrors the WHATWG parser where Python's urlsplit differs (backslash as a path separator,
    tab/newline removal, percent-decoded and IDNA-mapped hosts, userinfo dropped), so that a
    sensitive host cannot be disguised as a public one.
    """
    try:
        url = re.sub(r"[\t\n\r]", "", str(url)).strip("".join(map(chr, range(33))))
        if "://" not in url:
            if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", url):  # javascript:, data:, about:, ...
                return ""
            url = "https://" + url
        url = url.replace("\\", "/")
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return ""
        name = unquote(parts.hostname).rstrip(".")
        name = f"[{name}]" if ":" in name else name.encode("idna").decode("ascii").lower()
        port = parts.port
        return f"{name}:{port}" if port else name
    except (ValueError, UnicodeError):
        return ""


def _stronger(a: str, b: str) -> str:
    return a if _STRENGTH[a] >= _STRENGTH[b] else b


# --- invariant floors and fail-closed defaults: not configurable ----------------
_INVARIANT_FLOORS = {
    "credential-sensitive": HUMAN,  # login/2FA/password pages: always a human (ADR-002 I2)
    "payment": HUMAN,               # payment is credential-sensitive in ADR-002
    "delete": ASK,                  # each deletion is the user's yes, never a standing one
    "destructive": DENY,            # e.g. "delete account" flows
}
_FAIL_CLOSED_DEFAULTS = {
    "read": ALLOW, "navigate": ALLOW, "write": ASK, "submit": ASK, "upload": ASK, "download": ASK,
    "credential-sensitive": HUMAN, "payment": HUMAN, "delete": ASK, "destructive": DENY,
}


def _floor(action: str, verdict: str) -> str:
    return _stronger(verdict, _INVARIANT_FLOORS.get(action, ALLOW))


def evaluate(tier: str, url: str, action: str, spec: Optional[dict] = None,
             ctx: Optional[dict] = None) -> Decision:
    """Pure decision function; total (any internal error is a deny). spec=None -> fail-closed."""
    try:
        return _evaluate(tier, url, action, spec, ctx or {})
    except Exception as exc:  # noqa: BLE001 — an evaluator bug must never become an allow
        return Decision(DENY, f"fail-closed: evaluator error ({type(exc).__name__})",
                        str(tier), "", "unknown", str(action), "none")


def _evaluate(tier, url, action, spec, ctx) -> Decision:
    domain = url_host(url) if url else url_host(str(ctx.get("domain", "")))
    if action not in ACTION_CLASSES:
        return Decision(DENY, f"unknown action class {action!r}", tier, domain, "unknown", action, "none")

    reason = None
    if spec is None:
        reason = "fail-closed: spec missing"
    else:
        try:
            validate(spec)
        except SpecError as exc:  # corrupt spec -> same fail-closed posture
            reason = f"fail-closed: invalid spec ({exc})"
    if reason:
        if tier != "tier0":
            return Decision(DENY, f"{reason}; non-tier0 denied", tier, domain, "unknown", action, "none")
        if not domain:
            return Decision(DENY, f"{reason}; unparseable or non-http(s) URL", tier, domain, "unknown", action, "none")
        return Decision(_FAIL_CLOSED_DEFAULTS[action], f"{reason}; tier0 built-in defaults",
                        tier, domain, "unknown", action, "none")

    b = spec["browser"]
    version = b["policy_version"]
    if tier not in TIERS:
        return Decision(DENY, f"unknown tier {tier}", tier, domain, "unknown", action, version)

    tcfg = b["tiers"][tier]
    if not b["feature_flag"] and tier != "tier0":
        return Decision(DENY, "feature flag off: browser backend limited to tier0",
                        tier, domain, "unknown", action, version)
    if not tcfg["enabled"] and tier != "tier0":
        return Decision(DENY, f"{tier} disabled by spec", tier, domain, "unknown", action, version)

    dclass = classify_domain(domain, spec)
    if dclass == "unknown":
        return Decision(DENY, "unparseable or non-http(s) URL", tier, domain, dclass, action, version)
    sensitive = dclass in SENSITIVE_CLASSES
    requested, action = action, classify_url_action(url, action, url_scope(dclass))
    verdict = _floor(action, b["action_defaults"].get(action, _FAIL_CLOSED_DEFAULTS[action]))

    # sensitive domains default ask/deny on every tier (ADR-002 I3)
    if sensitive:
        verdict = _stronger(verdict, ASK if action in ("read", "navigate") else DENY)

    # tier semantics
    public_web = dclass == "public" and not is_private_host(domain)
    if tier == "tier1":
        allowed = tcfg.get("allowed_domains") or []
        listed = domain and any(_matches(domain, d.split(":")[0]) for d in allowed)
        loopback = tcfg.get("loopback_read") is True and dclass == "public" and is_loopback_host(domain)
        if not listed and not (tcfg.get("public_read") is True and public_web) and not loopback:
            # tier1 domains must be explicitly enabled (empty allowlist => nothing
            # pre-authorized): normal domains ask, sensitive domains deny; floors still hold.
            # public_read opens public internet hosts only (never the LAN or a sensitive class); loopback_read opens
            # this machine's own pages (dev servers) with the same action defaults: reads and navigation, writes ask.
            verdict = _stronger(verdict, DENY if sensitive else ASK)
            return Decision(verdict, "tier1: domain not in allowed_domains", tier, domain, dclass, action, version)
    granted = ""
    if tier == "tier2":
        grant = str(ctx.get("grant") or "")
        # A listed authenticated site counts as the user's web too: they are signed in there in their own profile.
        listed_web = dclass in AUTHENTICATED_CLASSES and not is_private_host(domain)
        if grant and (public_web or listed_web) and (site_of(domain) == grant or site_of(domain).endswith("." + grant)):
            # The user's own browser, inside one lease's granted site (the source that needed the user): the
            # action defaults and floors apply as on any tier; everything else stays the user's.
            granted = f" (lease grant {grant})"
        else:
            # borrow is per-use approval + human present; sensitive domains deny outright
            verdict = _stronger(verdict, DENY if sensitive else HUMAN if action in ("read", "navigate") else DENY)

    # per-domain overrides can only strengthen (never relax invariants); the strongest match wins
    for key, override in (tcfg.get("domain_overrides") or {}).items():
        if _matches(domain, key):
            verdict = _stronger(verdict, override)

    escalated = f" (requested {requested}, URL implies {action})" if action != requested else ""
    reason = f"{tier}/{dclass}/{action} -> {verdict}{escalated}{granted}"
    return Decision(verdict, reason, tier, domain, dclass, action, version)


# --- audit (append-only jsonl, size-capped, owner-only) ----------------------------
def audit(path: str, decision: Decision, task: str, spec: Optional[dict] = None) -> None:
    """Append one row; raises when the cap is reached (the caller must then refuse the action)."""
    limit = (spec or {}).get("browser", {}).get("max_audit_bytes", 10 * 1024 * 1024)
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "task": task,
        "tier": decision.tier,
        "domain": decision.domain,
        "domain_class": decision.domain_class,
        "action": decision.action_class,
        "verdict": decision.verdict,
        "reason": decision.reason,
        "policy_version": decision.policy_version,
        "control": decision.control,
    }
    line = json.dumps(row, sort_keys=True) + "\n"
    if os.path.exists(path) and os.path.getsize(path) + len(line) > limit:
        raise RuntimeError(f"browser-policy audit log over cap ({limit} B): rotate before continuing")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(line)

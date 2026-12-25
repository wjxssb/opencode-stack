"""cu-verify/1: how far a computer-use step or task is known to have got (docs/CU-VERIFY-CONTRACT.md).

Pure functions over host measurements only: no I/O, no model text. server.finish_step and update_task call them, so every
input tool and every sandbox_act step gets the same verdict."""

CONTRACT = "cu-verify/1"

LEVELS = ("failed", "sent", "executed", "screen_changed", "expected_state", "independently_verified")
INSUFFICIENT = "insufficient_evidence"

FAMILY = {
    "roi_pixels": "pixels", "color_stats": "pixels", "motion_track": "pixels", "ocr": "pixels", "text": "pixels", "roi": "pixels",
    "ax_state": "structure", "dom_state": "structure", "native": "structure",
    "app_state": "app_state",
    "file_output": "file_output", "file": "file_output",
    "audio": "audio",
}
# a file outside the folders only this sandbox's program works in: anything on this computer may have written it, so it
# verifies only together with what the sandbox itself shows (Codex round 24)
ELSEWHERE = "file_elsewhere"
FAMILY[ELSEWHERE] = ELSEWHERE
# a readback that does not come from the screen's pixels stands as independent evidence on its own
SELF_STANDING = {"structure", "app_state", "file_output"}


def family(kind):
    return FAMILY.get(kind)


def families(kinds):
    return {f for f in (family(k) for k in kinds) if f}


def independent(kinds):
    """Do these evidence kinds, taken together, verify an outcome? Pixels alone never do; two kinds from one family are one
    source."""
    fams = families(kinds)
    return bool(fams & SELF_STANDING) or len(fams) >= 2


def rank(level):
    return LEVELS.index(level) if level in LEVELS else -1


def step_level(*, error=None, dispatched=None, reached_target=None, changed=None, caret_only=False, exact_equal=False,
               expect_given=False, expect_status=None, expect_before=None, expect_kind=None, aim_family=None):
    """The verification level of one step and what is missing for the next one.

    dispatched: "yes" | "no" | "unknown"; reached_target: True / False / None (not measurable here);
    changed: number of changed regions (None when no frames); expect_status: matched | unmatched | absent | ambiguous |
    unavailable | None; expect_before: the same, read before the input; expect_kind: the predicate kind; aim_family: the
    family the target was aimed through."""
    evidence, missing = [], None
    if error or dispatched == "no":
        return {"level": "failed", "evidence": [{"kind": "error", "result": error or "not_sent"}], "contract": CONTRACT}
    if dispatched != "yes":
        return {"level": INSUFFICIENT, "evidence": [{"kind": "journal", "result": "dispatch_unknown"}],
                "missing": "whether the input went out", "contract": CONTRACT}
    level = "sent"
    evidence.append({"kind": "journal", "result": "dispatched"})
    if reached_target:
        level = "executed"
        evidence.append({"kind": "x_target", "result": "input reached the aimed window"})
    screen = bool(changed) and not caret_only and not exact_equal
    if screen:
        level = "screen_changed" if reached_target is not False else level
        evidence.append({"kind": "roi_pixels", "result": f"{changed} changed regions"})
    if expect_given:
        if expect_status == "unmatched" or (expect_status is None and not screen):
            return {"level": "failed", "evidence": evidence + [{"kind": expect_kind, "result": expect_status or "no_change"}],
                    "missing": "the expected state", "contract": CONTRACT}
        if expect_status == "matched":
            # a state is this input's result only when it was seen not to hold before it: a "Saved" that stood there
            # already verifies no click (Codex round 24)
            if expect_before not in ("unmatched", "absent"):
                already = expect_before == "matched"
                return {"level": INSUFFICIENT, "evidence": evidence + [{"kind": expect_kind, "result": "matched_before_too" if already else "matched",
                                                                        "before": expect_before or "not_read"}],
                        "missing": "a state this input makes true: the expected one held before it" if already else
                        "whether the expected state held before the input", "contract": CONTRACT}
            # and only when this input is seen to have done something: a click that missed while the state came true by itself
            # verifies nothing (Codex round 25). A file can be written without a change on the screen.
            if family(expect_kind) != "file_output" and (changed is None or exact_equal or reached_target is False):
                return {"level": INSUFFICIENT, "evidence": evidence + [{"kind": expect_kind, "result": "matched", "before": expect_before}],
                        "missing": "whether the screen changed with this input" if changed is None else
                        "an effect of this input: nothing on the screen changed with it, so the state came true by itself",
                        "contract": CONTRACT}
            evidence.append({"kind": expect_kind, "result": "matched", "before": expect_before})
            # independent: read back through a non-pixel source other than the one the target was aimed through
            if family(expect_kind) in SELF_STANDING and family(expect_kind) != aim_family:
                return {"level": "independently_verified", "evidence": evidence, "contract": CONTRACT}
            return {"level": "expected_state", "evidence": evidence,
                    "missing": "a readback from another source than the one used to aim", "contract": CONTRACT}
        return {"level": INSUFFICIENT, "evidence": evidence + [{"kind": expect_kind, "result": expect_status}],
                "missing": "an observable expected state", "contract": CONTRACT}
    if screen:
        # the screen changed and nothing more was asked: that is the level, not a doubt about it
        return {"level": level, "evidence": evidence, "missing": "an expected state to check (expect_state)",
                "contract": CONTRACT}
    return {"level": level, "evidence": evidence, "missing": "a screen change or expected state", "contract": CONTRACT}


def brought_by(kind, key, sent):
    """Which input of the task brought a condition about: (its journal row, None), or (None, why that cannot be said).

    sent: the journal rows of the inputs that went out, or may have, in the condition's sandbox since it was configured, in order; each
    holds what was read right before that input (`conditions`: {key: status}) and what it did to the screen (`screen`). The
    condition came true between the last input before which it did not hold and the next one. If that cannot be bounded, or
    the input did nothing measurable, the result may be anybody's (Codex round 25)."""
    if not sent:
        return None, "no_task_input_recorded"
    read = [(row.get("conditions") or {}).get(key) for row in sent]
    at = max((i for i, status in enumerate(read) if status in ("unmatched", "absent")), default=None)
    if at is None:
        return None, "held_before_every_input" if "matched" in read else "not_read_before_any_input"
    if at + 1 < len(sent) and read[at + 1] != "matched":
        return None, "not_read_before_a_later_input"
    # one that may or may not have gone (its receipt lost; reported or not) is never what brought it about: it may not have been
    # sent, and what came true then is nobody's that can be named (Codex round 44)
    if sent[at].get("dispatched") != "yes":
        return None, "the_input_before_it_not_known_to_have_gone"
    if family(kind) != "file_output" and sent[at].get("screen") not in ("changed", "terminal"):
        return None, "the_input_before_it_changed_nothing" if sent[at].get("screen") == "unchanged" else "effect_of_the_input_not_measured"
    return sent[at], None


def task_verdict(predicates):
    """predicates: [{kind, before, after, stands_as?, unattributed?}] for a task's done_condition. Verified only when each was
    not matched at configure time, each is matched now through an input of the task (`unattributed`: why that cannot be
    said), and together they are independent evidence (a kind counts as `stands_as`)."""
    rows, kinds = [], []
    for p in predicates:
        ok = p.get("before") in ("unmatched", "absent") and p.get("after") == "matched"
        why = p.get("unattributed") if ok else None
        ok = ok and not why
        rows.append({"kind": p.get("kind"), "before": p.get("before"), "after": p.get("after"), **({"why": why} if why else {}),
                     "status": "met" if ok else "not_attributed" if why else ("no_initial_difference" if p.get("before") not in ("unmatched", "absent")
                                                 else "not_observed")})
        if ok:
            kinds.append(p.get("stands_as") or p.get("kind"))
    if not predicates:
        return {"status": "pending_verification", "reason": "no_done_condition", "constraints": rows}
    if all(r["status"] in ("met", "not_attributed") for r in rows) and (why := next((r["why"] for r in rows if "why" in r), None)):
        return {"status": "pending_verification", "reason": why, "constraints": rows}
    if any(r["status"] != "met" for r in rows):
        return {"status": "pending_verification", "reason": "constraint_not_met", "constraints": rows}
    if not independent(kinds):
        return {"status": "pending_verification", "reason": "file_outside_the_sandbox_only" if ELSEWHERE in kinds else "pixels_only",
                "constraints": rows}
    return {"status": "verified", "reason": "all_constraints_observed", "families": sorted(families(p.get("kind") for p in predicates)), "constraints": rows}


class RepeatGuard:
    """Refuse a third identical input when the two before it were measured to change nothing. Identical is what is sent: a
    point a few pixels away can be the next control (Codex round 25), so only the very same one counts."""
    LIMIT = 2

    def __init__(self):
        self.last_key, self.count = None, 0

    @staticmethod
    def key(tool, target=None, point=None, action=None, text=None):
        # point: (x, y), or (x, y, to_x, to_y) for a drag: its destination is part of the gesture (Codex round 27 on #101)
        where = None if point is None else tuple(round(float(v)) for v in point)
        return (tool, None if target is None else repr(target), where, action, text)

    @staticmethod
    def same(a, b):
        return a is not None and a == b

    def check(self, key):
        """None when the input may go; otherwise the number of earlier identical inputs that changed nothing."""
        return self.count if self.same(key, self.last_key) and self.count >= self.LIMIT else None

    def record(self, key, level, unchanged):
        """unchanged: the screen was measured to be what it was (True), to have changed (False), or neither (None). Only the
        first counts; a step whose outcome is not known is no failed one."""
        no_effect = unchanged is True and rank(level) >= 0 and rank(level) <= rank("executed")
        if no_effect and self.same(key, self.last_key):
            self.count += 1
            self.last_key = key
        else:
            self.last_key, self.count = (key, 1) if no_effect else (None, 0)

    def reset(self):
        self.last_key, self.count = None, 0

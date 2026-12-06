"""Puts text into the field that has the keyboard, through accessibility, as if it had been typed: no input method, no clipboard, every language.
   a11y_type.py <json> [--ready]  {"pid" or "app": …, "path": [n, …], "text": "…"}      prints one JSON object
   (with --ready, first {"ready": true} when the field is found, then waits for a line "go" before it changes anything)
Never into a password field, never into a field that lost the keyboard meanwhile; what stands in it is not read, only counted.
{"refused": why}: nothing was touched, another way may be tried. {"inserted": n}: so many characters more stand there. {"unknown": why}: it was tried, and
what stands there does not tell; nobody may type it a second time."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

MASKS = set('●•∙⬤◦*＊∗⚫')


def main(asked):
    from gi.repository import GLib
    from atspi_bus import connect
    Atspi = connect(800)        # never libatspi (atspi_bus.py)
    desktop, S = Atspi.get_desktop(0), Atspi.StateType
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            if app is None or (asked.get('app') and (app.get_name() or '').lower() != asked['app']) or (asked.get('pid') and app.get_process_id() != asked['pid']):
                continue
            node = app
            for step in asked['path']:
                node = node.get_child_at_index(step) if node is not None else None
            if node is None:
                continue
            states = node.get_state_set()
            if node.get_role_name() == 'password text':
                return {'refused': 'password'}
            if not states.contains(S.FOCUSED) or not states.contains(S.EDITABLE):
                return {'refused': 'focus'}
            edit, text = node.get_editable_text_iface(), node.get_text_iface()
            if edit is None or text is None:
                return {'refused': 'interface'}
            before, at = Atspi.Text.get_character_count(text), max(0, Atspi.Text.get_caret_offset(text))
            chosen = [(c.start_offset, c.end_offset) for c in (Atspi.Text.get_selection(text, n) for n in range(Atspi.Text.get_n_selections(text))) if c.end_offset > c.start_offset]
        except GLib.Error as failure:
            return {'refused': str(failure)[:120]}
        if READY:
            if not go():
                return {'refused': 'stopped'}
            try:                    # still the field with the keyboard, right before it is changed
                states = node.get_state_set()
                if not states.contains(S.FOCUSED) or not states.contains(S.EDITABLE):
                    return {'refused': 'focus'}
            except GLib.Error as failure:
                return {'refused': str(failure)[:120]}
        return put(Atspi, GLib, edit, text, before, at, sorted(chosen, reverse=True), asked['text'])
    return {'refused': 'gone'}


READY = '--ready' in sys.argv[2:]


def go():
    """With --ready: the field is found; say so, and change it only when the caller then says go (its last check passed)."""
    print(json.dumps({'ready': True}), flush=True)
    return sys.stdin.readline().strip() == 'go'


def put(Atspi, GLib, edit, text, before, at, chosen, words):
    """From here on something may have happened: what counts is what stands there, not what an application answers. (GTK 4 answers an error where it places
    the caret by itself, 2026-11-24.)"""
    failed, said = '', False
    try:
        for start, end in chosen:
            Atspi.EditableText.delete_text(edit, start, end)
            at = min(at, start)
        said = Atspi.EditableText.insert_text(edit, at, words, len(words.encode()))
    except GLib.Error as failure:
        failed = str(failure)[:120] or 'error'
    gone, grew = sum(end - start for start, end in chosen), 0
    for wait in (0, 0.1, 0.3, 0.6):
        time.sleep(wait)
        try:
            grew = Atspi.Text.get_character_count(text) - (before - gone)
        except GLib.Error as failure:
            return {'unknown': str(failure)[:120] or 'it does not answer any more'}
        if grew >= len(words):
            break
    try:
        # What was just put in, read back: a field that hides it is a password's, whatever it calls itself.
        there = Atspi.Text.get_text(text, at, at + min(grew, 4)) if grew >= 1 else ''
        if there and set(there) <= MASKS and there != words[:len(there)]:
            Atspi.EditableText.delete_text(edit, at, at + grew)
            return {'refused': 'password'}
    except GLib.Error:
        pass
    if grew < 1:
        # An application that says no and shows no change did nothing; anything else is not certain.
        return {'refused': 'nothing inserted'} if not said and not failed and not chosen else {'unknown': failed or 'it shows no change'}
    try:
        if Atspi.Text.get_caret_offset(text) == at:
            Atspi.Text.set_caret_offset(text, at + grew)
    except GLib.Error:
        pass
    return {'inserted': grew}


if __name__ == '__main__':
    try:
        print(json.dumps(main(json.loads(sys.argv[1]))))
    except Exception as failure:
        print(json.dumps({'unknown': f'{type(failure).__name__}: {failure}'[:200]}))

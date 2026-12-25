#!/usr/bin/env python3
"""A new window of the agents' Chrome, opened by the browser agent's own launcher (card_open.py runs this as a process of
its own: the launcher is another program's code and reads its settings from its environment).

Standard input: {"server": the browser agent's server.py, "url", "startup": the window's startup id}. Standard output:
{"ok": true} once Chrome has taken the window over (or runs), else {"ok": false, "error": the launcher's own words}.

spawn_chrome keeps what the browser agent checks on every start (the private sound, one owner of the profile, the
receipt that says whose Chrome runs) and starts a Chrome when none runs; a Chrome that runs opens the window itself.
"""
import importlib.util
import json
import os
import sys


def main():
    task = json.loads(sys.stdin.read())
    try:
        more = json.loads(os.environ.get("BROWSER_AGENT_CHROME_ENV") or "{}")
    except ValueError:
        more = {}
    more = more if isinstance(more, dict) else {}
    # Chrome puts the startup id on the window it opens for this request, however many windows it has and opens
    os.environ["BROWSER_AGENT_CHROME_ENV"] = json.dumps({**more, "DESKTOP_STARTUP_ID": str(task["startup"])})
    spec = importlib.util.spec_from_file_location("opencode_browser_agent", task["server"])
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    with agent.PairingLock():
        agent.require_audio_boundary("managed")
        agent.profile_identity("managed")
        agent.spawn_chrome([agent.CHROME_BIN, f"--profile-directory={agent.ROLES['managed']['dir']}", "--no-first-run",
                            "--no-default-browser-check", "--hide-crash-restore-bubble",       # (the panel opens its pages again itself)
                            "--new-window", "--", str(task["url"])], "managed")


if __name__ == "__main__":
    try:
        main()
        answer = {"ok": True}
    except BaseException as error:  # noqa: BLE001 - said to whoever asked, in the launcher's words
        answer = {"ok": False, "error": f"{getattr(error, 'code', type(error).__name__)}: {error}"[:400]}
    print(json.dumps(answer, ensure_ascii=False), flush=True)
    os._exit(0)                 # its threads watch the Chrome it started; Chrome has a scope of its own

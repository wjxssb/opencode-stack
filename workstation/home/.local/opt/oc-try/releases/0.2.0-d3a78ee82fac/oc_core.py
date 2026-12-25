"""OpenCode's own source, for a change to OpenCode itself (the commands `oc-try core …`):

    source DIR [--branch NAME]     a working copy of the source of the version that runs now, with its packages
    build [DIR] [--version V]      builds a working copy; the folder it answers with is what `apply --runtime` takes
    stage BUILD                    a release of that build, beside the one in use (`apply` does it, once the person has said yes)

`source` and `build` write in the folders they are given and nowhere else, so they run in OpenCode's shell like any command. What runs is known from
source-binding.json in the release in use; a build goes on from that commit, or what was changed since would be lost with it."""
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

STAGER = "opencode-remote-ssh/ops/build_stage.py"  # the one place that knows how a release is put together
RECEIPT, SPARE_GB = "build.json", 5


class No(Exception):
    """Refused; nothing was changed."""


def git(at, *args):
    done = subprocess.run(["git", "-C", at, *args], capture_output=True, text=True)
    if done.returncode:
        raise No("git %s in %s: %s" % (args[0], at, done.stderr.strip()[-400:]))
    return done.stdout.strip()


def has(at, commit):
    return subprocess.run(["git", "-C", at, "cat-file", "-e", commit + "^{commit}"], capture_output=True).returncode == 0


def sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(*path):
    with open(os.path.join(*path)) as f:
        return json.load(f)


def in_use(link):
    """(release, its source-binding.json) of the version `current` points to."""
    release = os.path.realpath(link)
    try:
        binding = read(release, "source-binding.json")
        binding["core"]["source_commit"], binding["core"]["version"]
        return release, binding
    except (OSError, ValueError, KeyError, TypeError):
        raise No("%s does not say what source it was built from (source-binding.json)" % release)


def repository(binding):
    """The repository that holds the source of what runs."""
    commit, told = binding["core"]["source_commit"], binding.get("source") or {}
    places = [told.get("repository"), told.get("path")]
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        places.append(read(binding["sourceInventory"])["source"]["path"])
    for at in filter(None, places):
        if os.path.isdir(at) and has(at, commit):
            return git(at, "rev-parse", "--path-format=absolute", "--git-common-dir")
    raise No("the source of the version that runs (commit %s) is in none of: %s" % (commit, ", ".join(filter(None, places)) or "no place is noted"))


def bun(env):
    at = shutil.which("bun", path=env.get("PATH")) or os.path.join(os.path.expanduser("~"), ".bun/bin/bun")
    if not os.access(at, os.X_OK):
        raise No("bun is not here; OpenCode is built with it")
    return at


def packages(where, ours=False):
    """Its packages, all that its lock file names, and whole. bun, stopped on the way, leaves some with half their files and takes them for whole the next
    time: so it is noted, beside the copy's own git files, that they are being put in, and those of a copy that still says so are taken out first."""
    note, wanted = os.path.join(git(where, "rev-parse", "--absolute-git-dir"), "oc-try-packages"), sha(os.path.join(where, "bun.lock"))
    there = open(note).read() if os.path.exists(note) else "" if ours else None  # None: a copy made some other way, whose packages are its maker's
    if there == wanted:
        return
    if there == "":
        for at, dirs, _ in os.walk(where):
            if "node_modules" in dirs:
                dirs.remove("node_modules")
                shutil.rmtree(os.path.join(at, "node_modules"))
    if there is not None:
        open(note, "w").close()
    done = subprocess.run([bun(os.environ), "install", "--frozen-lockfile"], cwd=where, capture_output=True, text=True)
    if done.returncode:
        raise No("the working copy is in %s, but its packages could not be put in: %s" % (where, done.stderr.strip()[-600:]))
    if there is not None:
        with open(note, "w") as f:
            f.write(wanted)


def begun(where, repo, binding):
    """The branch of a working copy that `source` made in this folder before; refused for any other folder."""
    why = "is there already, and is not a working copy of the version that runs"
    with contextlib.suppress(No):
        own, common = git(where, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").splitlines()
        if git(where, "rev-parse", "--show-toplevel") == os.path.realpath(where) and common == repo != own:
            index = git(where, "rev-parse", "--path-format=absolute", "--git-path", "index")
            if os.path.exists(index) and not os.path.exists(index + ".lock"):
                goes_on(where, git(where, "rev-parse", "HEAD"), binding)
                return git(where, "rev-parse", "--abbrev-ref", "HEAD")
            why = "was stopped while its files were written"
    raise No("%s %s: give a new folder" % (where, why))


def source(where, branch, link):
    release, binding = in_use(link)
    where, commit, repo = os.path.abspath(os.path.expanduser(where)), binding["core"]["source_commit"], repository(binding)
    if os.path.exists(where) and (not os.path.isdir(where) or os.listdir(where)):
        branch = begun(where, repo, binding)  # stopped while its packages came in: they are brought in now, what else is in it stays
    else:
        os.makedirs(os.path.dirname(where), exist_ok=True)
        branch = branch or "self-" + time.strftime("%Y%m%d-%H%M%S")
        git(repo, "worktree", "add", "-q", "-b", branch, where, commit)
    packages(where, ours=True)
    return {"folder": where, "branch": branch, "commit": commit, "version": binding["core"]["version"], "repository": repo,
            "tests": "cd packages/<name> && bun run test <files>; bun run typecheck (never `bun test` alone: it is refused, it would write in your own folders)",
            "next": "change it, test it, commit it, then: oc-try core build %s" % where}


def following(version, releases):
    """The version after the newest of its line that was ever made into a release."""
    line, last = re.fullmatch(r"(.*?)(\d+)", version, re.S).groups() if re.search(r"\d$", version) else (version + ".", "0")
    seen = [int(last)]
    for name in os.listdir(releases) if os.path.isdir(releases) else ():
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            v = read(releases, name, "source-binding.json")["core"]["version"]
            if v.startswith(line) and v[len(line):].isdigit():
                seen.append(int(v[len(line):]))
    return line + str(max(seen) + 1)


def goes_on(at, head, binding):
    """The commits a build of `head` adds to the version that runs; refused where it lacks some of it."""
    commit = binding["core"]["source_commit"]
    if not has(at, commit) or subprocess.run(["git", "-C", at, "merge-base", "--is-ancestor", commit, head], capture_output=True).returncode:
        raise No("this source does not go on from the version that runs (%s, commit %s): what was changed there would be lost. Bring it in first: git merge %s" % (
            binding["core"]["version"], commit[:10], commit[:10]))
    return git(at, "log", "--reverse", "--format=%h %s", "%s..%s" % (commit, head)).splitlines()


def build(where, version, link):
    release, binding = in_use(link)
    top = git(os.path.abspath(os.path.expanduser(where)), "rev-parse", "--show-toplevel")
    cli = os.path.join(top, "packages/cli")
    if not os.path.isfile(os.path.join(cli, "script/build.ts")):
        raise No("%s is not a working copy of OpenCode's source (oc-try core source DIR makes one)" % top)
    if git(top, "status", "--porcelain"):
        raise No("commit first: a version is known by the commit it was built from")
    head = git(top, "rev-parse", "HEAD")
    commits = goes_on(top, head, binding)
    packages(top)
    version = version or following(binding["core"]["version"], os.path.dirname(release))
    label = head[:7] + re.sub(r"^[0-9a-f]+", "", str(binding["core"].get("build") or ""))
    out, env = os.path.join(top + ".build", head[:12]), {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE_")}
    env.update(OPENCODE_VERSION=version, OPENCODE_BUILD=label, PATH=os.path.dirname(bun(env)) + os.pathsep + env.get("PATH", "/usr/bin:/bin"))
    os.makedirs(out, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(os.path.join(out, RECEIPT))
    log, began = out + ".log", time.time()
    with open(log, "w") as f:
        code = subprocess.run([bun(env), "script/build.ts", "--single", "--skip-install", "--outdir=" + os.path.join(out, "dist")], cwd=cli, env=env, stdout=f, stderr=subprocess.STDOUT).returncode
    if code:
        with open(log, errors="replace") as f:
            raise No("the build ended with %s. The end of %s:\n%s" % (code, log, f.read()[-1800:].strip()))
    made = [os.path.join(out, "dist", d, "bin/opencode") for d in os.listdir(os.path.join(out, "dist"))]
    binary = next((p for p in made if os.access(p, os.X_OK)), None)
    if not binary:
        raise No("the build ended well and left no program in %s; see %s" % (os.path.join(out, "dist"), log))
    if git(top, "rev-parse", "HEAD") != head or git(top, "status", "--porcelain"):
        raise No("the source changed while it was built; build it again")
    with tempfile.TemporaryDirectory(prefix="own-", dir=out) as own:  # it opens its log before it says a word, and in OpenCode's shell its own folders are read-only
        told = subprocess.run([binary, "--version"], env={**env, **{"XDG_%s_HOME" % k: own for k in ("DATA", "STATE", "CACHE", "CONFIG")}}, capture_output=True, text=True, timeout=60)
    if version not in told.stdout or label not in told.stdout:
        raise No("the program says it is %r, not %s (%s)%s" % (told.stdout.strip()[:200], version, label, told.stderr.strip()[-600:] and "; and it says: " + told.stderr.strip()[-600:]))
    receipt = {"schema": "opencode.self-build/v1", "status": "PASS_BUILD_SOURCE_UNCHANGED", "source": top, "repository": git(top, "rev-parse", "--path-format=absolute", "--git-common-dir"),
               "head": head, "base": binding["core"]["source_commit"], "commits": commits, "version": version, "build": label, "binary": binary, "binarySHA256": sha(binary),
               "elapsed_s": round(time.time() - began, 1)}
    with open(os.path.join(out, RECEIPT), "w") as f:
        json.dump(receipt, f, indent=1, ensure_ascii=False)
    return {"folder": out, "version": version, "commits": commits, "elapsed_s": receipt["elapsed_s"], "next": 'self_change {"op":"apply","runtime":"%s","summary":"…"}' % out}


def built(folder):
    """The receipt of a folder `build` answered with, or None; refused when the program is no longer the one it names."""
    try:
        r = read(folder, RECEIPT)
        r["binary"], r["binarySHA256"], r["head"], r["version"], r["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not os.path.isfile(r["binary"]) or sha(r["binary"]) != r["binarySHA256"]:
        raise No("the program in %s is no longer the one that was built; build it again" % folder)
    return r


def stage(folder, link, home):
    """The release in use, copied, with the new program in it. Neither `current` nor the service is touched. -> the release folder"""
    if os.path.dirname(folder) == os.path.dirname(os.path.realpath(link)) and os.path.isfile(os.path.join(folder, "bin/opencode")):
        return folder
    r = built(folder)
    if not r:
        raise No("%s is not what `oc-try core build` made" % folder)
    release, binding = in_use(link)
    releases, top = os.path.dirname(release), r["source"]
    commits = goes_on(top if os.path.isdir(top) else r["repository"], r["head"], binding)
    for name in os.listdir(releases):  # made before, and not taken into use
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            b = read(releases, name, "source-binding.json")
            if b["core"]["binary_sha256"] == r["binarySHA256"] and b["previous"]["release"] == release:
                return os.path.join(releases, name)
    if git(top, "rev-parse", "HEAD") != r["head"] or git(top, "status", "--porcelain"):
        raise No("%s has changed since it was built; build it again" % top)
    spec = importlib.util.spec_from_file_location("build_stage", os.path.join(home, STAGER))
    if not spec or not os.path.isfile(spec.origin):
        raise No("%s is not here: it puts a release together" % os.path.join(home, STAGER))
    s = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s)
    size = sum(f["size"] for f in read(release, s.MANIFEST)["files"])
    if shutil.disk_usage(releases).free < size + (SPARE_GB << 30):
        raise No("a release takes %.1f GB, and so much is not free here" % (size / 1e9))
    path, out = type(s.TASK), os.path.join(folder, "stage-" + time.strftime("%Y%m%dT%H%M%S"))
    before = os.umask(0o077)
    try:
        os.mkdir(out)
        about = {"path": top, "repository": r["repository"], "commit": r["head"], "base": binding["core"]["source_commit"], "commits": commits,
                 "changed": git(top, "diff", "--name-only", binding["core"]["source_commit"], r["head"]).splitlines()}
        inventory = {"source": about, "files": s.source_inventory(path(top)), "buildReceipt": os.path.join(folder, RECEIPT)}
        s.private_json(path(out, "source.json"), inventory)
        new = {"schema": "opencode.ssh.native-build/v2", "status": r["status"], "binary": r["binary"], "sourceDigest": hashlib.sha256(s.canonical(inventory)).hexdigest(),
               "sourceInventory": os.path.join(out, "source.json"), "source": {k: about[k] for k in ("path", "repository")},
               "core": {"binary_sha256": r["binarySHA256"], "source_commit": r["head"], "version": r["version"], "build": r["build"]}}
        done = s.stage(path(release), path(r["binary"]), new, path(out), path(releases))
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        raise No("the release could not be made: %s" % e)
    finally:
        os.umask(before)
        shutil.rmtree(os.path.join(out, "staged-release"), ignore_errors=True)  # left behind only when it failed
    if os.path.realpath(link) != release:
        raise No("another version was put in force meanwhile; the release made for this one is %s" % done["release"])
    return done["release"]

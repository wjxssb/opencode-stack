#!/usr/bin/env bash
# Old machine, after tools/snapshot.py and a commit: push the commit and upload the snapshot's new packs.
#
#   tools/publish.sh snapshot-YYYYMMDD-HHMM
#
# Creates the private repository on first use, pushes main, creates the release named after the snapshot tag (on the
# pushed commit) and uploads every pack that manifest/packs.json assigns to that tag and the release does not have yet.
# Finally checks that every pack the snapshot needs is on GitHub with the right size.
set -euo pipefail
here="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$here"
tag="${1:?usage: tools/publish.sh snapshot-YYYYMMDD-HHMM}"
repo="$(python3 -I -c 'import json; print(json.load(open("manifest/components.json"))["repo"])')"

[ -z "$(git status --porcelain)" ] || { echo "commit the snapshot first (git status is not clean)" >&2; exit 1; }
[ "$(python3 -I -c 'import json; print(json.load(open("manifest/snapshot.json"))["tag"])')" = "$tag" ] \
  || { echo "manifest/snapshot.json is not snapshot $tag" >&2; exit 1; }

if ! gh repo view "$repo" >/dev/null 2>&1; then
  gh repo create "$repo" --public --description "A complete OpenCode environment: workstation snapshot + installer (any user), GPU node services, Galaxy Watch client"
fi
git -C .. remote get-url origin >/dev/null 2>&1 || git -C .. remote add origin "https://github.com/$repo.git"
git push -u origin main

if ! gh release view "$tag" --repo "$repo" >/dev/null 2>&1; then
  python3 -I tools/gen_docs.py --release-notes > .build/release-notes.md
  gh release create "$tag" --repo "$repo" --target "$(git rev-parse HEAD)" --title "$tag" --notes-file .build/release-notes.md
fi

have="$(gh release view "$tag" --repo "$repo" --json assets --jq '.assets[] | "\(.name) \(.size)"')"
python3 -I - "$tag" <<'PY' > .build/upload-list
import json, sys
for p in json.load(open('manifest/packs.json'))['packs']:
    if p['release'] == sys.argv[1]:
        print(p['name'], p['size'])
PY
while read -r name size; do
  if grep -qx "$name $size" <<<"$have"; then
    echo "already uploaded: $name"
  else
    echo "uploading $name ($size bytes)"
    gh release upload "$tag" ".build/packs/$name" --repo "$repo" --clobber
  fi
done < .build/upload-list

echo "checking every pack the snapshot needs"
python3 -I - "$repo" <<'PY'
import json, subprocess, sys
repo = sys.argv[1]
snap = json.load(open('manifest/snapshot.json'))
packs = {p['name']: p for p in json.load(open('manifest/packs.json'))['packs']}
assets = {}
for tag in sorted({packs[n]['release'] for n in snap['packs_needed']}):
    out = subprocess.run(['gh', 'release', 'view', tag, '--repo', repo, '--json', 'assets'], check=True,
                         capture_output=True, text=True).stdout
    for a in json.loads(out)['assets']:
        assets[(tag, a['name'])] = a['size']
bad = [n for n in snap['packs_needed'] if assets.get((packs[n]['release'], n)) != packs[n]['size']]
if bad:
    sys.exit(f'missing or wrong size on GitHub: {bad}')
print(f"ok: {len(snap['packs_needed'])} packs, {sum(packs[n]['size'] for n in snap['packs_needed']) / 2**30:.2f} GiB")
PY

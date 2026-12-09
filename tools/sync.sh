#!/bin/bash
# Copy the add-on from the project's own repository into this one, ready for a release commit and tag.
# Usage: tools/sync.sh /path/to/qgis-training
# It copies only precinct-maker-plugin/precinct_maker (without __pycache__) and the add-on's LICENSE, from the
# private checkout's committed main, never from uncommitted work.
set -euo pipefail
src="${1:?usage: tools/sync.sh /path/to/qgis-training}"
here="$(cd "$(dirname "$0")/.." && pwd)"
branch="$(git -C "$src" branch --show-current)"
[ "$branch" = "main" ] || { echo "The project's checkout is on '$branch', not main." >&2; exit 1; }
[ -z "$(git -C "$src" status --porcelain -- precinct-maker-plugin/precinct_maker)" ] ||
  { echo "precinct_maker has uncommitted changes in $src: commit them first." >&2; exit 1; }
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
git -C "$src" archive HEAD precinct-maker-plugin/precinct_maker | tar -x -C "$tmp"
rsync -a --delete --exclude '__pycache__/' --exclude '*.pyc' "$tmp/precinct-maker-plugin/precinct_maker/" "$here/precinct_maker/"
cp "$here/precinct_maker/LICENSE" "$here/LICENSE"
version="$(sed -n 's/^version=//p' "$here/precinct_maker/metadata.txt" | head -n1)"
echo "Copied precinct_maker $version from $(git -C "$src" rev-parse --short HEAD). Next:"
echo "  git add -A && git commit -m \"Release $version\" && git tag v$version && git push origin main v$version"

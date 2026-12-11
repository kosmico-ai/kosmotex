#!/usr/bin/env bash
# Fetch the pinned TeX Live source, only the parts a pdfTeX build needs.
# Usage: scripts/fetch-source.sh <destination>
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
commit="$(cat "$repo_root/TEXLIVE_SOURCE_COMMIT")"
destination="${1:?destination directory}"

if [ -d "$destination/.git" ] && [ "$(git -C "$destination" rev-parse HEAD)" = "$commit" ]; then
  git -C "$destination" checkout -q -- . && git -C "$destination" clean -qfd
  exit 0
fi
rm -rf "$destination"
git init -q "$destination"
git -C "$destination" remote add origin https://github.com/TeX-Live/texlive-source.git
git -C "$destination" sparse-checkout set --no-cone \
  '/*' '!/*/' '/m4/' '/build-aux/' '/am/' '/auxdir/' '/doc/' \
  '/libs/Makefile*' '/libs/configure*' '/libs/am/' '/libs/m4/' \
  '/libs/zlib/' '/libs/libpng/' '/libs/xpdf/' '/libs/pplib/' \
  '/texk/Makefile*' '/texk/configure*' '/texk/am/' '/texk/m4/' \
  '/texk/kpathsea/' '/texk/web2c/' \
  '/utils/Makefile*' '/utils/configure*' '/utils/am/' '/utils/m4/'
git -C "$destination" fetch -q --depth 1 --filter=blob:none origin "$commit"
git -C "$destination" checkout -q FETCH_HEAD

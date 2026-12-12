#!/usr/bin/env bash
# Build KosmoTeX: pdfTeX from the pinned TeX Live source plus the checkpoint patch.
# Usage: scripts/build.sh            -> dist/kosmotex-<target triple>
# Environment: WORK (default .work), JOBS (default: CPU count).
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
work="${WORK:-$repo_root/.work}"
jobs="${JOBS:-$(getconf _NPROCESSORS_ONLN)}"

case "$(uname -s)-$(uname -m)" in
  Darwin-arm64) triple=aarch64-apple-darwin ;;
  Darwin-x86_64) triple=x86_64-apple-darwin ;;
  Linux-x86_64) triple=x86_64-unknown-linux-gnu ;;
  Linux-aarch64) triple=aarch64-unknown-linux-gnu ;;
  *) echo "Unsupported platform: $(uname -s) $(uname -m)" >&2; exit 1 ;;
esac

"$repo_root/scripts/fetch-source.sh" "$work/source"
git -C "$work/source" apply "$repo_root/patches/kosmotex.patch"
cp "$repo_root/src/kosmotex-checkpoint.c" "$work/source/texk/web2c/lib/"

# Apple clang on macOS; the system compiler elsewhere. Unrelated compiler and
# linker settings from the environment (Homebrew GCC, extra -L paths) break
# TeX Live's configure.
if [ "$(uname -s)" = Darwin ]; then export CC=clang CXX=clang++; fi
unset CFLAGS CXXFLAGS LDFLAGS CPPFLAGS

rm -rf "$work/build"
mkdir -p "$work/build"
cd "$work/build"
# configure takes the system's copy of any library missing from the sparse
# checkout, and those in turn require the system's kpathsea, libpng and zlib,
# which would tie the binary to whatever TeX or Homebrew install built it.
# Refuse every system library: pdfTeX's own are built and linked statically.
without_system=()
for library in $("$work/source/configure" --help | grep -o -- '--with-system-[a-z0-9]*' | sort -u); do
  without_system+=("--without-${library#--with-}")
done
"$work/source/configure" -C --disable-all-pkgs --enable-pdftex --without-x --disable-shared \
  "${without_system[@]}" > configure.log 2>&1 \
  || { tail -40 configure.log; exit 1; }
# The top-level make only configures; build the pieces pdfTeX needs in order.
make > make-configure.log 2>&1 || { tail -40 make-configure.log; exit 1; }
for directory in texk/kpathsea libs/zlib libs/libpng libs/xpdf libs/pplib; do
  make -C "$directory" -j"$jobs" > "make-$(basename "$directory").log" 2>&1 \
    || { tail -40 "make-$(basename "$directory").log"; exit 1; }
done
make -C texk/web2c -j"$jobs" pdftex > make-pdftex.log 2>&1 || { tail -40 make-pdftex.log; exit 1; }

mkdir -p "$repo_root/dist"
cp texk/web2c/pdftex "$repo_root/dist/kosmotex-$triple"
strip "$repo_root/dist/kosmotex-$triple" 2>/dev/null || true

# The binary ships inside other apps: it may load only the OS's own libraries.
if [ "$(uname -s)" = Darwin ]; then
  libraries="$(otool -L "$repo_root/dist/kosmotex-$triple" | tail -n +2 | awk '{print $1}')"
  foreign="$(echo "$libraries" | grep -v -E '^/usr/lib/|^/System/' || true)"
else
  libraries="$(ldd "$repo_root/dist/kosmotex-$triple" | awk '{print $1}')"
  foreign="$(echo "$libraries" | grep -v -E '^(linux-vdso|/lib.*/ld-linux|ld-linux|libc|libm|libdl|libpthread|librt|libstdc\+\+|libgcc_s)\b' || true)"
fi
if [ -n "$foreign" ]; then
  echo "dist/kosmotex-$triple links libraries outside the OS:" >&2
  echo "$foreign" >&2
  exit 1
fi
"$repo_root/dist/kosmotex-$triple" --version | head -1
echo "Built dist/kosmotex-$triple"

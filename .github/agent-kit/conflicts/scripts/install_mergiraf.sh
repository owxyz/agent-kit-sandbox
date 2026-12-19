#!/bin/sh
# Install a pinned mergiraf release for the P3.7 syntax-aware merge, on Linux x86_64 runners.
# Usage: install_mergiraf.sh <dir>   (puts <dir>/mergiraf on disk; the caller adds <dir> to PATH)
#
# Pinned by version and SHA-256. The hash was taken from the release asset on 2026-11-10
# (trust on first use: mergiraf publishes no checksum file for this release). Bump both
# together through a reviewed PR.
set -eu
VERSION="0.20.0"
ASSET="mergiraf_x86_64-unknown-linux-gnu.tar.gz"
SHA256="4341127da8d1da29eced669fbacc1e5d6e530115098de0b82cc9dc551a1acf37"
URL="https://codeberg.org/mergiraf/mergiraf/releases/download/v${VERSION}/${ASSET}"

dir="${1:?usage: install_mergiraf.sh <dir>}"
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) ;;
  *) echo "install_mergiraf: only Linux x86_64 is pinned; got $(uname -s)-$(uname -m)" >&2; exit 2 ;;
esac
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
curl -fsSL --proto '=https' --retry 3 -o "$work/$ASSET" "$URL"
echo "$SHA256  $work/$ASSET" | sha256sum -c - >/dev/null || { echo "install_mergiraf: SHA-256 mismatch" >&2; exit 2; }
mkdir -p "$dir"
tar -xzf "$work/$ASSET" -C "$work" mergiraf
install -m 0755 "$work/mergiraf" "$dir/mergiraf"
"$dir/mergiraf" --version

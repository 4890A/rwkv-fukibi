#!/bin/bash
# Packs the add-on with its engines and weights into rwkv_fukibi.ankiaddon.
#
#   ./package.sh <engines folder> [output file]
#
# The engines folder is the content of the branch engines:
#   rwkv-sim-<system>-<cpu>[.exe]  the engine (engine/), built by .github/workflows/engines.yml
#   rwkv-sim-wasm.wasm             the same as WebAssembly, for systems that start no programs
#   sm113.bin sm130io.bin sm99.bin the Instant models of Small, Tiny and Big,
#   sm118.bin sm130th.bin          the two-head models of Small and Tiny,
#   sm92.bin                       preserved legacy Small two-head model,
#   legacy.bin                     Big's two-head model (RWKV_trained_on_5000_10000.bin),
#   <model>.time_head.f32.bin      each model's answer-time head (Card Info).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ENGINES=${1:?usage: package.sh <engines folder> [output file]}
OUT=${2:-rwkv_fukibi.ankiaddon}
case "$OUT" in /*) ;; *) OUT="$PWD/$OUT" ;; esac  # (realpath on macOS wants the file to exist)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cp "$HERE"/LICENSE "$HERE"/WEIGHTS-NOTICE.md "$HERE"/rwkv_review/*.py "$HERE"/rwkv_review/*.js "$HERE"/rwkv_review/config.json "$HERE"/rwkv_review/config.md "$HERE"/rwkv_review/manifest.json "$WORK/"
mkdir -p "$WORK/bin" "$WORK/models"
cp "$ENGINES"/rwkv-sim-* "$WORK/bin/"
cp "$ENGINES"/*.bin "$WORK/models/"
rm -f "$OUT"
(cd "$WORK" && zip -q -9 -r "$OUT" .)
ls -la "$OUT"

#!/bin/bash
# Builds the engine, rwkv-sim, for one target.
#
#   engine/build.sh [target]        default: the machine's own
#
# Fetches the fork's core (JSchoreels/anki at the commit in CORE_COMMIT) into engine/anki,
# applies the patches in engine/patches (each described in engine/README.md; one already
# applied is skipped, one that does not apply stops the build) and builds against it.
# Needs Rust (rustup), protoc on the PATH, and for a
# target that is not the machine's own: pip install ziglang==0.13.0 cargo-zigbuild
# (Linux and Windows targets build on Linux that way; macOS targets need a Mac).
# The result: engine/target/[<target>/]release/rwkv-sim[.exe] ($CARGO_TARGET_DIR for target/)
#
# The target wasm32-wasip1 builds the WebAssembly engine instead (engine/wasm, for
# systems where no program can be started). It needs Rust alone, on any machine.
# The result: engine/wasm/target/wasm32-wasip1/release/rwkv_sim_wasm.wasm
# ($CARGO_TARGET_DIR for engine/wasm/target)
set -euo pipefail
cd "$(dirname "$0")"
COMMIT=$(cat CORE_COMMIT)
if [ ! -e anki/.git ]; then
  git clone -q https://github.com/JSchoreels/anki anki
fi
if [ "$(git -C anki rev-parse HEAD)" != "$COMMIT" ]; then
  git -C anki checkout -q -- .
  git -C anki clean -fdq
  git -C anki fetch -q origin "$COMMIT" || git -C anki fetch -q origin
  git -C anki checkout -q "$COMMIT"
fi
git -C anki submodule update -q --init --depth 1 ftl/core-repo ftl/qt-repo
for patch in "$PWD"/patches/*.patch; do
  [ -e "$patch" ] || continue
  if git -C anki apply --reverse --check "$patch" 2>/dev/null; then
    echo "already applied: $(basename "$patch")"
  elif git -C anki apply --check "$patch"; then
    git -C anki apply "$patch"
    echo "applied: $(basename "$patch")"
  else
    echo "does not apply to the fork at $COMMIT: $(basename "$patch")" >&2
    exit 1
  fi
done
TARGET=${1:-}
if [ "$TARGET" = wasm32-wasip1 ]; then
  # The WebAssembly engine has a manifest of its own (wasm/stubs/anki) in place of the
  # fork's: the FSRS library it names must be the one the fork is built with.
  fork_fsrs=$(awk '/^\[workspace\.dependencies\.fsrs\]/ { on = 1; next } /^\[/ { on = 0 } on && /^rev *=/ { gsub(/[" ]/, ""); sub(/^rev=/, ""); print }' anki/Cargo.toml)
  wasm_fsrs=$(sed -n 's/^fsrs = .*rev = "\([0-9a-f]*\)".*/\1/p' wasm/stubs/anki/Cargo.toml)
  if [ -z "$fork_fsrs" ] || [ "$fork_fsrs" != "$wasm_fsrs" ]; then
    echo "the fork at $COMMIT builds with fsrs ${fork_fsrs:-(not found in anki/Cargo.toml)}, engine/wasm/stubs/anki/Cargo.toml names ${wasm_fsrs:-none}: bring it up to date (and engine/wasm/Cargo.lock: cargo update -p fsrs --manifest-path engine/wasm/Cargo.toml)" >&2
    exit 1
  fi
  rustup target add "$TARGET"
  # The simulation kernels are built for 128-bit SIMD (engine/wasm/src/lib.rs refuses
  # to build without). Flags given in the environment are kept.
  if [ -n "${CARGO_ENCODED_RUSTFLAGS:-}" ]; then
    export CARGO_ENCODED_RUSTFLAGS="$CARGO_ENCODED_RUSTFLAGS"$'\x1f'"-Ctarget-feature=+simd128"
  else
    export RUSTFLAGS="${RUSTFLAGS:-} -C target-feature=+simd128"
  fi
  cargo build --locked --manifest-path wasm/Cargo.toml --release --target "$TARGET"
  ls -la "${CARGO_TARGET_DIR:-wasm/target}/$TARGET/release/rwkv_sim_wasm.wasm"
  exit 0
elif [[ "$TARGET" == wasm32* ]]; then
  echo "the WebAssembly engine is built for wasm32-wasip1 only, not $TARGET" >&2
  exit 1
fi
export PROTOC_BINARY=${PROTOC_BINARY:-$(command -v protoc)}
OUT=${CARGO_TARGET_DIR:-target}
if [ -z "$TARGET" ]; then
  cargo build --release
  ls -la "$OUT"/release/rwkv-sim*
elif [[ "$TARGET" == *apple* ]]; then
  rustup target add "$TARGET"
  cargo build --release --target "$TARGET"
  ls -la "$OUT/$TARGET/release/rwkv-sim"
else
  rustup target add "$TARGET"
  cargo zigbuild --release --target "$TARGET"
  ls -la "$OUT/$TARGET/release/"rwkv-sim*
fi

#!/bin/sh

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
ulimit -n 8192 2>/dev/null || ulimit -n 4096 2>/dev/null || true
exec python3 "$SCRIPT_DIR/build_codex_release.py" "$@"

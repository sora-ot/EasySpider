#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
HOST_ARCH="$(uname -m)"
if [[ "$(uname -s)" != "Darwin" || ("$HOST_ARCH" != "arm64" && "$HOST_ARCH" != "x86_64") ]]; then
    echo "AI Studio macOS packaging requires a native arm64 or x86_64 host." >&2
    exit 1
fi

cd "$SCRIPT_DIR"
rm -rf "$SCRIPT_DIR/../ai_studio_server" "$SCRIPT_DIR/build_ai_studio_server"
PYTHON_VERSION="$($PYTHON_BIN -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PYTHON_ARCH="$($PYTHON_BIN -c 'import platform; print(platform.machine())')"
if [[ "$PYTHON_VERSION" != "3.11" || "$PYTHON_ARCH" != "$HOST_ARCH" ]]; then
    echo "AI Studio packaging requires native Python 3.11 $HOST_ARCH, found $PYTHON_VERSION $PYTHON_ARCH." >&2
    exit 1
fi

"$PYTHON_BIN" -m PyInstaller --noconfirm --clean --target-arch "$HOST_ARCH" \
    --distpath "$SCRIPT_DIR/../ai_studio_server" \
    --workpath "$SCRIPT_DIR/build_ai_studio_server" \
    ai_studio_server.spec
test -x "$SCRIPT_DIR/../ai_studio_server/ai_studio_server/ai_studio_server"
chmod 755 "$SCRIPT_DIR/../ai_studio_server/ai_studio_server/ai_studio_server"
echo "AI Studio macOS $HOST_ARCH server packaged successfully."

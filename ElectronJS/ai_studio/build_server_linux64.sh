#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if [[ "$(uname -s)" != "Linux" || "$(uname -m)" != "x86_64" ]]; then
    echo "AI Studio Linux x64 packaging requires a native Linux x86_64 host." >&2
    exit 1
fi

cd "$SCRIPT_DIR"
rm -rf "$SCRIPT_DIR/../ai_studio_server" "$SCRIPT_DIR/build_ai_studio_server"
PYTHON_VERSION="$($PYTHON_BIN -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$PYTHON_VERSION" != "3.11" ]]; then
    echo "AI Studio packaging requires Python 3.11, found $PYTHON_VERSION." >&2
    exit 1
fi

"$PYTHON_BIN" -m PyInstaller --noconfirm --clean \
    --distpath "$SCRIPT_DIR/../ai_studio_server" \
    --workpath "$SCRIPT_DIR/build_ai_studio_server" \
    ai_studio_server.spec
test -x "$SCRIPT_DIR/../ai_studio_server/ai_studio_server/ai_studio_server"
chmod 755 "$SCRIPT_DIR/../ai_studio_server/ai_studio_server/ai_studio_server"
echo "AI Studio Linux x64 server packaged successfully."

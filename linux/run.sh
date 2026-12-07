#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_PY="$SCRIPT_DIR/hanen_cursor_indicator.py"

if ! python3 -c "import PyQt5" >/dev/null 2>&1; then
    echo "[HanEn Cursor Indicator] PyQt5가 필요합니다." >&2
    echo "설치 명령: sudo apt update && sudo apt install -y python3-pyqt5 python3-ibus-1.0" >&2
    exit 1
fi

exec python3 "$APP_PY" "$@"

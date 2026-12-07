#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_SH="$SCRIPT_DIR/run.sh"

chmod +x "$SCRIPT_DIR/hanen_cursor_indicator.py" "$RUN_SH" "$SCRIPT_DIR/install.sh"

mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" "$HOME/.config/autostart"

ln -sf "$RUN_SH" "$HOME/.local/bin/hanen-cursor-indicator"

cat > "$HOME/.local/share/applications/hanen-cursor-indicator.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=HanEn Cursor Indicator
Comment=Korean/English cursor indicator for Ubuntu
Exec=$RUN_SH
Terminal=false
Categories=Utility;
StartupNotify=false
EOF

cp "$HOME/.local/share/applications/hanen-cursor-indicator.desktop" \
   "$HOME/.config/autostart/hanen-cursor-indicator.desktop"

echo "설치 완료:"
echo "  - 실행 명령: hanen-cursor-indicator"
echo "  - 앱 메뉴:   $HOME/.local/share/applications/hanen-cursor-indicator.desktop"
echo "  - 자동 실행: $HOME/.config/autostart/hanen-cursor-indicator.desktop"

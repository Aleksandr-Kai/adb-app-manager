#!/usr/bin/env bash
# Устанавливает ADB App Manager в меню приложений текущего пользователя.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$DIR/adb_app_manager.py"
mkdir -p ~/.local/bin ~/.local/share/applications ~/.local/share/icons/hicolor/scalable/apps
cat > ~/.local/bin/adb-app-manager <<EOS
#!/usr/bin/env bash
exec python3 "$DIR/adb_app_manager.py" "\$@"
EOS
chmod +x ~/.local/bin/adb-app-manager
cp "$DIR/packaging/icon.svg" ~/.local/share/icons/hicolor/scalable/apps/adb-app-manager.svg
cat > ~/.local/share/applications/adb-app-manager.desktop <<EOS
[Desktop Entry]
Type=Application
Name=ADB App Manager
Name[ru]=Управление приложениями Android
Comment=Управление приложениями Android-планшета через adb
Exec=$HOME/.local/bin/adb-app-manager
Icon=adb-app-manager
Terminal=false
Categories=Utility;
StartupWMClass=local.ADBAppManager
EOS
update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -f -t ~/.local/share/icons/hicolor 2>/dev/null || true
echo "Готово: ищите «ADB App Manager» в меню приложений или запускайте: adb-app-manager"

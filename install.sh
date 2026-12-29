#!/usr/bin/env bash
# Устанавливает ADB App Manager в меню приложений текущего пользователя.
set -e
cd "$(dirname "$0")"
python3 -B -c "import apps_core; apps_core.add_to_menu()"
echo "Готово: ищите «ADB App Manager» в меню приложений или запускайте: adb-app-manager"

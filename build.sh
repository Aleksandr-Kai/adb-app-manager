#!/usr/bin/env bash
# Собирает один исполняемый файл dist/adb-app-manager.pyz.
set -euo pipefail
cd "$(dirname "$0")"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp adb_app_manager.py apps_core.py LICENSE "$tmp"
cat > "$tmp/__main__.py" <<'EOS'
import runpy

runpy.run_module("adb_app_manager", run_name="__main__")
EOS
mkdir -p dist
python3 -m zipapp "$tmp" -c -p "/usr/bin/env python3" -o dist/adb-app-manager.pyz
echo "Готово: dist/adb-app-manager.pyz"

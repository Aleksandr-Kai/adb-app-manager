"""Работа с adb: устройства, списки пакетов, названия, действия. Без интерфейса."""
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile

USER = "0"
ADB_CANDIDATES = [
    os.environ.get("ADB"),
    shutil.which("adb"),
    os.path.expanduser("~/android-sdk/platform-tools/adb"),
]
ADB = next((p for p in ADB_CANDIDATES if p and os.path.exists(p)), "adb")

CACHE = os.path.expanduser("~/.cache/adb_app_manager/labels.json")
_aapt = sorted(glob.glob(os.path.expanduser("~/android-sdk/build-tools/*/aapt")))
AAPT = os.environ.get("AAPT") or shutil.which("aapt") or (_aapt[-1] if _aapt else None)


def adb(args, serial=None, timeout=60):
    cmd = [ADB] + (["-s", serial] if serial else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                       timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def list_devices():
    """[(serial, состояние, модель)]"""
    _, out = adb(["devices", "-l"])
    devices = []
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 2 and not line.startswith(("*", "List of devices")):
            model = next((x[6:] for x in p if x.startswith("model:")), "")
            devices.append((p[0], p[1], model))
    return devices


def parse_pkgs(out):
    return {l[8:].strip() for l in out.splitlines() if l.startswith("package:")}


def load_lists(serial):
    """({список: [(пакет, системный)]}, {пакет: путь к APK})"""
    def query(*args):
        rc, out = adb(["shell", "pm", "list", "packages", *args, "--user", USER], serial)
        if rc:
            raise RuntimeError(out or "pm list packages завершился с ошибкой")
        return out

    enabled = parse_pkgs(query())            # установленные для пользователя (вкл + откл)
    disabled = parse_pkgs(query("-d"))
    system = parse_pkgs(query("-s", "-u"))
    everything = parse_pkgs(query("-u"))     # включая удалённые для пользователя
    paths = {m.group(2): m.group(1) for m in
             re.finditer(r"^package:(.+)=([^=\s]+)\s*$", query("-f", "-u"), re.M)}
    groups = {"installed": enabled - disabled, "disabled": disabled,
              "removed": everything - enabled}
    return {k: [(p, p in system) for p in sorted(v)] for k, v in groups.items()}, paths


# ---------- названия ----------

def load_cache():
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_cache(labels):
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump(labels, f, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


def fetch_label(serial, apk):
    """Скачать APK во временную папку и достать название через aapt."""
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "a.apk")
        rc, _ = adb(["pull", apk, dst], serial, timeout=180)
        if rc != 0 or not os.path.exists(dst):
            return ""
        out = subprocess.run([AAPT, "dump", "badging", dst], capture_output=True,
                             text=True, errors="replace", timeout=60).stdout
    labels = dict(re.findall(r"application-label(?:-([\w-]+))?:'(.*)'", out))
    return (labels.get("ru") or labels.get("") or labels.get("en")
            or next(iter(labels.values()), ""))


# ---------- действия ----------

COMMANDS = {
    "disable": ["shell", "pm", "disable-user", "--user", USER],
    "enable": ["shell", "pm", "enable", "--user", USER],
    "uninstall": ["shell", "pm", "uninstall", "--user", USER],
    "restore": ["shell", "cmd", "package", "install-existing", "--user", USER],
}


def run_action(serial, act, pkg, is_system):
    """(успех, вывод adb)"""
    cmd = COMMANDS[act]
    if act == "uninstall" and not is_system:
        cmd = ["shell", "pm", "uninstall"]  # пользовательское — удалить полностью
    rc, out = adb(cmd + [pkg], serial)
    ok = rc == 0 and not any(w in out for w in ("Exception", "Failure", "Error"))
    return ok, out.replace("\n", " ")[:150]


def pull_apk(serial, pkg, fallback_path, dest):
    """Сохранить APK (все части) в папку dest. (успех, сообщение)"""
    _, out = adb(["shell", "pm", "path", "--user", USER, pkg], serial)
    paths = [l[8:].strip() for l in out.splitlines() if l.startswith("package:")]
    if not paths and fallback_path:  # удалённое для пользователя
        paths = [fallback_path]
    if not paths:
        return False, "путь к APK не найден"
    if len(paths) == 1:
        targets = [(paths[0], os.path.join(dest, pkg + ".apk"))]
    else:  # split APK: все части в отдельную папку
        folder = os.path.join(dest, pkg)
        os.makedirs(folder, exist_ok=True)
        targets = [(x, os.path.join(folder, os.path.basename(x))) for x in paths]
    for src, dst in targets:
        rc, out = adb(["pull", src, dst], serial, timeout=600)
        if rc != 0:
            return False, out[-150:]
    return True, ""


def install(serial, files, split=False):
    """split=True: части одного приложения. (успех, вывод adb)"""
    verb = "install-multiple" if split else "install"
    rc, out = adb([verb, "-r", *files], serial, timeout=600)
    return rc == 0 and "Success" in out, out.replace("\n", " ")[-200:]

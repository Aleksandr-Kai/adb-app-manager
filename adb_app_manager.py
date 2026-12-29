#!/usr/bin/env python3
"""ADB App Manager: управление приложениями Android через adb (GTK 4).

Списки (для пользователя 0):
  * Установленные — активные пакеты
  * Отключённые   — pm disable-user (остаются на устройстве, но не работают)
  * Удалённые     — pm uninstall --user 0 (APK остаётся в системе, можно вернуть)
"""
import glob
import json
import os
import subprocess
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango  # noqa: E402

import apps_core as core  # noqa: E402

APP_ID = "local.ADBAppManager"
SETTINGS = Path(GLib.get_user_config_dir()) / "adb-app-manager" / "settings.json"

TABS = {"installed": "Установленные", "disabled": "Отключённые", "removed": "Удалённые"}
ACTIONS = {
    "installed": [("disable", "Отключить"), ("pull", "Скачать APK…"), ("uninstall", "Удалить")],
    "disabled": [("enable", "Включить"), ("pull", "Скачать APK…"), ("uninstall", "Удалить")],
    "removed": [("restore", "Восстановить"), ("pull", "Скачать APK…")],
}
KINDS = ["Все приложения", "Пользовательские", "Системные"]

# Палитры те же, что в Android Log Reader.
DARK = {
    "bg": "#1b1d21", "bg2": "#1b1d22", "fg": "#d5d8de", "dim": "#8a909b", "sel": "#34507a",
    "user": "#7ccf83", "system": "#8f96a3", "disabled": "#f0c04c", "removed": "#ff7b72",
    "tags": ["#7fc8f8", "#f6a97a", "#9ddb8a", "#d6a4f5", "#f2d06b", "#6fdcc8",
             "#f59ab5", "#a9b8ff", "#c8d46a", "#e8b39a", "#7ee0a8", "#d9b8d4"],
    "hit": "#ffe066",
}
LIGHT = {
    "bg": "#ffffff", "bg2": "#fffffe", "fg": "#24292f", "dim": "#666d76", "sel": "#bcd7fb",
    "user": "#1a7534", "system": "#666d76", "disabled": "#8a5a00", "removed": "#c4232c",
    "tags": ["#0b62a4", "#a34a08", "#2d7a1f", "#7d3ab0", "#7d6200", "#0a7566",
             "#b02a5b", "#4350c0", "#5c6a00", "#94502f", "#15774a", "#84467c"],
    "hit": "#ffd633",
}


def build_css(p):
    css = [f"""
    .apps {{ background: {p['bg']}; color: {p['fg']}; }}
    .apps listview, .apps row {{ background: {p['bg']}; color: {p['fg']}; }}
    .apps row:hover {{ background: alpha({p['fg']}, 0.07); }}
    .apps row:selected {{ background: {p['sel']}; }}
    .apps row > cell {{ padding: 0; border: none; }}
    .apps label.cell {{ padding: 1px 6px; font-family: monospace; font-size: 10pt; }}
    .apps label.dim {{ color: {p['dim']}; }}
    .apps label.badge {{ font-weight: bold; color: {p['bg']}; }}
    .apps label.badge.user {{ background: {p['user']}; }}
    .apps label.badge.system {{ background: {p['system']}; }}
    .apps label.tint.disabled {{ background: alpha({p['disabled']}, 0.08); }}
    .apps label.tint.removed {{ background: alpha({p['removed']}, 0.12); }}
    .apps label.name.disabled {{ color: {p['disabled']}; }}
    .apps label.name.removed {{ color: {p['removed']}; }}
    .details, .details text {{ background: {p['bg']}; color: {p['fg']};
                               font-family: monospace; font-size: 10pt; }}
    .details.repaint, .details.repaint text {{ background: {p['bg2']}; }}
    .status {{ padding: 4px 10px; }}
    """]
    for i, color in enumerate(p["tags"]):
        css.append(f".apps label.t{i} {{ color: {color}; }}")
    return "\n".join(css)


class Row(GObject.Object):
    def __init__(self, pkg, label, system):
        super().__init__()
        self.pkg, self.label, self.system = pkg, label, system


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="ADB App Manager")
        try:
            self.settings = json.loads(SETTINGS.read_text())
        except (OSError, ValueError):
            self.settings = {}
        self.set_default_size(self.settings.get("width", 1100),
                              self.settings.get("height", 700))
        if self.settings.get("maximized"):
            self.maximize()

        self.devices, self.serial = [], None
        self.data, self.paths = {k: [] for k in TABS}, {}
        self.labels = core.load_cache()
        self.label_gen = 0
        self.tab, self.busy, self.updating = "installed", False, False
        self.query, self.message, self.progress = "", "", ""
        self.colors = self.settings.get("colors", True)

        self.css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.palette = DARK
        self.build_actions()
        self.build_ui()
        self.apply_palette()
        self.connect("map", lambda *_: self.apply_palette())
        Gtk.Settings.get_default().connect(
            "notify::gtk-theme-name", lambda *_: GLib.idle_add(self.apply_palette))
        self.connect("close-request", self.on_close)
        self.refresh()

    # ------------------------------------------------------------ интерфейс

    def build_actions(self):
        self.actions = {}
        for name, callback, accels in (
            ("refresh", self.refresh, ["F5", "<Control>r"]),
            ("export", self.export, ["<Control>s"]),
            ("install", self.install_apk, ["<Control>o"]),
            ("install-dir", self.install_dir, []),
            ("find", lambda: self.search.grab_focus(), ["<Control>f"]),
            ("copy", self.copy_names, []),
            ("add-to-menu", self.add_to_menu, []),
            ("disable", lambda: self.run_action("disable"), []),
            ("enable", lambda: self.run_action("enable"), []),
            ("uninstall", lambda: self.run_action("uninstall"), []),
            ("restore", lambda: self.run_action("restore"), []),
            ("pull", lambda: self.run_action("pull"), []),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, cb=callback: cb())
            self.add_action(action)
            self.actions[name] = action
            self.get_application().set_accels_for_action("win." + name, accels)

        colors = Gio.SimpleAction.new_stateful(
            "colors", None, GLib.Variant.new_boolean(self.colors))
        colors.connect("change-state", self.on_colors)
        self.add_action(colors)
        help_action = Gio.SimpleAction.new("color-help", None)
        help_action.connect("activate", lambda *_: self.color_help())
        self.add_action(help_action)
        self.get_application().set_accels_for_action("win.color-help", ["F1"])

    def on_colors(self, action, value):
        action.set_state(value)
        self.colors = value.get_boolean()
        self.fill()

    def color_help(self):
        p = self.palette

        def span(text, fg=None, bg=None):
            attrs = (f' foreground="{fg}"' if fg else "") + (f' background="{bg}"' if bg else "")
            return f"<span font_family='monospace'{attrs}>{text}</span>"

        tags = p["tags"]
        rows = [
            (span(" П ", p["bg"], p["user"]), "пользовательское приложение"),
            (span(" С ", p["bg"], p["system"]), "системное приложение"),
            (span("Название", p["disabled"]), "приложение отключено"),
            (span("Название", p["removed"]), "удалено для пользователя, можно восстановить"),
            (span("текст", "#1b1d21", p["hit"]), "совпадение с поиском"),
            (span("com.google.…", tags[0]) + "\n" + span("com.example.…", tags[1]),
             "цвет пакета различает только производителя (начало имени). "
             "О состоянии приложения он не говорит, у разных производителей "
             "цвета могут совпадать. Отключается в меню."),
        ]
        grid = Gtk.Grid(row_spacing=10, column_spacing=14, css_classes=["apps"])
        for i, (sample, meaning) in enumerate(rows):
            grid.attach(Gtk.Label(label=sample, use_markup=True, xalign=0,
                                  margin_start=12, margin_top=12 if i == 0 else 0,
                                  margin_bottom=12 if i == len(rows) - 1 else 0), 0, i, 1, 1)
            grid.attach(Gtk.Label(label=meaning, xalign=0, wrap=True, max_width_chars=40,
                                  margin_end=12, margin_top=12 if i == 0 else 0,
                                  margin_bottom=12 if i == len(rows) - 1 else 0), 1, i, 1, 1)
        Gtk.Window(title="Что означают цвета", transient_for=self, modal=True,
                   resizable=False, child=grid).present()

    def build_ui(self):
        def icon_button(icon, tip, action):
            return Gtk.Button(icon_name=icon, tooltip_text=tip, action_name=action)

        header = Gtk.HeaderBar()
        self.set_titlebar(header)
        self.device_drop = Gtk.DropDown.new_from_strings(["Нет устройств"])
        self.device_drop.set_tooltip_text("Устройство")
        self.device_drop.connect("notify::selected", self.on_device_selected)
        header.pack_start(self.device_drop)
        header.pack_start(icon_button("view-refresh-symbolic", "Обновить (F5)", "win.refresh"))
        header.pack_start(icon_button("list-add-symbolic", "Установить APK… (Ctrl+O)",
                                      "win.install"))

        menu = Gio.Menu()
        menu.append("Установить APK…", "win.install")
        menu.append("Установить папку (split APK)…", "win.install-dir")
        menu.append("Экспорт списков…", "win.export")
        view_menu = Gio.Menu()
        view_menu.append("Разноцветные имена пакетов", "win.colors")
        view_menu.append("Что означают цвета (F1)", "win.color-help")
        menu.append_section(None, view_menu)
        system_menu = Gio.Menu()
        system_menu.append("Добавить в меню приложений", "win.add-to-menu")
        menu.append_section(None, system_menu)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Меню"))
        header.pack_end(icon_button("document-save-symbolic",
                                    "Экспорт списков в файл (Ctrl+S)", "win.export"))

        bar = Gtk.Box(spacing=6, margin_top=6, margin_bottom=6,
                      margin_start=8, margin_end=8)
        tabs = Gtk.Box(css_classes=["linked"])
        self.tab_buttons = {}
        first = None
        for key, title in TABS.items():
            button = Gtk.ToggleButton(label=title, active=first is None)
            button.set_group(first)
            first = first or button
            button.connect("toggled", self.on_tab, key)
            tabs.append(button)
            self.tab_buttons[key] = button
        bar.append(tabs)
        self.kind_drop = Gtk.DropDown.new_from_strings(KINDS)
        self.kind_drop.set_tooltip_text("Тип приложения")
        self.kind_drop.connect("notify::selected", lambda *_: self.fill())
        bar.append(self.kind_drop)
        self.search = Gtk.SearchEntry(
            placeholder_text="Поиск по названию или пакету (Ctrl+F)", hexpand=True)
        self.search.connect("changed", lambda *_: self.on_search())
        bar.append(self.search)

        self.store = Gio.ListStore(item_type=Row)
        self.view = Gtk.ColumnView(css_classes=["apps"])
        # Сортировка живёт в самом списке и переживает перезаполнение.
        self.sorted = Gtk.SortListModel(model=self.store, sorter=self.view.get_sorter())
        self.selection = Gtk.MultiSelection(model=self.sorted)
        self.selection.connect("selection-changed", lambda *_: self.on_selection())
        self.view.set_model(self.selection)
        for title, kind, width, key in (
            ("", "badge", 26, lambda r: str(int(r.system))),
            ("Название", "name", 300, lambda r: (r.label or r.pkg).lower()),
            ("Пакет", "pkg", -1, lambda r: r.pkg.lower()),
            ("Тип", "type", 170, lambda r: str(int(r.system))),
        ):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self.setup_cell, kind)
            factory.connect("bind", self.bind_cell, kind)
            column = Gtk.ColumnViewColumn(title=title, factory=factory,
                                          resizable=kind in ("name", "type"))
            if width > 0:
                column.set_fixed_width(width)
            else:
                column.set_expand(True)
            column.set_sorter(Gtk.CustomSorter.new(
                lambda a, b, _data, key=key: (key(a) > key(b)) - (key(a) < key(b))))
            self.view.append_column(column)

        shortcuts = Gtk.ShortcutController()
        for trigger, name in (("<Control>c", "win.copy"), ("Delete", "win.uninstall")):
            shortcuts.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string(trigger), Gtk.NamedAction.new(name)))
        self.view.add_controller(shortcuts)
        self.scroller = Gtk.ScrolledWindow(child=self.view, vexpand=True)

        self.details = Gtk.TextView(
            editable=False, css_classes=["details"], left_margin=8, top_margin=6,
            wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.details_box = Gtk.ScrolledWindow(child=self.details, visible=False)
        self.details_box.set_size_request(-1, 110)
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL,
                          start_child=self.scroller, end_child=self.details_box,
                          resize_end_child=False, shrink_end_child=False)

        self.action_bar = Gtk.Box(spacing=6, margin_top=6, margin_start=8, margin_end=8)
        self.status = Gtk.Label(xalign=0, css_classes=["status"], hexpand=True,
                                ellipsize=Pango.EllipsizeMode.END)
        self.spinner = Gtk.Spinner(margin_end=8)
        status_box = Gtk.Box()
        status_box.append(self.status)
        status_box.append(self.spinner)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for w in (bar, paned, self.action_bar, status_box):
            root.append(w)
        self.popover = Gtk.PopoverMenu(has_arrow=False, halign=Gtk.Align.START)
        self.popover.set_parent(root)
        self.root_box = root
        self.set_child(root)
        self.build_action_bar()
        self.view.grab_focus()

    def apply_palette(self):
        """Палитра следует за темой: светлый текст окна значит тёмная тема."""
        c = self.get_color()
        dark = 0.3 * c.red + 0.59 * c.green + 0.11 * c.blue > 0.5
        self.palette = DARK if dark else LIGHT
        self.css.load_from_string(build_css(self.palette))
        self.fill()

    def build_action_bar(self):
        while child := self.action_bar.get_first_child():
            self.action_bar.remove(child)
        for act, label in ACTIONS[self.tab]:
            button = Gtk.Button(label=label, action_name="win." + act)
            if act == "uninstall":
                button.add_css_class("destructive-action")
            elif act in ("enable", "restore"):
                button.add_css_class("suggested-action")
            self.action_bar.append(button)
        self.update_actions()

    def update_actions(self):
        ready = self.serial is not None and not self.busy
        chosen = ready and self.selection.get_selection().get_size() > 0
        allowed = {a for a, _ in ACTIONS[self.tab]}
        for name in ("disable", "enable", "uninstall", "restore", "pull"):
            self.actions[name].set_enabled(chosen and name in allowed)
        for name in ("install", "install-dir"):
            self.actions[name].set_enabled(ready)
        self.actions["refresh"].set_enabled(not self.busy)
        self.device_drop.set_sensitive(not self.busy)

    # ------------------------------------------------------------ ячейки

    def setup_cell(self, _factory, item, kind):
        label = Gtk.Label(xalign=0.5 if kind == "badge" else 0, single_line_mode=True,
                          ellipsize=Pango.EllipsizeMode.NONE if kind == "badge"
                          else Pango.EllipsizeMode.END)
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self.on_context, item)
        label.add_controller(click)
        item.set_child(label)

    def bind_cell(self, _factory, item, kind):
        r, label = item.get_item(), item.get_child()
        if kind == "badge":
            text = "С" if r.system else "П"
            classes = ["badge", "system" if r.system else "user"]
        elif kind == "name":
            text, classes = r.label or "—", ["name", "tint", self.tab]
        elif kind == "pkg":
            text, classes = r.pkg, ["tint", self.tab]
            if self.colors:
                # Пакеты одного производителя одного цвета.
                vendor = ".".join(r.pkg.split(".")[:2])
                classes.append(f"t{zlib.crc32(vendor.encode()) % len(self.palette['tags'])}")
        else:
            text = "системное" if r.system else "пользовательское"
            classes = ["dim", "tint", self.tab]
        label.set_css_classes(["cell", *classes])
        label.set_text(text)
        label.set_attributes(self.highlight(text) if kind in ("name", "pkg") else None)

    def highlight(self, text):
        attrs = Pango.AttrList()
        if not self.query:
            return attrs
        low, start = text.lower(), 0
        while (start := low.find(self.query, start)) >= 0:
            end = start + len(self.query)
            for attr in (Pango.attr_background_new(*rgb16(self.palette["hit"])),
                         Pango.attr_foreground_new(*rgb16("#1b1d21"))):
                attr.start_index = len(text[:start].encode())
                attr.end_index = len(text[:end].encode())
                attrs.insert(attr)
            start = end
        return attrs

    # ------------------------------------------------------------ список

    def fill(self):
        """Перезаполняет список, сохраняя выделение и прокрутку."""
        keep = {r.pkg for r in self.selected_rows()}
        adj = self.view.get_vadjustment()
        position = adj.get_value() if adj else 0
        kind = self.kind_drop.get_selected()
        counts, rows = {}, []
        for key in TABS:
            found = []
            for pkg, system in self.data[key]:
                label = self.labels.get(pkg, "")
                if label == pkg:
                    label = ""
                if self.query and self.query not in pkg.lower() \
                        and self.query not in label.lower():
                    continue
                if kind == 1 and system or kind == 2 and not system:
                    continue
                found.append((pkg, label, system))
            counts[key] = len(found)
            if key == self.tab:
                rows = [Row(*f) for f in found]
        self.updating = True
        self.store.splice(0, self.store.get_n_items(), rows)
        for i in range(self.sorted.get_n_items()):
            if self.sorted.get_item(i).pkg in keep:
                self.selection.select_item(i, False)
        self.updating = False
        for key, title in TABS.items():
            self.tab_buttons[key].set_label(f"{title} ({counts[key]})")
        if adj:
            GLib.idle_add(lambda: adj.set_value(position) and False)
        self.on_selection()

    def on_tab(self, button, key):
        if button.get_active() and key != self.tab:
            self.tab = key
            self.selection.unselect_all()
            self.build_action_bar()
            self.fill()
            self.view.get_vadjustment().set_value(0)

    def on_search(self):
        self.query = self.search.get_text().strip().lower()
        self.fill()

    def selected_rows(self):
        chosen = self.selection.get_selection()
        return [self.sorted.get_item(chosen.get_nth(i)) for i in range(chosen.get_size())]

    def on_selection(self):
        if self.updating:
            return
        rows = self.selected_rows()
        # Только для одного приложения: три строки помещаются без прокрутки.
        if len(rows) == 1:
            r = rows[0]
            self.details.get_buffer().set_text(
                f"{r.label or '—'}\n{r.pkg}\n{self.paths.get(r.pkg, '')}")
            # GTK перерисовывает только область новых букв и оставляет края
            # старых. Незаметная смена фона заставляет закрасить всю панель.
            if self.details.has_css_class("repaint"):
                self.details.remove_css_class("repaint")
            else:
                self.details.add_css_class("repaint")
        self.details_box.set_visible(len(rows) == 1)
        self.update_actions()
        self.update_status()

    def on_context(self, gesture, _n, x, y, item):
        if not item.get_selected():
            self.selection.select_item(item.get_position(), True)
        menu = Gio.Menu()
        for act, label in ACTIONS[self.tab]:
            menu.append(label, "win." + act)
        menu.append("Копировать имя пакета", "win.copy")
        self.popover.set_menu_model(menu)
        point = Graphene.Point()
        point.x, point.y = x, y
        _ok, point = gesture.get_widget().compute_point(self.root_box, point)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(point.x), int(point.y), 1, 1
        self.popover.set_pointing_to(rect)
        self.popover.popup()

    def copy_names(self):
        rows = self.selected_rows()
        if rows:
            self.get_clipboard().set("\n".join(r.pkg for r in rows))

    def update_status(self):
        if self.message:
            text = self.message
        else:
            total = {k: len(v) for k, v in self.data.items()}
            text = (f"Установлено: {total['installed']}   |   Отключено: {total['disabled']}"
                    f"   |   Удалено: {total['removed']}   |   {self.serial}")
        if self.progress:
            text += f"   |   {self.progress}"
        selected = self.selection.get_selection().get_size()
        if selected:
            text += f"   |   Выделено {selected}"
        self.status.set_text(text)

    def set_message(self, text):
        self.message = text
        self.update_status()

    # ------------------------------------------------------------ фон

    def bg(self, message, fn, done):
        """Выполнить fn в потоке, done(результат, ошибка) — в потоке интерфейса."""
        self.busy = True
        self.spinner.start()
        self.update_actions()
        self.set_message(message)

        def work():
            try:
                result, error = fn(), None
            except Exception as e:  # noqa: BLE001
                result, error = None, e

            def finish():
                self.busy = False
                self.spinner.stop()
                self.message = ""
                self.update_actions()
                self.update_status()
                done(result, error)
            GLib.idle_add(finish)
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ устройства

    def refresh(self):
        self.bg("Поиск устройств…", core.list_devices, self.on_devices)

    def on_devices(self, devices, error):
        if error:
            self.set_message(f"Не удалось запустить adb ({core.ADB}): {error}")
            return
        self.devices = devices
        ready = [d[0] for d in devices if d[1] == "device"]
        serial = self.serial if self.serial in ready else (ready[0] if ready else None)
        names = [(model or s) + ("" if state == "device" else f" ({state})")
                 for s, state, model in devices]
        self.updating = True
        self.device_drop.set_model(Gtk.StringList.new(names or ["Нет устройств"]))
        if serial:
            self.device_drop.set_selected([d[0] for d in devices].index(serial))
        self.updating = False
        if serial:
            self.select_device(serial)
            return
        self.serial = None
        self.clear_data()
        if any(d[1] == "unauthorized" for d in devices):
            self.set_message("Подтвердите отладку по USB на экране устройства")
        elif devices:
            self.set_message(f"Состояние устройства: {devices[0][1]}")
        else:
            self.set_message("Подключите устройство с включённой отладкой по USB и нажмите F5")
        self.update_actions()

    def on_device_selected(self, *_):
        i = self.device_drop.get_selected()
        if self.updating or self.busy or i >= len(self.devices):
            return
        serial, state, _model = self.devices[i]
        if state == "device":
            self.select_device(serial)

    def select_device(self, serial):
        if serial != self.serial:
            self.serial = serial
            self.clear_data()
        self.load_lists()

    def clear_data(self):
        self.label_gen += 1
        self.data, self.paths, self.progress = {k: [] for k in TABS}, {}, ""
        self.fill()

    # ------------------------------------------------------------ данные

    def load_lists(self):
        serial = self.serial

        def done(result, error):
            if error:
                self.set_message(f"Ошибка: {error}")
                return
            self.data, self.paths = result
            self.fill()
            self.resolve_labels(serial)
        self.bg("Загрузка списков…", lambda: core.load_lists(serial), done)

    def resolve_labels(self, serial):
        self.label_gen += 1
        gen = self.label_gen
        self.progress = ""
        if not core.AAPT:
            self.progress = "aapt не найден, названия недоступны (задайте $AAPT)"
            self.update_status()
            return
        todo = [(p, self.paths[p]) for k in self.data for p, _ in self.data[k]
                if p not in self.labels and p in self.paths]
        if not todo:
            return
        total, done_n, lock = len(todo), [0], threading.Lock()

        def one(item):
            pkg, apk = item
            if gen != self.label_gen:
                return
            try:
                label = core.fetch_label(serial, apk)
            except Exception:  # noqa: BLE001
                label = ""
            if gen != self.label_gen:
                return
            with lock:
                self.labels[pkg] = label or pkg
                done_n[0] += 1
                n = done_n[0]
                if n % 20 == 0 or n == total:
                    core.save_cache(dict(self.labels))
                    GLib.idle_add(self.labels_progress, gen, n, total)

        def run():
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(one, todo))
        threading.Thread(target=run, daemon=True).start()

    def labels_progress(self, gen, n, total):
        if gen == self.label_gen:
            self.progress = f"Загрузка названий: {n}/{total}" if n < total else ""
            self.fill()
        return False

    # ------------------------------------------------------------ действия

    def alert(self, message, detail=""):
        Gtk.AlertDialog(message=message, detail=detail).show(self)

    def confirm(self, message, detail, button, yes):
        dialog = Gtk.AlertDialog(message=message, detail=detail,
                                 buttons=["Отмена", button], cancel_button=0,
                                 default_button=0)

        def answered(d, result):
            try:
                if d.choose_finish(result) != 1:
                    return
            except GLib.Error:
                return
            yes()
        dialog.choose(self, None, answered)

    def report(self, title, verb, results, note=""):
        """results: [(имя, успех, вывод)]"""
        fails = [(n, o) for n, ok, o in results if not ok]
        if fails:
            self.alert(f"{title}: ошибок {len(fails)} из {len(results)}",
                       "\n".join(f"{n}: {o}" for n, o in fails[:8]))
        elif note:
            self.alert(f"{verb}: {len(results)}", note)

    def run_action(self, act):
        rows = self.selected_rows()
        serial = self.serial
        if not rows or not serial or self.busy:
            return
        if act == "pull":
            self.pull([r.pkg for r in rows])
            return
        label = dict(sum(ACTIONS.values(), []))[act]
        targets = [(r.pkg, r.system) for r in rows]

        def start():
            def job():
                return [(p, *core.run_action(serial, act, p, s)) for p, s in targets]

            def done(results, error):
                if error:
                    self.alert("Ошибка", str(error))
                else:
                    self.report(label, label, results)
                self.load_lists()
            self.bg(f"{label}…", job, done)

        if act not in ("uninstall", "disable"):
            start()
            return
        detail = "\n".join(p for p, _ in targets[:10]) + ("\n…" if len(targets) > 10 else "")
        if act == "uninstall":
            n_sys = sum(s for _, s in targets)
            if len(targets) - n_sys:
                detail += (f"\n\nПользовательских: {len(targets) - n_sys}. "
                           "Будут удалены полностью вместе с данными.")
            if n_sys:
                detail += (f"\n\nСистемных: {n_sys}. Будут удалены только для пользователя "
                           "(APK остаётся в прошивке), вернуть можно во вкладке «Удалённые».")
        self.confirm(f"{label}: {len(targets)} шт.?", detail, label, start)

    def pull(self, pkgs):
        serial, paths = self.serial, dict(self.paths)

        def chosen(d, result):
            try:
                dest = d.select_folder_finish(result).get_path()
            except GLib.Error:
                return

            def job():
                return [(p, *core.pull_apk(serial, p, paths.get(p), dest)) for p in pkgs]

            def done(results, error):
                if error:
                    self.alert("Скачивание", str(error))
                    return
                self.report("Скачивание", "Скачано", results,
                            f"Папка: {dest}\n\nТолько APK: настройки и данные приложений не "
                            "переносятся. Приложения из нескольких частей сохранены в папки "
                            "(ставятся через меню «Установить папку»).")
            self.bg("Скачивание APK…", job, done)

        Gtk.FileDialog(title="Куда сохранить APK").select_folder(self, None, chosen)

    def install_apk(self):
        serial = self.serial
        apk = Gtk.FileFilter(name="Android APK", suffixes=["apk"])
        dialog = Gtk.FileDialog(title="Выберите APK", default_filter=apk)

        def chosen(d, result):
            try:
                model = d.open_multiple_finish(result)
            except GLib.Error:
                return
            files = [model.get_item(i).get_path() for i in range(model.get_n_items())]

            def job():
                results = []
                for n, f in enumerate(files, 1):
                    name = os.path.basename(f)
                    GLib.idle_add(self.set_message, f"Установка {n}/{len(files)}: {name}…")
                    results.append((name, *core.install(serial, [f])))
                return results
            self.run_install(job)

        dialog.open_multiple(self, None, chosen)

    def install_dir(self):
        serial = self.serial

        def chosen(d, result):
            try:
                folder = d.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            apks = sorted(glob.glob(os.path.join(glob.escape(folder), "*.apk")))
            if not apks:
                self.alert("Установка", "В папке нет .apk файлов.")
                return
            self.run_install(lambda: [(os.path.basename(folder),
                                       *core.install(serial, apks, split=True))])

        Gtk.FileDialog(title="Папка с частями приложения (split APK)").select_folder(
            self, None, chosen)

    def run_install(self, job):
        def done(results, error):
            if error:
                self.alert("Установка", str(error))
            else:
                self.report("Установка", "Установлено", results, "Готово.")
            self.load_lists()
        self.bg("Установка…", job, done)

    def add_to_menu(self):
        try:
            core.add_to_menu()
        except (OSError, subprocess.SubprocessError) as e:
            self.alert("Не удалось добавить в меню", str(e))
            return
        self.alert("Добавлено в меню приложений",
                   "Ищите «ADB App Manager». Из терминала: ~/.local/bin/adb-app-manager")

    def export(self):
        data = {k: list(v) for k, v in self.data.items()}
        dialog = Gtk.FileDialog(title="Экспорт списков", initial_name="apps.txt")

        def chosen(d, result):
            try:
                path = d.save_finish(result).get_path()
            except GLib.Error:
                return
            try:
                with open(path, "w", encoding="utf-8") as f:
                    for key, title in TABS.items():
                        f.write(f"## {title}\n")
                        f.writelines(f"{p}\n" for p, _ in data[key])
                        f.write("\n")
            except (OSError, TypeError) as e:
                self.alert("Не удалось сохранить файл", str(e))

        dialog.save(self, None, chosen)

    def on_close(self, *_):
        width, height = self.get_default_size()
        try:
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS.write_text(json.dumps({
                "width": width, "height": height, "maximized": self.is_maximized(),
                "colors": self.colors}))
        except OSError:
            pass
        self.popover.unparent()
        return False


def rgb16(color):
    c = Gdk.RGBA()
    c.parse(color)
    return [int(v * 65535) for v in (c.red, c.green, c.blue)]


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self):
        (self.get_active_window() or Window(self)).present()


if __name__ == "__main__":
    GLib.set_application_name("ADB App Manager")
    App().run()

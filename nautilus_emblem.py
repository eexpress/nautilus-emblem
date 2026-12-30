"""Nautilus 角标扩展：右键手动角标 + Git 仓库推送状态自动角标（nautilus-python / Nautilus 4.1）。

- 角标统一存 JSON，通过 InfoProvider.add_emblem 显示；菜单变更后直接重建已显示句柄上的角标。
- 菜单仅在选中文件/文件夹时出现单个「🏷️ 角标」项，点击直接弹出 GTK4 真实图标网格。
- Git 状态在 GLib 主循环上用 Gio.Subprocess 异步扫描，不阻塞界面。
"""
from __future__ import annotations

import json
import os
import re
import sys

import gi

gi.require_version("Nautilus", "4.1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gio, GObject, Gtk, Nautilus  # noqa: E402

DATA_HOME = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
STORE_PATH = os.path.join(DATA_HOME, "nautilus-emblem", "badges.json")
CONFIG_PATH = os.path.join(CONFIG_HOME, "nautilus-emblem", "config.json")

GIT_PUSH_OK, GIT_PUSH_NO = "ne-push-ok", "ne-push-no"
GIT_KEYWORDS = (GIT_PUSH_OK, GIT_PUSH_NO)
CUSTOM_BADGES = [
    ("ne-star", "收藏星"), ("ne-important", "重要"),
    ("ne-progress", "进行中"), ("ne-done", "已完成"),
]
SYSTEM_BADGES = [
    ("default", "默认"), ("favorite", "红心"), ("important", "重要"),
    ("urgent", "紧急"), ("new", "新标记"), ("generic", "通用"),
    ("documents", "文档"), ("downloads", "下载"), ("mail", "邮件"),
    ("package", "包裹"), ("photos", "照片"), ("system", "系统"),
    ("web", "网页"), ("shared", "共享"), ("readonly", "只读"),
    ("symbolic-link", "链接"), ("synchronizing", "同步"), ("unreadable", "不可读"),
]
BADGE_LABELS = dict(CUSTOM_BADGES + SYSTEM_BADGES)
DEFAULT_CONFIG = {
    "max_emblems": 0, "git_auto": True, "git_scan_root": "~",
    "git_scan_depth": 2, "git_scan_interval": 30,
}
_GIT_STATUS_ARGS = ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "--untracked-files=normal"]


def normalize_keyword(kw: str) -> str:
    kw = str(kw).strip()
    return kw[len("emblem-"):] if kw.startswith("emblem-") else kw


def _clean_keywords(vals) -> list[str]:
    out = []
    for v in vals:
        k = normalize_keyword(v)
        if k and k not in out:
            out.append(k)
    return out


def _uri_key(uri: str) -> str:
    gf = Gio.File.new_for_uri(uri)
    path = gf.get_path() if gf.is_native() else None
    try:
        st = os.stat(path, follow_symlinks=False) if path else None
        return f"{st.st_dev}:{st.st_ino}" if st else f"uri:{uri}"
    except OSError:
        return f"uri:{uri}"


class Config:
    """按 mtime 自动重读的简单 JSON 配置。"""
    def __init__(self, path: str = CONFIG_PATH):
        self.path, self._mtime, self._data = path, None, {}
        self._reload()

    def _reload(self) -> None:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            self._mtime, self._data = None, {}
            return
        if mtime != self._mtime:
            try:
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
                self._data = d if isinstance(d, dict) else {}
                self._mtime = mtime
            except (OSError, ValueError) as exc:
                print(f"nautilus-emblem: 配置读取失败: {exc}", file=sys.stderr)

    def get(self, key: str):
        self._reload()
        val = self._data.get(key, DEFAULT_CONFIG[key])
        try:
            if key in ("max_emblems", "git_scan_interval"):
                return max(0, int(val))
            if key == "git_scan_depth":
                return max(1, min(5, int(val)))
        except (TypeError, ValueError):
            return DEFAULT_CONFIG[key]
        if key == "git_scan_root":
            return os.path.expanduser(val) if isinstance(val, str) and val else os.path.expanduser("~")
        return bool(val) if key == "git_auto" else val


class BadgeStore:
    """原子落盘的 JSON 角标存储（键为 dev:inode，附带可读 path）。"""
    def __init__(self, path: str = STORE_PATH):
        self.path, self._mtime = path, None
        self._entries: dict[str, list[str]] = {}
        self._paths: dict[str, str] = {}
        self._reload()

    def _reload(self) -> None:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            self._mtime, self._entries, self._paths = None, {}, {}
            return
        if mtime == self._mtime:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f).get("entries", {})
        except (OSError, ValueError) as exc:
            print(f"nautilus-emblem: 角标数据读取失败: {exc}", file=sys.stderr)
            return
        entries, paths = {}, {}
        for k, v in raw.items() if isinstance(raw, dict) else []:
            vals, pth = (v.get("emblems", []), v.get("path", "")) if isinstance(v, dict) else (v, "")
            clean = _clean_keywords(vals) if isinstance(vals, list) else []
            if clean:
                entries[str(k)] = clean
                if pth:
                    paths[str(k)] = str(pth)
        self._entries, self._paths, self._mtime = entries, paths, mtime

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        out = {k: ({"path": self._paths[k]} if self._paths.get(k) else {}) | {"emblems": v}
               for k, v in self._entries.items()}
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 3, "entries": out}, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, self.path)
        self._mtime = os.stat(self.path).st_mtime_ns

    def get(self, uri: str) -> list[str]:
        self._reload()
        return list(self._entries.get(_uri_key(uri), ()))

    def set_many(self, plans: dict[str, list[str]]) -> None:
        self._reload()
        entries, paths = dict(self._entries), dict(self._paths)
        for uri, vals in plans.items():
            key, clean = _uri_key(uri), _clean_keywords(vals)
            if clean:
                entries[key], paths[key] = clean, (Gio.File.new_for_uri(uri).get_path() or uri)
            else:
                entries.pop(key, None)
                paths.pop(key, None)
        if entries != self._entries or paths != self._paths:
            self._entries, self._paths = entries, paths
            self._save()

    def toggle(self, uris: list[str], keyword: str) -> None:
        kw = normalize_keyword(keyword)
        add = not all(kw in self.get(u) for u in uris)
        plans = {}
        for u in uris:
            cur = self.get(u)
            plans[u] = (cur + [kw] if kw not in cur else cur) if add else [k for k in cur if k != kw]
        self.set_many(plans)

    def clear_manual(self, uris: list[str]) -> None:
        self.set_many({u: [k for k in self.get(u) if k in GIT_KEYWORDS] for u in uris})

    def sync_git(self, results: dict[str, str]) -> None:
        """按 {仓库路径: 状态关键字} 同步 Git 角标，保留手动角标并清理已消失的仓库记录。"""
        self._reload()
        desired = {_uri_key(Gio.File.new_for_path(p).get_uri()): icon for p, icon in results.items()}
        paths = {_uri_key(Gio.File.new_for_path(p).get_uri()): p for p in results}
        entries, new_paths = {}, {}
        for k in set(self._entries) | set(desired):
            manual = [x for x in self._entries.get(k, []) if x not in GIT_KEYWORDS]
            comb = manual + ([desired[k]] if k in desired else [])
            if comb:
                entries[k] = comb
                pth = paths.get(k) or self._paths.get(k)
                if pth:
                    new_paths[k] = pth
        if entries != self._entries or new_paths != self._paths:
            self._entries, self._paths = entries, new_paths
            self._save()


def parse_git_status_porcelain_v2(text: str) -> str:
    """工作区干净（含无未跟踪文件）且已提交内容全部推送到上游时返回绿勾，否则红叉。"""
    oid_ok = upstream = False
    ahead = None
    dirty = False
    for line in text.splitlines():
        if not line.startswith("#"):
            if line.strip():
                dirty = True
            continue
        for prefix in ("# branch.oid ", "# branch.upstream ", "# branch.ab "):
            if line.startswith(prefix):
                val = line[len(prefix):].strip()
                if prefix.endswith("oid "):
                    oid_ok = bool(val) and val != "(initial)"
                elif prefix.endswith("upstream "):
                    upstream = bool(val)
                elif m := re.search(r"\+(\d+)", val):
                    ahead = int(m.group(1))
    return GIT_PUSH_OK if (not dirty and oid_ok and upstream and ahead == 0) else GIT_PUSH_NO


def discover_git_repos(scan_root: str, max_depth: int = 2) -> list[str]:
    base = os.path.abspath(os.path.expanduser(scan_root))
    found: list[str] = []

    def walk(path: str, depth: int) -> None:
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            return
        for e in entries:
            if e.name.startswith("."):
                continue
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            sub = os.path.join(path, e.name)
            if os.path.exists(os.path.join(sub, ".git")):
                found.append(sub)
            elif depth < max_depth:
                walk(sub, depth + 1)

    if max_depth >= 1 and os.path.isdir(base):
        walk(base, 1)
    return sorted(found)


_PICKER_CSS_LOADED = False


def _set_margins(widget, value: int) -> None:
    for setter in (widget.set_margin_top, widget.set_margin_bottom, widget.set_margin_start, widget.set_margin_end):
        setter(value)


def install_picker_css() -> None:
    global _PICKER_CSS_LOADED
    display = Gdk.Display.get_default()
    if display is None or _PICKER_CSS_LOADED:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(
        ".ne-emblem-picker { border: 1px solid rgba(128,128,128,.65); border-radius: 12px; }"
        ".ne-emblem-picker .ne-badge-label { font-size: 11px; }"
    )
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _PICKER_CSS_LOADED = True


class BadgePickerWindow(Gtk.Window):
    """依附 Nautilus 的固定尺寸模态图标选择窗口。"""

    def __init__(self, store, uris, fis, on_change, on_close):
        install_picker_css()
        super().__init__(title="角标面板", default_width=520, default_height=500, modal=True, resizable=False)
        self.add_css_class("ne-emblem-picker")
        self._store, self._on_change, self._on_close_cb = store, on_change, on_close
        self._uris, self._fis = [], []
        self._buttons: dict[str, Gtk.ToggleButton] = {}
        self._labels: dict[str, Gtk.Label] = {}
        self._updating = False
        self._timer_id = None

        parent = self._find_nautilus_window()
        if parent is not None:
            self.set_transient_for(parent)

        header = Gtk.HeaderBar()
        header.set_title_widget(Gtk.Label(label="角标面板"))
        self.clear_btn = Gtk.Button(label="清除手动角标", tooltip_text="清除手动角标（保留 Git 角标）")
        self.clear_btn.connect("clicked", self._on_clear_clicked)
        header.pack_start(self.clear_btn)
        self.set_titlebar(header)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        _set_margins(root, 28)
        self.set_child(root)

        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        scroll.set_child(content)
        root.append(scroll)

        for title, badges, cols in (("内置角标", CUSTOM_BADGES, 4), ("系统角标", SYSTEM_BADGES, 6)):
            heading = Gtk.Label(label=title, xalign=0)
            heading.add_css_class("heading")
            content.append(heading)
            content.append(self._make_grid(badges, cols))

        self.connect("close-request", self._on_close_request)
        self.set_targets(uris, fis)
        self._timer_id = GLib.timeout_add(1000, self._on_poll)

    @staticmethod
    def _find_nautilus_window():
        visible = [w for w in Gtk.Window.list_toplevels() if isinstance(w, Gtk.Window) and w.get_visible()]
        for w in visible:
            app = w.get_application()
            app_id = app.get_application_id() if app is not None else None
            if app_id and "nautilus" in app_id.lower():
                return w
        return next((w for w in visible if not isinstance(w, BadgePickerWindow)), None)

    def _make_grid(self, badges, columns):
        grid = Gtk.Grid(column_spacing=8, row_spacing=8, column_homogeneous=True)
        for i, (kw, label) in enumerate(badges):
            icon = Gtk.Image.new_from_icon_name(f"emblem-{kw}")
            icon.set_pixel_size(28)
            text = Gtk.Label(label=label, wrap=True, justify=Gtk.Justification.CENTER)
            text.add_css_class("ne-badge-label")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            _set_margins(box, 6)
            box.append(icon)
            box.append(text)
            btn = Gtk.ToggleButton(child=box, tooltip_text=f"{label}（{kw}）")
            btn.connect("toggled", self._on_badge_toggled, kw)
            grid.attach(btn, i % columns, i // columns, 1, 1)
            self._buttons[kw] = btn
            self._labels[kw] = text
        return grid

    def set_targets(self, uris, fis):
        self._uris, self._fis = list(uris), list(fis)
        self.sync_buttons()

    def sync_buttons(self):
        self._updating = True
        try:
            all_sets = [set(self._store.get(u)) for u in self._uris]
            for kw, btn in self._buttons.items():
                active = bool(all_sets) and all(kw in s for s in all_sets)
                btn.set_active(active)
                self._labels[kw].set_text(f"{BADGE_LABELS[kw]} ✓" if active else BADGE_LABELS[kw])
            manual_counts = [len(s - set(GIT_KEYWORDS)) for s in all_sets]
            self.clear_btn.set_sensitive(any(manual_counts))
        finally:
            self._updating = False

    def _on_badge_toggled(self, _btn, kw):
        if self._updating or not self._uris:
            return
        self._store.toggle(self._uris, kw)
        self._on_change(self._uris, {u: f for u, f in zip(self._uris, self._fis)})
        self.sync_buttons()

    def _on_clear_clicked(self, _btn):
        self._store.clear_manual(self._uris)
        self._on_change(self._uris, {u: f for u, f in zip(self._uris, self._fis)})
        self.sync_buttons()

    def _on_poll(self):
        self.sync_buttons()
        return True

    def _on_close_request(self, *_args):
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        cb, self._on_close_cb = self._on_close_cb, None
        if cb is not None:
            cb(self)
        return False


class NautilusEmblemExtension(GObject.GObject, Nautilus.InfoProvider, Nautilus.MenuProvider):
    def __init__(self):
        super().__init__()
        self._store = BadgeStore()
        self._config = Config()
        self._handles: dict[str, object] = {}
        self._picker: BadgePickerWindow | None = None
        self._git_scanning, self._git_queue = False, []
        self._git_procs: dict = {}   # proc -> [root, timer_id|None]
        self._git_results, self._last_git_results = {}, None
        self._git_rescan_pending, self._git_force_refresh = False, False
        self._git_tick_source = None
        self._win_sig, self._switch_timer = None, None
        self._focus_hooked, self._focus_timer = set(), None
        if self._config.get("git_auto"):
            self._win_sig = self._window_signature()
            self._hook_focus_signals()
            GLib.timeout_add(500, self._poll_window_switch)
            self._git_tick_source = GLib.timeout_add(1500, self._on_git_scan_tick)

    def _track(self, uri: str, fi) -> None:
        self._handles[uri] = fi  # 强引用，弱引用包装对象会被回收
        if len(self._handles) > 3000:
            self._handles = dict(list(self._handles.items())[-1500:])

    def _apply(self, fi, uri: str) -> None:
        try:
            if fi.is_gone():
                return
            limit = self._config.get("max_emblems")
            kws = self._store.get(uri)
            for kw in (kws if limit == 0 else kws[:limit]):
                fi.add_emblem(kw)
        except Exception as exc:
            print(f"nautilus-emblem: 刷新失败 ({uri}): {exc}", file=sys.stderr)

    def update_file_info(self, file) -> None:
        if not file.is_gone():
            uri = file.get_uri()
            self._track(uri, file)
            self._apply(file, uri)

    def _window_signature(self):
        # Nautilus 4.1 切换已缓存目录/标签页时不会重新回调 update_file_info；
        # 按可见窗口标题（当前位置名）判断切换，不计窗口焦点得失，避免切去终端也触发扫描。
        return tuple(
            w.get_title() or ""
            for w in Gtk.Window.list_toplevels()
            if isinstance(w, Gtk.Window) and w.get_visible() and not isinstance(w, BadgePickerWindow)
        )

    @staticmethod
    def _nautilus_windows():
        return [
            w for w in Gtk.Window.list_toplevels()
            if isinstance(w, Gtk.Window) and w.get_visible() and not isinstance(w, BadgePickerWindow)
        ]

    def _hook_focus_signals(self):
        for w in self._nautilus_windows():
            if w not in self._focus_hooked:
                self._focus_hooked.add(w)
                w.connect("notify::is-active", self._on_window_active_notify)

    def _on_window_active_notify(self, win, _pspec):
        # 仅获得焦点时触发；0.3s 防抖合并连续焦点切换
        if win.is_active() and self._config.get("git_auto"):
            if self._focus_timer is not None:
                GLib.source_remove(self._focus_timer)
            self._focus_timer = GLib.timeout_add(300, self._on_focus_scan)

    def _on_focus_scan(self):
        self._focus_timer = None
        if self._config.get("git_auto"):
            self._start_git_scan()
        return False

    def _poll_window_switch(self):
        self._hook_focus_signals()  # 新开的 Nautilus 窗口也挂上焦点信号
        sig = self._window_signature()
        if self._win_sig is not None and sig != self._win_sig:
            self._win_sig = sig
            if self._config.get("git_auto"):
                if self._switch_timer is not None:
                    GLib.source_remove(self._switch_timer)
                self._switch_timer = GLib.timeout_add(800, self._on_switch_scan)
        else:
            self._win_sig = sig
        return True

    def _on_switch_scan(self):
        self._switch_timer = None
        if self._config.get("git_auto"):
            self._start_git_scan(force_refresh=True)
        return False

    def _refresh(self, uris: list[str], extra: dict | None = None) -> None:
        extra = extra or {}
        for uri in uris:
            targets = [self._handles.get(uri), extra.get(uri)]
            try:
                targets.append(Nautilus.FileInfo.lookup_for_uri(uri))
            except Exception:
                pass
            fi = next((c for c in targets if c is not None and not c.is_gone()), None)
            if fi is not None:
                # 只在这里让 Nautilus 重新走 update_file_info 流程；_apply 内部不 invalidate，避免重复请求循环
                try:
                    fi.invalidate_extension_info()
                except Exception:
                    pass
                self._apply(fi, uri)

    # 菜单：仅选中项显示一个直接打开图标面板的入口；空白处不显示
    def get_file_items(self, files):
        if not files:
            return []
        fis = list(files)
        uris = [f.get_uri() for f in fis]
        for u, f in zip(uris, fis):
            self._track(u, f)
        top = Nautilus.MenuItem(name="NautilusEmblem::menu-file", label="🏷️ 角标")
        top.connect("activate", self._on_open_picker, uris, fis)
        return [top]

    def get_background_items(self, current_folder):
        return []

    def _on_open_picker(self, _item, uris, fis) -> None:
        if self._picker is not None:
            self._picker.set_targets(uris, fis)
            self._picker.present()
            return
        self._picker = BadgePickerWindow(
            self._store, uris, fis,
            on_change=lambda u, extra: self._refresh(u, extra),
            on_close=self._on_picker_closed,
        )
        self._picker.present()

    def _on_picker_closed(self, win) -> None:
        if self._picker is win:
            self._picker = None

    # Git 自动扫描（GLib 主循环异步子进程）
    def _schedule_git_timer(self, delay_ms: int | None = None) -> None:
        if self._git_tick_source is not None:
            GLib.source_remove(self._git_tick_source)
            self._git_tick_source = None
        if self._config.get("git_auto"):
            interval = self._config.get("git_scan_interval")
            if delay_ms is None:
                if interval <= 0:
                    return
                delay_ms = max(10, interval) * 1000
            self._git_tick_source = GLib.timeout_add(delay_ms, self._on_git_scan_tick)

    def _on_git_scan_tick(self):
        self._git_tick_source = None
        if self._config.get("git_auto"):
            # 下一轮计时在 _finish_git_scan（刷新完成）后统一重置
            self._start_git_scan()
        return False

    def _start_git_scan(self, force_refresh: bool = False) -> None:
        if force_refresh:
            self._git_force_refresh = True
        if self._git_scanning:
            # 不丢弃扫描期间的切换请求：本轮结束后立即补扫一次
            self._git_rescan_pending = True
            return
        self._git_queue = discover_git_repos(self._config.get("git_scan_root"), self._config.get("git_scan_depth"))
        self._git_results, self._git_scanning = {}, True
        self._pump_git()

    def _pump_git(self) -> None:
        while self._git_scanning and self._git_queue and len(self._git_procs) < 4:
            root = self._git_queue.pop(0)
            try:
                proc = Gio.Subprocess.new(["git", "-C", root] + _GIT_STATUS_ARGS,
                                          Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            except Exception:
                self._git_results[root] = GIT_PUSH_NO
                continue
            info = [root, None]
            info[1] = GLib.timeout_add(5000, self._on_git_timeout, proc)
            self._git_procs[proc] = info
            proc.communicate_async(None, None, self._on_git_done, None)
        if self._git_scanning and not self._git_queue and not self._git_procs:
            self._finish_git_scan()

    def _on_git_timeout(self, proc):
        if proc in self._git_procs:
            self._git_procs[proc][1] = None  # 定时器触发后不再重复 remove
            proc.force_exit()
        return False

    def _on_git_done(self, proc, res, _data=None) -> None:
        info = self._git_procs.pop(proc, None)
        if info is None:
            return
        if info[1] is not None:
            GLib.source_remove(info[1])
        icon = GIT_PUSH_NO
        try:
            ok, out, _ = proc.communicate_finish(res)
            if ok and proc.get_successful():
                raw = out.get_data() if hasattr(out, "get_data") else bytes(out)
                icon = parse_git_status_porcelain_v2(raw.decode("utf-8", "replace"))
        except Exception as exc:
            print(f"nautilus-emblem: Git 状态读取失败 ({info[0]}): {exc}", file=sys.stderr)
        self._git_results[info[0]] = icon
        self._pump_git()

    def _on_queued_rescan(self):
        self._start_git_scan()
        return False

    def _finish_git_scan(self) -> None:
        results, prev = dict(self._git_results), self._last_git_results
        refresh_all, self._git_force_refresh = self._git_force_refresh or prev is None, False
        self._store.sync_git(results)
        self._last_git_results, self._git_scanning = results, False
        if refresh_all:
            changed = set(results) | set(prev or {})
        else:
            changed = {p for p in set(results) | set(prev) if prev.get(p) != results.get(p)}
        self._refresh([Gio.File.new_for_path(p).get_uri() for p in sorted(changed)])
        if self._git_rescan_pending:
            self._git_rescan_pending = False
            GLib.timeout_add(200, self._on_queued_rescan)
        # 每次扫描刷新完成后重新计时 30 秒兜底，避免切换/焦点扫描后紧接着又跑一次定时扫描
        self._schedule_git_timer()

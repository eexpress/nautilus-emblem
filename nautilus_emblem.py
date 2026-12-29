"""Nautilus 角标扩展：右键手动角标 + Git 仓库推送状态自动角标（nautilus-python / Nautilus 4.1）。

- 角标统一存 JSON，通过 InfoProvider.add_emblem 显示；菜单变更后直接重建已显示句柄上的角标。
- 菜单仅在选中文件/文件夹时出现；Emoji 图标（Nautilus 4.1 的 MenuItem icon 属性无效）。
- Git 状态在 GLib 主循环上用 Gio.Subprocess 异步扫描，不阻塞界面。
"""
from __future__ import annotations

import json
import os
import re
import sys

import gi

gi.require_version("Nautilus", "4.1")
from gi.repository import GLib, Gio, GObject, Nautilus  # noqa: E402

DATA_HOME = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
STORE_PATH = os.path.join(DATA_HOME, "nautilus-emblem", "badges.json")
CONFIG_PATH = os.path.join(CONFIG_HOME, "nautilus-emblem", "config.json")

GIT_PUSH_OK, GIT_PUSH_NO = "ne-push-ok", "ne-push-no"
GIT_KEYWORDS = (GIT_PUSH_OK, GIT_PUSH_NO)
CUSTOM_BADGES = [
    ("ne-star", "⭐", "收藏星"), ("ne-important", "❗", "重要"),
    ("ne-progress", "🕒", "进行中"), ("ne-done", "✅", "已完成"),
]
SYSTEM_BADGES = [
    ("default", "✅", "默认"), ("favorite", "❤️", "红心"), ("important", "❗", "重要"),
    ("urgent", "⏰", "紧急"), ("new", "🔵", "新标记"), ("generic", "➕", "通用"),
    ("documents", "📄", "文档"), ("downloads", "⬇️", "下载"), ("mail", "✉️", "邮件"),
    ("package", "📦", "包裹"), ("photos", "🖼️", "照片"), ("system", "⚙️", "系统"),
    ("web", "🌐", "网页"), ("shared", "🔀", "共享"), ("readonly", "🔒", "只读"),
    ("symbolic-link", "↗️", "链接"), ("synchronizing", "🔄", "同步"), ("unreadable", "🚫", "不可读"),
]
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


def _display_path(uri: str) -> str:
    p = Gio.File.new_for_uri(uri).get_path()
    return p if p else uri


def cleanup_legacy_metadata(paths) -> None:
    """清理早期版本写入 GVFS metadata::emblems 的 ne-* 角标，避免与扩展角标叠加显示。"""
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        try:
            f = Gio.File.new_for_path(p)
            info = f.query_info("metadata::emblems", Gio.FileQueryInfoFlags.NONE, None)
            if info.get_attribute_type("metadata::emblems") == Gio.FileAttributeType.STRINGV:
                vals = list(info.get_attribute_stringv("metadata::emblems") or [])
            else:
                v = info.get_attribute_string("metadata::emblems")
                vals = v.split(",") if v else []
            keep = [v for v in vals if v.strip() and not normalize_keyword(v).startswith("ne-")]
            if keep != vals:
                out = Gio.FileInfo()
                out.set_attribute_stringv("metadata::emblems", keep)
                f.set_attributes_from_info(out, Gio.FileQueryInfoFlags.NONE, None)
        except Exception:
            pass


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
                entries[key], paths[key] = clean, _display_path(uri)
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


class NautilusEmblemExtension(GObject.GObject, Nautilus.InfoProvider, Nautilus.MenuProvider):
    def __init__(self):
        super().__init__()
        self._store = BadgeStore()
        self._config = Config()
        self._handles: dict[str, object] = {}
        self._git_scanning, self._git_queue = False, []
        self._git_procs: dict = {}   # proc -> [root, timer_id|None]
        self._git_results, self._last_git_results = {}, None
        self._git_tick_source = None
        self._last_view_dir, self._switch_timer = None, None
        cleanup_legacy_metadata(self._store._paths.values())
        if self._config.get("git_auto"):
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
            fi.invalidate_extension_info()
            for kw in (kws if limit == 0 else kws[:limit]):
                fi.add_emblem(kw)
        except Exception as exc:
            print(f"nautilus-emblem: 刷新失败 ({uri}): {exc}", file=sys.stderr)

    def update_file_info(self, file) -> None:
        if not file.is_gone():
            uri = file.get_uri()
            self._track(uri, file)
            self._apply(file, uri)
            # Nautilus 4.1 无 LocationWidgetProvider：借目录条目加载检测目录切换，防抖后触发扫描
            parent = Gio.File.new_for_uri(uri).get_parent()
            p_uri = parent.get_uri() if parent else uri
            if p_uri != self._last_view_dir:
                self._last_view_dir = p_uri
                if self._config.get("git_auto"):
                    if self._switch_timer is not None:
                        GLib.source_remove(self._switch_timer)
                    self._switch_timer = GLib.timeout_add(800, self._on_switch_scan)

    def _on_switch_scan(self):
        self._switch_timer = None
        if self._config.get("git_auto"):
            self._start_git_scan()
        return False

    def _refresh(self, uris: list[str], extra: dict | None = None) -> None:
        extra = extra or {}
        for uri in uris:
            targets = []
            try:
                targets.append(Nautilus.FileInfo.lookup_for_uri(uri))
            except Exception:
                pass
            for cand in (self._handles.get(uri), extra.get(uri)):
                if cand is not None:
                    targets.append(cand)
            seen = set()
            for fi in targets:
                if fi is not None and id(fi) not in seen:
                    seen.add(id(fi))
                    self._apply(fi, uri)

    # 菜单：仅选中项显示，空白处返回空；name 与背景菜单区分开避免 Nautilus 动作覆盖
    def get_file_items(self, files):
        if not files:
            return []
        fis = list(files)
        uris = [f.get_uri() for f in fis]
        for u, f in zip(uris, fis):
            self._track(u, f)
        cur = [set(self._store.get(u)) for u in uris]
        sub = Nautilus.Menu()
        for kw, emoji, label in CUSTOM_BADGES:
            sub.append_item(self._badge_item(kw, emoji, label, cur, uris, fis))
        sys_menu = Nautilus.Menu()
        for kw, emoji, label in SYSTEM_BADGES:
            sys_menu.append_item(self._badge_item(kw, emoji, f"{label} ({kw})", cur, uris, fis))
        sys_parent = Nautilus.MenuItem(name="NautilusEmblem::system", label="📚 系统角标（18 个）")
        sys_parent.set_submenu(sys_menu)
        sub.append_item(sys_parent)
        clear = Nautilus.MenuItem(name="NautilusEmblem::clear", label="🧹 清除全部手动角标")
        clear.set_property("sensitive", any(bool(s - set(GIT_KEYWORDS)) for s in cur))
        clear.connect("activate", self._on_clear, uris, fis)
        sub.append_item(clear)
        top = Nautilus.MenuItem(name="NautilusEmblem::menu-file", label="🏷️ 角标")
        top.set_submenu(sub)
        return [top]

    def get_background_items(self, current_folder):
        return []

    def _badge_item(self, kw, emoji, label, cur, uris, fis):
        checked = all(kw in s for s in cur)
        item = Nautilus.MenuItem(name=f"NautilusEmblem::badge-{kw}",
                                 label=f"{emoji} {label}" + ("  ✓" if checked else ""))
        item.connect("activate", self._on_toggle, kw, uris, fis)
        return item

    def _on_toggle(self, _item, kw, uris, fis) -> None:
        self._store.toggle(uris, kw)
        self._refresh(uris, {u: f for u, f in zip(uris, fis)})

    def _on_clear(self, _item, uris, fis) -> None:
        self._store.clear_manual(uris)
        self._refresh(uris, {u: f for u, f in zip(uris, fis)})

    # Git 自动扫描（GLib 主循环异步子进程）
    def _on_git_scan_tick(self):
        self._git_tick_source = None
        if self._config.get("git_auto"):
            self._start_git_scan()
            interval = self._config.get("git_scan_interval")
            if interval > 0:
                self._git_tick_source = GLib.timeout_add(max(10, interval) * 1000, self._on_git_scan_tick)
        return False

    def _start_git_scan(self) -> None:
        if self._git_scanning:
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

    def _finish_git_scan(self) -> None:
        results, prev = dict(self._git_results), self._last_git_results
        self._store.sync_git(results)
        self._last_git_results, self._git_scanning = results, False
        changed = set(results) if prev is None else {
            p for p in set(results) | set(prev) if prev.get(p) != results.get(p)
        }
        self._refresh([Gio.File.new_for_path(p).get_uri() for p in changed])

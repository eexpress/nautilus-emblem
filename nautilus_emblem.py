"""Nautilus 角标扩展：图标化右键菜单、系统原生图标与自动 Git 推送状态角标。

兼容 Nautilus 4.1 扩展 API（nautilus-python >= 4.0，Nautilus >= 43）。

架构要点：
- Nautilus 4.1 的 Nautilus.MenuItem `icon` 属性已废弃且无效（官方注释：this has no effect），
  菜单项用「图形 Emoji + 名称 + ✓」呈现图标化效果。
- 手动与自动角标统一存放在自己的 JSON 存储，由 InfoProvider 调用 add_emblem(keyword) 渲染。
  更新已显示项时直接对强引用句柄执行 invalidate_extension_info() + 重新 add_emblem，
  利用 add_emblem 内部的 nautilus_file_changed 信号立即刷新界面（Nautilus 的异步
  pending_info_providers 重查不一定即时触发，单用 invalidate 会导致删/清不生效）。
- 不直接改 metadata::emblems 驱动显示：Nautilus 51 内部缓存的 metadata 不会随外部 GVfs 写入刷新。
- Git 推送角标无菜单项：完全在 GLib 主循环上用 Gio.Subprocess 异步扫描 ~ 下 2 层仓库并定时刷新。
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import threading

import gi

gi.require_version("Nautilus", "4.1")
from gi.repository import GLib, Gio, GObject, Nautilus  # noqa: E402

# (关键字, 菜单 Emoji 图标, 中文名称)；对应主题图标 emblem-<关键字>
CUSTOM_BADGES: tuple[tuple[str, str, str], ...] = (
    ("ne-star", "⭐", "收藏星"),
    ("ne-important", "❗", "重要"),
    ("ne-progress", "🕒", "进行中"),
    ("ne-done", "✅", "已完成"),
)

# F45 系统图标主题中实测可解析的 18 个原生角标关键字
SYSTEM_BADGES: tuple[tuple[str, str, str], ...] = (
    ("default", "✅", "绿勾默认"),
    ("favorite", "❤️", "红心收藏"),
    ("important", "❗", "红色重要"),
    ("urgent", "⏰", "紧急时钟"),
    ("new", "🔵", "蓝点新建"),
    ("generic", "➕", "绿色加号"),
    ("documents", "📄", "文档"),
    ("downloads", "⬇️", "下载"),
    ("mail", "✉️", "邮件"),
    ("package", "📦", "软件包"),
    ("photos", "🖼️", "照片"),
    ("system", "⚙️", "系统"),
    ("web", "🌐", "地球网络"),
    ("shared", "🔀", "共享"),
    ("readonly", "🔒", "只读锁"),
    ("symbolic-link", "↗️", "符号链接"),
    ("synchronizing", "🔄", "同步中"),
    ("unreadable", "🚫", "不可读"),
)

GIT_PUSH_OK = "ne-push-ok"   # emblem-ne-push-ok.svg：绿勾，已推送
GIT_PUSH_NO = "ne-push-no"   # emblem-ne-push-no.svg：红叉，未推送/无法确认推送
GIT_KEYWORDS = (GIT_PUSH_OK, GIT_PUSH_NO)
METADATA_ATTR = "metadata::emblems"

DEFAULT_CONFIG = {
    "max_emblems": 0,        # 0 表示不限制扩展提供的角标数量
    "rules": [],
    "git_auto": True,        # 自动扫描并给 Git 仓库根目录打推送角标
    "git_scan_root": "~",    # 扫描根目录
    "git_scan_depth": 2,     # 扫描根目录向下几层（2 表示 ~/repo 和 ~/group/repo）
    "git_scan_interval": 60, # 自动重扫间隔秒数；0 表示只在启动时扫描一次
}

_DATA_HOME = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
STORE_PATH = os.path.join(_DATA_HOME, "nautilus-emblem", "badges.json")
CONFIG_PATH = os.path.join(_CONFIG_HOME, "nautilus-emblem", "config.json")


def normalize_keyword(value: str) -> str:
    """add_emblem 接收不带 emblem- 前缀的关键字（Nautilus 自动查 emblem-<kw> 再回退 <kw>）。"""
    value = value.strip()
    return value[len("emblem-"):] if value.startswith("emblem-") else value


def _dedup_keywords(values) -> list[str]:
    result: list[str] = []
    for v in values or ():
        if not isinstance(v, str):
            continue
        kw = normalize_keyword(v)
        if kw and kw not in result:
            result.append(kw)
    return result


def _uri_key(uri: str) -> str:
    """本地文件用 (设备号, inode) 作键，重命名或同盘移动后角标不丢失。"""
    gfile = Gio.File.new_for_uri(uri)
    path = gfile.get_path() if gfile.is_native() else None
    if path:
        try:
            st = os.stat(path, follow_symlinks=False)
            return f"{st.st_dev}:{st.st_ino}"
        except OSError:
            pass
    return f"uri:{uri}"


def read_native_keywords(uri: str) -> list[str]:
    """读取原生 metadata::emblems（仅用于迁移/清理旧数据，不用于渲染状态判断）。"""
    try:
        gf = Gio.File.new_for_uri(uri)
        info = gf.query_info(METADATA_ATTR, Gio.FileQueryInfoFlags.NONE, None)
        attr_type = info.get_attribute_type(METADATA_ATTR)
        if attr_type == Gio.FileAttributeType.STRINGV:
            vals = info.get_attribute_stringv(METADATA_ATTR) or []
        elif attr_type == Gio.FileAttributeType.STRING:
            raw = info.get_attribute_string(METADATA_ATTR) or ""
            vals = raw.split(";") if raw else []
        else:
            vals = []
        return _dedup_keywords(vals)
    except Exception:
        return []


def write_native_keywords(uri: str, keywords: list[str]) -> bool:
    expected = _dedup_keywords(keywords)
    try:
        gf = Gio.File.new_for_uri(uri)
        info = Gio.FileInfo()
        info.set_attribute_stringv(METADATA_ATTR, list(expected))
        gf.set_attributes_from_info(info, Gio.FileQueryInfoFlags.NONE, None)
        return read_native_keywords(uri) == expected
    except Exception:
        return False


def _display_path(uri: str) -> str:
    """URI 转人类可读本地路径（中文等字符自动解码）。"""
    try:
        gfile = Gio.File.new_for_uri(uri)
        if gfile.is_native():
            p = gfile.get_path()
            if p:
                return p
    except Exception:
        pass
    return uri


class BadgeStore:
    """原子落盘的 JSON 角标存储；兼容 v2 纯列表格式，落盘为带 path 的 v3 可读格式。"""

    def __init__(self, path: str = STORE_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._mtime_ns: int | None = None
        self._entries: dict[str, list[str]] = {}
        self._paths: dict[str, str] = {}

    def _reload_if_needed_locked(self) -> None:
        try:
            mtime_ns = os.stat(self.path).st_mtime_ns
        except OSError:
            self._mtime_ns = None
            self._entries = {}
            self._paths = {}
            return
        if mtime_ns == self._mtime_ns:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            entries = data.get("entries", {}) if isinstance(data, dict) else {}
            parsed: dict[str, list[str]] = {}
            paths: dict[str, str] = {}
            if isinstance(entries, dict):
                for k, val in entries.items():
                    if isinstance(val, dict):
                        vals = val.get("emblems", [])
                        pth = val.get("path", "")
                    elif isinstance(val, list):
                        vals, pth = val, ""
                    else:
                        continue
                    clean = _dedup_keywords(vals) if isinstance(vals, list) else []
                    if clean:
                        parsed[str(k)] = clean
                        if pth:
                            paths[str(k)] = str(pth)
            self._entries = parsed
            self._paths = paths
        except (OSError, ValueError) as exc:
            print(f"nautilus-emblem: 读取 {self.path} 失败: {exc}", file=sys.stderr)
            return
        self._mtime_ns = mtime_ns

    def get(self, uri: str) -> list[str]:
        with self._lock:
            self._reload_if_needed_locked()
            return list(self._entries.get(_uri_key(uri), ()))

    def set_many(self, updates: dict[str, list[str]]) -> None:
        """批量写入若干 URI 的角标（空列表表示移除记录），只保存一次。"""
        with self._lock:
            self._reload_if_needed_locked()
            changed = False
            for uri, keywords in updates.items():
                key = _uri_key(uri)
                clean = _dedup_keywords(keywords)
                if clean:
                    pth = _display_path(uri)
                    if self._entries.get(key) != clean or self._paths.get(key) != pth:
                        self._entries[key] = clean
                        self._paths[key] = pth
                        changed = True
                elif key in self._entries:
                    self._entries.pop(key, None)
                    self._paths.pop(key, None)
                    changed = True
            if changed:
                self._save()

    def sync_git(self, desired_by_key: dict[str, str], paths_by_key: dict[str, str] | None = None) -> set[str]:
        """同步 Git 状态角标：保留手动角标、替换绿勾/红叉、清理已不存在的仓库记录。"""
        paths_by_key = paths_by_key or {}
        with self._lock:
            self._reload_if_needed_locked()
            all_keys = set(self._entries) | set(desired_by_key)
            new_entries: dict[str, list[str]] = {}
            new_paths: dict[str, str] = {}
            changed_keys: set[str] = set()
            for key in all_keys:
                old = self._entries.get(key, [])
                old_git = sorted(k for k in old if k in GIT_KEYWORDS)
                manual = [k for k in old if k not in GIT_KEYWORDS]
                new_git = [desired_by_key[key]] if key in desired_by_key else []
                if old_git != sorted(new_git):
                    changed_keys.add(key)
                combined = manual + new_git
                if combined:
                    new_entries[key] = combined
                    pth = paths_by_key.get(key) or self._paths.get(key)
                    if pth:
                        new_paths[key] = pth
            paths_changed = new_paths != self._paths
            if changed_keys or paths_changed or new_entries != self._entries:
                self._entries = new_entries
                self._paths = new_paths
                self._save()
            return changed_keys

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        out_entries: dict[str, dict] = {}
        for k, emblems in self._entries.items():
            item: dict = {}
            if self._paths.get(k):
                item["path"] = self._paths[k]
            item["emblems"] = emblems
            out_entries[k] = item
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 3, "entries": out_entries}, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, self.path)
        self._mtime_ns = os.stat(self.path).st_mtime_ns


class BadgeManager:
    """菜单与 InfoProvider 共享同一 JSON 存储，保证勾选状态与界面图标一致。"""

    def __init__(self, store: BadgeStore):
        self.store = store

    def get_set(self, uri: str) -> set[str]:
        return set(self.store.get(uri))

    def toggle(self, uris: list[str], keyword: str) -> bool:
        keyword = normalize_keyword(keyword)
        add = not all(keyword in self.get_set(uri) for uri in uris)
        plans: dict[str, list[str]] = {}
        for uri in uris:
            items = self.store.get(uri)
            if add and keyword not in items:
                items.append(keyword)
            elif not add:
                items = [k for k in items if k != keyword]
            plans[uri] = items
        self.store.set_many(plans)
        return add

    def clear_manual(self, uris: list[str]) -> None:
        """清除手动角标；Git 推送状态角标保留（由后台扫描器负责维护）。"""
        plans = {}
        for uri in uris:
            keep = [k for k in self.store.get(uri) if k in GIT_KEYWORDS]
            plans[uri] = keep
        self.store.set_many(plans)


def _run_git(repo_dir: str, args: list[str], timeout: float = 5.0):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        ["git", *args], cwd=repo_dir, env=env,
        capture_output=True, text=True, timeout=timeout,
    )


_GIT_STATUS_ARGS = ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "--untracked-files=no"]


def git_push_status(path: str, runner=None) -> dict:
    """同步检查单个仓库推送状态（供测试或工具函数使用；扩展内使用异步版本）。"""
    root = path if os.path.isdir(path) else ""
    try:
        if runner is None:
            r = _run_git(root, _GIT_STATUS_ARGS)
        else:
            r = runner(root, _GIT_STATUS_ARGS)
        if r.returncode != 0:
            return {"status": "not-git", "root": None, "icon": None, "detail": "不在 Git 仓库内"}
        icon = parse_git_status_porcelain_v2(r.stdout)
        status = "ok" if icon == GIT_PUSH_OK else "unpushed"
        return {"status": status, "root": root, "icon": icon,
                "detail": "已推送" if status == "ok" else "存在未推送提交或未配置上游"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "unpushed", "root": root, "icon": GIT_PUSH_NO, "detail": f"检查失败: {exc}"}


def parse_git_status_porcelain_v2(text: str) -> str:
    """解析 git status --porcelain=v2 --branch 的分支头，返回绿勾或红叉关键字。"""
    oid_valid = False
    has_upstream = False
    ahead = None
    for line in text.splitlines():
        if not line.startswith("# "):
            continue
        if line.startswith("# branch.oid "):
            val = line[len("# branch.oid "):].strip()
            oid_valid = bool(val) and val != "(initial)"
        elif line.startswith("# branch.upstream "):
            has_upstream = bool(line[len("# branch.upstream "):].strip())
        elif line.startswith("# branch.ab "):
            m = re.search(r"\+(\d+)", line[len("# branch.ab "):])
            if m:
                ahead = int(m.group(1))
    if oid_valid and has_upstream and ahead == 0:
        return GIT_PUSH_OK
    return GIT_PUSH_NO


def discover_git_repos(scan_root: str, max_depth: int = 2) -> list[str]:
    """扫描 scan_root 向下最多 max_depth 层的 Git 仓库根目录（含 .git 目录或文件）。

    - 跳过隐藏目录（. 开头）和符号链接目录；
    - 一旦发现某层目录是 Git 仓库，就不再深入该仓库内部找嵌套仓库。
    """
    base = os.path.abspath(os.path.expanduser(scan_root))
    if not os.path.isdir(base) or max_depth < 1:
        return []

    found: list[str] = []

    def scan_level(dir_path: str, depth: int) -> None:
        try:
            entries = sorted(os.scandir(dir_path), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            path = os.path.join(dir_path, entry.name)
            if os.path.exists(os.path.join(path, ".git")):
                found.append(path)
                continue
            if depth < max_depth:
                scan_level(path, depth + 1)

    scan_level(base, 1)
    return sorted(found)


def run_git_scan_once(store: BadgeStore, scan_root: str, max_depth: int = 2) -> dict[str, str]:
    """同步执行一次扫描并写入存储（供测试；扩展运行期使用 GLib 异步版本，不阻塞主线程）。"""
    results: dict[str, str] = {}
    for root in discover_git_repos(scan_root, max_depth):
        results[root] = git_push_status(root)["icon"] or GIT_PUSH_NO
    desired_by_key = {}
    paths_by_key = {}
    for root, icon in results.items():
        k = _uri_key(Gio.File.new_for_path(root).get_uri())
        desired_by_key[k] = icon
        paths_by_key[k] = root
    store.sync_git(desired_by_key, paths_by_key)
    return results


def rule_matches(rule: dict, filename: str, is_dir: bool) -> bool:
    """规则须至少包含 names、extensions、pattern 之一；各条件之间为 AND。"""
    if "is_dir" in rule and (not isinstance(rule["is_dir"], bool) or rule["is_dir"] != is_dir):
        return False

    has_selector = False
    names = rule.get("names")
    if isinstance(names, list) and names:
        has_selector = True
        if filename not in names:
            return False

    exts = rule.get("extensions")
    if isinstance(exts, list) and exts:
        has_selector = True
        lower_name = filename.lower()
        if not any(lower_name.endswith("." + str(e).lower().lstrip(".")) for e in exts):
            return False

    pattern = rule.get("pattern")
    if isinstance(pattern, str) and pattern:
        has_selector = True
        if not fnmatch.fnmatch(filename, pattern):
            return False

    return has_selector


def _normalize_config_data(data: dict) -> dict:
    """把第一版默认配置 max_emblems=3 迁移为不限制。"""
    data = dict(data)
    if set(data) <= {"max_emblems", "rules"} and data.get("max_emblems") == 3 and data.get("rules") == []:
        data["max_emblems"] = 0
    return data


class RuleConfig:
    """从 JSON 读取配置，按 mtime 缓存；只整体替换字典，主线程与后台线程读取安全。"""

    def __init__(self, path: str = CONFIG_PATH, create_default: bool = False):
        self.path = path
        self._mtime_ns: int | None = None
        self._data = dict(DEFAULT_CONFIG)
        if create_default and not os.path.exists(path):
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(DEFAULT_CONFIG, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
            except OSError as exc:
                print(f"nautilus-emblem: 创建默认配置失败: {exc}", file=sys.stderr)

    def _reload_if_needed(self) -> None:
        try:
            mtime_ns = os.stat(self.path).st_mtime_ns
        except OSError:
            if self._mtime_ns is not None:
                self._mtime_ns = None
                self._data = dict(DEFAULT_CONFIG)
            return
        if mtime_ns == self._mtime_ns:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self._data = _normalize_config_data(data)
                self._mtime_ns = mtime_ns
        except (OSError, ValueError) as exc:
            print(f"nautilus-emblem: 配置 {self.path} 无效: {exc}", file=sys.stderr)
            self._mtime_ns = mtime_ns

    def icons_for(self, filename: str, is_dir: bool) -> list[str]:
        self._reload_if_needed()
        found: list[str] = []
        rules = self._data.get("rules", [])
        if not isinstance(rules, list):
            return found
        for rule in rules:
            if not isinstance(rule, dict) or not rule_matches(rule, filename, is_dir):
                continue
            icon = rule.get("emblem")
            if isinstance(icon, str) and icon:
                kw = normalize_keyword(icon)
                if kw and kw not in found:
                    found.append(kw)
        return found

    @property
    def max_emblems(self) -> int:
        self._reload_if_needed()
        try:
            return max(0, int(self._data.get("max_emblems", 0)))
        except (TypeError, ValueError):
            return 0

    @property
    def git_auto(self) -> bool:
        self._reload_if_needed()
        return bool(self._data.get("git_auto", True))

    @property
    def git_scan_root(self) -> str:
        self._reload_if_needed()
        val = self._data.get("git_scan_root", "~")
        return os.path.expanduser(str(val)) if isinstance(val, str) and val else os.path.expanduser("~")

    @property
    def git_scan_depth(self) -> int:
        self._reload_if_needed()
        try:
            return max(1, min(5, int(self._data.get("git_scan_depth", 2))))
        except (TypeError, ValueError):
            return 2

    @property
    def git_scan_interval(self) -> int:
        self._reload_if_needed()
        try:
            return max(0, int(self._data.get("git_scan_interval", 60)))
        except (TypeError, ValueError):
            return 60


class NautilusEmblemExtension(
    GObject.GObject, Nautilus.InfoProvider, Nautilus.MenuProvider
):
    def __init__(self):
        super().__init__()
        self._store = BadgeStore()
        self._badges = BadgeManager(self._store)
        self._config = RuleConfig(create_default=True)
        self._handles: dict[str, object] = {}
        # 自动 Git 扫描完全跑在 GLib 主循环上（Gio.Subprocess 异步），不启用 Python 子线程
        self._git_scanning = False
        self._git_queue: list[str] = []
        self._git_procs: dict = {}
        self._git_results: dict[str, str] = {}
        self._last_git_results: dict[str, str] | None = None
        self._git_tick_source: int | None = None
        if self._config.git_auto:
            self._git_tick_source = GLib.timeout_add(1500, self._on_git_scan_tick)

    # Nautilus.InfoProvider
    def _desired_keywords(self, uri: str, name: str = "", is_dir: bool = False) -> list[str]:
        icons: list[str] = []
        for kw in self._store.get(uri):
            if kw not in icons:
                icons.append(kw)
        for kw in self._config.icons_for(name, is_dir):
            if kw not in icons:
                icons.append(kw)
        limit = self._config.max_emblems
        return icons if limit == 0 else icons[:limit]

    def update_file_info(self, file):
        if file.is_gone():
            return
        uri = file.get_uri()
        self._track_handle(uri, file)
        for kw in self._desired_keywords(uri, file.get_name() or "", file.is_directory()):
            try:
                file.add_emblem(kw)
            except Exception as exc:
                print(f"nautilus-emblem: 添加角标 {kw} 失败: {exc}", file=sys.stderr)

    def _apply_to_handle(self, fi, uri: str) -> None:
        try:
            if fi.is_gone():
                return
            kws = self._desired_keywords(uri, fi.get_name() or "", fi.is_directory())
            fi.invalidate_extension_info()
            for kw in kws:
                fi.add_emblem(kw)
        except Exception as exc:
            print(f"nautilus-emblem: 刷新角标失败 ({uri}): {exc}", file=sys.stderr)

    def _refresh_uris_now(self, uris: list[str], extra_handles: dict[str, object] | None = None) -> None:
        """同时刷新 Nautilus 应用缓存中的实时句柄、已知句柄以及菜单传入的句柄。"""
        extra_handles = extra_handles or {}
        for uri in uris:
            targets: list = []
            lu = None
            try:
                lu = Nautilus.FileInfo.lookup_for_uri(uri)
            except Exception:
                lu = None
            if lu is not None:
                targets.append(lu)
            cached = self._handles.get(uri)
            if cached is not None and all(cached != t for t in targets):
                targets.append(cached)
            ext_h = extra_handles.get(uri)
            if ext_h is not None and all(ext_h != t for t in targets):
                targets.append(ext_h)
            for fi in targets:
                self._apply_to_handle(fi, uri)

    def _track_handle(self, uri: str, file) -> None:
        # 必须强引用：弱引用指向的 Python FileInfo 包装对象在 update_file_info 返回后会被回收
        self._handles[uri] = file
        if len(self._handles) > 3000:
            # 淘汰最早的一半，保留近期可见项
            keys = list(self._handles.keys())[:-1500]
            for k in keys:
                self._handles.pop(k, None)

    # Nautilus.MenuProvider（只保留手动角标菜单，不含 Git 项）
    def get_file_items(self, files):
        if not files:
            return []
        file_infos = list(files)
        for f in file_infos:
            self._track_handle(f.get_uri(), f)
        uris = [f.get_uri() for f in file_infos]
        return [self._build_menu(uris, file_infos)]

    def get_background_items(self, current_folder):
        # 空白处右键不提供「角标」菜单：给当前/上层目录本身打标不直观，
        # 也容易和给子目录打标混淆（此外背景菜单与选中菜单同 action 名还会互相覆盖）。
        return []

    def _build_menu(self, uris, file_infos):
        top = Nautilus.MenuItem(name="NautilusEmblem::menu-file", label="🏷️ 角标")
        submenu = Nautilus.Menu()
        current = [self._badges.get_set(uri) for uri in uris]

        for kw, emoji, label in CUSTOM_BADGES:
            submenu.append_item(self._badge_item(kw, emoji, label, current, uris, file_infos))

        sys_parent = Nautilus.MenuItem(
            name="NautilusEmblem::system", label="📚 系统角标（18 个）"
        )
        sys_menu = Nautilus.Menu()
        for kw, emoji, label in SYSTEM_BADGES:
            sys_menu.append_item(self._badge_item(kw, emoji, f"{label} ({kw})", current, uris, file_infos))
        sys_parent.set_submenu(sys_menu)
        submenu.append_item(sys_parent)

        clear_item = Nautilus.MenuItem(
            name="NautilusEmblem::clear", label="🧹 清除全部手动角标"
        )
        manual_sets = [s - set(GIT_KEYWORDS) for s in current]
        clear_item.set_property("sensitive", any(bool(s) for s in manual_sets))
        clear_item.connect("activate", self._on_clear, uris, file_infos)
        submenu.append_item(clear_item)

        top.set_submenu(submenu)
        return top

    def _badge_item(self, kw, emoji, label, current_sets, uris, file_infos):
        checked = all(kw in s for s in current_sets)
        item = Nautilus.MenuItem(
            name=f"NautilusEmblem::badge-{kw}",
            label=f"{emoji} {label}" + ("  ✓" if checked else ""),
        )
        item.connect("activate", self._on_toggle, kw, uris, file_infos)
        return item

    def _refresh_files(self, file_infos) -> None:
        infos = list(file_infos)
        extra = {fi.get_uri(): fi for fi in infos}
        self._refresh_uris_now(list(extra.keys()), extra)

    def _on_toggle(self, _item, kw, uris, file_infos) -> None:
        self._badges.toggle(uris, kw)
        self._refresh_files(file_infos)

    def _on_clear(self, _item, uris, file_infos) -> None:
        self._badges.clear_manual(uris)
        self._refresh_files(file_infos)

    # 自动 Git 扫描（GLib 主循环 + Gio.Subprocess 异步，UI 不阻塞）
    def _on_git_scan_tick(self):
        self._git_tick_source = None
        if self._config.git_auto:
            self._start_git_scan()
            interval = self._config.git_scan_interval
            if interval > 0:
                self._git_tick_source = GLib.timeout_add(
                    max(10, interval) * 1000, self._on_git_scan_tick
                )
        return False

    def _run_git_scan_now(self) -> None:
        """立即触发一轮异步扫描（已有一轮在跑则忽略）。"""
        if self._config.git_auto and not self._git_scanning:
            self._start_git_scan()

    def _start_git_scan(self) -> None:
        if self._git_scanning:
            return
        self._git_queue = list(discover_git_repos(self._config.git_scan_root, self._config.git_scan_depth))
        self._git_results = {}
        self._git_scanning = True
        self._pump_git_queue()

    def _pump_git_queue(self) -> None:
        if not self._git_scanning:
            return
        while self._git_queue and len(self._git_procs) < 4:
            root = self._git_queue.pop(0)
            argv = ["git", "-C", root] + _GIT_STATUS_ARGS
            try:
                proc = Gio.Subprocess.new(
                    argv,
                    Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
                )
            except Exception:
                self._git_results[root] = GIT_PUSH_NO
                continue
            info = {"root": root, "tid": None, "timeout_fired": False}
            info["tid"] = GLib.timeout_add(5000, self._on_git_proc_timeout, proc)
            self._git_procs[proc] = info
            proc.communicate_async(None, None, self._on_git_proc_done, None)

        if not self._git_queue and not self._git_procs:
            self._finish_git_scan()

    def _on_git_proc_timeout(self, proc):
        info = self._git_procs.get(proc)
        if info is not None and not info["timeout_fired"]:
            info["timeout_fired"] = True
            try:
                proc.force_exit()
            except Exception:
                pass
        return False

    def _on_git_proc_done(self, proc, res, _user_data=None):
        info = self._git_procs.pop(proc, None)
        if info is None:
            return
        if info["tid"] is not None and not info["timeout_fired"]:
            GLib.source_remove(info["tid"])
        root = info["root"]
        icon = GIT_PUSH_NO
        try:
            ok, out, _err = proc.communicate_finish(res)
            raw = out.get_data() if hasattr(out, "get_data") else bytes(out)
            if ok and proc.get_successful():
                icon = parse_git_status_porcelain_v2(raw.decode("utf-8", "replace"))
        except Exception as exc:
            print(f"nautilus-emblem: 读取 Git 状态失败 ({root}): {exc}", file=sys.stderr)
            icon = GIT_PUSH_NO
        self._git_results[root] = icon
        self._pump_git_queue()

    def _finish_git_scan(self) -> None:
        results = dict(self._git_results)
        desired_by_key = {}
        paths_by_key = {}
        for path, icon in results.items():
            k = _uri_key(Gio.File.new_for_path(path).get_uri())
            desired_by_key[k] = icon
            paths_by_key[k] = path
        self._store.sync_git(desired_by_key, paths_by_key)

        prev = self._last_git_results
        changed_paths = set(results) if prev is None else {
            p for p in set(results) | set(prev) if prev.get(p) != results.get(p)
        }
        self._last_git_results = results
        self._git_scanning = False

        self._refresh_uris_now([Gio.File.new_for_path(path).get_uri() for path in changed_paths])

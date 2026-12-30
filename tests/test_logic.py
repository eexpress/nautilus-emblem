import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gi.repository import Gio  # noqa: E402
from nautilus_emblem import (  # noqa: E402
    GIT_PUSH_NO, GIT_PUSH_OK, BadgeStore, Config, NautilusEmblemExtension, _uri_key,
    discover_git_repos, normalize_keyword, parse_git_status_porcelain_v2,
)

GIT_AVAILABLE = shutil.which("git") is not None
GIT_STATUS_ARGS = ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "--untracked-files=normal"]


def run_cmd(cwd, *args):
    r = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败 {' '.join(args)}: {r.stderr}")


def status_of(repo):
    r = subprocess.run(["git", "-C", repo] + GIT_STATUS_ARGS, capture_output=True, text=True)
    return parse_git_status_porcelain_v2(r.stdout) if r.returncode == 0 else None


def scan_once_sync(store, scan_root, max_depth=2):
    results = {p: status_of(p) or GIT_PUSH_NO for p in discover_git_repos(scan_root, max_depth)}
    store.sync_git(results)
    return results


class StoreAndConfigTests(unittest.TestCase):
    def test_keyword_normalize(self):
        self.assertEqual(normalize_keyword("emblem-ne-star"), "ne-star")
        self.assertEqual(normalize_keyword("favorite"), "favorite")

    def test_config_defaults_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cfg.json")
            cfg = Config(p)
            self.assertEqual(cfg.get("max_emblems"), 0)
            self.assertEqual(cfg.get("git_scan_depth"), 2)
            with open(p, "w") as f:
                json.dump({"max_emblems": 3, "git_scan_depth": 9, "git_auto": False}, f)
            self.assertEqual(cfg.get("max_emblems"), 3)
            self.assertEqual(cfg.get("git_scan_depth"), 5)
            self.assertFalse(cfg.get("git_auto"))

    def test_toggle_remove_clear_rename_and_git_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1, p2 = os.path.join(tmp, "a.txt"), os.path.join(tmp, "b.txt")
            open(p1, "w").close()
            store = BadgeStore(os.path.join(tmp, "sub", "badges.json"))
            u1 = Gio.File.new_for_path(p1).get_uri()

            for kw in ("ne-star", "ne-important", "ne-progress", "ne-done"):
                store.toggle([u1], kw)
            self.assertEqual(set(store.get(u1)), {"ne-star", "ne-important", "ne-progress", "ne-done"})
            store.toggle([u1], "ne-important")
            self.assertNotIn("ne-important", store.get(u1))
            os.rename(p1, p2)  # inode 不变
            u2 = Gio.File.new_for_path(p2).get_uri()
            store.toggle([u1], "ne-important")  # 加回
            store.clear_manual([u2])
            self.assertEqual(store.get(u2), [])

            # Git 状态同步：保留手动、去掉失效仓库的 Git 标
            store.set_many({u2: ["favorite", GIT_PUSH_NO]})
            store.sync_git({})
            self.assertEqual(store.get(u2), ["favorite"])
            store.clear_manual([u2])
            self.assertEqual(store.get(u2), [])

    def test_v3_path_field_and_legacy_v2_compat(self):
        with tempfile.TemporaryDirectory() as d:
            dpath = os.path.join(d, "中文目录")
            os.mkdir(dpath)
            uri = Gio.File.new_for_path(dpath).get_uri()
            p = os.path.join(d, "badges.json")
            key = _uri_key(uri)
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"version": 2, "entries": {key: ["ne-star"]}}, f)
            store = BadgeStore(p)
            self.assertEqual(store.get(uri), ["ne-star"])
            store.toggle([uri], "favorite")
            with open(p, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["version"], 3)
            self.assertEqual(saved["entries"][key]["path"], dpath)
            store.clear_manual([uri])
            with open(p, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["entries"], {})


class GitTests(unittest.TestCase):
    def test_porcelain_v2_parser(self):
        p = parse_git_status_porcelain_v2
        self.assertEqual(p("# branch.oid abc\n# branch.upstream origin/main\n# branch.ab +0 -3\n"), GIT_PUSH_OK)
        self.assertEqual(p("# branch.oid abc\n# branch.upstream origin/main\n# branch.ab +2 -0\n"), GIT_PUSH_NO)
        self.assertEqual(p("# branch.oid abc\n# branch.head main\n"), GIT_PUSH_NO)
        self.assertEqual(p("# branch.oid (initial)\n# branch.upstream origin/main\n"), GIT_PUSH_NO)
        base = "# branch.oid abc\n# branch.upstream origin/main\n# branch.ab +0 -0\n"
        self.assertEqual(p(base + "? untracked.txt\n"), GIT_PUSH_NO)
        self.assertEqual(p(base + "1 .M N... 100644 100644 100644 abc def a.txt\n"), GIT_PUSH_NO)
        self.assertEqual(p(base + "2 .M N... 100644 100644 100644 abc def a.txt\n"), GIT_PUSH_NO)

    def test_discover_depth_hidden_symlink_nested_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            for sub in ("repo1/.git", "group/repo2/.git", "group/sub/repo3/.git",
                        ".hidden/repo4/.git", "repo1/nested/.git"):
                os.makedirs(os.path.join(tmp, sub))
            os.makedirs(os.path.join(tmp, "wt"))
            open(os.path.join(tmp, "wt", ".git"), "w").close()
            os.symlink(os.path.join(tmp, "repo1"), os.path.join(tmp, "link-repo"))
            self.assertEqual([os.path.relpath(p, tmp) for p in discover_git_repos(tmp, 2)],
                             ["group/repo2", "repo1", "wt"])

    @unittest.skipUnless(GIT_AVAILABLE, "未安装 git")
    def test_push_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote, repo = os.path.join(tmp, "remote.git"), os.path.join(tmp, "repo")
            run_cmd(tmp, "git", "init", "--bare", "-b", "main", remote)
            run_cmd(tmp, "git", "init", "-b", "main", repo)
            run_cmd(repo, "git", "config", "user.email", "t@e.com")
            run_cmd(repo, "git", "config", "user.name", "T")
            run_cmd(repo, "git", "remote", "add", "origin", remote)
            for name in ("a.txt", "b.txt"):
                with open(os.path.join(repo, name), "w") as f:
                    f.write(name)
                run_cmd(repo, "git", "add", name)
                run_cmd(repo, "git", "commit", "-m", name)
                if name == "a.txt":
                    run_cmd(repo, "git", "push", "-u", "origin", "main")
                    self.assertEqual(status_of(repo), GIT_PUSH_OK)
            self.assertEqual(status_of(repo), GIT_PUSH_NO)
            store = BadgeStore(os.path.join(tmp, "store.json"))
            self.assertEqual(scan_once_sync(store, tmp)[repo], GIT_PUSH_NO)
            run_cmd(repo, "git", "push")
            scan_once_sync(store, tmp)
            self.assertIn(GIT_PUSH_OK, store.get(Gio.File.new_for_path(repo).get_uri()))
            # 未跟踪文件 / 未提交修改 → 红叉；清理后恢复绿勾
            open(os.path.join(repo, "xxxx"), "w").close()
            self.assertEqual(status_of(repo), GIT_PUSH_NO)
            os.remove(os.path.join(repo, "xxxx"))
            self.assertEqual(status_of(repo), GIT_PUSH_OK)
            with open(os.path.join(repo, "a.txt"), "a") as f:
                f.write("dirty")
            self.assertEqual(status_of(repo), GIT_PUSH_NO)


class FakeInfo:
    def __init__(self, uri):
        self.uri, self.emblems, self.invalidated, self.gone = uri, [], 0, False

    def is_gone(self):
        return self.gone

    def get_uri(self):
        return self.uri

    def invalidate_extension_info(self):
        self.invalidated += 1

    def add_emblem(self, kw):
        self.emblems.append(kw)


class ScanRefreshTests(unittest.TestCase):
    def _fake_ext(self, tmp):
        store = BadgeStore(os.path.join(tmp, "badges.json"))
        ext = types.SimpleNamespace(
            _store=store, _config=Config(os.path.join(tmp, "cfg.json")),
            _handles={}, _git_scanning=True, _git_queue=[], _git_procs={},
            _git_results={}, _last_git_results=None, _git_tick_source=77,
            _git_rescan_pending=False, _git_force_refresh=False,
            _refresh=lambda uris: NautilusEmblemExtension._refresh(ext, uris),
            _apply=lambda fi, uri: NautilusEmblemExtension._apply(ext, fi, uri),
            _on_queued_rescan=lambda: NautilusEmblemExtension._on_queued_rescan(ext),
            _start_git_scan=lambda force_refresh=False: NautilusEmblemExtension._start_git_scan(ext, force_refresh),
            _schedule_git_timer=lambda delay_ms=None: NautilusEmblemExtension._schedule_git_timer(ext, delay_ms),
            _on_git_scan_tick=lambda: None,
        )
        return ext

    def test_apply_does_not_invalidate_and_refresh_invalidates_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = self._fake_ext(tmp)
            repo = os.path.join(tmp, "repo")
            os.mkdir(repo)
            uri = Gio.File.new_for_path(repo).get_uri()
            ext._store.set_many({uri: [GIT_PUSH_OK, "ne-star"]})
            fi = FakeInfo(uri)
            ext._apply(fi, uri)
            self.assertEqual(fi.emblems, [GIT_PUSH_OK, "ne-star"])
            self.assertEqual(fi.invalidated, 0)
            ext._handles[uri] = fi
            with mock.patch("nautilus_emblem.Nautilus.FileInfo.lookup_for_uri", side_effect=RuntimeError):
                ext._refresh([uri])
            self.assertEqual(fi.invalidated, 1)
            self.assertEqual(fi.emblems, [GIT_PUSH_OK, "ne-star", GIT_PUSH_OK, "ne-star"])

    def test_switch_scan_queues_during_running_scan_and_refreshes_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = self._fake_ext(tmp)
            repo = os.path.join(tmp, "repo")
            os.mkdir(repo)
            ext._last_git_results = {repo: GIT_PUSH_OK}
            ext._start_git_scan(force_refresh=True)
            self.assertTrue(ext._git_rescan_pending)
            self.assertTrue(ext._git_force_refresh)

            refreshed, scheduled, removed = [], [], []
            ext._refresh = refreshed.extend
            ext._git_results = {repo: GIT_PUSH_OK}  # 与上次结果相同也应全量刷新
            with mock.patch("nautilus_emblem.GLib.source_remove", side_effect=removed.append), \
                    mock.patch("nautilus_emblem.GLib.timeout_add", side_effect=lambda ms, cb: scheduled.append((ms, cb)) or 99):
                NautilusEmblemExtension._finish_git_scan(ext)
            self.assertEqual(refreshed, [Gio.File.new_for_path(repo).get_uri()])
            self.assertFalse(ext._git_rescan_pending)
            self.assertFalse(ext._git_force_refresh)
            # 既有 200ms 后的补扫定时器，也有刷新后重置的 30 秒兜底定时器，旧定时器已移除
            self.assertEqual([ms for ms, _ in scheduled], [200, 30000])
            self.assertEqual(removed, [77])
            self.assertEqual(ext._git_tick_source, 99)


if __name__ == "__main__":
    unittest.main()

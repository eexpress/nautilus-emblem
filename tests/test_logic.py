import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gi.repository import Gio  # noqa: E402
from nautilus_emblem import (  # noqa: E402
    GIT_PUSH_NO,
    GIT_PUSH_OK,
    BadgeManager,
    BadgeStore,
    RuleConfig,
    discover_git_repos,
    git_push_status,
    normalize_keyword,
    rule_matches,
    run_git_scan_once,
)

GIT_AVAILABLE = shutil.which("git") is not None


def run_cmd(cwd, *args):
    r = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败 {' '.join(args)}: {r.stderr}")


class RuleMatchTests(unittest.TestCase):
    def test_requires_selector(self):
        self.assertFalse(rule_matches({"emblem": "x"}, "a.py", False))

    def test_extension_including_multi_suffix_and_case(self):
        rule = {"extensions": [".py", "tar.gz"]}
        self.assertTrue(rule_matches(rule, "Main.PY", False))
        self.assertTrue(rule_matches(rule, "backup.TAR.GZ", False))
        self.assertFalse(rule_matches(rule, "py.txt", False))

    def test_names_pattern_is_dir_are_combined(self):
        rule = {"names": ["TODO.md"], "pattern": "*.md", "is_dir": False}
        self.assertTrue(rule_matches(rule, "TODO.md", False))
        self.assertFalse(rule_matches(rule, "TODO.md", True))
        self.assertFalse(rule_matches(rule, "README.md", False))

    def test_keyword_normalization_and_legacy_max_emblems_migration(self):
        self.assertEqual(normalize_keyword("emblem-ne-star"), "ne-star")
        self.assertEqual(normalize_keyword("favorite"), "favorite")
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "cfg.json")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"max_emblems": 3, "rules": []}, fh)
            cfg = RuleConfig(p)
            self.assertEqual(cfg.max_emblems, 0)
            self.assertEqual(cfg.git_scan_depth, 2)
            self.assertEqual(cfg.git_scan_root, os.path.expanduser("~"))


class PureStoreManagerTests(unittest.TestCase):
    def test_toggle_remove_and_clear_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "a.txt")
            p2 = os.path.join(tmp, "b.txt")
            open(p1, "w").close()
            store = BadgeStore(os.path.join(tmp, "sub", "badges.json"))
            mgr = BadgeManager(store)
            u1 = Gio.File.new_for_path(p1).get_uri()

            for kw in ("ne-star", "ne-important", "ne-progress", "ne-done"):
                mgr.toggle([u1], kw)
            # 4 个角标全部在，不丢第 4 个
            self.assertEqual(mgr.get_set(u1), {"ne-star", "ne-important", "ne-progress", "ne-done"})

            # 去掉一个：去掉再查询必须不存在
            self.assertFalse(mgr.toggle([u1], "ne-important"))
            self.assertNotIn("ne-important", mgr.get_set(u1))
            # 再加回来
            self.assertTrue(mgr.toggle([u1], "ne-important"))
            self.assertIn("ne-important", mgr.get_set(u1))

            # 重命名后 inode 不变仍能清除
            p2 = os.path.join(tmp, "b.txt")
            os.rename(p1, p2)
            u2 = Gio.File.new_for_path(p2).get_uri()
            mgr.clear_manual([u2])
            self.assertEqual(mgr.get_set(u2), set())

    def test_sync_git_preserves_manual_and_prunes_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = BadgeStore(os.path.join(tmp, "s.json"))
            repo_a = os.path.join(tmp, "a")
            repo_b = os.path.join(tmp, "b")
            os.makedirs(repo_a); os.makedirs(repo_b)
            ua = Gio.File.new_for_path(repo_a).get_uri()
            ub = Gio.File.new_for_path(repo_b).get_uri()
            key_a = store_key(ua)

            store.set_many({ua: ["favorite", GIT_PUSH_NO], ub: [GIT_PUSH_OK]})
            # 只保留 A（且 A 变为已推送绿勾）；B 仓库不再被扫描到，它的 Git 角标应清掉
            store.sync_git({key_a: GIT_PUSH_OK})
            self.assertEqual(store.get(ua), ["favorite", GIT_PUSH_OK])
            self.assertEqual(store.get(ub), [])
            # 清除手动角标时不动 Git 绿勾
            BadgeManager(store).clear_manual([ua])
            self.assertEqual(store.get(ua), [GIT_PUSH_OK])


def store_key(uri):
    # 与内部 _uri_key 保持一致：直接经 get/set 验证键值行为，此处从内部函数导入
    from nautilus_emblem import _uri_key
    return _uri_key(uri)


class DiscoverGitReposTests(unittest.TestCase):
    def test_depth_2_hidden_symlink_and_nested_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "repo1", ".git"))
            os.makedirs(os.path.join(tmp, "group", "repo2", ".git"))
            # 第 3 层仓库不应被扫到
            os.makedirs(os.path.join(tmp, "group", "sub", "repo3", ".git"))
            # 隐藏目录下的仓库不扫
            os.makedirs(os.path.join(tmp, ".hidden", "repo4", ".git"))
            # repo1 内部的嵌套仓库不再深入
            os.makedirs(os.path.join(tmp, "repo1", "nested", ".git"))
            # worktree 的 .git 是文件也要算
            os.makedirs(os.path.join(tmp, "wt"))
            open(os.path.join(tmp, "wt", ".git"), "w").close()
            # 符号链接目录不跟随
            os.symlink(os.path.join(tmp, "repo1"), os.path.join(tmp, "link-repo"))

            repos = [os.path.relpath(p, tmp) for p in discover_git_repos(tmp, 2)]
            self.assertEqual(repos, ["group/repo2", "repo1", "wt"])


@unittest.skipUnless(GIT_AVAILABLE, "未安装 git")
class GitPushStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=os.path.expanduser("~"))
        self.remote = os.path.join(self.tmp, "remote.git")
        self.repo = os.path.join(self.tmp, "repo")
        run_cmd(self.tmp, "git", "init", "--bare", "-b", "main", self.remote)
        run_cmd(self.tmp, "git", "init", "-b", "main", self.repo)
        run_cmd(self.repo, "git", "config", "user.email", "test@example.com")
        run_cmd(self.repo, "git", "config", "user.name", "Test")
        run_cmd(self.repo, "git", "remote", "add", "origin", self.remote)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def commit(self, name, content):
        with open(os.path.join(self.repo, name), "w") as f:
            f.write(content)
        run_cmd(self.repo, "git", "add", name)
        run_cmd(self.repo, "git", "commit", "-m", name)

    def test_git_push_lifecycle_and_full_scan(self):
        self.commit("a.txt", "1")
        run_cmd(self.repo, "git", "push", "-u", "origin", "main")

        # 仓库放在 tmp/repo：相对扫描根 tmp 为第 1 层，可自动发现并写绿勾
        store = BadgeStore(os.path.join(self.tmp, "store.json"))
        res = run_git_scan_once(store, self.tmp, max_depth=2)
        self.assertEqual(res[self.repo], GIT_PUSH_OK)
        uri = Gio.File.new_for_path(self.repo).get_uri()
        self.assertIn(GIT_PUSH_OK, store.get(uri))

        self.commit("b.txt", "2")
        res2 = run_git_scan_once(store, self.tmp, max_depth=2)
        self.assertEqual(res2[self.repo], GIT_PUSH_NO)
        self.assertIn(GIT_PUSH_NO, store.get(uri))

        run_cmd(self.repo, "git", "push")
        self.assertEqual(git_push_status(self.repo)["status"], "ok")


if __name__ == "__main__":
    unittest.main()

class PorcelainParseTests(unittest.TestCase):
    def test_porcelain_v2_parser(self):
        from nautilus_emblem import parse_git_status_porcelain_v2 as p
        self.assertEqual(p("# branch.oid abc123\n# branch.upstream origin/main\n# branch.ab +0 -3\n"), GIT_PUSH_OK)
        self.assertEqual(p("# branch.oid abc123\n# branch.upstream origin/main\n# branch.ab +2 -0\n"), GIT_PUSH_NO)
        self.assertEqual(p("# branch.oid abc123\n# branch.head main\n"), GIT_PUSH_NO)
        self.assertEqual(p("# branch.oid (initial)\n# branch.upstream origin/main\n"), GIT_PUSH_NO)

class ReadableStoreFormatTests(unittest.TestCase):
    def test_v3_path_field_and_legacy_v2_list_compat(self):
        import json, tempfile
        from nautilus_emblem import BadgeStore
        with tempfile.TemporaryDirectory() as d:
            dpath = os.path.join(d, "中文目录")
            os.mkdir(dpath)
            uri = __import__('gi').repository.Gio.File.new_for_path(dpath).get_uri()
            p = os.path.join(d, "badges.json")
            # 先写旧版 v2 纯列表格式
            st = os.stat(dpath)
            key = f"{st.st_dev}:{st.st_ino}"
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"version": 2, "entries": {key: ["ne-star"]}}, f)
            store = BadgeStore(p)
            self.assertEqual(store.get(uri), ["ne-star"])
            mgr = BadgeManager(store)
            mgr.toggle([uri], "favorite")
            with open(p, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["version"], 3)
            self.assertEqual(saved["entries"][key]["path"], dpath)
            self.assertEqual(saved["entries"][key]["emblems"], ["ne-star", "favorite"])
            mgr.clear_manual([uri])
            self.assertEqual(json.load(open(p))["entries"], {})

# nautilus-emblem

Nautilus（GNOME 文件管理器）角标扩展：支持右键图标化角标菜单、18 个系统原生角标、自动规则，以及按 Git 推送状态给仓库目录加「绿勾 / 红叉」。

基于 Nautilus 4.1 扩展 API（`nautilus-python`）。

## 功能

### 1. 图标化右键子菜单

- **只在选中文件/文件夹时**，右键才出现 **🏷️ 角标** 菜单；目录空白处右键**不显示**角标菜单（不给当前/上层目录本身打标，避免不直观）。
- 想给某个目录本身打角标：回到它的上一级目录，选中这个目录图标再右键。
- 子菜单每项都以对应图形 Emoji 开头，末尾 `✓` 表示该角标已在选中项上生效。
- 为什么不用 GTK 菜单原生图标列：Nautilus 4.1 的 `Nautilus.MenuItem` 的 **`icon` 属性已废弃且完全无效**（源码注释：`This property has no effect`），所以这里用图形 Emoji 作为菜单图标，保证实际可见。

### 2. 4 个扩展角标 + 18 个系统角标

- **扩展自带角标**：⭐ 收藏星（`ne-star`）、❗ 重要（`ne-important`）、🕒 进行中（`ne-progress`）、✅ 已完成（`ne-done`）。
- **「📚 系统角标（18 个）」子菜单**：直接调用 F45 图标主题里已有的 `emblem-*` 图标（显示在 `emblems_box` 中的像素效果取决于各图标原尺寸）：

| 关键字 | 外观 | 菜单图形 | 关键字 | 外观 | 菜单图形 |
| --- | --- | --- | --- | --- | --- |
| `default` | 绿色圆勾 | ✅ | `package` | 包裹箱 | 📦 |
| `favorite` | 红心 | ❤️ | `photos` | 照片叠片 | 🖼️ |
| `important` | 红色感叹号 | ❗ | `system` | 蓝色齿轮块 | ⚙️ |
| `urgent` | 红色时钟 | ⏰ | `web` | 地球 | 🌐 |
| `new` | 蓝色圆点 | 🔵 | `shared` | 灰色分享节点 | 🔀 |
| `generic` | 绿色加号 | ➕ | `readonly` | 灰色锁（只读） | 🔒 |
| `documents` | 文档叠页 | 📄 | `symbolic-link` | 灰色右上箭头 | ↗️ |
| `downloads` | 下载箭头 | ⬇️ | `synchronizing` | 灰色循环箭头 | 🔄 |
| `mail` | 信封 | ✉️ | `unreadable` | 灰底白叉（不可读） | 🚫 |

> 背景记录：在主对话 2026-12-29 的「GNOME Files 51.2 角标机制」问答里，实测通过 `metadata::emblems` 能显示的就是上面 **18 个关键字**（另有 `emblem-desktop` 48px 旧图标，以及 `emblem-important-symbolic`、`emblem-system-symbolic` 两个单色变体）。当时只拿 7–8 个举例，并不是系统只有 7–8 个。

### 3. Git 仓库推送状态角标（绿勾 / 红叉，全自动无菜单项）

- **右键菜单中没有 Git 项**：后台自动扫描 `~`（家目录）向下 **2 层**的非隐藏普通目录（跳过隐藏目录与软链接），查找 `.git` 仓库根目录并自动打角标；你机器上 `~/bin`、`~/项目/gs-open` 等 9 个仓库均在范围内。
- 仓库根目录显示：
  - ✅ **绿勾**（`ne-push-ok`）：有上游分支，且本地领先上游（`@{u}`）的提交数为 0（仅落后远端仍算绿勾）。
  - ❌ **红叉**（`ne-push-no`）：有未推送提交，或未配置上游分支、尚无提交等无法确认已推送的情况。
- 刷新机制：Nautilus 启动约 1.5 秒后进行首轮扫描，之后默认每 **60 秒**自动重扫一轮。在终端里执行 `git commit` 或 `git push` 后，无需手动操作，下一轮扫描会自动把角标切换成红叉或绿勾。
- 性能与不打扰桌面：发现仓库仅做本地 `os.scandir`（实测扫描整个 `~` 两层不到 1ms）；每个仓库只执行一条只读的 `git --no-optional-locks status --porcelain=v2 --branch --untracked-files=no`（最多 4 个并发、单进程 5 秒超时强杀），全部通过 `Gio.Subprocess` 在 **GLib 主循环异步运行**，不开 Python 子线程、不阻塞 Nautilus 界面，也不执行 `git fetch` 网络操作或改写 `.git/index`。

### 4. 存储与即时刷新机制

- 所有手动与 Git 角标统一存放在 JSON：`~/.local/share/nautilus-emblem/badges.json`，内部以 `(st_dev, st_ino)` 作键（同盘重命名/移动不丢），每个条目同时记录可读 `"path"` 与 `"emblems"` 列表，例如 `"59:3045": {"path": "/home/eexpss/项目", "emblems": ["ne-star"]}`，全部由 `InfoProvider` 的 `file.add_emblem(keyword)` 渲染。
- 刷新时同时作用于 **Nautilus 应用缓存查找句柄（`FileInfo.lookup_for_uri`）、已缓存句柄、以及菜单打开时传入的 `file_infos`**，保证选中项上的角标操作立即重建图标。
- **为什么旧版「去掉又增加 / 不能清除」**：写原生 `metadata::emblems` 时 Nautilus 内存 metadata 缓存不随外部写入刷新；而只调 `invalidate_extension_info()` 时 Nautilus 异步队列也不会保证立刻重新调用 provider。现在改为 JSON 单一数据源，变更后直接在已加载的 `FileInfo` 强引用句柄上 `invalidate_extension_info()` 清空再逐个 `add_emblem(kw)`，`add_emblem` 内部触发 `nautilus_file_changed` 立即通知控件重绘。
- 「🧹 清除全部手动角标」只清除手动角标，保留自动维护的 Git 绿勾/红叉。
- **为什么之前 4 个角标会被挤掉一个**：
  1. 旧版默认配置 `max_emblems: 3` 把第 4 个截掉了；现在默认 `0`（不限制），旧默认配置自动迁移。
  2. Nautilus 51 把角标渲染在 **18px 宽竖向 `emblems_box`**（间距 6px），并合并星标/只读/软链接等系统图标按字母排序显示；挂太多图标超高时仍可能拥挤，这是 Nautilus 自身布局上限。

## 依赖与安装（Fedora 45）

需要 `nautilus-python`（提供 `libnautilus-python.so`）：

```bash
sudo dnf install nautilus-python   # 已装过可跳过
./install.sh                       # 复制到用户目录、刷新图标缓存，并自动重启 Nautilus
```

默认无需任何参数即自动执行 `nautilus -q` 并重新启动 Nautilus；如临时不想重启可加 `--no-restart`。

安装位置：

- 扩展脚本 → `~/.local/share/nautilus-python/extensions/nautilus_emblem.py`
- 6 枚自带 SVG 图标 → `~/.local/share/icons/hicolor/scalable/emblems/`（含 4 枚手动标记 + 绿勾/红叉推送角标）

## 自动角标规则（可选）

配置文件：`~/.config/nautilus-emblem/config.json`（参考 `config.example.json`）：

```json
{
  "max_emblems": 0,
  "rules": [
    { "names": [".git", "TODO.md"], "emblem": "important" },
    { "extensions": [".vala", ".py"], "emblem": "ne-progress" }
  ]
}
```

- `emblem` 可写关键字（`favorite`、`ne-star`）或完整图标名（`emblem-favorite`），内部统一转成关键字。
- 匹配条件：`names`（精确名）、`extensions`（后缀，支持 `.tar.gz`）、`pattern`（glob）、`is_dir`（布尔），多条条件为 AND，同一文件多个命中规则会叠加；每条规则至少要有一个匹配条件。
- `max_emblems`：`0` 表示不限制扩展 `add_emblem` 提供的角标数量。
- Git 自动扫描相关配置（可选）：

```json
{
  "git_auto": true,
  "git_scan_root": "~",
  "git_scan_depth": 2,
  "git_scan_interval": 60
}
```

`git_auto` 为 `false` 可关闭自动扫描；`git_scan_interval` 单位为秒（`0` 表示只在启动后扫一次）。

## 卸载

```bash
./uninstall.sh                     # 删除扩展和图标并自动重启 Nautilus（保留角标数据）
./uninstall.sh --purge             # 连同角标数据、配置一起删除并自动重启 Nautilus
```

## 测试与调试

```bash
/usr/bin/python3 -B -m unittest discover -s tests -v
nautilus -q
NAUTILUS_PYTHON_DEBUG=misc nautilus   # 终端输出里看 nautilus-emblem 与 Traceback
```

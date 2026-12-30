# nautilus-emblem

Nautilus（GNOME 文件）角标扩展：右键给文件/文件夹加角标，并自动为 Git 仓库标注推送状态。基于 `nautilus-python`（Nautilus 4.1 API）。

![效果截图 1](screenshot.png)
![效果截图 2](screenshot2.png)

## 功能

- **图标面板点选角标**：选中文件或文件夹后右键 → **🏷️ 角标**，直接弹出图标选择窗口（空白处右键不显示，不再有子菜单）。
  - 窗口展示 4 个内置角标 + 18 个系统角标的**真实图标网格**，当前已添加的角标高亮并带 `✓`。
  - 点图标立即添加或移除（多选时统一添加/移除）；标题栏左侧提供“清除手动角标”按钮（不影响 Git 角标）；窗口依附 Nautilus 模态显示、宽高固定（520×500），不显示滚动条。
- **Git 推送状态自动角标**（无需菜单操作）：
  - 自动扫描 `~` 下 2 层目录中的 Git 仓库；在 Nautilus 中切换目录后会立即复查一次（0.8 秒防抖），默认每 30 秒后台兜底复查一次。
  - 工作区干净（无未提交修改、无未跟踪文件）且本地提交全部推送到上游分支 → 绿勾 `✓`。
  - 有未提交修改、未跟踪文件、未推送提交或无上游分支 → 红叉 `✕`。

## 安装与卸载

需要已安装 `nautilus-python`（Fedora：`sudo dnf install nautilus-python`）。

```bash
./install.sh               # 安装到用户目录并自动重启 Nautilus
./uninstall.sh             # 卸载扩展并自动重启 Nautilus（保留角标数据）
./uninstall.sh --purge     # 卸载并连同角标数据、配置一起删除
```

两个脚本默认都会自动重启 Nautilus，可选加 `--no-restart` 跳过重启。

## 配置与数据

- 配置：`~/.config/nautilus-emblem/config.json`（纯 JSON、不支持注释；完整示例见 [config.example.json](config.example.json)，可直接 `cp` 复制使用）：

  | 参数 | 默认值 | 说明 |
  | --- | --- | --- |
  | `max_emblems` | `0` | 单个文件最多显示的角标数量，`0` 表示不限制 |
  | `git_auto` | `true` | 是否启用 Git 状态自动扫描 |
  | `git_scan_root` | `"~"` | Git 仓库扫描根目录（支持 `~` 家目录） |
  | `git_scan_depth` | `2` | 仓库搜索层数（1–5），默认 2 层可找到 `~/bin`、`~/项目/xxx` |
  | `git_scan_interval` | `30` | 自动复查间隔秒数，`0` 表示只在启动时扫描一次 |
- 角标数据：`~/.local/share/nautilus-emblem/badges.json`，每条记录带可读 `path` 和 `emblems` 列表。

## 测试

```bash
/usr/bin/python3 -B -m unittest discover -s tests -v
```

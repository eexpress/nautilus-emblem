# nautilus-emblem

Nautilus（GNOME 文件）角标扩展：右键给文件/文件夹加角标，并自动为 Git 仓库标注推送状态。基于 `nautilus-python`（Nautilus 4.1 API）。

![效果截图](screenshot.png)

## 功能

- **右键手动角标**：选中文件或文件夹后右键 → **🏷️ 角标**（空白处右键不显示）。
  - 4 个自带角标（⭐ 收藏星、❗ 重要、🕒 进行中、✅ 已完成）+ **📚 系统角标（18 个）**子菜单。
  - 菜单项前的 Emoji 表示角标外观，末尾 `✓` 表示已添加；再次点击取消勾选，底部可一键清除手动角标（不影响 Git 角标）。
- **Git 推送状态自动角标**（无需菜单操作）：
  - 自动扫描 `~` 下 2 层目录中的 Git 仓库，默认每 60 秒复查一次。
  - 本地提交全部推送到上游分支 → 绿勾 `✓`；有未推送提交或无上游 → 红叉 `✕`。

## 安装与卸载

需要已安装 `nautilus-python`（Fedora：`sudo dnf install nautilus-python`）。

```bash
./install.sh               # 安装到用户目录并自动重启 Nautilus
./uninstall.sh             # 卸载扩展并自动重启 Nautilus（保留角标数据）
./uninstall.sh --purge     # 卸载并连同角标数据、配置一起删除
```

两个脚本默认都会自动重启 Nautilus，可选加 `--no-restart` 跳过重启。

## 配置与数据

- 配置：`~/.config/nautilus-emblem/config.json`（完整示例见 [config.example.json](config.example.json)）：
  - `max_emblems`：角标数量上限，`0` 为不限（默认）。
  - `rules`：按文件名、扩展名等自动加角标规则。
  - `git_auto` / `git_scan_root` / `git_scan_depth` / `git_scan_interval`：Git 自动扫描开关、根目录、层数与间隔秒数（`0` 表示只启动时扫一次）。
- 角标数据：`~/.local/share/nautilus-emblem/badges.json`，每条记录带可读 `path` 和 `emblems` 列表。

## 测试

```bash
/usr/bin/python3 -B -m unittest discover -s tests -v
```

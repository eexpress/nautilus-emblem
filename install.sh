#!/usr/bin/env bash
# 安装到当前用户目录（无需 root），完成后自动重启一次 Nautilus。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
EXT_DIR="$DATA_HOME/nautilus-python/extensions"
ICON_DIR="$DATA_HOME/icons/hicolor"
RESTART=1

for arg in "$@"; do
    case "$arg" in
        --no-restart) RESTART=0 ;;
        -h|--help) echo "用法: $0（默认自动重启 Nautilus；可选 --no-restart 不重启）"; exit 0 ;;
        *) echo "未知参数: $arg" >&2; exit 2 ;;
    esac
done

HAS_LOADER=0
for lib in /usr/lib64/nautilus/extensions-4/libnautilus-python.so \
           /usr/lib/nautilus/extensions-4/libnautilus-python.so; do
    [[ -f "$lib" ]] && HAS_LOADER=1
done
if [[ "$HAS_LOADER" -eq 0 ]]; then
    echo "未检测到 nautilus-python 加载器（libnautilus-python.so）。" >&2
    if command -v dnf >/dev/null 2>&1; then
        echo "请先执行: sudo dnf install nautilus-python" >&2
    else
        echo "请先用系统包管理器安装 nautilus-python 软件包。" >&2
    fi
    exit 1
fi

install -Dm644 "$ROOT/nautilus_emblem.py" "$EXT_DIR/nautilus_emblem.py"
install -d "$ICON_DIR/scalable/emblems"
install -m644 "$ROOT"/icons/*.svg "$ICON_DIR/scalable/emblems/"

# 清理旧字节码缓存，避免残留
rm -f "$EXT_DIR/__pycache__/"nautilus_emblem.*.pyc

# gtk-update-icon-cache 需要目标目录存在 index.theme
if [[ ! -f "$ICON_DIR/index.theme" && -f /usr/share/icons/hicolor/index.theme ]]; then
    cp /usr/share/icons/hicolor/index.theme "$ICON_DIR/index.theme"
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$ICON_DIR" >/dev/null || true
fi

echo "已安装扩展: $EXT_DIR/nautilus_emblem.py"
echo "已安装图标: $ICON_DIR/scalable/emblems/"
if [[ "$RESTART" -eq 1 ]]; then
    nautilus -q >/dev/null 2>&1 || true
    sleep 0.5
    gio launch /usr/share/applications/org.gnome.Nautilus.desktop >/dev/null 2>&1 || (nohup nautilus >/dev/null 2>&1 </dev/null &)
    echo "已自动重启 Nautilus，扩展即时生效。"
fi

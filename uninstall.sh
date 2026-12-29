#!/usr/bin/env bash
# 卸载用户目录下的扩展与自带图标，完成后自动重启一次 Nautilus；--purge 额外删除角标数据和配置文件。
set -euo pipefail

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
ICON_DIR="$DATA_HOME/icons/hicolor"
EXT_DIR="$DATA_HOME/nautilus-python/extensions"
RESTART=1
PURGE=0

for arg in "$@"; do
    case "$arg" in
        --no-restart) RESTART=0 ;;
        --purge) PURGE=1 ;;
        -h|--help) echo "用法: $0 [--purge]（默认自动重启 Nautilus；可选 --no-restart 不重启）"; exit 0 ;;
        *) echo "未知参数: $arg" >&2; exit 2 ;;
    esac
done

rm -f "$EXT_DIR/nautilus_emblem.py"
rm -f "$EXT_DIR/__pycache__/"nautilus_emblem.*.pyc
rm -f "$ICON_DIR/scalable/emblems/"emblem-ne-star.svg \
      "$ICON_DIR/scalable/emblems/"emblem-ne-important.svg \
      "$ICON_DIR/scalable/emblems/"emblem-ne-progress.svg \
      "$ICON_DIR/scalable/emblems/"emblem-ne-done.svg \
      "$ICON_DIR/scalable/emblems/"emblem-ne-push-ok.svg \
      "$ICON_DIR/scalable/emblems/"emblem-ne-push-no.svg

if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$ICON_DIR" >/dev/null 2>&1 || true
fi

if [[ "$PURGE" -eq 1 ]]; then
    rm -rf "$DATA_HOME/nautilus-emblem" "$CONFIG_HOME/nautilus-emblem"
    echo "已同时删除角标数据与配置。"
fi
echo "卸载完成。"
if [[ "$RESTART" -eq 1 ]]; then
    nautilus -q >/dev/null 2>&1 || true
    sleep 0.5
    gio launch /usr/share/applications/org.gnome.Nautilus.desktop >/dev/null 2>&1 || (nohup nautilus >/dev/null 2>&1 </dev/null &)
    echo "已自动重启 Nautilus。"
fi

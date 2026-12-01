#!/usr/bin/env bash
# loadsim 卸载脚本：停止服务、移除程序与 systemd 单元。
# 默认保留数据与日志目录，使用 --purge 一并删除（不可恢复，请谨慎）。
set -euo pipefail

PREFIX="/usr/lib/loadsim"
CONF_DIR="/etc/loadsim"
DATA_DIR="/var/lib/loadsim"
LOG_DIR="/var/log/loadsim"
PURGE="no"

while [ $# -gt 0 ]; do
  case "$1" in
    --purge) PURGE="yes"; shift ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,3p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "请使用 root 权限执行" >&2; exit 1; }

if [ -d /run/systemd/system ]; then
  systemctl stop loadsimd 2>/dev/null || true
  systemctl disable loadsimd 2>/dev/null || true
  rm -f /etc/systemd/system/loadsimd.service
  systemctl daemon-reload || true
fi

rm -f /usr/bin/loadsim /usr/bin/loadsimd
rm -rf "$PREFIX" /usr/share/doc/loadsim
rm -f "$CONF_DIR/loadsim.yaml" "$CONF_DIR/admin-password"
rm -f "$CONF_DIR"/loadsim.yaml.bak.* 2>/dev/null || true
rmdir "$CONF_DIR" 2>/dev/null || true

if [ "$PURGE" = "yes" ]; then
  echo "删除数据目录 $DATA_DIR 与日志目录 $LOG_DIR"
  rm -rf "$DATA_DIR" "$LOG_DIR"
else
  echo "已保留数据目录 $DATA_DIR 与日志目录 $LOG_DIR（如需删除请加 --purge）"
fi

echo "loadsim 卸载完成"

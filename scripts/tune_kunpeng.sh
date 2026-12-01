#!/usr/bin/env bash
# 华为鲲鹏 920（aarch64）平台调优脚本
#
# 默认只打印将要执行的命令，不修改系统；确认后加 --apply 实际生效。
#   sudo ./tune_kunpeng.sh              # 查看现状与建议
#   sudo ./tune_kunpeng.sh --apply      # 应用调优
#   sudo ./tune_kunpeng.sh --revert     # 回退本脚本写入的配置
#
# 调优目标：降低频率漂移、跨 NUMA 访存与内存回收带来的测量噪声，
# 使负载模拟与性能数据在多轮测试之间可重复。
set -uo pipefail

MODE="dry-run"
for arg in "$@"; do
  case "$arg" in
    --apply) MODE="apply" ;;
    --revert) MODE="revert" ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数：$arg" >&2; exit 2 ;;
  esac
done

SYSCTL_FILE="/etc/sysctl.d/99-loadsim.conf"

log()  { printf '\033[1;34m[loadsim]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[loadsim]\033[0m %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "请使用 root 权限执行（sudo $0）" >&2; exit 1; }

show() {
  echo "---------------- 当前状态 ----------------"
  echo "架构          : $(uname -m)"
  echo "核数          : $(nproc)"
  echo "NUMA 节点     : $(ls -d /sys/devices/system/node/node* 2>/dev/null | wc -l)"
  echo "调频策略      : $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo '未暴露')"
  echo "透明大页      : $(cat /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null || echo '不可用')"
  echo "numa_balancing: $(cat /proc/sys/kernel/numa_balancing 2>/dev/null || echo '不可用')"
  echo "swappiness    : $(cat /proc/sys/vm/swappiness 2>/dev/null || echo '不可用')"
  echo "irqbalance    : $(systemctl is-active irqbalance 2>/dev/null || echo '未安装')"
  echo "内存总量      : $(awk '/MemTotal/{printf "%.0f MiB", $2/1024}' /proc/meminfo)"
  echo "------------------------------------------"
}

act() {
  desc="$1"; shift
  if [ "$MODE" = "apply" ]; then
    if "$@" >/dev/null 2>&1; then
      log "已执行：$desc"
    else
      warn "未生效（可能不支持）：$desc"
    fi
  else
    echo "[dry-run] $*    # $desc"
  fi
}

apply_tuning() {
  show
  log "开始应用鲲鹏 920 调优（$MODE）"

  # 1. CPU 调频固定为 performance，避免频率随负载变化影响 CPU% 与单元耗时
  if command -v cpupower >/dev/null 2>&1; then
    act "CPU 调频设为 performance（cpupower）" cpupower frequency-set -g performance
  else
    for gov in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
      [ -w "$gov" ] || continue
      act "写入 $gov=performance" sh -c "echo performance > '$gov'"
    done
  fi

  # 2. 透明大页：内存型负载使用 2 MiB 页可显著降低 TLB 缺失
  act "透明大页设为 always" sh -c "echo always > /sys/kernel/mm/transparent_hugepage/enabled"

  # 3. 关闭自动 NUMA 迁移，避免进程在节点间漂移造成带宽抖动
  act "关闭内核自动 NUMA 均衡" sysctl -w kernel.numa_balancing=0
  # 4. 降低内存回收与交换倾向，保证目标内存稳定驻留
  act "设置 vm.swappiness=10" sysctl -w vm.swappiness=10
  act "设置 vm.zone_reclaim_mode=0" sysctl -w vm.zone_reclaim_mode=0
  # 5. 网络型负载需要更大的套接字缓冲区
  act "设置 net.core.rmem_max=16777216" sysctl -w net.core.rmem_max=16777216
  act "设置 net.core.wmem_max=16777216" sysctl -w net.core.wmem_max=16777216

  if [ "$MODE" = "apply" ]; then
    cat > "$SYSCTL_FILE" <<'EOF'
# 由 loadsim tune_kunpeng.sh 生成，用于性能测试期间保持测量稳定
kernel.numa_balancing = 0
vm.swappiness = 10
vm.zone_reclaim_mode = 0
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
EOF
    log "已写入持久化配置 $SYSCTL_FILE"
    sysctl -p "$SYSCTL_FILE" >/dev/null 2>&1 || true
  else
    echo "[dry-run] 将写入 $SYSCTL_FILE 并执行 sysctl -p"
  fi

  [ -x /usr/sbin/irqbalance ] && warn "如启用了 irqbalance，建议绑定到管理核，避免中断在计算核间漂移"
  log "完成。建议接着执行： loadsim doctor"
}

revert_tuning() {
  log "回退 loadsim 调优"
  if [ -f "$SYSCTL_FILE" ]; then
    rm -f "$SYSCTL_FILE" && log "已删除 $SYSCTL_FILE"
  else
    warn "未找到 $SYSCTL_FILE，跳过"
  fi
  sysctl -w kernel.numa_balancing=1 >/dev/null 2>&1 || true
  sh -c "echo madvise > /sys/kernel/mm/transparent_hugepage/enabled" 2>/dev/null || true
  if command -v cpupower >/dev/null 2>&1; then
    cpupower frequency-set -g ondemand >/dev/null 2>&1 || true
  fi
  log "已恢复 numa_balancing=1、THP=madvise、调频 ondemand（如支持）"
}

case "$MODE" in
  revert) revert_tuning ;;
  *) apply_tuning ;;
esac

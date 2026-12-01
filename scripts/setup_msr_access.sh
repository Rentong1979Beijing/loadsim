#!/usr/bin/env bash
# 配置 loadsim 读取 /dev/cpu/*/msr 的权限（1.9.16 起随安装包提供）
#
# 用途：CPU 运行主频只有从 IA32_APERF/IA32_MPERF 实测才是真实频率。
#       服务以普通账号（默认 loadsim）运行时，读 MSR 设备需要两项权限：
#         1) 设备节点 /dev/cpu/N/msr 可读（udev 规则把它归到 msr 组、组可读）
#         2) 进程具备 CAP_SYS_RAWIO（systemd 服务的 AmbientCapabilities）
#       缺任一项时，服务会自动降级为"调频驱动上报值"，页面会如实标注来源，
#       但曲线在 performance 策略下会长期是一条直线。
#
# 幂等：可重复执行。只影响 msr 设备与服务单元，不改负载相关配置。
# 用法：sudo bash setup_msr_access.sh

set -u
SVC_USER="${LOADSIM_USER:-loadsim}"
SVC_UNIT="${LOADSIM_UNIT:-loadsimd}"
RULES=/etc/udev/rules.d/90-loadsim-msr.rules
MODLOAD=/etc/modules-load.d/loadsim-msr.conf
DROPIN_DIR="/etc/systemd/system/${SVC_UNIT}.service.d"
DROPIN="$DROPIN_DIR/10-msr.conf"

if [ "$(id -u)" != "0" ]; then
  echo "需要 root 权限：sudo bash $0" >&2
  exit 1
fi

echo "[1/6] 加载 msr 内核模块"
if ! lsmod 2>/dev/null | grep -qw msr; then
  modprobe msr 2>/dev/null || true
fi
if [ -d /sys/module/msr ]; then
  mkdir -p "$(dirname "$MODLOAD")" 2>/dev/null || true
  echo msr > "$MODLOAD" 2>/dev/null || true
  echo "      已加载，并写入 $MODLOAD（开机自动加载）"
else
  echo "      !! 内核没有 msr 模块：本机无法实测主频，主频曲线将使用调频驱动上报值"
fi

echo "[2/6] 建立 msr 组并把服务账号加进去"
if ! getent group msr >/dev/null 2>&1; then
  groupadd -r msr 2>/dev/null || true
fi
if id "$SVC_USER" >/dev/null 2>&1; then
  usermod -aG msr "$SVC_USER" 2>/dev/null || true
  echo "      $SVC_USER 所属组：$(id -nG "$SVC_USER" 2>/dev/null)"
else
  echo "      !! 账号 $SVC_USER 不存在（loadsim 是否已安装？），跳过"
fi

echo "[3/6] 写 udev 规则（设备归 msr 组、组可读）"
cat > "$RULES" <<'RULE'
# loadsim：允许服务账号读取 IA32_APERF/IA32_MPERF 实测 CPU 主频
SUBSYSTEM=="msr", KERNEL=="*", ACTION=="add", GROUP="msr", MODE="0640"
RULE
if command -v udevadm >/dev/null 2>&1; then
  udevadm control --reload-rules 2>/dev/null || true
  udevadm trigger --subsystem-match=msr --action=add 2>/dev/null || true
  sleep 1
fi
ls -l /dev/cpu/0/msr 2>/dev/null || echo "      /dev/cpu/0/msr 不存在（msr 模块未加载）"

echo "[4/6] 给服务加 CAP_SYS_RAWIO（读 MSR 需要）"
mkdir -p "$DROPIN_DIR"
cat > "$DROPIN" <<CONF
# 读 /dev/cpu/*/msr 需要 CAP_SYS_RAWIO；设备可读由 90-loadsim-msr.rules 保证
[Service]
SupplementaryGroups=msr
AmbientCapabilities=CAP_SYS_RAWIO
CONF
systemctl daemon-reload 2>/dev/null || true

echo "[5/6] 检查 systemd 是否支持 AmbientCapabilities"
SD_VER=$(systemctl show -p Version --value 2>/dev/null | awk -F. '{print $1}')
case "$SD_VER" in
  ''|*[!0-9]*) echo "      版本未知，跳过检查" ;;
  *)
    if [ "$SD_VER" -lt 229 ]; then
      echo "      !! systemd $SD_VER 不支持 AmbientCapabilities，服务仍会降级为驱动上报值；"
      echo "         该机如需实测主频，请把 $SVC_UNIT.service 改为 User=root（安全性自评后决定）"
    else
      echo "      systemd $SD_VER 支持"
    fi
    ;;
esac

echo "[6/6] 重启服务并自检"
if systemctl is-active --quiet "$SVC_UNIT" 2>/dev/null; then
  systemctl restart "$SVC_UNIT"
  sleep 3
  echo -n "      服务状态："; systemctl is-active "$SVC_UNIT"
  if [ -d /usr/lib/loadsim ]; then
    ( cd /usr/lib/loadsim && python3 -m loadsim freq --count 1 2>/dev/null | head -2 )
  fi
else
  echo "      服务未在运行，配置已就绪，启动后自动生效"
fi

echo
echo "完成。页面「系统信息 → 主频采集方式」应显示 MSR 实测（APERF/MPERF）；"
echo "若仍显示调频驱动上报，请执行：cd /usr/lib/loadsim && python3 -m loadsim doctor"

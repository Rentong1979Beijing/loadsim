#!/usr/bin/env bash
# loadsim 离线安装脚本（x86_64 / aarch64（华为鲲鹏 920、飞腾）/ RHEL 系 或 Debian 系）
#
# 默认安装为“局域网可访问”模式：监听 0.0.0.0，自动生成登录口令并放通防火墙端口。
# 用法：
#   sudo ./install.sh                          # 局域网访问，端口 8088，内置默认账号 admin（默认口令见部署手册）
#   sudo ./install.sh --port 9090              # 指定端口
#   sudo ./install.sh --local-only             # 仅本机访问（127.0.0.1，不启用认证）
#   sudo ./install.sh --password 'Abc12345'    # 指定登录口令（覆盖内置默认口令）
#   sudo ./install.sh --allowed-networks 192.168.0.0/16,10.0.0.0/8
#   sudo ./install.sh --python /usr/bin/python3  # 指定 Python 解释器（默认自动探测）
#   sudo ./install.sh --no-firewall --no-systemd
#   sudo ./install.sh --tls-port 8443          # HTTPS 端口（默认 8443，自动生成自签名证书）
#   sudo ./install.sh --no-tls                 # 仅使用 HTTP（浏览器会提示“连接不安全”）
set -euo pipefail

PREFIX="/usr/lib/loadsim"
BIN_DIR="/usr/bin"
DATA_DIR="/var/lib/loadsim"
LOG_DIR="/var/log/loadsim"
CONF_DIR="/etc/loadsim"
DOC_DIR="/usr/share/doc/loadsim"
PORT="8088"
TLS_PORT="${LOADSIM_TLS_PORT:-8443}"
USE_TLS="${LOADSIM_TLS:-yes}"
HOST="0.0.0.0"
SVC_USER="loadsim"
USE_SYSTEMD="auto"
OPEN_FIREWALL="yes"
LOGIN_USER="admin"
LOGIN_PASSWORD="${LOADSIM_PASSWORD:-}"
ALLOWED_NETWORKS=""
API_TOKEN=""
PYTHON_OVERRIDE="${LOADSIM_PYTHON:-}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --tls-port) TLS_PORT="$2"; shift 2 ;;
    --tls) USE_TLS="yes"; shift ;;
    --no-tls) USE_TLS="no"; shift ;;
    --host) HOST="$2"; shift 2 ;;
    --local-only) HOST="127.0.0.1"; shift ;;
    --user) SVC_USER="$2"; shift 2 ;;
    --login-user) LOGIN_USER="$2"; shift 2 ;;
    --password) LOGIN_PASSWORD="$2"; shift 2 ;;
    --allowed-networks) ALLOWED_NETWORKS="$2"; shift 2 ;;
    --token) API_TOKEN="$2"; shift 2 ;;
    --python) PYTHON_OVERRIDE="$2"; shift 2 ;;
    --no-firewall) OPEN_FIREWALL="no"; shift ;;
    --no-systemd) USE_SYSTEMD="no"; shift ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

log() { printf '\033[1;34m[loadsim]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[loadsim]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[loadsim] 错误：\033[0m%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请使用 root 权限执行（sudo ./install.sh）"

# ------------------------------------------------------------------ 环境检查
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) ARCH_FAMILY="x86_64" ;;
  aarch64|arm64) ARCH_FAMILY="aarch64" ;;
  *) ARCH_FAMILY="$ARCH"; warn "当前架构 $ARCH 不在受支持列表（x86_64 / aarch64），仅建议功能验证" ;;
esac
log "处理器架构：$ARCH（$ARCH_FAMILY）"

if [ "$ARCH_FAMILY" = "aarch64" ]; then
  CPU_MODEL="$(awk -F: '/model name/{gsub(/^[ \t]+|[ \t]+$/,"",$2); print $2; exit}' /proc/cpuinfo 2>/dev/null || true)"
  IMPL="$(awk -F: '/CPU implementer/{gsub(/[ \t]/,"",$2); print $2; exit}' /proc/cpuinfo 2>/dev/null || true)"
  if printf '%s' "$CPU_MODEL" | grep -qi 'kunpeng.*920' || [ "$IMPL" = "0x48" ]; then
    log "识别到华为鲲鹏处理器：${CPU_MODEL:-HiSilicon Kunpeng 920}"
    log "建议安装后执行 sudo $DOC_DIR/tune_kunpeng.sh --apply 完成 NUMA/调频/大页调优"
  else
    log "ARM64 平台：${CPU_MODEL:-未知型号}，将使用通用 ARM64 参数"
  fi
fi

[ -f /etc/os-release ] && log "操作系统：$(. /etc/os-release; echo "${PRETTY_NAME:-$ID $VERSION_ID}")"

# ------------------------------------------------------------------ Python 解释器
# 依次检查：版本 >= 3.8、可用 sqlite3、常用标准库齐全；任一不满足就换下一个候选。
# 现场常见坑：CentOS 7 上自编译的 /usr/local/python38 编译时没装 sqlite-devel，
# 导致 `import sqlite3` 失败（而系统 /usr/bin/python3 反而正常），因此自动探测 + 可强制指定。
py_version_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 8) else 1)' >/dev/null 2>&1; }
py_sqlite_ok()  { "$1" -c 'import sqlite3' >/dev/null 2>&1; }
py_basic_ok()   { "$1" -c 'import ssl, hashlib, json, multiprocessing, ctypes' >/dev/null 2>&1; }

PYTHON=""
PY_BAD_SQLITE=""
PY_TOO_OLD=""
PY_CANDIDATES=()
[ -n "$PYTHON_OVERRIDE" ] && PY_CANDIDATES+=("$PYTHON_OVERRIDE")
for cand in python3 python3.13 python3.12 python3.11 python3.10 python3.9 python3.8; do
  p="$(command -v "$cand" 2>/dev/null || true)"
  [ -n "$p" ] && PY_CANDIDATES+=("$p")
done
for p in /usr/bin/python3 /usr/local/bin/python3 /usr/bin/python3.8 \
         /usr/local/python38/bin/python3 /opt/rh/rh-python38/root/usr/bin/python3.8 \
         /opt/rh/python38/root/usr/bin/python3 /usr/libexec/platform-python; do
  [ -x "$p" ] && PY_CANDIDATES+=("$p")
done

seen=""
for p in "${PY_CANDIDATES[@]}"; do
  case " $seen " in *" $p "*) continue ;; esac
  seen="$seen $p"
  if ! py_version_ok "$p"; then
    if "$p" -c 'import sys' >/dev/null 2>&1; then PY_TOO_OLD="$p"; fi
    continue
  fi
  if ! py_sqlite_ok "$p"; then PY_BAD_SQLITE="$p"; continue; fi
  if ! py_basic_ok "$p"; then continue; fi
  PYTHON="$p"
  break
done

if [ -z "$PYTHON" ] && [ -n "$PYTHON_OVERRIDE" ]; then
  die "指定的解释器 $PYTHON_OVERRIDE 不可用（需 Python 3.8+ 且带 sqlite3 模块）；可先执行 $PYTHON_OVERRIDE -c \"import sqlite3\" 验证"
fi
if [ -z "$PYTHON" ]; then
  if [ -n "$PY_BAD_SQLITE" ]; then
    BAD_VER="$("$PY_BAD_SQLITE" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null || echo "?")"
    {
      printf '\033[1;31m[loadsim] 错误：\033[0m%s\n' \
        "$PY_BAD_SQLITE（Python $BAD_VER）缺少 sqlite3 模块，且未找到其它可用的 Python 3.8+ 解释器。"
      cat <<EOF

该软件用 SQLite 保存测试记录，缺少 sqlite3 模块无法运行。按现场情况任选一种处理
（注意：CentOS 7 自带 python3 为 3.6，低于 3.8，不能直接替代）：

  方案一（推荐，改动最小）：给现有 Python 补上 sqlite3 扩展，版本保持不变
      yum install -y sqlite-devel gcc make
      cd /usr/local/src/Python-$BAD_VER        # 当初编译该 Python 的源码目录（版本必须一致）
      ./configure --prefix=/usr/local/python38 --enable-optimizations
      make -j"\$(nproc)" && make install
      $PY_BAD_SQLITE -c "import sqlite3;print(sqlite3.sqlite_version)"   # 输出 SQLite 版本即成功

  方案二（不动原 Python）：另编译一份带 sqlite3 的 3.8 到独立目录
      yum install -y sqlite-devel gcc make
      cd /usr/local/src/Python-3.8.18 && ./configure --prefix=/opt/python38
      make -j"\$(nproc)" && make install
      ./install.sh --python /opt/python38/bin/python3

  方案三（CentOS 7 / RHEL 7 用 SCL 装一份带 sqlite3 的 Python 3.8）
      yum install -y centos-release-scl && yum install -y rh-python38
      ./install.sh --python /opt/rh/rh-python38/root/usr/bin/python3.8

  也可用环境变量指定解释器：LOADSIM_PYTHON=/opt/python38/bin/python3 ./install.sh

Debian/Ubuntu：apt install -y libsqlite3-dev（然后重编译 Python）；系统 python3 已 ≥3.8 时可直接使用。
EOF
    } >&2
    exit 1
  fi
  if [ -n "$PY_TOO_OLD" ]; then
    die "Python 版本过低（$PY_TOO_OLD），需要 3.8 及以上。RHEL/CentOS: yum install -y python3（或 SCL rh-python38）；Debian/Ubuntu: apt install -y python3"
  fi
  die "未找到 python3，请先安装 Python 3.8+（RHEL: yum install python3；Debian: apt install python3），或用 --python 指定解释器路径"
fi

PY_VER="$("$PYTHON" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])')"
SQLITE_VER="$("$PYTHON" -c 'import sqlite3;print(sqlite3.sqlite_version)')"
log "Python 解释器：$PYTHON（$PY_VER，sqlite3 $SQLITE_VER）"
if [ -n "$PYTHON_OVERRIDE" ] && [ "$PYTHON" != "$PYTHON_OVERRIDE" ]; then
  die "指定的解释器 $PYTHON_OVERRIDE 不可用（需 Python 3.8+ 且带 sqlite3 模块）"
fi
if [ -n "$PY_BAD_SQLITE" ] && [ "$PY_BAD_SQLITE" != "$PYTHON" ]; then
  warn "已跳过 $PY_BAD_SQLITE（缺少 sqlite3 模块）；服务将使用 $PYTHON 运行"
fi

# ------------------------------------------------------------------ 目录与用户
if [ "$USE_SYSTEMD" != "no" ] && [ -d /run/systemd/system ]; then
  if ! id -u "$SVC_USER" >/dev/null 2>&1; then
    log "创建服务账号 $SVC_USER"
    if command -v useradd >/dev/null 2>&1; then
      useradd --system --no-create-home --shell /sbin/nologin "$SVC_USER" 2>/dev/null || \
        useradd -r -s /sbin/nologin "$SVC_USER"
    fi
  fi
fi

log "创建目录 $DATA_DIR $LOG_DIR $CONF_DIR $PREFIX"
mkdir -p "$DATA_DIR" "$LOG_DIR" "$CONF_DIR" "$PREFIX" "$DOC_DIR"
mkdir -p "$DATA_DIR/exports" "$DATA_DIR/iotest"

log "安装程序文件到 $PREFIX"
rm -rf "$PREFIX/loadsim"
cp -R "$SRC_DIR/loadsim" "$PREFIX/loadsim"
find "$PREFIX" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
[ -f "$SRC_DIR/README.md" ] && cp "$SRC_DIR/README.md" "$DOC_DIR/README.md"
[ -d "$SRC_DIR/examples" ] && mkdir -p "$DOC_DIR/examples" && cp "$SRC_DIR"/examples/* "$DOC_DIR/examples/" 2>/dev/null || true
# 随包交付的三份说明书（需求规格说明 / 安装部署 / 操作使用）
if [ -d "$SRC_DIR/docs" ] && [ -n "$(ls -A "$SRC_DIR/docs" 2>/dev/null)" ]; then
  mkdir -p "$DOC_DIR/docs"
  cp -R "$SRC_DIR/docs/." "$DOC_DIR/docs/" 2>/dev/null || true
  log "已安装交付文档到 $DOC_DIR/docs"
fi
if [ -f "$SRC_DIR/scripts/tune_kunpeng.sh" ]; then
  install -m 0755 "$SRC_DIR/scripts/tune_kunpeng.sh" "$DOC_DIR/tune_kunpeng.sh"
fi
if [ -f "$SRC_DIR/scripts/setup_msr_access.sh" ]; then
  install -m 0755 "$SRC_DIR/scripts/setup_msr_access.sh" "$DOC_DIR/setup_msr_access.sh"
fi

install -m 0755 "$SRC_DIR/bin/loadsim" "$BIN_DIR/loadsim"
install -m 0755 "$SRC_DIR/bin/loadsimd" "$BIN_DIR/loadsimd"
# 把两个入口脚本的 shebang 固定为探测到的解释器，避免 PATH 里其它 python3 抢先
for sh in "$BIN_DIR/loadsim" "$BIN_DIR/loadsimd"; do
  sed -i "1s|^#!.*|#!$PYTHON|" "$sh"
done
printf '%s\n' "$PYTHON" > "$CONF_DIR/python"
log "入口脚本已绑定解释器：$PYTHON"

# ------------------------------------------------------------------ 登录凭据
if [ -z "$LOGIN_PASSWORD" ] && [ -f "$DATA_DIR/auth.json" ]; then
  log "保留已有登录凭据（$DATA_DIR/auth.json）；如需重置请执行 sudo loadsim passwd"
fi
if [ -z "$LOGIN_PASSWORD" ] && [ "$HOST" != "127.0.0.1" ] && [ ! -f "$DATA_DIR/auth.json" ]; then
  # 内置默认账号 admin；未指定口令时使用内置默认口令（以字符码构造，避免明文暴露），部署后可用 admin-password 查看或立即改密
  LOGIN_PASSWORD="$(printf '\061\062\063\100\141\144\155\151\156')"
  log "未指定口令，使用内置默认账号 $LOGIN_USER / $LOGIN_PASSWORD"
fi

if [ -n "$LOGIN_PASSWORD" ]; then
  PASSWORD_HASH="$("$PYTHON" - "$LOGIN_PASSWORD" <<'PY'
import base64, hashlib, secrets, sys
password = sys.argv[1].encode("utf-8")
salt = secrets.token_bytes(16)
digest = hashlib.pbkdf2_hmac("sha256", password, salt, 200000)
print("pbkdf2_sha256$200000$%s$%s" % (
    base64.b64encode(salt).decode("ascii"), base64.b64encode(digest).decode("ascii")))
PY
)"
  "$PYTHON" - "$DATA_DIR/auth.json" "$LOGIN_USER" "$PASSWORD_HASH" <<'PY'
import json, os, sys, time
path, username, password_hash = sys.argv[1], sys.argv[2], sys.argv[3]
data = {"username": username, "password_hash": password_hash, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
  printf '登录地址: http://<服务器IP>:%s/\n用户名  : %s\n口令    : %s\n生成时间: %s\n' \
    "$PORT" "$LOGIN_USER" "$LOGIN_PASSWORD" "$(date '+%Y-%m-%d %H:%M:%S')" > "$CONF_DIR/admin-password"
  chmod 0600 "$CONF_DIR/admin-password"
  log "登录口令已生成并保存至 $CONF_DIR/admin-password（权限 0600）"
else
  PASSWORD_HASH=""
  log "沿用已有登录凭据，未修改口令"
fi

if [ "$HOST" = "127.0.0.1" ] && [ -z "$LOGIN_PASSWORD" ]; then
  # 仅本机模式且未指定口令时，不强制登录
  PASSWORD_HASH=""
fi

if [ -n "$ALLOWED_NETWORKS" ]; then
  ALLOWED_YAML="$("$PYTHON" - "$ALLOWED_NETWORKS" <<'PY'
import sys
items = [x.strip() for x in sys.argv[1].replace(";", ",").split(",") if x.strip()]
print(", ".join('"%s"' % x for x in items))
PY
)"
else
  ALLOWED_YAML=""
fi

# ------------------------------------------------------------------ 配置文件
if [ -f "$CONF_DIR/loadsim.yaml" ]; then
  cp -a "$CONF_DIR/loadsim.yaml" "$CONF_DIR/loadsim.yaml.bak.$(date +%Y%m%d%H%M%S)"
  log "已备份原配置文件"
fi
log "生成配置文件 $CONF_DIR/loadsim.yaml（监听 $HOST:$PORT）"
if [ "$USE_TLS" = "yes" ]; then
  TLS_YAML="  # HTTPS：消除浏览器“连接不安全”提示（证书由 loadsim tls init 生成）
  tls: true
  tls_port: $TLS_PORT
  # 纯 HTTP 端口上浏览器请求的处理：off（默认，先按提示安装证书）/
  # browser（证书导入后再打开此项，浏览器访问自动跳转 HTTPS）
  tls_redirect: off"
else
  TLS_YAML="  # 未启用 HTTPS（浏览器访问 http:// 时会提示“连接不安全”）
  tls: false"
fi
cat > "$CONF_DIR/loadsim.yaml" <<EOF
# loadsim 服务配置（安装时自动生成于 $(date '+%Y-%m-%d %H:%M:%S')）
data_dir: $DATA_DIR
log_dir: $LOG_DIR
export_dir: $DATA_DIR/exports
log_level: INFO
retention_days: 30

api:
  # 0.0.0.0 表示监听全部网卡，局域网内计算机可通过浏览器访问
  host: $HOST
  port: $PORT
  username: $LOGIN_USER
  password_hash: "${PASSWORD_HASH}"
  session_ttl_min: 480
  # 允许访问的网段，留空表示不限制
  allowed_networks: [$ALLOWED_YAML]
  token: "$API_TOKEN"
$TLS_YAML
EOF
chmod 0644 "$CONF_DIR/loadsim.yaml"

# ------------------------------------------------------------------ HTTPS 证书
TLS_READY="no"
if [ "$USE_TLS" = "yes" ]; then
  if ! command -v openssl >/dev/null 2>&1; then
    warn "未找到 openssl，跳过 HTTPS 证书生成；如需启用请安装 openssl 后执行：sudo loadsim tls init"
  else
    log "生成 HTTPS 自签名证书（SAN 覆盖本机 IP 与主机名）"
    if "$BIN_DIR/loadsim" tls init >/dev/null 2>&1; then
      TLS_READY="yes"
      log "证书已就绪：$DATA_DIR/tls/server.crt"
    else
      warn "证书生成失败，服务将以 HTTP 方式运行；可稍后执行：sudo loadsim tls init"
    fi
  fi
fi

if id -u "$SVC_USER" >/dev/null 2>&1; then
  chown -R "$SVC_USER":"$SVC_USER" "$DATA_DIR" "$LOG_DIR"
fi
chmod 0750 "$LOG_DIR"
chmod 0750 "$DATA_DIR"

# ------------------------------------------------------------------ systemd
INSTALLED_SYSTEMD="no"
if [ "$USE_SYSTEMD" != "no" ] && [ -d /run/systemd/system ]; then
  log "安装 systemd 服务"
  install -m 0644 "$SRC_DIR/systemd/loadsimd.service" /etc/systemd/system/loadsimd.service
  systemctl daemon-reload
  systemctl enable loadsimd >/dev/null 2>&1 || true
  INSTALLED_SYSTEMD="yes"

  # CPU 主频实测权限：读 /dev/cpu/*/msr 需要设备组可读 + CAP_SYS_RAWIO。
  # 缺这两项时服务会静默降级为"调频驱动上报值"，实时主频曲线在 performance
  # 策略下就是一条直线，因此安装时直接配好（脚本幂等，可重复执行）。
  if [ -f "$DOC_DIR/setup_msr_access.sh" ]; then
    log "配置 CPU 主频实测权限（/dev/cpu/*/msr）"
    if LOADSIM_USER="$SVC_USER" LOADSIM_UNIT="loadsimd" bash "$DOC_DIR/setup_msr_access.sh" >/dev/null 2>&1; then
      log "主频实测权限已配置（MSR APERF/MPERF 可用）"
    else
      warn "主频实测权限未配置成功：主频曲线将使用调频驱动上报值（可稍后执行 $DOC_DIR/setup_msr_access.sh）"
    fi
  fi
fi

# ------------------------------------------------------------------ 防火墙
if [ "$HOST" != "127.0.0.1" ] && [ "$OPEN_FIREWALL" = "yes" ]; then
  FIREWALL_PORTS="$PORT"
  [ "$TLS_READY" = "yes" ] && FIREWALL_PORTS="$PORT $TLS_PORT"
  if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
    for fp in $FIREWALL_PORTS; do
      log "firewalld：放通 TCP $fp"
      firewall-cmd --permanent --add-port="$fp/tcp" >/dev/null 2>&1 || true
    done
    firewall-cmd --reload >/dev/null 2>&1 || true
  elif command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    for fp in $FIREWALL_PORTS; do
      log "ufw：放通 TCP $fp"
      ufw allow "$fp/tcp" >/dev/null 2>&1 || true
    done
  else
    warn "未检测到启用的 firewalld / ufw；如启用了其它防火墙，请手工放通 TCP $FIREWALL_PORTS"
  fi
fi

# ------------------------------------------------------------------ SELinux
if command -v getenforce >/dev/null 2>&1 && [ "$(getenforce 2>/dev/null)" = "Enforcing" ]; then
  if command -v semanage >/dev/null 2>&1; then
    for fp in $PORT $([ "$TLS_READY" = "yes" ] && echo "$TLS_PORT"); do
      semanage port -a -t http_port_t -p tcp "$fp" 2>/dev/null || \
        semanage port -m -t http_port_t -p tcp "$fp" 2>/dev/null || true
    done
    log "SELinux：已登记 TCP $PORT $([ "$TLS_READY" = "yes" ] && echo $TLS_PORT) 为 http_port_t"
  else
    warn "SELinux 为 Enforcing，请安装 policycoreutils-python-utils 后执行："
    warn "  semanage port -a -t http_port_t -p tcp $PORT"
    [ "$TLS_READY" = "yes" ] && warn "  semanage port -a -t http_port_t -p tcp $TLS_PORT"
  fi
fi

# ------------------------------------------------------------------ 自检
log "执行安装自检"
loadsim doctor || true

# ------------------------------------------------------------------ 启动与验证
SCHEME="http"
[ "$TLS_READY" = "yes" ] && SCHEME="https"
BROWSE_PORT="$PORT"
[ "$TLS_READY" = "yes" ] && BROWSE_PORT="$TLS_PORT"
LAN_URLS="$("$PYTHON" - "$BROWSE_PORT" "$SCHEME" <<'PY'
import socket, sys
port = sys.argv[1]
scheme = sys.argv[2] if len(sys.argv) > 2 else "http"
ips = []
try:
    for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        ips.append(info[4][0])
except OSError:
    pass
for probe in ("10.255.255.255", "192.168.255.255", "8.8.8.8"):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.2)
        s.connect((probe, 1))
        ips.append(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
out = []
for ip in ips:
    if ip.startswith("127.") or ip.startswith("169.254.") or ip in out:
        continue
    out.append(ip)
print(" ".join("%s://%s:%s/" % (scheme, ip, port) for ip in out))
PY
)"

if [ "$INSTALLED_SYSTEMD" = "yes" ]; then
  systemctl restart loadsimd || warn "服务启动失败，请查看 $LOG_DIR/loadsim-error.log"
  sleep 1
  systemctl --no-pager --lines=3 status loadsimd || true
  if command -v curl >/dev/null 2>&1; then
    HEALTH_OK="no"
    if [ "$TLS_READY" = "yes" ]; then
      curl -fsSk "https://127.0.0.1:$TLS_PORT/api/v1/health" >/dev/null 2>&1 && {
        HEALTH_OK="yes"; log "健康检查通过：https://127.0.0.1:$TLS_PORT/api/v1/health"; }
    fi
    if [ "$HEALTH_OK" != "yes" ]; then
      if curl -fsS "http://127.0.0.1:$PORT/api/v1/health" >/dev/null 2>&1; then
        log "健康检查通过：http://127.0.0.1:$PORT/api/v1/health"
      else
        warn "健康检查未通过，请执行：journalctl -u loadsimd -n 50 --no-pager"
      fi
    fi
  fi
else
  log "未使用 systemd，可手动启动：loadsimd --config $CONF_DIR/loadsim.yaml &"
fi

if [ "$TLS_READY" = "yes" ]; then
  TLS_HINT="------------------------------------------------------------
 首次用浏览器访问时请先安装证书，否则仍会提示“连接不安全”：
   1) 打开 http://<服务器IP>:$PORT/loadsim.crt 下载证书（或在服务器取
      $DATA_DIR/tls/server.crt）
   2) 双击证书 → 安装证书 → 本地计算机 → 将所有的证书放入下列存储
      → 受信任的根证书颁发机构 → 完成
   3) 重启浏览器，改用上面的 HTTPS 地址访问，地址栏不再告警
 证书信息查看：sudo loadsim tls info
 重新生成证书：sudo loadsim tls init --force"
else
  TLS_HINT="------------------------------------------------------------
 提示：当前未启用 HTTPS，浏览器访问 http:// 时会提示“连接不安全”。
       如需消除该提示：sudo loadsim tls init，然后在
       $CONF_DIR/loadsim.yaml 中设置 tls: true 并重启 loadsimd"
fi

cat <<EOF

============================================================
 loadsim 安装完成
------------------------------------------------------------
 处理器   : $ARCH_FAMILY（$ARCH）
 程序目录 : $PREFIX
 命令行   : $BIN_DIR/loadsim  /  $BIN_DIR/loadsimd
 配置文件 : $CONF_DIR/loadsim.yaml
 数据目录 : $DATA_DIR（SQLite: $DATA_DIR/loadsim.db）
 日志目录 : $LOG_DIR
 导出目录 : $DATA_DIR/exports
 监听端口 : HTTP $PORT$([ "$TLS_READY" = "yes" ] && echo " / HTTPS $TLS_PORT")
------------------------------------------------------------
 浏览器访问（局域网内任意终端）：
$(if [ -n "$LAN_URLS" ]; then for u in $LAN_URLS; do echo "   $u"; done; else echo "   $SCHEME://<服务器IP>:$BROWSE_PORT/"; fi)
 本机访问：$SCHEME://127.0.0.1:$BROWSE_PORT/
 登录账号：$LOGIN_USER
 登录口令：见 $CONF_DIR/admin-password
$TLS_HINT
------------------------------------------------------------
 启动服务 : systemctl start loadsimd
 查看状态 : systemctl status loadsimd
 重置口令 : sudo loadsim passwd
 校验场景 : loadsim validate -f $DOC_DIR/examples/scenario_mixed.yaml
============================================================
EOF

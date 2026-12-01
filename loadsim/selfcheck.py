"""自检命令（NFR-07）：检查权限、磁盘、网络、时区、依赖与平台能力。"""

import os
import platform
import shutil
import socket
import sqlite3
import sys
import tempfile
import time

from .collector import capability_probe
from .schedule import resolve_tz
from .util import ensure_dir


def _item(name, status, detail, hint=""):
    return {"name": name, "status": status, "detail": detail, "hint": hint}


#: 服务单元与 drop-in 里可能出现 User= / AmbientCapabilities=（环境变量供测试覆盖）
SYSTEMD_UNIT = os.environ.get("LOADSIM_SYSTEMD_UNIT", "/etc/systemd/system/loadsimd.service")
SYSTEMD_DROPIN_DIR = os.environ.get("LOADSIM_SYSTEMD_DROPIN",
                                    "/etc/systemd/system/loadsimd.service.d")


def _service_account():
    """服务以哪个账号运行（默认 loadsim）：读 systemd 单元里的 User=。"""
    user = "loadsim"
    try:
        with open(SYSTEMD_UNIT, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("User="):
                    user = line.split("=", 1)[1].strip() or user
    except OSError:
        pass
    return user


def _has_rawio_cap():
    """服务单元是否声明了 CAP_SYS_RAWIO（读 MSR 需要），drop-in 也算。"""
    files = [SYSTEMD_UNIT]
    try:
        files += [os.path.join(SYSTEMD_DROPIN_DIR, n) for n in sorted(os.listdir(SYSTEMD_DROPIN_DIR))
                  if n.endswith(".conf")]
    except OSError:
        pass
    for path in files:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("AmbientCapabilities=") or s.startswith("CapabilityBoundingSet="):
                        if "CAP_SYS_RAWIO" in s:
                            return True
        except OSError:
            continue
    return False


def _msr_permission_check():
    """服务账号能否读 /dev/cpu/*/msr。

    体检常以 root 执行，root 读得到不代表服务账号读得到：1.9.15 在测试机上
    正是这一处静默降级（服务读 MSR 报 EPERM，主频自动退回驱动上报值）。
    """
    try:
        import grp
        import pwd
        import stat as stat_mod
    except ImportError:                       # Windows 开发机没有 grp/pwd：跳过该项
        return _item("主频实测权限", "ok", "非 Linux 环境，跳过 MSR 权限检查", "")

    user = _service_account()
    if user in ("root", "0"):
        return _item("主频实测权限", "ok", "服务以 root 运行，可直接读 MSR", "")
    dev = "/dev/cpu/0/msr"
    hint = ("执行 /usr/share/doc/loadsim/setup_msr_access.sh 配置 udev 规则与 CAP_SYS_RAWIO，"
            "再 systemctl restart loadsimd")
    try:
        st = os.stat(dev)
    except OSError as exc:
        return _item("主频实测权限", "warn", "读不到 %s（%s）" % (dev, exc),
                     "modprobe msr 并写入 /etc/modules-load.d/loadsim-msr.conf 后重启服务")
    try:
        gname = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        gname = str(st.st_gid)
    try:
        groups = os.getgrouplist(user, pwd.getpwnam(user).pw_gid)
        in_group = st.st_gid in groups
    except KeyError:
        in_group = False
    group_ok = bool(st.st_mode & stat_mod.S_IRGRP) and in_group
    cap_ok = _has_rawio_cap()
    if group_ok and cap_ok:
        return _item("主频实测权限", "ok",
                     "服务账号 %s 可读 %s（组 %s 可读 + CAP_SYS_RAWIO）" % (user, dev, gname), "")
    missing = []
    if not group_ok:
        missing.append("设备组不可读或 %s 不在 %s 组" % (user, gname))
    if not cap_ok:
        missing.append("服务单元缺 AmbientCapabilities=CAP_SYS_RAWIO")
    return _item("主频实测权限", "warn", "；".join(missing) + "，服务将降级为驱动上报值", hint)


def _cpu_range_text(cpus):
    """把 CPU 序号列表压缩成区间文本，如 [0,1,2,3,8,9] -> ``0-3,8-9``。"""
    values = sorted(set(int(c) for c in cpus))
    if not values:
        return "-"
    parts = []
    start = prev = values[0]
    for cpu in values[1:]:
        if cpu == prev + 1:
            prev = cpu
            continue
        parts.append(str(start) if start == prev else "%d-%d" % (start, prev))
        start = prev = cpu
    parts.append(str(start) if start == prev else "%d-%d" % (start, prev))
    return ",".join(parts)


def run_checks(base_config, extra_dirs=None):
    checks = []
    caps = capability_probe()

    # Python
    major, minor = sys.version_info[:2]
    ok = (major, minor) >= (3, 8)
    checks.append(_item("Python 运行时", "ok" if ok else "fail",
                        "Python %s" % platform.python_version(),
                        "" if ok else "需要 Python 3.8 及以上版本"))

    # 架构与处理器画像
    machine = caps.get("machine", "")
    supported = bool(caps.get("arch_supported"))
    checks.append(_item("CPU 架构", "ok" if supported else "warn",
                        caps.get("layout") or machine or "未知",
                        "" if supported else "仅支持 x86_64 与 aarch64（华为鲲鹏 920）；"
                                             "当前架构可运行但性能数据仅供参考"))

    # /proc 指标
    missing = [k for k in ("proc_stat", "proc_diskstats", "proc_netdev") if not caps.get(k)]
    checks.append(_item("系统指标采集", "ok" if not missing else "warn",
                        "已启用 /proc 采集" if not missing else "缺失：%s" % ", ".join(missing),
                        "" if not missing else "非 Linux 环境仅能采集部分指标，负载与控制仍可用"))

    # 亲和性 / 直接 IO
    checks.append(_item("CPU 亲和性", "ok" if caps.get("cpu_affinity") else "warn",
                        "支持 sched_setaffinity" if caps.get("cpu_affinity") else "不支持",
                        "" if caps.get("cpu_affinity") else "绑核选项将被忽略"))
    checks.append(_item("直接 IO (O_DIRECT)", "ok" if caps.get("o_direct") else "warn",
                        "支持" if caps.get("o_direct") else "不支持",
                        "" if caps.get("o_direct") else "direct_io=true 时将自动降级为缓冲 IO"))

    # 平台画像：页大小、NUMA、调频、大页（鲲鹏 920 等 ARM64 平台重点项）
    page_kib = int(caps.get("page_size") or 4096) // 1024
    checks.append(_item("系统页大小", "ok" if page_kib in (4, 16, 64) else "warn",
                        "%d KiB（IO 对齐粒度 %d KiB）" % (page_kib, int(caps.get("align_bytes") or 4096) // 1024),
                        "" if page_kib in (4, 16, 64) else "非主流页大小，建议核对 O_DIRECT 对齐"))

    nodes = caps.get("numa") or []
    if nodes:
        detail = "；".join("节点 %d：CPU %s，内存 %.0f MiB"
                          % (n["node"], _cpu_range_text(n.get("cpus") or []), n.get("mem_total_mib") or 0)
                          for n in nodes[:8])
        checks.append(_item("NUMA 拓扑", "ok", "%d 个节点｜%s" % (len(nodes), detail),
                            "" if len(nodes) == 1 else "计算型任务建议启用 numa_aware=auto 按节点分散绑核"))
    else:
        checks.append(_item("NUMA 拓扑", "warn", "未读取到 NUMA 信息",
                            "单节点或容器环境；可直接使用默认参数"))

    governor = caps.get("governor") or ""
    if not governor:
        checks.append(_item("CPU 调频策略", "ok", "未暴露调频接口（虚拟机/容器常见）",
                            "如需稳定复现，请在物理机上固定为 performance"))
    else:
        checks.append(_item("CPU 调频策略", "ok" if governor == "performance" else "warn", governor,
                            "" if governor == "performance" else
                            "非 performance 会引起频率漂移：cpupower frequency-set -g performance"))

    # CPU 主频采集通道：决定实时主频曲线是不是"真频率"
    try:
        from .cpufreq import reader as _freq_reader

        fr = _freq_reader().diagnostics()
    except Exception as exc:                                # noqa: BLE001
        fr = {"source": "none", "source_label": "不可用", "note": str(exc)}
    src = fr.get("source")
    if src == "aperf":
        checks.append(_item("CPU 主频采集", "ok",
                            "MSR 实测（APERF/MPERF），%d 核，标称 %s MHz"
                            % (fr.get("core_count") or 0, int(fr.get("nominal") or 0)),
                            ""))
    elif src == "cpufreq":
        checks.append(_item("CPU 主频采集", "warn",
                            "调频驱动上报（scaling_cur_freq），标称 %s MHz"
                            % int(fr.get("nominal") or 0),
                            "该通道在 performance 策略下会长期恒定；如需实测频率请加载 msr 模块"
                            "（modprobe msr）后重启服务"))
    elif src == "cpuinfo":
        checks.append(_item("CPU 主频采集", "warn",
                            "仅内核 cpuinfo 的 cpu MHz（%s）" % (fr.get("note") or ""),
                            "该值在无调频驱动的服务器上等于标称主频，主频曲线不反映实时频率；"
                            "可执行 modprobe msr 后重启 loadsimd 切换到 APERF 实测"))
    else:
        checks.append(_item("CPU 主频采集", "warn", fr.get("note") or "不可用",
                            "非 Linux 或缺少 /sys、/proc：主频相关曲线与报告章节将为空"))
    checks.append(_msr_permission_check())

    thp = caps.get("transparent_hugepage") or ""
    hp = caps.get("hugepages") or {}
    hp_text = "THP=%s" % (thp or "未知")
    if hp.get("total"):
        hp_text += "，静态大页 %d×%d KiB" % (hp["total"], hp.get("size_kib") or 0)
    checks.append(_item("内存大页", "ok" if thp in ("always", "madvise") else "warn", hp_text,
                        "" if thp in ("always", "madvise") else
                        "内存型任务建议开启 THP：echo always > /sys/kernel/mm/transparent_hugepage/enabled"))

    # 目录与磁盘
    for label, path in (("数据目录", base_config.get("data_dir")),
                        ("日志目录", base_config.get("log_dir")),
                        ("导出目录", base_config.get("export_dir"))):
        if not path:
            checks.append(_item(label, "warn", "未配置", "使用默认路径"))
            continue
        try:
            ensure_dir(path)
            probe = os.path.join(path, ".loadsim_write_test")
            with open(probe, "w") as fh:
                fh.write("ok")
            os.remove(probe)
            usage = shutil.disk_usage(path)
            free_gib = usage.free / (1024.0 ** 3)
            status = "ok" if free_gib >= 5 else "warn"
            checks.append(_item(label, status, "%s（可用 %.1f GiB）" % (path, free_gib),
                                "" if free_gib >= 5 else "可用空间偏低，长时间测试建议 >5 GiB"))
        except OSError as exc:
            checks.append(_item(label, "fail", "%s：%s" % (path, exc), "请检查权限或路径是否存在"))

    # SQLite
    try:
        conn = sqlite3.connect(":memory:")
        version = conn.execute("select sqlite_version()").fetchone()[0]
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            wal = True
        except sqlite3.Error:
            wal = False
        conn.close()
        checks.append(_item("SQLite", "ok" if wal else "warn", "版本 %s，WAL %s"
                            % (version, "可用" if wal else "不可用")))
    except sqlite3.Error as exc:
        checks.append(_item("SQLite", "fail", str(exc), "请确认 Python 编译时包含 sqlite3"))

    # 时区
    tz_name = (extra_dirs or {}).get("timezone") if isinstance(extra_dirs, dict) else None
    _, resolved, fallback = resolve_tz(tz_name or "")
    checks.append(_item("时区", "warn" if fallback else "ok", resolved,
                        "无法识别 IANA 时区名，已回退系统时区" if fallback else ""))

    # 网络
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        checks.append(_item("网络能力", "ok", "可绑定本地端口（测试端口 %d）" % port))
    except OSError as exc:
        checks.append(_item("网络能力", "fail", str(exc), "网络型负载将不可用"))

    # Web 访问认证（局域网访问时必须启用）
    api_cfg = base_config.get("api") or {}
    api_host = str(api_cfg.get("host") or "0.0.0.0")
    data_dir = base_config.get("data_dir") or ""
    cred_file = os.path.join(data_dir, "auth.json") if data_dir else ""
    has_cred = bool(api_cfg.get("password_hash") or api_cfg.get("token") or (cred_file and os.path.isfile(cred_file)))
    loopback = api_host in ("127.0.0.1", "localhost", "::1") or api_host.startswith("127.")
    if loopback:
        checks.append(_item("Web 访问认证", "ok", "仅监听本机（%s）" % api_host))
    elif not has_cred:
        checks.append(_item("Web 访问认证", "fail", "监听 %s 但未配置登录口令或令牌" % api_host,
                            "执行 sudo loadsim passwd 生成登录口令，或配置 api.token"))
    else:
        checks.append(_item("Web 访问认证", "ok",
                            "监听 %s，已启用%s" % (
                                api_host,
                                "口令登录" if (api_cfg.get("password_hash") or
                                               (cred_file and os.path.isfile(cred_file))) else "令牌")))

    # HTTPS（浏览器对 http:// 页面会提示“连接不安全”并可能拦截口令提交）
    from . import tls as tls_mod

    tls_settings = tls_mod.settings(base_config)
    cert_path, _key_path = tls_mod.paths(base_config)
    if tls_settings:
        info = tls_mod.describe(cert_path) or {}
        expires = info.get("not_after")
        checks.append(_item(
            "HTTPS", "ok",
            "已启用，端口 %d（证书至 %s）" % (
                tls_settings["port"],
                time.strftime("%Y-%m-%d", time.localtime(expires)) if expires else "未知"),
            "" if not tls_mod.expired(info) else "证书即将过期，执行 sudo loadsim tls init --force 重新生成"))
    elif os.path.isfile(cert_path):
        checks.append(_item("HTTPS", "warn", "证书存在但未启用",
                            "在 api 配置中设置 tls: true 并重启服务"))
    else:
        checks.append(_item("HTTPS", "warn", "未启用（浏览器会提示“连接不安全”）",
                            "执行 sudo loadsim tls init 生成证书后重启服务"))

    # 内存
    try:
        buf = bytearray(32 * 1024 * 1024)
        buf[0] = 1
        buf[-1] = 1
        del buf
        checks.append(_item("内存访问", "ok", "可分配并触达 32 MiB"))
    except MemoryError:
        checks.append(_item("内存访问", "fail", "无法分配 32 MiB", "内存不足，内存型负载不可用"))

    # 临时目录
    try:
        with tempfile.NamedTemporaryFile(prefix="loadsim_", delete=True) as fh:
            fh.write(b"ok")
        checks.append(_item("临时目录", "ok", tempfile.gettempdir()))
    except OSError as exc:
        checks.append(_item("临时目录", "warn", str(exc), "图表渲染可能失败"))

    # systemd
    has_systemd = os.path.isdir("/run/systemd/system")
    checks.append(_item("systemd", "ok" if has_systemd else "warn",
                        "可用" if has_systemd else "未检测到 systemd",
                        "" if has_systemd else "可使用 loadsim run --foreground 或 nohup 方式启动"))

    # 权限
    if hasattr(os, "geteuid"):
        is_root = os.geteuid() == 0
        checks.append(_item("运行权限", "ok", "root" if is_root else "非 root",
                            "非 root 运行无需额外权限" if not is_root else
                            "建议以非 root 用户运行；O_DIRECT 与绑核通常无需 root"))

    return checks


def summarize(checks):
    counts = {"ok": 0, "warn": 0, "fail": 0}
    for c in checks:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    return counts

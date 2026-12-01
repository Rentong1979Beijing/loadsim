"""处理器与平台适配层（可移植性收敛点）。

同一份纯标准库代码需要同时运行在 Intel x86_64 与 ARM64（华为鲲鹏 920）平台，
把架构差异集中在本模块：

1. 架构识别与处理器画像（x86_64 / aarch64，鲲鹏 920 / 飞腾 / 通用 ARM64）
2. NUMA 拓扑读取与绑核方案（鲲鹏 920 单路通常 4 个 NUMA 节点）
3. 页大小、内存大页、CPU 调频策略等与性能可重复性相关的属性
4. 各架构的默认调优参数（业务单元时长、块大小、NUMA 策略）

模块只读系统信息，不做任何修改；所有读取失败均降级为保守默认值。
"""

import os
import platform
import socket
import time

#: 支持的目标架构（其余架构可安装，但仅建议功能验证）
SUPPORTED_ARCHS = ("x86_64", "aarch64")

#: 架构别名归一化
_ARCH_ALIASES = {
    "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64",
    "aarch64": "aarch64", "arm64": "aarch64", "armv8l": "aarch64",
    "loongarch64": "loongarch64", "sw_64": "sw_64",
    "mips64": "mips64", "ppc64le": "ppc64le", "riscv64": "riscv64",
}

#: ARM64 实现者编码（/proc/cpuinfo 的 CPU implementer）
_IMPLEMENTERS = {
    "0x41": "ARM",
    "0x48": "HiSilicon",
    "0x70": "Phytium",
    "0x6d": "Microsoft",
    "0x43": "Cavium",
}

#: 鲲鹏系列 CPU part 编码
_KUNPENG_PARTS = {
    "0xd01": ("Kunpeng 920", "kunpeng920"),
    "0xd02": ("Kunpeng 930", "kunpeng"),
    "0xd03": ("Kunpeng 系列", "kunpeng"),
    "0xd04": ("Kunpeng 系列", "kunpeng"),
}

_CACHE = None


# ---------------------------------------------------------------- 基础读取
def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (OSError, IOError):
        return ""


def _read_first_line(path):
    return _read_text(path).strip().splitlines()[0].strip() if _read_text(path).strip() else ""


def normalize_arch(machine=None):
    """把 uname -m / platform.machine() 归一化为架构名。"""
    text = str(machine if machine is not None else (platform.machine() or "")).strip().lower()
    return _ARCH_ALIASES.get(text, text or "unknown")


def page_size():
    """系统页大小（字节）。aarch64 上常见 4 KiB 或 64 KiB。"""
    try:
        return int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, ValueError, OSError):
        return 4096


def align_bytes():
    """块 IO 缓冲区对齐粒度：不小于 4 KiB，且与系统页大小对齐。"""
    return max(4096, page_size())


def parse_cpuinfo(text):
    """解析 /proc/cpuinfo 文本，返回与架构无关的处理器摘要。"""
    info = {
        "processors": 0,
        "implementer": "",
        "part": "",
        "variant": "",
        "architecture": "",
        "model": "",
        "features": [],
        "mhz": [],
    }
    for raw in (text or "").splitlines():
        if ":" not in raw:
            continue
        key, _, val = raw.partition(":")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if key == "processor":
            info["processors"] += 1
        elif key == "CPU implementer":
            info["implementer"] = val.lower()
        elif key == "CPU part":
            info["part"] = val.lower()
        elif key == "CPU variant":
            info["variant"] = val.lower()
        elif key in ("CPU architecture", "CPU arch"):
            info["architecture"] = val
        elif key in ("model name", "Processor", "CPU model", "uarch"):
            if val and not info["model"]:
                info["model"] = val
        elif key == "Features":
            info["features"] = val.split()
        elif key == "CPU MHz":
            try:
                info["mhz"].append(float(val))
            except ValueError:
                pass
    return info


def available_cpus():
    """当前进程可用的 CPU 序号（受 cgroup cpuset 与 taskset 限制）。"""
    try:
        return sorted(int(c) for c in os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
        return list(range(count))


# ---------------------------------------------------------------- 资源枚举
#: 虚拟 / 伪磁盘设备前缀，不计入真实磁盘
_DISK_VIRTUAL_PREFIXES = ("loop", "ram", "sr", "dm-", "md", "fd")


def list_disks():
    """枚举真实磁盘设备名（排除分区与 loop/ram/sr/dm/md 等虚拟设备）。

    用于把 IO 负载分散到服务器上所有真实磁盘，而非只写单一目录。
    过滤规则与 collector._read_diskstats 保持一致。
    """
    disks = []
    try:
        with open("/proc/diskstats", "r") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                name = parts[2]
                if any(name.startswith(p) for p in _DISK_VIRTUAL_PREFIXES):
                    continue
                # 跳过分区：sda1 / vda1 等字母名后直接跟数字；nvme0n1p1 / mmcblk0p1
                # 含 'p' 后接数字。保留命名带数字的整盘（nvme0n1 / mmcblk0）。
                if name[-1].isdigit():
                    if name.startswith(("nvme", "mmcblk")):
                        if "p" in name:
                            continue
                    else:
                        continue
                disks.append(name)
    except OSError:
        pass
    return sorted(set(disks))


def _disk_of(name, disks):
    """从分区名推断所属整盘，如 sda1→sda、nvme0n1p1→nvme0n1、mmcblk0p1→mmcblk0。"""
    if name in disks:
        return name
    import re

    m = re.match(r"^([a-z]+)(\d+)$", name)  # sda1 / vda1 / xvda1
    if m and m.group(1) in disks:
        return m.group(1)
    m = re.match(r"^(nvme\d+n\d+)p\d+$", name)
    if m and m.group(1) in disks:
        return m.group(1)
    m = re.match(r"^(mmcblk\d+)p\d+$", name)
    if m and m.group(1) in disks:
        return m.group(1)
    return None


#: 系统 / 虚拟网络接口前缀，不计入可用业务网卡
_NIC_VIRTUAL_PREFIXES = ("lo", "veth", "docker", "br-", "virbr", "vmnet", "tap", "tun", "bond", "dummy")


def if_names():
    """返回本机网络接口名列表。

    优先使用 ``socket.if_nameindex()``（部分 Linux 发行版的 Python 未编译
    ``os.if_nameindex``），最后退化为遍历 ``/sys/class/net``。
    """
    for mod in (socket, os):
        fn = getattr(mod, "if_nameindex", None)
        if fn is None:
            continue
        try:
            return [name for _idx, name in fn()]
        except (OSError, TypeError, ValueError):
            continue
    try:
        return sorted(os.listdir("/sys/class/net"))
    except OSError:
        return []


def nic_addresses():
    """返回 {接口名: IPv4 地址}（仅 IPv4，排除 lo 与常见虚拟接口）。

    Linux 通过 ioctl SIOCGIFADDR 获取每个接口的 IPv4；其他平台返回空字典。
    用于在多网卡场景下把网络负载分散到所有带地址的网卡。
    """
    out = {}
    try:
        import fcntl
        import struct
    except ImportError:      # 非 Linux 平台（Windows/macOS）不提供 ioctl 取址
        return out
    for name in if_names():
        if name == "lo" or any(name.startswith(p) for p in _NIC_VIRTUAL_PREFIXES):
            continue
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode("utf-8")))
                ip = socket.inet_ntoa(raw[20:24])
            finally:
                s.close()
            if ip and ip != "0.0.0.0":
                out[name] = ip
        except (OSError, ValueError):
            continue
    return out


def list_nics():
    """枚举真实网络接口（排除 lo 与虚拟接口），返回 [{name, speed_mbps, address}]。"""
    addrs = nic_addresses()
    out = []
    base = "/sys/class/net"
    for name in sorted(addrs):
        if name == "lo" or any(name.startswith(p) for p in _NIC_VIRTUAL_PREFIXES):
            continue
        speed = 0.0
        try:
            with open(os.path.join(base, name, "speed"), "r", encoding="utf-8") as fh:
                v = fh.read().strip()
            if v.isdigit() and int(v) > 0:
                speed = float(v)
        except (OSError, ValueError):
            pass
        if speed <= 0:
            speed = 1000.0  # 无法探测速率时按 1 Gbps 保守估计
        out.append({"name": name, "speed_mbps": speed, "address": addrs[name]})
    return out


def mount_points():
    """返回真实可写挂载点（每个磁盘取一个代表性挂载点），便于把 IO 负载分散到所有磁盘。

    仅纳入真实文件系统（ext4/xfs/btrfs/...），并排除系统关键分区（/、/boot 等）。
    """
    disks = set(list_disks())
    if not disks:
        return []
    mounts = []
    seen_dev = set()
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 2:
                    continue
                dev, mount = parts[0], parts[1]
                fstype = parts[2] if len(parts) > 2 else ""
                if fstype not in ("ext4", "ext3", "xfs", "btrfs", "f2fs"):
                    continue
                if mount in ("/", "/boot", "/usr", "/var", "/proc", "/sys", "/home"):
                    continue
                disk = _disk_of(dev.split("/")[-1], disks)
                if not disk or disk in seen_dev:
                    continue
                if not os.path.isdir(mount) or not os.access(mount, os.W_OK):
                    continue
                seen_dev.add(disk)
                mounts.append({"disk": disk, "mount": mount})
    except OSError:
        pass
    return mounts


def _parse_cpu_list(text):
    """解析内核 cpulist 格式，如 ``0-15,32-47``。"""
    out = []
    for chunk in str(text or "").strip().split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            try:
                low, high = chunk.split("-", 1)
                out.extend(range(int(low), int(high) + 1))
            except ValueError:
                continue
        else:
            try:
                out.append(int(chunk))
            except ValueError:
                continue
    return sorted(set(out))


def numa_nodes():
    """读取 NUMA 节点拓扑：``[{"node":0,"cpus":[...],"mem_total_mib":..}]``。"""
    base = "/sys/devices/system/node"
    if not os.path.isdir(base):
        return []
    nodes = []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    for name in names:
        if not name.startswith("node") or not name[4:].isdigit():
            continue
        node_id = int(name[4:])
        cpus = _parse_cpu_list(_read_first_line(os.path.join(base, name, "cpulist")))
        mem_mib = 0.0
        for line in _read_text(os.path.join(base, name, "meminfo")).splitlines():
            if "MemTotal:" in line:
                parts = line.split()
                try:
                    mem_mib = int(parts[-2]) / 1024.0
                except (IndexError, ValueError):
                    mem_mib = 0.0
                break
        nodes.append({"node": node_id, "cpus": cpus, "mem_total_mib": round(mem_mib, 1)})
    return nodes


def transparent_hugepage():
    """透明大页当前策略：always / madvise / never。"""
    text = _read_first_line("/sys/kernel/mm/transparent_hugepage/enabled")
    if not text:
        return ""
    for token in text.split():
        if token.startswith("[") and token.endswith("]"):
            return token[1:-1]
    return text


def cpu_governor():
    """CPU 调频策略；鲲鹏 920 服务器上常见 performance / ondemand。"""
    return _read_first_line("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")


def hugepages():
    """内存大页配置：``{"total":n,"free":n,"size_kib":n}``。"""
    out = {"total": 0, "free": 0, "size_kib": 0}
    for line in _read_text("/proc/meminfo").splitlines():
        if line.startswith("HugePages_Total:"):
            out["total"] = _int_of(line)
        elif line.startswith("HugePages_Free:"):
            out["free"] = _int_of(line)
        elif line.startswith("Hugepagesize:"):
            out["size_kib"] = _int_of(line)
    return out


def _int_of(line):
    try:
        return int(line.split()[1])
    except (IndexError, ValueError):
        return 0


def os_release():
    """发行版名称，用于安装说明与自检输出。"""
    text = _read_text("/etc/os-release")
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return platform.system() + " " + platform.release()


# ---------------------------------------------------------------- 处理器画像
def _identify(arch, ci):
    """根据架构与 cpuinfo 判定厂商、型号与调优画像。"""
    model_text = (ci.get("model") or "").lower()
    impl = ci.get("implementer") or ""
    part = ci.get("part") or ""

    if arch == "x86_64":
        if "intel" in model_text or "genuineintel" in model_text:
            vendor = "Intel"
        elif "amd" in model_text:
            vendor = "AMD"
        elif "hygon" in model_text:
            vendor = "Hygon"
        else:
            vendor = "x86 厂商"
        return vendor, ci.get("model") or "x86_64 处理器", "generic_x86_64"

    if arch == "aarch64":
        if "kunpeng" in model_text or "taishan" in model_text:
            profile = "kunpeng920" if "920" in model_text else "kunpeng"
            return "HiSilicon", ci.get("model") or "Kunpeng", profile
        if impl == "0x48":
            name, profile = _KUNPENG_PARTS.get(part, ("Kunpeng 系列", "kunpeng"))
            return "HiSilicon", name, profile
        if impl == "0x70":
            return "Phytium", ci.get("model") or "飞腾 ARM64 处理器", "generic_aarch64"
        vendor = _IMPLEMENTERS.get(impl, "ARM 厂商")
        return vendor, ci.get("model") or "ARM64 处理器", "generic_aarch64"

    return _IMPLEMENTERS.get(impl, "未知厂商"), ci.get("model") or arch, "generic"


def detect(machine=None, cpuinfo=None, refresh=False):
    """返回平台画像字典。传入 machine/cpuinfo 便于单元测试模拟目标机型。"""
    global _CACHE
    if _CACHE is not None and not refresh and machine is None and cpuinfo is None:
        return dict(_CACHE)

    machine_text = machine if machine is not None else (platform.machine() or "")
    arch = normalize_arch(machine_text)
    ci = parse_cpuinfo(cpuinfo) if cpuinfo is not None else parse_cpuinfo(_read_text("/proc/cpuinfo"))
    vendor, model, profile = _identify(arch, ci)

    cpus = available_cpus()
    nodes = numa_nodes()
    hp = hugepages()
    info = {
        "machine": machine_text,
        "arch": arch,
        "arch_family": "arm64" if arch == "aarch64" else ("x86" if arch == "x86_64" else arch),
        "vendor": vendor,
        "model": model,
        "profile": profile,
        "supported": arch in SUPPORTED_ARCHS,
        "cores": len(cpus) or (os.cpu_count() or 1),
        "cpuinfo_processors": ci.get("processors") or 0,
        "implementer": ci.get("implementer") or "",
        "part": ci.get("part") or "",
        "numa_nodes": len(nodes) if nodes else 1,
        "numa": nodes,
        "page_size": page_size(),
        "align_bytes": align_bytes(),
        "transparent_hugepage": transparent_hugepage(),
        "governor": cpu_governor(),
        "hugepages": hp,
        "features": ci.get("features") or [],
        "kernel": platform.release(),
        "os": os_release(),
        "python": platform.python_version(),
    }
    info["layout"] = _layout_text(info)
    if machine is None and cpuinfo is None:
        _CACHE = dict(info)
    return info


def _layout_text(info):
    parts = [info["arch"], info["vendor"], info["model"]]
    text = " / ".join(p for p in parts if p)
    detail = "%d 核" % info["cores"]
    if info["numa_nodes"] > 1:
        detail += " / %d NUMA" % info["numa_nodes"]
    if info["page_size"] != 4096:
        detail += " / %d KiB 页" % (info["page_size"] // 1024)
    return "%s（%s）" % (text, detail)


def describe(info=None):
    """单行平台描述，用于日志与自检输出。"""
    info = info or detect()
    return info["layout"]


# ---------------------------------------------------------------- 调优画像
def profile_defaults(profile=None):
    """按处理器画像给出默认参数。

    计算型业务单元默认取 10 ms 量级：既能让闭环控制有足够调节粒度，
    又不会让单条记录的开销占比过高。ARM64 与 x86_64 单核性能差异较大，
    实际迭代次数由 compute.calibrate_iterations() 在启动时实测标定。
    """
    base = {
        "compute_unit_ms": 20.0,
        "compute_workers_cap": 128,
        "memory_block_kib": 64,
        "io_block_kib": 4,
        "numa_policy": "off",
        "note": "",
    }
    if profile == "kunpeng920":
        base.update(
            compute_workers_cap=64,
            memory_block_kib=128,   # 鲲鹏 920 单核 L2 较大，块粒度适当放大更贴近真实访存
            io_block_kib=4,
            numa_policy="auto",
            note="鲲鹏 920：按 NUMA 节点分散绑核，减少跨节点访存抖动",
        )
    elif profile in ("kunpeng", "generic_aarch64"):
        base.update(compute_workers_cap=64, numa_policy="auto",
                    note="ARM64：按 NUMA 节点分散绑核")
    return base


def affinity_plan(workers, policy="auto", cpus=None, nodes=None):
    """生成绑核方案：返回长度为 workers 的列表，每项为一个 CPU 序号数组。

    - ``off``：返回空列表（不绑核，交由内核调度）
    - ``auto``：仅在 NUMA 节点数 > 1 且工作进程数少于可用核数时启用
    - ``on``：只要工作进程数不超过可用核数就逐进程绑核

    绑定顺序按 NUMA 节点轮转，使相邻工作进程落在不同节点上，
    避免大量进程挤在同一节点争用其内存控制器。
    """
    try:
        workers = int(workers)
    except (TypeError, ValueError):
        return []
    if workers <= 0 or policy == "off":
        return []

    cpus = sorted(int(c) for c in (cpus if cpus is not None else available_cpus()))
    if not cpus:
        return []
    nodes = nodes if nodes is not None else numa_nodes()
    node_count = len([n for n in nodes if n.get("cpus")]) or 1

    if policy == "auto":
        if node_count <= 1 or workers >= len(cpus):
            return []
    if workers > len(cpus):
        return []

    groups = [[c for c in n.get("cpus", []) if c in cpus] for n in nodes if n.get("cpus")]
    groups = [g for g in groups if g]
    if not groups:
        groups = [cpus]

    order = []
    depth = max(len(g) for g in groups)
    for round_idx in range(depth):
        for group in groups:
            if round_idx < len(group):
                order.append(group[round_idx])
    # 交集后可能不足，用剩余 CPU 补齐
    if len(order) < workers:
        for cpu in cpus:
            if cpu not in order:
                order.append(cpu)
    return [[cpu] for cpu in order[:workers]]


def cpu_local_target(cores=None, nodes=None):
    """给出建议的目标利用率上限（考虑 NUMA 与超线程折算）。

    x86_64 开启超线程时，逻辑核数约为物理核数 2 倍，按逻辑核计的
    利用率会虚高；这里仅给出保守建议值，供文档与自检提示使用。
    """
    cores = int(cores if cores is not None else (os.cpu_count() or 1))
    if cores <= 8:
        return 90.0
    return 85.0


# ---------------------------------------------------------------- 硬件配置汇总
def _physical_cpu_summary():
    """返回 ``(sockets, physical_cores)``（Linux 读 /proc/cpuinfo，其他平台返回 0, 0）。"""
    pairs = set()
    sockets = set()
    phys = None
    for raw in _read_text("/proc/cpuinfo").splitlines():
        key, _, val = raw.partition(":")
        key = key.strip()
        if key == "processor":
            phys = None
        elif key == "physical id":
            phys = val.strip()
            sockets.add(phys)
        elif key == "core id" and phys is not None:
            pairs.add((phys, val.strip()))
    return len(sockets), len(pairs)


def _cpu_mhz(ci):
    """处理器主频（MHz）：优先取 cpuinfo 实测值，其次 cpufreq 的标称最大值。"""
    values = [v for v in (ci.get("mhz") or []) if v > 0]
    if values:
        return round(max(values), 0)
    for path in ("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq",
                 "/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq"):
        text = _read_first_line(path)
        if text.isdigit():
            return round(int(text) / 1000.0, 0)
    return 0.0


def disk_devices():
    """真实磁盘的容量与型号：``[{name, size_bytes, model, rotational}]``。"""
    out = []
    for name in list_disks():
        base = os.path.join("/sys/block", name)
        size_bytes = 0
        text = _read_first_line(os.path.join(base, "size"))
        if text.isdigit():
            size_bytes = int(text) * 512
        model = _read_first_line(os.path.join(base, "device", "model")).strip()
        if not model:
            model = _read_first_line(os.path.join(base, "device", "vendor")).strip()
        rotational = _read_first_line(os.path.join(base, "queue", "rotational"))
        out.append({
            "name": name,
            "size_bytes": size_bytes,
            "model": model,
            "rotational": rotational == "1",
        })
    return out


def volume_usage(paths):
    """指定路径所在文件系统的容量：``[{path, total_bytes, used_bytes, free_bytes}]``。"""
    import shutil

    out = []
    seen = set()
    for path in paths or []:
        if not path:
            continue
        probe = path
        while probe and not os.path.isdir(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        if not probe or probe in seen:
            continue
        seen.add(probe)
        try:
            usage = shutil.disk_usage(probe)
        except OSError:
            continue
        out.append({
            "path": path,
            "probe": probe,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        })
    return out


def uptime_seconds():
    text = _read_text("/proc/uptime").split()
    try:
        return int(float(text[0]))
    except (IndexError, ValueError):
        return 0


def hardware(paths=None, refresh=False):
    """服务器基本配置信息（FR-23）：处理器 / 内存 / 存储 / 网络带宽 / 操作系统。

    ``paths`` 为需要统计容量的目录（如数据目录、IO 测试目录）。结果缓存 60 秒，
    避免每次刷新页面都重新读取 sysfs。
    """
    global _HW_CACHE
    now = time.time()
    key = tuple(sorted(str(p) for p in (paths or []) if p))
    if not refresh and _HW_CACHE and _HW_CACHE[0] == key and (now - _HW_CACHE[1]) < 60:
        return dict(_HW_CACHE[2])

    from .collector import available_memory_mib, cpu_count, total_memory_mib

    ci = parse_cpuinfo(_read_text("/proc/cpuinfo"))
    vendor, model, profile = _identify(normalize_arch(platform.machine()), ci)
    sockets, physical = _physical_cpu_summary()
    logical = cpu_count()
    disks = disk_devices()
    nics = list_nics()
    volumes = volume_usage(list(key))

    info = {
        "hostname": "",
        "os": {
            "name": os_release(),
            "platform": platform.system(),
            "kernel": platform.release() or platform.version(),
            "arch": normalize_arch(platform.machine()),
            "machine": platform.machine(),
            "uptime_sec": uptime_seconds(),
            "python": platform.python_version(),
        },
        "cpu": {
            "model": model,
            "vendor": vendor,
            "profile": profile,
            "sockets": sockets,
            "physical_cores": physical,
            "logical_cores": logical,
            "mhz": _cpu_mhz(ci),
            "numa_nodes": len([n for n in numa_nodes() if n.get("cpus")]) or 1,
            "governor": cpu_governor(),
        },
        "memory": {
            "total_mib": round(total_memory_mib(), 1),
            "available_mib": round(available_memory_mib(), 1),
        },
        "storage": {
            "disks": disks,
            "total_bytes": sum(d["size_bytes"] for d in disks),
            "volumes": volumes,
        },
        "network": {
            "nics": nics,
            "total_mbps": round(sum(n.get("speed_mbps") or 0 for n in nics), 0),
            "count": len(nics),
        },
    }
    try:
        info["hostname"] = socket.gethostname()
    except OSError:
        info["hostname"] = ""
    _HW_CACHE = (key, now, dict(info))
    return dict(info)


#: 硬件配置缓存：(path 集合, 时间戳, 内容)
_HW_CACHE = None

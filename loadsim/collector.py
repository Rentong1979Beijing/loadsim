"""系统指标采集（FR-07 / NFR-01）：CPU、内存、磁盘 IO、网络 IO。

Linux 主路径读取 /proc；无 /proc 的平台（如开发机 Windows）提供降级实现，
仅返回可获得的指标，缺失项为 None，不会阻塞负载与控制逻辑。
"""

import os
import platform
import threading
import time

from .logutil import get_logger

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") and os.name == "posix" else 4096


def cpu_count():
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def total_memory_mib():
    try:
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return _win_total_memory_mib() or 0.0


def available_memory_mib():
    try:
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    try:
        with open("/proc/meminfo", "r") as fh:
            free = buffers = cached = 0
            for line in fh:
                if line.startswith("MemFree:"):
                    free = int(line.split()[1])
                elif line.startswith("Buffers:"):
                    buffers = int(line.split()[1])
                elif line.startswith("Cached:"):
                    cached = int(line.split()[1])
            if free:
                return (free + buffers + cached) / 1024.0
    except OSError:
        pass
    return _win_avail_memory_mib() or 0.0


def _read_proc_stat():
    total = idle = 0
    per_cpu = {}
    try:
        with open("/proc/stat", "r") as fh:
            for line in fh:
                if not line.startswith("cpu"):
                    continue
                parts = line.split()
                name = parts[0]
                values = [int(x) for x in parts[1:]]
                if len(values) < 4:
                    continue
                busy = values[0] + values[1] + values[2] + values[6] + values[7] if len(values) >= 8 else sum(values[:3])
                idle_v = values[3] + (values[4] if len(values) > 4 else 0)
                if name == "cpu":
                    total, idle = busy + idle_v, idle_v
                else:
                    per_cpu[name] = (busy, idle_v)
    except OSError:
        return None
    return {"total": total, "idle": idle, "per_cpu": per_cpu}


def _read_diskstats():
    """逐设备读取磁盘 IO 累计量，返回 {设备名: {read_bytes, write_bytes, io_ticks_ms}}。"""
    disks = {}
    try:
        with open("/proc/diskstats", "r") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 14:
                    continue
                name = parts[2]
                if any(name.startswith(p) for p in ("loop", "ram", "sr", "dm-", "md")):
                    continue
                # 跳过分区：sda1 / vda1 等字母名后直接跟数字；nvme0n1p1 / mmcblk0p1
                # 含 'p' 后接数字。保留整盘 nvme0n1 / mmcblk0，避免重复计数。
                if name[-1].isdigit():
                    if name.startswith(("nvme", "mmcblk")):
                        if "p" in name:
                            continue
                    else:
                        continue  # 分区
                try:
                    disks[name] = {
                        "read_bytes": int(parts[5]) * 512,
                        "write_bytes": int(parts[9]) * 512,
                        "io_ticks_ms": int(parts[12]),
                    }
                except (IndexError, ValueError):
                    continue
    except OSError:
        return None
    return disks


def _read_netdev():
    """逐接口读取网络累计字节，返回 {接口名: {rx_bytes, tx_bytes}}。"""
    nics = {}
    try:
        with open("/proc/net/dev", "r") as fh:
            for idx, line in enumerate(fh):
                if idx < 2:
                    continue
                name, rest = line.split(":", 1)
                name = name.strip()
                if name == "lo":
                    continue
                parts = rest.split()
                try:
                    nics[name] = {"rx_bytes": int(parts[0]), "tx_bytes": int(parts[8])}
                except (IndexError, ValueError):
                    continue
    except (OSError, IndexError, ValueError):
        return None
    return nics


def _win_total_memory_mib():
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat.ullTotalPhys / 1048576.0
    except Exception:
        return None
    return None


def _win_avail_memory_mib():
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat.ullAvailPhys / 1048576.0
    except Exception:
        return None
    return None


def _win_cpu_times():
    try:
        import ctypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            def val(ft):
                return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

            i, k, u = val(idle), val(kernel), val(user)
            return {"idle": i, "total": k + u}
    except Exception:
        return None
    return None


def _win_per_cpu_times():
    """Windows 逐核 CPU 时间（NtQuerySystemInformation），用于开发/自检环境的逐核利用率。

    返回 [{"idle": int, "busy": int}, ...]（按逻辑处理器顺序）；失败返回 None。
    KernelTime 在该信息类中包含 idle 时间，故 busy = (Kernel - Idle) + User。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _SPPI(ctypes.Structure):
            _fields_ = [("IdleTime", ctypes.c_longlong),
                        ("KernelTime", ctypes.c_longlong),
                        ("UserTime", ctypes.c_longlong)]

        count = os.cpu_count() or 1
        buf = (_SPPI * count)()
        ret = ctypes.windll.ntdll.NtQuerySystemInformation(
            8, ctypes.byref(buf), ctypes.sizeof(buf), None)  # 8 = SystemProcessorPerformanceInformation
        if ret != 0:
            return None
        out = []
        for i in range(count):
            idle = buf[i].IdleTime
            kernel = buf[i].KernelTime
            user = buf[i].UserTime
            out.append({"idle": idle, "busy": (kernel - idle) + user})
        return out
    except Exception:
        return None


def process_rss_mib(pid):
    """进程常驻内存（MiB）。Linux 读 /proc/<pid>/statm，Windows 走 psapi 回退。"""
    try:
        with open("/proc/%d/statm" % pid, "r") as fh:
            parts = fh.read().split()
        return int(parts[1]) * PAGE_SIZE / 1048576.0
    except (OSError, IndexError, ValueError):
        pass
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            handle = kernel32.OpenProcess(0x1000 | 0x0010, False, int(pid))  # QUERY_LIMITED_INFORMATION|VM_READ
            if not handle:
                return 0.0
            try:
                counters = PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
                if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    return counters.WorkingSetSize / 1048576.0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return 0.0
    return 0.0


def cpu_freq_read():
    """逐核实时主频（含数据源、标称与"是否为恒定值"判定），见 ``loadsim.cpufreq``。"""
    from .cpufreq import reader

    try:
        return reader().read()
    except Exception as exc:                                # noqa: BLE001
        get_logger("loadsim.collector").debug("读取 CPU 主频失败：%s", exc)
        return {"cores": [], "source": "none", "source_label": "不可用",
                "nominal": None, "base": None, "frozen": False,
                "note": "读取 CPU 主频失败：%s" % exc}


def cpu_mhz_per_core():
    """逐核当前运行主频（MHz）；读不到返回 None，调用方应跳过入库。"""
    values = cpu_freq_read().get("cores") or []
    return values or None


def _proc_stat_table():
    """扫描 /proc/<pid>/stat，返回 ``{pid: {"ppid", "ticks", "rss_mib", "io_bytes"}}``。

    只读每个进程的 stat（一个小文件），用于建立进程父子关系与 CPU 时间片：
      * ticks   = utime + stime（时间片，单位 1/CLK_TCK 秒）
      * rss_mib = stat 里的 RSS（页数换算），够用于“谁在用内存”的粗分
    精确的 PSS 与真实落盘量由 :func:`_fill_tree_extras` 只对负载进程树补读——
    机器上动辄上千个进程，逐进程读 smaps_rollup 与 io 会让采集本身变成可观的 CPU 开销，
    而只有本软件的进程树才需要这两个精度。
    """
    table = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    page_mib = PAGE_SIZE / 1048576.0
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open("/proc/%d/stat" % pid, "rb") as fh:
                raw = fh.read().decode("utf-8", "replace")
        except (OSError, ValueError):
            continue
        cut = raw.rfind(")")
        if cut < 0:
            continue
        fields = raw[cut + 2:].split()
        if len(fields) < 22:
            continue
        try:
            ppid = int(fields[1])
            ticks = int(fields[11]) + int(fields[12])
            rss_pages = int(fields[21])
        except (IndexError, ValueError):
            continue
        table[pid] = {"ppid": ppid, "ticks": ticks,
                      "rss_mib": rss_pages * page_mib, "io_bytes": 0}
    return table


def _fill_tree_extras(table, pids):
    """给负载进程树补读 PSS（更准的内存）与 /proc/<pid>/io（真正落到块设备的读写量）。

    读不到就沿用 stat 里的 RSS / 0，不抛异常。
    """
    for pid in pids:
        info = table.get(pid)
        if info is None:
            continue
        try:
            with open("/proc/%d/smaps_rollup" % pid, "r") as fh:
                for line in fh:
                    if line.startswith("Pss:"):
                        info["rss_mib"] = int(line.split()[1]) / 1024.0
                        break
        except (OSError, ValueError, IndexError):
            pass
        total = 0
        try:
            with open("/proc/%d/io" % pid, "r") as fh:
                for line in fh:
                    if line.startswith("read_bytes:"):
                        total += int(line.split()[1])
                    elif line.startswith("write_bytes:"):
                        total += int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        info["io_bytes"] = total
    return table


def proc_tree(root_pid, table=None):
    """返回 ``root_pid`` 及其全部后代进程的 pid 集合（负载进程树）。"""
    table = _proc_stat_table() if table is None else table
    if root_pid not in table:
        return set()
    children = {}
    for pid, info in table.items():
        children.setdefault(info["ppid"], []).append(pid)
    out = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        if pid in out:
            continue
        out.add(pid)
        stack.extend(children.get(pid) or [])
    return out


class SelfUsage(object):
    """本测试软件（含全部工作进程）的资源占用归因。

    用进程树在两次采样之间的增量计算，得到“模拟负载自己用掉多少”，
    剩下的部分即“其他程序用掉多少”。这样概览页就能把两类占用分开列出，
    避免把宿主机抢占、其他业务程序混在一条 CPU 曲线里看不清责任。
    """

    def __init__(self):
        self.pid = os.getpid()
        self.log = get_logger()
        self._last = None          # (mono, ticks, io_bytes)
        self._last_tree = []

    def sample(self, now=None):
        now = time.monotonic() if now is None else now
        table = _proc_stat_table()
        pids = proc_tree(self.pid, table)
        _fill_tree_extras(table, pids)
        self._last_tree = sorted(pids)
        ticks = sum(table[p]["ticks"] for p in pids if p in table)
        rss = sum(table[p]["rss_mib"] for p in pids if p in table)
        io_bytes = sum(table[p]["io_bytes"] for p in pids if p in table)
        out = {
            "self_pids": len(pids),
            "self_cpu_ticks": None,
            "self_mem_mib": round(rss, 1),
            "self_io_mbps": None,
        }
        prev = self._last
        self._last = (now, ticks, io_bytes)
        if prev:
            dt = max(1e-6, now - prev[0])
            d_ticks = max(0, ticks - prev[1])
            d_io = max(0, io_bytes - prev[2])
            clk = 100.0
            try:
                clk = float(os.sysconf("SC_CLK_TCK"))
            except (AttributeError, ValueError, OSError):
                pass
            out["self_cpu_seconds"] = round(d_ticks / clk, 3)
            out["self_cpu_ticks"] = d_ticks
            out["self_io_mbps"] = round(d_io / 1048576.0 / dt, 3)
        return out


def cpu_nominal_mhz():
    """标称（最高）主频，用于主频曲线归一化；取不到返回 None。"""
    from .cpufreq import reader

    try:
        return reader().nominal
    except Exception:                                       # noqa: BLE001
        return None


class SystemCollector(object):
    """按采样周期输出系统级指标；CPU 使用率基于相邻两次采样的差值计算。

    除系统整体指标外，还逐资源（每核 / 每块磁盘 / 每块网卡）采集，供“发现并使用
    全部资源”的实时曲线与负载均衡使用。
    """

    def __init__(self):
        self.log = get_logger()
        self._lock = threading.Lock()
        self._last_cpu = _read_proc_stat()
        self._last_win = _win_cpu_times()
        self._last_win_per = _win_per_cpu_times()
        self._last_disk = _read_diskstats()
        self._last_net = _read_netdev()
        self._last_ts = time.monotonic()
        #: 本软件自身（含工作进程）的资源归因；与全机指标一起采样
        self._self = SelfUsage()
        self.cores = cpu_count()
        self.platform = platform.system()
        #: 标称主频（MHz），主频曲线归一化用；只探测一次
        self.nominal_mhz = cpu_nominal_mhz()
        self.partial = self._last_cpu is None and self._last_win is None
        if self.partial:
            self.log.warning("当前平台无法读取 /proc，CPU 指标不可用（仅用于开发和自检）")

    def sample(self):
        now = time.monotonic()
        dt = max(1e-6, now - self._last_ts)
        out = {
            "ts_unix": time.time(),
            "cpu_percent": None,
            "per_cpu_percent": None,
            "mem_used_mib": None,
            "mem_total_mib": total_memory_mib(),
            "mem_available_mib": available_memory_mib(),
            "disk_read_mbps": None,
            "disk_write_mbps": None,
            "disk_util_percent": None,
            "disks": None,           # 逐磁盘：[{name, read_mbps, write_mbps, util_percent}]
            "net_rx_mbps": None,
            "net_tx_mbps": None,
            "nics": None,            # 逐网卡：[{name, rx_mbps, tx_mbps}]
            "load1": None,
            "cores": self.cores,
            # CPU 主频：整体均值为连续指标（入库平滑），逐核序列按 5 秒抽样另存；
            # source / frozen 用于在页面上区分"实测值"与"内核上报的恒定值"
            "cpu_mhz": None,
            "per_core_mhz": None,
            "cpu_mhz_nominal": None,
            "cpu_mhz_base": None,
            "cpu_mhz_source": None,
            "cpu_mhz_source_label": None,
            "cpu_mhz_frozen": False,
            "cpu_mhz_note": None,
            # ---- 资源占用归因：本软件模拟负载 / 其他程序（概览页分开列出）----
            "cpu_load_percent": None,      # 本软件进程树占全机 CPU 的百分比
            "cpu_other_percent": None,     # 全机已用 − 本软件 = 其他程序（含虚拟化抢占/IO 等待）
            "mem_load_mib": None,          # 本软件常驻内存
            "mem_other_mib": None,         # 全机已用内存 − 本软件
            "io_load_mbps": None,          # 本软件实际落盘读写
            "io_other_mbps": None,
            "net_load_mbps": None,         # 由运行时按各负载任务实测吞吐填充（进程级网络无法归属）
            "net_other_mbps": None,
            "load_pids": 0,                # 本软件进程树进程数
        }
        with self._lock:
            self._read_cpu(out)
            self._read_mhz(out)
        out["mem_used_mib"] = max(0.0, out["mem_total_mib"] - out["mem_available_mib"]) if out["mem_total_mib"] else None
        self._read_attribution(out)
        try:
            l1, l5, l15 = os.getloadavg()
            out["load1"] = l1
        except (AttributeError, OSError):
            pass

        disk = _read_diskstats()
        if disk and self._last_disk:
            total_read = total_write = total_ticks = 0
            per_disk = []
            for name, cur in disk.items():
                prev = self._last_disk.get(name)
                if prev:
                    read_mbps = max(0.0, (cur["read_bytes"] - prev["read_bytes"]) / 1048576.0 / dt)
                    write_mbps = max(0.0, (cur["write_bytes"] - prev["write_bytes"]) / 1048576.0 / dt)
                    util = max(0.0, min(100.0, (cur["io_ticks_ms"] - prev["io_ticks_ms"]) / (dt * 1000.0) * 100.0))
                    total_read += read_mbps
                    total_write += write_mbps
                    total_ticks += util
                    per_disk.append({"name": name, "read_mbps": round(read_mbps, 2),
                                    "write_mbps": round(write_mbps, 2), "util_percent": round(util, 1)})
            out["disk_read_mbps"] = round(total_read, 2)
            out["disk_write_mbps"] = round(total_write, 2)
            # 多磁盘整体利用率：取各盘利用率的均值为归一化整体利用率
            if per_disk:
                out["disk_util_percent"] = round(sum(d["util_percent"] for d in per_disk) / len(per_disk), 1)
            per_disk.sort(key=lambda d: d["name"])
            out["disks"] = per_disk
        if disk:
            self._last_disk = disk

        net = _read_netdev()
        if net and self._last_net:
            total_rx = total_tx = 0
            per_nic = []
            for name, cur in net.items():
                prev = self._last_net.get(name)
                if prev:
                    rx = max(0.0, (cur["rx_bytes"] - prev["rx_bytes"]) * 8 / 1e6 / dt)
                    tx = max(0.0, (cur["tx_bytes"] - prev["tx_bytes"]) * 8 / 1e6 / dt)
                    total_rx += rx
                    total_tx += tx
                    per_nic.append({"name": name, "rx_mbps": round(rx, 2), "tx_mbps": round(tx, 2)})
            out["net_rx_mbps"] = round(total_rx, 2)
            out["net_tx_mbps"] = round(total_tx, 2)
            per_nic.sort(key=lambda d: d["name"])
            out["nics"] = per_nic
        if net:
            self._last_net = net

        # 其他程序 = 全机口径 − 本软件口径（夹到 0，避免两次读取之间的抖动出现负数）
        if out["cpu_load_percent"] is not None and out["cpu_percent"] is not None:
            out["cpu_other_percent"] = round(max(0.0, out["cpu_percent"] - out["cpu_load_percent"]), 2)
        if out["mem_load_mib"] is not None and out["mem_used_mib"] is not None:
            out["mem_other_mib"] = round(max(0.0, out["mem_used_mib"] - out["mem_load_mib"]), 1)
        if out["io_load_mbps"] is not None:
            total_io = (out["disk_read_mbps"] or 0.0) + (out["disk_write_mbps"] or 0.0)
            out["io_other_mbps"] = round(max(0.0, total_io - out["io_load_mbps"]), 3)

        self._last_ts = now
        return out

    def _read_attribution(self, out):
        """采集“本测试软件自身”的 CPU / 内存 / 磁盘 IO 增量，并折算成全机百分比。

        CPU 用本软件进程树的 CPU 时间片增量 ÷ 同期 /proc/stat 的总时间片增量，
        与 ``cpu_percent`` 完全同口径，两者相减即为“其他程序 + 抢占 + IO 等待”。
        """
        usage = self._self.sample()
        out["load_pids"] = usage.get("self_pids") or 0
        out["mem_load_mib"] = usage.get("self_mem_mib")
        out["io_load_mbps"] = usage.get("self_io_mbps")
        ticks = usage.get("self_cpu_ticks")
        total = out.get("_cpu_total_ticks")
        if ticks is not None and total:
            out["cpu_load_percent"] = round(
                max(0.0, min(100.0 * self.cores, ticks * 100.0 / float(total))), 2)
        out.pop("_cpu_total_ticks", None)

    def _read_mhz(self, out):
        """采集 CPU 运行主频：逐核序列 + 整体均值 + 数据来源。

        数据来源见 :mod:`loadsim.cpufreq`：优先 MSR 的 APERF/MPERF 实测值，
        其次是调频驱动上报值，最后才是 kernel cpuinfo。读不到时不下发数值，
        由页面显示"该机未提供实时主频"而不是画一条标称值的直线。
        """
        info = cpu_freq_read()
        out["cpu_mhz_source"] = info.get("source")
        out["cpu_mhz_source_label"] = info.get("source_label")
        out["cpu_mhz_nominal"] = info.get("nominal") or self.nominal_mhz
        out["cpu_mhz_base"] = info.get("base")
        out["cpu_mhz_frozen"] = bool(info.get("frozen"))
        out["cpu_mhz_note"] = info.get("note")
        vals = info.get("cores") or []
        known = [v for v in vals if v is not None]
        if not known:
            return False
        out["per_core_mhz"] = vals
        out["cpu_mhz"] = round(sum(known) / len(known), 1)
        return True

    def _read_cpu(self, out):
        stat = _read_proc_stat()
        if stat and self._last_cpu:
            total_delta = stat["total"] - self._last_cpu["total"]
            idle_delta = stat["idle"] - self._last_cpu["idle"]
            if total_delta > 0:
                out["cpu_percent"] = max(0.0, min(100.0, (1.0 - idle_delta / float(total_delta)) * 100.0))
                # 供“本软件 / 其他程序”归因使用：同一口径的时间片总量
                out["_cpu_total_ticks"] = total_delta
                # 逐核利用率；缺失/新增核以 None 占位
                last_per = self._last_cpu["per_cpu"]
                per = []
                for name in sorted(stat["per_cpu"].keys(), key=lambda n: int(n[3:]) if (n[3:].isdigit()) else 0):
                    cur_b, cur_i = stat["per_cpu"][name]
                    prev = last_per.get(name)
                    if prev:
                        t = cur_b + cur_i - (prev[0] + prev[1])
                        i = cur_i - prev[1]
                        if t > 0:
                            per.append(round(max(0.0, min(100.0, (1.0 - i / float(t)) * 100.0)), 1))
                        else:
                            per.append(None)
                    else:
                        per.append(None)
                out["per_cpu_percent"] = per
            self._last_cpu = stat
            return True
        if stat:
            self._last_cpu = stat
            return False
        win = _win_cpu_times()
        if win and self._last_win:
            total_delta = win["total"] - self._last_win["total"]
            idle_delta = win["idle"] - self._last_win["idle"]
            if total_delta > 0:
                out["cpu_percent"] = max(0.0, min(100.0, (1.0 - idle_delta / float(total_delta)) * 100.0))
            # 逐核利用率（Windows 开发/自检环境，尽力而为）
            per = _win_per_cpu_times()
            last_per = self._last_win_per
            if per and last_per and len(per) == len(last_per):
                vals = []
                for cur, prev in zip(per, last_per):
                    busy_d = cur["busy"] - prev["busy"]
                    idle_d = cur["idle"] - prev["idle"]
                    t = busy_d + idle_d
                    vals.append(round(max(0.0, min(100.0, (1.0 - idle_d / float(t)) * 100.0)), 1) if t > 0 else None)
                out["per_cpu_percent"] = vals
            self._last_win_per = per
            self._last_win = win
            return True
        if win:
            self._last_win = win
            self._last_win_per = _win_per_cpu_times()
        return False


def capability_probe():
    """自检用：探测指标采集能力与平台画像。"""
    from .hostinfo import (detect, list_disks as hostinfo_list_disks,
                           list_nics as hostinfo_list_nics, mount_points as hostinfo_mount_points)

    host = detect()
    caps = {
        "platform": platform.system(),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "arch": host["arch"],
        "arch_family": host["arch_family"],
        "arch_supported": host["supported"],
        "vendor": host["vendor"],
        "host_model": host["model"],
        "profile": host["profile"],
        "layout": host["layout"],
        "numa_nodes": host["numa_nodes"],
        "numa": host["numa"],
        "page_size": host["page_size"],
        "align_bytes": host["align_bytes"],
        "transparent_hugepage": host["transparent_hugepage"],
        "governor": host["governor"],
        "hugepages": host["hugepages"],
        "os": host["os"],
        "cores": cpu_count(),
        "disks": hostinfo_list_disks(),
        "disk_mounts": hostinfo_mount_points(),
        "nics": hostinfo_list_nics(),
        "mem_total_mib": round(total_memory_mib(), 1),
        "proc_stat": _read_proc_stat() is not None,
        "proc_diskstats": _read_diskstats() is not None,
        "proc_netdev": _read_netdev() is not None,
        "cpu_affinity": hasattr(os, "sched_setaffinity"),
        "o_direct": hasattr(os, "O_DIRECT"),
        "python": platform.python_version(),
    }
    return caps

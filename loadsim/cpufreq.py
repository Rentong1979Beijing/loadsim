# -*- coding: utf-8 -*-
"""CPU 运行主频探测：分清"真实频率"与"内核上报的常数"。

背景：``/proc/cpuinfo`` 里的 ``cpu MHz`` 只有在调频驱动（intel_pstate /
acpi-cpufreq）接管之后，才是随负载变化的瞬时值。服务器上常见三种情况会让它
变成一条直线：

* BIOS 关闭了 SpeedStep / 没加载调频驱动，内核只上报开机标定值；
* 调频策略是 performance，频率被钉死在最高档；
* 跑在虚拟机里，vCPU 频率由宿主播报，guest 看不到真实时钟。

这三种情况下画出来的 2400 MHz / 3400 MHz 都不是实时频率。

真正的实时频率只有一个可靠来源：MSR 的 IA32_APERF / IA32_MPERF 增量比。
APERF 跟着核心实际时钟累加，MPERF 跟着恒定参考时钟累加，
``(ΔAPERF / ΔMPERF) × 基准主频`` 就是该区间内核心实际跑过的平均频率
（含睿频、降频与频率抖动）。数据源按可信度排序如下：

==========  ===========================================================  ==============
来源        读取位置                                                     说明
==========  ===========================================================  ==============
``aperf``   ``/dev/cpu/<n>/msr`` 偏移 0xE7 / 0xE8                        实测，需 root
``cpufreq`` ``/sys/devices/system/cpu/cpu<n>/cpufreq/scaling_cur_freq``  驱动上报档位
``cpuinfo`` ``/proc/cpuinfo`` 的 ``cpu MHz``                             无驱动时恒定
==========  ===========================================================  ==============

读不到就返回空列表，让上层不画曲线——宁可空着，也不画一条冒充实时值的直线。
"""

import os
import re
import struct
import threading
import time

from .logutil import get_logger

#: MSR 编号（Intel / AMD 同）：MPERF 为恒定参考时钟计数，APERF 为实际时钟计数
MSR_MPERF = 0xE7
MSR_APERF = 0xE8

SOURCE_APERF = "aperf"
SOURCE_CPUFREQ = "cpufreq"
SOURCE_CPUINFO = "cpuinfo"
SOURCE_NONE = "none"

SOURCE_LABELS = {
    SOURCE_APERF: "MSR 实测（APERF/MPERF）",
    SOURCE_CPUFREQ: "调频驱动上报（scaling_cur_freq）",
    SOURCE_CPUINFO: "内核 cpuinfo（无调频驱动时恒定）",
    SOURCE_NONE: "不可用",
}

#: 归一化用的"标称主频"兜底：型号名里的 ``@ 2.10GHz`` 是基准主频
_MODEL_GHZ = re.compile(r"@\s*([0-9]+(?:\.[0-9]+)?)\s*GHz", re.IGNORECASE)
_MODEL_MHZ = re.compile(r"@\s*([0-9]+(?:\.[0-9]+)?)\s*MHz", re.IGNORECASE)

#: 权限问题交给运维照着做的修复提示（页面、体检、日志共用一段话）
MSR_FIX_HINT = ("服务账号读 /dev/cpu/*/msr 需要两项：设备归 msr 组且组可读（udev 规则），"
                "进程带 CAP_SYS_RAWIO（systemd 的 AmbientCapabilities）。"
                "执行 /usr/share/doc/loadsim/setup_msr_access.sh 后 systemctl restart loadsimd")


def _msr_error_text(exc, path):
    """把 open() 的失败原因翻译成能直接照着修的一句话。"""
    import errno

    if isinstance(exc, FileNotFoundError):
        return "未找到 %s（内核未加载 msr 模块，执行 modprobe msr 并写入 /etc/modules-load.d）" % path
    if isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (errno.EPERM, errno.EACCES):
        if getattr(exc, "errno", None) == errno.EPERM:
            return "读 %s 被内核拒绝（缺少 CAP_SYS_RAWIO）" % path
        return "读 %s 权限不足（设备不在 msr 组或组不可读）" % path
    return "读 %s 失败（%s）" % (path, exc)


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    except (OSError, ValueError):
        return None


def _read_float(path, scale=1.0):
    text = _read_text(path)
    if text is None:
        return None
    try:
        return round(float(text.strip()) / scale, 1)
    except ValueError:
        return None


def parse_cpuinfo_mhz(text):
    """从 ``/proc/cpuinfo`` 文本解析逐核 ``cpu MHz``（顺序与逻辑核一致）。"""
    values = []
    for line in str(text or "").splitlines():
        if line.startswith("cpu MHz"):
            part = line.split(":", 1)[1] if ":" in line else ""
            try:
                values.append(round(float(part.strip()), 1))
            except ValueError:
                values.append(None)
    return values


def parse_model_base_mhz(text):
    """从 ``model name`` 里解析基准主频（``@ 2.10GHz``），解析不到返回 None。"""
    for line in str(text or "").splitlines():
        if not line.lower().startswith("model name"):
            continue
        hit = _MODEL_GHZ.search(line)
        if hit:
            return round(float(hit.group(1)) * 1000.0, 1)
        hit = _MODEL_MHZ.search(line)
        if hit:
            return round(float(hit.group(1)), 1)
    return None


class CpuFreqReader(object):
    """逐核主频读取器（进程内单例使用）。

    ``root`` 可指向一个仿真的目录树（单元测试用），默认是 ``/``。
    """

    def __init__(self, root="/", logger=None, msr_autoload=True, static_samples=20):
        self.root = root or "/"
        self._log = logger or get_logger("loadsim.freq")
        self.msr_autoload = bool(msr_autoload)
        #: 连续多少次采样完全不变才判定为"数据源恒定"（1 秒一次即 20 秒）
        self.static_samples = max(2, int(static_samples))
        self.cores = []
        self.nominal = None      # 最高主频：归一化基准
        self.base = None         # 基准主频：APERF 折算基准
        self.driver = False      # 是否存在 cpufreq 目录
        self.governor = None
        self.source = SOURCE_NONE
        self.note = ""
        self._msr = {}
        self._prev = None
        self._static = 0
        self._last_sig = None
        self._autoload_tried = False
        #: 最近一次打开 /dev/cpu/N/msr 失败的原因（权限/未加载模块），供页面与体检提示
        self._msr_error = None
        #: 上次尝试重新探测 MSR 的时间（权限配好后自动升级到实测，不必重启服务）
        self._msr_retry_ts = 0.0
        #: 采样线程（每秒一次）与页面请求（/api/v1/system 自检）可能同时进来，
        #: 同一批 fd 的 seek/read 与增量基线必须串行，否则会算出离谱的比值
        self._lock = threading.RLock()
        self.refresh()

    # ---------------------------------------------------------------- 路径
    def _p(self, *parts):
        return os.path.join(self.root, *parts)

    @property
    def real_root(self):
        return os.path.abspath(self.root) == os.path.abspath(os.sep)

    # ---------------------------------------------------------------- 探测
    def refresh(self):
        """重新探测硬件与数据源（首次构造、以及驱动状态变化时调用）。"""
        with self._lock:
            self._refresh_locked()

    def _refresh_locked(self):
        self.cores = self._list_cores()
        self.nominal = self._max_mhz()
        self.base = self._base_mhz()
        cpu0 = self._p("sys", "devices", "system", "cpu", "cpu0", "cpufreq")
        self.driver = os.path.isdir(cpu0)
        self.governor = _read_text(os.path.join(cpu0, "scaling_governor"))
        self.governor = self.governor.strip() if self.governor else None
        self._pick_source()

    def _list_cores(self):
        base = self._p("sys", "devices", "system", "cpu")
        try:
            names = [n for n in os.listdir(base) if n.startswith("cpu") and n[3:].isdigit()]
        except OSError:
            names = []
        if names:
            return sorted(int(n[3:]) for n in names)
        # 没有 sysfs 时退回 cpuinfo 的处理器条目数
        count = len(parse_cpuinfo_mhz(_read_text(self._p("proc", "cpuinfo"))))
        return list(range(count))

    def _max_mhz(self):
        for name in ("cpuinfo_max_freq", "scaling_max_freq"):
            value = _read_float(self._p("sys", "devices", "system", "cpu", "cpu0", "cpufreq", name), 1000.0)
            if value:
                return value
        return None

    def _base_mhz(self):
        value = _read_float(self._p("sys", "devices", "system", "cpu", "cpu0", "cpufreq",
                                    "base_frequency"), 1000.0)
        if value:
            return value
        return parse_model_base_mhz(_read_text(self._p("proc", "cpuinfo")))

    def _pick_source(self):
        if self._open_msr():
            self.source = SOURCE_APERF
            self.note = "按 APERF/MPERF 增量比实测（基准 %.0f MHz）" % (self.base or 0.0)
            return
        if self.cores and any(self._read_cpufreq()):
            self.source = SOURCE_CPUFREQ
            self.note = "调频驱动上报的当前档位"
            if self._msr_error:
                self.note += "；未能实测实时频率（%s）" % self._msr_error
            return
        if any(v for v in self._read_cpuinfo() if v):
            self.source = SOURCE_CPUINFO
            self.note = ("内核只提供 cpuinfo 的 cpu MHz，且本机未加载调频驱动"
                         "（或策略为 performance），该值可能长期等于标称主频")
            return
        self.source = SOURCE_NONE
        self.note = "无法读取 CPU 主频（非 Linux 或缺少 /proc、/sys）"

    # ---------------------------------------------------------------- MSR
    def _open_msr(self):
        if not self.cores or not self.base:
            return False
        opened = 0
        for idx in self.cores:
            if self._msr_fd(idx) is not None:
                opened += 1
        if opened:
            return True
        if self.msr_autoload and self.real_root and not self._autoload_tried:
            self._autoload_tried = True
            if self._modprobe_msr():
                for idx in self.cores:
                    if self._msr_fd(idx) is not None:
                        opened += 1
                if opened:
                    self._log.info("已加载 msr 模块，CPU 主频改用 APERF/MPERF 实测")
                    return True
        return False

    def _modprobe_msr(self):
        import subprocess

        try:
            subprocess.call(["modprobe", "msr"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10)
        except Exception:                                   # noqa: BLE001
            return False
        return True

    def _msr_fd(self, idx):
        fd = self._msr.get(idx)
        if fd is not None:
            return fd
        path = self._p("dev", "cpu", str(idx), "msr")
        try:
            fd = open(path, "rb", buffering=0)
        except OSError as exc:
            if self._msr_error is None:
                self._msr_error = _msr_error_text(exc, path)
            return None
        self._msr[idx] = fd
        self._msr_error = None
        return fd

    def _read_msr_pair(self, idx):
        fd = self._msr_fd(idx)
        if fd is None:
            return None
        try:
            fd.seek(MSR_MPERF)
            mperf = struct.unpack("<Q", fd.read(8))[0]
            fd.seek(MSR_APERF)
            aperf = struct.unpack("<Q", fd.read(8))[0]
        except (OSError, struct.error, ValueError):
            self._msr.pop(idx, None)
            try:
                fd.close()
            except OSError:
                pass
            return None
        return (aperf, mperf)

    def _msr_read(self):
        """返回逐核频率；首次调用用 20 ms 自测窗口立即给出一组值。"""
        pairs = {}
        for idx in self.cores:
            pair = self._read_msr_pair(idx)
            if pair:
                pairs[idx] = pair
        if not pairs:
            self._degrade_from_msr()
            return []
        if self._prev is None:
            time.sleep(0.02)
            deltas = {}
            for idx, (aperf0, mperf0) in pairs.items():
                cur = self._read_msr_pair(idx)
                if cur:
                    deltas[idx] = (cur[0] - aperf0, cur[1] - mperf0)
            self._prev = pairs
        else:
            deltas = {}
            for idx, (aperf, mperf) in pairs.items():
                prev = self._prev.get(idx)
                if not prev:
                    continue
                deltas[idx] = (aperf - prev[0], mperf - prev[1])
            self._prev = pairs
        values = []
        for idx in self.cores:
            delta = deltas.get(idx)
            if not delta or delta[1] <= 0 or delta[0] < 0:
                values.append(None)
                continue
            ratio = delta[0] / float(delta[1])
            if ratio <= 0.05 or ratio > 4.0:            # 计数器回绕或跨核异常
                values.append(None)
                continue
            values.append(round(self.base * ratio, 1))
        return values

    def _retry_msr(self):
        """权限配置好之后自动升级回实测源：现场配完 msr 权限不必重启服务。

        探测间隔 60 秒，打不开也不打日志噪声——只在成功后记一条 info。
        """
        if not self.real_root or not self.cores or not self.base:
            return False
        now = time.time()
        if now - self._msr_retry_ts < 60:
            return False
        self._msr_retry_ts = now
        self._msr_error = None
        if not self._open_msr():
            return False
        prev = self.source
        self.source = SOURCE_APERF
        self.note = "按 APERF/MPERF 增量比实测（基准 %.0f MHz）" % (self.base or 0.0)
        self._prev = None
        self._static = 0
        self._log.info("CPU 主频采集升级为 APERF/MPERF 实测（原来源：%s）", prev)
        return True

    def _degrade_from_msr(self):
        """MSR 突然读不通（驱动被卸载 / 权限变化）时降级到下一可用来源，别让曲线断掉。"""
        self._msr.clear()
        self._prev = None
        self._log.warning("MSR 主频读取失败，尝试降级到调频驱动 / cpuinfo")
        if any(self._read_cpufreq()):
            self.source = SOURCE_CPUFREQ
            self.note = "MSR 读取失败，已降级为调频驱动上报值"
        elif any(v for v in self._read_cpuinfo() if v):
            self.source = SOURCE_CPUINFO
            self.note = "MSR 读取失败，已降级为内核 cpuinfo（可能为标称值）"
        else:
            self.source = SOURCE_NONE
            self.note = "MSR 读取失败且无其它来源，主频曲线暂停"

    # ------------------------------------------------------------- 其它源
    def _read_cpufreq(self):
        values = []
        for idx in self.cores:
            base = self._p("sys", "devices", "system", "cpu", "cpu%d" % idx, "cpufreq")
            value = None
            for name in ("scaling_cur_freq", "cpuinfo_cur_freq"):
                value = _read_float(os.path.join(base, name), 1000.0)
                if value:
                    break
            values.append(value)
        return values

    def _read_cpuinfo(self):
        return parse_cpuinfo_mhz(_read_text(self._p("proc", "cpuinfo")))

    # ---------------------------------------------------------------- 对外
    def read(self):
        """读取一次逐核主频。

        返回 ``{"cores": [MHz|None], "source", "source_label", "nominal", "base",
        "driver", "governor", "frozen", "note"}``；``cores`` 为空表示本次读不到，
        调用方应跳过入库（不要用标称值冒充）。
        """
        with self._lock:
            if self.source != SOURCE_APERF:
                self._retry_msr()
            if self.source == SOURCE_APERF:
                values = self._msr_read()
            elif self.source == SOURCE_CPUFREQ:
                values = self._read_cpufreq()
            elif self.source == SOURCE_CPUINFO:
                values = self._read_cpuinfo()
            else:
                values = []
            frozen = self._track_freeze(values)
        note = self.note
        if frozen and values:
            known = [v for v in values if v is not None]
            mean = sum(known) / max(1, len(known))
            if self.source == SOURCE_APERF:
                note = ("APERF/MPERF 实测值已连续 %d 次完全相同（%.0f MHz）：频率确被钉在固定档位"
                        "（performance 策略 / BIOS 关闭节能），不是没测到" %
                        (self._static, mean))
            else:
                note = ("数据源「%s」已连续 %d 次上报恒定值 %.0f MHz——该值大概率是标称主频，"
                        "不是实时频率（本机未提供 MSR 实测通道）" %
                        (SOURCE_LABELS.get(self.source, self.source), self._static, mean))
        return {
            "cores": values,
            "source": self.source,
            "source_label": SOURCE_LABELS.get(self.source, self.source),
            "nominal": self.nominal,
            "base": self.base,
            "driver": self.driver,
            "governor": self.governor,
            "frozen": frozen,
            "note": note,
            #: 只在使用降级源时给出：MSR 为什么打不开（页面/体检据此提示怎么修）
            "msr_error": None if self.source == SOURCE_APERF else self._msr_error,
        }

    def _track_freeze(self, values):
        known = [v for v in values if v is not None]
        if not known:
            self._static = 0
            self._last_sig = None
            return False
        flat = (max(known) - min(known)) < 1.0
        sig = (round(min(known), 1), round(max(known), 1), len(known))
        if not flat:
            self._static = 0
            self._last_sig = None
            return False
        if sig == self._last_sig:
            self._static += 1
        else:
            self._static = 1
            self._last_sig = sig
        # 实测源偶尔会"恰好恒定"（频率确实被钉在满频），容错更久一些再报警
        need = self.static_samples * 3 if self.source == SOURCE_APERF else self.static_samples
        return self._static >= need

    def diagnostics(self):
        """自检信息（CLI / 页面提示用）：数据源、驱动、逐核当前值。"""
        info = self.read()
        info["core_count"] = len(self.cores)
        info["root"] = self.root
        info["msr_cores"] = len([1 for idx in self.cores if self._msr_fd(idx) is not None])
        if info["msr_cores"]:
            info["msr_error"] = None
        else:
            info["msr_error"] = self._msr_error
        info["fix_hint"] = MSR_FIX_HINT if info["msr_error"] else None
        return info

    def close(self):
        for fd in self._msr.values():
            try:
                fd.close()
            except OSError:
                pass
        self._msr.clear()


_READER = None
_READER_LOCK = threading.Lock()


def reader(refresh=False, msr_autoload=None):
    """进程内共享的读取器；``refresh=True`` 时重新探测数据源。"""
    global _READER
    with _READER_LOCK:
        if _READER is None:
            _READER = CpuFreqReader(msr_autoload=True if msr_autoload is None else msr_autoload)
        elif refresh:
            _READER.msr_autoload = True if msr_autoload is None else msr_autoload
            _READER.refresh()
        return _READER

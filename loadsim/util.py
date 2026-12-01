"""通用工具：时间、哈希、单位换算、路径安全。"""

import datetime
import hashlib
import json
import os
import time

UTC = datetime.timezone.utc
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_INDEX = {d: i for i, d in enumerate(DAYS)}
DAY_CN = {"Mon": "周一", "Tue": "周二", "Wed": "周三", "Thu": "周四",
          "Fri": "周五", "Sat": "周六", "Sun": "周日"}


def days_cn(days):
    """把 Mon..Sun 代码列表格式化为中文（周一/周二/...），用于界面与报告。"""
    return "/".join(DAY_CN.get(str(d), str(d)) for d in (days or []))


def mono():
    """单调时钟（秒），用于业务单元耗时，避免系统时间跳变影响（FR-09）。"""
    return time.monotonic()


def now_unix():
    return time.time()


def to_iso(ts):
    """unix 秒 -> ISO 8601 带时区（UTC）。"""
    dt = datetime.datetime.fromtimestamp(ts, UTC)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_iso():
    return to_iso(time.time())


def from_iso(text):
    if not text:
        raise ValueError("empty timestamp")
    s = text.strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # 兼容 datetime-local 简写（YYYY-MM-DDTHH:MM，缺秒）：fromisoformat 在 Python<3.11
    # 要求带秒，这里统一补秒，避免部署到旧版本 Python 时解析失败。
    if s.count(":") == 1:
        s = s + ":00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def has_tz_offset(text):
    """判断 ISO 时间字符串是否自带时区信息（Z 或 ±HH:MM / ±HHMM）。"""
    s = str(text or "").strip()
    if not s:
        return False
    if s[-1] in ("Z", "z"):
        return True
    if len(s) >= 6 and s[-6] in "+-" and s[-5:-3].isdigit() and s[-3] == ":" and s[-2:].isdigit():
        return True
    if len(s) >= 5 and s[-5] in "+-" and s[-4:-2].isdigit() and s[-2:].isdigit():
        return True
    return False


def from_iso_local(text, tz):
    """解析 ISO 时间字符串；不带时区信息时按给定 tz 的本地时间解释。

    Web 端 ``<input type="datetime-local">`` 提交的是“设备本地时间”，不含偏移量。
    如果直接按 UTC 解析，会出现固定时差（如东八区差 8 小时），导致生效时间段
    到点不触发。因此这里对无时区的时间串按设备/场景时区解释。
    """
    if not has_tz_offset(text):
        s = str(text or "").strip().replace(" ", "T")
        if s.count(":") == 1:
            s = s + ":00"
        try:
            dt = datetime.datetime.fromisoformat(s)
        except ValueError:
            return from_iso(text)
        if dt.tzinfo is not None:
            return dt.timestamp()
        return dt.replace(tzinfo=tz).timestamp()
    return from_iso(text)


def try_from_iso(text, default=None):
    try:
        return from_iso(text)
    except Exception:
        return default


def parse_clock(text, default=None):
    """"HH:MM" 或 "HH:MM:SS" -> (hour, minute, second)。"""
    if not text:
        return default
    parts = str(text).strip().split(":")
    if len(parts) < 2:
        raise ValueError("时间格式应为 HH:MM 或 HH:MM:SS: %r" % text)
    h, m = int(parts[0]), int(parts[1])
    s = int(parts[2]) if len(parts) > 2 else 0
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
        raise ValueError("时间超出范围: %r" % text)
    return (h, m, s)


def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text, length=32):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def config_hash(cfg):
    """配置快照哈希：去除易变字段后取规范 JSON 的 SHA256 前缀。"""
    stable = {k: v for k, v in cfg.items() if k not in ("created_at", "updated_at")}
    return sha256_text(canonical_json(stable), 32)


def human_bytes(num):
    n = float(num or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f PiB" % n


def safe_name(text, default="scenario"):
    keep = []
    for ch in str(text or ""):
        if ch.isalnum() or ch in "-_.":
            keep.append(ch)
        elif ch in " /\\":
            keep.append("-")
    name = "".join(keep).strip("-._")
    name = name.replace("..", ".")
    return name[:64] or default


def ensure_dir(path, mode=0o755):
    if not path:
        return
    os.makedirs(path, mode=mode, exist_ok=True)


def iso_compact(ts=None):
    dt = datetime.datetime.fromtimestamp(ts or time.time(), UTC)
    return dt.strftime("%Y%m%d%H%M%S")


def clamp(value, low, high):
    return low if value < low else (high if value > high else value)


def deep_get(d, path, default=None):
    cur = d
    for key in path:
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        else:
            return default
    return cur


def is_loopback(host):
    if not host:
        return True
    h = str(host).strip().lower()
    if h in ("localhost", "::1", "ip6-localhost"):
        return True
    return h.startswith("127.")


def local_hostname():
    import socket

    try:
        return socket.gethostname() or "localhost"
    except Exception:
        return "localhost"


def is_wildcard_host(host):
    return str(host or "").strip() in ("0.0.0.0", "::", "*", "")


def lan_ipv4_addresses():
    """返回本机可用于局域网访问的 IPv4 地址（去重，排除回环与链路本地）。"""
    import ipaddress
    import socket

    found = []

    def _add(addr):
        try:
            ip = ipaddress.ip_address(str(addr).split("%")[0])
        except ValueError:
            return
        if ip.version != 4 or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            return
        text = str(ip)
        if text not in found:
            found.append(text)

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            _add(info[4][0])
    except OSError:
        pass

    # 通过 UDP“连接”探测默认出口地址，不发送任何报文
    for probe in ("10.255.255.255", "192.168.255.255", "8.8.8.8"):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)
            sock.connect((probe, 1))
            _add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    # 容器 / 虚拟网桥地址排在物理网卡之后，仅作兜底
    def _rank(addr):
        return (1 if addr.startswith(("172.17.", "172.18.", "10.88.")) else 0, addr)

    return sorted(found, key=_rank)


def access_urls(host, port, scheme="http"):
    """根据监听地址生成浏览器访问地址列表（scheme 为 http / https）。"""
    prefix = "%s://" % (scheme or "http")
    if is_loopback(host):
        return ["%s127.0.0.1:%d/" % (prefix, int(port))]
    ips = lan_ipv4_addresses()
    if is_wildcard_host(host):
        urls = ["%s%s:%d/" % (prefix, ip, int(port)) for ip in ips]
        return urls or ["%s127.0.0.1:%d/" % (prefix, int(port))]
    return ["%s%s:%d/" % (prefix, host, int(port))]

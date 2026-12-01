"""业务单元固定量值定义（FR-09）。

负载采用**开环固定速率**注入：单位时间内投放的业务单元数量（个/秒）是硬指标，
与目标设备性能无关。设备强则排队少、响应快；设备弱则积压多、响应慢，甚至超时报错。
因此每个业务单元必须是一个**量值固定、可复核**的工作量：

- 计算型：一次计算 = 100 万次（1,000,000）混合整数 + 浮点运算，形式为模乘累加
  循环，并包含防止编译器优化的内存写回；计算量可按 ``shards`` 分片到多核并发执行
- 内存型：一次访存 = 对 100 MiB 连续内存块执行 8 次完整的顺序读写遍历
  （每遍先整块写一遍、再整块读一遍，共约 1.6 GiB 访存量，工作集仍为 100 MiB）
- IO  型：一次读写 = 40000 次 4 KiB 随机写操作（共 156 MiB）
- 网络型：一次收发 = 完成 2000 次完整的 HTTP GET 请求（每次 8 KiB 请求、32 KiB 响应，
  合计约 78 MiB），强制 Keep-Alive 复用连接；服务端按同样口径，每完整应答
  2000 次请求记为一个业务单元

四类业务单元的量值都经过标定，使单个单元在常见服务器上的完成耗时处于同一量级
（约 0.3 ~ 1.5 秒），这样“平均完成耗时”在不同业务类型之间可以直接横向比较。

负载量的调节方式统一为"每秒投放多少个业务单元"（见 ``RATE_UNIT``）：机器越快，
同样速率下排队越少、响应越短；机器越慢，积压越多、延迟越大。
"""

#: 业务单元名称
UNIT_WORD = {
    "compute": "一次计算",
    "memory": "一次访存",
    "io": "一次读写",
    "network": "一次收发",
}

#: 速率口径（界面与说明书共用）
RATE_UNIT = "个/秒"
RATE_LABEL = {
    "compute": "每秒投放的计算单元数",
    "memory": "每秒发起的遍历任务数",
    "io": "每秒下发的 IO 任务单元数",
    "network": "每秒发出的 HTTP 请求数",
}

#: 计算型：一个业务单元 = 100 万次模乘累加（整数、浮点混合）
COMPUTE_UNIT_OPS = 1000000

#: 内存型：工作集 100 MiB，8 次完整顺序读写遍历（约 1.6 GiB 访存量）
MEMORY_UNIT_BLOCK_BYTES = 100 * 1024 * 1024
MEMORY_UNIT_PASSES = 8
#: 一次遍历=写一遍+读一遍，业务单元按"读写合计"折算访存字节
MEMORY_UNIT_BYTES = MEMORY_UNIT_BLOCK_BYTES * MEMORY_UNIT_PASSES * 2

#: IO 型：40000 次 4 KiB 随机写（约 156 MiB）
IO_UNIT_OPS = 40000
IO_UNIT_BLOCK_BYTES = 4096
IO_UNIT_BYTES = IO_UNIT_OPS * IO_UNIT_BLOCK_BYTES

#: 网络型：2000 次完整 HTTP GET 请求（每次 8 KiB 请求、32 KiB 响应）
NET_UNIT_REQS = 2000
NET_REQUEST_BYTES = 8 * 1024
NET_RESPONSE_BYTES = 32 * 1024
NET_UNIT_BYTES = NET_REQUEST_BYTES + NET_RESPONSE_BYTES
#: 一个业务单元（NET_UNIT_REQS 次请求）的收发总字节数
NET_UNIT_TOTAL_BYTES = NET_UNIT_BYTES * NET_UNIT_REQS
#: 参考带宽（Mbps）：用于换算单个 HTTP 交互在千兆下的理论耗时
NET_UNIT_REF_MBPS = 1000.0

#: 各类型"每秒业务单元数"的配置字段名
RATE_FIELD = "unit_rate"

#: 速率输入框的最小值与步长（界面用）。四类业务统一按“业务单元/秒”填写整数，
#: 网络型的输入值乘以 NET_UNIT_REQS（2000）即为对应的 HTTP 请求速率。
RATE_MIN = {"compute": 1, "memory": 1, "io": 1, "network": 1}
RATE_STEP = {"compute": 1, "memory": 1, "io": 1, "network": 1}
#: 输入框数值相对 unit_rate 的倍数：四类均为 1（网络也直接填业务单元/秒）
RATE_SCALE = {"compute": 1, "memory": 1, "io": 1, "network": 1}
#: 输入框的显示单位
RATE_INPUT_UNIT = {"compute": "个/秒", "memory": "个/秒", "io": "个/秒", "network": "个/秒"}

#: 各类型配额配置字段名（供 config/runner 读取）
QUOTA_FIELD = {
    "compute": "unit_ops",
    "memory": "unit_bytes",
    "io": "unit_ops",
    "network": "unit_reqs",
}


def human_count(value):
    """把较大的次数格式化为便于阅读的中文数量（亿 / 万）。"""
    try:
        n = int(round(float(value or 0)))
    except (TypeError, ValueError):
        return "0"
    if n >= 100000000 and n % 100000000 == 0:
        return "%d 亿（%d 万）" % (n // 100000000, n // 10000)
    if n >= 100000000:
        return "%.2f 亿" % (n / 100000000.0)
    if n >= 10000 and n % 10000 == 0:
        return "%d 万" % (n // 10000)
    if n >= 10000:
        return "%.1f 万" % (n / 10000.0)
    return "{:,}".format(n)


def _trim(text):
    """去掉小数点后多余的 0：100.00 -> 100、1.50 -> 1.5。"""
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def human_bytes(value):
    """字节数格式化（GiB / MiB / KiB），整数不显示小数位。"""
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return "0 B"
    if abs(n) >= 1073741824:
        return _trim("%.2f" % (n / 1073741824.0)) + " GiB"
    if abs(n) >= 1048576:
        return _trim("%.2f" % (n / 1048576.0)) + " MiB"
    if abs(n) >= 1024:
        return _trim("%.1f" % (n / 1024.0)) + " KiB"
    return "%d B" % int(n)


def quota(load_type, work_unit=None):
    """返回该类型的固定配额 ``(target_ops, target_bytes)``。

    ``work_unit`` 中同名字段可覆盖默认配额（仅用于自动化测试与专项验证，
    生产场景保持默认值即得到上文定义的固定量值）。
    """
    work_unit = work_unit or {}
    try:
        if load_type == "compute":
            return int(work_unit.get("unit_ops") or COMPUTE_UNIT_OPS), 0
        if load_type == "memory":
            return 0, int(work_unit.get("unit_bytes") or MEMORY_UNIT_BYTES)
        if load_type == "io":
            return int(work_unit.get("unit_ops") or IO_UNIT_OPS), 0
        if load_type == "network":
            return int(work_unit.get("unit_reqs") or NET_UNIT_REQS), 0
    except (TypeError, ValueError):
        pass
    return 0, 0


def describe(load_type, work_unit=None, target=None):
    """业务单元量值的固定文案（界面与说明书共用同一份口径）。"""
    work_unit = work_unit or {}
    target = target or {}
    if load_type == "compute":
        ops, _ = quota("compute", work_unit)
        return ("%s = %s次模乘累加（整数 + 浮点混合，含防优化内存写回）"
                % (UNIT_WORD["compute"], human_count(ops)))
    if load_type == "memory":
        _, total_bytes = quota("memory", work_unit)
        block = MEMORY_UNIT_BLOCK_BYTES
        if total_bytes != MEMORY_UNIT_BYTES:
            block = max(4096, int(round(total_bytes / 2.0 / MEMORY_UNIT_PASSES)))
        return ("%s = 对 %s 连续内存块执行 %d 次完整顺序读写遍历（读写合计约 %s 访存量）"
                % (UNIT_WORD["memory"], human_bytes(block), MEMORY_UNIT_PASSES,
                   human_bytes(total_bytes)))
    if load_type == "io":
        ops, _ = quota("io", work_unit)
        block_kib = int(target.get("block_kib") or (IO_UNIT_BLOCK_BYTES // 1024))
        block_bytes = max(512, block_kib * 1024)
        return ("%s = %s次 %d KiB 随机写操作（共 %s）"
                % (UNIT_WORD["io"], human_count(ops), block_kib, human_bytes(ops * block_bytes)))
    if load_type == "network":
        req_b = int(target.get("request_bytes") or NET_REQUEST_BYTES)
        resp_b = int(target.get("response_bytes") or NET_RESPONSE_BYTES)
        role = str(target.get("role") or "client").lower()
        reqs, _ = quota("network", work_unit)
        total = reqs * (req_b + resp_b)
        if role == "server":
            return ("%s = 服务端完整应答 %d 次 HTTP GET 请求（每次请求 %s、响应 %s，"
                    "Keep-Alive 复用连接，合计约 %s）"
                    % (UNIT_WORD["network"], reqs, human_bytes(req_b), human_bytes(resp_b),
                       human_bytes(total)))
        return ("%s = 完成 %d 次完整的 HTTP GET 请求（每次请求 %s、响应 %s，"
                "Keep-Alive 复用连接，合计约 %s）"
                % (UNIT_WORD["network"], reqs, human_bytes(req_b), human_bytes(resp_b),
                   human_bytes(total)))
    return ""


def plan(load_type, work_unit=None, target=None):
    """业务单元计划：固定配额 + 量值文案（随任务快照下发给界面）。"""
    ops, total_bytes = quota(load_type, work_unit)
    return {
        "load_type": load_type,
        "word": UNIT_WORD.get(load_type, "一个业务单元"),
        "target_ops": ops,
        "target_bytes": total_bytes,
        "rate_unit": RATE_UNIT,
        "rate_label": RATE_LABEL.get(load_type, "每秒业务单元数"),
        "text": describe(load_type, work_unit, target),
    }

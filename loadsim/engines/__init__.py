"""负载引擎包：统一 Task 接口 + 四类实现。"""

from . import compute, io, memory, network  # noqa: F401

ENGINES = {
    "compute": compute,
    "memory": memory,
    "io": io,
    "network": network,
}

PRIMARY_METRIC = {
    "compute": "unit_rate",
    "memory": "unit_rate",
    "io": "unit_rate",
    "network": "unit_rate",
}

METRIC_UNITS = {
    "unit_rate": "个/秒",
    "cpu_percent": "%",
    "mem_mib": "MiB",
    "mem_bandwidth_mbps": "Mbps",
    "iops": "IOPS",
    "io_mbps": "Mbps",
    "net_mbps": "Mbps",
    "http_rps": "req/s",
    "unit_avg_us": "us",
    "latency_avg_ms": "ms",
    "latency_p50_ms": "ms",
    "latency_p90_ms": "ms",
    "latency_p99_ms": "ms",
    "latency_max_ms": "ms",
    "inflight": "个",
    "success_rate": "%",
    "error_rate": "%",
    "dropped": "个",
    "timeout": "个",
}

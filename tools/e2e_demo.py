"""端到端演示/验收脚本。

不依赖守护进程与 HTTP，直接在本进程创建运行、执行三类负载（计算/内存/IO）、
停止后导出 CSV / XLSX / DOCX，用于交付验收与报告样例生成。

用法（Linux 目标机建议用 sudo 或具备目录权限的账号）：
    python3 tools/e2e_demo.py --duration 45 --out ./samples
"""

import argparse
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, HERE)

from loadsim.collector import cpu_count, total_memory_mib  # noqa: E402
from loadsim.config import validate  # noqa: E402
from loadsim.engines.io import cleanup_files  # noqa: E402
from loadsim.exporters.service import ExportService  # noqa: E402
from loadsim.logutil import setup_logging  # noqa: E402
from loadsim.runtime import Runtime  # noqa: E402
from loadsim.store import Store  # noqa: E402


def build_scenario(work_dir, duration):
    cores = cpu_count()
    mem_total = total_memory_mib()
    mem_target = int(min(512, max(128, mem_total * 0.05)))
    io_dir = os.path.join(work_dir, "iotest")
    return validate({
        "scenario_id": "e2e-demo-001",
        "name": "端到端演示（计算+内存+IO）",
        "timezone": "Asia/Shanghai",
        "host_id": "demo-host",
        "sample_interval_sec": 1,
        "control_interval_sec": 5,
        "aggregate_interval_sec": 30,
        "safety": {"max_cpu_percent": 90},
        "schedule": {"mode": "always"},
        "tasks": [
            {
                "task_id": "cpu-demo",
                "type": "compute",
                "target": {"cpu_util_percent": 45, "mode": "mixed", "workers": cores},
                "work_unit": {"iterations": 200000},
                "control": {"period_sec": 5, "tolerance": 8, "settle_sec": 30},
            },
            {
                "task_id": "mem-demo",
                "type": "memory",
                "target": {"memory_mib": mem_target, "access_mode": "sequential",
                           "block_kib": 64, "read_write_ratio": "70:30",
                           "workers": 2},
                "safety": {"max_memory_mib": mem_target * 2},
            },
            {
                "task_id": "io-demo",
                "type": "io",
                "target": {"directory": io_dir, "block_kib": 4, "concurrency": 4,
                           "pattern": "random", "read_write_ratio": "70:30",
                           "direct_io": False, "target_iops": 800, "file_size_mib": 256},
                "work_unit": {"ops": 128},
            },
        ],
    })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=int, default=45, help="运行秒数")
    parser.add_argument("--out", default=os.path.join(HERE, "samples"), help="导出目录")
    parser.add_argument("--keep-data", action="store_true", help="保留临时数据库")
    args = parser.parse_args()

    work_dir = tempfile.mkdtemp(prefix="loadsim_e2e_")
    data_dir = os.path.join(work_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(args.out, exist_ok=True)
    setup_logging(os.path.join(work_dir, "logs"), "INFO", console=True)

    store = Store(os.path.join(data_dir, "loadsim.db"))
    base = {"data_dir": data_dir, "export_dir": args.out, "retention_days": 0,
            "export_max_rows": 1000000}
    exports = ExportService(store, base)
    exports.start()
    runtime = Runtime(store, base, export_service=exports)
    runtime.start()

    cfg = build_scenario(work_dir, args.duration)
    print("场景：%s  任务：%s" % (cfg["name"], ", ".join(t["task_id"] for t in cfg["tasks"])))
    for warn in cfg.get("warnings") or []:
        print("  ! %s" % warn)

    summary = runtime.create_run(cfg, note="端到端演示")
    run_id = summary["run_id"]
    print("运行已创建：%s（Ctrl+C 可提前结束）" % run_id)

    try:
        deadline = time.time() + args.duration
        while time.time() < deadline:
            time.sleep(5)
            detail = runtime.get_run_summary(run_id)
            parts = []
            for task in detail.get("tasks") or []:
                parts.append("%s %s→%s" % (task["task_id"], task.get("target_value"), task.get("actual_value")))
            print("  [%s] %s | %s" % (time.strftime("%H:%M:%S"), detail["status"], "  ".join(parts)))
    except KeyboardInterrupt:
        print("\n提前结束")
    finally:
        runtime.stop_run(run_id, actor="demo")

    units = store.count_work_units(run_id)
    print("\n业务单元记录：%d 条" % units)
    for task in store.get_tasks(run_id):
        actual = task.get("actual") or {}
        print("  %-10s 目标=%-8s 实际=%-8s 稳定=%s 错误码=%s" % (
            task["task_id"], actual.get("primary_target"), actual.get("primary_actual"),
            "是" if task.get("stable") else "否", task.get("error_code") or "-"))

    print("\n正在导出…")
    for fmt in ("csv", "xlsx", "docx"):
        exp = exports.submit(run_id, fmt, actor="demo")
        deadline = time.time() + 180
        while time.time() < deadline:
            row = store.get_export(exp["id"])
            if row["status"] in ("done", "failed"):
                print("  %-4s %-6s %s" % (fmt, row["status"], row.get("path") or row.get("message")))
                break
            time.sleep(0.5)

    runtime.shutdown(stop_runs=False)
    exports.shutdown()
    store.checkpoint()
    store.close()
    io_dir = os.path.join(work_dir, "iotest")
    if os.path.isdir(io_dir):
        cleanup_files(io_dir)
    if args.keep_data:
        print("\n临时数据保留在：%s" % work_dir)
    else:
        shutil.rmtree(work_dir, ignore_errors=True)
    print("导出目录：%s" % os.path.abspath(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())

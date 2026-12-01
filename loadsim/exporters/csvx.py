"""CSV 导出（FR-13）：UTF-8 with BOM，逗号分隔，首行为字段名，Excel 可直接打开。"""

import csv
import os

from ..analysis import METRIC_LABELS

WORK_UNIT_HEADER = ["单元序号", "任务ID", "开始时间", "结束时间", "耗时(s)", "是否成功", "字节数", "操作次数", "错误码"]
SAMPLE_HEADER = ["时间", "任务ID", "指标", "指标名称", "目标值", "实际值"]


def write_rows(path, header, rows):
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        for row in rows:
            writer.writerow(row)
    return path


def export_work_units(path, store, run_id, task_id=None, max_rows=None,
                      progress=None, should_stop=None):
    """把业务单元明细逐行写出。

    1.9.17 起改为键集（主键顺序）流式读取：3000 万行也只是一次顺序遍历，
    不再出现“越导越慢、任务永远跑不完”；支持行数上限、进度回调和随时停止。
    返回 (已写行数, 是否被停止)。
    """
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    written = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(WORK_UNIT_HEADER)
        for unit in store.iter_work_units(run_id, task_id, max_rows=max_rows,
                                          should_stop=should_stop):
            writer.writerow([
                unit["unit_id"], unit["task_id"] or "", unit["start_ts"], unit["end_ts"],
                "%.1f" % (float(unit["duration_us"] or 0) / 1000000.0),
                "是" if unit["success"] else "否",
                unit["bytes"], unit["ops"], unit["error_code"] or "",
            ])
            written += 1
            if progress is not None and written % 5000 == 0:
                progress(written)
    stopped = bool(should_stop and should_stop())
    if progress is not None:
        progress(written)
    return written, stopped


def export_samples(path, store, run_id, task_id=None):
    def rows():
        for sample in store.query_samples(run_id, task_id, limit=1000000):
            yield [
                sample["ts"], sample["task_id"] or "", sample["metric"],
                METRIC_LABELS.get(sample["metric"], sample["metric"]),
                sample["target_value"], sample["actual_value"],
            ]

    return write_rows(path, SAMPLE_HEADER, rows())

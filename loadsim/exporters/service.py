"""导出服务（FR-13）：异步执行 CSV / XLSX / DOCX / JSON，状态与错误入库。"""

import datetime
import json
import os
import shutil
import tempfile
import threading
import time
import traceback

from ..analysis import (CURVE_GROUPS, METRIC_LABELS, PERIOD_UNIT_BY_KEY, curve_report,
                       freq_latency_correlation, freq_series, freq_stats, periodic_stats,
                       report_segments, run_overview, segment_stats, series,
                       utilization_series)
from ..charts import line_chart, panel_chart, scatter_chart
from ..errors import ErrorCode, LoadsimError
from .. import reportcfg
from ..logutil import AuditLog, get_logger
from ..util import days_cn, from_iso, iso_compact, now_iso, safe_name, to_iso
from . import csvx
from .docx import Doc
from .xlsx import Workbook

MAX_EXPORT_UNITS = 1000000


def _clamp_int(value, low, high, default):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


class ExportService(object):
    def __init__(self, store, base_cfg, runtime=None):
        self.store = store
        self.base = base_cfg
        self.runtime = runtime
        self.log = get_logger()
        self.audit = AuditLog(store, self.log)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._last_progress = 0.0
        self._last_check = 0.0
        #: 报告（docx）与数据导出（csv/xlsx/json）分两条队列、各自可配并发度（1.10.0）。
        #: 现场两条需求撞在一起时最典型：一个人要出 5 分钟的 DOCX 报告，另一个人要导 XLSX 明细，
        #: 旧实现只有一个工作线程，导出必须等报告画完 55 张图——现在互不排队。
        export_cfg = dict((base_cfg or {}).get("export") or {})
        self.lanes = {
            "report": {"formats": ("docx",),
                       "workers": _clamp_int(export_cfg.get("report_workers"), 1, 4, 1)},
            "data": {"formats": ("csv", "xlsx", "json"),
                     "workers": _clamp_int(export_cfg.get("data_workers"), 1, 4, 1)},
        }
        self._threads = []
        self._claim_lock = threading.Lock()
        self._running = {}
        data_dir = (base_cfg or {}).get("data_dir") or "."
        #: 本单位的报告模版（封面字段、自定义文本块、默认章节与单位时间）
        self.template_path = os.path.join(data_dir, "report_template.json")

    # ---------------------------------------------------------------- 报告模版
    def template_config(self):
        """当前生效的报告模版：文件里的配置 + 默认值兜底。"""
        return reportcfg.load(self.template_path)

    def save_template(self, data):
        return reportcfg.save(self.template_path, data)

    def reset_template(self):
        clean = reportcfg.defaults()
        try:
            if os.path.exists(self.template_path):
                os.remove(self.template_path)
        except OSError:
            pass
        return clean

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        # 重启后先把上次没做完的“running”标成已中断（可按“继续”重跑），
        # 否则页面永远显示“执行中”，而工作线程其实早就不在了。
        try:
            stale = self.store.mark_stale_exports()
            if stale:
                self.log.warning("发现 %d 个上次未正常结束的导出任务，已标记为“已中断”，可在页面继续", stale)
        except Exception as exc:                                  # noqa: BLE001
            self.log.warning("清理未完成导出任务失败：%s", exc)
        self._threads = []
        for lane, conf in self.lanes.items():
            for idx in range(int(conf["workers"])):
                thread = threading.Thread(target=self._loop, args=(lane,),
                                          name="export-%s-%d" % (lane, idx), daemon=True)
                thread.start()
                self._threads.append(thread)
        self._thread = self._threads[0] if self._threads else None

    def shutdown(self):
        self._stop.set()
        self._wake.set()
        for thread in list(self._threads or []):
            if thread.is_alive():
                thread.join(timeout=5.0)

    # ---------------------------------------------------------------- 作业控制
    def submit(self, run_id, fmt, actor="user", options=None):
        fmt = str(fmt or "").lower()
        if fmt not in ("csv", "xlsx", "docx", "json"):
            raise LoadsimError(ErrorCode.BAD_REQUEST, "不支持的导出格式：%s" % fmt, field="format")
        run = self.store.get_run(run_id)
        if not run:
            raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id, field="run_id")
        payload = json.dumps({"actor": actor, "options": options or {}}, ensure_ascii=False)
        exp_id = self.store.add_export(run_id, fmt, None, status="pending", message="排队中")
        self.store.update_export(exp_id, payload=payload, stage="排队中", progress=0.0,
                                 cancel=0, heartbeat=time.time())
        self.audit.record("export_submit", run_id, {"export_id": exp_id, "format": fmt}, actor=actor)
        self.start()
        self._wake.set()
        return self.store.get_export(exp_id)

    def resume(self, exp_id, actor="user"):
        """继续执行（pending / failed / interrupted / stopped 均可）。"""
        exp = self.store.get_export(exp_id)
        if not exp:
            raise LoadsimError(ErrorCode.EXPORT_NOT_FOUND, "导出任务不存在：%s" % exp_id)
        if exp.get("status") in ("pending", "running"):
            return exp
        self.store.update_export(exp_id, status="pending", stage="排队中", progress=0.0,
                                 cancel=0, message=None, error_code=None, finished_at=None)
        self.audit.record("export_resume", exp.get("run_id"),
                          {"export_id": exp_id, "format": exp.get("format")}, actor=actor)
        self.start()
        self._wake.set()
        return self.store.get_export(exp_id)

    def cancel(self, exp_id, actor="user"):
        """停止：排队中的直接置为已停止，运行中的置取消标记由工作线程收尾。"""
        exp = self.store.get_export(exp_id)
        if not exp:
            raise LoadsimError(ErrorCode.EXPORT_NOT_FOUND, "导出任务不存在：%s" % exp_id)
        if exp.get("status") == "pending":
            self.store.update_export(exp_id, status="stopped", stage="已停止",
                                     message="已按用户操作停止")
        elif exp.get("status") == "running":
            self.store.update_export(exp_id, cancel=1, stage="正在停止",
                                     message="已请求停止，等待当前步骤结束")
        else:
            return exp
        self.audit.record("export_stop", exp.get("run_id"),
                          {"export_id": exp_id, "format": exp.get("format")}, actor=actor)
        return self.store.get_export(exp_id)

    def delete(self, exp_id, actor="user"):
        """删除任务记录（正在跑的先请求停止），同时删掉磁盘上的文件。"""
        exp = self.store.get_export(exp_id)
        if not exp:
            raise LoadsimError(ErrorCode.EXPORT_NOT_FOUND, "导出任务不存在：%s" % exp_id)
        if exp.get("status") == "running":
            self.store.update_export(exp_id, cancel=1)
        path = exp.get("path")
        if path:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
        self.store.delete_export(exp_id)
        self.audit.record("export_delete", exp.get("run_id"),
                          {"export_id": exp_id, "format": exp.get("format")}, actor=actor)
        return {"deleted": exp_id}

    def wait_idle(self, timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if not self.store.pending_export() and not [
                        r for r in self.store.list_all_exports(status="running")]:
                    return True
            except Exception:                                     # noqa: BLE001
                return True
            time.sleep(0.2)
        return False

    # ------------------------------------------------------------------ 内部
    def _loop(self, lane="data"):
        """从本队列取 pending 任务执行：重启后未完成的任务会自动接上。"""
        while not self._stop.is_set():
            task = None
            try:
                task = self._claim(lane)
            except Exception as exc:                              # noqa: BLE001
                self.log.warning("读取待执行导出任务失败：%s", exc)
            if not task:
                self._wake.wait(2.0)
                self._wake.clear()
                continue
            self._run_task(task)

    def _claim(self, lane):
        """认领一条任务并立刻置为 running：同队列多个线程不会抢到同一条。"""
        conf = self.lanes.get(lane) or self.lanes["data"]
        with self._claim_lock:
            task = self.store.pending_export(conf["formats"])
            if not task:
                return None
            self.store.update_export(task["id"], status="running", stage="开始执行",
                                     progress=0.0, cancel=0, started_at=now_iso(),
                                     heartbeat=time.time(), message=None)
            task = dict(task, status="running")
            self._running[task["id"]] = lane
        return task

    def lane_status(self):
        """各队列的并发度、排队与在执行数（页面“导出与报告”区展示）。"""
        out = []
        for lane, conf in self.lanes.items():
            try:
                queued = len([r for r in self.store.list_all_exports(status="pending")
                              if (r.get("format") or "").lower() in conf["formats"]])
                running = len([r for r in self.store.list_all_exports(status="running")
                               if (r.get("format") or "").lower() in conf["formats"]])
            except Exception:                                     # noqa: BLE001
                queued, running = 0, 0
            out.append({"lane": lane, "workers": conf["workers"],
                        "formats": list(conf["formats"]),
                        "queued": queued, "running": running})
        return out

    def _run_task(self, task):
        exp_id = task["id"]
        try:
            payload = json.loads(task.get("payload") or "{}")
        except ValueError:
            payload = {}
        options = payload.get("options") or {}
        actor = payload.get("actor")
        run_id = task["run_id"]
        fmt = (task.get("format") or "").lower()
        self._last_progress = 0.0
        self._last_check = 0.0
        self.store.update_export(exp_id, attempts=int(task.get("attempts") or 0) + 1)
        self.log.info("开始导出 %s：run=%s 格式=%s 操作者=%s", exp_id, run_id, fmt, actor or "-")
        try:
            path = self._dispatch(run_id, fmt, options, exp_id)
            if self._stop.is_set() or self._cancelled(exp_id):
                self.store.update_export(exp_id, status="stopped", stage="已停止",
                                         message="已按用户操作停止", heartbeat=time.time())
                self.store.add_event(run_id, "export_stopped", {"export_id": exp_id, "format": fmt},
                                     actor=actor)
                return
            size = os.path.getsize(path) if os.path.exists(path) else 0
            self.store.update_export(exp_id, status="done", path=path, size_bytes=size,
                                     progress=100.0, stage="已完成", heartbeat=time.time())
            self.store.add_event(run_id, "export_done",
                                 {"export_id": exp_id, "format": fmt, "path": path}, actor=actor)
            self.log.info("导出完成：%s (%s)", path, fmt)
        except Exception as exc:                                  # noqa: BLE001
            if self._stop.is_set():
                self.store.update_export(exp_id, status="stopped", stage="已停止", message="服务停止")
                return
            self.log.error("导出失败 %s/%s: %s\n%s", run_id, fmt, exc, traceback.format_exc()[-1200:])
            code = getattr(exc, "code", ErrorCode.EXPORT_FAILED)
            self.store.update_export(exp_id, status="failed", error_code=code, message=str(exc),
                                     stage="执行失败", heartbeat=time.time())
            self.store.add_event(run_id, "export_failed",
                                 {"export_id": exp_id, "format": fmt, "error": str(exc)}, actor=actor)

    def _cancelled(self, exp_id):
        row = self.store.get_export(exp_id) or {}
        return bool(int(row.get("cancel") or 0))

    def _should_stop(self, exp_id):
        """工作线程内的取消检查：顺带刷新心跳，页面据此判断任务是否还活着。"""
        now = time.time()
        if now - self._last_check >= 1.0:
            self._last_check = now
            try:
                self.store.update_export(exp_id, heartbeat=now)
            except Exception:                                     # noqa: BLE001
                pass
            return self._cancelled(exp_id) or self._stop.is_set()
        return self._stop.is_set()

    def _progress(self, exp_id, pct, stage=None, detail=None, force=False):
        if exp_id is None:
            return
        now = time.time()
        if not force and now - self._last_progress < 0.8:
            return
        self._last_progress = now
        fields = {"progress": round(min(100.0, max(0.0, float(pct))), 1), "heartbeat": now}
        if stage:
            fields["stage"] = stage
        if detail is not None:
            fields["detail"] = detail
        try:
            self.store.update_export(exp_id, **fields)
        except Exception:                                         # noqa: BLE001
            pass

    def _dispatch(self, run_id, fmt, options, exp_id=None):
        if fmt == "csv":
            return self.export_csv(run_id, options, exp_id)
        if fmt == "xlsx":
            return self.export_xlsx(run_id, options, exp_id)
        if fmt == "docx":
            return self.export_docx(run_id, options, exp_id)
        return self.export_json(run_id, options)

    # ---------------------------------------------------------------- 路径
    def _export_dir(self, cfg):
        directory = (cfg.get("export") or {}).get("dir") or self.base.get("export_dir") \
            or os.path.join(self.base.get("data_dir", "."), "exports")
        os.makedirs(directory, exist_ok=True)
        return directory

    def _target_path(self, run_id, fmt):
        run = self.store.get_run(run_id)
        cfg = run.get("config") or {}
        directory = self._export_dir(cfg)
        name = "loadsim_%s_%s_%s.%s" % (safe_name(run["scenario_id"]), run_id, iso_compact(), fmt)
        return os.path.join(directory, name)

    # ------------------------------------------------------------------ CSV
    def export_csv(self, run_id, options=None, exp_id=None):
        """导出业务单元明细。

        现场 3000 万行时旧实现用 OFFSET 翻页，越到后面越慢，任务永远跑不完；
        现在按主键顺序流式写出，并默认限制 100 万行（可在配置里调整），
        进度按已写行数实时汇报，支持随时停止。
        """
        options = options or {}
        path = self._target_path(run_id, "csv")
        task_id = options.get("task_id")
        run = self.store.get_run(run_id) or {}
        cfg = (run.get("config") or {}).get("export") or {}
        cap = int(options.get("max_rows") or cfg.get("max_rows_per_sheet")
                  or self.base.get("export_max_rows") or MAX_EXPORT_UNITS)
        total = self.store.count_work_units(run_id, task_id)
        limit = total if cap <= 0 else min(total, cap)
        self._progress(exp_id, 1.0, "正在读取业务单元", "共 %d 条，本次导出 %d 条" % (total, limit),
                       force=True)
        written, stopped = csvx.export_work_units(
            path, self.store, run_id, task_id, max_rows=limit,
            progress=lambda n: self._progress(
                exp_id, 100.0 * n / max(1, limit), "正在写入 CSV",
                "已写入 %d / %d 条" % (n, limit)),
            should_stop=lambda: self._should_stop(exp_id))
        if stopped:
            raise LoadsimError(ErrorCode.EXPORT_FAILED, "已按用户操作停止")
        if cap and total > limit:
            self.store.update_export(exp_id, detail="已导出前 %d 条（共 %d 条，可在配置 "
                                     "export.max_rows_per_sheet 调整上限）" % (limit, total))
        return path

    # ----------------------------------------------------------------- XLSX
    def export_xlsx(self, run_id, options=None, exp_id=None):
        options = options or {}
        path = self._target_path(run_id, "xlsx")
        self._progress(exp_id, 2.0, "正在汇总运行概况", None, force=True)
        overview = run_overview(self.store, run_id)
        if not overview:
            raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id)
        cfg = self.store.get_run(run_id).get("config") or {}
        max_rows = int(options.get("max_rows") or (cfg.get("export") or {}).get("max_rows_per_sheet")
                       or MAX_EXPORT_UNITS)

        wb = Workbook(path)
        try:
            # --- Summary
            summary_rows = [
                ["场景ID", overview["scenario_id"]],
                ["场景名称", overview["name"]],
                ["主机标识", overview["host_id"]],
                ["运行ID", overview["run_id"]],
                ["运行状态", overview["status"]],
                ["开始时间", overview["start_ts"]],
                ["结束时间", overview["end_ts"]],
                ["运行时长(秒)", overview["duration_sec"]],
                ["配置哈希", overview["config_hash"]],
                ["生效模式", _schedule_text(cfg.get("schedule") or {})],
                ["业务单元总数", overview["units_total"]],
                [],
                ["任务", "类型", "目标值", "实际值", "稳定", "错误码", "备注"],
            ]
            for task in overview["tasks"]:
                summary_rows.append([
                    task["task_id"], task["load_type"], task["target_value"], task["actual_value"],
                    "是" if task["stable"] else "否", task["error_code"] or "", task["message"] or "",
                ])
            wb.add_sheet("Summary", ["项目", "值"], summary_rows, widths=[26, 30])

            self._progress(exp_id, 12.0, "正在写入业务单元明细", None, force=True)
            # --- WorkUnits（流式）
            units_header = ["单元序号", "任务ID", "开始时间", "结束时间", "耗时(s)",
                            "是否成功", "字节数", "操作次数", "错误码"]

            def unit_rows():
                for unit in self.store.iter_work_units(run_id, max_rows=max_rows):
                    yield [unit["unit_id"], unit["task_id"] if "task_id" in unit else "",
                           unit["start_ts"], unit["end_ts"],
                           round(float(unit["duration_us"] or 0) / 1e6, 1),
                           "是" if unit["success"] else "否", unit["bytes"], unit["ops"],
                           unit["error_code"] or ""]

            wb.add_raw_sheet("WorkUnits", units_header, unit_rows,
                             widths=[10, 14, 24, 24, 12, 10, 12, 10, 14])

            self._progress(exp_id, 55.0, "正在写入采样指标", None, force=True)
            # --- Samples
            sample_header = ["时间", "任务ID", "指标", "指标名称", "目标值", "实际值"]

            def sample_rows():
                for s in self.store.query_samples(run_id, limit=1000000):
                    metric = s["metric"]
                    label = METRIC_LABELS.get(metric, metric)
                    actual = s["actual_value"]
                    if metric == "unit_avg_us":
                        # 报告中业务单元耗时统一为秒（保留 1 位小数）
                        label = "业务单元平均耗时(s)"
                        actual = round(float(actual) / 1e6, 1) if actual is not None else None
                    yield [s["ts"], s["task_id"] or "", metric, label,
                           s["target_value"], actual]

            wb.add_raw_sheet("Samples", sample_header, sample_rows,
                             widths=[24, 14, 20, 24, 14, 14])

            self._progress(exp_id, 85.0, "正在写入事件记录", None, force=True)
            # --- Events
            event_rows = []
            for ev in self.store.list_events(run_id, limit=5000):
                event_rows.append([ev["ts"], ev["event_type"], ev["actor"] or "",
                                   json.dumps(ev.get("detail") or {}, ensure_ascii=False)])
            if not event_rows:
                event_rows.append(["", "无事件记录", "", ""])
            wb.add_sheet("Events", ["时间", "事件类型", "操作者", "详情"], event_rows,
                         widths=[24, 20, 12, 70])
        finally:
            wb.close()
        self._progress(exp_id, 98.0, "正在收尾", None, force=True)
        return path

    # ----------------------------------------------------------------- DOCX
    #: 报告模版可选章节（元组顺序即报告中的呈现顺序）
    REPORT_SECTIONS = (
        ("hardware", "本服务器主要配置情况"),
        ("config", "本次模拟负载的配置详情"),
        ("periods", "分时段业务表现与 CPU 运行主频"),
        ("freq_stats", "设备 CPU 主频变化情况统计分析"),
        ("freq_corr", "业务单元平均完成耗时与 CPU 主频关联性分析"),
        ("curves_live", "实时曲线（运行控制 / 测试向导）"),
        ("curves_res", "资源利用率实时曲线（概览）"),
        ("overhead", "附录：测试软件自身开销与数据规模"),
    )

    def export_docx(self, run_id, options=None, exp_id=None):
        """按模版生成 DOCX 报告。

        options["template"] 支持：
          sections  勾选章节 key 列表（hardware/config/periods/curves_live/curves_res），
                    缺省表示全部勾选；
          period    分时段单位：1h / 12h / 24h / 1w；
          start/end 自定义统计区间（ISO 字符串或 epoch 秒），留空取运行自身起止时间；
          freq      {"per_core": bool, "normalized": bool}，控制主频曲线是否逐核、是否归一化。
        """
        options = options or {}
        # 已保存模版（本单位的封面字段、自定义文本块、默认章节）打底，
        # 本次请求提交的字段覆盖其上，最后统一做一次校验与归一化
        saved = reportcfg.load(self.template_path)
        tpl = reportcfg.merge(saved, options.get("template") or {})
        wanted = tpl.get("sections")
        if not isinstance(wanted, list) or not wanted:
            wanted = [key for key, _label in self.REPORT_SECTIONS]
        sections = [key for key, _label in self.REPORT_SECTIONS if key in wanted]

        path = self._target_path(run_id, "docx")
        overview = run_overview(self.store, run_id)
        if not overview:
            raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id)
        run = self.store.get_run(run_id)
        cfg = run.get("config") or {}
        chart_dir = tempfile.mkdtemp(prefix="loadsim_chart_")
        doc = Doc(title="服务器业务负载模拟与性能记录测试报告",
                  subject="%s / %s" % (overview["scenario_id"], run_id))
        chart_w = int((cfg.get("export") or {}).get("chart_width") or 1200)
        chart_h = int((cfg.get("export") or {}).get("chart_height") or 460)
        state = {"chapter": 1, "figure": 1, "table": 1}
        p_start, p_end = _template_range(tpl, overview)
        tz, tz_text = _tz_ctx(cfg)
        run_start = _to_unix(overview.get("start_ts"))
        run_end = _to_unix(overview.get("end_ts"))
        cover = tpl.get("cover") or {}
        blocks = [b for b in (tpl.get("blocks") or []) if isinstance(b, dict)]
        try:
            logo = str(cover.get("logo") or "")
            if logo and os.path.isfile(logo):
                try:
                    doc.image(logo, max_width_inch=1.6)
                except Exception as exc:                     # noqa: BLE001
                    self.log.warning("封面 Logo 插入失败（%s）：%s", logo, exc)
            if cover.get("org"):
                doc.p(str(cover["org"]), align="center", size=12, color="333333")
            doc.title("服务器业务负载模拟与性能记录测试报告")
            doc.subtitle("%s（%s）" % (overview["name"], overview["scenario_id"]))
            if cover.get("doc_no"):
                doc.p("报告编号：%s" % cover["doc_no"], align="center", size=10, color="444444")
            doc.p("报告生成时间：%s        配置哈希：%s" % (_fmt_ts(time.time(), tz),
                                                       overview["config_hash"]),
                  align="center", size=9, color="6B7480")
            doc.p("统计区间：%s" % _fmt_range(p_start, p_end, tz),
                  align="center", size=9, color="6B7480")
            doc.p("测试任务起止：%s" % (_fmt_range(run_start, run_end, tz) if run_start else "-"),
                  align="center", size=9, color="6B7480")
            doc.p("时间标准：%s        报告模版：%s" % (
                tz_text, "、".join(label for key, label in self.REPORT_SECTIONS if key in sections)),
                align="center", size=9, color="6B7480")
            doc.spacer(8)

            def chapter(text):
                state["chapter"] += 1
                doc.h1("%s、%s" % (_cn_num(state["chapter"]), text))

            def figure(caption):
                text = "图 %d  %s" % (state["figure"], caption)
                state["figure"] += 1
                return text

            def tbl(caption):
                text = "表 %d  %s" % (state["table"], caption)
                state["table"] += 1
                return text

            def blocks_at(position):
                """在指定位置插入自定义文本块（封面后 / 某章后 / 全文末尾）。

                挂在某章之后的块，只有该章被勾选时才输出——否则报告里会出现
                “接着一段讲某章结论的文字，而那一章并不存在”。
                """
                if position not in ("cover", "end") and position not in sections:
                    return
                for item in blocks:
                    if (item.get("after") or "end") != position:
                        continue
                    if item.get("title"):
                        doc.h2(str(item["title"]))
                    body = str(item.get("body") or "")
                    for para in body.split("\n"):
                        if para.strip():
                            doc.p(para.strip(), size=9.5)

            if cover.get("prepared_by") or cover.get("reviewed_by") or cover.get("approved_by"):
                doc.spacer(6)
                doc.table(["编制", "审核", "批准"],
                          [[cover.get("prepared_by") or "-", cover.get("reviewed_by") or "-",
                            cover.get("approved_by") or "-"]],
                          widths=[1.6, 1.6, 1.6], font_size=9)
            blocks_at("cover")

            # ---------------------------------------------------------- 一、测试概述
            doc.h1("一、测试概述")
            doc.p("本报告由 loadsim 服务器业务负载模拟与性能记录测试软件按所选模版自动生成，"
                  "记录本次测试任务的目标负载、实际负载、业务单元完成时间统计与服务器资源指标，"
                  "所有数据来源于被测服务器本地 SQLite 数据库的聚合结果。")
            doc.table(
                ["项目", "内容"],
                [
                    ["场景 ID", overview["scenario_id"]],
                    ["测试任务名称", overview["name"]],
                    ["主机标识", overview["host_id"]],
                    ["运行 ID", overview["run_id"]],
                    ["运行状态", overview["status"]],
                    ["生效模式", _schedule_text(cfg.get("schedule") or {})],
                    ["开始时间", _fmt_ts(run_start, tz)],
                    ["结束时间", _fmt_ts(run_end, tz)],
                    ["运行时长", _duration_text(overview["duration_sec"])],
                    ["业务单元总数", overview["units_total"]],
                    ["时间标准", tz_text],
                    ["配置哈希", overview["config_hash"]],
                ],
                widths=[1.4, 4.6],
            )
            if cfg.get("note"):
                doc.p("备注：" + str(cfg["note"]))

            # ------------------------------------------------------ 本服务器主要配置
            self._progress(exp_id, 8.0, "正在生成配置章节", None, force=True)
            if "hardware" in sections:
                chapter("本服务器主要配置情况")
                hw = _hardware_info(cfg)
                doc.p("下表为被测服务器的处理器、内存、存储、网络与操作系统配置，"
                      "取自本次报告生成时的本机探测结果，用于判断测试结果的可比性。")
                doc.table(["配置项", "内容"], hw, widths=[1.6, 4.4], font_size=9)

            blocks_at("hardware")
            # ------------------------------------------------------ 负载配置详情
            self._progress(exp_id, 18.0, "正在生成负载配置章节", None, force=True)
            if "config" in sections:
                chapter("本次模拟负载的配置详情")
                doc.p("采样间隔 %s 秒，控制周期 %s 秒，聚合间隔 %s 秒，时区 %s。"
                      % (cfg.get("sample_interval_sec"), cfg.get("control_interval_sec"),
                         cfg.get("aggregate_interval_sec"), cfg.get("timezone") or "系统默认"))
                plat = cfg.get("platform") or {}
                if plat:
                    doc.p("处理器画像：%s；NUMA 绑核策略：%s；计算业务单元自动标定：%s。"
                          % (plat.get("resolved_profile") or plat.get("profile") or "自动识别",
                             plat.get("numa_policy") or "auto",
                             "启用" if plat.get("auto_calibration", True) else "关闭"))
                task_rows = []
                for task in cfg.get("tasks", []):
                    target = task.get("target") or {}
                    rate = target.get("unit_rate")
                    task_rows.append([
                        task["task_id"], _type_text(task["type"]),
                        ("%s 个/秒" % _num(rate)) if rate is not None else "-",
                        "%s × %s" % (target.get("workers") or "自动", target.get("threads") or 1),
                        _work_unit_text(task),
                        str((task.get("control") or {}).get("period_sec", 5)),
                    ])
                if not task_rows:
                    task_rows = [["（无负载任务）", "", "", "", "", ""]]
                doc.table(["任务 ID", "类型", "加载速度", "进程 × 线程", "业务单元", "控制周期(s)"],
                          task_rows, widths=[1.2, 0.9, 1.2, 1.2, 2.2, 1.0], font_size=8.5)

                win_rows = []
                for idx, win in enumerate((cfg.get("schedule") or {}).get("windows") or [], 1):
                    rates = win.get("unit_rates") or {}
                    rate_text = "、".join(
                        "%s %s" % (_type_text(k), _num(v)) for k, v in sorted(rates.items())) or "-"
                    win_rows.append([str(idx), _window_text(win), rate_text,
                                     "%s 秒" % win.get("transition_sec") if win.get("transition_sec") else "-"])
                if win_rows:
                    doc.p("各生效时间段（切换时段按过渡时长平滑渐变，不出现负载突跳）：")
                    doc.table(["序号", "生效方式", "该时段加载速度(个/秒)", "平滑过渡"],
                              win_rows, widths=[0.7, 3.0, 1.8, 0.9], font_size=8.5)

            blocks_at("config")
            # --------------------------------------------- 分时段业务表现与主频
            self._progress(exp_id, 32.0, "正在统计分时段业务表现", None, force=True)
            if "periods" in sections:
                chapter("分时段业务表现与 CPU 运行主频")
                unit = str(tpl.get("period") or "1h").lower()
                stats = periodic_stats(self.store, run_id, unit, p_start, p_end)
                doc.p("统计口径：以 %s 为单位、从测试开始时刻 %s 起顺序切分，共 %d 段；"
                      "每段给出该段内完成业务单元的平均完成耗时、实时吞吐（单元数 ÷ 单位时长）"
                      "与该段生效的加载速度。全部时刻按本次测试任务实例的时间标准标注：%s。"
                      % (_period_label(unit), _fmt_ts(stats["start_unix"], tz),
                         len(stats["periods"]), tz_text))
                rows = []
                for period in stats["periods"]:
                    for task_id in stats["task_ids"]:
                        item = period["tasks"].get(task_id)
                        if not item or not item.get("count"):
                            continue
                        rows.append([
                            str(period["index"]),
                            "%s ~ %s" % (_fmt_ts(period["start_unix"], tz)[5:],
                                         _fmt_ts(period["end_unix"], tz)[5:]),
                            task_id, _type_text(item.get("load_type")),
                            item["count"], _sec(item.get("avg_us")),
                            _num(item.get("throughput")),
                            _num(item.get("rate")) if item.get("rate") is not None else "-",
                            _num(item.get("success_rate")),
                        ])
                if rows:
                    doc.table(["段", "起止时间", "任务", "类型", "单元数", "平均完成耗时(s)",
                               "实时吞吐(个/s)", "加载速度(个/s)", "成功率(%)"],
                              rows, widths=[0.5, 1.7, 1.0, 0.7, 0.7, 1.1, 1.1, 1.1, 0.9], font_size=8)
                else:
                    doc.p("（所选区间内没有业务单元完成记录，请确认该时间段任务处于运行状态。）",
                          size=9, color="6B7480")

                cpu_rows = []
                for period in stats["periods"]:
                    if period.get("cpu_mhz"):
                        cpu_rows.append([str(period["index"]),
                                         "%s ~ %s" % (_fmt_ts(period["start_unix"], tz),
                                                      _fmt_ts(period["end_unix"], tz)),
                                         "%.0f MHz" % period["cpu_mhz"]])
                if cpu_rows:
                    doc.p("各段 CPU 平均运行主频：")
                    doc.table(["段", "起止时间", "CPU 平均主频"], cpu_rows,
                              widths=[0.6, 3.4, 1.6], font_size=8.5)

                freq = dict(tpl.get("freq") or {})
                per_core = bool(freq.get("per_core"))
                normalized = bool(freq.get("normalized"))
                fs = freq_series(self.store, run_id, p_start, p_end, max_points=600,
                                 per_core=per_core, normalized=normalized)
                if fs.get("points"):
                    chart = os.path.join(chart_dir, "cpu_freq.png")
                    series_list = []
                    if per_core and fs.get("core_series"):
                        for idx, core in enumerate(fs["core_series"][:64]):
                            series_list.append({
                                "label": "C%d" % (core["core"] + 1),
                                "points": core["points"],
                                "color": _core_color(idx), "width": 1.0,
                            })
                        series_list.append({
                            "label": "AVG",
                            "points": [(p["ts_unix"], p["avg"]) for p in fs["points"]],
                            "color": (24, 32, 56), "width": 2.4,
                        })
                    else:
                        series_list = [
                            {"label": "平均", "points": [(p["ts_unix"], p["avg"]) for p in fs["points"]],
                             "color": (36, 110, 210), "width": 2.4},
                            {"label": "最高", "points": [(p["ts_unix"], p["max"]) for p in fs["points"]],
                             "color": (222, 132, 40), "width": 1.2, "dash": True},
                            {"label": "最低", "points": [(p["ts_unix"], p["min"]) for p in fs["points"]],
                             "color": (30, 160, 150), "width": 1.2, "dash": True},
                        ]
                    try:
                        line_chart(chart, "CPU 运行主频%s" % ("（归一化 %）" if normalized else "（MHz）"),
                                   series_list, width=chart_w, height=chart_h,
                                   x_label="时刻",
                                   y_label=fs.get("unit") or "MHz", tz=tz,
                                   x_range=(p_start, p_end),
                                   subtitle="%s (%s)" % (_fmt_range(p_start, p_end, tz), _tz_ascii(tz)))
                        caption = "%s CPU 运行主频曲线（%d 核%s%s；%s）" % (
                            _period_label(unit), fs.get("core_count") or 0,
                            "，逐核显示" if per_core else "，均值 / 最高 / 最低",
                            "，已归一化" if normalized else "",
                            _fmt_range(p_start, p_end, tz))
                        doc.image(chart, caption=figure(caption))
                        if normalized:
                            doc.p("归一化说明：以本机标称主频 %s MHz 为 100%%，曲线为该比例下的运行主频。"
                                  % _num(fs.get("nominal")), size=9, color="6B7480")
                    except Exception as exc:                    # noqa: BLE001
                        self.log.warning("主频曲线生成失败: %s", exc)
                else:
                    doc.p("（本次运行未采集到 CPU 主频数据：可能是虚拟化环境未暴露实时主频通道，"
                          "或运行时间不足 5 秒。）", size=9, color="6B7480")

            blocks_at("periods")
            # ------------------------------------------ 设备 CPU 主频变化统计分析
            self._progress(exp_id, 52.0, "正在统计 CPU 主频变化", None, force=True)
            if "freq_stats" in sections:
                chapter("设备 CPU 主频变化情况统计分析")
                fst = freq_stats(self.store, run_id, p_start, p_end)
                if not fst.get("sample_count"):
                    doc.p("本次运行未采集到 CPU 运行主频数据（虚拟化平台可能未暴露实时主频通道，"
                          "或运行时长不足 5 秒），无法做主频统计分析。", size=9, color="6B7480")
                else:
                    doc.p("统计对象为本次运行期间每 5 秒一次的逐核运行主频采样。数据来源按可信度依次为："
                          "① MSR 的 IA32_APERF / IA32_MPERF 增量比 × 基准主频（内核计数器实测的有效频率，"
                          "含睿频与降频）；② 调频驱动上报的 scaling_cur_freq；③ /proc/cpuinfo 的 cpu MHz"
                          "（无调频驱动时等于标称值，仅供参考）。主频反映处理器实际运行频率，"
                          "受调频策略（governor）、整机负载与散热/功耗墙影响：负载压满时主频通常升到睿频上限，"
                          "而热降频或功耗受限时会明显低于标称值。当前数据来源：%s。"
                          % (_freq_source_text(self.store, run_id, p_start, p_end),))
                    rows = [
                        ["采样点数", "%d 个（间隔约 %s 秒）" % (fst["sample_count"],
                                                              _num(fst.get("interval_sec")))],
                        ["覆盖时长", _duration_text(fst.get("span_sec"))],
                        ["逻辑核数", "%d 核" % (fst.get("core_count") or 0)],
                        ["标称（最高）主频", ("%s MHz" % _num(fst.get("nominal"))
                                          if fst.get("nominal") else "未读取到")],
                        ["平均运行主频", "%s MHz" % _num(fst.get("avg"))],
                        ["最低 / 最高（按采样均值）", "%s / %s MHz" % (_num(fst.get("min")), _num(fst.get("max")))],
                        ["波动（标准差）", "%s MHz" % _num(fst.get("std"))],
                        ["分位值 P5 / P50 / P95", "%s / %s / %s MHz" % (
                            _num(fst.get("p5")), _num(fst.get("p50")), _num(fst.get("p95")))],
                        ["满频时间占比（≥95% 标称）",
                         ("%s%%" % _num(fst.get("full_speed_ratio"))
                          if fst.get("full_speed_ratio") is not None else "无标称主频，未统计")],
                        ["低频时间占比（<80% 标称）",
                         ("%s%%" % _num(fst.get("low_speed_ratio"))
                          if fst.get("low_speed_ratio") is not None else "无标称主频，未统计")],
                        ["首尾趋势（后 1/3 − 前 1/3）",
                         ("%+g MHz" % fst["trend"]) if fst.get("trend") is not None else "-"],
                    ]
                    doc.table(["统计项", "结果"], rows, widths=[2.2, 3.8], font_size=9)

                    # 结论：把上面的数字翻译成“是否降频 / 是否被压满”
                    notes = []
                    if fst.get("nominal") and fst.get("full_speed_ratio") is not None:
                        if fst["full_speed_ratio"] >= 80:
                            notes.append("大部分采样时间主频达到标称值的 95%% 以上（%s%%），说明处理器"
                                         "长期运行在睿频/满频状态，负载已把 CPU 频率推到上限。"
                                         % _num(fst["full_speed_ratio"]))
                        elif fst["low_speed_ratio"] is not None and fst["low_speed_ratio"] >= 30:
                            notes.append("有 %s%% 的采样时间主频低于标称值的 80%%，存在明显的低频运行时段，"
                                         "需核对调频策略（powersave/ondemand）与整机是否处于空闲或限功耗状态。"
                                         % _num(fst["low_speed_ratio"]))
                        else:
                            notes.append("主频多数时间处于标称值的 80%~95% 之间，属于正常动态调频区间。")
                    if fst.get("trend") is not None and fst["trend"] <= -100:
                        notes.append("后段主频比前段低 %g MHz，呈持续下降趋势，符合散热/功耗墙导致的降频特征，"
                                     "建议同时查看 CPU 温度与平台功耗限制。" % abs(fst["trend"]))
                    if fst.get("std") is not None and fst["avg"] and fst["std"] / fst["avg"] >= 0.08:
                        notes.append("主频波动较大（标准差占均值 %d%%），曲线会呈锯齿状，"
                                     "分析业务耗时时应以分时段均值为准。"
                                     % int(round(fst["std"] / fst["avg"] * 100)))
                    if not notes:
                        notes.append("主频在本次运行期间变化平稳，未见明显降频。")
                    doc.p("统计结论：" + "".join(notes))

                    # 逐核主频：每行 8 个核，避免 64 行表格占满篇幅
                    cores = [c for c in (fst.get("cores") or []) if c.get("avg") is not None]
                    if cores:
                        lines = []
                        for start in range(0, len(cores), 8):
                            chunk = cores[start:start + 8]
                            lines.append("　".join("C%d %s" % (c["core"], _num(c["avg"]))
                                                   for c in chunk))
                        doc.p("逐核平均运行主频（MHz）：", size=9)
                        doc.p("\n".join(lines), size=8, color="4A5464")

                    if fst.get("points"):
                        chart = os.path.join(chart_dir, "freq_trend.png")
                        try:
                            scatter = [{"label": "平均",
                                        "points": [(p["ts_unix"], p["avg"]) for p in fst["points"]],
                                        "color": (36, 110, 210), "width": 2.2},
                                       {"label": "最高",
                                        "points": [(p["ts_unix"], p["max"]) for p in fst["points"]],
                                        "color": (222, 132, 40), "width": 1.2, "dash": True},
                                       {"label": "最低",
                                        "points": [(p["ts_unix"], p["min"]) for p in fst["points"]],
                                        "color": (30, 160, 150), "width": 1.2, "dash": True}]
                            line_chart(chart, "CPU 运行主频趋势（MHz）", scatter,
                                       width=chart_w, height=chart_h, x_label="时刻", y_label="MHz")
                            doc.image(chart, caption=figure("CPU 运行主频随时间变化（均值 / 各核最高 / 各核最低）"))
                        except Exception as exc:                # noqa: BLE001
                            self.log.warning("主频趋势图生成失败: %s", exc)

            blocks_at("freq_stats")
            # ------------------------------- 业务单元平均完成耗时与主频关联性分析
            self._progress(exp_id, 64.0, "正在做主频与耗时相关性分析", None, force=True)
            if "freq_corr" in sections:
                chapter("业务单元平均完成耗时与 CPU 主频关联性分析")
                bucket = 60
                corr = freq_latency_correlation(self.store, run_id, p_start, p_end, bucket_sec=bucket)
                doc.p("分析方法：把所选区间按 %d 秒切片，每个切片取“该切片内已完成业务单元的平均完成耗时”"
                      "与“该切片内 CPU 平均运行主频”，先算两者的皮尔逊相关系数 r（-1 表示完全负相关、"
                      "0 表示无关、+1 表示完全正相关），再用最小二乘拟合出“主频每升高 100 MHz，"
                      "平均完成耗时变化多少毫秒”，最后按主频高低四等分做分档对比。"
                      % bucket)
                if corr.get("count", 0) < 3:
                    doc.p("（可用于配对的样本过少：需要既有 CPU 主频采样、又有业务单元耗时采样；"
                          "若本次运行时间很短或任务未真正跑起来，请延长测试后再生成报告。）",
                          size=9, color="6B7480")
                else:
                    rows = [
                        ["参与计算的切片数", "%d 个（每片 %d 秒）" % (corr["count"], bucket)],
                        ["主频区间", "%s ~ %s MHz" % (_num(corr["mhz_range"][0]), _num(corr["mhz_range"][1]))],
                        ["平均完成耗时区间", "%.3f ~ %.3f s" % (corr["ms_range"][0] / 1000.0,
                                                       corr["ms_range"][1] / 1000.0)],
                        ["皮尔逊相关系数 r", _num(corr.get("pearson"))],
                        ["拟合斜率（每 +100 MHz）",
                         ("%+g ms" % corr["slope_ms_per_100mhz"])
                         if corr.get("slope_ms_per_100mhz") is not None else "-"],
                        ["拟合均值点", ("%s MHz / %.3f s" % (_num((corr.get("fit") or {}).get("mean_mhz")),
                                                          (corr.get("fit") or {}).get("mean_ms", 0) / 1000.0))
                         if corr.get("fit") else "-"],
                    ]
                    doc.table(["统计项", "结果"], rows, widths=[2.2, 3.8], font_size=9)
                    if corr.get("verdict"):
                        doc.p("关联性结论：" + corr["verdict"])

                    if corr.get("bands"):
                        band_rows = [[b["label"],
                                      "%.0f ~ %.0f（均值 %s）" % (b["mhz_min"], b["mhz_max"], _num(b["mhz_avg"])),
                                      "%.3f" % (b["avg_ms"] / 1000.0), b["count"]]
                                     for b in corr["bands"]]
                        doc.p("主频分档对比（按切片主频从低到高四等分）：")
                        doc.table(["档位", "主频区间 / 均值(MHz)", "平均完成耗时(s)", "切片数"],
                                  band_rows, widths=[1.2, 2.6, 1.4, 0.8], font_size=9)

                    # 逐任务相关性（不同业务类型对主频的敏感度不同）
                    task_rows = []
                    for task in (overview.get("tasks") or [])[:6]:
                        tid = task.get("task_id")
                        if not tid:
                            continue
                        one = freq_latency_correlation(self.store, run_id, p_start, p_end,
                                                      bucket_sec=bucket, task_id=tid)
                        if one.get("count", 0) < 3 or one.get("pearson") is None:
                            continue
                        task_rows.append([tid, _type_text(task.get("load_type")),
                                          _num(one["pearson"]),
                                          ("%+g" % one["slope_ms_per_100mhz"])
                                          if one.get("slope_ms_per_100mhz") is not None else "-",
                                          one["count"]])
                    if task_rows:
                        doc.p("分业务类型的相关性（r 越接近 -1，说明该业务越依赖 CPU 主频）：")
                        doc.table(["任务", "类型", "相关系数 r", "每 +100 MHz 耗时变化(ms)", "切片数"],
                                  task_rows, widths=[1.2, 0.9, 1.1, 2.0, 0.8], font_size=9)

                    pts = [(p["mhz"], p["avg_ms"] / 1000.0) for p in corr.get("points") or []]
                    if pts:
                        fit = None
                        if corr.get("slope_ms_per_100mhz") is not None and corr.get("fit"):
                            fit = (corr["slope_ms_per_100mhz"] / 100.0,
                                   corr["fit"].get("intercept_ms", 0.0) / 1000.0)
                        chart = os.path.join(chart_dir, "freq_corr.png")
                        try:
                            scatter_chart(chart, "CPU 主频与业务单元完成耗时",
                                          pts, width=chart_w, height=chart_h,
                                          x_label="主频（MHz）", y_label="平均完成耗时（s）", fit=fit)
                            doc.image(chart, caption=figure("CPU 主频与业务单元平均完成耗时散点（含拟合直线）"))
                        except Exception as exc:                # noqa: BLE001
                            self.log.warning("主频相关性散点图生成失败: %s", exc)

            blocks_at("freq_corr")
            # ---------------------------------------------------------- 实时曲线
            self._progress(exp_id, 62.0, "正在整理实时曲线的全部指标", None, force=True)
            if "curves_live" in sections:
                chapter("实时曲线（运行控制 / 测试向导）")
                unit_key = str(tpl.get("period") or "1h").lower()
                unit_sec = PERIOD_UNIT_BY_KEY.get(unit_key) or 3600
                plan = report_segments(p_start, p_end, unit_sec, max_segments=CURVE_SEGMENT_LIMIT)
                live = curve_report(self.store, run_id, p_start, p_end,
                                    tasks=overview["tasks"], max_points=600)
                total_metrics = len([m for _g, names in CURVE_GROUPS for m in names])
                got_metrics = sum(len(g["rows"]) for g in live["groups"])
                doc.p("本章记录“运行控制 / 测试向导”页面实时曲线窗口能显示的全部指标："
                      "CPU、内存、磁盘、网络四类系统指标共 %d 项（本区间采到数据 %d 项），"
                      "以及每个负载任务的业务单元指标。"
                      "统计区间为 %s，曲线粒度为 %s（区间越长粒度越粗，与数据采集分层一致）；"
                      "表中“平均 / 最小 / 最大”取自同一粒度的采样点，“P95”为采样点的 95 分位值。"
                      % (total_metrics, got_metrics, _fmt_range(p_start, p_end, tz),
                         _sec_text(live["bucket_sec"])),
                      size=9.5, color="4A5568")
                doc.p("时间标准：本章表格与图形的起止时刻，全部按本次测试任务实例所采用的时间标准标注——%s，"
                      "与运行控制页、概览页显示的设备时间一致；报告生成时间与统计区间亦按同一标准记录。"
                      "每段起止时刻精确到秒，图形横轴严格按该区间绘制，可与表中数值逐点对照。"
                      % tz_text, size=9.5, color="4A5568")
                doc.p("分段方式：按 %s 为单位、从测试开始时刻 %s 起顺序切分，共 %d 段%s。"
                      % (_period_label(unit_key), _fmt_ts(plan["start_unix"], tz), plan["count"],
                         ("（段数较多，已按每 %d 个单位合并为一段，段头给出真实起止时刻）" % plan["factor"])
                         if plan["factor"] > 1 else ""),
                      size=9.5, color="4A5568")

                doc.h2("全区间汇总")
                doc.caption(tbl("系统指标全区间统计（%s）" % _fmt_range(p_start, p_end, tz)))
                rows = _system_rows(live)
                if rows:
                    doc.table(["类别", "指标", "平均", "最小", "最大", "P95", "采样点数", "单位"],
                              rows, widths=[0.7, 2.0, 0.8, 0.8, 0.8, 0.8, 0.9, 0.6], font_size=8.5)
                else:
                    doc.p("（所选统计区间内没有系统指标采样。）", size=9, color="6B7480")

                group_colors = {
                    "CPU": [(47, 111, 235), (26, 95, 208)],
                    "内存": [(142, 68, 173), (111, 58, 168)],
                    "磁盘": [(214, 138, 30), (184, 116, 15)],
                    "网络": [(21, 156, 140), (15, 125, 112)],
                }
                for gi, group in enumerate(live["groups"]):
                    label = group["group"]
                    palette = group_colors.get(label) or [(47, 111, 235)]
                    series_list = []
                    for idx, item in enumerate(group["rows"]):
                        pts = live["series"].get(item["metric"]) or []
                        if not pts:
                            continue
                        series_list.append({"label": _metric_code(item["metric"]),
                                            "points": _thin(pts, 900),
                                            "color": palette[idx % len(palette)], "width": 1.8})
                    if not series_list:
                        continue
                    chart = os.path.join(chart_dir, "curve_%d.png" % gi)
                    try:
                        line_chart(chart, "%s类指标（全区间）" % label,
                                   series_list, width=chart_w, height=chart_h,
                                   x_label="时刻",
                                   y_label=(group["rows"][0]["unit"] or ""), tz=tz,
                                   x_range=(p_start, p_end),
                                   subtitle="%s (%s)" % (_fmt_range(p_start, p_end, tz),
                                                         _tz_ascii(tz)))
                        doc.image(chart, caption=figure("%s类指标曲线（%s；粒度 %s）"
                                                       % (label, _fmt_range(p_start, p_end, tz),
                                                          _sec_text(live["bucket_sec"]))))
                    except Exception as exc:                # noqa: BLE001
                        self.log.warning("曲线图生成失败(%s): %s", label, exc)

                for task in live["tasks"]:
                    tid = task["task_id"]
                    if not task["rows"] and not task["series"]:
                        continue
                    doc.h2("任务 %s 的业务单元指标（全区间）" % tid)
                    if task["rows"]:
                        rows = []
                        for item in task["rows"]:
                            rows.append([item["label"], _num(item["avg"]), _num(item["min"]),
                                         _num(item["max"]), _num(item["p95"]), item["n"]])
                        doc.caption(tbl("任务 %s 业务单元指标全区间统计（%s）"
                                        % (tid, _fmt_range(p_start, p_end, tz))))
                        doc.table(["指标", "平均", "最小", "最大", "P95", "采样点数"], rows,
                                  widths=[2.4, 1.0, 1.0, 1.0, 1.0, 1.0], font_size=8.5)
                    series_list = []
                    if task["series"].get("primary"):
                        series_list.append({"label": "目标",
                                            "points": _thin(task["series"].get("primary_target") or [], 900),
                                            "color": (222, 132, 40), "dash": True, "width": 1.5})
                        series_list.append({"label": "实际",
                                            "points": _thin(task["series"]["primary"], 900),
                                            "color": (36, 110, 210), "width": 1.9})
                    elif task["series"].get("unit_rate"):
                        series_list.append({"label": "单元速率",
                                            "points": _thin(task["series"]["unit_rate"], 900),
                                            "color": (36, 110, 210), "width": 1.9})
                    if not series_list:
                        continue
                    chart = os.path.join(chart_dir, "unit_%s.png" % safe_name(tid))
                    try:
                        line_chart(chart, "任务 %s 的负载曲线" % tid.upper(), series_list,
                                   width=chart_w, height=chart_h, x_label="时刻",
                                   y_label="数值", tz=tz,
                                   x_range=(p_start, p_end),
                                   subtitle="%s (%s)" % (_fmt_range(p_start, p_end, tz),
                                                         _tz_ascii(tz)))
                        doc.image(chart, caption=figure("%s 目标负载与实际负载对比（%s）"
                                                        % (tid.upper(), _fmt_range(p_start, p_end, tz))))
                    except Exception as exc:                # noqa: BLE001
                        self.log.warning("折线图生成失败(%s): %s", tid, exc)

                # ---------------- 分时段明细：每段一张表 + 一张图，起止时刻逐处标注
                doc.h2("分时段明细")
                doc.p("下表与图按上述分段逐段给出：每段先列该段内全部系统指标的统计表，"
                      "再给出该段的曲线（CPU / 内存 / 磁盘 / 网络四格，以及各任务业务单元吞吐与平均耗时）；"
                      "段头、表题与图注均标明该段的实际起止时刻。业务单元的分时段对比另见"
                      "“分时段业务表现与 CPU 运行主频”一章。", size=9.5, color="4A5568")
                for si, seg in enumerate(plan["segments"]):
                    a, b = seg["start_unix"], seg["end_unix"]
                    self._progress(exp_id, 70.0 + 12.0 * si / float(max(1, plan["count"])),
                                   "正在统计第 %d/%d 段" % (seg["index"], plan["count"]),
                                   None, force=True)
                    doc.h3("第 %d 段  %s ~ %s（%s）"
                           % (seg["index"], _fmt_ts(a, tz), _fmt_ts(b, tz),
                              _duration_text(seg["span_sec"])))
                    seg_live = curve_report(self.store, run_id, a, b,
                                            tasks=overview["tasks"], max_points=600)
                    seg_rows = _system_rows(seg_live)
                    task_rows = _task_segment_rows(self.store, run_id, overview["tasks"], a, b)
                    panels = _live_panels(seg_live)
                    if not seg_rows and not task_rows and not panels:
                        doc.p("该段内没有采样与业务单元记录（任务可能在该时段未运行或已暂停）。",
                              size=9, color="6B7480")
                        continue
                    doc.caption(tbl("第 %d 段系统指标统计（%s）"
                                    % (seg["index"], _fmt_range(a, b, tz))))
                    if seg_rows:
                        doc.table(["类别", "指标", "平均", "最小", "最大", "P95", "采样点数", "单位"],
                                  seg_rows, widths=[0.7, 2.0, 0.8, 0.8, 0.8, 0.8, 0.9, 0.6],
                                  font_size=8.5)
                    else:
                        doc.p("（该段没有系统指标采样：可能任务在此时段未运行。）",
                              size=9, color="6B7480")

                    doc.caption(tbl("第 %d 段各任务业务单元统计（%s）"
                                    % (seg["index"], _fmt_range(a, b, tz))))
                    if task_rows:
                        doc.table(["任务", "类型", "单元数", "平均完成耗时(s)",
                                   "实时吞吐(个/s)", "成功率(%)"], task_rows,
                                  widths=[1.3, 0.9, 0.9, 1.4, 1.3, 0.9], font_size=8.5)
                    else:
                        doc.p("（该段没有业务单元完成记录。）", size=9, color="6B7480")

                    if panels:
                        chart = os.path.join(chart_dir, "seg_%02d.png" % seg["index"])
                        try:
                            panel_chart(chart, "第 %d 段  系统指标与业务单元指标" % seg["index"],
                                        panels, x_range=(a, b), tz=tz, x_label="时刻",
                                        subtitle="%s (%s)" % (_fmt_range(a, b, tz), _tz_ascii(tz)))
                            doc.image(chart, caption=figure("第 %d 段各类指标曲线（%s）"
                                                           % (seg["index"], _fmt_range(a, b, tz))))
                        except Exception as exc:            # noqa: BLE001
                            self.log.warning("分时段曲线生成失败(第 %d 段): %s", seg["index"], exc)

            blocks_at("curves_live")
            # ------------------------------------------------------ 资源利用率曲线
            self._progress(exp_id, 83.0, "正在绘制资源利用率曲线", None, force=True)
            if "curves_res" in sections:
                chapter("资源利用率实时曲线（概览页）")
                unit_key = str(tpl.get("period") or "1h").lower()
                unit_sec = PERIOD_UNIT_BY_KEY.get(unit_key) or 3600
                plan_res = report_segments(p_start, p_end, unit_sec, max_segments=CURVE_SEGMENT_LIMIT)
                window = max(300, int(round(p_end - p_start)) or 300)
                util = utilization_series(self.store, run_id, window, p_end, max_points=600,
                                          start_ts=p_start)
                doc.p("本章对应“概览”页面的资源利用率曲线：纵坐标为各类资源的使用强度（%%），"
                      "统计区间为 %s，与本章表格、图形的时间完全一致。"
                      "全部序列分三种口径：全部资源（全机）、本测试软件模拟负载、其他程序；"
                      "三者共用同一分母，因此“模拟负载 + 其他程序”即全机利用率。"
                      % _fmt_range(p_start, p_end, tz), size=9.5, color="4A5568")
                doc.p("时间标准：%s，与概览页显示的设备时间、测试任务实例起止一致；"
                      "每段起止时刻精确到秒，图形横轴按同一区间绘制。" % tz_text,
                      size=9.5, color="4A5568")
                doc.p("分段方式：按 %s 为单位、从测试开始时刻 %s 起顺序切分，共 %d 段%s。"
                      % (_period_label(unit_key), _fmt_ts(plan_res["start_unix"], tz),
                         plan_res["count"],
                         ("（段数较多，已按每 %d 个单位合并为一段，段头给出真实起止时刻）"
                          % plan_res["factor"]) if plan_res["factor"] > 1 else ""),
                      size=9.5, color="4A5568")

                all_series = util.get("series") or []
                doc.h2("全区间汇总")
                doc.caption(tbl("资源利用率全区间统计（%s）" % _fmt_range(p_start, p_end, tz)))
                if all_series:
                    rows = []
                    for item in all_series:
                        scope = {"all": "全部资源", "load": "模拟负载", "other": "其他程序"}.get(
                            item.get("scope") or "all", item.get("scope"))
                        rows.append([item["label"], scope, _num(item.get("avg")),
                                     _num(item.get("max")), _num(item.get("latest")),
                                     len(item.get("points") or [])])
                    doc.table(["序列", "口径", "平均(%)", "峰值(%)", "末值(%)", "点数"], rows,
                              widths=[2.0, 1.0, 0.9, 0.9, 0.9, 0.7], font_size=8.5)
                else:
                    doc.p("（所选统计区间内没有资源利用率采样。）", size=9, color="6B7480")

                items = [s for s in all_series if (s.get("scope") or "all") == "all"]
                series_list = []
                for idx, item in enumerate(items):
                    pts = [(p["ts_unix"], p["value"]) for p in item.get("points") or []]
                    if pts:
                        series_list.append({"label": _UTIL_LABELS.get(item["key"], item["key"].upper()),
                                            "points": _thin(pts, 1200),
                                            "color": _core_color(idx), "width": 2.0})
                if series_list:
                    chart = os.path.join(chart_dir, "util.png")
                    try:
                        line_chart(chart, "各类资源使用强度（%）", series_list,
                                   width=chart_w, height=chart_h, x_label="时刻", y_label="%", tz=tz,
                                   x_range=(p_start, p_end), y_range=(0, 100),
                                   subtitle="%s (%s)" % (_fmt_range(p_start, p_end, tz),
                                                         _tz_ascii(tz)))
                        doc.image(chart, caption=figure("各资源使用强度（CPU / 内存 / 磁盘 / 网络；%s）"
                                                        % _fmt_range(p_start, p_end, tz)))
                    except Exception as exc:                # noqa: BLE001
                        self.log.warning("资源利用率曲线生成失败: %s", exc)

                # 资源占用归属：模拟负载自己用掉多少，其他程序用掉多少
                load_items = [s2 for s2 in all_series if s2.get("scope") == "load"]
                if load_items:
                    pairs = [("CPU", "cpu_load", "cpu_other"),
                             ("内存", "memory_load", "memory_other"),
                             ("磁盘", "disk_load", "disk_other"),
                             ("网络", "network_load", "network_other")]
                    by_key = dict((s2["key"], s2) for s2 in all_series)
                    own_rows = []
                    for label, load_key, other_key in pairs:
                        load_s = by_key.get(load_key) or {}
                        other_s = by_key.get(other_key) or {}
                        total_s = by_key.get(load_key.split("_")[0]) or {}
                        own_rows.append([
                            label,
                            _num(load_s.get("avg")), _num(other_s.get("avg")),
                            _num(total_s.get("avg")), _num(load_s.get("max")),
                        ])
                    doc.h2("资源占用归属")
                    doc.caption(tbl("资源占用归属（%s）" % _fmt_range(p_start, p_end, tz)))
                    doc.p("把全机利用率拆成“本测试软件模拟负载”与“其他程序”两部分，两者之和即全机利用率：")
                    doc.table(["资源", "模拟负载平均(%)", "其他程序平均(%)", "合计平均(%)",
                               "模拟负载峰值(%)"], own_rows,
                              widths=[1.0, 1.5, 1.5, 1.3, 1.5], font_size=9)
                    doc.p("说明：CPU 直接按“本软件进程树的 CPU 时间 / 全机 CPU 时间”拆分；"
                          "内存按本软件进程树的 PSS 常驻内存（含全部工作进程）拆分；"
                          "磁盘按本软件实际落盘读写量占全机读写量分摊磁盘繁忙时间；"
                          "网络按各负载任务实测吞吐占网卡带宽计算。其余部分即其他程序占用，"
                          "其中也包含虚拟化宿主机的 CPU 抢占（steal）与 IO 等待。",
                          size=9, color="6B7480")

                # ---------------- 分时段：每段一张“资源 × 口径”表 + 四格曲线
                doc.h2("分时段明细")
                doc.p("每段给出该段内“资源 × 口径”的平均值与峰值，并附该段的四类资源利用率曲线"
                      "（全部资源 / 模拟负载 / 其他程序三条线同格对比）。段头、表题与图注均标明"
                      "该段的实际起止时刻，可直接与概览页曲线对照。", size=9.5, color="4A5568")
                for si, seg in enumerate(plan_res["segments"]):
                    a, b = seg["start_unix"], seg["end_unix"]
                    self._progress(exp_id, 85.0 + 11.0 * si / float(max(1, plan_res["count"])),
                                   "正在统计第 %d/%d 段资源利用率"
                                   % (seg["index"], plan_res["count"]), None, force=True)
                    doc.h3("第 %d 段  %s ~ %s（%s）"
                           % (seg["index"], _fmt_ts(a, tz), _fmt_ts(b, tz),
                              _duration_text(seg["span_sec"])))
                    seg_util = utilization_series(self.store, run_id, int(round(b - a)) or 60, b,
                                                  max_points=600, start_ts=a)
                    by_key = dict((s2["key"], s2) for s2 in seg_util.get("series") or [])
                    util_rows = []
                    for label, base in (("CPU", "cpu"), ("内存", "memory"),
                                        ("磁盘", "disk"), ("网络", "network")):
                        all_s = by_key.get(base) or {}
                        load_s = by_key.get(base + "_load") or {}
                        other_s = by_key.get(base + "_other") or {}
                        if not (all_s or load_s or other_s):
                            continue
                        util_rows.append([
                            label, _num(all_s.get("avg")), _num(all_s.get("max")),
                            _num(load_s.get("avg")), _num(load_s.get("max")),
                            _num(other_s.get("avg")), _num(other_s.get("max")),
                        ])
                    panels = _util_panels(seg_util)
                    if not util_rows and not panels:
                        doc.p("该段内没有资源利用率采样（任务可能在该时段未运行或已暂停）。",
                              size=9, color="6B7480")
                        continue
                    doc.caption(tbl("第 %d 段各类资源利用率（%s）"
                                    % (seg["index"], _fmt_range(a, b, tz))))
                    if util_rows:
                        doc.table(["资源", "全部平均(%)", "全部峰值(%)", "模拟负载平均(%)",
                                   "模拟负载峰值(%)", "其他程序平均(%)", "其他程序峰值(%)"],
                                  util_rows, widths=[0.8, 1.0, 1.0, 1.1, 1.1, 1.1, 1.1],
                                  font_size=8.5)
                    else:
                        doc.p("（该段没有资源利用率采样。）", size=9, color="6B7480")
                    if panels:
                        chart = os.path.join(chart_dir, "util_%02d.png" % seg["index"])
                        try:
                            panel_chart(chart, "第 %d 段  各类资源利用率（%%）" % seg["index"],
                                        panels, x_range=(a, b), tz=tz, x_label="时刻", row_height=320,
                                        subtitle="%s (%s)" % (_fmt_range(a, b, tz), _tz_ascii(tz)))
                            doc.image(chart, caption=figure("第 %d 段各类资源利用率曲线（%s）"
                                                           % (seg["index"], _fmt_range(a, b, tz))))
                        except Exception as exc:            # noqa: BLE001
                            self.log.warning("分时段利用率曲线失败(第 %d 段): %s", seg["index"], exc)

            blocks_at("curves_res")
            # ------------------------------------------------------------ 目标与实际
            chapter("目标与实际负载")
            doc.p("达标判定依据：CPU ±5 个百分点；内存 ±5% 或 ±64 MiB（取较大者）；IO/网络 ±10%；"
                  "连续 60 秒处于容差内判定为稳定。")
            rows = []
            for task in overview["tasks"]:
                ok = "达标" if task["stable"] else ("未达标" if task["actual_value"] is not None else "无数据")
                rows.append([
                    task["task_id"], _type_text(task["load_type"]),
                    _num(task["target_value"]), _num(task["actual_value"]), ok,
                    task["error_code"] or "",
                ])
            if not rows:
                rows = [["（无任务）", "", "", "", "", ""]]
            doc.table(["任务 ID", "类型", "目标值", "实际值", "判定", "错误码"], rows,
                      widths=[1.1, 0.9, 1.2, 1.2, 0.9, 1.5], font_size=8.5)

            blocks_at("overhead")
            # ------------------------------------------------ 附录：软件自身开销
            if "overhead" in sections:
                self._progress(exp_id, 96.0, "正在统计测试软件自身开销", None, force=True)
                doc.page_break()
                doc.h1("附录  测试软件自身开销与数据规模")
                doc.p("本附录回答一个现场最容易被追问的问题：这些测试数据是自己采得准，"
                      "还是采集软件本身把机器拖住了？表内数值来自运行期每分钟落库的一条自检记录"
                      "（与业务采样同一条写入路径、同一时间标准），统计区间为 %s。"
                      % _fmt_range(p_start, p_end, tz))
                stat = _overhead_stats(self.store, run_id, p_start, p_end)
                sample_sec = cfg.get("sample_interval_sec") or 3
                rows = _overhead_rows(stat, sample_sec)
                if rows:
                    doc.caption(tbl("测试软件自身开销（%s）" % _fmt_range(p_start, p_end, tz)))
                    doc.table(["项目", "平均", "最小", "峰值", "说明"], rows,
                              widths=[1.9, 1.0, 1.0, 1.0, 2.6], font_size=8.5)
                    doc.p("判读口径：⓪ 本软件每 60 秒把窗口内的写入耗时与行数汇总成一条自检记录，"
                          "表中“平均 / 最小 / 峰值”即对这些自检记录取统计；"
                          "①“单批写入耗时”是每 %s 秒一次的采样批量写库耗时，"
                          "占采样周期的比例即采集链路的时间占比，低于 5%% 时对业务无感；"
                          "②“本软件 CPU / 内存”只统计本软件进程树（含各负载工作进程），"
                          "与概览页“模拟负载”口径一致；③“数据库体积”含 WAL，"
                          "体积增速用于估算 %s 天保留期的磁盘占用。"
                          % (sample_sec, cfg.get("retention_days") or 30),
                          size=9, color="4A5568")
                else:
                    doc.p("（本次运行没有留下自检记录：1.10.0 起才按分钟记录该数据；"
                          "旧版本运行的报告只给出下面的数据规模。）", size=9, color="6B7480")

                volume = _data_volume(self.store, run_id, p_start, p_end)
                if volume:
                    doc.caption(tbl("本次运行的数据规模（%s）" % _fmt_range(p_start, p_end, tz)))
                    doc.table(["项目", "数值"], volume, widths=[2.6, 4.4], font_size=9)
                doc.p("说明：本软件的全部统计都从本地 SQLite 聚合得到，报告里的均值、分位值、"
                      "单元数与页面曲线同源同口径，可被逐条复算。",
                      size=9, color="6B7480")

            blocks_at("end")
            doc.spacer(6)
            doc.p("—— 报告结束 ——", align="center", size=9, color="6B7480")
        finally:
            try:
                doc.save(path)
            finally:
                shutil.rmtree(chart_dir, ignore_errors=True)
        return path

    # ----------------------------------------------------------------- 审计报告
    def export_audit(self, fmt="csv", limit=20000):
        """导出审计记录（页面只展示最近 10 条，全量通过本导出查看）。"""
        fmt = str(fmt or "csv").lower()
        if fmt not in ("csv", "xlsx"):
            raise LoadsimError(ErrorCode.BAD_REQUEST, "审计报告仅支持 csv / xlsx", field="format")
        directory = self._export_dir({})
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "loadsim_audit_%s.%s" % (iso_compact(), fmt))
        items = self.store.list_audit(int(limit or 20000))
        header = ["时间", "时间戳", "操作者", "动作", "对象", "详情"]

        def detail(item):
            try:
                return json.dumps(item.get("detail") or {}, ensure_ascii=False)
            except (TypeError, ValueError):
                return ""

        if fmt == "csv":
            csvx.write_rows(path, header,
                            [[it.get("ts"), it.get("ts_unix"), it.get("actor") or "",
                              it.get("action"), it.get("object") or "", detail(it)] for it in items])
            return path

        wb = Workbook(path)
        try:
            wb.add_sheet("Audit", header,
                         [[it.get("ts"), it.get("ts_unix"), it.get("actor") or "",
                           it.get("action"), it.get("object") or "", detail(it)] for it in items],
                         widths=[24, 16, 14, 22, 26, 60])
        finally:
            wb.close()
        return path

    # ----------------------------------------------------------------- JSON
    def export_json(self, run_id, options=None):
        options = options or {}
        path = self._target_path(run_id, "json")
        overview = run_overview(self.store, run_id)
        payload = {
            "schema": "loadsim-export-1.0",
            "generated_at": to_iso(time.time()),
            "overview": overview,
            "events": self.store.list_events(run_id, limit=5000),
            "work_units": [
                dict(u, duration_s=round(float(u.get("duration_us") or 0) / 1e6, 1))
                for u in self.store.iter_work_units(
                    run_id, max_rows=int(options.get("max_rows") or 200000))
            ],
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
        return path



def _cn_num(n):
    """章节序号：1 -> 一，11 -> 十一。"""
    digits = "零一二三四五六七八九"
    n = int(n)
    if n <= 0:
        return str(n)
    if n < 10:
        return digits[n]
    if n == 10:
        return "十"
    if n < 20:
        return "十" + digits[n - 10]
    if n < 100:
        tens, ones = divmod(n, 10)
        return digits[tens] + "十" + (digits[ones] if ones else "")
    return str(n)


#: 分时段口径的中文名
_PERIOD_LABELS = {"1h": "1 小时", "12h": "12 小时", "24h": "24 小时", "1w": "1 周"}


def _period_label(key):
    return _PERIOD_LABELS.get(str(key or "").lower(), "1 小时")


#: 曲线配色（逐核 / 多资源曲线循环取用）
_CORE_COLORS = (
    (36, 110, 210), (222, 132, 40), (30, 160, 150), (176, 84, 196),
    (214, 74, 92), (86, 148, 60), (120, 118, 220), (196, 152, 40),
    (60, 156, 196), (150, 96, 64), (96, 176, 110), (188, 96, 150),
)


def _core_color(idx):
    return _CORE_COLORS[int(idx) % len(_CORE_COLORS)]


#: 报告“分时段”章节的段数上限：超过则按整倍数合并，避免一周粒度撑成几百页
CURVE_SEGMENT_LIMIT = 24

#: 曲线图里的指标短名：位图字体只支持 ASCII，中文说明写在表格与图注里
_METRIC_CODES = {
    "cpu_percent": "CPU 使用率", "cpu_mhz": "运行主频", "cpu_load_percent": "模拟负载",
    "cpu_other_percent": "其他程序",
    "mem_used_mib": "已用", "mem_load_mib": "模拟负载", "mem_other_mib": "其他程序",
    "disk_util_percent": "使用强度", "disk_read_mbps": "读取", "disk_write_mbps": "写入",
    "io_load_mbps": "模拟负载", "io_other_mbps": "其他程序",
    "net_rx_mbps": "接收", "net_tx_mbps": "发送", "net_load_mbps": "模拟负载",
    "net_other_mbps": "其他程序",
}

#: 资源类别的图表标题（1.10.0 起图内文字与正文同用中文）
_GROUP_CODES = {"CPU": "CPU", "内存": "内存", "磁盘": "磁盘", "网络": "网络"}

#: 利用率序列的中文名（图表图例用）
_UTIL_LABELS = {"cpu": "CPU", "memory": "内存", "disk": "磁盘", "network": "网络"}

#: 量纲的中文写法（图内不再出现 MB/S、MIB 之类的英文缩写）
_UNIT_LABELS = {"%": "%", "mhz": "MHz", "mib": "MiB", "mb/s": "MB/s", "mbps": "Mbps",
                "s": "秒", "ms": "毫秒"}


def _tz_ascii(tz):
    """时区偏移的纯 ASCII 写法（图表位图字体只支持 ASCII）：UTC+08:00。"""
    try:
        offset = datetime.datetime.now(tz).utcoffset() or datetime.timedelta(0)
        total = int(offset.total_seconds())
        sign = "+" if total >= 0 else "-"
        hours, minutes = divmod(abs(total) // 60, 60)
        return "UTC%s%02d:%02d" % (sign, hours, minutes)
    except Exception:                                       # noqa: BLE001
        return "UTC"


def _tz_ctx(cfg):
    """本次测试任务实例所用的时间标准：场景时区（未配置时取设备系统时区）。

    报告里所有时刻都必须走这一处换算：页面按设备时间显示，报告若直接写
    数据库里的 UTC 串（…Z）或按生成报告那台机器的本地时区格式化，
    就会出现“报告比页面早/晚 8 小时”“统计区间与实例起止对不上”。
    """
    from ..schedule import resolve_tz

    name = str((cfg or {}).get("timezone") or "").strip()
    try:
        tz, resolved, fallback = resolve_tz(name)
    except Exception:                                       # noqa: BLE001
        tz, resolved, fallback = None, name, True
    if tz is None:
        tz = datetime.datetime.now().astimezone().tzinfo
    offset_text = _tz_ascii(tz)
    if fallback and name:
        text = "%s（时区名未识别，已回退到设备系统时区 %s）" % (name, offset_text)
    elif name:
        text = "%s（%s）" % (name, offset_text)
    else:
        text = "设备系统时区（%s）" % offset_text
    return tz, text


def _fmt_ts(ts, tz=None, seconds=True):
    """epoch 秒 -> 任务时区下的 “yyyy-mm-dd HH:MM:SS”；空值返回 “-”。"""
    if ts in (None, ""):
        return "-"
    try:
        moment = datetime.datetime.fromtimestamp(float(ts), tz)
    except (TypeError, ValueError, OSError, OverflowError):
        return "-"
    return moment.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def _fmt_range(start, end, tz=None):
    return "%s ~ %s" % (_fmt_ts(start, tz), _fmt_ts(end, tz))


def _to_unix(value):
    """ISO 串 / epoch 秒 -> epoch 秒；空值或无法解析返回 None。"""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        got = from_iso(str(value))
        return float(got) if got is not None else None
    except Exception:                                       # noqa: BLE001
        return None


def _metric_code(metric):
    return _METRIC_CODES.get(metric) or str(metric or "").upper()[:12]


def short_ts(ts, tz=None):
    """epoch 秒 -> 任务时区的时间串（yyyy-mm-dd HH:MM:SS）；空值返回 “-”。"""
    return _fmt_ts(ts, tz)


def _overhead_stats(store, run_id, start, end):
    """汇总 self_metrics：返回 {字段: {avg, min, max, n, first, last}}。"""
    try:
        items = store.list_self_metrics(run_id, start, end)
    except Exception:                                        # noqa: BLE001
        return {}
    out = {}
    for key in ("write_ms", "write_rows", "rows_per_sec", "cpu_percent",
                "rss_mib", "pids", "db_bytes"):
        vals = [float(it[key]) for it in items if it.get(key) is not None]
        if not vals:
            continue
        out[key] = {"avg": sum(vals) / len(vals), "min": min(vals), "max": max(vals),
                    "n": len(vals), "first": vals[0], "last": vals[-1]}
    out["_count"] = {"n": len(items)}
    return out


def _overhead_rows(stat, sample_sec):
    """把自检统计摊成表格行：项目 / 平均 / 最小 / 峰值 / 说明。"""
    if not stat or not stat.get("_count", {}).get("n"):
        return []

    def fmt(key, digits, suffix=""):
        item = stat.get(key)
        if not item:
            return None
        return [_num(round(item["avg"], digits)) + suffix,
                _num(round(item["min"], digits)) + suffix,
                _num(round(item["max"], digits)) + suffix]

    rows = []
    item = fmt("write_ms", 2, " ms")
    if item:
        share = stat["write_ms"]["avg"] / max(1.0, float(sample_sec) * 1000.0) * 100.0
        rows.append(["单批采样写入耗时"] + item +
                    ["每 %s 秒一批；平均占采样周期 %.2f%%" % (sample_sec, share)])
    item = fmt("rows_per_sec", 1, " 行/秒")
    if item:
        rows.append(["采样入库速率"] + item + ["含系统指标与各任务业务指标"])
    item = fmt("cpu_percent", 2, " %")
    if item:
        rows.append(["本软件 CPU 占用（全机）"] + item + ["进程树口径，与概览页“模拟负载”一致"])
    item = fmt("rss_mib", 1, " MiB")
    if item:
        rows.append(["本软件内存占用"] + item + ["常驻内存，含各负载工作进程"])
    item = fmt("pids", 0, " 个")
    if item:
        rows.append(["进程数"] + item + ["守护进程 + 负载工作进程"])
    db = stat.get("db_bytes")
    if db:
        rows.append(["数据库体积",
                     "%.1f MiB" % (db["avg"] / 1048576.0),
                     "%.1f MiB" % (db["min"] / 1048576.0),
                     "%.1f MiB" % (db["max"] / 1048576.0),
                     "含 WAL；跨度为所选统计区间"])
    if not rows:
        return []
    rows.append(["自检记录条数", str(stat["_count"]["n"]), "-", "-",
                 "运行期每分钟一条，缺记录说明当时任务未运行"])
    return rows


def _data_volume(store, run_id, start, end):
    """数据规模：采样行数、业务单元数、库体积与折算增速。"""
    rows = []
    try:
        cur = store._query(
            "SELECT COUNT(*) AS n FROM samples WHERE run_id=? AND ts_unix>=? AND ts_unix<=?",
            (run_id, float(start), float(end))
        )[0]
        rows.append(["采样记录行数", "%d 行" % int(cur["n"] or 0)])
    except Exception:                                        # noqa: BLE001
        pass
    try:
        cur = store._query(
            "SELECT COUNT(*) AS n FROM work_units WHERE run_id=? AND start_unix>=? AND start_unix<=?",
            (run_id, float(start), float(end))
        )[0]
        rows.append(["业务单元记录数", "%d 个" % int(cur["n"] or 0)])
    except Exception:                                        # noqa: BLE001
        pass
    try:
        size = store.db_size_bytes()
        rows.append(["当前数据库体积", "%.1f MiB（含 WAL）" % (size / 1048576.0)])
        span = max(1.0, float(end) - float(start))
        per_day = size / span * 86400.0 / 1048576.0
        rows.append(["按本区间折算日增", "%.1f MiB/天" % per_day])
    except Exception:                                        # noqa: BLE001
        pass
    return rows


def _system_rows(live):
    """把 curve_report 的结果摊成“类别 / 指标 / 平均 / 最小 / 最大 / P95 / 点数 / 单位”行。"""
    rows = []
    for group in live.get("groups") or []:
        for item in group.get("rows") or []:
            rows.append([group["group"], item["label"], _num(item.get("avg")),
                         _num(item.get("min")), _num(item.get("max")), _num(item.get("p95")),
                         item.get("n"), item.get("unit")])
    return rows


def _live_panels(live):
    """一段区间内的多面板图：同类资源按“量纲”分格，再加业务单元吞吐与平均耗时两格。

    必须按量纲分格：CPU 利用率（%）与主频（MHz）同格时，3000 多 MHz 会把 55% 压成一条贴底直线，
    磁盘的“使用强度（%）”与“读写量（MB/s）”同理。
    """
    panels = []
    for group in live.get("groups") or []:
        buckets = {}
        order = []
        for item in group.get("rows") or []:
            unit = str(item.get("unit") or "")
            if unit not in buckets:
                buckets[unit] = []
                order.append(unit)
            buckets[unit].append(item)
        for unit in order:
            series_list = []
            for idx, item in enumerate(buckets[unit]):
                pts = (live.get("series") or {}).get(item["metric"]) or []
                if not pts:
                    continue
                series_list.append({"label": _metric_code(item["metric"]),
                                    "points": _thin(pts, 700),
                                    "color": _core_color(idx), "width": 1.5})
            if not series_list:
                continue
            title = _GROUP_CODES.get(group["group"], "指标")
            if len(order) > 1 and unit:
                title = "%s（%s）" % (title, _UNIT_LABELS.get(unit.lower(), unit))
            panels.append({"title": title, "series": series_list,
                           "y_range": (0, 100) if unit == "%" else None})
    rate_series, time_series = [], []
    for idx, task in enumerate(live.get("tasks") or []):
        tid = str(task.get("task_id") or "")
        series_map = task.get("series") or {}
        if series_map.get("unit_rate"):
            rate_series.append({"label": tid.upper()[:10],
                                "points": _thin(series_map["unit_rate"], 700),
                                "color": _core_color(idx), "width": 1.5})
        if series_map.get("unit_avg_us"):
            time_series.append({
                "label": tid.upper()[:10],
                "points": _thin([(t, (v or 0) / 1e6) for t, v in series_map["unit_avg_us"]], 700),
                "color": _core_color(idx), "width": 1.5})
    if rate_series:
        panels.append({"title": "业务单元速率（个/秒）", "series": rate_series})
    if time_series:
        panels.append({"title": "业务单元平均完成耗时（秒）", "series": time_series})
    return panels


def _util_panels(util):
    """一段区间内的利用率多面板图：CPU / 内存 / 磁盘 / 网络各一格，每格三条口径。"""
    by_key = dict((s.get("key"), s) for s in (util.get("series") or []))
    panels = []
    for key, code in (("cpu", "CPU"), ("memory", "内存"),
                      ("disk", "磁盘"), ("network", "网络")):
        series_list = []
        for suffix, label, color, dash in (
                ("", "全部资源", (36, 110, 210), False),
                ("_load", "模拟负载", (222, 132, 40), False),
                ("_other", "其他程序", (30, 160, 150), True)):
            item = by_key.get(key + suffix) or {}
            pts = [(p["ts_unix"], p["value"]) for p in item.get("points") or []]
            if not pts:
                continue
            series_list.append({"label": label, "points": _thin(pts, 700),
                                "color": color, "width": 1.6, "dash": dash})
        if series_list:
            panels.append({"title": "%s利用率（%%）" % code, "series": series_list,
                           "y_range": (0, 100), "y_fmt": "%.0f"})
    return panels


def _task_segment_rows(store, run_id, tasks, start, end):
    """某一段内各任务的单元数 / 平均完成耗时 / 实时吞吐 / 成功率。

    走 ``unit_stats_range``（5 分钟缓存格 + 两端回原始表补齐），
    千万行库上也是毫秒级；这里不算分位数，避免逐段扫原始表把报告拖慢。
    """
    rows = []
    span = max(1e-6, float(end) - float(start))
    for task in tasks or []:
        tid = task.get("task_id")
        if not tid:
            continue
        try:
            agg = store.unit_stats_range(run_id, start, end, tid)
        except Exception:                                   # noqa: BLE001
            agg = {}
        count = int(agg.get("n") or 0)
        if not count:
            continue
        avg_us = float(agg.get("dur_sum_us") or 0) / count
        ok = int(agg.get("ok_n") or 0)
        rows.append([tid, _type_text(task.get("load_type")), count, _sec(avg_us),
                     _num(round(count / span, 3)), _num(round(ok * 100.0 / count, 2))])
    return rows


def _template_range(tpl, overview):
    """报告统计区间：模版指定优先，其次运行自身起止，最后退化为近 1 小时。"""
    def conv(value):
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
        try:
            got = from_iso(str(value))
            return float(got) if got is not None else None
        except Exception:                                   # noqa: BLE001
            return None

    start = conv(tpl.get("start"))
    end = conv(tpl.get("end"))
    if start is None:
        start = conv(overview.get("start_ts"))
    if end is None:
        end = conv(overview.get("end_ts"))
    now = time.time()
    if start is None:
        start = now - 3600.0
    if end is None or end <= start:
        end = now if now > start else float(start) + 60.0
    return float(start), float(end)


def _window_text(win):
    """生效时间段的自然语言描述（报告用）。"""
    mode = (win or {}).get("mode") or "always"
    if mode == "always":
        return "一直有效（手动启停）"
    if mode == "absolute":
        return "绝对时间段 %s ~ %s" % (win.get("start_datetime"), win.get("end_datetime"))
    days = win.get("days") or []
    return "每周循环 %s %s-%s%s" % (
        days_cn(days), win.get("start_time"), win.get("end_time"),
        "（跨午夜）" if win.get("cross_midnight") else "")


def _hardware_info(cfg):
    """本服务器主要配置：处理器 / 内存 / 存储 / 网络 / 操作系统。"""
    from ..hostinfo import hardware

    paths = [os.path.dirname(os.path.abspath(str(cfg.get("data_dir") or ".")))
             if cfg.get("data_dir") else "", cfg.get("export_dir") or ""]
    try:
        hw = hardware([p for p in paths if p])
    except Exception:                                       # noqa: BLE001
        hw = {}
    cpu = hw.get("cpu") or {}
    mem = hw.get("memory") or {}
    storage = hw.get("storage") or {}
    net = hw.get("network") or {}
    os_info = hw.get("os") or {}
    disks = storage.get("disks") or []
    nics = net.get("nics") or []
    rows = [
        ["主机名", hw.get("hostname") or "-"],
        ["操作系统", os_info.get("name") or "-"],
        ["内核版本", os_info.get("kernel") or "-"],
        ["系统架构", "%s（%s）" % (os_info.get("arch") or "-", os_info.get("machine") or "-")],
        ["处理器型号", cpu.get("model") or "-"],
        ["CPU 插槽 / 物理核 / 逻辑核", "%s / %s / %s" % (
            cpu.get("sockets") or 1, cpu.get("physical_cores") or "-", cpu.get("logical_cores") or "-")],
        ["标称主频", ("%s MHz" % _num(cpu.get("mhz"))) if cpu.get("mhz") else "-"],
        ["NUMA 节点", str(cpu.get("numa_nodes") or 1)],
        ["调频策略", cpu.get("governor") or "-"],
        ["内存容量", ("%s MiB（约 %.1f GiB）" % (_num(mem.get("total_mib")),
                                              float(mem.get("total_mib") or 0) / 1024.0))
         if mem.get("total_mib") else "-"],
        ["存储设备", "%d 块，合计 %.1f GiB" % (len(disks),
                                           float(storage.get("total_bytes") or 0) / 1073741824.0)
         if disks else "-"],
        ["网络接口", "%d 个，合计 %s Mbps" % (len(nics), _num(net.get("total_mbps")))
         if nics else "-"],
        ["业务网卡", "、".join("%s(%s)" % (n.get("name"), n.get("speed_mbps") or "?")
                             for n in nics[:6]) or "-"],
    ]
    return rows

def _flatten(obj, prefix="", out=None):
    out = out if out is not None else []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key.startswith("_"):
                continue
            _flatten(value, "%s.%s" % (prefix, key) if prefix else str(key), out)
    elif isinstance(obj, (list, tuple)):
        for idx, value in enumerate(obj):
            _flatten(value, "%s[%d]" % (prefix, idx), out)
    else:
        out.append([prefix, "" if obj is None else obj])
    return out


def _schedule_text(sched):
    mode = sched.get("mode", "always")
    if mode == "always":
        return "一直有效"
    if mode == "absolute":
        return "绝对时间段 %s ~ %s" % (sched.get("start_datetime"), sched.get("end_datetime"))
    return "每周循环 %s %s-%s%s" % (
        days_cn(sched.get("days") or []), sched.get("start_time"), sched.get("end_time"),
        "（跨午夜）" if sched.get("cross_midnight") else "")


def _target_text(task):
    """目标值口径：统一为“每秒业务单元数（个/秒）”。"""
    from ..units import RATE_UNIT

    t = task.get("target") or {}
    kind = task.get("type")
    rate = t.get("unit_rate")
    if kind == "network" and str(t.get("role") or "client") == "server":
        return "%s 服务端 %s:%s（Keep-Alive，响应 %s 字节）" % (
            t.get("protocol"), t.get("bind_host"), t.get("remote_port") or t.get("local_port"),
            t.get("response_bytes"))
    head = ("%s %s" % (_num(rate), RATE_UNIT)) if rate is not None else "-"
    if kind == "compute":
        return "%s / %s / %s 进程 × %s 线程" % (head, t.get("mode"),
                                              t.get("workers") or "自动", t.get("threads") or 1)
    if kind == "memory":
        return "%s / %s / %s KiB / %s 线程" % (head, t.get("access_mode"), t.get("block_kib"),
                                              t.get("concurrency") or 1)
    if kind == "io":
        return "%s / %s / %s KiB / %s" % (head, t.get("pattern"), t.get("block_kib"),
                                          t.get("directory"))
    return "%s / %s %s:%s / %s 连接" % (head, t.get("protocol"), t.get("remote_host"),
                                       t.get("remote_port"), t.get("connections"))


def _work_unit_text(task):
    from .. import units as unit_defs

    wu = task.get("work_unit") or {}
    kind = task.get("type")
    if kind == "compute":
        return "%s 次模乘累加" % _num(wu.get("unit_ops") or unit_defs.COMPUTE_UNIT_OPS)
    if kind == "io":
        return "%s 次 %s" % (_num(wu.get("unit_ops") or unit_defs.IO_UNIT_OPS), "4 KiB 随机写")
    if kind == "network":
        return "%s 次 HTTP GET" % _num(wu.get("unit_reqs") or unit_defs.NET_UNIT_REQS)
    total = int(wu.get("unit_bytes") or unit_defs.MEMORY_UNIT_BYTES)
    return "对 %s 连续块顺序读写一遍" % unit_defs.human_bytes(total // 2)


def _type_text(kind):
    return {"compute": "计算型", "memory": "内存型", "io": "IO 型", "network": "网络型"}.get(kind, kind)


def _sec(us):
    """微秒 -> 秒字符串（保留 1 位小数）；无数据时返回空串。"""
    if us is None:
        return ""
    try:
        return "%.1f" % (float(us) / 1000000.0)
    except (TypeError, ValueError):
        return ""


def _thin(points, limit):
    """把序列等距抽稀到 limit 个点以内（报告图不需要上万个点）。"""
    pts = [(float(x), float(y)) for x, y in (points or []) if y is not None]
    step = max(1, int(round(len(pts) / float(limit or 1)))) if limit else 1
    return pts[::step] if step > 1 else pts


def _sec_text(sec):
    """曲线粒度写成中文（3 秒 / 1 分钟 / 3 分钟 / 1 小时）。"""
    try:
        value = int(sec)
    except (TypeError, ValueError):
        return "-"
    if value < 60:
        return "%d 秒" % value
    if value < 3600:
        return "%d 分钟" % (value // 60)
    return "%d 小时" % (value // 3600)


def _num(value):
    if value is None:
        return "-"
    if isinstance(value, float):
        return ("%.2f" % value).rstrip("0").rstrip(".")
    return str(value)


def _freq_source_text(store, run_id, start=None, end=None):
    """报告里用的主频数据来源说明：取该时段第一条带 source 标记的主频采样。"""
    try:
        rows = store.query_freq_samples(run_id, start, end, limit=50)
    except Exception:                                       # noqa: BLE001
        return "未记录"
    for row in rows:
        source = row.get("source")
        if source:
            try:
                from ..cpufreq import SOURCE_LABELS

                return SOURCE_LABELS.get(source) or source
            except Exception:                               # noqa: BLE001
                return source
    return "未记录（1.9.15 之前采集的数据没有来源标记，无法判断是否为实测值）"


def _duration_text(seconds):
    if not seconds:
        return "-"
    seconds = float(seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h:
        return "%d 小时 %d 分 %d 秒" % (h, m, s)
    if m:
        return "%d 分 %d 秒" % (m, s)
    return "%d 秒" % s

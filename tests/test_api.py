"""REST API 与导出服务集成测试（真实启动 HTTP 服务）。"""

import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.daemon import Daemon

SCENARIO = {
    "scenario_id": "api-test-001",
    "name": "API 测试场景",
    "timezone": "Asia/Shanghai",
    "sample_interval_sec": 1,
    "control_interval_sec": 1,
    "tasks": [
        {"task_id": "cpu-api", "type": "compute",
         "target": {"unit_rate": 20, "mode": "integer", "workers": 1, "threads": 2,
                    "ramp_sec": 0, "max_in_flight": 32, "request_timeout_ms": 30000},
         "work_unit": {"unit_ops": 50000},
         "control": {"period_sec": 1, "tolerance": 30, "settle_sec": 5}}
    ],
}


def _base(tmp, token=""):
    return {
        "data_dir": tmp,
        "log_dir": os.path.join(tmp, "logs"),
        "export_dir": os.path.join(tmp, "exports"),
        "log_level": "WARNING",
        "retention_days": 0,
        "db_path": os.path.join(tmp, "db.sqlite"),
        "pid_file": os.path.join(tmp, "pid"),
        "api": {"host": "127.0.0.1", "port": 0, "token": token},
    }


class _Client(object):
    def __init__(self, port, token=""):
        self.base = "http://127.0.0.1:%d" % port
        self.token = token

    def call(self, path, method="GET", body=None, raw=False):
        data = None
        headers = {"Content-Type": "application/json", "X-Loadsim-Actor": "test"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = resp.read()
                if raw:
                    return resp.status, payload
                return resp.status, json.loads(payload.decode("utf-8")) if payload else {}
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            try:
                return exc.code, json.loads(payload.decode("utf-8"))
            except ValueError:
                return exc.code, {"raw": payload.decode("utf-8", "replace")}


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_api_")
        self.daemon = Daemon(_base(self.tmp, token="test-token-123"), httpd_port=0)
        self.daemon.start()
        port = self.daemon.httpd.server_address[1]
        self.client = _Client(port, token="test-token-123")

    def tearDown(self):
        try:
            self.daemon.shutdown()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)
    def test_series_time_window(self):
        """曲线支持 实时（5 分钟）/ 1 小时 / 1 天 / 1 周粒度（服务端按桶聚合）。"""
        from loadsim import api as api_mod

        self.assertEqual(api_mod.SERIES_WINDOWS,
                         {"realtime": 300, "1h": 3600, "12h": 43200,
                          "1d": 86400, "1w": 604800, "30d": 2592000})
        status, run = self.client.call("/api/v1/runs", "POST", {"scenario": SCENARIO})
        self.assertIn(status, (200, 201), run)
        run_id = run["run_id"]
        self.client.call("/api/v1/runs/%s/stop" % run_id, "POST")
        for win, sec in (("realtime", 300), ("1h", 3600), ("12h", 43200),
                         ("1d", 86400), ("1w", 604800), ("30d", 2592000)):
            status, body = self.client.call(
                "/api/v1/runs/%s/series?metric=cpu_percent&window=%s" % (run_id, win))
            self.assertEqual(status, 200, body)
            self.assertEqual(body["window_sec"], sec)
            self.assertGreaterEqual(body["bucket_sec"], 1)
            # 连续型指标下发给前端时带标记，前端据此强制用平滑面积折线
            self.assertTrue(body["continuous"])
            self.assertIn(body["axis_unit"], ("秒", "分钟", "小时"))
            self.assertIn("points", body)
        # 实时视图的固定粒度为 3 秒（=采集间隔，横坐标按秒刻度）
        status, body = self.client.call(
            "/api/v1/runs/%s/series?metric=cpu_percent&window=realtime" % run_id)
        self.assertEqual(body["bucket_sec"], 3)
        self.assertEqual(body["axis_unit"], "秒")
        self.client.call("/api/v1/runs/" + run_id, "DELETE")

    def test_internal_error_returns_trace_id_and_logs(self):
        """未处理异常：响应带 trace_id，日志（loadsim-error.log）记录请求上下文与堆栈。"""
        from loadsim import api as api_mod
        from loadsim.logutil import setup_logging

        setup_logging(os.path.join(self.tmp, "logs"), "WARNING", console=False)
        original = api_mod.Handler._route

        def boom(self_, *args, **kwargs):
            raise RuntimeError('near "ON": syntax error')

        api_mod.Handler._route = boom
        try:
            status, body = self.client.call("/api/v1/runs", "POST", {"profile": {"name": "x"}})
        finally:
            api_mod.Handler._route = original
        self.assertEqual(status, 500, body)
        err = body["error"]
        self.assertEqual(err["code"], "INTERNAL_ERROR")
        self.assertTrue(err.get("trace_id"), err)
        self.assertIn("trace_id=" + err["trace_id"], err["message"])
        time.sleep(0.3)
        log_path = os.path.join(self.tmp, "logs", "loadsim-error.log")
        with io.open(log_path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn(err["trace_id"], text)
        self.assertIn("POST /api/v1/runs", text)
        self.assertIn("near", text)


    def test_health_and_system(self):
        status, body = self.client.call("/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        status, body = self.client.call("/api/v1/system")
        self.assertEqual(status, 200)
        self.assertIn("capabilities", body)
        # 概览页设备系统时间
        st = body.get("server_time") or {}
        self.assertTrue(st.get("local"), st)
        self.assertGreater(st.get("epoch") or 0, 0)
        self.assertTrue(st.get("tz") is not None)
        self.assertIn("storage", body)

    def test_invalid_scenario(self):
        status, body = self.client.call("/api/v1/runs", "POST",
                                        {"scenario": {"scenario_id": "x", "tasks": []}})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "CFG_VALIDATION_FAILED")

    def test_index_page(self):
        status, payload = self.client.call("/", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"loadsim", payload)
        status, payload = self.client.call("/app.js", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"loadsim", payload)

    def test_full_flow(self):
        status, run = self.client.call("/api/v1/runs", "POST", {"scenario": SCENARIO})
        self.assertEqual(status, 201, run)
        run_id = run["run_id"]
        self.assertEqual(run["status"], "running")

        time.sleep(8.0)  # 业务单元按目标时长折算，多跑几秒以产生足够的业务单元样本
        status, detail = self.client.call("/api/v1/runs/%s" % run_id)
        self.assertEqual(status, 200)
        self.assertEqual(detail["status"], "running")
        self.assertGreater(detail["units_total"], 0)

        # 运行中调整目标
        status, res = self.client.call("/api/v1/runs/%s/targets" % run_id, "POST",
                                       {"tasks": [{"task_id": "cpu-api", "unit_rate": 35}]})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["results"][0]["target"]["unit_rate"], 35)

        # 曲线
        status, series = self.client.call(
            "/api/v1/runs/%s/series?metric=cpu_percent&task_id=cpu-api" % run_id)
        self.assertEqual(status, 200)
        self.assertGreater(len(series["points"]), 0)

        # 采样与业务单元
        status, samples = self.client.call("/api/v1/runs/%s/samples?limit=100" % run_id)
        self.assertEqual(status, 200)
        self.assertGreater(samples["count"], 0)
        status, units = self.client.call("/api/v1/runs/%s/workunits?limit=20" % run_id)
        self.assertEqual(status, 200)
        self.assertGreater(units["total"], 0)

        # 对比段
        now = time.time()
        status, seg = self.client.call("/api/v1/runs/%s/segments" % run_id, "POST",
                                       {"name": "段A", "start": now - 4, "end": now - 1})
        self.assertEqual(status, 201, seg)
        status, segs = self.client.call("/api/v1/runs/%s/segments" % run_id)
        self.assertEqual(len(segs["items"]), 1)
        status, compare = self.client.call("/api/v1/runs/%s/compare" % run_id)
        self.assertEqual(status, 200)
        self.assertEqual(compare["items"][0]["name"], "段A")

        # 多时间段对比：1.9.17 起改为异步作业（202 + 作业号 + 轮询进度），
        # 千万行的运行统计一次要十几秒，同步接口会被前端 30 秒超时打断
        now2 = time.time()
        status, cmp2 = self.client.call(
            "/api/v1/runs/%s/compare" % run_id, "POST",
            {"ranges": [{"start": now2 - 8, "end": now2 - 4},
                        {"start": now2 - 4, "end": now2}]})
        self.assertEqual(status, 202, cmp2)
        job_id = cmp2["job_id"]
        deadline = time.time() + 20
        job = None
        while time.time() < deadline:
            status, job = self.client.call("/api/v1/jobs/%s" % job_id)
            self.assertEqual(status, 200)
            if job["status"] in ("done", "failed", "stopped"):
                break
            time.sleep(0.2)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["progress"], 100.0)
        items = job["result"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["index"], 1)
        self.assertEqual(items[1]["name"], "时间段 2")
        # 结束时间不晚于开始时间应被拒绝
        status, bad = self.client.call(
            "/api/v1/runs/%s/compare" % run_id, "POST",
            {"ranges": [{"start": now2, "end": now2 - 1}]})
        self.assertEqual(status, 400, bad)

        # 快速开始可复用历史运行的测试任务配置
        status, cfgrow = self.client.call("/api/v1/runs/%s/config" % run_id)
        self.assertEqual(status, 200)
        self.assertEqual(cfgrow["scenario"]["scenario_id"], "api-test-001")

        # 导出
        for fmt in ("csv", "xlsx", "docx"):
            status, exp = self.client.call("/api/v1/runs/%s/exports" % run_id, "POST",
                                           {"format": fmt})
            self.assertEqual(status, 202, exp)
            exp_id = exp["id"]
            deadline = time.time() + 90
            row = None
            while time.time() < deadline:
                status, row = self.client.call("/api/v1/exports/%s" % exp_id)
                if row["status"] in ("done", "failed"):
                    break
                time.sleep(0.5)
            self.assertEqual(row["status"], "done", row)
            self.assertTrue(os.path.exists(row["path"]), row["path"])
            self.assertGreater(os.path.getsize(row["path"]), 1000)
            status, payload = self.client.call("/api/v1/exports/%s/download" % exp_id, raw=True)
            self.assertEqual(status, 200)
            self.assertGreater(len(payload), 1000)

        # 停止
        status, stopped = self.client.call("/api/v1/runs/%s/stop" % run_id, "POST")
        self.assertEqual(status, 200)
        self.assertEqual(stopped["status"], "stopped")
        status, events = self.client.call("/api/v1/runs/%s/events" % run_id)
        types = {e["event_type"] for e in events["items"]}
        self.assertIn("run_stop", types)
        self.assertIn("target_change", types)

        # 审计记录
        status, audit = self.client.call("/api/v1/audit")
        self.assertGreater(len(audit["items"]), 0)

    def test_delete_run(self):
        """历史测试任务可删除；运行中的实例必须先停止。"""
        status, run = self.client.call("/api/v1/runs", "POST",
                                       {"scenario": SCENARIO, "auto_start": False})
        self.assertEqual(status, 201, run)
        run_id = run["run_id"]
        self.assertEqual(run["status"], "created")

        status, listed = self.client.call("/api/v1/runs")
        self.assertTrue(any(r["id"] == run_id for r in listed["items"]))

        status, res = self.client.call("/api/v1/runs/%s" % run_id, "DELETE")
        self.assertEqual(status, 200, res)
        self.assertEqual(res["deleted"], run_id)
        self.assertGreaterEqual(res["counts"]["tasks"], 1)

        status, body = self.client.call("/api/v1/runs/%s" % run_id)
        self.assertEqual(status, 404)
        status, listed = self.client.call("/api/v1/runs")
        self.assertFalse(any(r["id"] == run_id for r in listed["items"]))

    def test_delete_running_run_rejected(self):
        status, run = self.client.call("/api/v1/runs", "POST", {"scenario": SCENARIO})
        self.assertEqual(status, 201, run)
        run_id = run["run_id"]
        try:
            status, body = self.client.call("/api/v1/runs/%s" % run_id, "DELETE")
            self.assertEqual(status, 409, body)
            self.assertEqual(body["error"]["code"], "RUN_STATE_INVALID")
        finally:
            self.client.call("/api/v1/runs/%s/stop" % run_id, "POST")


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_auth_")
        self.daemon = Daemon(_base(self.tmp, token="secret-token-123"), httpd_port=0)
        self.daemon.start()
        self.port = self.daemon.httpd.server_address[1]

    def tearDown(self):
        try:
            self.daemon.shutdown()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_requires_token(self):
        anon = _Client(self.port)
        status, body = anon.call("/api/v1/runs")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "AUTH_REQUIRED")
        # health 不要求认证
        status, _ = anon.call("/api/v1/health")
        self.assertEqual(status, 200)
        # 正确 token
        authed = _Client(self.port, token="secret-token-123")
        status, body = authed.call("/api/v1/runs")
        self.assertEqual(status, 200)
        # 错误 token
        wrong = _Client(self.port, token="bad")
        status, _ = wrong.call("/api/v1/runs")
        self.assertEqual(status, 401)

    def test_http_protocol_and_browser_fallback_assets(self):
        """HTTP 服务使用 1.1（keep-alive），并提供浏览器兼容性兜底脚本与提示节点。"""
        from loadsim import api as api_mod

        self.assertEqual(api_mod.Handler.protocol_version, "HTTP/1.1")
        self.assertEqual(api_mod.Handler.timeout, 30)
        web = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "loadsim", "webui")
        self.assertTrue(os.path.isfile(os.path.join(web, "compat.js")))
        with io.open(os.path.join(web, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('id="boot-fallback"', html)
        self.assertIn('/compat.js', html)
        self.assertLess(html.index("/compat.js"), html.index("/app.js"))


class StatsApiTest(unittest.TestCase):
    """1.9.6 新增：加载速度建议值、按时间段统计、资源使用强度曲线。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_api_stats_")
        self.daemon = Daemon(_base(self.tmp, token="test-token-123"), httpd_port=0)
        self.daemon.start()
        port = self.daemon.httpd.server_address[1]
        self.client = _Client(port, token="test-token-123")

    def tearDown(self):
        try:
            self.daemon.shutdown()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_guidance(self):
        status, body = self.client.call(
            "/api/v1/guidance?mix=compute:60,memory:20,io:10,network:10")
        self.assertEqual(status, 200, body)
        self.assertEqual([t["key"] for t in body["tiers"]], ["low", "medium", "high"])
        mid = body["tiers"][1]
        self.assertEqual(mid["range"], "20%~50%")
        for lt in ("compute", "memory", "io", "network"):
            self.assertIn(lt, mid["rates"])
            self.assertGreater(mid["rates"][lt], 0)
        # 混合加载时计算型建议值要扣除其它业务占用的 CPU
        self.assertGreater(mid["cpu_from_others"], 0.0)
        self.assertLess(mid["rates"]["compute"], body["capacity"]["compute"] * 0.35)
        self.assertTrue(body.get("notes"))
        self.assertEqual(body["rate_unit"], "个/秒")

    def test_guidance_defaults_to_all_types(self):
        status, body = self.client.call("/api/v1/guidance")
        self.assertEqual(status, 200, body)
        self.assertEqual(sorted(body["mix"]), ["compute", "io", "memory", "network"])

    def test_history_ranges(self):
        for key, label in (("1h", "近 1 小时"), ("12h", "近 12 小时"),
                           ("24h", "近 24 小时"), ("1w", "近 1 周"), ("1m", "近 30 天")):
            status, body = self.client.call("/api/v1/stats/history?range=" + key)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["range"], key)
            self.assertEqual(body["label"], label)
            self.assertEqual(body["bucket_sec"], 300)
            self.assertIn(body["coverage_sec"], (0, body["coverage_sec"]))
            self.assertEqual([t["type"] for t in body["types"]],
                             ["compute", "memory", "io", "network"])
            self.assertEqual(len(body["ranges"]), 5)
        # 非法 range 回落到近 1 小时，不报错
        status, body = self.client.call("/api/v1/stats/history?range=bad")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["range"], "1h")

    def test_history_custom_range(self):
        # 自定义时段：精确到分钟，后端把起止对齐到整分钟再统计
        now = int(time.time() // 60) * 60
        start = now - 3600
        end = now
        status, body = self.client.call(
            "/api/v1/stats/history?range=custom&start=%d&end=%d" % (start, end))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["range"], "custom")
        self.assertEqual(body["label"], "自定义时段")
        self.assertEqual(body["start_ts"] % 60, 0)
        self.assertEqual(body["end_ts"] % 60, 0)
        self.assertEqual([t["type"] for t in body["types"]],
                         ["compute", "memory", "io", "network"])
        # 缺省起止时自定义回落到 1 小时，不报错
        status, body = self.client.call("/api/v1/stats/history?range=custom")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["range"], "1h")

    def test_utilization_series(self):
        status, run = self.client.call("/api/v1/runs", "POST", {"scenario": SCENARIO})
        self.assertIn(status, (200, 201), run)
        run_id = run["run_id"]
        try:
            deadline = time.time() + 20
            keys = []
            body = {}
            while time.time() < deadline:
                time.sleep(1.0)
                status, body = self.client.call(
                    "/api/v1/runs/%s/utilization?window=1h&max_points=120" % run_id)
                self.assertEqual(status, 200, body)
                self.assertEqual(body["window_sec"], 3600)
                keys = [s["key"] for s in body["series"]]
                if any(s["points"] for s in body["series"]):
                    break
            self.assertTrue(keys)
            self.assertEqual(keys, ["cpu", "memory", "disk", "network",
                                    "cpu_load", "memory_load", "disk_load", "network_load",
                                    "cpu_other", "memory_other", "disk_other", "network_other"])
            scopes = dict((s["key"], s["scope"]) for s in body["series"])
            self.assertEqual(scopes["cpu"], "all")
            self.assertEqual(scopes["cpu_load"], "load")
            self.assertEqual(scopes["cpu_other"], "other")
            self.assertEqual(scopes["network_load"], "load")
            for s in body["series"]:
                self.assertEqual(s["unit"], "%")
                for point in s["points"]:
                    self.assertGreaterEqual(point["value"], 0.0)
                    self.assertLessEqual(point["value"], 100.0)
            # 归因口径可相加：模拟负载 + 其他程序 ≈ 全机值
            latest = dict((s["key"], s["latest"]) for s in body["series"])
            if None not in (latest.get("cpu"), latest.get("cpu_load"), latest.get("cpu_other")):
                self.assertAlmostEqual(latest["cpu_load"] + latest["cpu_other"],
                                       latest["cpu"], delta=2.0)
            self.assertIn("mem_total_mib", body["totals"])
        finally:
            self.client.call("/api/v1/runs/%s/stop" % run_id, "POST")


if __name__ == "__main__":
    unittest.main()

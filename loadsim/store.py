"""SQLite 数据层：建表、迁移、DAO、保留期清理（FR-12）。"""

import json
import math
import os
import queue
import sqlite3
import threading
import time
import urllib.parse
import uuid

from . import SCHEMA_VERSION
from .errors import ErrorCode, LoadsimError
from .logutil import get_logger
from .util import ensure_dir, now_iso, to_iso

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER NOT NULL,
    applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scenarios (
    id          TEXT PRIMARY KEY,
    name        TEXT,
    timezone    TEXT,
    config_json TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    status      TEXT NOT NULL,
    start_ts    TEXT,
    end_ts      TEXT,
    host_id     TEXT,
    config_hash TEXT,
    config_json TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    load_type   TEXT NOT NULL,
    status      TEXT NOT NULL,
    target_json TEXT,
    actual_json TEXT,
    stable      INTEGER DEFAULT 0,
    error_code  TEXT,
    message     TEXT,
    started_at  TEXT,
    stopped_at  TEXT,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS samples (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    task_id      TEXT,
    ts           TEXT NOT NULL,
    ts_unix      REAL NOT NULL,
    metric       TEXT NOT NULL,
    target_value REAL,
    actual_value REAL
);

-- 逐核 CPU 主频序列（5 秒一条，按核打包压缩存储）。
-- 96 核 × 1 天 ≈ 1.7 万行、每行两百余字节，用于实时主频曲线、
-- “CPU 运行主频变化曲线”与主频—耗时关联分析；逐秒存原始值会到千万行级，
-- 故在写入口即降采样并 zlib 压缩。
-- source 记录本次采样所用的来源（aperf 实测 / cpufreq 驱动上报 / cpuinfo 兜底），
-- 报告与页面据此判断曲线是否可信。
CREATE TABLE IF NOT EXISTS cpu_freq (
    run_id   TEXT NOT NULL,
    ts_unix  REAL NOT NULL,
    ts       TEXT NOT NULL,
    cores    INTEGER NOT NULL,
    nominal  REAL,
    data     BLOB NOT NULL,
    source   TEXT
);

-- 采样数据的定时汇总（5 分钟一桶）。原始 samples 每分钟增长数万行，
-- “近 1 小时 / 12 小时 / 24 小时 / 一周 / 一月”的均值统计直接查原始表会全表扫描，
-- 因此由运行时按桶累加后写入本表，查询时只做区间求和。
CREATE TABLE IF NOT EXISTS stat_buckets (
    metric TEXT NOT NULL,
    key    TEXT NOT NULL,
    bucket INTEGER NOT NULL,
    total  REAL NOT NULL,
    count  INTEGER NOT NULL,
    PRIMARY KEY (metric, key, bucket)
);

CREATE TABLE IF NOT EXISTS work_units (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    unit_id     INTEGER NOT NULL,
    start_ts    TEXT NOT NULL,
    end_ts      TEXT NOT NULL,
    start_unix  REAL NOT NULL,
    end_unix    REAL NOT NULL,
    duration_us INTEGER NOT NULL,
    success     INTEGER NOT NULL,
    bytes       INTEGER DEFAULT 0,
    ops         INTEGER DEFAULT 0,
    error_code  TEXT,
    host_id     TEXT,
    config_hash TEXT
);

CREATE TABLE IF NOT EXISTS segments (
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL,
    task_id    TEXT,
    name       TEXT NOT NULL,
    start_ts   TEXT NOT NULL,
    end_ts     TEXT NOT NULL,
    start_unix REAL NOT NULL,
    end_unix   REAL NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL,
    auto       INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    ts          TEXT NOT NULL,
    ts_unix     REAL NOT NULL,
    event_type  TEXT NOT NULL,
    detail_json TEXT,
    actor       TEXT
);

-- 业务单元计数缓存（5 分钟一格，与原始工作单元表同口径、精确计数）。
-- 原始 work_units 在千万行级，“近 1 周完成多少个单元”直接 COUNT 需要十几秒，
-- 因此按 (任务, 5 分钟) 预先聚合成计数 + 耗时合计 + 成功数，查询窗口只做区间求和；
-- 覆盖不到的时间段按需增量补齐（见 unit_bins_build），结果与直接统计一致。
CREATE TABLE IF NOT EXISTS unit_bins (
    run_id     TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    bin_start  INTEGER NOT NULL,
    n          INTEGER NOT NULL,
    dur_sum_us INTEGER NOT NULL DEFAULT 0,
    ok_n       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, task_id, bin_start)
);

-- 计数缓存的“已汇总到哪个时刻”水位线。
-- 不能再用 MAX(bin_start) 推：没有单元的那几分钟不会写格子，末尾的空档会让
-- 水位线永远追不上运行结束时刻，于是每次都退回全量统计（千万行 15 秒以上）。
CREATE TABLE IF NOT EXISTS unit_bin_state (
    run_id     TEXT PRIMARY KEY,
    covered_to REAL NOT NULL
);

-- 采样指标的多分辨率汇总（1.9.18）：曲线查询只读这一层，不再扫原始 samples。
-- 原始采样按 3 秒一条入库（约 2.9 万条/天/指标），一小时的窗口要 1200 点、
-- 一天要 2.9 万点、一周要 20 万点；1 周窗口直接聚合原始表要么慢、要么点数爆炸。
-- 这里按 60 秒 / 180 秒 / 3600 秒三级预聚合（sum + count + 极值 + 首末时刻），
-- 曲线查询按窗口选层级，取的是“与原始表同口径的均值”，点数天然落在可画范围内。
-- 存储代价：三级合计 1944 行/天/指标，约为原始采样的 6%。
CREATE TABLE IF NOT EXISTS metric_rollups (
    level    INTEGER NOT NULL,
    run_id   TEXT NOT NULL,
    metric   TEXT NOT NULL,
    task_id  TEXT NOT NULL DEFAULT '',
    bucket   INTEGER NOT NULL,
    total    REAL NOT NULL,
    count    INTEGER NOT NULL,
    vmin     REAL,
    vmax     REAL,
    t_first  REAL,
    t_last   REAL,
    ttotal   REAL DEFAULT 0,
    tcount   INTEGER DEFAULT 0,
    PRIMARY KEY (level, run_id, metric, task_id, bucket)
);

-- 汇总层级的水位线：该运行在 [rollup_from, covered_to] 这一段内有连续的预聚合数据
-- （两侧之外是旧版 1 秒原始数据、或尚未回填的历史数据）。
-- 查询只在这段区间内读汇总，区间之外自动读原始表，分段合并后结果与逐条聚合一致；
-- covered_to 单独记录，是为了让“历史数据回填到一半被中断”也能从断点继续、
-- 并且中断期间不会把没写到的区间当成有汇总（否则曲线会整段缺数据）。
CREATE TABLE IF NOT EXISTS rollup_state (
    run_id     TEXT NOT NULL,
    level      INTEGER NOT NULL,
    rollup_from REAL NOT NULL,
    covered_to REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, level)
);

-- 测试软件自身开销（1.10.0）：报告“软件自身开销”附录的数据源。
-- 每分钟一条，只记“本软件花了多少”，不含业务数据本身：
--   write_ms     该分钟里每批采样入库的平均耗时（毫秒）
--   rows_per_sec 采样入库速率（行/秒）
--   cpu_percent  本软件进程树占全机 CPU（%，与概览页“模拟负载”同口径）
--   rss_mib      本软件进程树常驻内存
--   db_bytes     数据库文件大小（含 WAL）
-- 附录要回答的问题是“测试软件自己会不会成为瓶颈”，因此这些数必须与业务采样同时段、
-- 同口径，事后可直接复算，而不是报告生成时临时猜一个。
CREATE TABLE IF NOT EXISTS self_metrics (
    run_id      TEXT NOT NULL,
    ts_unix     REAL NOT NULL,
    ts          TEXT NOT NULL,
    write_ms    REAL,
    write_rows  INTEGER,
    rows_per_sec REAL,
    cpu_percent REAL,
    rss_mib     REAL,
    pids        INTEGER,
    db_bytes    INTEGER,
    PRIMARY KEY (run_id, ts_unix)
);

CREATE TABLE IF NOT EXISTS exports (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    format      TEXT NOT NULL,
    path        TEXT,
    status      TEXT NOT NULL,
    error_code  TEXT,
    message     TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT,
    size_bytes  INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    ts_unix     REAL NOT NULL,
    actor       TEXT,
    action      TEXT NOT NULL,
    object      TEXT,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_scenario   ON runs(scenario_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_run       ON tasks(run_id, task_id);
CREATE INDEX IF NOT EXISTS idx_samples_run     ON samples(run_id, task_id, ts_unix);
CREATE INDEX IF NOT EXISTS idx_samples_metric  ON samples(run_id, metric, ts_unix);
CREATE INDEX IF NOT EXISTS idx_stat_bucket     ON stat_buckets(bucket);
CREATE INDEX IF NOT EXISTS idx_wu_run_task     ON work_units(run_id, task_id, start_unix);
CREATE INDEX IF NOT EXISTS idx_wu_duration     ON work_units(task_id, duration_us);
CREATE INDEX IF NOT EXISTS idx_segments_run    ON segments(run_id, start_unix);
CREATE INDEX IF NOT EXISTS idx_events_run      ON events(run_id, ts_unix);
CREATE INDEX IF NOT EXISTS idx_exports_run     ON exports(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_unit_bins_run   ON unit_bins(run_id, bin_start);
CREATE INDEX IF NOT EXISTS idx_audit_ts        ON audit(ts_unix);
CREATE INDEX IF NOT EXISTS idx_cpu_freq_run    ON cpu_freq(run_id, ts_unix);
CREATE INDEX IF NOT EXISTS idx_rollup_lookup   ON metric_rollups(run_id, level, metric, bucket);
CREATE INDEX IF NOT EXISTS idx_self_metrics    ON self_metrics(run_id, ts_unix);
"""


def new_id(prefix):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:16])


def _short_sql(sql, limit=400):
    """把多行 SQL 压成单行并截断，便于写日志。"""
    text = " ".join(str(sql or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _short_params(params, limit=400):
    try:
        text = json.dumps(list(params or ()), ensure_ascii=False, default=str)
    except Exception:                                   # noqa: BLE001
        text = str(params)
    return text if len(text) <= limit else text[:limit] + "…"


def _uri_path(path):
    """把本地路径转成 SQLite URI 可用的形式（Windows 反斜杠与特殊字符都要转义）。"""
    text = str(path).replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text
    return urllib.parse.quote(text, safe="/:")


# 历史回填用的聚合语句：必须带 metric=? 才能把 idx_samples_metric(run_id, metric, ts_unix)
# 的第三列当范围用；不带指标时 SQLite 只能按 run_id 扫该运行的全部采样（16 秒级/批）。
_ROLLUP_BACKFILL_SQL = (
    "INSERT OR REPLACE INTO metric_rollups(level, run_id, metric, task_id,"
    " bucket, total, count, vmin, vmax, t_first, t_last, ttotal, tcount) "
    "SELECT ?, run_id, metric, COALESCE(task_id,''),"
    " CAST(ts_unix / ? AS INTEGER) * ?,"
    " SUM(actual_value), COUNT(actual_value), MIN(actual_value), MAX(actual_value),"
    " MIN(ts_unix), MAX(ts_unix), SUM(COALESCE(target_value, 0)), COUNT(target_value) "
    "FROM samples WHERE run_id=? AND metric=? AND ts_unix>=? AND ts_unix<?"
    " GROUP BY COALESCE(task_id,''), CAST(ts_unix / ? AS INTEGER)"
    " HAVING COUNT(actual_value) > 0"
)

class Store(object):
    """轻量 DAO。

    **写**操作全部串行化（单一写连接 + RLock）；**读**操作走固定大小的只读连接池
    （1.9.18 起）。原因是 1.9.17 及以前读也挤在同一把锁上：一条 10~20 秒的曲线
    聚合会把健康检查、运行详情、导出列表全部堵住，页面表现为“点哪儿都半天没反应”。
    WAL 允许多读者与单写者并行，因此读改成独立连接后互不阻塞，慢查询只影响自己的请求。
    """

    def __init__(self, db_path, logger=None):
        self.path = db_path
        ensure_dir(os.path.dirname(os.path.abspath(db_path)))
        self._lock = threading.RLock()
        self._log = logger or get_logger("loadsim.store")
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        #: 只读连接池（:memory: 库无法跨连接共享，退化为共用写连接）。
        #: 用池而不是“每线程一条”：HTTP 每个请求一个线程，线程结束连接没人关，
        #: 长时间运行会积累成百上千个连接（文件句柄）；池大小固定，用完归还。
        self._ro_pool = None
        self._ro_all = []
        self._ro_enabled = ":memory:" not in str(db_path)
        #: 最近一次汇总桶写入失败的原因（None 表示正常），供页面提示与远程诊断
        self.stat_write_error = None
        #: 数据量统计缓存（秒）：大表计数太贵，接口每次重算会把页面拖慢
        self.STATS_TTL = 30.0
        self._stats_cache = None
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate()
            self._conn.commit()
        ver = sqlite3.sqlite_version
        self._log.info("数据库就绪：%s（SQLite %s，WAL，schema v%s）", db_path, ver, SCHEMA_VERSION)
        try:
            nums = tuple(int(x) for x in str(ver).split(".")[:3])
        except ValueError:
            nums = (0,)
        if nums < (3, 24, 0):
            self._log.warning("检测到较旧的 SQLite %s（低于 3.24）；已按旧版本语法兼容运行，"
                              "建议升级 sqlite（yum/apt 或随 Python 重编译）以获得完整能力", ver)

    # ------------------------------------------------------------------ 基础
    def _migrate(self):
        # 老库补列：1.9.15 起 cpu_freq 增加 source（主频数据来源），
        # CREATE TABLE IF NOT EXISTS 不会修改既有表，故在这里幂等补齐。
        self._ensure_column("cpu_freq", "source", "TEXT")
        # 1.9.18 起汇总水位线同时记录“已覆盖到哪”，1.9.18 早期库自动补列
        self._ensure_column("rollup_state", "covered_to", "REAL")
        # 1.9.17 起导出任务带进度/取消/续做信息，老库自动补列
        for col, decl in (("stage", "TEXT"), ("progress", "REAL DEFAULT 0"),
                          ("detail", "TEXT"), ("cancel", "INTEGER DEFAULT 0"),
                          ("payload", "TEXT"), ("started_at", "TEXT"),
                          ("heartbeat", "REAL"), ("attempts", "INTEGER DEFAULT 0")):
            self._ensure_column("exports", col, decl)
        row = self._conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        current = row["v"] if row and row["v"] else 0
        if current < SCHEMA_VERSION:
            self._conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES(?,?)",
                (SCHEMA_VERSION, now_iso()),
            )

    def _ensure_column(self, table, column, decl):
        """幂等补列：老库升级后结构自动对齐，不需要手工改库。"""
        try:
            cols = [r["name"] for r in self._conn.execute("PRAGMA table_info(%s)" % table)]
        except sqlite3.Error:
            return False
        if column in cols:
            return False
        try:
            self._conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))
            self._log.info("数据库迁移：%s 增加列 %s", table, column)
            return True
        except sqlite3.Error as exc:
            self._log.warning("数据库迁移失败（%s.%s）：%s", table, column, exc)
            return False

    def close(self):
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except Exception:
                pass
            for conn in list(getattr(self, "_ro_all", []) or []):
                try:
                    conn.close()
                except Exception:
                    pass
            self._ro_all = []
            self._ro_pool = None

    def _db_error(self, sql, params, exc):
        """记录失败的 SQL 并抛出可读错误（日志含 SQL、参数、SQLite 版本与堆栈）。"""
        self._log.error("SQL 执行失败：%s | SQL=%s | 参数=%s | SQLite=%s",
                        exc, _short_sql(sql), _short_params(params), sqlite3.sqlite_version,
                        exc_info=True)
        raise LoadsimError(
            ErrorCode.INTERNAL_ERROR,
            "数据库操作失败：%s（SQLite %s，详见 loadsim-error.log）" % (exc, sqlite3.sqlite_version),
        )

    def _exec(self, sql, params=()):
        t0 = time.monotonic()
        try:
            with self._lock:
                cur = self._conn.execute(sql, params)
                self._conn.commit()
        except sqlite3.Error as exc:
            self._db_error(sql, params, exc)
        self._log.debug("SQL 写入完成 %.1f ms：%s", (time.monotonic() - t0) * 1000.0, _short_sql(sql, 120))
        return cur

    def _query(self, sql, params=()):
        t0 = time.monotonic()
        conn = self._ro_acquire()
        try:
            if conn is None:
                with self._lock:
                    rows = self._conn.execute(sql, params).fetchall()
            else:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            self._db_error(sql, params, exc)
        finally:
            if conn is not None:
                self._ro_release(conn)
        cost = (time.monotonic() - t0) * 1000.0
        if cost >= 200:
            self._log.warning("SQL 查询较慢 %.0f ms：%s", cost, _short_sql(sql, 160))
        return rows

    def _ro_acquire(self):
        """借一条只读连接；池满且已到上限时返回 None（调用方退回共享连接）。"""
        if not self._ro_enabled:
            return None
        pool = self._ro_pool
        if pool is not None:
            try:
                return pool.get_nowait()
            except queue.Empty:
                pass
        with self._lock:
            if self._ro_pool is None:
                self._ro_pool = queue.LifoQueue(maxsize=8)
            pool = self._ro_pool
            if len(self._ro_all) >= 8:
                return None
        try:
            uri = "file:%s?mode=ro" % _uri_path(os.path.abspath(self.path))
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.Error as exc:
            self._log.debug("只读连接建立失败（退回共享连接）：%s", exc)
            return None
        with self._lock:
            self._ro_all.append(conn)
        return conn

    def _ro_release(self, conn):
        pool = self._ro_pool
        if pool is not None:
            try:
                pool.put_nowait(conn)
                return
            except queue.Full:
                pass
        try:
            conn.close()
        except Exception:                                   # noqa: BLE001
            pass

    def _one(self, sql, params=()):
        rows = self._query(sql, params)
        return rows[0] if rows else None

    def checkpoint(self):
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass

    def ping(self):
        """轻量存活检查，供 /api/v1/health 高频调用。

        两条经验教训：
        * 不能用 PRAGMA integrity_check（全库扫描，库大时可达数分钟）；
        * 不能复用主连接——主连接是单连接串行模型，某个慢查询（例如大数据量
          区间统计）持锁期间，健康检查会跟着超时，部署脚本与巡检会误判服务已死。
          这里每次新开一条只读连接，WAL 下读不排队，响应时间与主连接无关。
        """
        try:
            conn = sqlite3.connect(self.path, timeout=2.0)
            try:
                conn.execute("PRAGMA query_only=1")
                row = conn.execute("SELECT 1").fetchone()
            finally:
                conn.close()
        except Exception:                                     # noqa: BLE001
            return "error"
        return "ok" if row and row[0] == 1 else "unknown"

    def integrity_check(self):
        """全库完整性检查（耗时随数据量增长），供自检 / 命令行使用。"""
        row = self._one("PRAGMA integrity_check")
        return row[0] if row else "unknown"

    # --------------------------------------------------------------- scenarios
    def upsert_scenario(self, cfg):
        now = now_iso()
        payload = json.dumps(cfg, ensure_ascii=False)
        sid = cfg["scenario_id"]
        params = (cfg.get("name"), cfg.get("timezone"), payload, cfg.get("config_hash", ""), now, sid)
        # 不使用 UPSERT（ON CONFLICT DO UPDATE）：SQLite 3.24 以下不支持，
        # CentOS 7 自带的 3.7.17 会报 “near \"ON\": syntax error”。
        # 改为先 UPDATE、未命中再 INSERT，所有版本通用。
        with self._lock:
            try:
                cur = self._conn.execute(
                    """UPDATE scenarios SET name=?, timezone=?, config_json=?, config_hash=?, updated_at=?
                       WHERE id=?""",
                    params,
                )
                if cur.rowcount == 0:
                    self._conn.execute(
                        """INSERT INTO scenarios(id,name,timezone,config_json,config_hash,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (sid, cfg.get("name"), cfg.get("timezone"), payload,
                         cfg.get("config_hash", ""), now, now),
                    )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("UPSERT scenarios(id=%s)" % sid, params, exc)
        self._log.debug("场景已保存：%s（%s）", sid, cfg.get("name"))

    def get_scenario(self, scenario_id):
        row = self._one("SELECT * FROM scenarios WHERE id=?", (scenario_id,))
        if not row:
            return None
        data = json.loads(row["config_json"])
        data["created_at"] = row["created_at"]
        data["updated_at"] = row["updated_at"]
        return data

    def list_scenarios(self):
        rows = self._query("SELECT id,name,timezone,config_hash,created_at,updated_at FROM scenarios ORDER BY updated_at DESC")
        return [dict(r) for r in rows]

    def delete_scenario(self, scenario_id):
        self._exec("DELETE FROM scenarios WHERE id=?", (scenario_id,))

    def delete_run(self, run_id):
        """删除一次运行的全部记录：业务单元、采样、对比段、任务、事件、导出与运行本身。"""
        counts = {}
        try:
            export_paths = [r["path"] for r in self._query(
                "SELECT path FROM exports WHERE run_id=? AND path IS NOT NULL", (run_id,)) if r["path"]]
        except Exception:
            export_paths = []
        with self._lock:
            for table in ("work_units", "samples", "cpu_freq", "segments", "tasks", "events", "exports"):
                cur = self._conn.execute("DELETE FROM %s WHERE run_id=?" % table, (run_id,))
                counts[table] = cur.rowcount
            cur = self._conn.execute("DELETE FROM runs WHERE id=?", (run_id,))
            counts["runs"] = cur.rowcount
            self._conn.commit()
        for path in export_paths:  # 同步清理磁盘上的导出文件
            try:
                if os.path.exists(path):
                    os.remove(path)
                    counts["export_files"] = counts.get("export_files", 0) + 1
            except OSError:
                pass
        self._stats_cache = None
        return counts

    # -------------------------------------------------------------------- runs
    def create_run(self, run_id, cfg, note=""):
        now = now_iso()
        with self._lock:
            self._conn.execute(
                """INSERT INTO runs(id,scenario_id,status,start_ts,end_ts,host_id,config_hash,config_json,created_at,updated_at,note)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id, cfg["scenario_id"], "pending", None, None, cfg.get("host_id"),
                    cfg.get("config_hash"), json.dumps(cfg, ensure_ascii=False), now, now, note,
                ),
            )
            self._conn.commit()
        return self.get_run(run_id)

    def update_run(self, run_id, **fields):
        if not fields:
            return
        fields["updated_at"] = now_iso()
        cols = ", ".join("%s=?" % k for k in fields)
        self._exec("UPDATE runs SET %s WHERE id=?" % cols, tuple(fields.values()) + (run_id,))

    def get_run(self, run_id):
        row = self._one("SELECT * FROM runs WHERE id=?", (run_id,))
        if not row:
            return None
        data = dict(row)
        data["config"] = json.loads(data["config_json"]) if data.get("config_json") else None
        return data

    def list_runs(self, scenario_id=None, limit=50, status=None):
        sql = ("SELECT id,scenario_id,status,start_ts,end_ts,host_id,config_hash,"
               "created_at,note,config_json FROM runs")
        where, params = [], []
        if scenario_id:
            where.append("scenario_id=?")
            params.append(scenario_id)
        if status:
            where.append("status=?")
            params.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        rows = [dict(r) for r in self._query(sql, tuple(params))]
        # 每条运行记录附带“测试任务名称”（取各自 config 的 name，回退到场景 ID）
        for r in rows:
            cj = r.pop("config_json", None)
            name = ""
            if cj:
                try:
                    name = (json.loads(cj) or {}).get("name") or ""
                except (ValueError, TypeError):
                    name = ""
            r["name"] = name or r.get("scenario_id") or r.get("id")
        return rows

    def active_runs(self):
        return [dict(r) for r in self._query(
            "SELECT * FROM runs WHERE status IN ('running','paused','scheduled','created') "
            "ORDER BY created_at")]

    # ------------------------------------------------------------------- tasks
    def create_task(self, run_id, tid, task_id, load_type, target_json, status="inactive"):
        now = now_iso()
        with self._lock:
            self._conn.execute(
                """INSERT INTO tasks(id,run_id,task_id,load_type,status,target_json,actual_json,stable,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (tid, run_id, task_id, load_type, status, json.dumps(target_json, ensure_ascii=False), "{}", 0, now),
            )
            self._conn.commit()

    def update_task(self, tid, **fields):
        if not fields:
            return
        if isinstance(fields.get("actual"), (dict, list)):
            fields["actual_json"] = json.dumps(fields.pop("actual"), ensure_ascii=False)
        if isinstance(fields.get("target"), (dict, list)):
            fields["target_json"] = json.dumps(fields.pop("target"), ensure_ascii=False)
        fields["updated_at"] = now_iso()
        cols = ", ".join("%s=?" % k for k in fields)
        self._exec("UPDATE tasks SET %s WHERE id=?" % cols, tuple(fields.values()) + (tid,))

    def get_tasks(self, run_id):
        rows = self._query("SELECT * FROM tasks WHERE run_id=? ORDER BY task_id", (run_id,))
        out = []
        for row in rows:
            item = dict(row)
            item["target"] = json.loads(item["target_json"]) if item.get("target_json") else {}
            item["actual"] = json.loads(item["actual_json"]) if item.get("actual_json") else {}
            out.append(item)
        return out

    def find_task(self, run_id, task_id):
        for t in self.get_tasks(run_id):
            if t["task_id"] == task_id:
                return t
        return None

    # ----------------------------------------------------------------- samples
    def add_samples(self, rows):
        """rows: [(run_id, task_id, ts_unix, metric, target, actual)]"""
        if not rows:
            return
        payload = [(r[0], r[1], to_iso(r[2]), r[2], r[3], r[4], r[5]) for r in rows]
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT INTO samples(run_id,task_id,ts,ts_unix,metric,target_value,actual_value) VALUES(?,?,?,?,?,?,?)",
                    payload,
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT samples（%d 行，run=%s）" % (len(payload), rows[0][0]), (), exc)

    def query_samples(self, run_id, task_id=None, metric=None, start=None, end=None, limit=20000):
        sql = "SELECT ts,ts_unix,task_id,metric,target_value,actual_value FROM samples WHERE run_id=?"
        params = [run_id]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        if metric:
            sql += " AND metric=?"
            params.append(metric)
        if start is not None:
            sql += " AND ts_unix>=?"
            params.append(start)
        if end is not None:
            sql += " AND ts_unix<=?"
            params.append(end)
        sql += " ORDER BY ts_unix ASC LIMIT ?"
        params.append(int(limit))
        return [dict(r) for r in self._query(sql, tuple(params))]

    # -------------------------------------------------------------- 逐核主频
    def add_freq_samples(self, rows):
        """rows: [(run_id, ts_unix, cores, nominal, blob[, source])]，5 秒一条。"""
        if not rows:
            return
        payload = []
        for r in rows:
            source = r[5] if len(r) > 5 else None
            payload.append((r[0], float(r[1]), to_iso(r[1]), int(r[2]), r[3], r[4], source))
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT INTO cpu_freq(run_id,ts_unix,ts,cores,nominal,data,source)"
                    " VALUES(?,?,?,?,?,?,?)",
                    payload,
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT cpu_freq（%d 行，run=%s）" % (len(payload), rows[0][0]), (), exc)

    # ------------------------------------------------------- 软件自身开销
    def add_self_metrics(self, rows):
        """rows: [(run_id, ts_unix, write_ms, write_rows, rows_per_sec, cpu%, rss, pids, db_bytes)]"""
        if not rows:
            return
        payload = [(r[0], float(r[1]), to_iso(r[1])) + tuple(r[2:9]) for r in rows]
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO self_metrics(run_id,ts_unix,ts,write_ms,write_rows,"
                    "rows_per_sec,cpu_percent,rss_mib,pids,db_bytes)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    payload,
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT self_metrics（%d 行，run=%s）" % (len(payload), rows[0][0]),
                               (), exc)

    def list_self_metrics(self, run_id, start=None, end=None):
        sql = "SELECT * FROM self_metrics WHERE run_id=?"
        params = [run_id]
        if start is not None:
            sql += " AND ts_unix>=?"
            params.append(float(start))
        if end is not None:
            sql += " AND ts_unix<=?"
            params.append(float(end))
        sql += " ORDER BY ts_unix ASC"
        return [dict(r) for r in self._query(sql, tuple(params))]

    def db_size_bytes(self):
        """数据库体积（含 -wal，读连接打开时也算上）。"""
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                continue
        return total

    def query_freq_samples(self, run_id, start=None, end=None, limit=20000):
        sql = "SELECT ts,ts_unix,cores,nominal,data,source FROM cpu_freq WHERE run_id=?"
        params = [run_id]
        if start is not None:
            sql += " AND ts_unix>=?"
            params.append(float(start))
        if end is not None:
            sql += " AND ts_unix<=?"
            params.append(float(end))
        sql += " ORDER BY ts_unix ASC LIMIT ?"
        params.append(int(limit))
        return [dict(r) for r in self._query(sql, tuple(params))]

    def freq_range(self, run_id):
        row = self._query(
            "SELECT MIN(ts_unix) AS a, MAX(ts_unix) AS b, COUNT(*) AS n FROM cpu_freq WHERE run_id=?",
            (run_id,))[0]
        if not row or not row["n"]:
            return None, None
        return float(row["a"]), float(row["b"])

    # ------------------------------------------------------------ 曲线聚合
    #: 曲线可用的预聚合层级（秒）：1 分钟 / 3 分钟 / 1 小时。
    #: 与采集策略对应——5 分钟窗口用 3 秒原始采样，1 小时窗口用 1 分钟，
    #: 1 天~1 周用 3 分钟，1 周以上用 1 小时，点数始终落在可绘制的数量级。
    ROLLUP_LEVELS = (60, 180, 3600)

    def rollup_from(self, run_id, level):
        """该运行在该层级上“预聚合数据从何时起连续可用”，无则 None。"""
        cache = getattr(self, "_rollup_from_cache", None)
        if cache is None:
            cache = self._rollup_from_cache = {}
        hit = cache.get((run_id, level))
        if hit is not None and time.monotonic() - hit[0] < 30.0:
            return hit[1]
        row = self._one("SELECT rollup_from FROM rollup_state WHERE run_id=? AND level=?",
                        (run_id, int(level)))
        value = float(row["rollup_from"]) if row and row["rollup_from"] is not None else None
        cache[(run_id, level)] = (time.monotonic(), value)
        return value

    def set_rollup_from(self, run_id, level, ts):
        """记录（或前移）预聚合水位线；同一运行同一层级只保留最早的时刻。

        用 INSERT OR IGNORE + UPDATE 而不是 INSERT OR REPLACE：后者会把同一行的
        covered_to 清空，导致“刚刚回填好的区间”又变回未覆盖。
        """
        level = int(level)
        old = self.rollup_from(run_id, level)
        value = float(ts) if old is None else min(float(old), float(ts))
        self._exec("INSERT OR IGNORE INTO rollup_state(run_id, level, rollup_from, covered_to, "
                   "updated_at) VALUES(?,?,?,?,?)", (run_id, level, value, None, now_iso()))
        self._exec("UPDATE rollup_state SET rollup_from=?, updated_at=? WHERE run_id=? AND level=?",
                   (value, now_iso(), run_id, level))
        self._rollup_cache_drop(run_id, level)

    def rollup_covered_to(self, run_id, level):
        """该运行在该层级上“预聚合数据已覆盖到何时”（不含该时刻）；无则 None。"""
        cache = getattr(self, "_rollup_cov_cache", None)
        if cache is None:
            cache = self._rollup_cov_cache = {}
        hit = cache.get((run_id, int(level)))
        if hit is not None and time.monotonic() - hit[0] < 30.0:
            return hit[1]
        try:
            row = self._one("SELECT covered_to FROM rollup_state WHERE run_id=? AND level=?",
                            (run_id, int(level)))
        except Exception:                                            # noqa: BLE001
            row = None
        value = float(row["covered_to"]) if row and row["covered_to"] is not None else None
        cache[(run_id, int(level))] = (time.monotonic(), value)
        return value

    def set_rollup_covered_to(self, run_id, level, ts):
        """把“已覆盖到”向后推（只增不减），与水位线一起界定可读汇总的区间。"""
        level = int(level)
        value = float(ts)
        self._exec("INSERT OR IGNORE INTO rollup_state(run_id, level, rollup_from, covered_to, "
                   "updated_at) VALUES(?,?,?,?,?)", (run_id, level, value, value, now_iso()))
        self._exec("UPDATE rollup_state SET covered_to=MAX(COALESCE(covered_to, 0), ?), "
                   "updated_at=? WHERE run_id=? AND level=?", (value, now_iso(), run_id, level))
        self._rollup_cache_drop(run_id, level)

    def _rollup_cache_drop(self, run_id, level):
        for name in ("_rollup_from_cache", "_rollup_cov_cache"):
            cache = getattr(self, name, None)
            if cache is not None:
                cache.pop((run_id, int(level)), None)

    def add_rollup_rows(self, rows):
        """写入预聚合格：[(level, run_id, metric, task_id, bucket, total, count,
        vmin, vmax, t_first, t_last, ttotal, tcount)]，同格重复写入以新值覆盖。"""
        if not rows:
            return
        sql = ("INSERT OR REPLACE INTO metric_rollups(level, run_id, metric, task_id, bucket,"
               " total, count, vmin, vmax, t_first, t_last, ttotal, tcount)"
               " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)")
        payload = [tuple(r) for r in rows]
        with self._lock:
            try:
                self._conn.executemany(sql, payload)
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT metric_rollups", None, exc)

    def _run_end_unix(self, run_id):
        """该运行记录的结束时刻（epoch 秒）；取不到时返回 None。

        回填的“是否已经补完”判断用得上它：有结束时刻就不必扫采样表取 MAX(ts_unix)
        （千万行库上一次要 3 秒以上）。runs 表里存的是 ISO 字符串，兼容少数历史库的
        end_unix / stop_unix 字段。
        """
        try:
            run = self.get_run(run_id) or {}
        except Exception:                                            # noqa: BLE001
            return None
        for key in ("end_unix", "stop_unix", "end_ts"):
            value = run.get(key)
            if value in (None, ""):
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
            try:
                from datetime import datetime
                return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
            except Exception:                                        # noqa: BLE001
                continue
        return None

    def backfill_rollups(self, logger=None, chunk_sec=21600, max_runs=40, sleep=0.05):
        """为升级前就存在的历史运行补齐三级汇总（一次性，后台执行）。

        - 只处理**已结束**的运行：运行中的数据由 runtime 按桶自行落库，两处同写同一格
          没有必要，也容易把“未结束的桶”写进去；
        - 只写完整桶（起点 = ceil(首个采样/层级)*层级，末桶按实际数据补齐），
          写完后把水位线前移到最早那一格，查询侧据此决定哪一段走汇总、哪一段回原始表；
        - 分批提交（默认每批 6 小时），批间让出 IO，避免长时间占住写锁影响采集；
        - 聚合语句显式走 idx_samples_metric(run_id, metric, ts_unix)：不指定时 SQLite 会
          用 (run_id, task_id, ts_unix) 那个索引、把该运行的全部采样扫一遍才筛出这一小时，
          实测慢两个数量级（16 秒/批 vs 0.1 秒/批）。

        返回写入的批次数量（0 表示无事可做）。
        """
        log = logger or self._log
        try:
            runs = self._query("SELECT id, status FROM runs ORDER BY rowid DESC LIMIT ?",
                               (int(max_runs),))
        except Exception as exc:                                     # noqa: BLE001
            log.warning("汇总回填：读取运行列表失败（%s）", exc)
            return 0
        batches = 0
        for run in runs or []:
            run_id = run["id"]
            status = str(run["status"] or "")
            if status in ("running", "paused", "scheduled"):
                continue                                             # 交给 runtime 自己维护
            end_hint = self._run_end_unix(run_id)
            # 快速判断：三级都有水位线且末桶已经跟上结束时刻 → 直接跳过，不扫采样表
            if end_hint:
                done = True
                for level in self.ROLLUP_LEVELS:
                    level = int(level)
                    if self.rollup_from(run_id, level) is None:
                        done = False
                        break
                    last = self.rollup_covered_to(run_id, level)
                    if last is None or float(last) < float(end_hint):
                        done = False
                        break
                if done:
                    continue
            try:
                rng = self._query("SELECT MIN(ts_unix) AS a, MAX(ts_unix) AS b FROM samples "
                                  "WHERE run_id=?", (run_id,))
                a, b = (float(rng[0]["a"] or 0), float(rng[0]["b"] or 0)) if rng else (0.0, 0.0)
            except Exception:                                        # noqa: BLE001
                continue
            if b <= a:
                continue
            try:
                metrics = [r["metric"] for r in self._query(
                    "SELECT DISTINCT metric FROM samples WHERE run_id=?", (run_id,))]
            except Exception:                                        # noqa: BLE001
                metrics = []
            if not metrics:
                continue
            for level in self.ROLLUP_LEVELS:
                level = int(level)
                edge = self.rollup_from(run_id, level)
                lo = int(math.ceil(a / float(level)) * level)
                hi = int(b // level) * level + level      # 末桶不完整也照写，与原始表同口径
                if hi <= lo:
                    continue
                covered = self.rollup_covered_to(run_id, level)
                if covered is not None and float(covered) > lo:
                    lo = int(math.ceil(float(covered) / level) * level)   # 从断点继续
                if edge is not None and float(edge) > lo:
                    continue                                             # 起点在断点之后：无需补
                if hi <= lo:
                    continue
                log.info("曲线汇总回填：%s 的 %ds 级开始（约 %d 批）",
                         run_id, level, max(1, int((hi - lo) // int(chunk_sec))))
                cur = lo
                aborted = False
                while cur < hi:
                    nxt = min(cur + int(chunk_sec), hi)
                    nxt = cur + max(level, int((nxt - cur) // level) * level)
                    for metric in metrics:
                        try:
                            self._exec(_ROLLUP_BACKFILL_SQL,
                                       (level, level, level, run_id, metric,
                                        float(cur), float(nxt), level))
                        except Exception as exc:                     # noqa: BLE001
                            log.warning("汇总回填失败（%s / %ds / %s / %s）：%s",
                                        run_id, level, cur, metric, exc)
                            aborted = True
                            break
                    if aborted:
                        break
                    # 一批（这段时间内的全部指标）写完后才推进水位线与覆盖终点，
                    # 中途失败时已写到的上一批仍然可用，下一批从断点继续。
                    self.set_rollup_from(run_id, level, cur)
                    self.set_rollup_covered_to(run_id, level, nxt)
                    batches += 1
                    cur = nxt
                    if sleep:
                        time.sleep(float(sleep))
                log.info("曲线汇总回填：%s 的 %ds 级%s", run_id, level,
                         "中止（详见上面告警）" if aborted else "已补齐")
        return batches

    def _pick_level(self, run_id, bucket):
        """按桶宽选最合适的预聚合层级。

        层级必须能整除桶宽，否则把汇总格重新分桶时会错位（例如 180 秒的桶
        混进 60 秒的格就会多算半格）；现有层级 60/180/3600 与桶宽 60/180/3600
        都是整除关系，因此总能精确重分桶。
        """
        for level in (3600, 180, 60):
            if bucket < level or bucket % level != 0:
                continue
            first = self.rollup_from(run_id, level)
            if first is None:
                continue
            last = self.rollup_covered_to(run_id, level)
            if last is None or last <= first:
                continue                 # 只有起点没有覆盖终点：说明还没写进去
            return level
        return None

    def _agg_cells(self, run_id, metrics, task_id, start, end, bucket, level=None):
        """按“绝对时间桶”聚合，返回 {桶起点: {指标: 单元}}。

        桶边界对齐到 epoch 的整数倍（而不是对齐到查询起点），这样同一段数据无论
        从哪个起点查、走原始采样还是走预聚合层，落到的桶完全一致——曲线不会因为
        每次刷新时起点微动而整体错位，报告表格与页面曲线也能严格对上。

        level 为 None 时读原始采样，否则读该层级预聚合格；两条路径口径一致（桶内均值）。
        """
        start = float(start)
        end = float(end)
        bucket = max(1, int(bucket or 1))
        names = [m for m in (metrics or []) if m]
        out = {}
        if level is None:
            sql = ("SELECT metric AS metric,"
                   " CAST(ts_unix / ? AS INTEGER) * ? AS b,"
                   " SUM(actual_value) AS tot, COUNT(actual_value) AS cnt,"
                   " MIN(actual_value) AS vmin, MAX(actual_value) AS vmax,"
                   " SUM(target_value) AS tsum, COUNT(target_value) AS tcnt "
                   "FROM samples WHERE run_id=? AND ts_unix>=? AND ts_unix<=?")
            params = [bucket, bucket, run_id, start, end]
            # 不指定任务时只取“系统级”采样（task_id 为空）。计算型任务的主指标
            # 也叫 cpu_percent，不过滤会把系统值和某个任务的目标值混在一条曲线里，
            # 平均值被拉偏一倍——1.9.17 及以前就有这个问题，与汇总层口径也对不上。
            if task_id:
                sql += " AND task_id=?"
                params.append(task_id)
            else:
                sql += " AND task_id IS NULL"
            if names:
                sql += " AND metric IN (%s)" % ",".join("?" for _ in names)
                params.extend(names)
            sql += " GROUP BY metric, b"
            for r in self._query(sql, tuple(params)):
                cell = out.setdefault(int(r["b"]), {}).setdefault(r["metric"], {})
                cell["tot"] = float(r["tot"] or 0.0)
                cell["cnt"] = int(r["cnt"] or 0)
                cell["vmin"] = None if r["vmin"] is None else float(r["vmin"])
                cell["vmax"] = None if r["vmax"] is None else float(r["vmax"])
                cell["tsum"] = float(r["tsum"] or 0.0)
                cell["tcnt"] = int(r["tcnt"] or 0)
            return out

        # 预聚合层：只取“完整落在区间内”的格，两端不足一格的碎片交给原始表，
        # 保证与纯原始聚合逐点相等（不会被相邻区间的数据污染边缘点）。
        lo = int(math.ceil(start / float(level)) * level)
        hi = int(end // level) * int(level)
        if hi <= lo:
            return out
        sql = ("SELECT metric AS metric,"
               " CAST(bucket / ? AS INTEGER) * ? AS b,"
               " SUM(total) AS tot, SUM(count) AS cnt,"
               " MIN(vmin) AS vmin, MAX(vmax) AS vmax,"
               " SUM(ttotal) AS tsum, SUM(tcount) AS tcnt "
               "FROM metric_rollups WHERE run_id=? AND level=? AND task_id=?"
               " AND bucket>=? AND bucket<?")
        params = [bucket, bucket, run_id, int(level), task_id or "", lo, hi]
        if names:
            sql += " AND metric IN (%s)" % ",".join("?" for _ in names)
            params.extend(names)
        sql += " GROUP BY metric, b ORDER BY b ASC"
        for r in self._query(sql, tuple(params)):
            cell = out.setdefault(int(r["b"]), {}).setdefault(r["metric"], {})
            cell["tot"] = float(r["tot"] or 0.0)
            cell["cnt"] = int(r["cnt"] or 0)
            cell["vmin"] = None if r["vmin"] is None else float(r["vmin"])
            cell["vmax"] = None if r["vmax"] is None else float(r["vmax"])
            cell["tsum"] = float(r["tsum"] or 0.0)
            cell["tcnt"] = int(r["tcnt"] or 0)
        return out

    @staticmethod
    def _merge_cells(base, extra):
        for idx, parts in (extra or {}).items():
            slot = base.setdefault(idx, {})
            for metric, cell in parts.items():
                cur = slot.get(metric)
                if cur is None:
                    slot[metric] = dict(cell)
                    continue
                cur["tot"] += cell["tot"]
                cur["cnt"] += cell["cnt"]
                cur["tsum"] += cell.get("tsum", 0.0)
                cur["tcnt"] += cell.get("tcnt", 0)
                if cell.get("vmin") is not None:
                    cur["vmin"] = cell["vmin"] if cur.get("vmin") is None else min(cur["vmin"], cell["vmin"])
                if cell.get("vmax") is not None:
                    cur["vmax"] = cell["vmax"] if cur.get("vmax") is None else max(cur["vmax"], cell["vmax"])
        return base

    def _agg_cells_range(self, run_id, metrics, task_id, start, end, bucket):
        """自动选数据源：中间完整的一段走预聚合层，两端不足一格的碎片读原始采样。

        分段边界都对齐到桶宽，因此合并后与“纯原始聚合”逐桶完全相等；
        水位线之前（旧版 1 秒数据）自然也走原始采样，不会出现历史段缺失。
        """
        start = float(start)
        end = float(end)
        bucket = max(1, int(bucket or 1))
        level = self._pick_level(run_id, bucket)
        if level is not None:
            edge = self.rollup_from(run_id, level)
            covered = self.rollup_covered_to(run_id, level)
            base = max(start, float(edge if edge is not None else start))
            limit = min(end, float(covered if covered is not None else end))
            core_lo = int(math.ceil(base / float(bucket)) * bucket)
            core_hi = int(math.floor(limit / float(bucket)) * bucket)
            if core_hi > core_lo and core_lo < end:
                merged = {}
                if start < core_lo:
                    merged = self._agg_cells(run_id, metrics, task_id, start,
                                             min(float(core_lo), end), bucket, None)
                part = self._agg_cells(run_id, metrics, task_id, float(core_lo),
                                       min(float(core_hi), end), bucket, level)
                merged = self._merge_cells(merged, part)
                if end > core_hi:
                    merged = self._merge_cells(
                        merged,
                        self._agg_cells(run_id, metrics, task_id, max(float(core_hi), start),
                                        end, bucket, None))
                return merged
        return self._agg_cells(run_id, metrics, task_id, start, end, bucket, None)

    def aggregate_samples(self, run_id, metric, task_id=None, start=None, end=None, bucket_sec=60):
        """单指标按桶聚合，返回 [{ts_unix, ts, actual, target, count, vmin, vmax, points}]。

        数据源按桶宽自动选择（预聚合层或原始采样），结果与直接聚合原始采样一致。
        """
        start = float(start if start is not None else 0.0)
        end = float(end if end is not None else time.time())
        points = self.aggregate_many(run_id, [metric], task_id, start, end, bucket_sec)
        return points.get(metric, [])

    def aggregate_many(self, run_id, metrics, task_id=None, start=None, end=None, bucket_sec=60):
        """多指标一次聚合，返回 {指标: [{ts_unix, ts, actual, target, count, vmin, vmax}]}。

        概览页的资源利用率要同时算 CPU / 内存 / 磁盘 / 网络共十六个指标，
        逐个查询会把同一段时间扫十六遍（1 周窗口 600 万行 × 16），这里一条 SQL 取全。
        """
        bucket = max(1, int(bucket_sec or 1))
        start = float(start if start is not None else 0.0)
        end = float(end if end is not None else time.time())
        names = [m for m in (metrics or []) if m]
        cells = self._agg_cells_range(run_id, names, task_id, start, end, bucket)
        out = dict((name, []) for name in names)
        for idx in sorted(cells):
            for metric, cell in cells[idx].items():
                cnt = int(cell.get("cnt") or 0)
                if not cnt:
                    continue
                actual = cell["tot"] / cnt
                tcnt = int(cell.get("tcnt") or 0)
                target = (cell["tsum"] / tcnt) if tcnt else None
                ts = float(idx)
                out.setdefault(metric, []).append({
                    "ts_unix": ts,
                    "ts": to_iso(ts),
                    "actual": round(actual, 3),
                    "target": None if target is None else round(target, 3),
                    "count": cnt,
                    "vmin": None if cell.get("vmin") is None else round(float(cell["vmin"]), 3),
                    "vmax": None if cell.get("vmax") is None else round(float(cell["vmax"]), 3),
                })
        for name in out:
            out[name].sort(key=lambda p: p["ts_unix"])
        return out

    def sample_range(self, run_id, metric, task_id=None, start=None, end=None):
        """返回窗口内该指标实际有数据的时间范围 (min_ts, max_ts)；无数据时返回 (None, None)。

        用于按“实际数据跨度”而不是“名义窗口长度”决定聚合桶宽：只跑了 1 分钟的
        运行即使选 1 天/1 周，也不会被压成 1~2 个点。

        不带时间范围的调用（取“这个实例最早/最晚有数据是什么时候”）在千万行库上
        需要 1.5 s 以上，而它每次刷曲线都要用一次；结果只在有新采样时变化，因此
        这里按 (运行, 指标, 任务) 缓存 2 分钟，把固定开销降为零。
        """
        cache_key = None
        if start is None and end is None:
            cache_key = (run_id, metric, task_id or "")
            cache = getattr(self, "_range_cache", None)
            if cache is None:
                cache = self._range_cache = {}
            hit = cache.get(cache_key)
            if hit is not None and time.monotonic() - hit[0] < 120.0:
                return hit[1]
        # 注意：这里**不加** task_id 条件。MIN/MAX 只有在索引前缀（run_id, metric）上
        # 才能直接定位首末条；多一个 task_id 过滤条件后 SQLite 只能退化成扫描整个区间
        # （1 周窗口 1.7 秒、每次刷曲线都要付一遍）。该函数只用于“这段窗口有多少数据、
        # 跨度多长”来决定聚合桶宽，业务单元采样与系统采样时间戳几乎相同，混入不影响
        # 取值——按值聚合的 aggregate_* 仍然严格区分 task_id，不会被混算。
        sql = "SELECT MIN(ts_unix) AS t0, MAX(ts_unix) AS t1 FROM samples WHERE run_id=? AND metric=?"
        params = [run_id, metric]
        if start is not None:
            sql += " AND ts_unix >= ?"
            params.append(float(start))
        if end is not None:
            sql += " AND ts_unix <= ?"
            params.append(float(end))
        rows = self._query(sql, tuple(params))
        if not rows:
            result = (None, None)
        else:
            r = rows[0]
            t0, t1 = r["t0"], r["t1"]
            result = (None, None) if (t0 is None or t1 is None) else (float(t0), float(t1))
        if cache_key is not None and result[0] is not None:
            self._range_cache[cache_key] = (time.monotonic(), result)
        return result

    def sample_series(self, run_id, metric, task_id=None, start=None, end=None, limit=20000):
        rows = self.query_samples(run_id, task_id, metric, start, end, limit)
        return [
            {"ts": r["ts"], "ts_unix": r["ts_unix"], "target": r["target_value"], "actual": r["actual_value"]}
            for r in rows
        ]

    # -------------------------------------------------------------- work_units
    def add_work_units(self, rows):
        """rows: [(run_id, task_id, unit_id, start_unix, end_unix, duration_us, success, bytes, ops, error_code, host_id, config_hash)]"""
        if not rows:
            return
        payload = [
            (r[0], r[1], r[2], to_iso(r[3]), to_iso(r[4]), r[3], r[4], int(r[5]), 1 if r[6] else 0,
             int(r[7] or 0), int(r[8] or 0), r[9], r[10], r[11])
            for r in rows
        ]
        with self._lock:
            try:
                self._conn.executemany(
                    """INSERT INTO work_units(run_id,task_id,unit_id,start_ts,end_ts,start_unix,end_unix,
                                              duration_us,success,bytes,ops,error_code,host_id,config_hash)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    payload,
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT work_units（%d 行，run=%s）" % (len(payload), rows[0][0]), (), exc)

    def count_work_units(self, run_id, task_id=None, start=None, end=None):
        sql = "SELECT COUNT(*) AS c FROM work_units WHERE run_id=?"
        params = [run_id]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        if start is not None:
            sql += " AND start_unix>=?"
            params.append(start)
        if end is not None:
            sql += " AND start_unix<=?"
            params.append(end)
        row = self._one(sql, tuple(params))
        return int(row["c"]) if row else 0

    def query_work_units(self, run_id, task_id=None, start=None, end=None, limit=100000, offset=0, order="start"):
        cols = ("task_id,unit_id,start_ts,end_ts,duration_us,success,bytes,ops,error_code")
        sql = "SELECT %s FROM work_units WHERE run_id=?" % cols
        params = [run_id]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        if start is not None:
            sql += " AND start_unix>=?"
            params.append(start)
        if end is not None:
            sql += " AND start_unix<=?"
            params.append(end)
        sql += " ORDER BY start_unix ASC, id ASC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
        return [dict(r) for r in self._query(sql, tuple(params))]

    def iter_work_units(self, run_id, task_id=None, start=None, end=None, batch=5000, max_rows=None,
                        progress=None, should_stop=None):
        """流式遍历工作单元，键集分页 + 索引顺序遍历（1.9.17 修复）。

        旧实现用 ``LIMIT ? OFFSET ?`` 翻页：offset 越大，SQLite 要先逐条跳过前面所有行，
        千万行的运行导出越到后面越慢（整体 O(n²)），现场表现就是“导出任务一直在执行、
        永远跑不完”。

        这里改成按 ``(task_id, start_unix, id)`` 键集前进：该顺序与索引
        ``idx_wu_run_task(run_id, task_id, start_unix)`` 的存储顺序完全一致（id 是
        INTEGER PRIMARY KEY，即 rowid，隐含在索引尾部），因此 SQLite 直接顺着索引
        取下一批，不再出现 ``USE TEMP B-TREE FOR ORDER BY``。实测 33M 行的运行上，
        每批 5000 行由 9 s 降到 0.02 s。输出顺序为“按任务分组、组内按开始时间升序”。
        """
        cursor_task = None
        cursor_ts = 0.0
        cursor_id = 0
        produced = 0
        while True:
            if should_stop is not None and should_stop():
                return
            sql = ("SELECT id, task_id, unit_id, start_ts, end_ts, start_unix, duration_us, success,"
                   " bytes, ops, error_code FROM work_units WHERE run_id=?")
            params = [run_id]
            if task_id:
                sql += " AND task_id=?"
                params.append(task_id)
            if start is not None:
                sql += " AND start_unix>=?"
                params.append(float(start))
            if end is not None:
                sql += " AND start_unix<=?"
                params.append(float(end))
            if cursor_task is not None:
                if task_id:
                    sql += " AND (start_unix>? OR (start_unix=? AND id>?))"
                    params.extend([cursor_ts, cursor_ts, cursor_id])
                else:
                    sql += (" AND (task_id>? OR (task_id=? AND start_unix>?)"
                            " OR (task_id=? AND start_unix=? AND id>?))")
                    params.extend([cursor_task, cursor_task, cursor_ts,
                                   cursor_task, cursor_ts, cursor_id])
            sql += " ORDER BY task_id ASC, start_unix ASC, id ASC LIMIT ?"
            params.append(int(batch))
            rows = self._query(sql, tuple(params))
            if not rows:
                return
            for r in rows:
                item = dict(r)
                cursor_ts = float(item.pop("start_unix"))
                cursor_id = int(item.pop("id"))
                cursor_task = item.get("task_id")
                yield item
                produced += 1
                if max_rows and produced >= max_rows:
                    return
            if progress is not None:
                progress(produced)
            if len(rows) < batch:
                return

    def work_unit_durations(self, run_id, task_id=None, start=None, end=None, cap=400000):
        sql = "SELECT duration_us FROM work_units WHERE run_id=?"
        params = [run_id]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        if start is not None:
            sql += " AND start_unix>=?"
            params.append(start)
        if end is not None:
            sql += " AND start_unix<=?"
            params.append(end)
        sql += " ORDER BY duration_us ASC LIMIT ?"
        params.append(int(cap))
        return [int(r["duration_us"]) for r in self._query(sql, tuple(params))]

    # ------------------------------------------------- 单元计数缓存（1.9.17）
    #: 计数缓存的格子宽度（秒）。与 stat_buckets 的 5 分钟桶同粒度，
    #: 查询“近 5 分钟 / 1 小时 / …”时只做区间求和，且两端不足一格的部分
    #: 直接回原始表补齐，所以结果仍是精确值（不是估算）。
    UNIT_BIN_SEC = 300

    def unit_bins_covered(self, run_id):
        """缓存可信到哪个时刻（右开区间），没有缓存时返回 None。

        水位线存在 unit_bin_state 里，不能再用 MAX(bin_start) 推：没有单元的空档
        不会写格子，末尾空几分钟就会让“已覆盖”永远追不上运行结束时刻，
        结果每次查询都退回全量统计（千万行 15 秒以上）。
        """
        row = self._one("SELECT covered_to FROM unit_bin_state WHERE run_id=?", (run_id,))
        if not row or row["covered_to"] is None:
            return None
        return float(row["covered_to"])

    def _set_unit_bins_covered(self, run_id, covered_to):
        """水位线只向前推，不回退（并发调用时也不会把已汇总的区间重算）。"""
        old = self.unit_bins_covered(run_id)
        value = float(covered_to)
        if old is not None and old >= value:
            return old
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO unit_bin_state(run_id, covered_to) VALUES(?,?)",
                    (run_id, value))
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT unit_bin_state", None, exc)
        return value

    def unit_bins_clear(self, run_id):
        self._exec("DELETE FROM unit_bins WHERE run_id=?", (run_id,))
        self._exec("DELETE FROM unit_bin_state WHERE run_id=?", (run_id,))

    def _write_unit_bins(self, rows):
        rows = [tuple(r) for r in (rows or []) if r and r[3]]
        if not rows:
            return 0
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO unit_bins(run_id, task_id, bin_start, n, dur_sum_us, ok_n) "
                    "VALUES(?,?,?,?,?,?)", rows)
                self._conn.commit()
            except sqlite3.Error as exc:
                self._db_error("INSERT unit_bins", None, exc)
        return len(rows)

    def unit_bins_build(self, run_id, end_ts=None, progress=None, should_stop=None, lag_sec=0):
        """把工作单元按 (任务, 5 分钟) 汇总进缓存，可增量调用。

        progress(frac, bins, tid) 用于汇报进度；should_stop() 返回真时提前退出
        （已写入的格子保留，下次从这里继续）。返回统计信息字典。

        lag_sec：末尾保留多少秒不写水位线（运行中的任务用，避免“刚汇总完又有
        单元落进这一格”导致少数）。已停止的任务传 0，水位线直接推到结束时刻。
        """
        bin_sec = self.UNIT_BIN_SEC
        covered = self.unit_bins_covered(run_id)
        tasks = [t.get("task_id") for t in (self.get_tasks(run_id) or []) if t.get("task_id")]
        spans = []
        max_hi = None
        for tid in tasks:
            row = self._one("SELECT MIN(start_unix) AS a, MAX(start_unix) AS b FROM work_units "
                            "WHERE run_id=? AND task_id=?", (run_id, tid))
            if not row or row["a"] is None:
                continue
            lo = float(row["a"]) if covered is None else max(float(row["a"]), float(covered))
            hi = float(row["b"]) if end_ts is None else min(float(row["b"]), float(end_ts))
            max_hi = hi if max_hi is None else max(max_hi, hi)
            if hi < lo:
                continue
            spans.append((tid, lo, hi))
        total_bins = sum(int((hi - lo) // bin_sec) + 1 for _tid, lo, hi in spans) or 1
        done_bins = 0
        written = 0
        for tid, lo, hi in spans:
            start = float(int(lo // bin_sec) * bin_sec)
            while start <= hi:
                if should_stop is not None and should_stop():
                    return {"bins": written, "partial": True, "covered": self.unit_bins_covered(run_id)}
                stop = start + bin_sec
                row = self._one(
                    "SELECT COUNT(*) AS n, SUM(duration_us) AS d, SUM(success) AS ok"
                    " FROM work_units WHERE run_id=? AND task_id=? AND start_unix>=? AND start_unix<?",
                    (run_id, tid, start, stop))
                if row and row["n"]:
                    written += self._write_unit_bins(
                        [(run_id, tid, int(start), int(row["n"]), int(row["d"] or 0), int(row["ok"] or 0))])
                start = stop
                done_bins += 1
                if progress is not None:
                    progress(min(1.0, done_bins / float(total_bins)), done_bins, tid)
        # 水位线只到“最后一个有单元的时刻”（运行中的任务再留 lag_sec 尾巴
        # 交给原始表实时统计：那一小段随时会有新单元落进来）
        if max_hi is not None:
            self._set_unit_bins_covered(run_id, max(0.0, float(max_hi) - float(lag_sec or 0)))
        return {"bins": written, "partial": False, "covered": self.unit_bins_covered(run_id)}

    def unit_bounds(self, run_id):
        """业务单元的首末开始时刻（各走一次索引定位，不做全表统计）。

        3360 万行的一次 MIN/MAX 如果写成 ``SELECT MIN(start_unix), MAX(start_unix)``
        还能用索引，但再加 COUNT/AVG 就退化成全表扫描（三分钟）。分段与报告只需要
        两个时间点，因此这里按任务分别取 MIN/MAX（idx_wu_run_task 直接命中）。
        """
        rows = self._query("SELECT task_id, MIN(start_unix) AS a, MAX(start_unix) AS b "
                           "FROM work_units WHERE run_id=? GROUP BY task_id", (run_id,))
        first = None
        last = None
        for r in rows:
            if r["a"] is None:
                continue
            a = float(r["a"])
            b = float(r["b"])
            first = a if first is None else min(first, a)
            last = b if last is None else max(last, b)
        return first, last

    def unit_last_ts(self, run_id):
        """最后一条业务单元的开始时刻。

        必须逐任务取 MAX：``WHERE run_id=?`` 的 MAX 会顺着索引把该运行的全部
        单元扫一遍（3300 万行要 8~9 秒），而 ``run_id=? AND task_id=?`` 只是一次
        索引定位（毫秒级），再取各任务的最大值即可。
        """
        best = None
        for t in self.get_tasks(run_id) or []:
            tid = t.get("task_id")
            if not tid:
                continue
            row = self._one("SELECT MAX(start_unix) AS b FROM work_units"
                            " WHERE run_id=? AND task_id=?", (run_id, tid))
            if row and row["b"] is not None:
                best = float(row["b"]) if best is None else max(best, float(row["b"]))
        if best is not None:
            return best
        row = self._one("SELECT MAX(start_unix) AS b FROM work_units WHERE run_id=?", (run_id,))
        return float(row["b"]) if row and row["b"] is not None else None

    def unit_bins_sum(self, run_id, start, end, task_id=None):
        """按格求和（内部用）：区间内整格部分的 计数 / 耗时合计 / 成功数。"""
        sql = ("SELECT COALESCE(SUM(n),0) AS n, COALESCE(SUM(dur_sum_us),0) AS d,"
               " COALESCE(SUM(ok_n),0) AS ok FROM unit_bins"
               " WHERE run_id=? AND bin_start>=? AND bin_start<?")
        params = [run_id, float(start), float(end)]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        row = self._one(sql, tuple(params))
        return {"n": int(row["n"] or 0), "dur_sum_us": int(row["d"] or 0), "ok_n": int(row["ok"] or 0)}

    def _raw_unit_sum(self, run_id, task_id, start, end):
        sql = ("SELECT COUNT(*) AS n, COALESCE(SUM(duration_us),0) AS d,"
               " COALESCE(SUM(success),0) AS ok FROM work_units"
               " WHERE run_id=? AND start_unix>=? AND start_unix<?")
        params = [run_id, float(start), float(end)]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        row = self._one(sql, tuple(params))
        return {"n": int(row["n"] or 0), "dur_sum_us": int(row["d"] or 0), "ok_n": int(row["ok"] or 0)}

    def unit_stats_range(self, run_id, start, end, task_id=None):
        """区间内业务单元的 精确 单元数 / 耗时合计 / 成功数。

        整格部分走 unit_bins（毫秒级），两端不足一格的部分回原始表补齐；
        缓存只覆盖到中间某时刻时，后半段直接查原始表（运行中的任务就是这样，
        尾巴只有几分钟的量，代价很小），所以结果始终是精确值。
        """
        s = float(start)
        e = float(end)
        total = {"n": 0, "dur_sum_us": 0, "ok_n": 0}
        if e <= s:
            total["bins"] = True
            return total
        bin_sec = self.UNIT_BIN_SEC
        covered = self.unit_bins_covered(run_id)
        if covered is None:
            out = self._raw_unit_sum(run_id, task_id, s, e)
            out["bins"] = False
            return out
        bin_e = min(e, float(covered))          # 缓存可信的右端
        if bin_e > s:
            core_s = float(int(-(-s // bin_sec)) * bin_sec)    # 向上取整到格边界
            core_e = float(int(bin_e // bin_sec) * bin_sec)    # 向下取整
            if core_e > core_s:
                part = self.unit_bins_sum(run_id, core_s, core_e, task_id)
                for k in total:
                    total[k] += part[k]
                if s < core_s:
                    part = self._raw_unit_sum(run_id, task_id, s, core_s)
                    for k in total:
                        total[k] += part[k]
                if bin_e > core_e:
                    part = self._raw_unit_sum(run_id, task_id, core_e, bin_e)
                    for k in total:
                        total[k] += part[k]
            else:
                # 区间落在一格之内（或正好跨一格边界但不足整格）：直接查原始表
                part = self._raw_unit_sum(run_id, task_id, s, bin_e)
                for k in total:
                    total[k] += part[k]
        if e > bin_e:
            # 缓存之后的尾巴（运行中的任务最近几分钟）直接查原始表
            part = self._raw_unit_sum(run_id, task_id, max(s, bin_e), e)
            for k in total:
                total[k] += part[k]
        total["bins"] = True
        return total

    def unit_counts_window(self, run_id, end_ts, windows, task_ids=None):
        """一次算完多个“最近 N 秒”窗口的完成单元数（精确）。

        windows: [(key, 秒)]，end_ts 为窗口右端。返回 {task_id: {key: 个数}}。
        """
        out = {}
        end_ts = float(end_ts)
        for tid in (task_ids or [t.get("task_id") for t in (self.get_tasks(run_id) or [])]):
            if not tid:
                continue
            cell = {}
            for key, sec in windows:
                cell[key] = self.unit_stats_range(run_id, end_ts - float(sec), end_ts, tid)["n"]
            out[tid] = cell
        return out

    def sample_durations(self, run_id, task_id, start, end, strata=64, per=200):
        """分层抽样拿一批完成耗时（用于大区间的 P95 估算）。

        把区间等分成 strata 段，每段按时间顺序取前 per 条，天然按时间均匀分布，
        不受某一时段负载高低的影响；返回 (样本列表, 抽样说明)。
        """
        s = float(start)
        e = float(end)
        if e <= s:
            return [], {"strata": 0, "per": 0}
        step = (e - s) / float(strata)
        out = []
        for i in range(strata):
            a = s + i * step
            b = a + step
            rows = self._query(
                "SELECT duration_us FROM work_units WHERE run_id=? AND task_id=?"
                " AND start_unix>=? AND start_unix<? ORDER BY start_unix LIMIT ?",
                (run_id, task_id, a, b, int(per)))
            out.extend(int(r["duration_us"] or 0) for r in rows)
        return out, {"strata": strata, "per": per}

    def work_unit_summary(self, run_id, task_id=None, start=None, end=None):
        sql = ("SELECT COUNT(*) AS cnt, AVG(duration_us) AS avg_us, MIN(duration_us) AS min_us, "
               "MAX(duration_us) AS max_us, SUM(success) AS ok, SUM(bytes) AS bytes, SUM(ops) AS ops, "
               "MIN(start_unix) AS first_ts, MAX(end_unix) AS last_ts FROM work_units WHERE run_id=?")
        params = [run_id]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        if start is not None:
            sql += " AND start_unix>=?"
            params.append(start)
        if end is not None:
            sql += " AND start_unix<=?"
            params.append(end)
        row = self._one(sql, tuple(params))
        return dict(row) if row else {}

    # --------------------------------------------------------------- segments
    def add_segment(self, run_id, name, start_unix, end_unix, task_id=None, actor="system", auto=False):
        seg_id = new_id("seg")
        self._exec(
            """INSERT INTO segments(id,run_id,task_id,name,start_ts,end_ts,start_unix,end_unix,created_by,created_at,auto)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (seg_id, run_id, task_id, name, to_iso(start_unix), to_iso(end_unix),
             start_unix, end_unix, actor, now_iso(), 1 if auto else 0),
        )
        return seg_id

    def list_segments(self, run_id):
        return [dict(r) for r in self._query(
            "SELECT * FROM segments WHERE run_id=? ORDER BY start_unix", (run_id,))]

    def get_segment(self, seg_id):
        row = self._one("SELECT * FROM segments WHERE id=?", (seg_id,))
        return dict(row) if row else None

    def delete_segment(self, seg_id):
        self._exec("DELETE FROM segments WHERE id=?", (seg_id,))

    # ---------------------------------------------------------------- events
    def add_event(self, run_id, event_type, detail=None, actor="system", ts=None):
        ts = ts or time.time()
        self._exec(
            "INSERT INTO events(run_id,ts,ts_unix,event_type,detail_json,actor) VALUES(?,?,?,?,?,?)",
            (run_id, to_iso(ts), ts, event_type,
             json.dumps(detail or {}, ensure_ascii=False), actor),
        )

    def list_events(self, run_id, limit=500, event_type=None):
        sql = "SELECT * FROM events WHERE run_id=?"
        params = [run_id]
        if event_type:
            sql += " AND event_type=?"
            params.append(event_type)
        sql += " ORDER BY ts_unix ASC, id ASC LIMIT ?"
        params.append(int(limit))
        out = []
        for row in self._query(sql, tuple(params)):
            item = dict(row)
            item["detail"] = json.loads(item["detail_json"]) if item.get("detail_json") else {}
            out.append(item)
        return out

    # --------------------------------------------------------------- exports
    def add_export(self, run_id, fmt, path, status="pending", error_code=None, message=None):
        exp_id = new_id("exp")
        self._exec(
            """INSERT INTO exports(id,run_id,format,path,status,error_code,message,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (exp_id, run_id, fmt, path, status, error_code, message, now_iso()),
        )
        return exp_id

    def update_export(self, exp_id, **fields):
        if not fields:
            return
        if fields.get("status") in ("done", "failed", "stopped", "interrupted"):
            fields.setdefault("finished_at", now_iso())
        cols = ", ".join("%s=?" % k for k in fields)
        self._exec("UPDATE exports SET %s WHERE id=?" % cols, tuple(fields.values()) + (exp_id,))

    def pending_export(self, formats=None):
        """取出一个待执行的导出任务（按创建时间先来先做）。

        ``formats`` 给出时只在该格式子集里取（1.10.0 起报告与数据导出分队列，
        各队列的并发度可分别配置，见 :class:`loadsim.jobs.ExportLane`）。
        """
        sql = "SELECT * FROM exports WHERE status='pending'"
        params = []
        items = [str(f).lower() for f in (formats or [])]
        if items:
            sql += " AND format IN (%s)" % ",".join("?" * len(items))
            params.extend(items)
        sql += " ORDER BY created_at LIMIT 1"
        row = self._one(sql, tuple(params))
        return dict(row) if row else None

    def mark_stale_exports(self, stale_sec=180):
        """把“运行中但心跳已停”的任务标为已中断。

        服务重启/进程异常退出后，库里会残留 status=running 的记录，
        页面显示“一直在执行”，其实后面的工作线程早没了（1.9.16 及更早的现场现象）。
        """
        now = time.time()
        changed = 0
        for r in [dict(x) for x in self._query("SELECT * FROM exports WHERE status='running'")]:
            hb = r.get("heartbeat")
            if not hb or now - float(hb) > stale_sec:
                self.update_export(r["id"], status="interrupted", stage="已中断",
                                   detail=None,
                                   message="服务重启或进程异常导致任务中断，可按“继续”重新执行")
                changed += 1
        return changed

    def delete_export(self, exp_id):
        row = self.get_export(exp_id)
        if row:
            self._exec("DELETE FROM exports WHERE id=?", (exp_id,))
        return row

    def list_all_exports(self, status=None, limit=200):
        if status:
            return [dict(r) for r in self._query(
                "SELECT * FROM exports WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, int(limit)))]
        return [dict(r) for r in self._query(
            "SELECT * FROM exports ORDER BY created_at DESC LIMIT ?", (int(limit),))]

    def list_exports(self, run_id):
        return [dict(r) for r in self._query(
            "SELECT * FROM exports WHERE run_id=? ORDER BY created_at DESC", (run_id,))]

    def get_export(self, exp_id):
        row = self._one("SELECT * FROM exports WHERE id=?", (exp_id,))
        return dict(row) if row else None

    # ----------------------------------------------------------------- audit
    def audit(self, action, obj=None, detail=None, actor="system"):
        ts = time.time()
        self._exec(
            "INSERT INTO audit(ts,ts_unix,actor,action,object,detail_json) VALUES(?,?,?,?,?,?)",
            (to_iso(ts), ts, actor, action, obj or "", json.dumps(detail or {}, ensure_ascii=False)),
        )

    def list_audit(self, limit=200):
        out = []
        for row in self._query("SELECT * FROM audit ORDER BY ts_unix DESC LIMIT ?", (int(limit),)):
            item = dict(row)
            item["detail"] = json.loads(item["detail_json"]) if item.get("detail_json") else {}
            out.append(item)
        return out

    # --------------------------------------------------------- 定时汇总（stat_buckets）
    #: 需要按时间段统计的指标（键 = 业务类型或 system）
    STAT_METRICS = ("unit_avg_us", "unit_rate", "latency_avg_ms",
                    "cpu_percent", "cpu_mhz", "mem_used_mib", "disk_read_mbps",
                    "disk_write_mbps", "disk_util_percent", "net_rx_mbps", "net_tx_mbps",
                    # 资源占用归因：本软件模拟负载 / 其他程序分开统计
                    "cpu_load_percent", "cpu_other_percent", "mem_load_mib", "mem_other_mib",
                    "io_load_mbps", "io_other_mbps", "net_load_mbps", "net_other_mbps")
    STAT_BUCKET_SEC = 300

    def add_stat_buckets(self, rows):
        """写入汇总桶（幂等：同 (metric,key,bucket) 整行覆盖）。

        注意：不能用 UPSERT（``ON CONFLICT ... DO UPDATE``）。SQLite 3.24 以下
        不支持该语法，CentOS 7 / 麒麟等自带 3.7.17 会报 near "ON": syntax error，
        导致汇总桶一条也写不进去 —— 页面表现为“平均完成耗时在该时段暂无汇总”，
        而实时值（内存态）正常。改用 ``INSERT OR REPLACE``：语义等价（按主键整行
        替换，累计值本就整行覆写），所有 SQLite 版本通用。
        """
        rows = [tuple(r) for r in (rows or []) if r]
        if not rows:
            return 0
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO stat_buckets(metric, key, bucket, total, count) "
                    "VALUES(?,?,?,?,?)", rows)
                self._conn.commit()
                self.stat_write_error = None
            except sqlite3.Error as exc:
                self.stat_write_error = "%s" % exc
                self._db_error("INSERT OR REPLACE stat_buckets（%d 行）" % len(rows), rows[:1], exc)
        return len(rows)

    def stat_bucket_count(self):
        row = self._one("SELECT COUNT(*) AS n FROM stat_buckets")
        return int(row["n"]) if row else 0

    def stat_average(self, start_ts, end_ts, metrics=None):
        """区间内按指标/键求平均值（加权：SUM(total)/SUM(count)）。

        返回 ``{metric: {key: {"avg": x, "count": n, "seconds": 桶数*300}}}``。
        """
        wanted = tuple(metrics or self.STAT_METRICS)
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._query(
            "SELECT metric, key, SUM(total) AS total, SUM(count) AS cnt, "
            "COUNT(*) AS buckets FROM stat_buckets "
            "WHERE metric IN (%s) AND bucket >= ? AND bucket <= ? "
            "GROUP BY metric, key" % placeholders,
            tuple(wanted) + (float(start_ts), float(end_ts)))
        out = {}
        for row in rows:
            cnt = int(row["cnt"] or 0)
            if cnt <= 0:
                continue
            out.setdefault(row["metric"], {})[row["key"]] = {
                "avg": float(row["total"]) / cnt,
                "count": cnt,
                "buckets": int(row["buckets"] or 0),
            }
        return out

    def stat_coverage(self, start_ts, end_ts):
        """区间内实际有汇总数据的秒数（用于提示“该时间段内无运行数据”）。"""
        row = self._one(
            "SELECT COUNT(DISTINCT bucket) AS n FROM stat_buckets WHERE bucket >= ? AND bucket <= ?",
            (float(start_ts), float(end_ts)))
        return int(row["n"] or 0) * self.STAT_BUCKET_SEC if row else 0

    def backfill_stat_buckets(self, logger=None, batch_commit=True):
        """用已有 samples 回填汇总桶（仅当汇总表为空时执行一次）。

        逐 run 聚合，避免对大表做全表扫描；每个 run 提交一次，失败不影响整体。
        返回写入的桶行数。
        """
        log = logger or self._log
        if self.stat_bucket_count() > 0:
            return 0
        row = self._one("SELECT COUNT(*) AS n FROM samples")
        if not row or not row["n"]:
            return 0
        total_rows = int(row["n"])
        span = self.STAT_BUCKET_SEC
        placeholders = ",".join("?" for _ in self.STAT_METRICS)
        task_types = {}
        for item in self._query("SELECT run_id, task_id, load_type FROM tasks"):
            task_types[(item["run_id"], item["task_id"])] = item["load_type"]
        written = 0
        runs = [r["id"] for r in self._query("SELECT id FROM runs ORDER BY created_at")]
        log.info("开始回填历史统计（%d 条采样、%d 个运行），完成后按时间段统计无需再扫原始表",
                 total_rows, len(runs))
        for run_id in runs:
            try:
                rows = self._query(
                    "SELECT metric, task_id, CAST(ts_unix / ? AS INTEGER) * ? AS bucket, "
                    "SUM(actual_value) AS total, COUNT(*) AS cnt FROM samples "
                    "WHERE run_id = ? AND actual_value IS NOT NULL AND metric IN (%s) "
                    "GROUP BY 1, 2, 3" % placeholders,
                    (span, span, run_id) + tuple(self.STAT_METRICS))
            except LoadsimError as exc:
                log.warning("回填 %s 失败：%s", run_id, exc)
                continue
            payload = []
            for item in rows:
                task_id = item["task_id"]
                key = task_types.get((run_id, task_id)) if task_id else "system"
                if not key:
                    continue
                payload.append((item["metric"], key, int(item["bucket"]),
                                float(item["total"]), int(item["cnt"])))
            if payload:
                written += self.add_stat_buckets(payload)
            if batch_commit:
                log.debug("回填运行 %s：%d 个桶", run_id, len(payload))
        log.info("历史统计回填完成：写入 %d 个统计桶", written)
        return written

    # ------------------------------------------------------------- retention
    def purge_old_data(self, retention_days, batch_size=5000):
        """清理过期数据；不删除处于运行状态的 run（FR-12）。

        大数据量（单表数十万行以上）时按 ``batch_size`` 分批删除，每批单独提交并
        释放存储锁：既避免长时间持有写事务阻塞其它请求（健康检查/页面查询），
        也避免一次 DELETE 产生的巨大回滚日志。调用方应放在后台线程执行。
        """
        if not retention_days or retention_days <= 0:
            return {"runs": 0, "work_units": 0, "samples": 0}
        cutoff = time.time() - retention_days * 86400
        cutoff_iso = to_iso(cutoff)
        rows = self._query(
            "SELECT id FROM runs WHERE status NOT IN ('running','paused','scheduled') AND created_at < ?",
            (cutoff_iso,),
        )
        run_ids = [r["id"] for r in rows]
        if not run_ids:
            return {"runs": 0, "work_units": 0, "samples": 0}
        deleted = {"runs": 0, "work_units": 0, "samples": 0}
        batch = max(1, int(batch_size or 5000))
        for rid in run_ids:
            for table in ("work_units", "samples", "tasks", "segments", "events", "exports", "runs"):
                col = "id" if table == "runs" else "run_id"
                total = 0
                while True:
                    with self._lock:
                        cur = self._conn.execute(
                            "DELETE FROM %s WHERE rowid IN "
                            "(SELECT rowid FROM %s WHERE %s=? LIMIT ?)" % (table, table, col),
                            (rid, batch),
                        )
                        n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                        self._conn.commit()
                    total += n
                    if n < batch:
                        break
                key = {"work_units": "work_units", "samples": "samples", "runs": "runs"}.get(table)
                if key:
                    deleted[key] += total
        self._stats_cache = None
        return deleted

    def stats(self):
        """数据量统计（概览页 / 系统信息 / 巡检脚本共用）。

        ``samples`` 与 ``work_units`` 是千万行级时序表：3 千万行时 ``COUNT(*)``
        冷缓存要几十秒（实测 >40 s，且持有连接锁会把健康检查一起拖死）。
        因此小表做精确计数，大表用 ``MAX(rowid)`` 取上界（O(1)），并缓存 30 秒。
        上界在删除历史数据后可能略大于实际条数，页面据此标注"约"。
        """
        now = time.time()
        cached = self._stats_cache
        if cached and now - cached[0] < self.STATS_TTL:
            return dict(cached[1])
        out = {}
        for table in ("scenarios", "runs", "tasks", "segments", "events", "exports"):
            row = self._one("SELECT COUNT(*) AS c FROM %s" % table)
            out[table] = int(row["c"]) if row else 0
        for table in ("samples", "work_units"):
            out[table] = self._rowid_bound(table)
        out["samples_approximate"] = True
        out["work_units_approximate"] = True
        try:
            out["db_size_bytes"] = os.path.getsize(self.path)
        except OSError:
            out["db_size_bytes"] = 0
        self._stats_cache = (now, dict(out))
        return out

    def _rowid_bound(self, table):
        """行数上界：走 rowid 索引的 MAX，O(1) 返回，不扫表。"""
        try:
            with self._lock:
                row = self._conn.execute("SELECT MAX(rowid) AS m FROM %s" % table).fetchone()
            return int(row["m"]) if row and row["m"] else 0
        except sqlite3.Error:
            return 0

    def stats_exact(self):
        """精确统计（维护窗口/离线用）：会全表扫描，勿在接口里调用。"""
        out = self.stats()
        for table in ("samples", "work_units"):
            try:
                with self._lock:
                    row = self._conn.execute("SELECT COUNT(*) AS c FROM %s" % table).fetchone()
                out[table] = int(row["c"]) if row else 0
                out[table + "_approximate"] = False
            except sqlite3.Error:
                pass
        return out


def open_store(path, logger=None):
    try:
        return Store(path, logger=logger)
    except sqlite3.Error as exc:
        raise LoadsimError(ErrorCode.DB_ERROR, "数据库初始化失败: %s" % exc)

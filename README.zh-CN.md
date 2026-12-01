<div align="center">

<img src="docs/assets/banner.svg" alt="loadsim — 服务器业务负载模拟与性能记录" width="100%">

# loadsim

**一台服务器、一个零依赖的 Python 工具，产出一份能拿去评审的性能报告。**

[![CI](https://github.com/Rentong1979Beijing/loadsim/actions/workflows/ci.yml/badge.svg)](https://github.com/Rentong1979Beijing/loadsim/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-357%20passed-brightgreen.svg)](tests/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-success.svg)](#why-another-load-generator)
[![Platform](https://img.shields.io/badge/platform-x86__64%20%7C%20aarch64-lightgrey.svg)](#平台支持)
[![Offline](https://img.shields.io/badge/install-offline-informational.svg)](#快速开始)

[English](README.md) | [简体中文](README.zh-CN.md)

</div>

---

## 为什么要再造一个压测工具

`stress-ng`、`sysbench`、`fio`、`wrk` 各回答一个问题：*这台机器有多快*。
但当你需要**验收**一台服务器，或者要向不在现场的人证明某次变更确实导致了性能退化时，你需要的是另外四件事：

| | `stress-ng` / `sysbench` / `fio` / `wrk` | **loadsim** |
| --- | --- | --- |
| 负载类型 | 一个工具一种 | **计算 + 内存 + IO + 网络，同一次运行内混合** |
| 负载形态 | “能跑多快跑多快” | **你指定的固定速率**，由闭环控制守住 |
| 归因：到底是谁用的 CPU | 没有 | **模拟负载与其他程序分开计量** |
| 时序数据落库 | 没有（只有终端输出） | 3 秒采样，汇总到 1 分钟 / 3 分钟 / 1 小时 |
| 交付物 | 终端里一串数字 | **带图表、表格与结论的 DOCX 报告** |
| 隔离网内安装 | 要编译依赖 | **解包、`./install.sh`、结束——只用标准库** |

loadsim 面向的是那种无聊但高风险场景：一排新到的服务器、没有外网、凌晨两点的变更窗口，
以及一份半年后还要被翻出来复核的验收文档。

## 主要能力

**负载注入**
- 四类业务负载——计算、内存、IO、网络——可在同一次运行中混合，各自独立设定速率。
- **开环固定速率**（令牌桶每 10 ms 派发）：目标是“每秒多少个业务单元”，不是“跑满”。设备变慢时不降速，
  表现为在途数、延迟、超时上升——这才是你真正想量的东西。
- **带显式容差的稳态判定**：实际值连续落在容差内 `settle_sec`（CPU ±5 个百分点、内存 `max(5%, 64 MiB)`、IO 与网络 ±10%）才算达标；达不到时会给出原因分类（核数不足、cgroup 配额、页缓存、磁盘饱和、链路带宽），而不是扔一个数字。
- 安全上限（`safety.max_cpu_percent`、`max_memory_mib`）会压住任何越界的速率配置。
- 每任务独立工作进程，可选 NUMA 绑核、CPU 亲和、`O_DIRECT` IO 与自动块对齐。
- 支持爬坡、工作日/周末窗口、绝对时间与周期性调度（含跨零点）。

**测量**
- 主频取 **MSR `IA32_APERF`/`IA32_MPERF` 增量比**实测值，而不是在无调频驱动的服务器上恒等于标称值的 `cpuinfo`；
  取源顺序为 MSR → 调频驱动 → cpuinfo，并在页面与报告中标注实际来源。
- **资源归因**：CPU / 内存 / 磁盘 / 网络各自拆成“本工具模拟负载”与“其他程序”，
  “CPU 50% 但负载只有 5 个/秒”这种情况不再无解。
- 业务单元级延迟（均值 / P50 / P90 / P95 / P99 / 最大）、吞吐、在途、丢弃与超时，每秒采样、3 秒落库。
- 三级汇总（1 分钟 / 3 分钟 / 1 小时），3000 万行历史照样 **0.27 秒**画出 1 周曲线。

**输出**
- Web 控制台（不装插件、不依赖 CDN，隔离网可用）：创建 / 启动 / 暂停 / 停止、实时调速、曲线、对比与导出。
- **DOCX 报告**：封面、硬件与平台、配置、分章节统计、主频分析、主频与耗时关联性、
  分时段曲线，以及一个回答“测试工具自己是不是瓶颈”的**自身开销附录**。
- 图表由内置的 **16×16 点阵 + 691 字中文子集**在进程内光栅化，不需要字体文件、不需要 Cairo、不需要 matplotlib
  ——最小化安装、完全离线也能出中文图。
- CSV（带 BOM，Excel 直接打开）、XLSX（6 个工作表）、JSON、DOCX。

**运维**
- 默认开启认证（PBKDF2-HMAC-SHA256，20 万次迭代）、会话 Cookie、CSRF 令牌、按 IP 的登录限速、网段白名单、审计日志，
  以及**在服务端每个路由统一校验的角色写权限**。
- HTTPS 自签名证书（SAN 覆盖本机 IP），同时保留 HTTP 端口供 REST 客户端与证书下载。
- 升级脚本在**停服务之前**用 `conn.backup` + `PRAGMA quick_check` 备份数据库，校验不过直接中止、保留最近 3 份；
  升级失败时运行中的服务完全不受影响。
- 磁盘占用有界：保留期、汇总层裁剪、键集分页流式导出。

## 界面

| 概览——实时指标、占用归因、最近运行 | 运行控制——任务、调速、实时曲线 |
| --- | --- |
| ![概览](screenshots/02-overview.png) | ![运行控制](screenshots/03-control.png) |
| **向导——选类型，给标定后的建议值** | **报告——章节、分时段曲线、DOCX 导出** |
| ![向导](screenshots/05-wizard-filled.png) | ![报告](screenshots/08-reports.png) |
| **曲线悬停读数** | **多时间段对比** |
| ![曲线](screenshots/11-curve-hover.png) | ![对比](screenshots/15-segment-compare.png) |

更多见 [`screenshots/`](screenshots/)。

## 报告里的图长什么样

下面是真实报告里的一个时段——所有标题、图例、坐标轴文字都由进程内的点阵渲染器绘制，而在生成这份
报告的机器上**没有安装任何字体**：

<img src="docs/assets/report-chart.png" alt="中文报告图表：CPU、主频、内存、磁盘、网络、业务单元速率与耗时" width="720">

## 快速开始

环境：Linux（RHEL/CentOS 7.6+、openEuler、Kylin V10、Ubuntu 18.04+、Debian 10+），Python 3.8+，安装需 root。
除此之外**没有任何依赖**——不装 pip、不装编译器、不依赖标准库以外的运行时。

```bash
git clone https://github.com/Rentong1979Beijing/loadsim.git
cd loadsim
sudo ./install.sh                  # 监听 0.0.0.0:8088，自动生成登录口令
loadsim doctor                     # 环境自检，失败项为 0 即通过
sudo systemctl start loadsimd
```

安装脚本会直接打印局域网访问地址，同网段任意机器用浏览器打开即可：

```
  浏览器访问：https://192.168.1.20:8443/
  登录账号：  admin
  登录口令：  见 /etc/loadsim/admin-password
```

也可以全程走命令行：

```bash
loadsim validate -f examples/scenario_mixed.yaml          # 只校验，不产生负载
loadsim run -f examples/scenario_mixed.yaml --note 基线
loadsim status --detail                                   # 各任务目标值与实际值
loadsim export --run srv-perf-001 --format csv xlsx docx
loadsim stop srv-perf-001
```

目标机没有 git、也不通外网？用 `packaging/build_dist.sh` 打一个 `loadsim-<ver>.tar.gz`，
或用 `packaging/build_rpm.sh` 出 `noarch` RPM，拷过去 `tar -xzf && sudo ./install.sh` 即可。

## 四类业务负载

每个业务单元都刻意做得“大到可测量、小到可调度”——重点在于**单元耗时稳定**，而不是做微基准。

| 类型 | 一个业务单元是 | 常用目标 |
| --- | --- | --- |
| `compute` | 100 万次模乘累加（整数 + 浮点，含防优化写回，可分片到多核） | `cpu_util_percent: 50–90`，`workers: N` |
| `memory` | 对 100 MiB 连续块做一遍完整顺序读写 | `mem_target_mib`、访问模式 |
| `io` | 1000 次 4 KiB 随机写（或 `O_DIRECT`，按页对齐） | `iops`、`bandwidth_mbps` |
| `network` | 一次完整 HTTP GET（8 KiB 请求 / 32 KiB 响应，keep-alive） | `requests_per_sec`，或按“1 单元 = 2000 请求”折算 |

全部按速率与整数计数，所以“20 个/秒”就是每秒完成 20 个单元，跨运行、跨架构、跨内核版本可比
——这正是验收报告需要的性质。

### 为什么速率是开环的

`unit_rate` 是每秒**投放**的业务单元数，由 10 ms 令牌桶派发。loadsim 不会“能跑多快跑多快”然后报个平均值。
设备变慢时速率守住，退化体现在该体现的地方：延迟、在途数、丢弃数、超时数。

只有这样，两次运行才可比——跨固件升级、跨内核版本、跨“x86_64 基线机 vs aarch64 候选机”。
换成“把 CPU 压在 70%”的闭环控制器，机器一变慢它就自动降低投放量，而这恰好是你想量的信号。

`max_in_flight` 限制并发（超出记 `Dropped`），`request_timeout_ms` 限制单个单元的最长执行时间，
`safety.max_cpu_percent` 拦住任何会把机器推过安全边界的配置。

> `cpu_util_percent` 仍可填写以兼容旧配置，但它只在校验阶段折算成速率，不再是控制量。

## 场景文件

一个 YAML 或 JSON 描述整次运行，[`examples/`](examples/) 里有 8 个现成例子。

```yaml
scenario_id: demo-min
name: "最小示例"
timezone: Asia/Shanghai
schedule:
  mode: always

tasks:
  - task_id: cpu-1
    type: compute
    target:
      unit_rate: 4          # 每秒 4 个计算单元
      workers: 4            # 0 = 按核数启动工作进程
      max_in_flight: 64
      request_timeout_ms: 60000
    work_unit:
      unit_ops: 1000000     # 100 万次模乘累加
    control:
      settle_sec: 60

  - task_id: net-1
    type: network
    target:
      protocol: http
      role: client
      remote_host: 127.0.0.1
      remote_port: 9000
      unit_rate: 2          # 1 单元 = 2000 次请求，即 4000 请求/秒
    work_unit:
      unit_reqs: 2000
```

实际值连续落在容差内 `settle_sec`（默认 60 秒）才判定为稳态：
CPU ±5 个百分点、内存 `max(5%, 64 MiB)`、IO 与网络 ±10%。

## Web 控制台

四个页签，全部由守护进程自己提供：

| 页签 | 内容 |
| --- | --- |
| **概览** | CPU / 内存 / 磁盘 / 网络实时指标与“模拟负载 vs 其他程序”归因、一键快速启动、最近运行 |
| **运行控制** | 从模板 / 场景库 / YAML 创建，启动 / 暂停 / 恢复 / 停止，拖滑块实时调速，实时曲线，多段对比 |
| **记录与报告** | 单次运行统计、CSV / XLSX / DOCX 导出、报告模版、事件与审计 |
| **系统与访问** | 平台信息、局域网地址、登录状态、允许网段、改口令、存储用量 |

多个运维可同时打开控制台，所有变更都落到审计表。
`viewer` 账号是只读的，**在请求处理器里强制拦截**，不只是界面上少几个按钮。

## 报告

DOCX 报告由可勾选的章节与可配置的模版字段拼装：

- 封面——单位名称、报告编号、Logo、编制 / 审核 / 批准
- 硬件与平台、主频来源与标定、场景配置
- 分章节统计与**分时段曲线**（1 小时 / 12 小时 / 24 小时 / 1 周，超过 24 段按整倍数合并）
- CPU 主频趋势、主频与业务单元耗时的关联性（皮尔逊、每 +100 MHz 的敏感度、四档分位对比）
- **自身开销附录**——单批写入耗时及其占采样周期的比例、每秒入库行数、本工具 CPU 与常驻内存、
  进程数、数据库体积，以及据此推算的保留期磁盘占用
- 最多 8 条自定义文本块，可挂在封面、任一章节之后或全文末尾

所有时刻按该次运行的场景时区归一，并显式打印 UTC 偏移——报告不可能再和页面差八小时。

## 架构

```mermaid
flowchart LR
    B[浏览器] -->|HTTPS 8443 / REST| API[HTTP API + 认证 + 角色]
    CLI[loadsim 命令行] --> API
    API --> RT[运行时 / 调度器]
    RT -->|速率 + 控制量| W1[工作进程]
    RT --> W2[工作进程]
    RT --> Wn[工作进程 ...]
    W1 --> Q[(共享队列)]
    W2 --> Q
    Wn --> Q
    RT -->|1 秒采样 / 3 秒落库| DB[(SQLite WAL)]
    DB --> RU[汇总 1 分钟 / 3 分钟 / 1 小时]
    DB --> EX[导出队列: 报告 | 数据]
    RU --> CH[绘图器: ASCII 5x7 + 汉字 16x16]
    EX --> CH
    CH --> DOCX[DOCX / CSV / XLSX / JSON]
```

- 守护进程（`loadsimd`）负责调度、采样、控制与入库；工作进程只执行单元并回报。
- 控制器为比例 + PID，带抗积分饱和与预热窗口，冷启动不会把控制量打塌。
- 业务单元耗时用单调时钟测量，不受 NTP 校时影响。
- 两条独立导出队列（报告 / 数据）与两条作业队列（默认 / 对比），大批量 CSV 导不垮报告生成，
  多时间段对比也挡不住页面操作。
- SQLite WAL 模式，启动时按 `schema_version` 迁移，未完成运行可恢复。

## 性能

64 核 x86_64 单机、3000 万条采样的实测：

| 操作 | 结果 |
| --- | --- |
| 3000 万行库上的健康检查 | 2–4 ms |
| 1 周曲线、7 档粒度 | 0.002 – 0.31 秒 |
| 1650 万行汇总补齐（升级后首次启动） | 约 2 分钟，可断点续做 |
| DOCX 报告，26 小时 / 8 章 / 13 段 | 6.0 秒，439 KiB，46 表 36 图 |
| CSV 导出 100 万行 | 约 47 秒（键集分页 + 流式） |
| 自身开销：单批写入 | 每批 3.9 ms，占 5 秒采样周期的 **0.08%** |

## 平台支持

| | x86_64 | aarch64（鲲鹏 920 / 飞腾） |
| --- | --- | --- |
| 平台识别 | `generic_x86_64` | `kunpeng920`（implementer `0x48`，part `0xd01`） |
| NUMA 绑核 | 默认关闭 | 多 NUMA 且未满配时按节点轮转 |
| 计算单元 | 启动时标定到约 20 ms | 同左，无需手改 `iterations` |
| IO 对齐 | 4 KiB | 跟随页大小（4 KiB / 64 KiB），`O_DIRECT` 块大小自动上调 |
| 主频来源 | MSR → 调频驱动 → cpuinfo | 同左 |

同一份代码、同一份场景文件通吃两种架构。`scripts/tune_kunpeng.sh` 会打印（并可选择应用）
常规调优项：固定调频、THP、关闭自动 NUMA 迁移。

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/architecture.md`](docs/architecture.md) | 进程模型、控制环、存储结构、汇总层、导出队列 |
| [`docs/api.md`](docs/api.md) | REST 接口、认证、角色、错误码 |
| [`docs/scenarios.md`](docs/scenarios.md) | 场景字段、默认值、容差 |
| [`docs/reporting.md`](docs/reporting.md) | 报告章节、模版配置、自身开销附录 |
| [`docs/operations.md`](docs/operations.md) | 安装、升级、备份回滚、保留策略、排障 |
| [`CHANGELOG.md`](CHANGELOG.md) | 版本历史 |
| Release 附件 | 正式的需求规格、设计说明与操作使用说明书（DOCX / PDF，中文） |

## 开发

```bash
python3 -m unittest discover -s tests -q          # 357 项测试（缺 OpenSSL 时跳过 3 项）
python3 tools/e2e_demo.py --duration 180 --out ./samples   # 端到端演示并输出样例
python3 tools/make_cnfont.py                      # 重新生成汉字点阵子集
```

测试覆盖控制环、存储与汇总、导出队列、认证与角色门禁、报告模版、图表光栅化、升级与体检逻辑，全程不需要联网。

欢迎贡献，见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [SECURITY.md](SECURITY.md)。

## 许可

Apache License 2.0，见 [LICENSE](LICENSE)。版权所有 © 2026 任彤（Rentong）。

<div align="center">
<sub>为隔离网、混合架构的服务器验收测试而写。</sub>
</div>

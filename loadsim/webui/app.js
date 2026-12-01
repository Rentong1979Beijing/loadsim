/* loadsim Web UI —— 零依赖原生 JS（局域网浏览器远程控制台） */
(function () {
  "use strict";

  var state = {
    auth: null,
    user: "",
    role: "",
    mode: "none",
    tab: "overview",
    templates: [],
    saved: [],
    runs: [],
    runId: "",
    currentRunId: "",
    run: null,
    tasks: [],
    metric: "auto",
    reportRunId: "",
    live: null,
    caps: null,
    wizWindows: [],
    wizSource: "new",
    clock: null,
    resRange: "realtime",
    chartRange: "realtime",
    // 概览与运行实例共用的统计时间段（1h / 12h / 24h / 1w / 1m）
    histRange: "1h",
    hist: null,
    histCustom: null,
    // 单位时间完成单元数量（运行控制页）：窗口 5m / 1h / 12h / 24h / 1w / custom
    ucWin: "1h",
    uc: null,
    ucCustom: null,
    ucRunId: "",
    ucLoading: false,
    // 异步作业（多时间段对比）与导出轮询
    segJobId: "",
    expTimer: null,
    // 曲线窗口翻页：0=最近一个周期，N=往前 N 个周期；anchor 为该粒度下"最新周期"的结束时间
    resBack: 0,
    resAnchor: null,
    resWin: null,
    chartBack: 0,
    chartAnchor: null,
    chartSeq: 0,                  // 曲线请求序号：只渲染最新一次请求的结果
    chartReq: null,               // 当前在途请求（AbortController），换参数时立刻中断
    chartCache: {},               // 同参数 3~15 秒内复用，避免定时刷新反复打库
    resPoints: null,
    resLabel: "",
    resUnit: "",
    resValUnit: " %",
    freqView: "avg",              // 主频曲线看法：avg 均值 / cores 每个核 / norm 归一化
    segRanges: [{ start: "", end: "" }, { start: "", end: "" }],
    segRunId: "",                 // 多时间段对比所针对的测试任务（运行实例）
    resHistory: [],
    resItemSig: "",
    lastProfile: null,
    busy: false,
    timers: []
  };

  var $ = function (id) { return document.getElementById(id); };

  // 曲线悬浮提示（画布内绘制，缩放/截图一致）
  var chartGeom = null, chartHover = -1, chartHoverT = null, resGeom = null, resHover = -1;

  function esc(v) {
    return String(v === null || v === undefined ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function fmt(v, digits) {
    if (v === null || v === undefined || v === "") return "-";
    if (typeof v !== "number") return v;
    return v.toFixed(digits === undefined ? 1 : digits).replace(/\.0+$/, "");
  }

  // 耗时自适应单位：微秒 / 毫秒 / 秒（1.9.17）。
  // 现场 net-server 单元单个耗时只有几十微秒，固定按秒保留小数会全部显示成 0.0，
  // 看起来像“没统计到”，这里按量级换单位。
  function fmtDur(us) {
    var v = Number(us) || 0;
    if (v <= 0) return "0 μs";
    if (v < 1000) return fmt(v, v < 100 ? 1 : 0) + " μs";
    if (v < 1000000) return fmt(v / 1000, v < 10000 ? 2 : 1) + " ms";
    return fmt(v / 1000000, 2) + " s";
  }

  function cookie(name) {
    var m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
    return m ? decodeURIComponent(m[1]) : "";
  }

  var STATUS_LABEL = {
    running: "运行中", paused: "已暂停", scheduled: "等待窗口", created: "待启动",
    stopped: "已停止", completed: "已完成", error: "错误", inactive: "未激活",
    pending: "待启动", starting: "启动中"
  };

  function statusLabel(status) { return STATUS_LABEL[status] || status || ""; }

  function statusBadge(status) {
    var cls = "badge";
    if (status === "running") cls += " run";
    else if (status === "paused" || status === "scheduled" || status === "created") cls += " warn";
    else if (status === "error") cls += " err";
    else if (status === "stopped" || status === "completed") cls += " ok";
    return '<span class="' + cls + '">' + esc(statusLabel(status)) + "</span>";
  }

  // 测试任务名称：优先取运行自身配置里的 name，回退到场景 ID / 运行 ID
  function runName(r) {
    if (!r) return "";
    return r.name || r.task_name || r.scenario_id || r.id || "";
  }

  function parseTime(iso) {
    if (!iso) return null;
    var t = Date.parse(iso);
    return isNaN(t) ? null : t;
  }

  function elapsedText(startIso, stopIso) {
    var start = parseTime(startIso);
    if (!start) return "-";
    var end = parseTime(stopIso) || Date.now();
    var sec = Math.max(0, Math.round((end - start) / 1000));
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return (h ? h + " 小时 " : "") + (h || m ? m + " 分 " : "") + s + " 秒";
  }

  function shortTime(iso) {
    var t = parseTime(iso);
    if (!t) return (iso || "").replace("T", " ").slice(0, 19);
    var d = new Date(t);
    var p = function (n) { return ("0" + n).slice(-2); };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
      p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  // ------------------------------------------------------------------ 请求
  // 只读账号（viewer）的写操作在客户端先拦一次：服务端也会拒（403），
  // 但现场更希望点下去立刻有明确提示，而不是等一个“权限不足”的弹窗。
  var READONLY_EXEMPT = ["/api/v1/auth/logout", "/api/v1/auth/password"];

  function isReadonly() {
    return state.role === "viewer";
  }

  function api(path, options) {
    options = options || {};
    var method = (options.method || "GET").toUpperCase();
    if (state.role === "viewer" && method !== "GET" && method !== "HEAD" &&
        READONLY_EXEMPT.indexOf(path) < 0) {
      var err = new Error("只读账号（viewer）不能执行该操作；如需启停负载或生成报告，请联系管理员调整角色");
      err.code = "permission_denied";
      return Promise.reject(err);
    }
    var headers = options.headers || {};
    headers["Accept"] = "application/json";
    var body = options.body;
    if (body !== undefined && body !== null && typeof body !== "string") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    } else if (options.contentType) {
      headers["Content-Type"] = options.contentType;
    }
    if (method !== "GET" && method !== "HEAD") {
      headers["X-Loadsim-Actor"] = "web";
      var csrf = cookie("loadsim_csrf");
      if (csrf) headers["X-Loadsim-CSRF"] = csrf;
    }
    // 超时保护：接口长期无响应时不要一直挂着（否则页面停在“连接中…”无法登录）。
    // options.signal 可选：曲线换参数时用它中断上一次在途请求，避免旧响应覆盖新图。
    var controller = null, timer = null, onAbort = null;
    var init = { method: method, headers: headers, body: body,
      credentials: "same-origin", cache: "no-store" };
    if (window.AbortController) {
      controller = new window.AbortController();
      init.signal = controller.signal;
      timer = setTimeout(function () {
        try { controller.abort(); } catch (e) { /* 已结束 */ }
      }, options.timeout || 30000);
      if (options.signal) {
        if (options.signal.aborted) {
          try { controller.abort(); } catch (e) { /* 已结束 */ }
        } else if (options.signal.addEventListener) {
          onAbort = function () { try { controller.abort(); } catch (e) { /* 已结束 */ } };
          options.signal.addEventListener("abort", onAbort);
        }
      }
    }
    var clear = function () {
      if (timer) { clearTimeout(timer); timer = null; }
      if (onAbort && options.signal && options.signal.removeEventListener) {
        options.signal.removeEventListener("abort", onAbort);
        onAbort = null;
      }
    };
    return fetch(path, init).then(function (resp) {
      var ctype = resp.headers.get("Content-Type") || "";
      var read = ctype.indexOf("json") >= 0 ? resp.json() : resp.text();
      return read.then(function (data) {
        clear();
        if (resp.status === 401 && path.indexOf("/auth/login") < 0) {
          showLogin("登录已过期，请重新登录");
          throw new Error("未登录");
        }
        if (!resp.ok) {
          var msg = (data && data.error && data.error.message) || data || ("HTTP " + resp.status);
          throw new Error(msg);
        }
        return data;
      });
    }).catch(function (e) {
      clear();
      if (e && (e.name === "AbortError" || /abort/i.test(String(e.message || "")))) {
        throw new Error("请求超时：服务未在 " + Math.round((options.timeout || 30000) / 1000) + " 秒内响应");
      }
      throw e;
    });
  }

  // ------------------------------------------------------------------ 登录
  function showLogin(message) {
    state.busy = false;
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
    $("login-error").textContent = message || "";
    var tip = "首次部署的账号与口令见服务器 /etc/loadsim/admin-password。";
    if (state.mode === "token") tip = "当前为令牌模式：请在“口令”栏填入 api.token。";
    $("login-tip").textContent = tip;
    setTimeout(function () { $("login-pass").focus(); }, 60);
  }

  // 按角色调整界面：只读账号把所有写按钮置灰并给出说明（服务端另有拦截）
  var WRITE_SELECTORS = [
    "[data-act]", "[data-exp]", "#btn-quick-start", "#btn-run-delete",
    "#btn-seg-add", "#btn-seg-compare", "#btn-seg-cancel",
    "#btn-wz-add-window", "#btn-wz-preview", "#btn-wz-create", "#btn-wz-start",
    "#btn-report-docx", "#btn-tpl-default", "#btn-tpl-save", "#btn-tpl-reset",
    "#btn-usr-add", "#btn-audit-export"
  ];

  function applyRole() {
    var readonly = isReadonly();
    document.body.setAttribute("data-role", state.role || "none");
    if ($("role-banner")) {
      $("role-banner").classList.toggle("hidden", !readonly);
    }
    WRITE_SELECTORS.forEach(function (sel) {
      document.querySelectorAll(sel).forEach(function (el) {
        if (readonly) {
          el.disabled = true;
          el.title = "只读账号不能修改；如需操作请联系管理员调整角色";
          el.classList.add("readonly-off");
        } else {
          el.disabled = false;
          if (el.classList.contains("readonly-off")) {
            el.classList.remove("readonly-off");
            el.removeAttribute("title");
          }
        }
      });
    });
    document.querySelectorAll("#tpl-sections input, #tpl-start, #tpl-end, #tpl-period").forEach(function (el) {
      el.disabled = readonly;
    });
    if ($("user-pill")) {
      var label = { admin: "管理员", operator: "操作员", viewer: "只读" }[state.role] || "";
      $("user-pill").textContent = "已登录：" + (state.user || "-") + (label ? "（" + label + "）" : "");
    }
  }

  function enterApp(user) {
    state.user = user || "";
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
    $("user-pill").textContent = "已登录：" + (user || "-");
    $("health-dot").className = "dot ok";
    $("health-text").textContent = "服务正常";
    applyRole();
    loadSystem();
    loadScenarios();
    loadRuns();
    loadLive();
    startTimers();
  }

  function doLogin(event) {
    event.preventDefault();
    var btn = $("login-btn");
    btn.disabled = true;
    $("login-error").textContent = "";
    api("/api/v1/auth/login", {
      method: "POST",
      body: { username: $("login-user").value.trim() || "admin", password: $("login-pass").value }
    })    .then(function (data) {
      state.mode = data.mode;
      state.role = data.role || "";
      $("login-pass").value = "";
      enterApp(data.user);
      applyRole();
    }).catch(function (e) {
      $("login-error").textContent = e.message;
    }).then(function () { btn.disabled = false; });
  }

  function doLogout() {
    api("/api/v1/auth/logout", { method: "POST" }).catch(function () {}).then(function () {
      state.runId = ""; state.run = null; state.tasks = [];
      stopTimers();
      showLogin("已退出登录");
    });
  }

  // ------------------------------------------------------------------ 系统
  function loadSystem() {
    api("/api/v1/system").then(function (d) {
      var caps = d.capabilities || {};
      $("host-name").textContent = d.host || "-";
      $("host-arch").textContent = caps.host_model || caps.arch || caps.machine || "-";
      $("host-cores").textContent = caps.cores || "-";
      if (state.version) $("app-ver").textContent = "v" + state.version;
      state.hw = d.hardware || null;
      setServerClock(d.server_time || null);
      renderHardware(d.hardware || {});
      renderHostInfo(d);
      renderAccess(d);
      $("health-text").textContent = "服务正常 · " + (d.runtime && d.runtime.runs ? d.runtime.runs : 0) + " 个运行";
    }).catch(function () {});
  }

  // 被测设备系统时间：以服务端返回的本地时间字符串为基准，本地每秒递增显示
  function setServerClock(st) {
    if (!st || !st.local) return;
    var base = new Date(st.local.replace(" ", "T"));
    if (isNaN(base.getTime())) return;
    state.clock = { base: base.getTime(), at: Date.now(), tz: st.tz || "" };
    tickClock();
  }

  function tickClock() {
    var c = state.clock;
    if (!c) return;
    var d = new Date(c.base + (Date.now() - c.at));
    var p = function (n) { return ("0" + n).slice(-2); };
    $("m-clock").textContent = p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
    $("m-clock-sub").textContent = d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      " · 设备本地时间" + (c.tz ? " · " + c.tz : "");
  }

  function uptimeText(sec) {
    sec = Number(sec) || 0;
    if (!sec) return "-";
    var day = Math.floor(sec / 86400), hour = Math.floor((sec % 86400) / 3600), min = Math.floor((sec % 3600) / 60);
    if (day) return day + " 天 " + hour + " 小时";
    if (hour) return hour + " 小时 " + min + " 分";
    return min + " 分";
  }

  // 服务器基本配置（概览页）：处理器 / 内存容量 / 存储容量 / 网络带宽 / 操作系统
  function renderHardware(hw) {
    var box = $("hw-info");
    if (!box) return;
    var os = hw.os || {}, cpu = hw.cpu || {}, mem = hw.memory || {},
        st = hw.storage || {}, net = hw.network || {};
    var cards = [];

    var cpuBits = [];
    if (cpu.sockets > 1) cpuBits.push(cpu.sockets + " 路");
    if (cpu.physical_cores) cpuBits.push(cpu.physical_cores + " 物理核");
    if (cpu.logical_cores) cpuBits.push(cpu.logical_cores + " 逻辑核");
    if (cpu.mhz) cpuBits.push(fmt(cpu.mhz, 0) + " MHz");
    if (cpu.numa_nodes > 1) cpuBits.push(cpu.numa_nodes + " NUMA");
    // 主频采集方式：MSR 实测才代表"实时频率"，其余来源要如实说明，别让人误读曲线
    var fr = hw.cpu_freq || {};
    var freqText = "";
    if (fr.source && fr.source !== "none") {
      freqText = (fr.source_label || fr.source) +
        (fr.nominal ? "（标称 " + fmt(fr.nominal, 0) + " MHz）" : "");
      if (fr.frozen) freqText += " · 该机只上报恒定值，曲线不代表实时频率";
      if (fr.msr_error) freqText += " · 未能实测实时频率：" + fr.msr_error;
      if (fr.fix_hint) freqText += " · 修复：" + fr.fix_hint;
    } else if (fr.note) {
      freqText = "未取到实时主频：" + fr.note;
    }
    cards.push({
      icon: "CPU", label: "处理器",
      value: cpu.model || "-",
      sub: cpuBits.length ? cpuBits.join(" · ") : "未检测到处理器信息",
      title: freqText
    });

    var memTotal = Number(mem.total_mib || 0);
    cards.push({
      icon: "MEM", label: "内存容量",
      value: memTotal ? fmt(memTotal / 1024, memTotal >= 1048576 ? 0 : 1) + " GiB" : "-",
      sub: mem.available_mib ? "可用 " + fmt(Number(mem.available_mib) / 1024, 1) + " GiB" : "-"
    });

    var disks = st.disks || [], vols = st.volumes || [];
    var storageSub = [];
    if (disks.length) storageSub.push(disks.length + " 块磁盘");
    if (vols.length) {
      var v = vols[0];
      storageSub.push("数据目录 " + fmtBytes(v.total_bytes) + "（可用 " + fmtBytes(v.free_bytes) + "）");
    }
    var diskDetail = disks.map(function (d) {
      return d.name + " " + fmtBytes(d.size_bytes);
    }).join("、");
    cards.push({
      icon: "DISK", label: "存储容量",
      value: st.total_bytes ? fmtBytes(st.total_bytes) : (vols.length ? fmtBytes(vols[0].total_bytes) : "-"),
      sub: storageSub.length ? storageSub.join(" · ") : "-",
      title: diskDetail || ""
    });

    var nics = net.nics || [];
    cards.push({
      icon: "NET", label: "网络带宽",
      value: net.total_mbps ? fmt(net.total_mbps, 0) + " Mbps" : "-",
      sub: nics.length ? nics.map(function (n) {
        return n.name + " " + (n.speed_mbps ? fmt(n.speed_mbps, 0) + " Mbps" : "速率未知") +
          (n.address ? "（" + n.address + "）" : "");
      }).join("、") : "未检测到业务网卡"
    });

    cards.push({
      icon: "OS", label: "操作系统",
      value: os.name || "-",
      sub: [os.kernel ? "内核 " + os.kernel : "", os.arch || "",
            os.uptime_sec ? "已运行 " + uptimeText(os.uptime_sec) : ""].filter(Boolean).join(" · ") || "-"
    });

    box.innerHTML = cards.map(function (c) {
      return '<div class="hw-card">' +
        '<span class="hw-icon">' + esc(c.icon) + "</span>" +
        '<div class="hw-body"><span class="hw-label">' + esc(c.label) + "</span>" +
        '<b title="' + esc(c.value) + '">' + esc(c.value) + "</b>" +
        '<span class="hw-sub" title="' + esc(c.title || c.sub) + '">' + esc(c.sub) + "</span></div></div>";
    }).join("");
  }

  function renderHostInfo(d) {
    var c = d.capabilities || {};
    var hw = d.hardware || {};
    var hcpu = hw.cpu || {}, hmem = hw.memory || {}, hst = hw.storage || {}, hnet = hw.network || {};
    var rows = [
      ["主机名", d.host || "-"],
      ["操作系统", (hw.os && hw.os.name) || c.os || c.platform || "-"],
      ["内核", (hw.os && hw.os.kernel) || c.kernel || "-"],
      ["处理器架构", (c.arch || c.machine || "-") + (c.arch_family ? "（" + c.arch_family + "）" : "")],
      ["处理器型号", hcpu.model || c.host_model || c.vendor || "-"],
      ["物理核数", hcpu.physical_cores ? hcpu.physical_cores + " 核（" + (hcpu.sockets || 1) + " 路）" : "-"],
      ["逻辑核数", hcpu.logical_cores || c.cores || "-"],
      ["处理器主频", hcpu.mhz ? fmt(hcpu.mhz, 0) + " MHz" : "-"],
      ["主频采集方式", (function () {
        var fr = hw.cpu_freq || {};
        if (!fr.source || fr.source === "none") return fr.note || "不可用";
        return (fr.source_label || fr.source) +
          (fr.nominal ? " · 标称 " + fmt(fr.nominal, 0) + " MHz" : "") +
          (fr.frozen ? " · 仅上报恒定值" : "") +
          (fr.msr_error ? " · 未能实测：" + fr.msr_error : "");
      })()],
      ["内存总量", hmem.total_mib ? fmt(hmem.total_mib / 1024, 1) + " GiB" : fmt((c.mem_total_mib || 0) / 1024, 1) + " GiB"],
      ["存储容量", hst.total_bytes ? fmtBytes(hst.total_bytes) : "-"],
      ["网络带宽", hnet.total_mbps ? fmt(hnet.total_mbps, 0) + " Mbps" : "-"],
      ["NUMA 节点", c.numa_nodes || "-"],
      ["页大小", c.page_size ? c.page_size + " 字节" : "-"],
      ["透明大页", c.transparent_hugepage || "-"],
      ["CPU 调频", c.governor || hcpu.governor || "-"],
      ["Python", c.python || "-"]
    ];
    $("host-info").innerHTML = rows.map(function (r) {
      return "<span>" + esc(r[0]) + "</span><span>" + esc(r[1]) + "</span>";
    }).join("");
  }

  function renderAccess(d) {
    var access = d.access || {};
    var urls = access.urls || [];
    $("access-urls").innerHTML = urls.length ? urls.map(function (u) {
      return '<li><a href="' + esc(u) + '" target="_blank" rel="noopener">' + esc(u) + "</a></li>";
    }).join("") : '<li class="hint">未检测到可用地址</li>';
    var auth = access.auth || {};
    var modeText = { password: "口令登录", token: "访问令牌", none: "未启用认证（仅本机）" }[auth.mode] || auth.mode;
    var rows = [
      ["监听地址", (access.listen_host || "-") + " : " + (access.port || "-")],
      ["认证方式", modeText],
      ["登录用户", auth.username || state.user || "-"],
      ["会话有效期", (auth.session_ttl_min || "-") + " 分钟"],
      ["允许网段", (auth.allowed_networks || []).length ? auth.allowed_networks.join("、") : "不限制"]
    ];
    $("access-info").innerHTML = rows.map(function (r) {
      return "<span>" + esc(r[0]) + "</span><span>" + esc(r[1]) + "</span>";
    }).join("");
    var st = d.storage || {};
    // 样本与业务单元是千万行级表，后端用 rowid 上界估算（精确 COUNT 会拖死页面），故标"约"
    var approx = function (v, flag) {
      var n = Number(v || 0);
      var txt = n >= 10000 ? (Math.round(n / 1000) / 10) + " 万" : String(n);
      return (flag ? "约 " : "") + txt;
    };
    var srows = [
      ["数据目录", (d.base && d.base.data_dir) || "-"],
      ["数据库大小", ((st.db_size_bytes || 0) / 1048576).toFixed(2) + " MiB"],
      ["运行记录", st.runs || 0],
      ["采样点", approx(st.samples, st.samples_approximate)],
      ["业务单元", approx(st.work_units, st.work_units_approximate)],
      ["导出文件", st.exports || 0]
    ];
    $("storage-info").innerHTML = srows.map(function (r) {
      return "<span>" + esc(r[0]) + "</span><span>" + esc(r[1]) + "</span>";
    }).join("");
    renderTls(access);
  }

  function renderTls(access) {
    var tls = (access && access.tls) || {};
    var secure = !!(access && access.secure);
    if (!$("tls-info")) return;
    var urls = (tls.urls || []).join("  ");
    var rows = [
      ["当前连接", secure ? "HTTPS（已加密）" : "HTTP（浏览器会提示“连接不安全”）"],
      ["HTTPS 状态", tls.enabled ? ("已启用，端口 " + tls.port) : "未启用（执行 loadsim tls init 生成证书）"],
      ["HTTPS 地址", urls || "—"],
      ["证书通用名", tls.subject || "—"],
      ["证书覆盖范围", (tls.alt_names || []).join("、") || "—"],
      ["有效期至", tls.not_after ? new Date(tls.not_after * 1000).toLocaleString() : "—"],
      ["证书指纹（SHA-256）", tls.fingerprint || "—"]
    ];
    if (tls.enabled) {
      rows.splice(3, 0, ["证书下载", ""]);
    }
    $("tls-info").innerHTML = rows.map(function (r) {
      if (r[0] === "证书下载") {
        return "<span>" + esc(r[0]) + '</span><span><a href="/loadsim.crt">/loadsim.crt</a>（点击下载）</span>';
      }
      return "<span>" + esc(r[0]) + "</span><span>" + esc(r[1]) + "</span>";
    }).join("");
    var steps = (tls.steps || []);
    $("tls-steps").innerHTML = steps.length ? steps.map(function (s) {
      return "<li>" + esc(s) + "</li>";
    }).join("") : "";
  }

  function loadLive() {
    if (document.hidden) return;
    api("/api/v1/system/live").then(function (s) {
      state.live = s;
      // 资源卡片默认显示所选时间段（默认近 1 小时）的平均值，小字给当前实时值
      renderOverviewMetrics();
      $("health-dot").className = "dot ok";
      $("health-text").textContent = "服务正常 · " + (s.cores || "-") + " 核";
      if (state.tab === "overview" && $("res-chart")) {
        drawUtilCurve(resHover);
        state.resTick = (state.resTick || 0) + 1;
        if (state.resTick % 10 === 0) loadUtilCurve();   // 历史粒度约每 30 秒刷新
        // 统计汇总桶约每分钟写一次：定期刷新时间段统计，运行中的平均值逐步生效
        state.histTick = (state.histTick || 0) + 1;
        if (state.histTick % 10 === 0) loadHistory(state.histRange);
      }
    }).catch(function (e) {
      $("health-dot").className = "dot bad";
      $("health-text").textContent = e.message;
    });
  }

  // ------------------------------------------------------------------ 场景
  function loadScenarios() {
    return api("/api/v1/scenarios").then(function (d) { state.saved = d.items || []; fillQuickScenario(); })
      .catch(function () { fillQuickScenario(); });
  }

  // （“新建运行 / 场景编辑”窗口已移除，创建任务改由可视化向导完成）

  // 快速开始下拉：仅保留“场景库”与“最近 10 次运行的测试任务”
  function quickItems() {
    var items = [];
    state.saved.forEach(function (s) {
      items.push({ value: "scenario:" + s.id, name: (s.name || s.id) + "（场景库）" });
    });
    (state.runs || []).slice(0, 10).forEach(function (r) {
      var nm = r.name || r.scenario_id || r.id;
      items.push({ value: "run:" + r.id, name: nm + "（最近运行 · " + shortTime(r.created_at) + "）" });
    });
    return items;
  }

  function fillQuickScenario() {
    var sel = $("quick-scenario");
    var items = quickItems();
    if (!items.length) { sel.innerHTML = '<option value="">（暂无可复用场景）</option>'; return; }
    var cur = sel.value;
    sel.innerHTML = items.map(function (it) {
      return '<option value="' + esc(it.value) + '">' + esc(it.name) + "</option>";
    }).join("");
    if (cur && items.some(function (it) { return it.value === cur; })) sel.value = cur;
  }

  function quickStart() {
    var val = $("quick-scenario").value || "";
    if (!val) { $("quick-hint").textContent = "请先选择场景库场景或最近运行任务"; return; }
    $("quick-hint").textContent = "正在创建…";
    var note = $("quick-note").value.trim();
    var bodyReady;
    if (val.indexOf("scenario:") === 0) {
      bodyReady = Promise.resolve({ scenario_id: val.slice("scenario:".length), note: note, auto_start: true });
    } else {
      var rid = val.slice("run:".length);
      bodyReady = api("/api/v1/runs/" + rid + "/config").then(function (d) {
        return { scenario: d.scenario || {}, note: note, auto_start: true };
      });
    }
    bodyReady.then(function (body) {
      return api("/api/v1/runs", { method: "POST", body: body });
    }).then(function (run) {
      $("quick-hint").textContent = "已启动：" + runName(run);
      $("quick-note").value = "";
      return refreshAll(run.run_id);
    }).catch(function (e) { $("quick-hint").textContent = e.message; });
  }

  // ------------------------------------------------------------------ 运行
  function loadRuns(preferId, withDetail) {
    return api("/api/v1/runs?limit=40").then(function (d) {
      state.runs = d.items || [];
      renderRecent();
      fillQuickScenario();
      // 概览“当前运行”取第一个活跃实例（运行中 / 已暂停），无则显示空态
      var active = state.runs.filter(function (r) {
        return r.status === "running" || r.status === "paused";
      })[0];
      var prevCur = state.currentRunId;
      state.currentRunId = active ? active.id : "";
      if (prevCur !== state.currentRunId) {
        // 换了一个运行实例：概览曲线回到"最新一个周期"
        state.resBack = 0;
        state.resAnchor = null;
      }
      refreshOverviewCurrent();
      var sel = $("run-select");
      if (!state.runs.length) {
        sel.innerHTML = '<option value="">（暂无测试任务）</option>';
        $("report-run").innerHTML = '<option value="">（暂无测试任务）</option>';
        state.runId = ""; state.run = null; state.tasks = [];
        renderRun(null); renderStats(null);
        return;
      }
      var items = state.runs;
      var current = preferId || state.runId;
      if (!current || !items.some(function (r) { return r.id === current; })) {
        var act = items.filter(function (r) { return r.status === "running" || r.status === "paused"; })[0];
        current = (act || items[0]).id;
      }
      // 选择框统一显示“测试任务名称 · 状态 · 运行ID后 6 位”
      var opts = items.map(function (r) {
        return '<option value="' + r.id + '">' + esc(runName(r)) + " · " + esc(statusLabel(r.status)) +
          " · " + r.id.slice(-6) + "</option>";
      }).join("");
      sel.innerHTML = opts;
      sel.value = current;
      $("report-run").innerHTML = opts;
      if (!state.reportRunId || !items.some(function (r) { return r.id === state.reportRunId; })) {
        state.reportRunId = current;
      }
      $("report-run").value = state.reportRunId;
      state.runId = current;
      fillSegRunSelect();
      if (withDetail === false) { return Promise.resolve(); }
      return loadRunDetail(true);
    }).catch(function (e) {
      $("run-meta").textContent = e.message;
    });
  }

  // 概览“当前运行”面板：跟随活跃实例刷新（与运行控制/最近记录保持同一状态）
  function refreshOverviewCurrent() {
    if (!state.currentRunId) { renderCurrent(null); return; }
    api("/api/v1/runs/" + state.currentRunId).then(function (run) {
      if (run.run_id !== state.currentRunId) return;
      renderCurrent(run);
    }).catch(function () {});
  }

  // 任何控制动作后统一刷新：运行列表 + 当前运行 + 运行实例详情 +（报告页统计）
  function refreshAll(preferId) {
    return loadRuns(preferId, true).then(function () {
      if (state.tab === "reports") { loadReportStats(); loadExports(); loadEvents(); }
      if (state.tab === "control") { loadChart(); }
    });
  }

  function loadRunDetail(heavy) {
    if (!state.runId) return Promise.resolve();
    return api("/api/v1/runs/" + state.runId).then(function (run) {
      var prevId = state.run ? state.run.run_id : "";
      state.run = run;
      state.tasks = run.tasks || [];
      if (prevId !== run.run_id) clearChartCache();
      syncChartRangeForRun(run, prevId !== run.run_id);
      renderRun(run);
      renderStats(run);
      fillTaskSelect();
      loadChart();
      if (heavy) {
        // 切换运行实例时清空上一实例的多时间段对比结果
        var segBody = $("seg-table").querySelector("tbody");
        if (segBody) segBody.innerHTML = "";
        loadExports();
        loadEvents();
      }
    }).catch(function (e) { $("run-meta").textContent = e.message; });
  }

  function scheduleSummary(windows) {
    if (!windows || !windows.length) return "立即执行";
    var labels = windows.map(function (w) {
      var m = w.mode;
      if (m === "always") return "立即";
      if (m === "absolute") return "绝对时段";
      if (m === "recurring_weekly") {
        var d = (w.days || []).length ? (w.days.length + "天/周") : "循环";
        return "循环(" + d + ")";
      }
      return m || "?";
    });
    return windows.length + " 个生效时段：" + labels.join("、");
  }

  // 运行实例信息条：只放“一眼要看”的六项，完整配置收进“配置详情”弹窗
  function metaItem(label, valueHtml) {
    return '<span class="mi"><span>' + esc(label) + "</span>" + valueHtml + "</span>";
  }

  function renderRun(run) {
    if (!run) { $("run-meta").textContent = "请选择一个测试任务"; return; }
    var parts = [];
    parts.push(metaItem("测试任务名称", "<b>" + esc(runName(run)) + "</b>"));
    parts.push(metaItem("状态", statusBadge(run.status)));
    if (run.window) {
      var win = run.window || {};
      var winBits = [win.active ? "生效中" : "未生效"];
      if (win.reason) winBits.push(win.reason);
      if (!win.active && win.next_change_ts) {
        winBits.push("下次变更 " + shortTime(new Date(win.next_change_ts * 1000).toISOString()));
      }
      parts.push(metaItem("生效状态", "<b>" + esc(winBits.join(" · ")) + "</b>"));
    }
    parts.push(metaItem("开始", "<b>" + esc(run.started_at ? shortTime(run.started_at) : "-") + "</b>"));
    parts.push(metaItem("结束", "<b>" + esc(run.stopped_at ? shortTime(run.stopped_at) : "-") + "</b>"));
    parts.push(metaItem("运行时长", "<b>" + esc(elapsedText(run.started_at, run.stopped_at)) + "</b>"));
    $("run-meta").innerHTML = parts.join("");
  }

  // ---------------------------------------------------------------- 配置详情弹窗
  function openModal(title, html) {
    $("cfg-modal-title").textContent = title;
    $("cfg-modal-body").innerHTML = html;
    $("cfg-modal").classList.remove("hidden");
  }

  function closeModal() {
    $("cfg-modal").classList.add("hidden");
  }

  function kvRow(key, value) {
    return "<dt>" + esc(key) + "</dt><dd>" + esc(value === null || value === undefined || value === "" ? "-" : value) + "</dd>";
  }

  function ratesText(rates) {
    if (!rates) return "-";
    var keys = Object.keys(rates);
    if (!keys.length) return "-";
    return keys.map(function (k) {
      return wizLabel(k) + " " + fmt(Number(rates[k]), 3) + " 个/秒";
    }).join(" · ");
  }

  function winModeText(w) {
    if (!w) return "-";
    if (w.mode === "always") return "一直有效（手动启停）";
    if (w.mode === "absolute") {
      return "绝对时段 " + (w.start_datetime || "-") + " ~ " + (w.end_datetime || "-");
    }
    var days = (w.days || []).map(function (d) { return DAY_LABEL[d] || d; }).join("/");
    return "每周循环 " + (days || "每天") + " " + (w.start_time || "") + "-" + (w.end_time || "") +
      (w.cross_midnight ? "（跨午夜）" : "");
  }

  function showRunConfig() {
    var id = state.runId;
    if (!id) { $("act-hint").textContent = "请先选择一个测试任务"; return; }
    openModal("配置详情", '<p class="hint">正在读取测试任务配置…</p>');
    api("/api/v1/runs/" + id + "/config").then(function (d) {
      renderRunConfig(state.run, d.scenario || {});
    }).catch(function (e) {
      $("cfg-modal-body").innerHTML = '<p class="hint">' + esc(e.message) + "</p>";
    });
  }

  // 配置详情：基本信息 + 生效时段（含各时段加载速度与过渡）+ 负载任务 + 采集参数
  function renderRunConfig(run, cfg) {
    cfg = cfg || {};
    var html = [];
    html.push("<h4>基本信息</h4><dl class='kv'>");
    html.push(kvRow("测试任务名称", runName(run || cfg)));
    html.push(kvRow("场景 ID", cfg.scenario_id || (run && run.scenario_id)));
    html.push(kvRow("运行 ID", (run && run.run_id) || state.runId));
    html.push(kvRow("运行状态", statusLabel(run && run.status)));
    html.push(kvRow("生效状态", run && run.window
      ? (run.window.active ? "生效中" : "未生效") + (run.window.reason ? " · " + run.window.reason : "")
      : "-"));
    html.push(kvRow("开始时间", run && run.started_at ? shortTime(run.started_at) : "-"));
    html.push(kvRow("结束时间", run && run.stopped_at ? shortTime(run.stopped_at) : "-"));
    html.push(kvRow("运行时长", run ? elapsedText(run.started_at, run.stopped_at) : "-"));
    html.push(kvRow("时区", cfg.timezone || "系统默认"));
    html.push(kvRow("采集 / 控制 / 聚合间隔", [cfg.sample_interval_sec, cfg.control_interval_sec,
      cfg.aggregate_interval_sec].map(function (v) { return (v === undefined || v === null ? "-" : v + " 秒"); }).join(" / ")));
    html.push(kvRow("备注", cfg.note || (run && run.note) || "-"));
    html.push("</dl>");

    var wins = (cfg.schedule && cfg.schedule.windows) || [];
    html.push("<h4>循环与生效时段（共 " + wins.length + " 段）</h4>");
    if (!wins.length) {
      html.push('<p class="hint">未配置生效时段：创建后手动启停。</p>');
    } else {
      html.push("<table><thead><tr><th>序号</th><th>生效方式</th><th>该时段加载速度</th><th>平滑过渡</th></tr></thead><tbody>");
      wins.forEach(function (w, i) {
        var rate = w.unit_rates && Object.keys(w.unit_rates).length
          ? ratesText(w.unit_rates)
          : (w.utilization != null ? "设备平均利用率 " + w.utilization + "%" : "-");
        html.push("<tr><td>" + (i + 1) + "</td><td>" + esc(winModeText(w)) + "</td><td>" +
          esc(rate) + "</td><td>" + esc(w.transition_sec ? w.transition_sec + " 秒" : "-") + "</td></tr>");
      });
      html.push("</tbody></table>");
    }

    var tasks = cfg.tasks || (run && run.tasks) || [];
    html.push("<h4>负载任务（" + tasks.length + " 项）</h4>");
    if (!tasks.length) {
      html.push('<p class="hint">（无负载任务配置）</p>');
    } else {
      html.push("<table><thead><tr><th>任务</th><th>类型</th><th>加载速度</th><th>进程 × 线程</th>" +
        "<th>业务单元</th><th>控制周期</th></tr></thead><tbody>");
      tasks.forEach(function (t) {
        var target = t.target || {};
        var rate = target.unit_rate != null ? fmt(Number(target.unit_rate), 3) + " 个/秒" : "-";
        var wu = t.work_unit || {};
        var unitText = "";
        if (t.type === "compute") unitText = (wu.unit_ops || 1000000) + " 次模乘累加";
        else if (t.type === "memory") unitText = "对 " + Math.round((wu.unit_bytes || 209715200) / 1048576) + " MiB 连续块读写";
        else if (t.type === "io") unitText = (wu.unit_ops || 40000) + " 次 4 KiB 随机写";
        else if (t.type === "network") unitText = (wu.unit_reqs || 2000) + " 次 HTTP GET";
        var control = (t.control || {}).period_sec;
        html.push("<tr><td>" + esc(t.task_id) + "</td><td>" + esc(wizLabel(t.type)) + "</td><td>" +
          esc(rate) + "</td><td>" + esc((target.workers || "自动") + " × " + (target.threads || 1)) + "</td><td>" +
          esc(unitText || "-") + "</td><td>" + esc(control ? control + " 秒" : "-") + "</td></tr>");
      });
      html.push("</tbody></table>");
    }

    var plat = cfg.platform || {};
    html.push("<h4>处理器画像与调度</h4><dl class='kv'>");
    html.push(kvRow("处理器画像", plat.resolved_profile || plat.profile || "自动识别"));
    html.push(kvRow("NUMA 绑核策略", plat.numa_policy || "auto"));
    html.push(kvRow("计算业务单元自动标定", plat.auto_calibration === false ? "关闭" : "启用"));
    html.push(kvRow("调度摘要", scheduleSummary(wins)));
    html.push("</dl>");
    $("cfg-modal-body").innerHTML = html.join("");
  }

  function trimNum(text) {
    return text.indexOf(".") >= 0 ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
  }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1099511627776) return trimNum((n / 1099511627776).toFixed(2)) + " TiB";
    if (n >= 1073741824) return trimNum((n / 1073741824).toFixed(2)) + " GiB";
    if (n >= 1048576) return trimNum((n / 1048576).toFixed(1)) + " MiB";
    if (n >= 1024) return trimNum((n / 1024).toFixed(1)) + " KiB";
    return Math.round(n) + " B";
  }

  var UNIT_WORD = { compute: "一次计算", memory: "一次访存", io: "一次读写", network: "一次收发" };

  // 业务单元量值：固定业务量（后端下发 unit_plan）+ 实测吞吐与平均耗时
  function unitDescItem(t) {
    var type = t.type || t.load_type || "";
    var plan = t.unit_plan || {};
    var word = plan.word || UNIT_WORD[type] || "一个业务单元";
    var text = plan.text || (word + " = 固定业务量");
    var units = Number(t.units_total || 0);
    var bits = ["已完成 " + units + " 个"];
    var rateActual = Number(t.primary_actual);
    if (!isNaN(rateActual)) bits.push("实测 " + fmt(rateActual, 2) + " 个/秒");
    if (units) bits.push("平均耗时 " + fmtDur(t.avg_unit_us));
    else bits.push("平均耗时待首个单元完成");
    if (t.latency_p90_ms != null) bits.push("P90 延迟 " + fmt(t.latency_p90_ms, 1) + " ms");
    return '<div class="ud-item"><b>' + esc(t.task_id || "-") + "（" + esc(wizLabel(type)) + "）：</b>" +
      esc(text) + " <em>" + esc(bits.join(" · ")) + "</em></div>";
  }

  var LOAD_TYPE_KEYS = ["compute", "memory", "io", "network"];

  function statCard(label, value, sub) {
    return '<div class="stat"><b>' + esc(value) + "</b><span>" + esc(label) + "</span>" +
      (sub ? '<span class="sub">' + esc(sub) + "</span>" : "") + "</div>";
  }

  // 该类型在当前运行里的实时吞吐（个/秒）与业务单元数
  function liveTypeStats(run) {
    var out = {};
    LOAD_TYPE_KEYS.forEach(function (k) { out[k] = { rate: null, units: 0, avgUs: null, tasks: 0 }; });
    (run && run.tasks || []).forEach(function (t) {
      var cell = out[t.load_type];
      if (!cell) return;
      cell.tasks += 1;
      cell.units += t.units_total || 0;
      if (t.primary_actual != null) cell.rate = (cell.rate || 0) + Number(t.primary_actual);
      if (t.avg_unit_us != null) cell.avgUs = Number(t.avg_unit_us);
    });
    return out;
  }

  function renderStats(run) {
    var box = $("run-stats");
    var desc = $("unit-desc");
    if (!run) {
      box.innerHTML = "";
      if ($("uc-stats")) $("uc-stats").innerHTML = "";
      if ($("rate-stats")) $("rate-stats").innerHTML = "";
      if ($("load-rate-stats")) $("load-rate-stats").innerHTML = "";
      if (desc) desc.innerHTML = "";
      return;
    }
    var tasks = run.tasks || [];
    var units = 0;
    tasks.forEach(function (t) { units += t.units_total || 0; });
    var rows = [
      statCard("业务单元（已完成）", units, ""),
      statCard("负载任务", tasks.length, "计算 / 内存 / IO / 网络"),
      statCard("已运行", elapsedText(run.started_at, run.stopped_at), "")
    ];
    box.innerHTML = rows.join("");
    renderTypeStats(run);
    renderLoadRates(run);
    if (desc) desc.innerHTML = tasks.length ? tasks.map(unitDescItem).join("") : "";
  }

  // 单位时间完成单元数量（按业务类型） + 实时吞吐（按业务类型）
  function renderTypeStats(run) {
    var live = liveTypeStats(run);
    var rateBox = $("rate-stats");
    var present = LOAD_TYPE_KEYS.filter(function (k) {
      return live[k] && live[k].tasks > 0;
    });
    var order = present.length ? present : LOAD_TYPE_KEYS;
    if (rateBox) {
      rateBox.innerHTML = order.map(function (k) {
        var cell = live[k] || {};
        var rate = (cell.rate == null) ? "-" : Number(cell.rate).toFixed(2) + " 个/s";
        var sub = (cell.rate == null) ? "未加载该类型" : ("单元数 " + cell.units);
        return statCard(LOAD_TYPE_NAMES[k], rate, sub);
      }).join("");
    }
    renderUnitCounts();
    maybeLoadUnitCounts(run);
  }

  function fmtCount(v) {
    var n = Number(v) || 0;
    var text = String(Math.round(n));
    return text.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  function winLabel(win) {
    var map = { "5m": "近 5 分钟", "1h": "近 1 小时", "12h": "近 12 小时",
      "24h": "近 24 小时", "1w": "近 1 周", custom: "自定义时段" };
    return map[win] || win;
  }

  // 首次进入 / 换任务 / 换窗口时取数；运行中的任务每 60 秒刷新一次 5 分钟窗口
  function maybeLoadUnitCounts(run) {
    if (!run || !run.id) return;
    if (state.ucRunId !== run.id || !state.uc) {
      state.ucRunId = run.id;
      loadUnitCounts(state.ucWin);
      return;
    }
    var now = Date.now();
    if (state.ucWin === "5m" && run.status === "running" && (!state.ucTickAt || now - state.ucTickAt > 60000)) {
      state.ucTickAt = now;
      loadUnitCounts("5m");
    }
  }

  function loadUnitCounts(win, start, end) {
    var runId = state.runId;
    if (!runId) return Promise.resolve(null);
    var url = "/api/v1/runs/" + runId + "/unit-count";
    if (win === "custom") {
      if (start == null || end == null) return Promise.resolve(null);
      url += "?start=" + Math.round(Number(start)) + "&end=" + Math.round(Number(end));
    }
    if ($("uc-hint")) {
      $("uc-hint").textContent = "正在统计" + winLabel(win) + "内完成的单元数…（首次查看历史任务需先汇总，约十几秒；之后切换窗口即刻出数）";
    }
    state.ucLoading = true;
    return api(url, { timeout: 180000 }).then(function (d) {
      state.uc = d;
      state.ucWin = win;
      state.ucTickAt = Date.now();
      renderUnitCounts();
      return d;
    }).catch(function (e) {
      if ($("uc-hint")) $("uc-hint").textContent = "统计失败：" + e.message;
      return null;
    }).then(function (r) { state.ucLoading = false; return r; });
  }

  function renderUnitCounts() {
    var box = $("uc-stats");
    if (!box) return;
    var d = state.uc;
    if (!d) { box.innerHTML = ""; return; }
    var win = state.ucWin;
    var rows = [], label = winLabel(win), startTs = null, endTs = null, extra = "";
    if (win === "custom") {
      var c = d.custom;
      if (!c) {
        box.innerHTML = "";
        if ($("uc-hint")) $("uc-hint").textContent = "请选择自定义时段的起止时间（精确到分钟），再点“应用”";
        return;
      }
      rows = c.rows || [];
      startTs = c.start_ts; endTs = c.end_ts;
      label = "自定义时段";
    } else {
      (d.windows || []).forEach(function (w) {
        if (w.key !== win) return;
        rows = w.rows || [];
        startTs = w.start_ts; endTs = w.end_ts;
      });
      if (!rows.length) rows = d.rows || [];
    }
    var total = 0;
    rows.forEach(function (r) { total += Number(r.count) || 0; });
    box.innerHTML = rows.map(function (r) {
      var tasks = r.tasks || [];
      var sub = tasks.length ? ("涉及 " + tasks.length + " 个任务") : "该类型未参与本次测试";
      return statCard(r.label, fmtCount(r.count) + " 个", sub);
    }).join("");
    if ($("uc-hint")) {
      var span = (startTs && endTs)
        ? (shortTime(new Date(startTs * 1000).toISOString()) + " ~ " + shortTime(new Date(endTs * 1000).toISOString()))
        : "";
      extra = "统计窗口：" + label + (span ? "（" + span + "）" : "") +
        "，截止" + (d.end_label || "当前时刻") + "，合计 " + fmtCount(total) + " 个，精确到个";
      if (d.complete === false) extra += "；该任务的计数缓存仍在建立，稍后自动刷新";
      $("uc-hint").textContent = extra;
    }
  }

  var LOAD_TYPE_NAMES = { compute: "计算型", memory: "内存型", io: "IO 型", network: "网络型" };

  // 各类业务单元的固定量值（与后端 loadsim/units.py 一致），用于说明“1 个 = 多少业务量”
  var UNIT_FIXED = {
    compute: "1 个 = 100 万次模乘累加",
    memory: "1 个 = 100 MiB × 8 遍（约 1.6 GiB 访存）",
    io: "1 个 = 4 万次 4 KiB 随机写（156 MiB）",
    network: "1 个 = 2000 次 HTTP GET（约 78 MiB）"
  };

  // 当前生效时段各类业务的“加载速度”：设定值（个/秒）+ 折算后的请求速率 + 单元量值说明
  function renderLoadRates(run) {
    var box = $("load-rate-stats");
    if (!box) return;
    var perType = {};
    (run.tasks || []).forEach(function (t) {
      var k = t.load_type;
      if (!k) return;
      var cell = perType[k] || (perType[k] = { set: null, live: null, base: null, tasks: 0, ramp: null });
      cell.tasks += 1;
      var target = t.target || {};
      if (target.unit_rate != null) {
        cell.set = (cell.set || 0) + Number(target.unit_rate);
        if (t.unit_rate != null) cell.live = (cell.live || 0) + Number(t.unit_rate);
        // 场景里的基准值（未叠加生效时段折算）：与生效值不一致时一并标注，
        // 避免出现“面板写 6、任务实际按 20 跑”的困惑（1.9.12）
        if (t.unit_rate_base != null) cell.base = (cell.base || 0) + Number(t.unit_rate_base);
        if (t.ramp_progress != null) cell.ramp = Number(t.ramp_progress);
      }
    });
    var order = LOAD_TYPE_KEYS.filter(function (k) { return perType[k]; });
    if (!order.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = order.map(function (k) {
      var c = perType[k];
      var set = c.set;
      var value = (set == null) ? "-" : fmt(set, 2) + " 个/秒";
      var subs = [];
      if (k === "network" && set != null) {
        subs.push("≈ " + Math.round(set * 2000).toLocaleString() + " 请求/秒");
      }
      subs.push(UNIT_FIXED[k]);
      // 生效时段会把配置的基准速率换成该时段的值：两者不同就明确写出来（1.9.12）
      if (c.base != null && set != null && Math.abs(c.base - set) > 0.05) {
        subs.push("配置基准 " + fmt(c.base, 2) + " 个/秒，已按生效时段调整为 " + fmt(set, 2) + " 个/秒");
      }
      // 爬坡 / 热更新期间实际投放速率会低于设定值，单独标注
      if (c.live != null && set != null && Math.abs(c.live - set) > 0.05) {
        subs.push("当前实际 " + fmt(c.live, 2) + " 个/秒" +
          (c.ramp != null && c.ramp < 0.999 ? "（爬坡 " + Math.round(c.ramp * 100) + "%）" : ""));
      }
      return statCard(LOAD_TYPE_NAMES[k], value, subs.join(" · "));
    }).join("");
  }

  // 按时间段统计（近 1 小时 / 12 小时 / 24 小时 / 1 周 / 30 天）
  function loadHistory(range, start, end) {
    range = range || state.histRange || "1h";
    if (range === "custom") {
      if (start == null || end == null) {
        start = state.histCustom ? state.histCustom.start : null;
        end = state.histCustom ? state.histCustom.end : null;
      }
      if (start == null || end == null || Number(start) >= Number(end)) {
        var mh = $("m-range-hint");
        if (mh) mh.textContent = "请先设置自定义时段的起止时间（精确到分钟）";
        return Promise.resolve(null);
      }
    }
    var url = "/api/v1/stats/history?range=" + encodeURIComponent(range);
    if (range === "custom") url += "&start=" + Math.round(Number(start)) + "&end=" + Math.round(Number(end));
    return api(url)
      .then(function (d) {
        state.hist = d;
        state.histRange = d.range || range;
        if (range === "custom" && start != null && end != null) state.histCustom = { start: Number(start), end: Number(end) };
        renderOverviewMetrics();
        if (state.run) renderTypeStats(state.run);
        var hint = $("m-range-hint");
        if (hint) {
          hint.textContent = "统计时间段：" + (d.label || "") +
            (d.coverage_sec ? "" : "（该时间段内没有运行数据）") +
            (d.stat_error ? ("，统计汇总写入失败：" + d.stat_error) : "");
        }
        return d;
      })
      .catch(function (e) {
        var hint = $("m-range-hint");
        if (hint) hint.textContent = e.message;
        return null;
      });
  }

  // 概览：资源卡片显示所选时间段的平均值，小字给出当前实时值
  function renderOverviewMetrics() {
    var live = state.live || {};
    var h = (state.hist && state.hist.system) || {};
    var hasHist = !!(state.hist && state.hist.coverage_sec);
    var label = (state.hist && state.hist.label) || "近 1 小时";
    var short = label.replace("近 ", "");
    var total = (live.mem_total_mib || h.mem_total_mib || 0);

    // 历史汇总尚未产生（刚部署/刚启动）时退回实时值，避免卡片显示“-”
    function pick(histVal, liveVal) {
      return histVal == null ? (liveVal == null ? null : liveVal) : histVal;
    }

    var cpuAvg = pick(h.cpu_percent, live.cpu_percent);
    $("m-cpu").textContent = cpuAvg == null ? "-" : fmt(cpuAvg, 1) + " %";
    $("m-cpu-sub").textContent = (hasHist
      ? "近 " + short + "平均" + (live.cpu_percent == null ? "" : " · 当前 " + fmt(live.cpu_percent, 1) + " %")
      : "实时值（" + label + "暂无汇总）") +
      ownPart(pick(h.cpu_load_percent, live.cpu_load_percent),
              pick(h.cpu_other_percent, live.cpu_other_percent), function (v) { return fmt(v, 1) + "%"; });
    $("bar-cpu").style.width = Math.max(0, Math.min(100, cpuAvg || 0)) + "%";

    var memAvg = pick(h.mem_used_mib, live.mem_used_mib);
    $("m-mem").textContent = memAvg == null ? "-" : fmt(memAvg / 1024, 1) + " GiB";
    var memPct = (memAvg != null && total) ? (memAvg / total * 100) : 0;
    $("m-mem-sub").textContent = (total ? "共 " + fmt(total / 1024, 1) + " GiB · " + fmt(memPct, 0) + "%" : "-") +
      (hasHist
        ? (live.mem_used_mib == null ? "" : " · 当前 " + fmt(live.mem_used_mib / 1024, 1) + " GiB")
        : " · 实时值") +
      ownPart(pick(h.mem_load_mib, live.mem_load_mib), pick(h.mem_other_mib, live.mem_other_mib),
              function (v) { return fmt(v / 1024, 1) + " GiB"; });
    $("bar-mem").style.width = Math.max(0, Math.min(100, memPct)) + "%";

    var dr = pick(h.disk_read_mbps, live.disk_read_mbps);
    var dw = pick(h.disk_write_mbps, live.disk_write_mbps);
    var diskAvg = (dr == null && dw == null) ? null : (Number(dr || 0) + Number(dw || 0));
    $("m-disk").textContent = diskAvg == null ? "-" : fmt(diskAvg, 1) + " MB/s";
    $("m-disk-sub").textContent = (hasHist ? "近 " + short + "：" : "实时：") +
      "读 " + fmt(dr || 0, 1) + " · 写 " + fmt(dw || 0, 1) + " MB/s" +
      ownPart(pick(h.io_load_mbps, live.io_load_mbps), pick(h.io_other_mbps, live.io_other_mbps),
              function (v) { return fmt(v, 1) + " MB/s"; });
    var diskUtil = pick(h.disk_util_percent, live.disk_util_percent);
    $("bar-disk").style.width = Math.max(0, Math.min(100, diskUtil || 0)) + "%";

    var rx = pick(h.net_rx_mbps, live.net_rx_mbps);
    var tx = pick(h.net_tx_mbps, live.net_tx_mbps);
    var netAvg = (rx == null && tx == null) ? null : (Number(rx || 0) + Number(tx || 0));
    $("m-net").textContent = netAvg == null ? "-" : fmt(netAvg, 1) + " Mbps";
    $("m-net-sub").textContent = (hasHist ? "近 " + short + "：" : "实时：") +
      "接收 " + fmt(rx || 0, 1) + " · 发送 " + fmt(tx || 0, 1) + " Mbps" +
      ownPart(pick(h.net_load_mbps, live.net_load_mbps), pick(h.net_other_mbps, live.net_other_mbps),
              function (v) { return fmt(v, 0) + " Mbps"; });
    var netCap = (((state.hw || {}).network || {}).total_mbps) || 0;
    $("bar-net").style.width = Math.max(0, Math.min(100, netCap ? netAvg / netCap * 100 : (netAvg || 0) / 10)) + "%";

    $("m-load").textContent = live.load1 == null ? "-" : fmt(live.load1, 2);
    var rh = $("m-range-hint");
    if (rh) {
      rh.textContent = hasHist
        ? ("显示" + label + "的平均值；下方小字为当前实时值")
        : ("显示" + label + "的平均值；该时间段暂无汇总数据，暂以实时值代替");
    }
    renderOwnership();
  }

  // “模拟负载 x · 其他 y” 的小字后缀（两张占用都没有时返回空串）
  function ownPart(load, other, fmtFn) {
    if (load == null && other == null) return "";
    return "｜模拟负载 " + (load == null ? "-" : fmtFn(load)) +
      " · 其他 " + (other == null ? "-" : fmtFn(other));
  }

  // 资源占用归属表：把全机利用率拆成“本测试软件模拟负载”与“其他程序”
  function renderOwnership() {
    var tb = document.querySelector("#own-table tbody");
    if (!tb) return;
    var live = state.live || {};
    var h = (state.hist && state.hist.system) || {};
    var totalMem = (live.mem_total_mib || h.mem_total_mib || 0);

    function pair(hl, ho, ll, lo) {
      return [(hl == null ? ll : hl), (ho == null ? lo : ho)];
    }

    var specs = [
      { label: "CPU 利用率", unit: "%", v: pair(h.cpu_load_percent, h.cpu_other_percent,
                                                live.cpu_load_percent, live.cpu_other_percent),
        digits: 1 },
      { label: "内存占用", unit: "%",
        v: (function () {
          var p = pair(h.mem_load_mib, h.mem_other_mib, live.mem_load_mib, live.mem_other_mib);
          if (!totalMem) return [null, null];
          return [p[0] == null ? null : p[0] / totalMem * 100,
                  p[1] == null ? null : p[1] / totalMem * 100];
        })(), digits: 1 },
      { label: "磁盘读写", unit: "MB/s", v: pair(h.io_load_mbps, h.io_other_mbps,
                                                 live.io_load_mbps, live.io_other_mbps), digits: 1 },
      { label: "网络吞吐", unit: "Mbps", v: pair(h.net_load_mbps, h.net_other_mbps,
                                                 live.net_load_mbps, live.net_other_mbps), digits: 0 }
    ];

    var html = specs.map(function (s) {
      var load = s.v[0], other = s.v[1];
      var sum = (load == null && other == null) ? null : Number(load || 0) + Number(other || 0);
      var share = (sum && sum > 0 && load != null) ? (load / sum * 100) : null;
      function cell(v) {
        return v == null ? "-" : fmt(v, s.digits) + " " + s.unit;
      }
      return "<tr><td>" + esc(s.label) + "</td>" +
        '<td class="own-load">' + cell(load) + "</td>" +
        '<td class="own-other">' + cell(other) + "</td>" +
        "<td>" + cell(sum) + "</td>" +
        "<td>" + (share == null ? "-" : fmt(share, 0) + " %") + "</td></tr>";
    }).join("");
    tb.innerHTML = html;
    var hint = $("own-hint");
    if (hint) {
      var hasHist = !!(state.hist && state.hist.coverage_sec);
      hint.textContent = "统计时间段：" + ((state.hist && state.hist.label) || "近 1 小时") +
        (hasHist ? "（均值为该时间段汇总）" : "（该时间段暂无汇总，显示实时值）") +
        "；两部分之和即全机利用率";
    }
  }

  function renderCurrent(run) {
    var box = $("current-run");
    if (!run) {
      box.className = "current-run empty";
      box.textContent = "暂无运行中的测试";
      $("quick-actions").hidden = true;
      $("current-hint").textContent = "";
      return;
    }
    box.className = "current-run";
    $("quick-actions").hidden = false;
    $("quick-actions").querySelectorAll("[data-act]").forEach(function (b) {
      b.setAttribute("data-run", run.run_id);
    });
    $("current-hint").textContent = "每 3 秒自动刷新";
    var units = (run.tasks || []).reduce(function (n, t) { return n + (t.units_total || 0); }, 0);
    var avgUs = 0, durSum = 0;
    (run.tasks || []).forEach(function (t) { durSum += (t.avg_unit_us || 0) * (t.units_total || 0); });
    if (units) avgUs = durSum / units;
    box.innerHTML =
      '<div class="big">' + esc(runName(run)) + " " + statusBadge(run.status) + "</div>" +
      '<div class="hint">运行 ID：' + esc(run.run_id) + " · 开始于 " + esc(shortTime(run.started_at)) +
      " · 已运行 " + esc(elapsedText(run.started_at, run.stopped_at)) + "</div>" +
      '<div class="stat-row">' +
      '<div class="stat"><b>' + units + '</b><span>业务单元</span></div>' +
      '<div class="stat"><b>' + (run.tasks || []).length + '</b><span>负载任务</span></div>' +
      '<div class="stat"><b>' + fmtDur(avgUs) + '</b><span>平均耗时</span></div>' +
      "</div>";
  }

  // ------------------------------------------------------------------ 图表
  function findTask(taskId) {
    return state.tasks.filter(function (t) { return t.task_id === taskId; })[0];
  }

  // 资源类型 → 可选的指标类型（严格联动：选 CPU 就不会出现内存/网络指标）
  // 第一项固定是该资源的“利用率”，对应 /utilization 接口里的使用强度曲线。
  var RES_GROUPS = [
    { key: "cpu", label: "CPU", metrics: [
      ["util", "CPU 利用率（%）"], ["cpu_percent", "CPU 繁忙比例（%）"],
      ["cpu_mhz", "CPU 运行主频（MHz）"],
      ["cpu_load_percent", "模拟负载 CPU 占用（%）"],
      ["cpu_other_percent", "其他程序 CPU 占用（%）"]] },
    { key: "memory", label: "内存", metrics: [
      ["util", "内存利用率（%）"], ["mem_used_mib", "已用内存（MiB）"]] },
    { key: "disk", label: "磁盘", metrics: [
      ["util", "磁盘利用率（%）"], ["disk_util_percent", "磁盘繁忙比例（%）"],
      ["disk_read_mbps", "磁盘读带宽（MB/s）"], ["disk_write_mbps", "磁盘写带宽（MB/s）"]] },
    { key: "network", label: "网络", metrics: [
      ["util", "网络利用率（%）"], ["net_rx_mbps", "接收吞吐（Mbps）"],
      ["net_tx_mbps", "发送吞吐（Mbps）"]] },
    { key: "task", label: "业务单元", metrics: [
      ["unit_rate", "业务单元吞吐（个/秒）"], ["unit_avg_us", "业务单元平均耗时（s）"],
      ["latency_avg_ms", "平均延迟（ms）"], ["latency_p90_ms", "P90 延迟（ms）"],
      ["inflight", "在途业务单元数"], ["dropped", "丢弃数"], ["timeout", "超时数"],
      ["success_rate", "成功率（%）"], ["error_rate", "错误率（%）"]] }
  ];

  function resGroup(key) {
    for (var i = 0; i < RES_GROUPS.length; i++) {
      if (RES_GROUPS[i].key === key) return RES_GROUPS[i];
    }
    return RES_GROUPS[0];
  }

  function fillTaskSelect() {
    var sel = $("task-select");
    if (!sel) return;
    // 每 5 秒刷新运行详情都会走到这里：只有任务清单真的变了才重建下拉框，
    // 否则会把用户正展开/已选中的项重置掉。
    var sig = state.tasks.map(function (t) { return t.task_id; }).join(",");
    if (sel.getAttribute("data-sig") !== sig) {
      var cur = sel.value;
      sel.innerHTML = state.tasks.map(function (t) {
        return '<option value="' + esc(t.task_id) + '">' + esc(t.task_id) + "</option>";
      }).join("");
      sel.setAttribute("data-sig", sig);
      if (state.tasks.length) {
        sel.value = cur && state.tasks.some(function (t) { return t.task_id === cur; })
          ? cur : state.tasks[0].task_id;
      }
    }
    var rs = $("res-select");
    if (rs && !rs.options.length) {
      rs.innerHTML = RES_GROUPS.map(function (g) {
        return '<option value="' + g.key + '">' + esc(g.label) + "</option>";
      }).join("");
      rs.value = "cpu";
    }
    refreshMetricOptions();
  }

  // 指标下拉框随资源类型重建：保留同名选项，否则回到该资源的“利用率”
  function refreshMetricOptions() {
    var rs = $("res-select");
    var ms = $("metric-select");
    if (!ms) return;
    var group = resGroup(rs ? rs.value : "cpu");
    // 选项内容没变就不重建 DOM：面板每 5 秒刷新一次，重建会把正在展开的
    // 下拉框关掉、把用户的选择重置，看起来就是“选了指标没反应”。
    var sig = group.key + "|" + group.metrics.map(function (m) { return m[0]; }).join(",");
    if (ms.getAttribute("data-sig") !== sig) {
      var cur = ms.value;
      ms.innerHTML = group.metrics.map(function (m) {
        return '<option value="' + m[0] + '">' + esc(m[1]) + "</option>";
      }).join("");
      ms.setAttribute("data-sig", sig);
      var keep = group.metrics.some(function (m) { return m[0] === cur; });
      ms.value = keep ? cur : group.metrics[0][0];
    }
    // 只有“业务单元”维度才需要选具体任务
    var ts = $("task-select");
    if (ts) ts.classList.toggle("hidden", group.key !== "task");
    // 主频指标额外提供“均值 / 全部核心 / 全部核心归一化”三种看法的切换
    var fv = $("freq-view");
    if (fv) fv.classList.toggle("hidden", ms.value !== "cpu_mhz");
  }

  // ------------------------------------------------------------------ 实时曲线
  // 1.9.18 的四个要点（现场反馈“点了半天没反应 / 切粒度不变”）：
  //  ① 每次请求带序号，旧响应回来直接丢弃；新请求先 abort 旧请求，连点不会排队；
  //  ② 已结束的实例以“结束时刻”为窗口右端（原来按当前时刻，历史实例整段落在窗外 → 空白）；
  //  ③ 请求期间立刻在提示位显示“正在读取…”，不再是一片空白让人以为点坏了；
  //  ④ 同参数 3 秒内复用上次结果，定时刷新与来回切粒度都不会重复打数据库。
  function chartCacheGet(key, ttl) {
    var item = state.chartCache[key];
    if (!item) return null;
    if (Date.now() - item.t > ttl) return null;
    return item.data;
  }

  function chartCachePut(key, data) {
    state.chartCache[key] = { t: Date.now(), data: data };
    var keys = Object.keys(state.chartCache);
    if (keys.length > 40) delete state.chartCache[keys[0]];
  }

  function clearChartCache() { state.chartCache = {}; }

  // 选中实例后自动挑一个合适的粒度：运行中的看“实时（5 分钟）”，
  // 已结束的直接给“全程”——现场反馈的“选完实例曲线一片空白”就是这个原因：
  // 原来固定按当前时刻取最近 5 分钟，历史实例整段都在窗外。
  function syncChartRangeForRun(run, changed) {
    if (!run) return;
    var status = String(run.status || "");
    var live = (status === "running" || status === "paused" || status === "scheduled");
    var want = null;
    if (live && state.chartRange === "all") want = "realtime";
    else if (!live && (changed || state.chartRange === "realtime")) want = "all";
    if (!want || want === state.chartRange) return;
    state.chartRange = want;
    state.chartBack = 0;
    state.chartAnchor = null;
    var box = $("chart-range");
    if (box) {
      box.querySelectorAll("button[data-range]").forEach(function (b) {
        b.classList.toggle("active", b.getAttribute("data-range") === want);
      });
    }
  }

  // 运行实例的时间边界：已结束的实例以结束时刻为右端，运行中跟随当前时刻
  function runTimeBounds() {
    var run = state.run || {};
    var status = String(run.status || "");
    var live = (status === "running" || status === "paused" || status === "scheduled");
    // 详情接口给的是 started_at / stopped_at（历史字段名叫 start_ts / end_ts），两者都兼容
    var endTs = parseTime(run.stopped_at || run.end_ts);
    var startTs = parseTime(run.started_at || run.start_ts);
    var now = Date.now() / 1000;
    if (live || !endTs) endTs = now;
    return { start: startTs ? startTs / 1000 : null, end: endTs / 1000, live: live };
  }

  function loadChart() {
    if (!state.runId || state.tab !== "control") return;
    var group = resGroup(($("res-select") || {}).value || "cpu");
    var metric = $("metric-select").value || "util";
    var isUtil = (metric === "util");
    var taskId = $("task-select") ? $("task-select").value : "";
    var range = state.chartRange || "realtime";
    var bounds = runTimeBounds();
    var span = (range === "all")
      ? Math.max(300, Math.round((bounds.end - (bounds.start || bounds.end - 300))))
      : (RANGE_SEC[range] || 3600);
    var tail = "";
    var endTag = "";
    // 往前翻若干周期时用固定的窗口结束时间；最新周期跟随实例结束（或当前）时刻
    if (state.chartBack > 0 && state.chartAnchor) {
      var endAt = Math.round(state.chartAnchor - state.chartBack * span);
      tail = "&end_ts=" + endAt;
      endTag = String(endAt);
    } else if (!bounds.live) {
      endTag = String(Math.round(bounds.end));
    }
    var url;
    var freqView = ($("freq-view") && $("freq-view").value) || state.freqView || "avg";
    var cacheKey = [state.runId, range, span, state.chartBack, endTag, group.key, metric,
                    taskId, freqView].join("|");
    var ttl = (range === "realtime" || range === "all") ? 3000 : 15000;
    var cached = chartCacheGet(cacheKey, ttl);
    if (cached) {
      state.chartData = cached;
      drawSeries(cached, chartHover);
      return;
    }
    if (metric === "cpu_mhz" && freqView !== "avg") {
      loadFreqChart(range, tail, freqView === "norm");
      return;
    }
    if (range === "all") {
      tail += "&window_sec=" + span;
      if (!endTag) tail += "&end_ts=" + Math.round(bounds.end);
    }
    if (isUtil) {
      url = "/api/v1/runs/" + state.runId + "/utilization?window=" + encodeURIComponent(range) +
            "&max_points=720" + tail;
    } else {
      url = "/api/v1/runs/" + state.runId + "/series?metric=" + encodeURIComponent(metric) +
            "&window=" + encodeURIComponent(range) + "&max_points=720" + tail;
      if (group.key === "task" && taskId) url += "&task_id=" + encodeURIComponent(taskId);
    }
    var seq = (state.chartSeq = (state.chartSeq || 0) + 1);
    if (state.chartReq && state.chartReq.abort) {
      try { state.chartReq.abort(); } catch (e) { /* 忽略 */ }
    }
    state.chartReq = window.AbortController ? new window.AbortController() : null;
    var hint = $("chart-hint");
    if (hint) hint.textContent = "正在读取曲线（" + (RANGE_TEXT[range] || "") + "）…";
    var opts = { timeout: 60000 };
    if (state.chartReq) opts.signal = state.chartReq.signal;
    api(url, opts).then(function (raw) {
      if (seq !== state.chartSeq) return;                 // 已有更新的请求，丢弃这次结果
      var d = raw;
      if (isUtil) {
        var one = null;
        (raw.series || []).forEach(function (x) { if (x.key === group.key) one = x; });
        d = {
          label: (one && one.label) || (group.label + "利用率"),
          unit: "%",
          window_sec: raw.window_sec, span_sec: raw.span_sec, bucket_sec: raw.bucket_sec,
          axis_unit: raw.axis_unit, continuous: true,
          start_ts: raw.start_ts, end_ts: raw.end_ts, earliest_ts: raw.earliest_ts,
          points: ((one && one.points) || []).map(function (p) {
            return { ts_unix: p.ts_unix, actual: p.value, target: null };
          })
        };
      }
      if (state.chartBack === 0 && d.end_ts) state.chartAnchor = d.end_ts;
      // 业务单元耗时统一以秒展示（保留 1 位小数）
      if (metric === "unit_avg_us") {
        (d.points || []).forEach(function (p) {
          if (p.actual !== null && p.actual !== undefined) p.actual = p.actual / 1000000;
          if (p.target !== null && p.target !== undefined) p.target = p.target / 1000000;
        });
        d.unit = "s";
        d.label = "业务单元平均耗时";
      }
      d.empty_text = (d.start_ts && d.end_ts)
        ? "该时段没有采样数据（" + fmtRange(d.start_ts, d.end_ts, range) + "）"
        : "该时段没有采样数据";
      state.chartData = d;
      chartCachePut(cacheKey, d);
      // 周期刷新时保持鼠标所在位置的浮窗（按时间戳重新定位，避免采样点增加后错位）
      var hv = -1;
      if (chartHoverT !== null) {
        var vis = (d.points || []).filter(function (p) { return p.actual !== null; });
        var best = 1e18;
        vis.forEach(function (p, i) {
          var dd = Math.abs(p.ts_unix - chartHoverT);
          if (dd < best) { best = dd; hv = i; }
        });
      }
      chartHover = hv;
      drawSeries(d, hv);
    }).catch(function (e) {
      if (seq !== state.chartSeq) return;
      if (hint) hint.textContent = "读取曲线失败：" + (e && e.message ? e.message : e);
    });
  }

  // ------------------------------------------------------------------ 逐核主频曲线
  // 主频的“全部核心 / 归一化”视图：每个逻辑核一条细线，均值单独加粗。
  // 归一化以标称（最高）主频为 100%：睿频会超过 100%，降频低于 100%，
  // 几十个核之间的差异因此能直接看出来，而不是各自被压成一条直线。
  function loadFreqChart(range, tail, normalized) {
    var maxPoints = (range === "realtime" || range === "1h") ? 240 : 120;
    var url = "/api/v1/runs/" + state.runId + "/freq?window=" + encodeURIComponent(range) +
              "&max_points=" + maxPoints + "&per_core=1&normalized=" + (normalized ? 1 : 0) +
              (tail || "");
    var seq = (state.chartSeq = (state.chartSeq || 0) + 1);
    if ($("chart-hint")) $("chart-hint").textContent = "正在读取逐核主频（" + (RANGE_TEXT[range] || "") + "）…";
    api(url, { timeout: 60000 }).then(function (d) {
      if (seq !== state.chartSeq) return;
      var cores = d.core_series || [];
      var lines = [];
      cores.forEach(function (c) {
        var pts = (c.points || []).map(function (pt) {
          return { ts_unix: pt[0], actual: pt[1] };
        });
        if (!pts.length) return;
        lines.push({
          label: "核" + c.core,
          color: CORE_COLORS[c.core % CORE_COLORS.length],
          width: 1, alpha: 0.55, smooth: true, points: pts
        });
      });
      var avg = (d.points || []).filter(function (p) { return p.avg !== null && p.avg !== undefined; })
        .map(function (p) { return { ts_unix: p.ts_unix, actual: p.avg }; });
      if (avg.length) {
        lines.push({ label: "平均", color: "#12335e", width: 2.2, alpha: 1, smooth: true, points: avg });
      }
      var coreCount = d.core_count || cores.length || 0;
      var parts = [];
      if (coreCount) parts.push(coreCount + " 个核");
      parts.push(range === "realtime" ? "逐核每 5 秒一点" : ("抽样 " + maxPoints + " 点"));
      if (d.source_label) parts.push("数据来源：" + d.source_label);
      if (d.nominal) parts.push("标称 " + Math.round(d.nominal) + " MHz");
      var payload = {
        label: normalized ? "各核主频（归一化，标称主频 = 100%）" : "各核运行主频",
        unit: normalized ? "%" : "MHz",
        lines: lines,
        legend: [{ label: "平均", color: "#12335e" },
                 { label: coreCount ? (coreCount + " 个核") : "各核", color: "#7aa7dd" }],
        hint: parts.join(" · "),
        start_ts: d.start_ts, end_ts: d.end_ts,
        earliest_ts: d.earliest_ts, window_sec: d.window_sec,
        sample_step: d.sample_step || 5,
        empty_text: normalized
          ? "该时段没有逐核主频数据（先启动一次负载任务，主频随之采集）"
          : "该时段没有逐核主频数据（主频随任务运行采集，5 秒一条）"
      };
      if (state.chartBack === 0 && payload.end_ts) state.chartAnchor = payload.end_ts;
      state.chartData = payload;
      chartHover = -1;
      drawSeries(payload, -1);
    }).catch(function (e) {
      if (seq !== state.chartSeq) return;
      $("chart-hint").textContent = e.message || "读取逐核主频失败";
    });
  }

  // ------------------------------------------------------------------ 悬浮提示
  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + r);
    ctx.lineTo(x + w, y + h - r);
    ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    ctx.lineTo(x + r, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - r);
    ctx.lineTo(x, y + r);
    ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  var RANGE_TEXT = { "realtime": "最近 5 分钟", "1h": "1 小时", "12h": "12 小时",
                     "1d": "1 天", "1w": "1 周", "30d": "30 天", "all": "本次运行全程" };
  // 各粒度的周期长度（秒）：曲线窗口固定为该长度，翻页也按这个步长走。
  // 粒度与后端采集/汇总分层一一对应：5 分钟按 3 秒、1 小时与 12 小时按 1 分钟、
  // 1 天与 1 周按 3 分钟、30 天按 1 小时；"all" 按实例运行时长自适应。
  var RANGE_SEC = { "realtime": 300, "1h": 3600, "12h": 43200,
                    "1d": 86400, "1w": 604800, "30d": 2592000 };

  function p2(v) { return ("0" + v).slice(-2); }

  // 时间轴刻度格式由粒度决定：实时看"时:分:秒"，小时看"时:分"，天看"月-日 时:分"，周看"月-日"
  function timeFormat(range) {
    if (range === "30d") return { fmt: "md", text: "月-日", step: 3 * 86400, maxTicks: 8 };
    if (range === "1w") return { fmt: "md", text: "月-日", step: 86400, maxTicks: 8 };
    if (range === "1d") return { fmt: "mdhm", text: "月-日 时", step: 2 * 3600, maxTicks: 8 };
    if (range === "12h") return { fmt: "hm", text: "时:分", step: 3600, maxTicks: 9 };
    if (range === "realtime") return { fmt: "hms", text: "时:分:秒", step: 15, maxTicks: 11 };
    if (range === "all") return { fmt: "mdhm", text: "月-日 时", step: 3600, maxTicks: 9 };
    return { fmt: "hm", text: "时:分", step: 300, maxTicks: 8 };
  }

  function tickText(ts, fmt) {
    var d = new Date(ts * 1000);
    var hm = p2(d.getHours()) + ":" + p2(d.getMinutes());
    if (fmt === "md") return (d.getMonth() + 1) + "-" + p2(d.getDate());
    if (fmt === "mdhm") return (d.getMonth() + 1) + "-" + p2(d.getDate()) + " " + p2(d.getHours()) + ":00";
    if (fmt === "hms") return hm + ":" + p2(d.getSeconds());
    return hm;
  }

  // 悬停/浮窗里的时间标签（精确到秒，天/周粒度带日期）
  function timeLabel(ts, range) {
    range = range || state.chartRange || "1h";
    var d = new Date(ts * 1000);
    var base = (range === "1h" || range === "realtime") ? "" : ((d.getMonth() + 1) + "-" + p2(d.getDate()) + " ");
    return base + p2(d.getHours()) + ":" + p2(d.getMinutes()) + ":" + p2(d.getSeconds());
  }

  function fmtDate(ts) {
    var d = new Date(ts * 1000);
    return d.getFullYear() + "-" + p2(d.getMonth() + 1) + "-" + p2(d.getDate());
  }

  function fmtRange(a, b, range) {
    if (range === "1w") return fmtDate(a) + " — " + fmtDate(b);
    if (range === "1h") {
      return fmtDate(a) + " " + p2(new Date(a * 1000).getHours()) + ":" + p2(new Date(a * 1000).getMinutes()) +
        " — " + p2(new Date(b * 1000).getHours()) + ":" + p2(new Date(b * 1000).getMinutes());
    }
    return fmtDate(a) + " " + p2(new Date(a * 1000).getHours()) + ":" + p2(new Date(a * 1000).getMinutes()) +
      " — " + fmtDate(b) + " " + p2(new Date(b * 1000).getHours()) + ":" + p2(new Date(b * 1000).getMinutes());
  }

  // 刻度步长阶梯（秒）：按跨度挑选，最多 8 个刻度
  var TICK_LADDER = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200,
                     14400, 28800, 43200, 86400, 172800, 604800];

  function chooseStep(span, minStep, maxTicks) {
    var limit = maxTicks || 8;
    for (var i = 0; i < TICK_LADDER.length; i++) {
      var s = TICK_LADDER[i];
      if (s < minStep) continue;
      if (span / s <= limit) return s;
    }
    return TICK_LADDER[TICK_LADDER.length - 1];
  }

  // 时间坐标轴：窗口为一个粒度时按该粒度对齐刻度（1 小时→10 分钟，1 天→4 小时，1 周→1 天），
  // 实时采样视图（跨度很短，freeScale）则按秒级刻度显示。
  function drawTimeAxis(ctx, pad, pw, ph, mx, x0, x1, range) {
    var tf = timeFormat(range);
    var span = Math.max(1, x1 - x0);
    var step = chooseStep(span, tf.step, tf.maxTicks);
    // 桶宽小于 1 分钟（实时视图）时刻度精确到秒
    var fmt = (range === "realtime" || step < 60) ? "hms" : tf.fmt;
    var first = Math.ceil(x0 / step) * step;
    ctx.font = "11px Microsoft YaHei";
    ctx.textBaseline = "top";
    var lastX = -1e9;
    for (var t = first; t <= x1 + 0.5; t += step) {
      var X = mx(t);
      var label = tickText(t, fmt);
      ctx.strokeStyle = "#f2f6fb";
      ctx.beginPath(); ctx.moveTo(X, pad.t); ctx.lineTo(X, pad.t + ph); ctx.stroke();
      ctx.fillStyle = "#6b7480";
      ctx.textAlign = "center";
      if (X + 40 > pad.l + pw) ctx.textAlign = "right";
      if (X < lastX + 42) continue;
      ctx.fillText(label, ctx.textAlign === "right" ? pad.l + pw : X, pad.t + ph + 8);
      lastX = X;
    }
    ctx.textAlign = "right";
    ctx.textBaseline = "bottom";
    ctx.fillStyle = "#9aa4b2";
    ctx.font = "11px Microsoft YaHei";
    ctx.fillText("时间（" + tf.text + "）· " + (RANGE_TEXT[range] || ""), pad.l + pw, pad.t + ph + pad.b - 3);
  }

  // 曲线窗口翻页控件：‹ › 按一个周期前后翻，滑块可按周期快速跳转
  function syncPager(key, data) {
    var slider = $(key + "-scroll");
    var hint = $(key + "-scroll-hint");
    var prev = $(key + "-prev");
    var next = $(key + "-next");
    if (!slider) return;
    var step = (data && data.window_sec) || RANGE_SEC[state[key + "Range"]] || 3600;
    var back = Math.max(0, Number(state[key + "Back"]) || 0);
    var maxBack = 0;
    if (data && data.earliest_ts && data.end_ts) {
      maxBack = Math.max(0, Math.floor((data.end_ts - data.earliest_ts) / step));
    }
    if (back > maxBack) {
      back = maxBack;
      state[key + "Back"] = back;
    }
    slider.disabled = maxBack <= 0;
    slider.min = "0";
    slider.max = String(maxBack);
    slider.value = String(maxBack - back);      // 右端为最新周期
    if (prev) prev.disabled = back >= maxBack;
    if (next) next.disabled = back <= 0;
    if (hint) {
      var text = (data && data.start_ts && data.end_ts)
        ? fmtRange(data.start_ts, data.end_ts, state[key + "Range"] || "1h")
        : "暂无数据";
      hint.textContent = "窗口：" + text + (back > 0 ? "（往前 " + back + " 个周期）" : "（最新周期）");
    }
  }

  function bindPager(key, reload) {
    var slider = $(key + "-scroll");
    var prev = $(key + "-prev");
    var next = $(key + "-next");
    function go(back) {
      state[key + "Back"] = Math.max(0, back);
      reload();
    }
    if (slider) {
      slider.addEventListener("input", function () {
        var maxBack = Number(slider.max) || 0;
        go(maxBack - Number(slider.value));
      });
    }
    if (prev) prev.addEventListener("click", function () { go((Number(state[key + "Back"]) || 0) + 1); });
    if (next) next.addEventListener("click", function () { go((Number(state[key + "Back"]) || 0) - 1); });
  }


  // 鼠标位置对应的最近采样点下标
  function hoverIndex(g, x) {
    var idx = -1, best = 1e9;
    for (var i = 0; i < g.pts.length; i++) {
      // 实时曲线采样点用 ts_unix，资源曲线内部点为 t，二者兼容
      var t = (g.pts[i].ts_unix !== undefined) ? g.pts[i].ts_unix : g.pts[i].t;
      var d = Math.abs(g.mx(t) - x);
      if (d < best) { best = d; idx = i; }
    }
    return idx;
  }

  function bindRangeButtons(boxId, onPick) {
    var box = $(boxId);
    if (!box) return;
    box.querySelectorAll("button[data-range]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        box.querySelectorAll("button[data-range]").forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
        onPick(btn.getAttribute("data-range"));
      });
    });
  }

  function bindChartHover() {
    var cv = $("chart");
    cv.addEventListener("mousemove", function (e) {
      if (!chartGeom || !state.chartData) return;
      var rect = cv.getBoundingClientRect();
      var idx = hoverIndex(chartGeom, e.clientX - rect.left);
      if (idx === chartHover) return;
      chartHover = idx;
      chartHoverT = chartGeom.pts[idx] ? chartGeom.pts[idx].ts_unix : null;
      drawSeries(state.chartData, idx);
    });
    cv.addEventListener("mouseleave", function () {
      chartHoverT = null;
      if (chartHover === -1) return;
      chartHover = -1;
      if (state.chartData) drawSeries(state.chartData, -1);
    });
    var rv = $("res-chart");
    rv.addEventListener("mousemove", function (e) {
      if (!resGeom) return;
      var rect = rv.getBoundingClientRect();
      var idx = hoverIndex(resGeom, e.clientX - rect.left);
      if (idx === resHover) return;
      resHover = idx;
      drawUtilCurve(idx);
    });
    rv.addEventListener("mouseleave", function () {
      if (resHover === -1) return;
      resHover = -1;
      drawUtilCurve(-1);
    });
  }

  // 在画布上用浮窗显示某点数值（不依赖 DOM，缩放/截图一致）
  function drawHoverBox(ctx, w, h, px, py, lines) {
    ctx.save();
    ctx.strokeStyle = "#9fb0c6";
    ctx.setLineDash([4, 4]);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(px, 0);
    ctx.lineTo(px, h);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#1f6cc8";
    ctx.beginPath();
    ctx.arc(px, py, 3.8, 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.4;
    ctx.stroke();

    ctx.font = "12px Microsoft YaHei";
    var padX = 9, lh = 17, bw = 0;
    lines.forEach(function (l) { bw = Math.max(bw, ctx.measureText(l).width); });
    bw += padX * 2;
    var bh = lines.length * lh + 10;
    var bx = px + 14, by = py - bh - 12;
    if (bx + bw > w - 6) bx = px - bw - 14;
    if (bx < 4) bx = 4;
    if (by < 4) by = py + 16;
    if (by + bh > h - 4) by = h - bh - 4;
    ctx.shadowColor = "rgba(20,40,70,.20)";
    ctx.shadowBlur = 10;
    ctx.shadowOffsetY = 2;
    ctx.fillStyle = "rgba(255,255,255,.98)";
    roundRect(ctx, bx, by, bw, bh, 6);
    ctx.fill();
    ctx.shadowColor = "transparent";
    ctx.shadowBlur = 0;
    ctx.shadowOffsetY = 0;
    ctx.strokeStyle = "#cfdaea";
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    lines.forEach(function (l, i) {
      ctx.fillStyle = i === 0 ? "#6b7480" : "#2c3846";
      ctx.fillText(l, bx + padX, by + 6 + i * lh);
    });
    ctx.restore();
  }

  // ---------------------------------------------------------------- 平滑面积折线
  // 连续型性能指标（CPU / 内存 / 网络流量等）统一用“平滑（smooth）+ 面积”折线：
  // 折点之间用二次贝塞尔过渡（经过相邻点的中点），下方填充半透明渐变。
  function traceSmooth(ctx, pts) {
    if (!pts.length) return;
    ctx.beginPath();
    ctx.moveTo(pts[0].x, pts[0].y);
    if (pts.length === 1) {
      ctx.lineTo(pts[0].x, pts[0].y);
      return;
    }
    for (var i = 1; i < pts.length; i++) {
      var p = pts[i - 1], c = pts[i];
      var midX = (p.x + c.x) / 2, midY = (p.y + c.y) / 2;
      ctx.quadraticCurveTo(p.x, p.y, midX, midY);
      if (i === pts.length - 1) ctx.lineTo(c.x, c.y);
    }
  }

  function fillArea(ctx, pts, baseY, color, alpha) {
    if (!pts.length) return;
    var top = Math.min.apply(null, pts.map(function (p) { return p.y; }));
    var grad = ctx.createLinearGradient(0, top, 0, baseY);
    grad.addColorStop(0, hexAlpha(color, alpha == null ? 0.26 : alpha));
    grad.addColorStop(1, hexAlpha(color, 0.02));
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(pts[0].x, baseY);
    ctx.lineTo(pts[0].x, pts[0].y);
    if (pts.length > 1) {
      for (var i = 1; i < pts.length; i++) {
        var p = pts[i - 1], c = pts[i];
        ctx.quadraticCurveTo(p.x, p.y, (p.x + c.x) / 2, (p.y + c.y) / 2);
      }
      var last = pts[pts.length - 1];
      ctx.lineTo(last.x, last.y);
    }
    ctx.lineTo(pts[pts.length - 1].x, baseY);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.restore();
  }

  // #rrggbb + alpha → rgba()
  function hexAlpha(hex, alpha) {
    var h = String(hex || "#1f6cc8").replace("#", "");
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    var r = parseInt(h.slice(0, 2), 16) || 0;
    var g = parseInt(h.slice(2, 4), 16) || 0;
    var b = parseInt(h.slice(4, 6), 16) || 0;
    return "rgba(" + r + "," + g + "," + b + "," + alpha + ")";
  }

  // 实时曲线抹平毛刺：把秒级采样点按固定窗口（默认 3 秒）归并，窗口内取均值。
  // 后端入库前已做 3 秒滑动平均，这里在展示层再按“最近 N 秒”归并一次，双重保险，
  // 避免秒级抖动在曲线上形成尖刺。
  function resamplePoints(points, stepSec, valKey) {
    if (!points || !points.length) return points;
    if (!stepSec || stepSec <= 1) return points;
    var bk = {};
    points.forEach(function (p) {
      var t = p.ts_unix; if (t == null) return;
      var k = Math.floor(Number(t) / stepSec) * stepSec;
      var v = valKey ? p[valKey] : p.actual;
      var b = bk[k] || (bk[k] = { ts_unix: k, sum: 0, n: 0, tsum: 0, tn: 0 });
      if (v !== null && v !== undefined) { b.sum += Number(v); b.n += 1; }
      if (p.target !== null && p.target !== undefined) { b.tsum += Number(p.target); b.tn += 1; }
    });
    var ks = Object.keys(bk).map(Number).sort(function (a, b) { return a - b; });
    return ks.map(function (k) {
      var b = bk[k];
      var o = { ts_unix: k, actual: b.n ? b.sum / b.n : null, target: b.tn ? b.tsum / b.tn : null };
      if (valKey) o.value = o.actual;
      return o;
    });
  }

  // 逐核主频配色：冷色系循环，几十条细线叠在一起时仍能区分相邻核
  var CORE_COLORS = ["#1f6cc8", "#159c8c", "#8e44ad", "#d68a1e", "#c0392b", "#3d9970",
                     "#7b5ea7", "#b8740f", "#0f7d70", "#5a6acf", "#a0522d", "#2f6feb"];

  // 纵轴取值：主频经常只在很小的区间里波动（甚至完全不动），
  // 若直接按数据区间画，5 条刻度就会打印成同一个数字。这里给一个最小跨度，
  // 并把曲线放在中间，同时按跨度自动选小数位。
  function axisRange(lo, hi, unit) {
    var span = hi - lo;
    var minSpan;
    if (unit === "MHz") minSpan = Math.max(10, Math.abs(hi || 0) * 0.004);
    else if (unit === "%") minSpan = Math.max(0.6, Math.abs(hi || 0) * 0.02);
    else minSpan = Math.max(0.01, Math.abs(hi || 0) * 0.02);
    if (!(span > 0)) {
      var mid = (hi + lo) / 2 || (unit === "MHz" ? 1000 : 1);
      lo = mid - minSpan / 2; hi = mid + minSpan / 2; span = minSpan;
    } else if (span < minSpan) {
      var m = (hi + lo) / 2;
      lo = m - minSpan / 2; hi = m + minSpan / 2; span = minSpan;
    }
    var padY = span * 0.12;
    lo -= padY; hi += padY;
    if (lo < 0 && hi > 0) lo = 0;             // 利用率 / 百分比不让坐标轴钻到负区
    var decimals = (hi - lo) < 5 ? (hi - lo < 0.5 ? 2 : 1) : 0;
    return { lo: lo, hi: hi, decimals: decimals };
  }

  function drawSeries(data, hoverIdx) {
    var cv = $("chart");
    var dpr = window.devicePixelRatio || 1;
    var w = cv.clientWidth || 1200, h = cv.clientHeight || 380;
    cv.width = w * dpr; cv.height = h * dpr;
    var ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    var pad = { l: 62, r: 18, t: 34, b: 58 };
    var pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
    var range = state.chartRange || "1h";
    // 多曲线（逐核主频）：data.lines = [{label, color, width, alpha, pts:[{ts_unix,actual}]}]
    var multi = !!(data.lines && data.lines.length);

    var series = [];
    if (multi) {
      data.lines.forEach(function (l, i) {
        var items = (l.points || []).map(function (p) {
          return { ts_unix: p.ts_unix, actual: p.actual };
        }).filter(function (p) { return p.actual !== null && p.actual !== undefined; });
        if (!items.length) return;
        series.push({
          label: l.label || ("核" + i),
          color: l.color || CORE_COLORS[i % CORE_COLORS.length],
          width: l.width || 1,
          alpha: l.alpha === undefined ? 1 : l.alpha,
          smooth: l.smooth !== false,
          area: !!l.area,
          pts: items
        });
      });
    } else {
      var one = (data.points || []).filter(function (p) { return p.actual !== null; });
      // 实时曲线：展示层再按“最近 3 秒”归并一次，抹平秒级抖动
      if (range === "realtime") one = resamplePoints(one, 3, null);
      series.push({
        label: data.label || "实时值",
        color: "#1f6cc8", width: 2, alpha: 1,
        smooth: data.continuous !== false, area: data.continuous !== false,
        pts: one
      });
    }

    // 参考时间轴：取点数最多的一条（单曲线时就是它自己），鼠标定位与横轴范围都基于它
    var ref = series[0] || { pts: [] };
    series.forEach(function (s) { if (s.pts.length > ref.pts.length) ref = s; });
    var totalPoints = series.reduce(function (n, s) { return n + s.pts.length; }, 0);

    if (chartHoverT !== null && ref.pts.length) {
      // 翻页后下标会变，按时间戳重新定位鼠标所在的采样点
      var best = 1e18, hvi = -1;
      ref.pts.forEach(function (p, i) {
        var dd = Math.abs(p.ts_unix - chartHoverT);
        if (dd < best) { best = dd; hvi = i; }
      });
      hoverIdx = hvi;
    }
    var dispStep = (range === "realtime") ? Math.max(1, data.sample_step || 3) : (data.bucket_sec || 1);
    if (data.hint) {
      $("chart-hint").textContent = data.hint;
    } else {
      $("chart-hint").textContent = (data.label || "") + " · " + ref.pts.length + " 个点 · " +
        (range === "realtime"
          ? "最近 3 秒均值（抹平毛刺）"
          : ("按" + (data.axis_unit || "秒") + "聚合（每点 " + dispStep + " 秒）"));
    }
    syncPager("chart", data);
    ctx.strokeStyle = "#e2e8f0"; ctx.lineWidth = 1;
    ctx.strokeRect(pad.l, pad.t, pw, ph);
    if (!series.length || totalPoints < 2) {
      chartGeom = null;
      ctx.fillStyle = "#8a94a3"; ctx.font = "13px Microsoft YaHei"; ctx.textAlign = "center";
      ctx.fillText(data.empty_text || "暂无足够采样数据", w / 2, h / 2);
      return;
    }
    // 横轴固定为“所选粒度的一个完整周期”：有窗口信息时用服务端下发的起止，
    // 否则退回数据实际范围（兼容旧接口）
    var xs = [];
    series.forEach(function (s) { s.pts.forEach(function (p) { xs.push(p.ts_unix); }); });
    var x0 = (data.start_ts !== undefined && data.start_ts !== null)
      ? Number(data.start_ts) : Math.min.apply(null, xs);
    var x1 = (data.end_ts !== undefined && data.end_ts !== null)
      ? Number(data.end_ts) : Math.max.apply(null, xs);
    if (!(x1 > x0)) x1 = x0 + 60;
    var lo = Infinity, hi = -Infinity;
    series.forEach(function (s) {
      s.pts.forEach(function (p) {
        var v = Number(p.actual);
        if (!isFinite(v)) return;
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      });
    });
    if (!isFinite(lo) || !isFinite(hi)) {
      chartGeom = null;
      ctx.fillStyle = "#8a94a3"; ctx.font = "13px Microsoft YaHei"; ctx.textAlign = "center";
      ctx.fillText("暂无足够采样数据", w / 2, h / 2);
      return;
    }
    var ax = axisRange(lo, hi, data.unit);
    var y0 = ax.lo, y1 = ax.hi;
    function mx(t) { return pad.l + (t - x0) / Math.max(1e-6, x1 - x0) * pw; }
    function my(v) { return pad.t + ph - (v - y0) / Math.max(1e-6, y1 - y0) * ph; }

    ctx.font = "11px Microsoft YaHei"; ctx.textAlign = "right"; ctx.textBaseline = "middle";
    for (var i = 0; i <= 4; i++) {
      var v = y0 + (y1 - y0) * i / 4, y = my(v);
      ctx.strokeStyle = "#eef2f8"; ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
      ctx.fillStyle = "#6b7480"; ctx.fillText(v.toFixed(ax.decimals), pad.l - 8, y);
    }
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    drawTimeAxis(ctx, pad, pw, ph, mx, x0, x1, range);

    // 逐条描线：多曲线时细线 + 半透明，只有"平均"这类主线条带面积填充
    series.forEach(function (s) {
      var xy = s.pts.map(function (p) { return { x: mx(p.ts_unix), y: my(p.actual) }; });
      ctx.globalAlpha = s.alpha;
      if (s.area) fillArea(ctx, xy, pad.t + ph, s.color, 0.2);
      if (s.smooth) {
        traceSmooth(ctx, xy);
      } else {
        ctx.beginPath();
        xy.forEach(function (p, i) { if (i === 0) ctx.moveTo(p.x, p.y); else ctx.lineTo(p.x, p.y); });
      }
      ctx.strokeStyle = s.color;
      ctx.lineWidth = s.width;
      ctx.lineJoin = "round";
      ctx.stroke();
      ctx.globalAlpha = 1;
    });

    // 图例：单曲线保持原样；多曲线用页面传入的精简图例（避免几十条线写满画布）
    var legend = (data.legend && data.legend.length) ? data.legend
      : [{ label: multi ? "实时值" : (series[0].smooth ? "实时值（平滑）" : "实时值"),
           color: series[0].color }];
    ctx.textAlign = "left"; ctx.textBaseline = "middle"; ctx.font = "12px Microsoft YaHei";
    var lx = pad.l;
    legend.forEach(function (item) {
      if (lx > pad.l + pw - 120) return;
      ctx.fillStyle = item.color; ctx.fillRect(lx, 12, 18, 3);
      ctx.fillStyle = "#4a5464"; ctx.fillText(item.label, lx + 23, 14);
      lx += 32 + ctx.measureText(item.label).width;
    });
    ctx.fillStyle = "#163a6e"; ctx.textAlign = "right";
    var unitSuffix = (data.unit && (data.label || "").indexOf(data.unit) < 0)
      ? " (" + data.unit + ")" : "";
    ctx.fillText((data.label || "") + unitSuffix, pad.l + pw, 14);

    chartGeom = { pad: pad, pw: pw, ph: ph, w: w, h: h, pts: ref.pts, mx: mx, my: my };
    if (hoverIdx >= 0 && hoverIdx < ref.pts.length) {
      var ht = ref.pts[hoverIdx].ts_unix;
      var unit = data.unit ? " " + data.unit : "";
      var box = [timeLabel(ht)];
      var tol = Math.max(20, (data.sample_step || data.bucket_sec || 5) * 3);
      var picked = [];
      series.forEach(function (s) {
        var near = null, bestd = 1e18;
        s.pts.forEach(function (p) {
          var d = Math.abs(p.ts_unix - ht);
          if (d < bestd) { bestd = d; near = p; }
        });
        if (near && bestd <= tol) picked.push({ label: s.label, v: Number(near.actual), y: my(near.actual) });
      });
      if (picked.length <= 6) {
        picked.forEach(function (o) {
          box.push((multi ? o.label + "：" : "实时：") + o.v.toFixed(2) + unit);
        });
      } else {
        // 几十个核时只给统计量，逐核数值请看“每个核”曲线的悬停或导出报告
        var minO = picked[0], maxO = picked[0], sum = 0;
        picked.forEach(function (o) {
          if (o.v < minO.v) minO = o;
          if (o.v > maxO.v) maxO = o;
          sum += o.v;
        });
        box.push("平均：" + (sum / picked.length).toFixed(2) + unit + "（" + picked.length + " 核）");
        box.push("最低：" + minO.v.toFixed(2) + unit + "（" + minO.label + "）");
        box.push("最高：" + maxO.v.toFixed(2) + unit + "（" + maxO.label + "）");
      }
      var anchorY = picked.length ? picked[0].y : my(ref.pts[hoverIdx].actual);
      drawHoverBox(ctx, w, h, mx(ht), anchorY, box);
    }
  }

  // ------------------------------------------------------------------ 资源使用强度曲线
  // 纵坐标统一为“使用强度（%）”，四条曲线分别是 CPU 利用率、内存占用率、
  // 磁盘使用强度、网络使用强度（吞吐 / 网卡带宽），便于横向比较各类资源被用到了多少。
  var UTIL_COLORS = {
    cpu: "#2f6feb", memory: "#8e44ad", disk: "#d68a1e", network: "#159c8c",
    // “仅模拟负载占用”用与全机同色系但更饱和的颜色，便于对照
    cpu_load: "#1a5fd0", memory_load: "#6f3aa8", disk_load: "#b8740f", network_load: "#0f7d70",
    // “其他程序占用”用浅灰同色系，视觉上退到后景
    cpu_other: "#9bb0d0", memory_other: "#c0a8d8", disk_other: "#e0c08a", network_other: "#9fd0c8"
  };

  function loadUtilCurve() {
    var rid = state.runId || state.currentRunId;
    if (!$("res-chart")) return;
    if (!rid) {
      state.utilData = null;
      drawUtilCurve(-1);
      return;
    }
    var window_ = state.resRange || "realtime";
    var tail = "";
    if (state.resBack > 0 && state.resAnchor) {
      tail = "&end_ts=" + Math.round(state.resAnchor - state.resBack * (RANGE_SEC[window_] || 3600));
    } else if (state.run && state.run.run_id === rid) {
      // 已结束的实例：右端锁定在实例结束时刻，否则“实时（5 分钟）”永远是空图
      var bounds = runTimeBounds();
      if (!bounds.live) tail = "&end_ts=" + Math.round(bounds.end);
    }
    api("/api/v1/runs/" + rid + "/utilization?window=" + encodeURIComponent(window_) +
        "&max_points=300" + tail)
      .then(function (d) {
        state.utilData = d;
        if (state.resBack === 0 && d.end_ts) state.resAnchor = d.end_ts;
        state.resWin = {
          start_ts: d.start_ts, end_ts: d.end_ts, earliest_ts: d.earliest_ts,
          window_sec: d.window_sec, span_sec: d.span_sec
        };
        syncPager("res", state.resWin);
        drawUtilCurve(resHover);
      })
      .catch(function (e) {
        state.utilData = null;
        var hint = $("res-hint");
        if (hint) hint.textContent = e.message || "曲线加载失败";
        drawUtilCurve(-1);
      });
  }

  function drawUtilCurve(hoverIdx) {
    var cv = $("res-chart");
    if (!cv) return;
    var dpr = window.devicePixelRatio || 1;
    var w = cv.clientWidth || 1200, h = cv.clientHeight || 320;
    cv.width = w * dpr; cv.height = h * dpr;
    var ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    var pad = { l: 52, r: 16, t: 34, b: 52 };
    var pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
    var data = state.utilData;
    var range = state.resRange || "1h";
    var win = (data && data.window_sec)
      ? { start_ts: data.start_ts, end_ts: data.end_ts }
      : { start_ts: Date.now() / 1000 - (RANGE_SEC[range] || 3600), end_ts: Date.now() / 1000 };
    var mx = function (t) {
      var span = Math.max(1, win.end_ts - win.start_ts);
      return pad.l + (t - win.start_ts) / span * pw;
    };
    var my = function (v) { return pad.t + ph - (Math.max(0, Math.min(100, v)) / 100) * ph; };

    // 纵轴：0 / 25 / 50 / 75 / 100 %
    ctx.font = "11px Microsoft YaHei";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    [0, 25, 50, 75, 100].forEach(function (v) {
      var y = my(v);
      ctx.strokeStyle = v === 0 ? "#cfdaea" : "#eef3f9";
      ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
      ctx.fillStyle = "#6b7480";
      ctx.fillText(v + "%", pad.l - 8, y);
    });
    ctx.textAlign = "right";
    ctx.fillStyle = "#9aa4b2";
    ctx.fillText("资源利用率（%）", pad.l + pw, pad.t - 12);
    ctx.textAlign = "left";

    drawTimeAxis(ctx, pad, pw, ph, mx, win.start_ts, win.end_ts, range);

    var allSeries = (data && data.series) || [];
    var pick = state.resPick || "all";
    var series;
    if (pick === "all") {
      // 全部资源：只画全机口径四条，避免 12 条线叠在一起
      series = allSeries.filter(function (s) { return (s.scope || "all") === "all"; });
    } else if (pick === "load" || pick === "other") {
      // 仅模拟负载 / 仅其他程序：四项资源一起对比
      series = allSeries.filter(function (s) { return s.scope === pick; });
    } else {
      series = allSeries.filter(function (s) { return s.key === pick; });
    }
    var geom = { pts: [], mx: mx, my: my };
    var drawn = 0;
    series.forEach(function (s) {
      var pts = (s.points || []).filter(function (p) { return p.value !== null && p.value !== undefined; });
      // 实时：展示层按“最近 3 秒”归并一次，抹平秒级抖动
      if (range === "realtime") pts = resamplePoints(pts, 3, "value");
      if (!pts.length) return;
      drawn += 1;
      var color = UTIL_COLORS[s.key] || "#8896a8";
      // 资源利用率都是连续型指标：统一用平滑面积折线
      var xy = pts.map(function (p) { return { x: mx(p.ts_unix), y: my(p.value) }; });
      fillArea(ctx, xy, pad.t + ph, color, 0.12);
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.8;
      ctx.lineJoin = "round";
      traceSmooth(ctx, xy);
      ctx.stroke();
    });

    // 悬停：按时间对齐四条曲线，统一在浮窗里显示
    resGeom = null;
    if (drawn && series.length) {
      var map = {};
      series.forEach(function (s) {
        var sp = (s.points || []).filter(function (p) { return p.value !== null && p.value !== undefined; });
        if (range === "realtime") sp = resamplePoints(sp, 3, "value");
        sp.forEach(function (p) {
          var k = Math.round(p.ts_unix);
          map[k] = map[k] || {};
          map[k][s.key] = p.value;
        });
      });
      var tsList = Object.keys(map).map(Number).sort(function (a, b) { return a - b; });
      geom.pts = tsList.map(function (t) { return { ts_unix: t, values: map[t] }; });
      if (geom.pts.length) resGeom = geom;
      if (hoverIdx >= 0 && hoverIdx < geom.pts.length) {
        var hp = geom.pts[hoverIdx];
        var lines = [timeLabel(hp.ts_unix, range)];
        series.forEach(function (s) {
          var v = hp.values[s.key];
          if (v !== null && v !== undefined) lines.push(s.label + "：" + Number(v).toFixed(1) + " %");
        });
        drawHoverBox(ctx, w, h, mx(hp.ts_unix), my(50), lines);
      }
    }

    // 图例（顶部一行），带当前值
    var lx = pad.l;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "11.5px Microsoft YaHei";
    series.forEach(function (s) {
      var text = s.label + (s.latest != null ? " " + Number(s.latest).toFixed(1) + "%" : " 无数据");
      var tw = ctx.measureText(text).width;
      ctx.fillStyle = UTIL_COLORS[s.key] || "#8896a8";
      ctx.fillRect(lx, pad.t - 11, 10, 3);
      ctx.fillStyle = "#5b6674";
      ctx.fillText(text, lx + 14, pad.t - 9);
      lx += tw + 40;
    });

    if (!drawn) {
      ctx.fillStyle = "#9aa4b2";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = "12.5px Microsoft YaHei";
      ctx.fillText(allSeries.length
        ? "所选资源在该时间段内没有采样数据，可切换为“全部资源”或换粒度查看"
        : "当前运行实例还没有资源采样数据（启动测试后自动显示）", pad.l + pw / 2, pad.t + ph / 2);
    }

    var hint = $("res-hint");
    if (hint) {
      hint.textContent = (data && data.series)
        ? (RANGE_TEXT[range] || range) + " · 按" + (data.axis_unit || "秒") +
          "聚合（每点 " + (data.bucket_sec || "-") + " 秒）"
        : "";
    }
  }


  // ------------------------------------------------------------------ 多时间段对比
  // 对比的语义是"同一次测试任务内部，不同时间段的性能表现"，所以先选任务、再在其
  // 运行时段内划时间段；跨任务对比没有意义（负载水平、生效时段都不同）。
  function segRunInfo() {
    var id = state.segRunId || state.runId;
    var items = state.runs || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i].id === id) return items[i];
    }
    return null;
  }

  function segRunWindow(run) {
    if (!run) return null;
    var start = parseTime(run.started_at);
    if (start === null) return null;
    var stop = parseTime(run.stopped_at);
    return { start: start, end: stop === null ? Date.now() : stop, running: stop === null };
  }

  function segIsoLocal(ms) {
    var d = new Date(Number(ms));
    function p(v) { return ("0" + v).slice(-2); }
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      "T" + p(d.getHours()) + ":" + p(d.getMinutes());
  }

  function fillSegRunSelect() {
    var sel = $("seg-run");
    if (!sel) return;
    var items = (state.runs || []).slice();
    if (!items.length) {
      sel.innerHTML = '<option value="">（暂无测试任务）</option>';
      state.segRunId = "";
      renderSegRunMeta();
      return;
    }
    if (!state.segRunId || !items.some(function (r) { return r.id === state.segRunId; })) {
      state.segRunId = state.runId || items[0].id;
    }
    sel.innerHTML = items.map(function (r) {
      return '<option value="' + r.id + '">' + esc(runName(r)) + " · " + esc(statusLabel(r.status)) +
        " · " + esc(shortTime(r.started_at)) + "</option>";
    }).join("");
    sel.value = state.segRunId;
    renderSegRunMeta();
  }

  function renderSegRunMeta() {
    var meta = $("seg-run-meta");
    if (!meta) return;
    var run = segRunInfo();
    var win = segRunWindow(run);
    if (!run || !win) {
      meta.textContent = "先选一次测试任务，再指定该任务内的若干时间段";
      return;
    }
    meta.textContent = "运行时段 " + shortTime(run.started_at) + " ~ " +
      (win.running ? "进行中" : shortTime(run.stopped_at)) + "（" +
      elapsedText(run.started_at, run.stopped_at) + "），时间段需落在其中";
  }

  // 选中任务后，若两个时间段都还空着，就按运行时长对半填好，用户改数字即可
  function prefillSegRanges() {
    var win = segRunWindow(segRunInfo());
    if (!win) return;
    var blank = !(state.segRanges || []).some(function (r) { return r.start || r.end; });
    if (!blank) return;
    var dur = win.end - win.start;
    if (dur < 120000) return;                      // 不到 2 分钟不自动拆
    var half = Math.floor(dur / 2 / 60000) * 60000;
    if (half < 60000) half = 60000;
    state.segRanges = [
      { start: segIsoLocal(win.start), end: segIsoLocal(win.start + half) },
      { start: segIsoLocal(win.start + half), end: segIsoLocal(win.end) }
    ];
  }

  function renderSegRanges() {
    var box = $("seg-ranges");
    if (!box) return;
    if (!state.segRanges || !state.segRanges.length) state.segRanges = [{ start: "", end: "" }, { start: "", end: "" }];
    box.innerHTML = state.segRanges.map(function (r, i) {
      return '<div class="row seg-form" data-range="' + i + '">' +
        '<span class="hint">时间段 ' + (i + 1) + '</span>' +
        '<input type="datetime-local" step="60" data-f="start" value="' + esc(r.start || "") + '"/>' +
        '<span class="hint">至</span>' +
        '<input type="datetime-local" step="60" data-f="end" value="' + esc(r.end || "") + '"/>' +
        (state.segRanges.length > 1
          ? '<button class="btn small danger" type="button" data-del-range="' + i + '">删除</button>' : "") +
        "</div>";
    }).join("");
    box.querySelectorAll("input[data-f]").forEach(function (inp) {
      inp.addEventListener("input", function () {
        var row = inp.closest("[data-range]");
        var idx = Number(row.getAttribute("data-range"));
        var field = inp.getAttribute("data-f");
        if (state.segRanges[idx]) state.segRanges[idx][field] = inp.value;
      });
    });
    box.querySelectorAll("[data-del-range]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var idx = Number(btn.getAttribute("data-del-range"));
        if (state.segRanges.length > 1) state.segRanges.splice(idx, 1);
        renderSegRanges();
      });
    });
  }

  function addSegRange() {
    if (!state.segRanges) state.segRanges = [];
    if (state.segRanges.length >= 12) {
      $("seg-hint").textContent = "一次最多对比 12 个时间段";
      return;
    }
    state.segRanges.push({ start: "", end: "" });
    renderSegRanges();
  }

  // 进度条：pct 为 null 时隐藏；indeterminate=true 时显示滚动条（还不知道总量）
  function setJobLine(prefix, pct, text, indeterminate) {
    var line = $(prefix + "-progress");
    if (!line) return;
    var bar = line.querySelector(".job-bar i");
    var tip = $(prefix + "-progress-text");
    if (pct == null && !text) { line.classList.add("hidden"); return; }
    line.classList.remove("hidden");
    if (pct == null) {
      line.classList.add("indeterminate");
      if (bar) bar.style.width = "35%";
    } else {
      line.classList.remove("indeterminate");
      if (bar) bar.style.width = Math.max(0, Math.min(100, Number(pct))) + "%";
    }
    if (tip) tip.textContent = text || "";
  }

  function renderSegResult(run, items) {
    var tbody = $("seg-table").querySelector("tbody");
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="hint">所选时间段内没有业务单元记录</td></tr>';
      $("seg-hint").textContent = "对比完成：无数据";
      return;
    }
    var sampled = items.some(function (x) { return x.sampled; });
    tbody.innerHTML = items.map(function (s) {
      return "<tr><td>时间段 " + esc(s.index) + "</td><td>" + esc(shortTime(s.start_ts)) + " ~ " +
        esc(shortTime(s.end_ts)) + "</td><td class='num'>" + fmtCount(s.count) + "</td><td class='num'>" +
        (s.count ? fmtDur(s.avg_us) : "-") + "</td><td class='num'>" +
        (s.count ? ((s.sampled ? "≈" : "") + fmtDur(s.p95_us)) : "-") + "</td><td class='num'>" +
        fmt(s.throughput, 2) + "</td><td class='num'>" + fmt(s.success_rate, 2) + "</td></tr>";
    }).join("");
    $("seg-hint").textContent = "对比完成：" + items.length + " 个时间段（" + runName(run) + "）" +
      (sampled ? "；单元数/均值/吞吐为精确值，P95 标“≈”者为分段时间分层抽样估算（区间过大时的折中）" : "");
  }

  function pollSegJob(run, jobId) {
    state.segJobId = jobId;
    var btn = $("btn-seg-cancel");
    if (btn) btn.classList.remove("hidden");
    var step = function () {
      if (!state.segJobId || state.segJobId !== jobId) return;
      api("/api/v1/jobs/" + jobId, { timeout: 15000 }).then(function (j) {
        var pct = Number(j.progress) || 0;
        var text = (j.stage || "") + (j.detail ? "：" + j.detail : "");
        setJobLine("seg", pct, Math.round(pct) + "% · " + text, pct <= 1);
        $("seg-hint").textContent = "正在对比「" + runName(run) + "」：" + text + "（" + Math.round(pct) + "%）";
        if (j.status === "done") {
          state.segJobId = "";
          if (btn) btn.classList.add("hidden");
          renderSegResult(run, ((j.result || {}).items) || []);
          setJobLine("seg", 100, "100% · 对比完成");
          setTimeout(function () { setJobLine("seg", null); }, 2500);
          return;
        }
        if (j.status === "failed" || j.status === "stopped") {
          state.segJobId = "";
          if (btn) btn.classList.add("hidden");
          $("seg-hint").textContent = (j.status === "stopped" ? "已停止：" : "对比失败：") + (j.error || j.stage || "");
          setJobLine("seg", null);
          return;
        }
        setTimeout(step, 700);
      }).catch(function (e) {
        state.segJobId = "";
        if (btn) btn.classList.add("hidden");
        $("seg-hint").textContent = e.message;
        setJobLine("seg", null);
      });
    };
    step();
  }

  function compareRanges() {
    var run = segRunInfo();
    if (!run) { $("seg-hint").textContent = "请先选择要对比的测试任务"; return; }
    var win = segRunWindow(run);
    var ranges = [];
    for (var i = 0; i < (state.segRanges || []).length; i++) {
      var r = state.segRanges[i];
      if (!r.start || !r.end) continue;
      var sTs = new Date(r.start).getTime(), eTs = new Date(r.end).getTime();
      if (!(eTs > sTs)) {
        $("seg-hint").textContent = "第 " + (i + 1) + " 个时间段的结束时间必须晚于开始时间";
        return;
      }
      // 只允许在该任务的运行时段内比较：超出部分本来就没有业务单元记录
      if (win && (sTs < win.start - 60000 || eTs > win.end + 60000)) {
        $("seg-hint").textContent = "第 " + (i + 1) + " 个时间段超出该测试任务的运行时段（" +
          shortTime(run.started_at) + " ~ " + (win.running ? "进行中" : shortTime(run.stopped_at)) + "）";
        return;
      }
      ranges.push({ start: new Date(sTs).toISOString(), end: new Date(eTs).toISOString() });
    }
    if (!ranges.length) { $("seg-hint").textContent = "请至少填写一个完整的时间段"; return; }
    // 提交后立刻返回作业号，页面按进度轮询，不再干等 30 秒报“请求超时”
    $("seg-hint").textContent = "已提交统计任务，正在启动…";
    setJobLine("seg", 0, "0% · 正在启动统计", true);
    $("btn-seg-compare").disabled = true;
    api("/api/v1/runs/" + run.id + "/compare", {
      method: "POST", body: { ranges: ranges }, timeout: 20000
    }).then(function (d) {
      $("btn-seg-compare").disabled = false;
      pollSegJob(run, d.job_id);
    }).catch(function (e) {
      $("btn-seg-compare").disabled = false;
      $("seg-hint").textContent = e.message;
      setJobLine("seg", null);
    });
  }

  // ------------------------------------------------------------------ 导出
  var EXP_STATUS = {
    pending: ["排队中", "warn"], running: ["执行中", "ok"], done: ["已完成", "run"],
    failed: ["失败", "err"], stopped: ["已停止", "warn"], interrupted: ["已中断", "err"]
  };

  function expBadge(status) {
    var it = EXP_STATUS[status] || [status || "-", ""];
    return '<span class="badge ' + it[1] + '">' + it[0] + "</span>";
  }

  function expActionBtn(id, act, label, cls) {
    return '<button class="btn small' + (cls ? " " + cls : "") + '" data-exp-act="' + act +
      '" data-exp-id="' + esc(id) + '">' + label + "</button>";
  }

  // 导出任务：状态/阶段/进度 + 按状态给出“继续 / 停止 / 删除 / 下载”
  function loadExports(runId) {
    runId = runId || state.runId;
    if (!runId) return;
    api("/api/v1/runs/" + runId + "/exports").then(function (d) {
      var tbody = $("exp-table").querySelector("tbody");
      var items = d.items || [];
      if (!items.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="hint">暂无导出记录</td></tr>';
        setJobLine("exp", null);
        return;
      }
      var running = null, waiting = 0;
      tbody.innerHTML = items.map(function (x) {
        var size = x.size_bytes ? (x.size_bytes / 1024).toFixed(1) + " KiB" : "-";
        var prog = Math.max(0, Math.min(100, Number(x.progress || 0)));
        var st = expBadge(x.status);
        if (x.status === "running") {
          running = x;
          st += '<div class="job-bar" style="margin:6px 0 2px"><i style="width:' + prog + '%"></i></div>' +
            '<span class="hint">' + Math.round(prog) + "% · " + esc(x.stage || "执行中") +
            (x.detail ? "：" + esc(x.detail) : "") + "</span>";
        } else if (x.status === "pending") {
          waiting += 1;
          st += '<span class="hint"> · 等待执行</span>';
        } else if (x.detail || x.message) {
          st += '<span class="hint"> ' + esc(x.detail || x.message) + "</span>";
        }
        var file = x.status === "done"
          ? '<a href="/api/v1/exports/' + x.id + '/download">下载</a>'
          : esc(x.message && x.status !== "running" ? x.message : "-");
        var acts = [];
        if (x.status === "pending" || x.status === "failed" ||
            x.status === "interrupted" || x.status === "stopped") {
          acts.push(expActionBtn(x.id, "resume", "继续"));
        }
        if (x.status === "pending" || x.status === "running") {
          acts.push(expActionBtn(x.id, "stop", "停止"));
        }
        acts.push(expActionBtn(x.id, "delete", "删除", "danger"));
        return "<tr><td>" + esc((x.format || "").toUpperCase()) + "</td><td>" + st + "</td><td>" +
          esc(shortTime(x.created_at)) + "</td><td class='num'>" + size + "</td><td>" + file +
          "</td><td><div class='exp-actions'>" + acts.join("") + "</div></td></tr>";
      }).join("");
      if (running) {
        var pr = Math.max(0, Math.min(100, Number(running.progress || 0)));
        setJobLine("exp", pr, "正在执行：" + (running.format || "").toUpperCase() + " · " +
          (running.stage || "") + (running.detail ? "：" + running.detail : "") +
          "（" + Math.round(pr) + "%）", pr <= 1);
      } else if (waiting) {
        setJobLine("exp", null, waiting + " 个任务排队中，将依次执行", true);
      } else {
        setJobLine("exp", null);
      }
      // 有排队/执行中的任务就自动刷新，直到全部结束
      clearTimeout(state.expTimer);
      if (running || waiting) {
        state.expTimer = setTimeout(function () { loadExports(runId); }, 2000);
      }
    }).catch(function () {});
  }

  // 继续 / 停止 / 删除
  function exportAction(id, act) {
    var url = "/api/v1/exports/" + encodeURIComponent(id);
    var opt = { method: "POST" };
    if (act === "delete") opt = { method: "DELETE" };
    else url += "/" + (act === "stop" ? "stop" : "resume");
    var text = { resume: "已提交继续执行", stop: "已请求停止", delete: "已删除该任务记录与文件" }[act] || "";
    api(url, opt).then(function () {
      if ($("exp-hint")) $("exp-hint").textContent = text;
      loadExports(state.tab === "reports" ? state.reportRunId : state.runId);
    }).catch(function (e) { if ($("exp-hint")) $("exp-hint").textContent = e.message; });
  }

  // 报告模版：勾选章节 + 单位时间 + 自定义区间 + 主频曲线选项
  function reportTemplate() {
    var sections = [];
    document.querySelectorAll("#tpl-sections input[data-sec]").forEach(function (cb) {
      if (cb.checked) sections.push(cb.getAttribute("data-sec"));
    });
    var tpl = { sections: sections, period: $("tpl-period").value || "1h", freq: {} };
    var startText = $("tpl-start").value, endText = $("tpl-end").value;
    if (startText) {
      var ts = Date.parse(startText);
      if (!isNaN(ts)) tpl.start = new Date(ts).toISOString();
    }
    if (endText) {
      var te = Date.parse(endText);
      if (!isNaN(te)) tpl.end = new Date(te).toISOString();
    }
    tpl.freq = { per_core: $("tpl-freq-percore").checked, normalized: $("tpl-freq-norm").checked };
    return tpl;
  }

  // ---------------------------------------------- 报告模版（1.10.0，M-4）
  // 模版存在服务器数据目录：封面字段、自定义文本块、默认章节与单位时间。
  // 生成报告时只提交“本次要用的章节 / 单位时间 / 区间”，封面与文本块由服务端补齐。
  var tplPositions = [];

  function tplBlockRow(item) {
    item = item || { after: "end", title: "", body: "" };
    var wrap = document.createElement("div");
    wrap.className = "tpl-block";
    var opts = tplPositions.map(function (p) {
      return '<option value="' + esc(p.key) + '"' + (p.key === item.after ? " selected" : "") + ">" +
        esc(p.label) + "</option>";
    }).join("");
    wrap.innerHTML = '<div class="row"><select class="blk-after">' + opts + "</select>" +
      '<input type="text" class="blk-title" maxlength="40" placeholder="小标题（可留空）" value="' +
      esc(item.title || "") + '"/>' +
      '<button class="btn small ghost del" type="button">删除</button></div>' +
      '<textarea class="blk-body" maxlength="3000" placeholder="正文，可多段（每行一段）">' +
      esc(item.body || "") + "</textarea>";
    wrap.querySelector(".del").addEventListener("click", function () { wrap.remove(); });
    return wrap;
  }

  function renderTplBlocks(items) {
    var box = $("tpl-blocks");
    if (!box) return;
    box.innerHTML = "";
    (items || []).forEach(function (item) { box.appendChild(tplBlockRow(item)); });
  }

  function collectTplBlocks() {
    var out = [];
    document.querySelectorAll("#tpl-blocks .tpl-block").forEach(function (row) {
      var after = row.querySelector(".blk-after").value || "end";
      var title = (row.querySelector(".blk-title").value || "").trim();
      var body = (row.querySelector(".blk-body").value || "").trim();
      if (!title && !body) return;
      out.push({ after: after, title: title, body: body });
    });
    return out;
  }

  function applyTplForm(tpl) {
    tpl = tpl || {};
    var cover = tpl.cover || {};
    if ($("tpl-org")) $("tpl-org").value = cover.org || "";
    if ($("tpl-docno")) $("tpl-docno").value = cover.doc_no || "";
    if ($("tpl-logo")) $("tpl-logo").value = cover.logo || "";
    if ($("tpl-prepared")) $("tpl-prepared").value = cover.prepared_by || "";
    if ($("tpl-reviewed")) $("tpl-reviewed").value = cover.reviewed_by || "";
    if ($("tpl-approved")) $("tpl-approved").value = cover.approved_by || "";
    if (tpl.period && $("tpl-period")) $("tpl-period").value = tpl.period;
    if (Array.isArray(tpl.sections)) {
      document.querySelectorAll("#tpl-sections input[data-sec]").forEach(function (cb) {
        cb.checked = tpl.sections.indexOf(cb.getAttribute("data-sec")) >= 0;
      });
    }
    var freq = tpl.freq || {};
    if ($("tpl-freq-percore")) $("tpl-freq-percore").checked = !!freq.per_core;
    if ($("tpl-freq-norm")) $("tpl-freq-norm").checked = !!freq.normalized;
    renderTplBlocks(tpl.blocks || []);
  }

  function loadReportTemplate() {
    return api("/api/v1/report/template", { timeout: 12000 }).then(function (data) {
      tplPositions = data.positions || [];
      applyTplForm(data.template || {});
    }).catch(function (e) {
      if ($("tpl-extra-hint")) $("tpl-extra-hint").textContent = "读取模版失败：" + e.message;
    });
  }

  function saveReportTemplate() {
    var tpl = reportTemplate();
    tpl.cover = {
      org: ($("tpl-org") || {}).value || "",
      doc_no: ($("tpl-docno") || {}).value || "",
      logo: ($("tpl-logo") || {}).value || "",
      prepared_by: ($("tpl-prepared") || {}).value || "",
      reviewed_by: ($("tpl-reviewed") || {}).value || "",
      approved_by: ($("tpl-approved") || {}).value || ""
    };
    tpl.blocks = collectTplBlocks();
    delete tpl.start; delete tpl.end;      // 统计区间按次选，不写进默认模版
    api("/api/v1/report/template", { method: "PUT", body: { template: tpl }, timeout: 15000 })
      .then(function (data) {
        applyTplForm((data && data.template) || tpl);
        if ($("tpl-extra-hint")) $("tpl-extra-hint").textContent = "已保存为默认模版（下次生成报告自动带上）";
      }).catch(function (e) {
        if ($("tpl-extra-hint")) $("tpl-extra-hint").textContent = "保存失败：" + e.message;
      });
  }

  function resetReportTemplate() {
    if (!window.confirm("恢复出厂模版？已保存的封面字段与自定义文本块会被清除。")) return;
    api("/api/v1/report/template", { method: "DELETE", timeout: 15000 }).then(function (data) {
      applyTplForm((data && data.template) || {});
      if ($("tpl-extra-hint")) $("tpl-extra-hint").textContent = "已恢复出厂模版";
    }).catch(function (e) {
      if ($("tpl-extra-hint")) $("tpl-extra-hint").textContent = "恢复失败：" + e.message;
    });
  }

  // 生成报告：提交后立刻显示进度条，并轮询该导出任务的状态与阶段文案，
  // 完成/失败都给明确结果（1.9.18 现场要求：点完按钮要知道“在做什么、到哪了、成没成”）。
  function generateReport() {
    var runId = state.reportRunId || state.runId;
    if (!runId) { $("tpl-hint").textContent = "请先选择运行记录"; return; }
    var tpl = reportTemplate();
    if (!tpl.sections.length) { $("tpl-hint").textContent = "请至少勾选一个报告章节"; return; }
    if (tpl.start && tpl.end && Date.parse(tpl.start) >= Date.parse(tpl.end)) {
      $("tpl-hint").textContent = "统计区间的结束时间需晚于开始时间";
      return;
    }
    var btn = $("btn-report-docx");
    if (btn) btn.disabled = true;
    $("tpl-result").classList.add("hidden");
    setJobLine("tpl", null, "正在提交生成任务…", true);
    $("tpl-hint").textContent = "已提交，正在排队执行";
    api("/api/v1/runs/" + runId + "/exports", {
      method: "POST", body: { format: "docx", options: { template: tpl } }, timeout: 30000
    }).then(function (exp) {
      var id = exp && exp.id;
      var tick = 0;
      function poll() {
        if (!id) { finish(null); return; }
        api("/api/v1/exports/" + id, { timeout: 15000 }).then(function (x) {
          var pct = Number(x.progress || 0);
          var text = (x.stage || "执行中") + (x.detail ? "：" + x.detail : "") +
            (pct > 0 ? "（" + pct.toFixed(0) + "%）" : "");
          if (x.status === "running" || x.status === "pending") {
            setJobLine("tpl", x.status === "pending" ? null : pct, text, x.status === "pending");
            tick += 1;
            if (tick < 900) setTimeout(poll, 700);
          } else {
            finish(x);
          }
        }).catch(function (e) {
          tick += 1;
          if (tick < 20) { setTimeout(poll, 1000); return; }
          setJobLine("tpl", null, "");
          $("tpl-hint").textContent = "查询进度失败：" + e.message;
          if (btn) btn.disabled = false;
        });
      }
      function finish(x) {
        if (btn) btn.disabled = false;
        if (x && x.status === "done") {
          setJobLine("tpl", 100, "已完成");
          setTimeout(function () { setJobLine("tpl", null, ""); }, 2500);
          var name = (x.path || "").split(/[\\/]/).pop();
          $("tpl-result-text").innerHTML = "报告已生成：" + esc(name) +
            (x.size_bytes ? "（" + fmtBytes(x.size_bytes) + "）" : "") +
            "。可点下方按钮下载，或到“导出与报告”列表中下载。";
          $("tpl-result").classList.remove("hidden");
          var link = '<a class="btn" href="/api/v1/exports/' + encodeURIComponent(x.id) +
            '/download" target="_blank">下载报告</a>';
          $("tpl-result-text").innerHTML += " " + link;
          $("tpl-hint").textContent = "生成完成";
        } else {
          setJobLine("tpl", null, "");
          var why = (x && (x.message || x.error_code)) || "未知原因";
          $("tpl-hint").textContent = "生成失败：" + why;
        }
        loadExports(runId);
      }
      setTimeout(poll, 400);
    }).catch(function (e) {
      setJobLine("tpl", null, "");
      $("tpl-hint").textContent = e.message;
      if (btn) btn.disabled = false;
    });
  }

  function resetReportTemplate() {
    document.querySelectorAll("#tpl-sections input[data-sec]").forEach(function (cb) { cb.checked = true; });
    $("tpl-period").value = "1h";
    $("tpl-start").value = "";
    $("tpl-end").value = "";
    $("tpl-freq-percore").checked = false;
    $("tpl-freq-norm").checked = false;
    $("tpl-hint").textContent = "已恢复默认：全部章节、按 1 小时为单位、区间取本次测试任务的实际起止";
  }

  function doExport(fmt) {
    var runId = state.tab === "reports" ? state.reportRunId : state.runId;
    if (!runId) { $("exp-hint").textContent = "请先选择运行记录"; return; }
    $("exp-hint").textContent = "已提交 " + fmt.toUpperCase() + " 导出任务，排队执行中…";
    api("/api/v1/runs/" + runId + "/exports", { method: "POST", body: { format: fmt }, timeout: 20000 })
      .then(function () {
        $("exp-hint").textContent = "任务已进入队列，下方显示执行阶段与进度";
        loadExports(runId);
      }).catch(function (e) { $("exp-hint").textContent = e.message; });
  }

  // ------------------------------------------------------------ 事件与操作审计
  // 页面固定只显示最近 10 条（运行事件 + 全局操作审计按时间合并倒序），
  // 其余记录通过“导出审计报告”查看，避免长时间运行后表格无限增长。
  var AUDIT_VISIBLE = 10;

  function loadEvents(runId) {
    runId = runId || state.runId;
    var jobs = [
      api("/api/v1/audit?limit=40").then(function (d) {
        return (d.items || []).map(function (x) {
          return { ts: x.ts, ts_unix: x.ts_unix, source: "操作审计", type: x.action,
                   actor: x.actor || "", detail: x.detail || {}, target: x.object || "" };
        });
      }).catch(function () { return []; })
    ];
    if (runId) {
      jobs.push(api("/api/v1/runs/" + runId + "/events?limit=40").then(function (d) {
        return (d.items || []).map(function (x) {
          return { ts: x.ts, ts_unix: x.ts_unix, source: "运行事件", type: x.event_type,
                   actor: x.actor || "", detail: x.detail || {} };
        });
      }).catch(function () { return []; }));
    }
    Promise.all(jobs).then(function (groups) {
      var rows = [].concat.apply([], groups);
      rows.sort(function (a, b) { return (b.ts_unix || 0) - (a.ts_unix || 0); });
      var tbody = $("ev-table").querySelector("tbody");
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="hint">暂无记录</td></tr>';
        return;
      }
      tbody.innerHTML = rows.slice(0, AUDIT_VISIBLE).map(function (e) {
        var detail = JSON.stringify(e.detail || {});
        if (e.target) detail = e.target + " " + detail;
        if (detail.length > 180) detail = detail.slice(0, 180) + "…";
        return "<tr><td>" + esc(shortTime(e.ts)) + "</td><td>" + esc(e.source) + "</td><td>" +
          esc(e.type) + "</td><td>" + esc(e.actor || "") + '</td><td title="' + esc(detail) + '">' +
          esc(detail) + "</td></tr>";
      }).join("");
      $("ev-hint").textContent = "最近 " + Math.min(AUDIT_VISIBLE, rows.length) + " 条（本次运行事件 + 全局操作审计）";
    }).catch(function () {});
  }

  // 导出审计报告：CSV / XLSX，含全部记录（默认最多 20000 条）
  function exportAudit() {
    var fmt = ($("audit-format").value || "xlsx").toLowerCase();
    var link = document.createElement("a");
    link.href = "/api/v1/audit/export?format=" + encodeURIComponent(fmt) + "&limit=20000";
    link.setAttribute("download", "loadsim_audit." + fmt);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    $("ev-hint").textContent = "审计报告已开始下载（" + fmt.toUpperCase() + "，含全部记录）";
    setTimeout(function () {
      $("ev-hint").textContent = "仅显示最近 10 条（本次运行事件 + 全局操作审计按时间合并）";
    }, 4000);
  }

  function loadReportStats() {
    if (!state.reportRunId) return;
    api("/api/v1/runs/" + state.reportRunId + "/stats").then(function (s) {
      var box = $("report-stats");
      var rows = [
        ["业务单元", s.count || 0],
        ["平均耗时", fmtDur(s.avg_us)],
        ["P95 耗时", fmtDur(s.p95_us)],
        ["吞吐", fmt(s.throughput, 2) + " 个/s"],
        ["成功率", fmt(s.success_rate, 2) + " %"]
      ];
      box.innerHTML = rows.map(function (r) {
        return '<div class="stat"><b>' + esc(r[1]) + "</b><span>" + esc(r[0]) + "</span></div>";
      }).join("");
    }).catch(function () { $("report-stats").innerHTML = ""; });
  }

  function loadReportRun() {
    state.reportRunId = $("report-run").value;
    loadReportStats();
    loadExports(state.reportRunId);
    loadEvents(state.reportRunId);
  }

  function renderRecent() {
    var tbody = $("recent-table").querySelector("tbody");
    var items = state.runs.slice(0, 12);
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="hint">暂无运行记录，请先在“运行控制”中创建。</td></tr>';
      return;
    }
    tbody.innerHTML = items.map(function (r) {
      var actions = '<button class="btn small" data-open="' + r.id + '">查看</button> ';
      if (r.status === "running" || r.status === "paused") {
        actions += '<button class="btn small danger" data-stop="' + r.id + '">停止</button>';
      } else {
        actions += '<button class="btn small danger" data-del="' + r.id + '">删除</button>';
      }
      return "<tr><td>" + esc(r.id) + "</td><td>" + esc(runName(r)) + "</td><td>" + statusBadge(r.status) +
        "</td><td>" + esc(shortTime(r.created_at)) + "</td><td>" + esc(r.note || "") + "</td><td>" + actions + "</td></tr>";
    }).join("");
    tbody.querySelectorAll("[data-open]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.runId = btn.getAttribute("data-open");
        switchTab("control");  // 进入运行控制并按 state.runId 加载详情
      });
    });
    tbody.querySelectorAll("[data-stop]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = btn.getAttribute("data-stop");
        api("/api/v1/runs/" + id + "/stop", { method: "POST" })
          .then(function () { return refreshAll(id); })
          .catch(function (e) { $("quick-hint").textContent = e.message; });
      });
    });
    tbody.querySelectorAll("[data-del]").forEach(function (btn) {
      btn.addEventListener("click", function () { deleteRun(btn.getAttribute("data-del")); });
    });
  }

  // 删除历史测试任务（含其业务单元、采样、对比段与导出记录）
  function deleteRun(id) {
    if (!id) return;
    api("/api/v1/runs/" + id, { method: "DELETE" })
      .then(function () {
        if (state.runId === id) { state.runId = ""; state.run = null; state.tasks = []; }
        if (state.reportRunId === id) { state.reportRunId = ""; }
        $("act-hint").textContent = "已删除测试任务";
        return refreshAll(state.runId);
      }).catch(function (e) { $("act-hint").textContent = e.message; });
  }

  // ------------------------------------------------------------------ 交互
  function switchTab(name) {
    state.tab = name;
    document.querySelectorAll(".tab").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-tab") === name);
    });
    // 运行控制与测试向导合并到同一页面：切换至 control 时同时展示向导内容
    ["overview", "control", "wizard", "reports", "system"].forEach(function (t) {
      var show = (t === name) || (name === "control" && t === "wizard");
      $("page-" + t).classList.toggle("hidden", !show);
    });
    if (name === "overview") {
      loadUtilCurve();
    }
    if (name === "control") {
      loadCaps();
      loadHistory();
      loadRuns(state.runId, true);
      loadChart();
      fillSegRunSelect();
      renderSegRanges();
      fillWizardSources();
    }
    if (name === "reports") {
      if (!state.tplLoaded) { state.tplLoaded = true; loadReportTemplate(); }
      loadReportStats();
      loadExports(state.reportRunId);
      loadEvents(state.reportRunId);
    }
    if (name === "system") { loadSystem(); loadUsers(); }
    if (name === "overview") {
      loadLive();
      loadHistory();
      refreshOverviewCurrent();
      loadUtilCurve();
    }
  }

  function runAction(act, targetId) {
    var id = targetId || state.runId || state.currentRunId;
    if (!id) { $("act-hint").textContent = "请先选择一个测试任务"; return; }
    $("act-hint").textContent = "正在执行…";
    api("/api/v1/runs/" + id + "/" + act, { method: "POST" })
      .then(function () { $("act-hint").textContent = "操作成功"; return refreshAll(id); })
      .catch(function (e) { $("act-hint").textContent = e.message; });
  }

  function changePassword() {
    var oldPwd = $("pwd-old").value, newPwd = $("pwd-new").value, new2 = $("pwd-new2").value;
    if (!oldPwd || !newPwd) { $("pwd-hint").textContent = "请填写原口令与新口令"; return; }
    if (newPwd !== new2) { $("pwd-hint").textContent = "两次输入的新口令不一致"; return; }
    $("pwd-hint").textContent = "正在更新…";
    api("/api/v1/auth/password", { method: "POST", body: { old_password: oldPwd, new_password: newPwd } })
      .then(function () {
        stopTimers();
        $("pwd-old").value = ""; $("pwd-new").value = ""; $("pwd-new2").value = "";
        showLogin("口令已更新，请使用新口令重新登录");
      }).catch(function (e) { $("pwd-hint").textContent = e.message; });
  }

  // ------------------------------------------------------------------ 可视化向导
  function wizSelectedTypes() {
    var out = [];
    document.querySelectorAll("#wz-loadtypes input").forEach(function (cb) {
      if (cb.checked) out.push(cb.getAttribute("data-lt"));
    });
    return out;
  }

  function wizLabel(t) {
    if (state.caps && state.caps.load_types) {
      var found = state.caps.load_types.filter(function (x) { return x.key === t; })[0];
      if (found) return found.label;
    }
    return { compute: "计算", memory: "内存", io: "IO（磁盘）", network: "网络" }[t] || t;
  }

  // 低 / 中 / 高负载档位（与后端 profile.LOAD_TIERS 对应）
  var WIZ_TIERS = [
    { key: "low", label: "低负载", range: "10%~20%" },
    { key: "medium", label: "中负载", range: "20%~50%" },
    { key: "high", label: "高负载", range: "50%~80%" }
  ];

  // 加载速度统一按“整数个/秒”展示与填写
  function wizRound(v) {
    if (v === null || v === undefined || isNaN(v)) return "-";
    return String(Math.max(1, Math.round(Number(v))));
  }

  // 速率输入口径（来自 /api/v1/profiles 的 rate_controls）：
  // 四类业务统一按“业务单元/秒”（整数，步长 1）填写；网络 1 个/秒 = 2000 次 HTTP 请求/秒
  function rateMeta(lt) {
    var list = (state.caps && state.caps.rate_controls) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].key === lt) return list[i];
    }
    // caps 尚未加载时退回 guidance 里的口径，避免网络输入框短暂显示成“个/秒”
    var g = state.guidance;
    if (g && g.rate_scale && g.rate_scale[lt] != null) {
      return {
        unit: (g.rate_input_unit || {})[lt] || "个/秒",
        min: (g.rate_min || {})[lt] || 1,
        step: (g.rate_step || {})[lt] || 1,
        scale: g.rate_scale[lt]
      };
    }
    return { unit: "个/秒", min: 1, step: 1, scale: 1 };
  }

  // unit_rate（个/秒）→ 输入框显示值
  function rateToDisplay(lt, v) {
    var m = rateMeta(lt);
    var x = Number(v) * (m.scale || 1);
    if (isNaN(x)) return "";
    if ((m.step || 1) > 1) {
      x = Math.round(x / m.step) * m.step;
    } else {
      x = Math.round(x);
    }
    return String(Math.max(m.min || 1, x));
  }

  // 输入框显示值 → unit_rate（个/秒）
  function rateFromDisplay(lt, v) {
    var m = rateMeta(lt);
    var n = Number(v);
    if (isNaN(n) || n <= 0) return null;
    var units = n / (m.scale || 1);
    if ((m.scale || 1) > 1) return Math.round(units * 10000) / 10000;
    return Math.max(m.min || 1, Math.round(units));
  }

  // 建议值的展示值（四类业务均为整数个/秒）
  function wizRateText(lt, v) {
    if (v === null || v === undefined || isNaN(v)) return "-";
    var m = rateMeta(lt);
    var x = Number(v) * (m.scale || 1);
    if ((m.step || 1) > 1) x = Math.round(x / m.step) * m.step;
    else x = Math.round(x);
    return String(Math.max(m.min || 1, x));
  }

  // 当前业务类型组合下的建议加载速度（由后端按本机容量与混合 CPU 挤占折算）
  function wizGuideRates(tierKey) {
    var g = state.guidance;
    if (!g || !g.tiers) return null;
    var found = g.tiers.filter(function (x) { return x.key === (tierKey || "medium"); })[0];
    return found ? (found.rates || null) : null;
  }

  function loadGuidance() {
    var types = wizSelectedTypes();
    // 已移除“相对权重”设置：选中的类型按等权参与建议值折算
    var mix = types.map(function (t) { return t + ":1"; }).join(",");
    return api("/api/v1/guidance" + (mix ? "?mix=" + encodeURIComponent(mix) : ""))
      .then(function (g) {
        state.guidance = g;
        renderGuidance();
        // 已有输入框的占位提示同步刷新，但不覆盖用户已填的值
        document.querySelectorAll("#wz-windows input[data-win-rate]").forEach(function (inp) {
          var lt = inp.getAttribute("data-win-rate");
          var mid = wizGuideRates("medium");
          if (mid && mid[lt] != null) inp.placeholder = "建议 " + wizRateText(lt, mid[lt]) + " " + rateMeta(lt).unit;
        });
        return g;
      })
      .catch(function () { return null; });
  }

  function renderGuidance() {
    var box = $("wz-guide");
    if (!box) return;
    var g = state.guidance;
    if (!g || !g.tiers) {
      box.innerHTML = '<p class="hint">正在计算建议参考值…</p>';
      return;
    }
    var types = wizSelectedTypes();
    if (!types.length) types = ["compute", "memory", "io", "network"];
    var head = '<tr><th>档位</th><th>负载区间</th>' +
      types.map(function (lt) { return "<th>" + esc(wizLabel(lt)) + "（" + esc(rateMeta(lt).unit) + "）</th>"; }).join("") +
      "<th>预估 CPU 占用</th></tr>";
    var rows = g.tiers.map(function (tier) {
      var cells = types.map(function (lt) {
        var v = (tier.rates || {})[lt];
        var lo = (tier.min_rates || {})[lt];
        var hi = (tier.max_rates || {})[lt];
        if (v == null) return '<td class="hint">—</td>';
        var load = (tier.cpu_load || {})[lt];
        return "<td><b>" + esc(wizRateText(lt, v)) + "</b>" +
          (lo != null && hi != null ? '<span class="sub">区间 ' + esc(wizRateText(lt, lo)) + " ~ " + esc(wizRateText(lt, hi)) + "</span>" : "") +
          (load != null && lt === "compute"
            ? '<span class="sub">预计 CPU ' + esc(Math.round(load * 100)) + "%</span>" : "") +
          "</td>";
      }).join("");
      return '<tr><td>' + esc(tier.label) + "</td><td>" + esc(tier.range) + "</td>" + cells +
        "<td>" + esc(Math.round((tier.strength || 0) * 100)) + "%（其中其它业务 " +
        esc(Math.round((tier.cpu_from_others || 0) * 100)) + "%）</td></tr>";
    }).join("");
    var notes = (g.notes || []).map(function (n) { return "<li>" + esc(n) + "</li>"; }).join("");
    box.innerHTML = '<div class="table-wrap"><table class="wz-guide-table"><thead>' + head +
      "</thead><tbody>" + rows + "</tbody></table></div>" +
      (notes ? '<ul class="wz-guide-notes">' + notes + "</ul>" : "") +
      '<p class="hint">本机参考：' + esc(g.cores) + " 核 · 磁盘约 " + esc(g.io_cap_mbps) + " MB/s · 网卡约 " +
      esc(g.net_cap_mbps) + " Mbps；单元典型耗时 " +
      ['compute', 'memory', 'io', 'network'].map(function (lt) {
        return esc(wizLabel(lt)) + " " + esc((g.unit_seconds || {})[lt] || "-") + " s";
      }).join(" · ") + "。点各生效时段的档位按钮可一键填入对应建议值。</p>";
  }

  function wizOnTypeToggle(cb) {
    // 业务类型组合变了，建议加载速度要重新折算（内存/IO/网络会挤占计算型的 CPU 预算）
    loadGuidance().then(function () { wizRenderWindows(); });
  }

  // ------------------------------------------------------------------ 多生效时间段
  function wizHmsSec(text) {
    var p = String(text || "00:00").split(":");
    var h = Number(p[0]) || 0, m = Number(p[1]) || 0, s = Number(p[2]) || 0;
    return h * 3600 + m * 60 + s;
  }

  // 生效时间段时长权重：绝对时间段=起止差；循环=每天时长×生效天数/7；立即执行=长期有效
  function wizWindowWeight(w) {
    if ((w.mode || "always") === "always") return null;
    if (w.mode === "absolute") {
      var s = Date.parse(w.start_datetime || ""), e = Date.parse(w.end_datetime || "");
      if (isNaN(s) || isNaN(e) || e <= s) return 0;
      return (e - s) / 1000;
    }
    var sec = wizHmsSec(w.end_time) - wizHmsSec(w.start_time);
    if (sec <= 0) sec += 86400;
    var days = (w.cycle === "weekly") ? ((w.days || []).length || 1) : 7;
    return sec * days / 7;
  }

  function wizAlwaysOnly() {
    return state.wizWindows.length === 1 && ((state.wizWindows[0].mode || "always") === "always");
  }

  function wizRenderWindows() {
    if (!state.wizWindows.length) {
      state.wizWindows = [{ mode: "always", rates: {}, _confirmed: false }];
    }
    var box = $("wz-windows");
    box.innerHTML = state.wizWindows.map(function (w, idx) { return wizWindowCard(idx, w); }).join("");
    box.querySelectorAll(".wz-window").forEach(function (card) {
      var idx = Number(card.getAttribute("data-idx"));
      card.querySelectorAll("input[data-win-mode]").forEach(function (radio) {
        radio.addEventListener("change", function () {
          if (!radio.checked) return;
          wizSyncWindowsFromDom();
          if (radio.value === "always") {
            // “立即执行”为持续运行，不再保留其它生效时间段
            state.wizWindows = [Object.assign({}, state.wizWindows[idx],
              { mode: "always", _confirmed: false })];
          } else {
            state.wizWindows[idx] = Object.assign({}, state.wizWindows[idx],
              { mode: radio.value, _confirmed: false });
          }
          wizRenderWindows();
        });
      });
      var cycleSel = card.querySelector('select[data-win-cycle]');
      if (cycleSel) cycleSel.addEventListener("change", function () {
        state.wizWindows[idx]._confirmed = false;
        wizSyncWindowsFromDom();
        wizRenderWindows();
      });
      card.querySelectorAll("input:not([data-win-mode]),select").forEach(function (inp) {
        inp.addEventListener("input", function () { wizMarkDirty(idx); });
        inp.addEventListener("change", function () { wizMarkDirty(idx); });
      });
    });
    box.querySelectorAll("[data-confirm-win]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var i = Number(btn.getAttribute("data-confirm-win"));
        wizSyncWindowsFromDom();
        if (state.wizWindows[i]) state.wizWindows[i]._confirmed = true;
        wizRenderWindows();
        $("wz-hint").textContent = "已确认生效时间段 " + (i + 1) + " 的配置；如需修改请点击“修改”。";
      });
    });
    box.querySelectorAll("[data-modify-win]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var i = Number(btn.getAttribute("data-modify-win"));
        if (state.wizWindows[i]) state.wizWindows[i]._confirmed = false;
        wizRenderWindows();
        $("wz-hint").textContent = "生效时间段 " + (i + 1) + " 已解锁，可修改后再次确认。";
      });
    });
    box.querySelectorAll("[data-win-tier]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var tier = btn.getAttribute("data-win-tier");
        var card = btn.closest(".wz-window");
        var idx = card ? Number(card.getAttribute("data-idx")) : 0;
        var rates = wizGuideRates(tier);
        if (!rates) { $("wz-hint").textContent = "建议参考值尚未计算完成，请稍候再试"; return; }
        wizSyncWindowsFromDom();
        var types = wizSelectedTypes();
        var use = {};
        Object.keys(rates).forEach(function (lt) {
          if (!types.length || types.indexOf(lt) >= 0) use[lt] = Math.round(rates[lt] * 1000) / 1000;
        });
        if (!state.wizWindows[idx]) return;
        state.wizWindows[idx].rates = use;
        state.wizWindows[idx]._confirmed = false;
        wizRenderWindows();
        var label = (WIZ_TIERS.filter(function (x) { return x.key === tier; })[0] || {}).label || tier;
        $("wz-hint").textContent = "已按「" + label + "」建议值填入生效时间段 " + (idx + 1) + " 的业务单元加载速度。";
      });
    });
    box.querySelectorAll("[data-del-win]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        wizSyncWindowsFromDom();
        var i = Number(btn.getAttribute("data-del-win"));
        if (state.wizWindows.length > 1) state.wizWindows.splice(i, 1);
        wizRenderWindows();
      });
    });

    var addBtn = $("btn-wz-add-window");
    if (addBtn) {
      var blocked = wizAlwaysOnly();
      addBtn.hidden = blocked;
      addBtn.disabled = blocked;
    }
    var hint = $("wz-windows-hint");
    if (hint) {
      hint.textContent = wizAlwaysOnly()
        ? "当前为“立即执行”：持续运行直到手动停止，不提供添加生效时间段；如需按时间段执行，请把调度方式改为“指定起止时间段”或“按日/周循环”。"
        : "可添加任意多个生效时间段：进入任一时间段自动启动，离开后自动停止并释放资源；各时段确认后参数锁定，点“修改”可再次编辑。";
    }
  }

  function wizMarkDirty(idx) {
    if (state.wizWindows[idx]) state.wizWindows[idx]._confirmed = false;
    var card = document.querySelector('#wz-windows .wz-window[data-idx="' + idx + '"]');
    var st = card ? card.querySelector(".wz-confirm-state") : null;
    if (st) { st.textContent = "待确认（按当前值）"; st.className = "wz-confirm-state pending"; }
  }

  // 星期的显示名（值仍用后端约定的 Mon..Sun，界面一律显示中文）
  var DAY_LABEL = { Mon: "周一", Tue: "周二", Wed: "周三", Thu: "周四", Fri: "周五", Sat: "周六", Sun: "周日" };

  function wizWindowCard(idx, w) {
    var mode = w.mode || "always";
    var locked = !!w._confirmed;
    var dis = locked ? " disabled" : "";
    var days = (state.caps && state.caps.days) || ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    var dayChecks = days.map(function (d) {
      var on = (w.days && w.days.indexOf(d) >= 0) ||
        (w.days == null && ["Mon", "Tue", "Wed", "Thu", "Fri"].indexOf(d) >= 0);
      return '<label class="wz-day"><input type="checkbox" value="' + esc(d) + '"' +
        (on ? " checked" : "") + dis + '/>' + esc(DAY_LABEL[d] || d) + "</label>";
    }).join("");
    var head = '<div class="wz-window-head"><span>生效时间段 ' + (idx + 1) + "</span>" +
      '<span class="wz-window-tools">' +
      '<span class="wz-confirm-state ' + (locked ? "ok" : "pending") + '">' +
      (locked ? "已确认（锁定）" : "待确认（按当前值）") + "</span>" +
      (locked
        ? '<button class="btn small" type="button" data-modify-win="' + idx + '">修改</button>'
        : '<button class="btn small primary" type="button" data-confirm-win="' + idx + '">确认</button>') +
      ((state.wizWindows.length > 1 && !locked)
        ? '<button class="btn small danger" type="button" data-del-win="' + idx + '">删除</button>' : "") +
      "</span></div>";
    var radios = '<div class="wz-mode">' +
      '<label class="wz-mode-item"><input type="radio" name="wzmode-' + idx + '" data-win-mode value="always"' +
      (mode === "always" ? " checked" : "") + dis + '/><span>立即执行</span></label>' +
      '<label class="wz-mode-item"><input type="radio" name="wzmode-' + idx + '" data-win-mode value="absolute"' +
      (mode === "absolute" ? " checked" : "") + dis + '/><span>指定起止时间段</span></label>' +
      '<label class="wz-mode-item"><input type="radio" name="wzmode-' + idx + '" data-win-mode value="recurring"' +
      (mode === "recurring" ? " checked" : "") + dis + '/><span>按日 / 周循环</span></label>' +
      "</div>";
    return '<div class="wz-window' + (locked ? " wz-window-locked" : "") + '" data-idx="' + idx + '">' +
      head + radios + '<div class="wz-win-body">' + wizWindowBody(idx, w, dayChecks, locked) + "</div></div>";
  }

  // 业务单元加载速度输入（按当前选中的业务类型逐个给出）+ 低/中/高建议值一键填入
  function wizRateRow(w, locked) {
    var types = wizSelectedTypes();
    if (!types.length) types = ["compute"];
    var dis = locked ? " disabled" : "";
    var mid = wizGuideRates("medium") || {};
    var inputs = types.map(function (lt) {
      var meta = rateMeta(lt);
      var val = (w.rates && w.rates[lt] != null) ? rateToDisplay(lt, w.rates[lt]) : "";
      var ph = (mid[lt] != null) ? "建议 " + wizRateText(lt, mid[lt]) + " " + meta.unit : "必填";
      var unitText = meta.step > 1
        ? meta.unit + "，" + meta.min + " 起，步长 " + meta.step
        : meta.unit + "，整数";
      if (lt === "network") unitText += "（1 个 = 2000 次请求）";
      return '<label class="wz-field">' + esc(wizLabel(lt)) + "加载速度（" + esc(unitText) + "）" +
        '<input type="number" data-win-rate="' + lt + '" min="' + meta.min + '" step="' + meta.step +
        '" inputmode="numeric" placeholder="' + esc(ph) + '" value="' + esc(val) + '"' + dis + "/></label>";
    }).join("");
    var tiers = WIZ_TIERS.map(function (tier) {
      var rates = wizGuideRates(tier.key) || {};
      var title = types.map(function (lt) {
        return wizLabel(lt) + " " + (rates[lt] != null ? wizRateText(lt, rates[lt]) : "-") + " " + rateMeta(lt).unit;
      }).join(" · ");
      return '<button type="button" class="btn small" data-win-tier="' + tier.key + '" title="' +
        esc(title) + '"' + dis + ">填入" + esc(tier.label) + "（" + esc(tier.range) + "）</button>";
    }).join("");
    return '<div class="form-row wz-win-util">' + inputs + "</div>" +
      '<div class="wz-tier-row"><span class="hint">建议参考值：</span>' + tiers + "</div>";
  }

  function wizWindowBody(idx, w, dayChecks, locked) {
    var mode = w.mode || "always";
    var dis = locked ? " disabled" : "";
    var utilRow = wizRateRow(w, locked) +
      (mode === "always" ? "" :
        '<div class="form-row wz-win-util">' +
        '<label class="wz-field">切换平滑过渡(秒)<input type="number" data-win-f="transition_sec" min="0" max="600" step="5" value="' +
        esc(w.transition_sec != null ? w.transition_sec : 30) + '"' + dis + "/></label></div>");
    if (mode === "always") {
      return '<p class="hint">立即执行：创建后持续运行，直到手动停止；按本时段填写的加载速度注入。</p>' + utilRow;
    }
    if (mode === "absolute") {
      return '<div class="form-row">' +
        '<label class="wz-field">开始时间<input type="datetime-local" data-win-f="start_datetime" step="60" value="' +
        esc(w.start_datetime || "") + '"' + dis + "/></label>" +
        '<label class="wz-field">结束时间<input type="datetime-local" data-win-f="end_datetime" step="60" value="' +
        esc(w.end_datetime || "") + '"' + dis + "/></label>" +
        "</div>" + utilRow +
        '<p class="hint">该时段到达开始时间自动启动、到达结束时间自动停止并释放测试资源。</p>';
    }
    var cycle = w.cycle || "daily";
    return '<div class="form-row"><select data-win-cycle="' + idx + '"' + dis + ">" +
      '<option value="daily"' + (cycle === "daily" ? " selected" : "") + ">每日循环</option>" +
      '<option value="weekly"' + (cycle === "weekly" ? " selected" : "") + ">每周循环</option>" +
      "</select></div>" +
      '<div class="wz-days' + (cycle === "weekly" ? "" : " hidden") + '"><span class="wz-days-label">选择星期：</span><span>' +
      dayChecks + "</span></div>" +
      '<div class="form-row">' +
      '<label class="wz-field">每日开始<input type="time" data-win-f="start_time" value="' +
      esc(w.start_time || "09:00") + '"' + dis + "/></label>" +
      '<label class="wz-field">每日结束<input type="time" data-win-f="end_time" value="' +
      esc(w.end_time || "18:00") + '"' + dis + "/></label>" +
      "</div>" + utilRow +
      '<p class="hint">每次进入生效窗口自动启动，离开窗口自动停止并释放资源。</p>';
  }

  function wizSyncWindowsFromDom() {
    var cards = document.querySelectorAll("#wz-windows .wz-window");
    if (!cards.length) return;
    var arr = [];
    cards.forEach(function (card, i) {
      var prev = state.wizWindows[i] || {};
      var q = function (sel) { return card.querySelector(sel); };
      var checked = card.querySelector("input[data-win-mode]:checked");
      var mode = checked ? checked.value : "always";
      var w = { mode: mode, _confirmed: !!prev._confirmed };
      var rates = {};
      card.querySelectorAll("input[data-win-rate]").forEach(function (inp) {
        var lt = inp.getAttribute("data-win-rate");
        var text = String(inp.value).trim();
        if (text === "") return;
        var v = rateFromDisplay(lt, text);
        if (v != null && v > 0) rates[lt] = v;
      });
      if (Object.keys(rates).length) w.rates = rates;
      var trInp = q('input[data-win-f="transition_sec"]');
      if (trInp && String(trInp.value).trim() !== "") {
        var tv = Number(trInp.value);
        if (!isNaN(tv)) w.transition_sec = Math.max(0, Math.min(600, Math.round(tv)));
      }
      if (mode === "absolute") {
        var sd = q('input[data-win-f="start_datetime"]'); if (sd) w.start_datetime = sd.value;
        var ed = q('input[data-win-f="end_datetime"]'); if (ed) w.end_datetime = ed.value;
      } else if (mode === "recurring") {
        var cyc = q("select[data-win-cycle]"); w.cycle = cyc ? cyc.value : "daily";
        if (w.cycle === "weekly") {
          var days = [];
          card.querySelectorAll(".wz-days input:checked").forEach(function (c) { days.push(c.value); });
          w.days = days;
        }
        var st = q('input[data-win-f="start_time"]'); if (st) w.start_time = st.value;
        var et = q('input[data-win-f="end_time"]'); if (et) w.end_time = et.value;
      }
      arr.push(w);
    });
    state.wizWindows = arr;
  }

  function wizardBuildSchedule() {
    wizSyncWindowsFromDom();
    var windows = state.wizWindows.map(function (w) {
      var mode = w.mode || "always";
      var s = { mode: mode };
      if (w.rates && Object.keys(w.rates).length) {
        // 四类业务统一按整数个/秒下发（网络 1 个 = 2000 次请求）
        var rr = {};
        Object.keys(w.rates).forEach(function (lt) {
          var n = Number(w.rates[lt]) || 0;
          var v = rateMeta(lt).scale > 1 ? Math.round(n * 10000) / 10000 : Math.round(n);
          if (v > 0) rr[lt] = v;
        });
        if (Object.keys(rr).length) s.unit_rates = rr;
      }
      if (mode !== "always" && w.transition_sec != null) s.transition_sec = w.transition_sec;
      if (mode === "absolute") {
        s.start_datetime = w.start_datetime || "";
        s.end_datetime = w.end_datetime || "";
      } else if (mode === "recurring") {
        var cycle = w.cycle || "daily";
        s.cycle = cycle;
        if (cycle === "weekly") s.days = w.days || [];
        s.start_time = w.start_time || "09:00";
        s.end_time = w.end_time || "18:00";
        s.cross_midnight = s.end_time <= s.start_time;
      }
      return s;
    });
    if (!windows.length) windows = [{ mode: "always", unit_rates: wizGuideRates("medium") || {} }];
    return { windows: windows };
  }

  function loadCaps() {
    api("/api/v1/profiles").then(function (caps) {
      state.caps = caps;
      wizRenderWindows();
      fillWizardSources();
      loadGuidance().then(function () { wizRenderWindows(); });
    }).catch(function () {});
  }

  function wizAddWindow() {
    wizSyncWindowsFromDom();
    if (wizAlwaysOnly()) {
      $("wz-hint").textContent = "“立即执行”模式下不提供添加生效时间段，请先改为“指定起止时间段”或“按日/周循环”。";
      return;
    }
    var last = state.wizWindows[state.wizWindows.length - 1] || {};
    var rates = last.rates ? JSON.parse(JSON.stringify(last.rates)) : (wizGuideRates("medium") || {});
    state.wizWindows.push({
      mode: "absolute",
      rates: rates,
      transition_sec: 30,
      _confirmed: false
    });
    wizRenderWindows();
  }

  // ------------------------------------------------------------------ 任务来源（新建 / 复制 / 覆盖）
  function fillWizardSources() {
    var mode = $("wz-source-mode").value;
    state.wizSource = mode;
    var wrap = $("wz-source-wrap"), sel = $("wz-source-target");
    if (mode === "new") {
      wrap.hidden = true;
      sel.innerHTML = '<option value="">（请选择）</option>';
      $("wz-source-hint").textContent = "默认新建任务：只生成配置并加入测试任务库，需在“运行实例”中选择并点击“启动”才会执行。";
      return;
    }
    wrap.hidden = false;
    var items = [];
    (state.saved || []).forEach(function (s) {
      items.push({ v: "scenario:" + s.id, t: (s.name || s.id) + "（场景库）" });
    });
    (state.runs || []).slice(0, 10).forEach(function (r) {
      items.push({ v: "run:" + r.id, t: (r.name || r.scenario_id || r.id) + "（历史任务）" });
    });
    sel.innerHTML = items.length ? items.map(function (it) {
      return '<option value="' + esc(it.v) + '">' + esc(it.t) + "</option>";
    }).join("") : '<option value="">（暂无可选任务）</option>';
    $("wz-source-hint").textContent = mode === "overwrite"
      ? "覆盖模式会更新所选场景库场景的配置，并按其生成新的测试任务（不会自动启动）。"
      : "复制模式会载入所选任务的全部配置，修改后另存为新任务（不会自动启动）。";
  }

  function isoToLocalInput(iso) {
    if (!iso) return "";
    var t = Date.parse(iso);
    if (isNaN(t)) return "";
    var d = new Date(t), p = function (n) { return ("0" + n).slice(-2); };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      "T" + p(d.getHours()) + ":" + p(d.getMinutes());
  }

  function wizApplyConfig(cfg, mode) {
    cfg = cfg || {};
    var baseName = cfg.name || "可视化配置测试";
    $("wz-name").value = mode === "copy" ? (baseName + "（副本）") : baseName;
    $("wz-note").value = cfg.note || "";
    var types = {};
    (cfg.tasks || []).forEach(function (t) { types[t.type] = 1; });
    document.querySelectorAll("#wz-loadtypes input").forEach(function (cb) {
      cb.checked = !!types[cb.getAttribute("data-lt")];
    });
    var wins = (cfg.schedule && cfg.schedule.windows) || [];
    // 旧配置只有“设备平均利用率”，没有窗口级速率：按各类型任务的目标速率折算回速率
    var baseRates = {};
    (cfg.tasks || []).forEach(function (task) {
      var rate = (task.target || {}).unit_rate;
      if (rate != null && task.type) baseRates[task.type] = Number(rate);
    });
    var baseUtil = (cfg.utilization != null) ? Number(cfg.utilization) : 0;
    state.wizWindows = wins.map(function (w) {
      var m = w.mode === "recurring_weekly" ? "recurring" : (w.mode || "always");
      var rates = {};
      if (w.unit_rates) {
        Object.keys(w.unit_rates).forEach(function (k) { rates[k] = Number(w.unit_rates[k]); });
      } else if (baseUtil > 0 && w.utilization != null) {
        var scale = Number(w.utilization) / baseUtil;
        Object.keys(baseRates).forEach(function (k) {
          rates[k] = rateMeta(k).scale > 1
            ? Math.max(0.1, Math.round(baseRates[k] * scale * 1000) / 1000)
            : Math.max(1, Math.round(baseRates[k] * scale));
        });
      } else {
        Object.keys(baseRates).forEach(function (k) {
          rates[k] = rateMeta(k).scale > 1
            ? Math.max(0.1, Math.round(baseRates[k] * 1000) / 1000)
            : Math.max(1, Math.round(baseRates[k]));
        });
      }
      var out = {
        mode: m,
        rates: rates,
        transition_sec: w.transition_sec,
        _confirmed: true
      };
      if (m === "absolute") {
        out.start_datetime = isoToLocalInput(w.start_datetime);
        out.end_datetime = isoToLocalInput(w.end_datetime);
      } else if (m === "recurring") {
        var days = w.days || [];
        out.cycle = days.length >= 7 ? "daily" : "weekly";
        out.days = days;
        out.start_time = (w.start_time || "09:00:00").slice(0, 5);
        out.end_time = (w.end_time || "18:00:00").slice(0, 5);
      }
      return out;
    });
    if (!state.wizWindows.length) {
      state.wizWindows = [{ mode: "always", rates: baseRates, _confirmed: true }];
    }
    wizRenderWindows();
    state.wizSourceId = cfg.scenario_id || "";
    $("wz-source-hint").textContent = "已载入「" + baseName + "」，可修改各项后点击“创建”（只生成任务，不启动）。";
  }

  function wizLoadSource() {
    var val = $("wz-source-target").value;
    if (!val) return;
    var mode = $("wz-source-mode").value;
    $("wz-source-hint").textContent = "正在载入配置…";
    var req;
    if (val.indexOf("scenario:") === 0) {
      req = api("/api/v1/scenarios/" + val.slice("scenario:".length));
    } else {
      req = api("/api/v1/runs/" + val.slice("run:".length) + "/config").then(function (d) {
        return d.scenario || {};
      });
    }
    req.then(function (cfg) { wizApplyConfig(cfg, mode); })
      .catch(function (e) { $("wz-source-hint").textContent = e.message; });
  }

  function wizScenarioId(name) {
    var slug = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32);
    return "wiz-" + (slug || "task") + "-" + Date.now().toString(36);
  }

  function wizardBuildProfile() {
    var types = wizSelectedTypes();
    if (!types.length) throw new Error("请至少选择一个业务类型");
    var mix = {};
    types.forEach(function (t) { mix[t] = 1; });
    wizSyncWindowsFromDom();
    state.wizWindows.forEach(function (w, i) {
      if (!w.rates || !Object.keys(w.rates).length) {
        throw new Error("生效时间段 " + (i + 1) + " 请至少填写一种业务加载速度（四类业务均为业务单元个/秒，网络 1 个 = 2000 次请求）");
      }
    });
    var name = $("wz-name").value.trim() || "可视化配置测试";
    var mode = $("wz-source-mode").value;
    var sid = (mode === "overwrite" && state.wizSourceId) ? state.wizSourceId : wizScenarioId(name);
    return {
      scenario_id: sid,
      name: name,
      note: $("wz-note").value.trim(),
      // 直接按“每秒业务单元数”注入，不再用设备平均利用率折算
      rate_mode: "unit_rate",
      mix: mix,
      schedule: wizardBuildSchedule()
    };
  }

  function renderWizardPreview(res) {
    var box = $("wz-preview");
    box.classList.remove("hidden");
    var comp = res.computation || [];
    $("wz-computation").innerHTML = comp.length
      ? comp.map(function (c) {
          return '<div class="wz-comp-item"><b>' + esc(c.label) + "</b>：" + esc(c.detail || "") + "</div>";
        }).join("")
      : '<p class="hint">（未生成任何负载任务，请检查业务类型选择）</p>';
    var wins = res.schedule_windows || [];
    var html = "<h4>各生效时间段的测试配置</h4>";
    if (!wins.length) {
      html += '<p class="hint">（未配置生效时间段）</p>';
    } else {
      wins.forEach(function (w) {
        var rateText = "";
        if (w.unit_rates) {
          rateText = " · " + Object.keys(w.unit_rates).map(function (k) {
            return wizLabel(k) + " " + wizRateText(k, w.unit_rates[k]) + " " + rateMeta(k).unit;
          }).join(" · ");
        } else if (w.utilization != null) {
          rateText = " · 设备利用率 " + w.utilization + "%";
        }
        html += '<div class="wz-win-preview">' +
          '<div class="wz-win-preview-head">时间段 ' + esc(w.index) + "：" + esc(w.description) +
          esc(rateText) +
          (w.transition_sec ? " · 平滑过渡 " + esc(w.transition_sec) + " 秒" : "") + "</div>" +
          '<table class="wz-win-table"><thead><tr><th>任务</th><th>类型</th><th>该时段目标值</th></tr></thead><tbody>' +
          (w.tasks && w.tasks.length ? w.tasks.map(function (t) {
            return "<tr><td>" + esc(t.task_id) + "</td><td>" + esc(wizLabel(t.type)) + "</td><td>" +
              esc(t.label) + " " + esc(t.value) + " " + esc(t.unit) + "</td></tr>";
          }).join("") : '<tr><td colspan="3" class="hint">无任务</td></tr>') +
          "</tbody></table></div>";
      });
      html += '<p class="hint">各时段按上面填写的业务单元加载速度（个/秒）注入，切换时段时按“平滑过渡”秒数渐变，' +
        "不会出现负载突跳。计算型建议值已扣除内存 / IO / 网络业务占用的 CPU。</p>";
    }
    $("wz-windows-preview").innerHTML = html;
    var warns = res.warnings || [];
    var errs = res.errors || [];
    var wBox = $("wz-warnings"), eBox = $("wz-errors");
    if (warns.length) { wBox.classList.remove("hidden"); wBox.innerHTML = warns.map(esc).join("<br>"); }
    else { wBox.classList.add("hidden"); }
    if (errs.length) { eBox.classList.remove("hidden"); eBox.innerHTML = errs.map(esc).join("<br>"); }
    else { eBox.classList.add("hidden"); }
  }

  function wizardPreview() {
    var p;
    try { p = wizardBuildProfile(); }
    catch (e) { $("wz-hint").textContent = e.message; return; }
    $("wz-hint").textContent = "正在生成预览…";
    api("/api/v1/profiles", { method: "POST", body: p }).then(function (res) {
      state.lastProfile = p;
      renderWizardPreview(res);
      $("wz-hint").textContent = res.errors && res.errors.length
        ? "配置存在以下问题，请修改后再创建："
        : "配置校验通过。点击“创建”只会生成测试任务并加入测试任务库，不会启动。";
    }).catch(function (e) { $("wz-hint").textContent = e.message; });
  }

  // 第 2 / 3 / 4 步恢复默认显示状态（保留第 1 步已填写的名称与备注）
  function wizResetSteps() {
    state.wizSourceId = "";
    document.querySelectorAll("#wz-loadtypes input").forEach(function (cb) { cb.checked = false; });
    state.wizWindows = [{ mode: "always", rates: wizGuideRates("medium") || {}, _confirmed: false }];
    wizRenderWindows();
    if (state.caps) { renderGuidance(); }
    var pv = $("wz-preview"); if (pv) pv.classList.add("hidden");
    ["wz-computation", "wz-windows-preview"].forEach(function (id) {
      var el = $(id); if (el) el.innerHTML = "";
    });
    ["wz-warnings", "wz-errors"].forEach(function (id) {
      var el = $(id); if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
    });
    $("wz-hint").textContent = "";
  }

  function wizReset() {
    state.wizWindows = [{ mode: "always", rates: wizGuideRates("medium") || {}, _confirmed: false }];
    state.wizSourceId = "";
    $("wz-name").value = "";
    $("wz-note").value = "";
    document.querySelectorAll("#wz-loadtypes input").forEach(function (cb) { cb.checked = false; });
    $("wz-source-mode").value = "new";
    fillWizardSources();
    var pv = $("wz-preview"); if (pv) pv.classList.add("hidden");
    var wp = $("wz-windows-preview"); if (wp) wp.innerHTML = "";
    var cp = $("wz-computation"); if (cp) cp.innerHTML = "";
    ["wz-warnings", "wz-errors"].forEach(function (id) {
      var el = $(id); if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
    });
    wizRenderWindows();
  }

  function wizardCreate() {
    var p;
    try { p = wizardBuildProfile(); }
    catch (e) { $("wz-hint").textContent = e.message; return; }
    var mode = $("wz-source-mode").value;
    $("wz-hint").textContent = mode === "overwrite" ? "正在覆盖场景并生成测试任务…" : "正在生成测试任务…";
    var done = function (run, prefix) {
      $("wz-hint").textContent = prefix + runName(run) +
        "：已加入测试任务库（未启动）。在“运行实例”中选中它并点击“启动”才会执行。";
      wizReset();
      return refreshAll(run.run_id);
    };
    if (mode === "overwrite") {
      var sid = p.scenario_id;
      api("/api/v1/profiles", { method: "POST", body: p }).then(function (res) {
        if (res.errors && res.errors.length) throw new Error(res.errors.join("；"));
        var sc = res.scenario;
        sc.scenario_id = sid;
        return api("/api/v1/scenarios/" + sid, { method: "PUT", body: sc });
      }).then(function () {
        return api("/api/v1/runs", { method: "POST", body: { scenario_id: sid, note: p.note, auto_start: false } });
      }).then(function (run) { return done(run, "已覆盖场景并生成测试任务 "); })
        .catch(function (e) { $("wz-hint").textContent = e.message; });
      return;
    }
    api("/api/v1/runs", { method: "POST", body: { profile: p, note: p.note, auto_start: false } })
      .then(function (run) { return done(run, "已生成测试任务 "); })
      .catch(function (e) { $("wz-hint").textContent = e.message; });
  }

  function wizardStart() {
    var id = $("run-select").value || state.runId;
    if (!id) { $("wz-hint").textContent = "请先点击“创建”生成测试任务，或在“运行实例”中选择要启动的任务"; return; }
    $("wz-hint").textContent = "正在启动测试任务…";
    api("/api/v1/runs/" + id + "/start", { method: "POST" })
      .then(function (run) {
        $("wz-hint").textContent = "已启动：" + runName(run) + "（状态：" + statusLabel(run.status) + "）";
        return refreshAll(id);
      }).catch(function (e) { $("wz-hint").textContent = e.message; });
  }

  // ------------------------------------------------------------------ 用户管理
  function loadUsers() {
    var panel = $("panel-users");
    if (state.role !== "admin") { panel.classList.add("hidden"); return; }
    panel.classList.remove("hidden");
    api("/api/v1/users").then(function (d) {
      var tbody = $("usr-table").querySelector("tbody");
      var items = d.items || [];
      if (!items.length) { tbody.innerHTML = '<tr><td colspan="3" class="hint">当前仅有内置管理员账号</td></tr>'; return; }
      tbody.innerHTML = items.map(function (u) {
        var roleLabel = { admin: "管理员", operator: "操作员", viewer: "只读" }[u.role] || u.role;
        var actions = '<button class="btn small" data-usr-reset="' + esc(u.username) + '">重置口令</button> ';
        actions += '<button class="btn small danger" data-usr-del="' + esc(u.username) + '">删除</button>';
        return "<tr><td>" + esc(u.username) + "</td><td>" + roleLabel + "</td><td>" + actions + "</td></tr>";
      }).join("");
      tbody.querySelectorAll("[data-usr-reset]").forEach(function (btn) {
        btn.addEventListener("click", function () { resetUser(btn.getAttribute("data-usr-reset")); });
      });
      tbody.querySelectorAll("[data-usr-del]").forEach(function (btn) {
        btn.addEventListener("click", function () { removeUser(btn.getAttribute("data-usr-del")); });
      });
    }).catch(function (e) { $("usr-hint").textContent = e.message; });
  }

  function addUser() {
    var name = $("usr-name").value.trim();
    var pass = $("usr-pass").value;
    var role = $("usr-role").value;
    if (!name || !pass) { $("usr-hint").textContent = "请填写用户名与口令"; return; }
    $("usr-hint").textContent = "正在添加…";
    api("/api/v1/users", { method: "POST", body: { username: name, password: pass, role: role } })
      .then(function () {
        $("usr-name").value = ""; $("usr-pass").value = "";
        $("usr-hint").textContent = "已添加用户：" + name;
        loadUsers();
      }).catch(function (e) { $("usr-hint").textContent = e.message; });
  }

  function removeUser(name) {
    api("/api/v1/users/" + encodeURIComponent(name), { method: "DELETE" })
      .then(function () { $("usr-hint").textContent = "已删除用户：" + name; loadUsers(); })
      .catch(function (e) { $("usr-hint").textContent = e.message; });
  }

  function resetUser(name) {
    api("/api/v1/users/reset/" + encodeURIComponent(name), { method: "POST" })
      .then(function (d) {
        $("usr-hint").textContent = "用户 " + d.username + " 的新口令：" + d.password + "（仅显示一次，请妥善转交）";
        loadUsers();
      }).catch(function (e) { $("usr-hint").textContent = e.message; });
  }

  // ------------------------------------------------------------------ 定时
  function startTimers() {
    stopTimers();
    state.timers.push(setInterval(tickClock, 1000));
    state.timers.push(setInterval(function () {
      if (document.hidden) return;
      if (state.tab === "overview") {
        loadLive();
        refreshOverviewCurrent();
      }
    }, 3000));
    state.timers.push(setInterval(function () {
      if (document.hidden) return;
      // 保留当前选择，避免周期刷新把运行实例的选择框“跳回”活跃实例
      loadRuns(state.runId, false);
    }, 15000));
    state.timers.push(setInterval(function () {
      if (document.hidden || state.tab !== "control") return;
      if (!state.runId) return;
      loadRunDetail(false);
    }, 5000));
  }

  function stopTimers() {
    state.timers.forEach(function (t) { clearInterval(t); });
    state.timers = [];
  }

  // ------------------------------------------------------------------ 绑定
  function bind() {
    $("login-form").addEventListener("submit", doLogin);
    $("btn-logout").addEventListener("click", doLogout);

    document.querySelectorAll(".tab").forEach(function (b) {
      b.addEventListener("click", function () { switchTab(b.getAttribute("data-tab")); });
    });

    $("btn-refresh").addEventListener("click", function () { refreshAll(state.runId); });
    $("btn-run-delete").addEventListener("click", function () { deleteRun(state.runId); });
    $("btn-run-config").addEventListener("click", showRunConfig);
    $("cfg-modal-close").addEventListener("click", closeModal);
    $("cfg-modal").addEventListener("click", function (e) {
      if (e.target === $("cfg-modal")) closeModal();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") closeModal();
    });
    $("btn-report-docx").addEventListener("click", generateReport);
    if ($("btn-tpl-save")) $("btn-tpl-save").addEventListener("click", saveReportTemplate);
    if ($("btn-tpl-reset")) $("btn-tpl-reset").addEventListener("click", resetReportTemplate);
    if ($("btn-tpl-block-add")) {
      $("btn-tpl-block-add").addEventListener("click", function () {
        var box = $("tpl-blocks");
        if (!box) return;
        if (box.querySelectorAll(".tpl-block").length >= 8) {
          if ($("tpl-extra-hint")) $("tpl-extra-hint").textContent = "自定义文本块最多 8 条";
          return;
        }
        box.appendChild(tplBlockRow({ after: "end", title: "", body: "" }));
      });
    }
    $("btn-tpl-default").addEventListener("click", resetReportTemplate);
    $("btn-audit-export").addEventListener("click", exportAudit);
    bindChartHover();
    bindPager("res", function () { resHover = -1; loadUtilCurve(); });
    bindPager("chart", function () {
      chartHover = -1;
      chartHoverT = null;
      loadChart();
    });
    $("run-select").addEventListener("change", function (e) {
      state.runId = e.target.value;
      state.chartBack = 0;
      state.chartAnchor = null;
      clearChartCache();
      loadRunDetail(true);
    });
    $("report-run").addEventListener("change", loadReportRun);
    $("btn-report-refresh").addEventListener("click", loadReportRun);
    $("task-select").addEventListener("change", loadChart);
    $("res-select").addEventListener("change", function () {
      refreshMetricOptions();
      chartHover = -1;
      chartHoverT = null;
      loadChart();
    });
    $("metric-select").addEventListener("change", function () {
      refreshMetricOptions();
      chartHover = -1;
      chartHoverT = null;
      loadChart();
    });
    if ($("freq-view")) {
      $("freq-view").addEventListener("change", function () {
        state.freqView = $("freq-view").value || "avg";
        chartHover = -1;
        chartHoverT = null;
        loadChart();
      });
    }
    $("res-pick").addEventListener("change", function (e) {
      state.resPick = e.target.value || "all";
      resHover = -1;
      drawUtilCurve(-1);
    });
    bindRangeButtons("m-range", function (range) {
      if (range === "custom") { openCustomRange("m"); return; }
      state.histRange = range;
      loadHistory(range);
    });
    // 单位时间完成单元数量：5 分钟 / 1 小时 / 12 小时 / 24 小时 / 1 周 / 自定义
    bindRangeButtons("uc-range", function (range) {
      var box = $("uc-custom-box");
      if (range === "custom") {
        if (box) box.classList.remove("hidden");
        var now = Math.floor(Date.now() / 60000) * 60;
        if (!state.ucCustom) state.ucCustom = { start: now - 86400, end: now };
        if ($("uc-hist-start")) $("uc-hist-start").value = isoLocal(state.ucCustom.start);
        if ($("uc-hist-end")) $("uc-hist-end").value = isoLocal(state.ucCustom.end);
        if ($("uc-hint")) $("uc-hint").textContent = "选择起止时间后点“应用”，统计该时段内完成的单元数";
        return;
      }
      if (box) box.classList.add("hidden");
      state.ucCustom = null;
      loadUnitCounts(range);
    });
    if ($("uc-hist-apply")) {
      $("uc-hist-apply").addEventListener("click", function () {
        var sv = $("uc-hist-start") ? $("uc-hist-start").value : "";
        var ev2 = $("uc-hist-end") ? $("uc-hist-end").value : "";
        var sTs = Date.parse(sv) / 1000, eTs = Date.parse(ev2) / 1000;
        if (!(sTs > 0) || !(eTs > 0) || sTs >= eTs) {
          if ($("uc-hint")) $("uc-hint").textContent = "自定义时段无效：结束时间须晚于开始时间（精确到分钟）";
          return;
        }
        state.ucCustom = { start: sTs, end: eTs };
        loadUnitCounts("custom", sTs, eTs);
      });
    }
    if ($("uc-hist-clear")) {
      $("uc-hist-clear").addEventListener("click", function () {
        state.ucCustom = null;
        if ($("uc-custom-box")) $("uc-custom-box").classList.add("hidden");
        var box = $("uc-range");
        if (box) {
          box.querySelectorAll("button[data-range]").forEach(function (b) {
            b.classList.toggle("active", b.getAttribute("data-range") === "1h");
          });
        }
        loadUnitCounts("1h");
      });
    }
    if ($("btn-seg-cancel")) {
      $("btn-seg-cancel").addEventListener("click", function () {
        var id = state.segJobId;
        if (!id) return;
        api("/api/v1/jobs/" + id + "/stop", { method: "POST" }).then(function (j) {
          $("seg-hint").textContent = "已请求停止：" + (j.stage || "");
        }).catch(function (e) { $("seg-hint").textContent = e.message; });
      });
    }
    if ($("exp-table")) {
      $("exp-table").addEventListener("click", function (ev) {
        var target = ev.target;
        while (target && target !== this && !(target.getAttribute && target.getAttribute("data-exp-act"))) {
          target = target.parentNode;
        }
        if (!target || target === this) return;
        exportAction(target.getAttribute("data-exp-id"), target.getAttribute("data-exp-act"));
      });
    }
    bindRangeButtons("res-range", function (range) {
      state.resRange = range;
      state.resBack = 0;          // 换粒度后回到"最新一个周期"
      state.resAnchor = null;
      resHover = -1;
      loadUtilCurve();
    });
    bindRangeButtons("chart-range", function (range) {
      state.chartRange = range;
      state.chartBack = 0;
      state.chartAnchor = null;
      chartHover = -1;
      chartHoverT = null;
      loadChart();
    });

    // 自定义时段统计：选中“自定义”后弹出起止时间选择器（datetime-local，精确到分钟），
    // 前端把时间折算成整分钟 unix 时间戳传给后端，点“应用”才真正统计。
    function isoLocal(ts) {
      var d = new Date(Number(ts) * 1000);
      function p2(v) { return ("0" + v).slice(-2); }
      return d.getFullYear() + "-" + p2(d.getMonth() + 1) + "-" + p2(d.getDate()) +
        "T" + p2(d.getHours()) + ":" + p2(d.getMinutes());
    }
    function openCustomRange(which) {
      ["m", "avg"].forEach(function (p) {
        var box = $("" + p + "-custom-box");
        if (box) box.classList.toggle("hidden", p !== which);
        var rg = $("" + p + "-range");
        if (rg) rg.querySelectorAll("button[data-range]").forEach(function (b) {
          b.classList.toggle("active", b.getAttribute("data-range") === "custom");
        });
      });
      if (!state.histCustom) {
        var now = Math.floor(Date.now() / 1000 / 60) * 60;
        state.histCustom = { start: now - 3600, end: now };
      }
      var sEl = $("" + which + "-hist-start"), eEl = $("" + which + "-hist-end");
      if (sEl && eEl) { sEl.value = isoLocal(state.histCustom.start); eEl.value = isoLocal(state.histCustom.end); }
    }
    function applyCustomRange(which) {
      var sEl = $("" + which + "-hist-start"), eEl = $("" + which + "-hist-end");
      if (!sEl || !eEl || !sEl.value || !eEl.value) return;
      var s = Date.parse(sEl.value) / 1000, e = Date.parse(eEl.value) / 1000;
      if (!(s > 0) || !(e > 0) || s >= e) {
        var mh = $("m-range-hint");
        if (mh) mh.textContent = "自定义时段的起止时间无效（止须晚于起，精确到分钟）";
        return;
      }
      state.histRange = "custom";
      state.histCustom = { start: s, end: e };
      ["m", "avg"].forEach(function (p) {
        var rg = $("" + p + "-range");
        if (rg) rg.querySelectorAll("button[data-range]").forEach(function (b) {
          b.classList.toggle("active", b.getAttribute("data-range") === "custom");
        });
      });
      loadHistory("custom", s, e);
    }
    function clearCustomRange() {
      state.histRange = "1h";
      state.histCustom = null;
      ["m", "avg"].forEach(function (p) {
        var box = $("" + p + "-custom-box");
        if (box) box.classList.add("hidden");
        var rg = $("" + p + "-range");
        if (rg) rg.querySelectorAll("button[data-range]").forEach(function (b) {
          b.classList.toggle("active", b.getAttribute("data-range") === "1h");
        });
      });
      loadHistory("1h");
    }
    ["m", "avg"].forEach(function (p) {
      var ap2 = $("" + p + "-hist-apply");
      if (ap2) ap2.addEventListener("click", function () { applyCustomRange(p); });
      var cl = $("" + p + "-hist-clear");
      if (cl) cl.addEventListener("click", clearCustomRange);
    });

    $("btn-seg-add").addEventListener("click", addSegRange);
    $("btn-seg-compare").addEventListener("click", compareRanges);
    if ($("seg-run")) {
      $("seg-run").addEventListener("change", function (e) {
        state.segRunId = e.target.value;
        var body = $("seg-table").querySelector("tbody");
        if (body) body.innerHTML = "";
        renderSegRunMeta();
        prefillSegRanges();
        renderSegRanges();
        $("seg-hint").textContent = "已选择「" + runName(segRunInfo()) +
          "」，时间段需落在其运行时段内；点“开始对比”查看结果。";
      });
    }
    $("btn-goto-control").addEventListener("click", function () { switchTab("control"); });
    $("btn-quick-start").addEventListener("click", quickStart);
    $("btn-change-pwd").addEventListener("click", changePassword);

    document.querySelectorAll("#wz-loadtypes input").forEach(function (cb) {
      cb.addEventListener("change", function () { wizOnTypeToggle(cb); });
    });
    $("wz-source-mode").addEventListener("change", function (e) {
      fillWizardSources();
      if (e.target.value === "new") {
        // 切回“新建测试任务”：第 2/3/4 步回到默认显示状态，避免沿用上一个任务的业务类型与时段
        wizResetSteps();
        $("wz-source-hint").textContent =
          "已切回新建测试任务：业务类型、加载速度与生效时段均恢复为默认值，请重新选择配置。";
      }
    });
    $("wz-source-target").addEventListener("change", wizLoadSource);
    $("btn-wz-add-window").addEventListener("click", wizAddWindow);
    $("btn-wz-preview").addEventListener("click", wizardPreview);
    $("btn-wz-create").addEventListener("click", wizardCreate);
    $("btn-wz-start").addEventListener("click", wizardStart);
    $("btn-usr-add").addEventListener("click", addUser);

    // 运行实例动作按钮：作用于当前选中的测试任务
    document.querySelectorAll("#page-control [data-act]").forEach(function (btn) {
      btn.addEventListener("click", function () { runAction(btn.getAttribute("data-act"), state.runId); });
    });
    // 概览“当前运行”快捷按钮：作用于当前活跃实例
    document.querySelectorAll("#quick-actions [data-act]").forEach(function (btn) {
      btn.addEventListener("click", function () { runAction(btn.getAttribute("data-act"), state.currentRunId); });
    });
    document.querySelectorAll("[data-exp]").forEach(function (btn) {
      btn.addEventListener("click", function () { doExport(btn.getAttribute("data-exp")); });
    });

    window.addEventListener("resize", function () {
      if (state.tab === "control") loadChart();
      else if (state.tab === "overview") drawUtilCurve(resHover);
    });
  }

  function hideBootFallback() {
    var box = $("boot-fallback");
    if (box) box.className = "boot-fallback hidden";
  }

  function showBootError(err) {
    var box = $("boot-fallback");
    if (!box) return;
    box.className = "boot-fallback boot-error";
    box.innerHTML = '<div class="boot-card"><h2>页面初始化失败</h2>' +
      "<p>前端脚本执行出错：" + esc(String((err && err.message) || err)) + "</p>" +
      "<p>请刷新页面重试；若持续出现，请改用 Chrome / Edge / Firefox 最新版，并把该提示截图反馈。</p></div>";
  }

  function boot() {
    if (window.__loadsimUnsupported) return;   // 兼容性不足时由 compat.js 给出提示
    try {
      bind();
    } catch (e) {
      showBootError(e);
      return;
    }
    hideBootFallback();
    $("login-ver").textContent = "v-";
    var hash = (location.hash || "").replace("#", "");
    if (["overview", "control", "reports", "system"].indexOf(hash) >= 0) {
      switchTab(hash);
    }
    // 健康检查设较短超时：异常时不要卡在“连接中…”，直接给出登录页与提示
    api("/api/v1/health", { timeout: 12000 }).then(function (h) {
      state.mode = (h.auth && h.auth.mode) || "none";
      state.version = h.version;
      $("login-ver").textContent = "v" + h.version;
      $("app-ver").textContent = "v" + h.version;
      checkTls();
      var st = h.auth || {};
      if (!st.auth_required) return enterApp("本机调试");
      return api("/api/v1/auth/status").then(function (s) {
        state.mode = s.mode;
        state.role = s.role || (s.username && s.role) || "";
        if (s.authenticated) { enterApp(s.user); applyRole(); return; }
        showLogin("");
      });
    }).catch(function (e) {
      showLogin("服务状态检查失败：" + e.message + "（仍可尝试直接登录）");
    });
  }

  // ------------------------------------------------------------ HTTPS 提示
  function httpsUrl(tls) {
    var host = location.hostname || "";
    var port = (tls && tls.port) || 8443;
    var list = (tls && tls.urls) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].indexOf("//" + host + ":") >= 0) return list[i];
    }
    return "https://" + host + ":" + port + "/";
  }

  function checkTls() {
    api("/api/v1/tls").then(function (t) {
      state.tls = t || {};
      var plain = location.protocol === "http:";
      var el = $("login-tls-tip");
      if (!el) return;
      if (plain) {
        el.classList.remove("hidden");
        var link = $("login-tls-link");
        if (link && t && t.enabled) {
          link.href = httpsUrl(t);
          link.textContent = httpsUrl(t);
        } else if (link) {
          link.textContent = "HTTPS 地址（服务器尚未启用 HTTPS）";
          link.removeAttribute("href");
        }
      } else {
        el.classList.add("hidden");
      }
    }).catch(function () {});
  }

  document.addEventListener("DOMContentLoaded", boot);
})();

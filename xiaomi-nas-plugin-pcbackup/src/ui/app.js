/**
 * pcbackup 前端 — PC 目录增量备份
 *
 * 流程：选目录（webkitdirectory / 拖拽）→ POST scan 生成增量计划
 *      → 先批量标记 .del → 逐文件分块 PUT 上传（断点续传）→ commit → finish
 */
(function () {
  "use strict";

  var CHUNK_SIZE = 8 * 1024 * 1024;   // 8 MiB / 块
  var BRIDGE_MAX_FILE = 64 * 1024 * 1024;
  var RETRY_MAX = 3;
  var LOG_KEEP = 400;
  var API_TIMEOUT_MS = 60000;
  var NATIVE_IDLE_MS = 120000;
  var NATIVE_TOTAL_MS = 6 * 60 * 60 * 1000;
  var MKDIRS_BATCH_MAX = 2000;
  var MKDIRS_CONCURRENCY = 2;
  var UPLOAD_CONCURRENCY = 6;
  var sourceSelectionSession = operationId();
  var DEFAULT_EXCLUDES = [
    "Thumbs.db", "desktop.ini", ".DS_Store", "~$*",
    "node_modules/", ".pnpm-store/", ".venv/", "venv/", ".gradle/",
    "__pycache__/", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/",
    ".tox/", ".nox/", ".next/", ".nuxt/", ".turbo/",
    "coverage/", "htmlcov/", "test-results/", "playwright-report/",
    "*.pyc", "*.pyo", ".coverage", ".coverage.*", "*.tsbuildinfo"
  ];

  var state = {
    jobs: [],
    config: null,       // {data_root, ...} 来自 /api/config
    job: null,          // 当前任务（备份/历史/文件 共用）
    entries: null,      // [{rel, file}] 本次挑选的文件
    folder: "",         // 挑选的根目录名
    plan: null,
    fileMap: {},        // rel -> File
    sourcePath: "",      // 原生读取的 PC 根目录；经典 FileList 模式为空
    resumeRunId: null,
    resumeInfo: null,
    finishPending: null,
    isResuming: false,
    browserResumeRequested: false,
    discardResumeOnRun: false,
    resumeNoticeShown: false,
    cancel: false,
    running: false,
    editJobId: null,    // 正在编辑的任务 id（null=新建）
    browseSub: ""
  };

  /* ── 工具 ─────────────────────────────── */

  function $(id) { return document.getElementById(id); }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function fmtBytes(n) {
    if (!n || n < 0) return "0 B";
    var u = ["B", "KB", "MB", "GB", "TB"], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (n >= 100 || i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + u[i];
  }

  function fmtTime(sec) {
    if (!sec) return "从未";
    var d = new Date(sec * 1000);
    return d.toLocaleDateString() + " " + d.toLocaleTimeString();
  }

  // 桌面端 pathname 可能带盘符前缀（/D:/plugin/...），必须正则提取 /plugin/<uid>/<plugin>
  function apiUrl(ep) {
    var path = window.location.pathname;
    var m = path.match(/(\/plugin\/[^\/]+\/[^\/]+)/);
    var base = m ? m[1] : path.replace(/\/index\.html$/, "").replace(/\/$/, "");
    return base + "/" + ep;
  }

  var _activeRequests = [];
  function requestJson(url, opt, cancellable) {
    return new Promise(function (resolve, reject) {
      var controller = new AbortController(), done = false;
      var timer;
      function finish(fn, value) {
        if (done) return;
        done = true;
        clearTimeout(timer);
        var index = _activeRequests.indexOf(cancel);
        if (index >= 0) _activeRequests.splice(index, 1);
        fn(value);
      }
      function cancel() {
        finish(reject, { cancelled: true });
        controller.abort();
      }
      if (cancellable) {
        if (state.cancel) { cancel(); return; }
        _activeRequests.push(cancel);
      }
      opt.signal = controller.signal;
      timer = setTimeout(function () {
        finish(reject, new Error("服务端请求超时，请检查连接后继续备份"));
        controller.abort();
      }, API_TIMEOUT_MS);
      Promise.resolve().then(function () { return fetch(url, opt); }).then(function (r) {
        return r.json().then(function (j) {
          if (!r.ok) {
            var err = new Error(j.message || ("HTTP " + r.status));
            err.status = r.status; err.code = j.code; err.data = j.data;
            throw err;
          }
          return j;
        }, function (e) {
          // HTML gateway errors still carry an HTTP failure, rather than
          // masquerading as a network loss that healthy admissions can reset.
          if (!r.ok) e.status = r.status;
          throw e;
        });
      }).then(function (j) { finish(resolve, j); }, function (e) { finish(reject, e); });
    });
  }

  function api(method, ep, body) {
    var opt = { method: method, cache: "no-store" };
    if (body !== undefined) {
      opt.headers = { "Content-Type": "application/json" };
      opt.body = JSON.stringify(body);
    }
    var cancellable = state.running && /\/(part|commit|mkdirs|prepare-paths|native-upload|deleted)(?:\?|$)/.test(ep);
    return requestJson(apiUrl(ep), opt, cancellable).then(function (j) {
        if (j.code !== undefined && j.code !== 0) {
          var err = new Error(j.message || ("服务端错误 " + j.code));
          err.code = j.code; err.data = j.data;
          throw err;
        }
        return j.data;
    });
  }

  function operationId() {
    var id = "";
    for (var n = 0; n < 32; n++) id += Math.floor(Math.random() * 16).toString(16);
    return id;
  }

  function waitSecond() {
    return new Promise(function (resolve) { setTimeout(resolve, 1000); });
  }

  function finishAndWait(job, stats) {
    // Retries keep exactly the same identity and stats, including elapsed time.
    stats.async = true;
    stats.request_id = stats.request_id || operationId();
    var pending = { jobId: job.id, runId: stats.run_id, stats: stats };
    state.finishPending = pending;
    var base = "api/jobs/" + job.id, failures = 0, networkFailures = 0, cancelSent = false;
    function request(submit) {
      var promise, cancelling = state.cancel && !stats.cancelled && !cancelSent && !submit;
      if (cancelling) {
        promise = api("POST", base + "/finish-cancel", { request_id: stats.request_id })
          .then(function (out) { cancelSent = true; return out; });
      } else {
        promise = submit ? api("POST", base + "/finish", stats)
          : api("GET", base + "/finish-status?request_id=" + stats.request_id);
      }
      return promise.then(function (out) {
        if (out && out.phase === "done") return out.result;
        if (out && out.phase === "running") {
          networkFailures = 0;
          // An admission ACK cannot prove a failed verifier has recovered.
          if (!submit && !cancelling) failures = 0;
          return waitSecond().then(function () { return request(false); });
        }
        // Compatibility with a synchronous server's explicit final receipt.
        if (out && out.status) return out;
        throw new Error("收尾响应无效，请刷新后检查备份结果");
      }, function (e) {
        if (e.status && e.status < 500 && e.status !== 404) throw e;
        if ((e.status ? ++failures : ++networkFailures) >= RETRY_MAX) throw e;
        log("[收尾] 连接或确认失败，正在查询或重试：" + e.message, "lg-err");
        return waitSecond().then(function () { return request(submit || !!e.status); });
      });
    }
    return request(true).then(function (entry) {
      if (!entry || ["ok", "partial", "cancelled"].indexOf(entry.status) < 0) {
        throw new Error("服务端尚未确认备份结果，请刷新后检查");
      }
      if (state.finishPending === pending) state.finishPending = null;
      return entry;
    });
  }

  function readResume(job) {
    var id = job.resume_check_pending || operationId(), failures = 0, networkFailures = 0;
    var finishId = job.finish_pending, finishResult = null, retryFinish = false, admission = true;
    function poll() {
      if (state.job !== job) return Promise.resolve(null);
      var ep = "api/jobs/" + job.id + (finishId ? "/finish-status?request_id=" + finishId
        : "/resume?async=1&request_id=" + id);
      var admitting = admission || retryFinish;
      var request = finishId && retryFinish
        ? api("POST", "api/jobs/" + job.id + "/finish-retry", { request_id: finishId })
        : api("GET", ep);
      return request.then(function (out) {
        retryFinish = false;
        networkFailures = 0;
        if (!admitting) failures = 0;
        admission = false;
        if (finishId) {
          if (out.phase === "running") return waitSecond().then(poll);
          finishId = null;
          finishResult = out.result;
          if (!finishResult || ["ok", "partial", "cancelled"].indexOf(finishResult.status) < 0) {
            throw new Error("服务端尚未确认上次备份结果");
          }
          if (finishResult.status === "ok") return { finish_result: finishResult };
          failures = 0; // A subsequent resume check is a separate operation.
          admission = true;
          return poll();
        }
        id = out.request_id;
        if (out.phase === "done") return out.result || (finishResult ? { finish_result: finishResult } : null);
        if (out.phase !== "running") throw new Error("续传校验响应无效");
        return waitSecond().then(poll);
      }, function (e) {
        if (e.status && e.status < 500) throw e;
        if ((e.status ? ++failures : ++networkFailures) >= RETRY_MAX) throw e;
        retryFinish = !!finishId && !!e.status;
        admission = !!e.status;
        return waitSecond().then(poll);
      });
    }
    return poll();
  }

  function toast(msg, isErr) {
    var t = document.createElement("div");
    t.className = "toast" + (isErr ? " err" : "");
    t.textContent = msg;
    $("toasts").appendChild(t);
    setTimeout(function () { t.remove(); }, isErr ? 5000 : 2500);
  }

  // 任务目录显示：优先「我的数据/子目录」，旧任务回退绝对路径
  function destLabel(j) {
    return j.dest_sub ? "我的数据/" + j.dest_sub : j.destination;
  }

  // 选目录/比对过程的状态提示（常驻，直到清除）
  function setPickStatus(text) {
    var box = $("pickStatus");
    if (!text) { box.hidden = true; return; }
    box.hidden = false;
    $("pickStatusText").textContent = text;
  }

  function ask(title, text, options) {
    return new Promise(function (resolve) {
      options = options || {};
      $("askTitle").textContent = title;
      $("askText").textContent = text;
      $("askOk").textContent = options.okText || "确认";
      $("askOk").className = options.danger ? "btn danger" : "btn primary";
      $("askModal").hidden = false;
      $("askOk").onclick = function () { $("askModal").hidden = true; resolve(true); };
      $("askNo").onclick = function () { $("askModal").hidden = true; resolve(false); };
    });
  }

  // 彻底删除警告：勾选且有待删文件时红字常显，数量随计划实时同步
  // 彻底删除警告：勾选且有待删文件时红字常显，数量随计划实时同步
  // 无待删文件时：复选框禁用、强制取消勾选、警告隐藏
  function syncPruneWarn() {
    var n = state.plan ? (state.plan.excluded_kept || 0) : 0;
    var chk = $("chkPruneExcluded");
    var w = $("pruneWarn");
    if (n <= 0) {
      chk.checked = false;
      chk.disabled = true;
      w.hidden = true;
      return;
    }
    chk.disabled = false;
    if (chk.checked) {
      w.textContent = "⚠ NAS 上这 " + n + " 个文件将被永久删除（不可恢复），开始备份时一并执行";
      w.hidden = false;
    } else {
      w.hidden = true;
    }
  }

  function show(view) {
    ["view-jobs", "view-backup", "view-history", "view-browse"].forEach(function (v) {
      $(v).hidden = (v !== view);
    });
  }

  /* ── 任务列表 ──────────────────────────── */

  function loadJobs() {
    return api("GET", "api/jobs").then(function (list) {
      state.jobs = list || [];
      renderJobs();
      $("connText").textContent = "已连接";
      return state.jobs;
    }).catch(function (e) {
      $("connText").textContent = "连接失败";
      $("connTag").querySelector(".dot").className = "dot bad";
      $("jobList").innerHTML = '<p class="empty">无法连接后端服务：' + esc(e.message) + "</p>";
    });
  }

  function renderJobs() {
    var box = $("jobList");
    if (!state.jobs.length) {
      box.innerHTML = '<p class="empty">还没有任务，点击右上角「新建任务」开始</p>';
      return;
    }
    box.innerHTML = state.jobs.map(function (j) {
      var last = j.last_stats || {};
      return (
        '<div class="card pad job-card">' +
          '<div class="job-top"><h3>' + esc(j.name) + '</h3>' +
            '<span class="pill">' + esc(j.folder || "未绑定目录") + "</span></div>" +
          '<p class="meta muted ellipsis" title="' + esc(j.destination) + '">📁 ' + esc(destLabel(j)) + "</p>" +
          '<div class="job-stats">' +
            (j.resume_available ? '<span class="pill warn">上次备份未完成</span>' : '') +
            (j.summary_pending || j.finish_pending ? '<span class="pill warn">' +
              (j.finish_pending ? '收尾校验中…' : (j.resume_check_pending ? '续传核对中…' : '统计读取中…')) + '</span>' :
              '<span class="pill ok">' + j.files + ' 个文件</span><span class="pill">' + fmtBytes(j.bytes) + '</span>') +
            '<span class="pill warn">上次：' + (j.last_run ? fmtTime(j.last_run) : "从未") + "</span>" +
          "</div>" +
          '<p class="meta muted">上次结果：上传 ' + (last.uploaded || 0) + " · 跳过 " + (last.skipped || 0) +
            " · 标记删除 " + (last.deleted || 0) + "</p>" +
          '<div class="job-actions">' +
            '<button class="btn primary" data-act="backup" data-id="' + j.id + '">' +
              (j.finish_pending ? '查看收尾进度' : (j.resume_check_pending ? '查看续传进度' :
                (j.resume_available ? '继续备份' : '开始备份'))) + '</button>' +
            '<button class="btn" data-act="files" data-id="' + j.id + '">文件</button>' +
            '<button class="btn" data-act="history" data-id="' + j.id + '">历史</button>' +
            '<button class="btn" data-act="edit" data-id="' + j.id + '">编辑</button>' +
            '<button class="btn danger-ghost" data-act="delete" data-id="' + j.id + '">删除</button>' +
          "</div>" +
        "</div>"
      );
    }).join("");

    box.querySelectorAll("button[data-act]").forEach(function (b) {
      b.addEventListener("click", function () {
        var job = state.jobs.find(function (j) { return j.id === b.dataset.id; });
        if (!job) return;
        var act = b.dataset.act;
        if (act === "backup") openBackup(job);
        else if (act === "files") openBrowse(job);
        else if (act === "history") openHistory(job);
        else if (act === "edit") openJobModal(job);
        else if (act === "delete") deleteJob(job, b);
      });
    });
    if (!state.resumeNoticeShown && state.jobs.some(function (j) { return j.resume_available; })) {
      state.resumeNoticeShown = true;
      toast("检测到未完成备份，可在任务卡片继续");
    }
  }

  function deleteJob(job, button) {
    if (button.disabled) return;
    button.disabled = true;
    ask("删除任务？", "确认删除「" + job.name + "」？任务配置和备份清单会移除，NAS 上已备份的文件会保留。",
        { okText: "删除任务", danger: true })
      .then(function (yes) {
        if (!yes) { button.disabled = false; return; }
        api("DELETE", "api/jobs/" + encodeURIComponent(job.id))
          .then(function () {
            toast("任务已删除，NAS 上的备份文件仍保留");
            loadJobs();
          })
          .catch(function (e) {
            button.disabled = false;
            toast("删除任务失败：" + e.message, true);
          });
      });
  }

  /* ── 任务编辑弹窗 ──────────────────────── */

  function suggestedDestination() {
    var root = state.config && state.config.data_root;
    var sub = "pcbackup";
    var number = 2;
    while (state.jobs.some(function (job) {
      return job.dest_sub === sub || (root && job.destination === root + "/" + sub);
    })) {
      sub = "pcbackup-" + number++;
    }
    return sub + "/";
  }

  function openJobModal(job) {
    state.editJobId = job ? job.id : null;
    $("jobModalTitle").textContent = job ? "编辑任务" : "新建任务";
    $("fJobName").value = job ? job.name : "";
    $("fJobSub").value = job ? (job.dest_sub || "pcbackup/") : suggestedDestination();
    $("fJobExclude").value = ((job && job.exclude) || DEFAULT_EXCLUDES).join("\n");
    updateDestPreview();
    $("jobModal").hidden = false;
  }

  function updateDestPreview() {
    var root = (state.config && state.config.data_root) || "…";
    var sub = $("fJobSub").value.trim().replace(/^\/+|\/+$/g, "");
    $("fJobDestPreview").textContent = sub ? root + "/" + sub : root + "/";
  }

  function saveJobModal() {
    var name = $("fJobName").value.trim();
    var sub = $("fJobSub").value.trim().replace(/^\/+|\/+$/g, "");
    var exclude = $("fJobExclude").value.split("\n").map(function (s) { return s.trim(); }).filter(Boolean);
    if (!name) { toast("请填写任务名称", true); return; }
    if (!sub) { toast("请填写「我的数据」下的子目录", true); return; }
    var body = { name: name, dest_sub: sub, exclude: exclude };
    // 兼容：老任务的绝对路径仅在不填子目录时保留（正常场景不会发生）
    var p = state.editJobId
      ? api("PATCH", "api/jobs/" + state.editJobId, body)
      : api("POST", "api/jobs", body);
    p.then(function () {
      $("jobModal").hidden = true;
      toast("已保存");
      loadJobs();
    }).catch(function (e) { toast(e.message, true); });
  }

  /* ── 备份流程 ──────────────────────────── */

  function invalidateSelection() {
    state.scanToken = (state.scanToken || 0) + 1;
    state.pickToken = (state.pickToken || 0) + 1;
  }

  function backToJobs() {
    if (state.running) return;
    // 目录读取和比对可在返回后才响应，离开页面时撤销后续保存与扫描。
    invalidateSelection();
    state.job = null;
    show("view-jobs");
    loadJobs();
  }

  function openBackup(job) {
    invalidateSelection();
    var token = state.pickToken;
    state.job = job;
    state.entries = null; state.plan = null; state.folder = "";
    state.sourcePath = ""; state.resumeRunId = null;
    state.resumeInfo = null; state.isResuming = false;
    state.browserResumeRequested = false;
    state.discardResumeOnRun = false;
    $("bkJobName").textContent = job.name;
    $("bkJobDest").textContent = "📁 " + destLabel(job);
    $("pickCount").textContent = "未选择";
    $("pickInfo").hidden = true;
    $("pickExclude").textContent = "排除规则：" + ((job.exclude || []).join("、") || "无");
    // 记住的 PC 路径：只预填 + 提示，不自动开始（用户可能只是进来看看/要换目录），
    // 点「确认」或明确选好目录才动
    if ($("npPickPath")) {
      $("npPickPath").value = job.pc_path || "";
      $("npPickHint").textContent = job.pc_path
        ? "上次备份目录：" + job.pc_path + " —— 点「确认」继续，或换目录/重新选择"
        : (getBridge() ? "选择文件夹即开始比对；或输入绝对路径后点「确认」" : "点击上方选择文件夹");
    }
    resetSteps();
    show("view-backup");
    if (job.resume_available) {
      $("stepPick").hidden = true;
      $("stepResume").hidden = false;
      $("btnResumeFresh").disabled = !!job.finish_pending;
      $("btnResume").disabled = true;
      $("resumeSummary").textContent = job.finish_pending ? "收尾校验中，请等待服务端确认结果…" : "正在读取上次备份进度…";
      readResume(job).then(function (info) {
        if (state.job !== job || state.pickToken !== token) return;
        $("btnResumeFresh").disabled = false;
        if (info && info.finish_result) {
          $("resumeSummary").textContent = info.finish_result.status === "ok"
            ? "上次备份已完成，服务端已确认成功。可在历史记录中查看结果。"
            : "上次备份" + (info.finish_result.status === "cancelled" ? "已取消" : "部分失败") + "，请重新选择源目录后继续。";
          loadJobs();
          return;
        }
        if (!info || !info.run_id) { $("stepResume").hidden = true; $("stepPick").hidden = false; return; }
        state.resumeInfo = info;
        $("resumeSummary").textContent = "已完成 " + info.plan.previous_uploaded +
          " 个文件，待上传 " + info.files.length + " 个，待处理删除 " +
          info.plan.deleted.length + " 个；可从 NAS 上的未完成分块继续。";
        $("resumePath").textContent = "PC 目录：" + info.source_path;
        var browser = info.source_kind === "browser";
        $("btnResume").disabled = !browser && !getBridge();
        $("btnResume").textContent = browser ? "选择原目录继续" : "继续备份";
        if (browser) $("resumePath").textContent = "请重新选择原来的「" + info.plan.folder + "」目录";
        var warning = (info.del_mode === "delete" && info.plan.deleted.length)
          ? "上次选择了直接删除 PC 上已删除的文件。" : "";
        if (info.prune_excluded) warning += "上次选择了清理排除文件。";
        $("resumeHint").textContent = browser
          ? warning + "重新选择原目录并核对待传文件后，从已保存的分块继续。"
          : getBridge()
          ? warning + "继续时只处理上次计划；期间新增或删除的文件需下次重新扫描。"
          : "请在小米桌面 App 中打开插件，才能按保存的 PC 路径继续。";
      }).catch(function (e) {
        if (state.job !== job || state.pickToken !== token) return;
        state.discardResumeOnRun = e.status === 409;
        $("btnResumeFresh").disabled = false;
        $("stepResume").hidden = true; $("stepPick").hidden = false;
        toast("读取续传记录失败：" + e.message, true);
      });
    }
  }

  function resumeBackup() {
    var info = state.resumeInfo;
    if (!info || state.running) return;
    if (info.source_kind === "browser") {
      state.sourcePath = "";
      if (!info.files.length) { state.fileMap = {}; applyResumePlan(info); return; }
      state.browserResumeRequested = true;
      $("stepResume").hidden = true;
      $("stepPick").hidden = false;
      $("dirInput").click();
      return;
    }
    if (!getBridge()) return;
    state.sourcePath = info.source_path;
    state.resumeRunId = info.run_id;
    state.isResuming = true;
    state.folder = info.plan.folder;
    state.fileMap = {};
    var root = info.source_path.replace(/[\\/]+$/, "");
    info.files.forEach(function (item) {
      state.fileMap[item[0]] = {
        rel: item[0], abs: root + "\\" + item[0].replace(/\//g, "\\"),
        size: item[1], mtime: item[2]
      };
    });
    applyResumePlan(info);
  }

  function applyResumePlan(info) {
    state.resumeRunId = info.run_id;
    state.isResuming = true;
    state.plan = info.plan;
    $("stepResume").hidden = true;
    renderPlan(info.plan);
    $("stepPick").hidden = true;
    var mode = document.querySelector('input[name="delMode"][value="' + info.del_mode + '"]');
    if (mode) mode.checked = true;
    document.querySelectorAll('input[name="delMode"]').forEach(function (r) { r.disabled = true; });
    $("chkPruneExcluded").checked = !!info.prune_excluded;
    syncPruneWarn();
    $("chkPruneExcluded").disabled = true;
    $("btnRun").textContent = "继续备份";
    runUpload();
  }

  function resetSteps() {
    $("stepResume").hidden = true;
    $("stepPlan").hidden = true;
    $("stepRun").hidden = true;
    $("stepDone").hidden = true;
    $("stepPick").hidden = false;
    $("btnRun").textContent = "开始备份";
    $("chkPruneExcluded").checked = false;
    $("chkPruneExcluded").disabled = false;
    document.querySelectorAll('input[name="delMode"]').forEach(function (r) { r.disabled = false; });
    var safeMode = document.querySelector('input[name="delMode"][value="del"]');
    if (safeMode) safeMode.checked = true;
    setPickStatus(null);
  }

  // -- 选择目录 --

  function beginPick() {
    if (state.running) { toast("正在传输，先取消再重新选目录", true); return null; }
    if (!state.job) return null;
    if (state.resumeRunId && state.resumeInfo && state.resumeInfo.source_kind === "browser" && !state.discardResumeOnRun) {
      state.browserResumeRequested = true;
    }
    invalidateSelection();
    state.plan = null;
    state.resumeRunId = null;
    state.isResuming = false;
    $("stepPlan").hidden = true;
    return { job: state.job, token: state.pickToken };
  }

  function currentPick(pick) {
    return pick && state.job === pick.job && state.pickToken === pick.token && !state.running;
  }

  function resumeBrowserSelection(pick) {
    var info = state.resumeInfo;
    if (info.needsRefresh) {
      setPickStatus("正在核对上次备份进度…");
      var pending = state.finishPending;
      var settled = pending && pending.jobId === pick.job.id && pending.runId === info.run_id
        ? finishAndWait(pick.job, pending.stats) : Promise.resolve();
      return settled.then(function () {
        if (!currentPick(pick)) return null;
        return readResume(pick.job);
      }).then(function (fresh) {
        if (!currentPick(pick)) return;
        if (!fresh || !fresh.run_id) {
          state.resumeInfo = null;
          state.browserResumeRequested = false;
          state.isResuming = false;
          state.discardResumeOnRun = false;
          return doScan(false, false);
        }
        state.resumeInfo = fresh;
        resumeBrowserSelection(pick);
      }).catch(function (e) { if (currentPick(pick)) { setPickStatus(null); toast(e.message, true); } });
    }
    var matches = info.plan.folder === state.folder && info.files.every(function (item) {
      var entry = state.fileMap[item[0]];
      return entry && entry.size === item[1] && Math.abs(entry.mtime - item[2]) <= 1;
    });
    if (matches) {
      state.browserResumeRequested = false;
      applyResumePlan(info);
      return;
    }
    ask("目录或文件已变化", "所选目录与上次未完成计划不一致，是否重新扫描？旧备份和未完成分块会保留。").then(function (yes) {
      if (!currentPick(pick)) return;
      if (yes) {
        state.resumeInfo = null;
        state.browserResumeRequested = false;
        state.discardResumeOnRun = true;
        doScan(false, false);
      } else {
        $("stepResume").hidden = false;
        $("stepPick").hidden = true;
      }
    });
  }

  // 大目录逐文件过滤必须分块让出主线程，否则 UI 冻死
  // 选择结果收口（经典 FileList 与原生读取共用）
  // 条目统一形状：{rel, file?|abs?, size, mtime}
  function finishPick(entries, folderName, sourceLabel, excludedCount, pick) {
    if (!currentPick(pick)) return;
    entries.sort(function (a, b) { return a.rel < b.rel ? -1 : 1; });
    state.entries = entries;
    state.folder = folderName || "目录";

    var totalBytes = 0;
    state.fileMap = {};
    entries.forEach(function (e) { totalBytes += e.size; state.fileMap[e.rel] = e; });
    $("pickFolder").textContent = state.folder;
    $("pickMeta").textContent = entries.length + " 个文件 · " + fmtBytes(totalBytes) +
      (excludedCount != null ? " · 排除 " + excludedCount + " 项" : "") +
      (sourceLabel ? " · " + sourceLabel : "");
    $("pickInfo").hidden = false;
    $("pickCount").textContent = entries.length + " 个文件";
    resetSteps();
    if (state.browserResumeRequested && state.resumeInfo) {
      resumeBrowserSelection(pick);
      return;
    }
    doScan(false, false);
  }

  function onPicked(files, folderName, pick) {
    pick = pick || beginPick();
    if (!currentPick(pick)) return;
    state.sourcePath = "";
    var job = state.job;
    var n = files.length;
    var entries = [];
    var seen = {};
    var idx = 0;
    var CHUNK = 3000;

    function step() {
      if (!currentPick(pick)) return;
      var end = Math.min(idx + CHUNK, n);
      for (; idx < end; idx++) {
        var f = files[idx];
        var rel = f._relPath || (f.webkitRelativePath || f.name);
        rel = rel.split("/").slice(1).join("/") || rel; // 去掉根目录名
        if (!rel || rel.endsWith("/")) continue;
        if (isExcluded(rel, job.exclude || [])) continue;
        if (seen[rel]) continue;
        seen[rel] = 1;
        entries.push({ rel: rel, file: f, size: f.size, mtime: f.lastModified });
      }
      if (idx < n) {
        setPickStatus("正在筛选文件… " + idx + " / " + n);
        setTimeout(step, 0);
        return;
      }
      finishPick(entries, folderName, "", n - entries.length, pick);
    }

    setPickStatus("正在筛选文件…");
    step();
  }

  function globToRe(pat) {
    var s = pat.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".");
    return new RegExp("^" + s + "$");
  }

  // 排除规则预编译（缓存）：大目录逐文件匹配不能每次重新编译正则，否则主线程冻死
  var _exclCache = { src: null };
  function compileExcludes(pats) {
    var key = JSON.stringify(pats || []);
    if (_exclCache.src === key) return _exclCache;
    var dirNames = new Set(), dirPats = [], rePats = [];
    (pats || []).forEach(function (p) {
      p = String(p || "").trim();
      if (!p) return;
      if (p.slice(-1) === "/") {
        var dir = p.slice(0, -1);
        if (/[*?]/.test(dir)) dirPats.push(globToRe(dir));
        else dirNames.add(dir);
      } else rePats.push(globToRe(p));
    });
    _exclCache = { src: key, dirNames: dirNames, dirPats: dirPats, rePats: rePats };
    return _exclCache;
  }

  function isExcluded(rel, pats) {
    var ex = compileExcludes(pats);
    var segs = rel.split("/");
    var base = segs[segs.length - 1];
    for (var i = 0; i < segs.length - 1; i++) {
      if (ex.dirNames.has(segs[i])) return true;
      for (var k = 0; k < ex.dirPats.length; k++) {
        if (ex.dirPats[k].test(segs[i])) return true;
      }
    }
    for (var j = 0; j < ex.rePats.length; j++) {
      if (ex.rePats[j].test(base) || ex.rePats[j].test(rel)) return true;
    }
    return false;
  }

  // -- 增量比对 --

  function doScan(confirm, force) {
    if (state.running) return;
    var job = state.job;
    var meta = state.entries.map(function (e) {
      return { p: e.rel, s: e.size, m: e.mtime };
    });
    $("stepPlan").hidden = true;
    state.scanToken = (state.scanToken || 0) + 1;
    var token = state.scanToken;
    function current() { return state.job === job && state.scanToken === token && !state.running; }
    setPickStatus("正在发送文件清单（" + meta.length + " 个文件）…");
    api("POST", "api/jobs/" + job.id + "/scan",
        { folder: state.folder, files: meta, confirm: !!confirm, force: !!force,
          replace_resume: state.discardResumeOnRun })
      .then(function () { if (current()) pollScan(job.id, token); })
      .catch(function (e) {
        if (!current()) return;
        setPickStatus(null);
        if (e.data && e.data.reason === "folder_mismatch") {
          ask("切换备份目录？", e.data.message).then(function (yes) {
            if (yes && current()) doScan(true, force);
          });
        } else if (e.data && e.data.reason === "resume_corrupt") {
          ask("重新扫描备份目录？", e.data.message || e.message).then(function (yes) {
            if (yes && current()) {
              state.discardResumeOnRun = true;
              doScan(confirm, force);
            }
          });
        } else if (e.data && e.data.reason === "deleted_ratio") {
          state.plan = null;
          $("stepPlan").hidden = false;
          $("planPills").innerHTML =
            '<span class="pill danger">' + esc(e.data.message) + "</span>" +
            '<span class="pill">勾选强制并重新比对后，可在下方选择「改名 .del」或「直接删除」</span>';
          $("planUploadList").hidden = true;
          $("planDelList").hidden = true;
          $("excludedRow").hidden = true;
          var dr = $("delConfirmRow");
          dr.hidden = false;
          dr.querySelectorAll('input[name="delMode"]').forEach(function (r) { r.disabled = true; });
          dr.querySelector(".label").textContent = "重新比对出结果后，这里可选择删除处理方式";
          $("forceRow").hidden = false;
          $("btnRun").disabled = true;
          $("chkForce").onchange = function () {
            $("btnRun").disabled = !$("chkForce").checked;
          };
          $("btnRun").onclick = function () {
            if ($("chkForce").checked && current()) doScan(confirm, true);
          };
        } else {
          toast(e.message || "比对失败", true);
        }
      });
  }

  // 轮询异步比对进度（大目录几十秒，必须让用户看到它在动）
  function pollScan(jid, token) {
    function current() { return token === state.scanToken && state.job && state.job.id === jid && !state.running; }
    if (!current()) return;
    api("GET", "api/jobs/" + jid + "/scan-status").then(function (s) {
      if (!current()) return;
      if (s.phase === "done") {
        state.plan = s.plan;
        renderPlan(s.plan);
        return;
      }
      if (s.phase === "error") {
        setPickStatus(null);
        toast("比对失败：" + (s.error || "未知错误"), true);
        return;
      }
      var txt = {
        queued: "排队中…",
        snapshot: "正在扫描 NAS 备份目录… 已发现 " + s.seen + " 个文件（首次或大目录可能需要一两分钟，请耐心等待）",
        matching: "正在比对 " + s.total + " 个文件…",
        saving: "正在写入清单…"
      }[s.phase] || ("比对中（" + s.phase + "）…");
      setPickStatus(txt);
      setTimeout(function () { pollScan(jid, token); }, 800);
    }).catch(function (e) {
      if (!current()) return;
      setPickStatus(null);
      toast(e.message || "获取比对进度失败", true);
    });
  }

  function renderPlan(plan) {
    setPickStatus(null);
    $("stepPlan").hidden = false;
    $("stepPick").hidden = false;
    $("planTotal").textContent = "共 " + plan.total_files + " 个文件";
    var changed = plan.upload.length - (plan.repaired || 0);
    $("planPills").innerHTML =
      '<span class="pill ok">将上传 ' + plan.upload.length + " 个（" + fmtBytes(plan.upload_bytes) + "）</span>" +
      (plan.adopted ? '<span class="pill ok">已存在认领 ' + plan.adopted + " 个（NAS 上已有且一致，不重传）</span>" : "") +
      '<span class="pill">跳过 ' + plan.skipped + " 个（未变更）</span>" +
      (plan.deleted.length ? '<span class="pill danger">PC 已删除 ' + plan.deleted.length + " 个</span>"
                           : '<span class="pill">无删除</span>') +
      (plan.repaired ? '<span class="pill warn">补传 ' + plan.repaired + " 个（NAS 缺失）</span>" : "");

    fillList($("planUploadList").querySelector(".list-body"), plan.upload.map(function (u) {
      return [u[0], fmtBytes(u[1])];
    }));
    fillList($("planDelList").querySelector(".list-body"), plan.deleted.map(function (p) {
      return [p, "待处理"];
    }));
    $("planUploadList").hidden = !plan.upload.length;
    $("planDelList").hidden = !plan.deleted.length;

    var exRow = $("excludedRow");
    if ((plan.excluded_kept || 0) > 0) {
      exRow.hidden = false;
      $("excludedCount").textContent = plan.excluded_kept;
    } else {
      exRow.hidden = true;
    }
    syncPruneWarn();

    // 删除处理选项：常显（无删除项时置灰说明），避免"找不到选项"
    var delRow = $("delConfirmRow");
    var hasDel = plan.deleted.length > 0;
    delRow.hidden = false;
    delRow.querySelectorAll('input[name="delMode"]').forEach(function (r) { r.disabled = !hasDel; });
    delRow.querySelector(".label").textContent = hasDel
      ? "PC 上已删除的 " + plan.deleted.length + " 个文件，在 NAS 端如何处理："
      : "本次没有 PC 上已删除的文件（无需选择处理方式）";
    $("forceRow").hidden = true;
    $("btnRun").disabled = state.running;
    $("btnRun").onclick = runUpload;
  }

  function fillList(box, rows) {
    box.innerHTML = rows.slice(0, 300).map(function (r) {
      return "<div><span class=\"ellipsis\">" + esc(r[0]) + "</span><span>" + esc(r[1]) + "</span></div>";
    }).join("") + (rows.length > 300 ? "<div><span>… 仅显示前 300 项</span><span></span></div>" : "");
  }

  // -- 上传执行 --

  // 活跃 XHR 登记：取消时统一 abort，杜绝僵尸 PUT 在取消/失败后仍打服务端（曾把
  // 服务端 .part 截断引发 409 连锁）
  var _activeXhrs = [];
  function abortAllUploads() {
    var xhrs = _activeXhrs.slice();
    _activeXhrs = [];
    xhrs.forEach(function (x) { try { x.abort(); } catch (e) {} });
    _activeRequests.slice().forEach(function (cancel) { cancel(); });
    Object.keys(_nativeTransfers).forEach(function (tag) {
      _nativeTransfers[tag].stop({ cancelled: true });
    });
  }

  function xhrPut(url, blob, onProgress) {
    return new Promise(function (resolve, reject) {
      var xhr = new XMLHttpRequest();
      _activeXhrs.push(xhr);
      var settled = false;
      function settle(fn, arg) {
        if (settled) return;
        settled = true;
        var ix = _activeXhrs.indexOf(xhr);
        if (ix >= 0) _activeXhrs.splice(ix, 1);
        fn(arg);
      }
      xhr.open("PUT", apiUrl(url));
      xhr.timeout = 5 * 60 * 1000;
      var lastLoaded = 0;
      xhr.upload.onprogress = function (ev) {
        var delta = Math.max(0, ev.loaded - lastLoaded);
        lastLoaded = Math.max(lastLoaded, ev.loaded);
        if (onProgress) onProgress(delta);
      };
      xhr.onload = function () {
        if (xhr.status >= 200 && xhr.status < 300) settle(resolve);
        else {
          var msg = "HTTP " + xhr.status;
          var response;
          try { response = JSON.parse(xhr.responseText); msg = response.message || msg; } catch (e) {}
          var err = new Error(msg); err.status = xhr.status; err.resp = xhr.responseText;
          err.data = response && response.data;
          settle(reject, err);
        }
      };
      xhr.onerror = function () { settle(reject, new Error("网络错误")); };
      xhr.ontimeout = function () { settle(reject, new Error("上传超时")); };
      xhr.onabort = function () { settle(reject, { cancelled: true }); };
      xhr.send(blob);
    });
  }

  function withRetry(fn, label) {
    var attempt = 0;
    function tryOnce() {
      if (state.cancel) return Promise.reject({ cancelled: true });
      return fn().catch(function (e) {
        attempt++;
        // 409=offset_mismatch / 400=参数错：状态冲突重试无意义，直接抛
        if (e && (e.cancelled || e.status === 409 || e.status === 400)) throw e;
        if (state.cancel || attempt >= RETRY_MAX) throw e;
        log("第 " + attempt + " 次重试 " + label + "：" + e.message, "lg-err");
        return new Promise(function (resolve, reject) {
          var timer;
          function clear() {
            clearTimeout(timer);
            var index = _activeRequests.indexOf(cancel);
            if (index >= 0) _activeRequests.splice(index, 1);
          }
          function cancel() { clear(); reject({ cancelled: true }); }
          if (state.cancel) { cancel(); return; }
          _activeRequests.push(cancel);
          timer = setTimeout(function () { clear(); resolve(); }, 1000 * Math.pow(2, attempt));
        }).then(tryOnce);
      });
    }
    return tryOnce();
  }

  var logBox = null;
  function log(msg, cls) {
    if (!logBox) return;
    var div = document.createElement("div");
    if (cls) div.className = cls;
    div.textContent = msg;
    logBox.appendChild(div);
    while (logBox.childNodes.length > LOG_KEEP) logBox.removeChild(logBox.firstChild);
    logBox.scrollTop = logBox.scrollHeight;
  }

  function prepareNativeDirectories(job, uploads, progress, generation) {
    generation = generation || (state.plan && state.plan.generation);
    var index = 0, processed = 0, made = 0, completed = 0, failure = null;
    var batches = Math.ceil(uploads.length / MKDIRS_BATCH_MAX);
    function worker() {
      if (state.cancel) failure = failure || { cancelled: true };
      if (failure || index >= uploads.length) return Promise.resolve();
      var start = index;
      var paths = uploads.slice(start, start + MKDIRS_BATCH_MAX).map(function (item) { return item[0]; });
      index += paths.length;
      var batch = Math.floor(start / MKDIRS_BATCH_MAX) + 1;
      return api("POST", "api/jobs/" + job.id + "/mkdirs",
        { paths: paths, generation: generation }).then(function (result) {
        if (state.cancel) throw { cancelled: true };
        if (!result || result.processed !== paths.length) {
          throw new Error("目录准备未覆盖全部文件，请更新插件后重试");
        }
        made += result.created || 0;
        processed += paths.length;
        completed++;
        if (progress) progress(processed, uploads.length, { batch: batch, completed: completed, batches: batches });
      }).catch(function (e) {
        failure = failure || e || new Error("目录准备失败");
        if (!(e && e.cancelled)) {
          log("[准备目录] 批次 " + batch + " / " + batches + " 失败：" + (e.message || e) +
            "；停止派发新批次，等待已发出的请求结束", "lg-err");
        }
      }).then(worker);
    }
    var workers = [];
    for (var w = 0; w < MKDIRS_CONCURRENCY; w++) workers.push(worker());
    // Drain every in-flight batch before reporting failure or starting uploads.
    return Promise.all(workers).then(function () {
      if (state.cancel) throw { cancelled: true };
      if (failure) throw failure;
      return { created: made };
    });
  }

  function runUpload() {
    if (state.running || !state.plan) return;
    if (state.sourcePath && !getPcFs()) {
      var bridge = getBridge();
      if (!bridge || typeof bridge.upLoadToNas !== "function") {
        toast("桌面端缺少原生上传接口，请点「选择文件夹」用浏览器模式", true);
        return;
      }
    }
    if (!state.resumeRunId) {
      state.running = true;
      $("btnRun").disabled = true;
      var selectedMode = document.querySelector('input[name="delMode"]:checked');
      api("POST", "api/jobs/" + state.job.id + "/resume", {
        scan_id: state.plan.scan_id,
        generation: state.plan.generation,
        source_path: state.sourcePath,
        source_kind: state.sourcePath ? "native" : "browser",
        del_mode: selectedMode ? selectedMode.value : "del",
        prune_excluded: $("chkPruneExcluded").checked,
        replace: state.discardResumeOnRun
      }).then(function (info) {
        state.resumeRunId = info.run_id;
        info.source_kind = info.source_kind || (state.sourcePath ? "native" : "browser");
        state.resumeInfo = info;
        state.discardResumeOnRun = false;
        state.running = false;
        runUploadActive();
      }).catch(function (e) {
        state.running = false;
        $("btnRun").disabled = false;
        toast("保存续传进度失败：" + e.message, true);
      });
      return;
    }
    runUploadActive();
  }

  function runUploadActive() {
    if (state.running || !state.plan) return;
    var job = state.job, plan = state.plan;
    var generation = plan.generation;
    if (!/^[0-9a-f]{32}$/.test(generation || "")) {
      toast("备份计划缺少运行标识，请刷新后继续备份或重新扫描", true);
      return;
    }
    var delModeEl = document.querySelector('input[name="delMode"]:checked');
    var delMode = delModeEl ? delModeEl.value : "del";       // del=改名保留 / delete=直接删除
    var applyDel = plan.deleted.length > 0 && delMode;
    state.running = true;
    state.cancel = false;
    $("btnRun").disabled = true;
    $("btnCancel").disabled = false;
    // 各步骤顺序向下追加展示，不互相隐藏（与 1→2 的展示逻辑统一）
    $("stepRun").hidden = false;
    $("stepDone").hidden = true;
    $("stepRun").scrollIntoView({ behavior: "smooth", block: "nearest" });
    logBox = $("runLog");
    logBox.innerHTML = "";
    log("[任务] " + (job.name || job.id), "lg-skip");

    var t0 = Date.now();
    var doneBytes = plan.previous_bytes || 0;
    var okCount = plan.previous_uploaded || 0;
    var totalBytes = (plan.upload_bytes || 0) + doneBytes || 1;
    var totalCount = plan.upload.length + okCount;
    var failed = [], delCount = plan.previous_deleted || 0;
    var planError = null;
    var speed = { last: t0, bytes: 0, val: 0 };
    var paintTimer = null, lastPaint = -1000, pendingPhase = "", pendingFile;

    function paintProgress() {
      clearTimeout(paintTimer); paintTimer = null; lastPaint = Date.now();
      var pct = Math.min(100, doneBytes * 100 / totalBytes);
      $("runBar").style.width = pct.toFixed(1) + "%";
      $("runPhase").textContent = pendingPhase;
      $("runStats").textContent =
        okCount + " / " + totalCount + " 个文件 · " + fmtBytes(doneBytes) + " / " + fmtBytes(totalBytes) +
        " · " + (speed.val ? fmtBytes(speed.val) + "/s" : "…") +
        (speed.val > 0 ? " · 剩余约 " + Math.max(1, Math.round((totalBytes - doneBytes) / speed.val)) + " 秒" : "");
      if (pendingFile !== undefined) $("runFile").textContent = pendingFile || "";
    }
    function setProgress(phase, curFile, force) {
      var changed = phase !== pendingPhase;
      pendingPhase = phase;
      if (curFile !== undefined) pendingFile = curFile;
      if (changed) log("[阶段] " + phase, phase === "异常中断" ? "lg-err" : "lg-skip");
      if (force || changed || Date.now() - lastPaint >= 200) paintProgress();
      else if (paintTimer === null) paintTimer = setTimeout(paintProgress, 200);
    }
    setProgress("准备…", "");

    function tickSpeed(loadedNow) {
      var now = Date.now();
      speed.bytes += loadedNow;
      if (now - speed.last >= 1000) {
        var v = speed.bytes * 1000 / (now - speed.last);
        speed.val = speed.val ? speed.val * 0.4 + v * 0.6 : v;
        speed.last = now; speed.bytes = 0;
      }
    }

    function uploadOne(item) {
      var rel = item[0];
      var ent = state.fileMap[rel];
      var size = ent.size, mtime = ent.mtime;
      var isNative = state.sourcePath && !ent.file && !getPcFs();
      var nativeCommitted = false;
      var url = "api/jobs/" + job.id + "/data?path=" + encodeURIComponent(rel) +
        "&generation=" + encodeURIComponent(generation) + "&offset=";
      // 分块读取只读到计划长度，源文件增长时也可能读满，提交前必须再核对。
      function checkChunkSource() {
        if (!state.sourcePath || ent.file || (isNative && size > 0)) return Promise.resolve();
        return verifyPcSource(getBridge(), ent.abs, size, mtime);
      }
      return checkChunkSource().then(function () {
        if (isNative || (state.sourcePath && !state.isResuming)) return 0;
        return api("GET", "api/jobs/" + job.id + "/part?path=" + encodeURIComponent(rel) +
          "&generation=" + encodeURIComponent(generation))
          .then(function (d) { return (d && d.size && d.size <= size) ? d.size : 0; })
          .catch(function (e) {
            if (e && e.data && e.data.reason === "transfer_stale") throw e;
            return 0;
          });
      })
        .then(function (offset) {
          if (offset > 0) log("续传 @" + fmtBytes(offset) + " " + rel, "lg-skip");
          doneBytes += offset;
          // 0 字节文件也要 PUT 一个空 .part，否则 commit 会报「分块数据不存在」
          if (size === 0) {
            return withRetry(function () {
              return xhrPut(url + 0, new Blob([]), null);
            }, rel);
          }
          // Native data stays in an isolated staging file until NAS reconciliation.
          // Never fall back to the shared, unbounded getPcFileStream channel.
          if (isNative) {
            log("原生直传 " + fmtBytes(size) + " " + rel, "lg-skip");
            var speedProbe = (function () {
              var lastSeen = offset || 0;   // 直传回调给累计值，差分后才可进速度统计
              return {
                tick: function (p) {
                  if (p && typeof p.transferred === "number") {
                    var delta = Math.max(0, p.transferred - lastSeen);
                    lastSeen = p.transferred;
                    tickSpeed(delta);
                    setProgress("上传中", rel + "（" + fmtBytes(p.transferred) + "）");
                  }
                },
                // 主进程进度 IPC 有 1 秒节流：小文件几百毫秒传完，可能一个进度事件都
                // 没发就 finish——速度永远显示"…"。完成时补记未上报的尾部字节。
                settle: function () {
                  var rest = Math.max(0, size - lastSeen);
                  if (rest > 0) tickSpeed(rest);
                }
              };
            })();
            return uploadViaNative(job, ent, rel, size, mtime, offset,
              function (p) { speedProbe.tick(p); }, generation)
              .then(function () {
                nativeCommitted = true;
                speedProbe.settle();
                doneBytes += size - offset;
                setProgress("上传中", rel);
              });
          }
          // 无原生桥（纯浏览器模式）：File 对象切片直读，不经 getPcFileStream
          function chunkLoop(off) {
            if (state.cancel) return Promise.reject({ cancelled: true });
            if (off >= size) return Promise.resolve();
            var end = Math.min(off + CHUNK_SIZE, size);
            var base = off;
            return Promise.resolve(readEntryChunk(ent, base, end)).then(function (blob) {
              if (blob.size !== end - base) throw new Error("读取的文件分块长度不符，请重新扫描目录");
              return withRetry(function () {
                return xhrPut(url + base, blob, function (loaded) {
                  tickSpeed(loaded);
                  setProgress("上传中", rel + "（" + fmtBytes(loaded) + "）");
                });
              }, rel);
            }).then(function () {
              doneBytes += end - base;
              setProgress("上传中", rel);
              return chunkLoop(end);
            });
          }
          return chunkLoop(offset);
        })
        .then(function () {
          if (nativeCommitted) return;
          return withRetry(function () {
            return checkChunkSource().then(function () {
              return api("POST", "api/jobs/" + job.id + "/commit",
                { p: rel, s: size, m: mtime, generation: generation });
            });
          }, "确认文件 " + rel);
        })
        .then(function () {
          okCount++;
          log("✓ " + rel, "lg-ok");
        });
    }

    function tombstoneAll() {
      var paths = plan.deleted.slice();
      function batch() {
        if (state.cancel || !paths.length) return Promise.resolve();
        var cur = paths.splice(0, 200);
        return withRetry(function () {
          return api("POST", "api/jobs/" + job.id + "/deleted",
            { paths: cur, mode: delMode, generation: generation });
        }, "处理删除").then(function (res) {
          (res || []).forEach(function (r) {
            if (r.status === "renamed") {
              delCount++;
              log("⟲ " + r.p + " → " + (r.archive || r.p + ".del"), "lg-del");
            } else if (r.status === "deleted") { delCount++; log("✂ 已删除 " + r.p, "lg-err"); }
          });
          return batch();
        });
      }
      return batch();
    }

    var chain = Promise.resolve();
    if (applyDel) {
      chain = chain.then(function () {
        setProgress("标记删除…", plan.deleted.length + " 个文件");
        return tombstoneAll();
      });
    }
    if (Object.keys(plan.type_archives || {}).length) {
      chain = chain.then(function () {
        setProgress("整理目标目录…", "先将冲突的旧文件或目录改名保留，再继续上传");
        return withRetry(function () {
          return api("POST", "api/jobs/" + job.id + "/prepare-paths",
            { run_id: state.resumeRunId, generation: generation });
          }, "保留旧文件或目录");
      });
    }
    // Prepare every acknowledged batch before starting native workers.
    if (state.sourcePath && !getPcFs() && plan.upload.length) {
      chain = chain.then(function () {
        setProgress("准备目录…", "");
        var batches = Math.ceil(plan.upload.length / MKDIRS_BATCH_MAX);
        log("[准备目录] 共 " + batches + " 批，" + MKDIRS_CONCURRENCY + " 批并发；每批最多 " +
          MKDIRS_BATCH_MAX + " 个文件路径", "lg-skip");
        return prepareNativeDirectories(job, plan.upload, function (n, total, info) {
          var text = "已完成 " + info.completed + " / " + info.batches + " 批；累计处理 " +
            n + " / " + total + " 个文件路径";
          setProgress("准备目录…", text);
          log("[准备目录] 批次 " + info.batch + " / " + info.batches + " 完成；" + text, "lg-skip");
        }, generation)
          .then(function (r) {
            log("[准备目录] 全部完成，新增 " + r.created + " 个目标父目录", "lg-ok");
          });
      });
    }
    chain = chain.then(function () {
      if (plan.upload.length) {
        log("[上传] 待传 " + plan.upload.length + " 个文件，" + UPLOAD_CONCURRENCY + " 文件并发", "lg-skip");
      }
      var queue = plan.upload.slice();
      function worker() {
        if (state.cancel || planError || !queue.length) return Promise.resolve();
        var item = queue.shift();
        setProgress("上传中", item[0]);
        return uploadOne(item).catch(function (e) {
          if (e && e.cancelled) return;
          if (e && e.data && e.data.reason === "transfer_stale") {
            planError = e;
            state.cancel = true;
            abortAllUploads();
            return;
          }
          failed.push(item[0]);
          log("✗ " + item[0] + " — " + (e.message || e), "lg-err");
        }).then(worker);
      }
      var workers = [];
      // 不要用 queue.length 当循环条件：worker() 同步 shift 会让队列中途变短，
      // 固定启动槽位，避免小队列少启动 worker。
      for (var w = 0; w < UPLOAD_CONCURRENCY; w++) workers.push(worker());
      return Promise.all(workers).then(function () { if (planError) throw planError; });
    });

    chain.catch(function (e) {
      if (e && e.cancelled) { state.cancel = true; return; }
      throw e;
    }).then(function () {
      var elapsed = Date.now() - t0;
      setProgress("收尾校验中…", "正在确认备份结果，请等待服务端校验完成", true);
      return finishAndWait(job, {
        run_id: state.resumeRunId,
        generation: generation,
        uploaded: okCount, uploaded_bytes: doneBytes, skipped: plan.skipped,
        adopted: plan.adopted || 0,
        deleted: delCount, failed: failed.length, elapsed_ms: elapsed,
        cancelled: state.cancel,
        prune_excluded: $("chkPruneExcluded").checked && (plan.excluded_kept || 0) > 0
      }).then(function (entry) {
        if (!entry || ["ok", "partial", "cancelled"].indexOf(entry.status) < 0) {
          throw new Error("服务端尚未确认备份结果，请刷新后检查");
        }
        if (entry.status === "partial" && !failed.length) throw new Error("仍有未完成文件，可再次继续备份");
        state.cancel = entry.status === "cancelled" || !!entry.cancelled;
        if (entry.status === "ok") { state.resumeRunId = null; state.resumeInfo = null; }
        else if (state.resumeInfo) state.resumeInfo.needsRefresh = true;
        setProgress(state.cancel ? "已取消" : (failed.length ? "部分失败" : "完成"), "", true);
      });
    }).then(function () {
      state.running = false;
      renderDone(okCount, delCount, failed, plan, state.cancel, Date.now() - t0);
      loadJobs();
    }).catch(function (e) {
      if (state.resumeInfo) state.resumeInfo.needsRefresh = true;
      var message = e && e.message || String(e);
      setProgress("异常中断", "", true);
      log("[异常] " + message, "lg-err");
      clearTimeout(paintTimer);
      $("btnCancel").disabled = true;
      state.running = false;
      state.plan = null;
      $("btnRun").disabled = false;
      $("btnRun").textContent = "重新核对进度";
      $("btnRun").onclick = reopenBackup;
      renderDone(okCount, delCount, failed, plan, false, Date.now() - t0, message);
      loadJobs();
      toast("备份异常中断：" + message, true);
    });
  }

  function reopenBackup() {
    // 中断后可能有文件或收尾请求已在 NAS 上完成，不能直接重放旧计划。
    var pick = { job: state.job, token: state.pickToken };
    loadJobs().then(function (jobs) {
      if (!currentPick(pick) || $("view-backup").hidden) return;
      if (!jobs) { toast("无法读取任务，请检查连接后重试", true); return; }
      var fresh = jobs.find(function (job) { return job.id === pick.job.id; });
      if (!fresh) { toast("任务已不存在", true); show("view-jobs"); return; }
      // 收尾成功后 NAS 会移除续传记录。仅用本次收尾请求的回执确认成功。
      var pending = state.finishPending, last = fresh.last_stats;
      var completed = !fresh.resume_available && pending && pending.jobId === fresh.id &&
        pending.runId && pending.runId === state.resumeRunId &&
        last && last.status === "ok" && last.job_id === fresh.id &&
        last.run_id === pending.runId && last.request_id === pending.stats.request_id;
      openBackup(fresh);
      if (completed) {
        state.finishPending = null;
        $("stepPick").hidden = true;
        renderDone(last.uploaded, last.deleted, [], last, false, last.elapsed_ms);
      }
    });
  }

  function renderDone(okCount, delCount, failed, plan, cancelled, elapsed, error) {
    $("stepDone").hidden = false;
    $("stepDone").scrollIntoView({ behavior: "smooth", block: "nearest" });
    $("btnDoneAgain").textContent = error ? "重新核对进度" : "再备份一次";
    $("doneTag").textContent = error ? "异常中断" : cancelled ? "已取消" : (failed.length ? "部分失败" : "成功");
    $("doneTag").className = "pill " + (cancelled ? "warn" : error || failed.length ? "danger" : "ok");
    $("donePills").innerHTML =
      '<span class="pill ok">上传 ' + okCount + " 个</span>" +
      (plan.adopted ? '<span class="pill ok">认领 ' + plan.adopted + " 个</span>" : "") +
      '<span class="pill">跳过 ' + plan.skipped + " 个</span>" +
      '<span class="pill danger">标记删除 ' + delCount + " 个</span>" +
      '<span class="pill warn">耗时 ' + Math.round(elapsed / 1000) + " 秒</span>";
    var detail = failed.length ? "失败 " + failed.length + " 个：" + failed.slice(0, 10).join("；") +
      (failed.length > 10 ? " 等" : "") : "";
    $("doneFailed").hidden = !error && !detail;
    $("doneFailed").textContent = [error, detail].filter(Boolean).join("。");
  }

  /* ── 历史与文件浏览 ────────────────────── */

  function openHistory(job) {
    state.job = job;
    $("histJobName").textContent = job.name + " · " + job.destination;
    show("view-history");
    api("GET", "api/jobs/" + job.id + "/history").then(function (list) {
      if (!list || !list.length) {
        $("histBody").innerHTML = '<p class="empty">还没有备份记录</p>';
        return;
      }
      var rows = list.slice().reverse().map(function (h) {
        return "<tr>" +
          "<td>" + fmtTime(h.ts) + "</td>" +
          "<td>上传 " + h.uploaded + "</td>" +
          "<td>跳过 " + h.skipped + "</td>" +
          "<td>删除标记 " + h.deleted + "</td>" +
          "<td>" + fmtBytes(h.uploaded_bytes) + "</td>" +
          "<td>" + Math.round(h.elapsed_ms / 1000) + "s</td>" +
          '<td><span class="pill ' + (h.status === "ok" ? "ok" : "warn") + '">' +
            (h.status === "ok" ? "成功" : h.status === "partial" ? "未完成" : "取消") + "</span></td>" +
          "</tr>";
      }).join("");
      $("histBody").innerHTML =
        '<table class="tbl"><thead><tr><th>时间</th><th>上传</th><th>跳过</th><th>删除标记</th>' +
        "<th>流量</th><th>耗时</th><th>状态</th></tr></thead><tbody>" + rows + "</tbody></table>";
    }).catch(function (e) {
      $("histBody").innerHTML = '<p class="empty">' + esc(e.message) + "</p>";
    });
  }

  function openBrowse(job, sub) {
    state.job = job;
    state.browseSub = sub || "";
    $("brJobName").textContent = job.name + " · " + job.destination;
    show("view-browse");
    api("GET", "api/jobs/" + job.id + "/browse" + (state.browseSub ? "?sub=" + encodeURIComponent(state.browseSub) : ""))
      .then(function (list) {
        renderCrumbs(job, state.browseSub);
        if (!list || !list.length) {
          $("brBody").innerHTML = '<p class="empty">空目录（还没有备份数据）</p>';
          return;
        }
        $("brBody").innerHTML = list.map(function (e) {
          if (e.dir) {
            var sub2 = (state.browseSub ? state.browseSub + "/" : "") + e.name;
            return '<div class="br-row"><span class="name dir" data-sub="' + esc(sub2) + '">📁 ' +
              esc(e.name) + '</span><span class="size">—</span><span></span></div>';
          }
          var p = (state.browseSub ? state.browseSub + "/" : "") + e.name;
          return '<div class="br-row"><span class="name">' + esc(e.name) + "</span>" +
            (e.del ? '<span class="tag-del">.del</span>' : "<span></span>") +
            '<span class="size">' + fmtBytes(e.size) + " · " + new Date(e.mtime * 1000).toLocaleDateString() + "</span>" +
            '<a class="dl" href="' + esc(apiUrl("api/jobs/" + job.id + "/download?path=" + encodeURIComponent(p))) +
            '">下载</a></div>';
        }).join("");
        $("brBody").querySelectorAll(".name.dir").forEach(function (el) {
          el.addEventListener("click", function () { openBrowse(job, el.dataset.sub); });
        });
      })
      .catch(function (e) {
        $("brBody").innerHTML = '<p class="empty">' + esc(e.message) + "</p>";
      });
  }

  function renderCrumbs(job, sub) {
    var parts = sub ? sub.split("/") : [];
    var html = '<a data-sub="">根目录</a>';
    var acc = "";
    parts.forEach(function (p) {
      acc = acc ? acc + "/" + p : p;
      html += '<span class="sep">/</span><a data-sub="' + esc(acc) + '">' + esc(p) + "</a>";
    });
    $("brCrumbs").innerHTML = html;
    $("brCrumbs").querySelectorAll("a").forEach(function (a) {
      a.addEventListener("click", function () { openBrowse(job, a.dataset.sub); });
    });
  }

  /* ── 原生目录读取（桌面 App electronAPI 桥接） ────────────── */
  // 合同（探测台 v3-v5 真机实测）：
  //   getPcFileList({pcPath,tag}, prog, done, fail) → done({folders:[],files:[{fullPath,size,...}]})
  //     一次调用递归返回整树；files[] 无 mtime
  //   getPcFileStats({filepath,tag}, cb) → cb(fs.Stats{mtimeMs,...})   ← 字段是 filepath 不是 path！
  //   getDropFilePaths([...File]) → [绝对路径]                          ← 必须喂真数组
  //   getPcFileStream(path, start, onData, onEnd, onError) → 从 start 流到 EOF
  // 所有调用按 invoke 语义防御：promise 可能先回 undefined、结果稍后走回调。

  // 主应用把 electronAPI 塞进微前端 globalData 时经过结构化克隆，函数成员会被剥掉，
  // 插件侧拿到的是只剩数据字段的空壳。旧版 getBridge 每次重新解析且 globalData 优先，
  // 一旦 App 填充了 globalData，扫描时用的真 preload 对象就会被空壳顶替——
  // 表现为「列目录能用、upLoadToNas 判大文件失败」的割裂。故：真对象优先 + 健全性校验 + 缓存命中结果。
  function bridgeUsable(b) {
    // getPcFileStream 不再是必需项（通道已废弃）；openFileDialog 用于目录选择
    return !!(b && typeof b === "object" &&
      typeof b.getPcFileList === "function" &&
      typeof b.upLoadToNas === "function");
  }

  var _bridge = undefined;
  function getBridge() {
    if (_bridge !== undefined) return _bridge;
    var candidates = [];
    try {
      var rw = window.__MICRO_APP_WINDOW__ && window.__MICRO_APP_WINDOW__.rawWindow;
      if (rw) {
        for (var k in rw) {
          try { if (rw[k] && rw[k].electronAPI) candidates.push(rw[k].electronAPI); } catch (e) {}
        }
      }
    } catch (e) {}
    try { if (window.electronAPI) candidates.push(window.electronAPI); } catch (e) {}
    try {
      for (var i = 0; i < window.frames.length; i++) {
        try { if (window.frames[i] && window.frames[i].electronAPI) candidates.push(window.frames[i].electronAPI); } catch (e) {}
      }
    } catch (e) {}
    try {
      var g = window.microApp ? window.microApp.getGlobalData() : null;
      if (g && g.electronAPI) candidates.push(g.electronAPI);
    } catch (e) {}
    for (var j = 0; j < candidates.length; j++) {
      if (bridgeUsable(candidates[j])) return (_bridge = candidates[j]);
    }
    return null;   // 不缓存失败：桥可能稍后才被注入，下次调用再找
  }

  function nativeListDir(api, pcPath) {
    return new Promise(function (resolve, reject) {
      var done = false;
      var timer = setTimeout(function () { bad(new Error("目录读取超时")); }, 600000);
      function ok(v) { if (!done) { done = true; clearTimeout(timer); resolve(v); } }
      function bad(e) { if (!done) { done = true; clearTimeout(timer); reject(e instanceof Error ? e : new Error("目录读取失败")); } }
      try {
        var r = api.getPcFileList({ pcPath: pcPath, tag: "lst_" + Date.now() },
          function () {}, ok, bad);
        if (r && typeof r.then === "function") {
          r.then(function (v) { if (v !== undefined) ok(v); }).catch(bad);
        }
      } catch (e) { bad(e); }
    });
  }

  function nativeStat(api, absPath, cancellable) {
    return new Promise(function (resolve, reject) {
      var done = false, timer;
      function fin(v, error) {
        if (done) return;
        done = true;
        clearTimeout(timer);
        var index = _activeRequests.indexOf(cancel);
        if (index >= 0) _activeRequests.splice(index, 1);
        if (error) reject(error);
        else if (v && typeof v.mtimeMs === "number") resolve(v);
        else reject(new Error("stat 无结果"));
      }
      function cancel() { fin(null, { cancelled: true }); }
      if (cancellable) {
        if (state.cancel) { cancel(); return; }
        _activeRequests.push(cancel);
      }
      timer = setTimeout(function () { fin(null, new Error("stat 超时")); }, 30000);
      try {
        var r = api.getPcFileStats({ filepath: absPath, tag: "st_" + Math.random().toString(36).slice(2, 8) }, fin);
        if (r && typeof r.then === "function") {
          r.then(function (v) { if (v !== undefined) fin(v); }).catch(function (e) { fin(null, e); });
        }
      } catch (e) { fin(null, e); }
    });
  }

  function verifyPcSource(bridge, absPath, size, mtime) {
    return nativeStat(bridge, absPath, true).then(function (st) {
      if (st.size !== size || Math.abs(Math.floor(st.mtimeMs) - mtime) > 1) {
        var changed = new Error("PC 文件已变化，请重新扫描目录");
        changed.status = 409;
        throw changed;
      }
    });
  }

  // 有限并发映射（stat 补 mtime 用）；fn 返回 Promise，失败位记 null
  function mapLimit(items, limit, fn) {
    var ret = new Array(items.length);
    var idx = 0, active = 0, left = items.length;
    return new Promise(function (resolve) {
      function next() {
        if (left === 0) { resolve(ret); return; }
        while (active < limit && idx < items.length) {
          (function (i) {
            active++;
            Promise.resolve().then(function () { return fn(items[i], i); })
              .then(function (v) { ret[i] = v; }, function () { ret[i] = null; })
              .then(function () { active--; left--; next(); });
          })(idx++);
        }
      }
      if (!items.length) resolve(ret);
      else next();
    });
  }

  function toBytes(v) {
    if (!v) return null;
    if (v instanceof ArrayBuffer) return new Uint8Array(v);
    if (ArrayBuffer.isView(v)) return new Uint8Array(v.buffer, v.byteOffset, v.byteLength);
    if (v.type === "Buffer" && v.data) return new Uint8Array(v.data);
    return null;
  }

  var _pcFs;
  function getPcFs() {
    if (_pcFs !== undefined) return _pcFs;
    var loaders = [];
    try { if (typeof require === "function") loaders.push(require); } catch (e) {}
    try { if (typeof window.require === "function") loaders.push(window.require); } catch (e) {}
    try {
      var raw = window.__MICRO_APP_WINDOW__ && window.__MICRO_APP_WINDOW__.rawWindow;
      if (raw && typeof raw.require === "function") loaders.push(raw.require);
    } catch (e) {}
    for (var i = 0; i < loaders.length; i++) {
      try {
        var fs = loaders[i]("fs");
        if (fs && fs.promises && typeof fs.promises.open === "function") return (_pcFs = fs);
      } catch (e) {}
    }
    return (_pcFs = null);
  }

  async function readNodeChunk(fs, abs, off, len) {
    var handle = await fs.promises.open(abs, "r");
    try {
      var bytes = new Uint8Array(len), got = 0;
      while (got < len) {
        var result = await handle.read(bytes, got, len - got, off + got);
        if (!result.bytesRead) break;
        got += result.bytesRead;
      }
      return new Blob([bytes.subarray(0, got)]);
    } finally {
      await handle.close();
    }
  }

  function readPcChunk(api, abs, off, len, size, opts) {
    var fs = getPcFs();
    if (fs) return readNodeChunk(fs, abs, off, len);
    // getPcFileStream 通道禁用（无取消/无背压 + preload 每 chunk 一条 warn 转发，
    // 降级读大文件曾造成日志海啸）。无 Node fs 的环境一律拒绝。
    return Promise.reject(new Error("此环境无法分块读取 PC 文件，请重新选择目录"));
  }

  function readEntryChunk(ent, off, end) {
    if (ent.file) return Promise.resolve(ent.file.slice(off, end));
    return readPcChunk(getBridge(), ent.abs, off, end - off, ent.size, { allowLargeChunk: true });
  }

  var _webDavCredCache = null;
  function fetchWebDavCreds() {
    if (_webDavCredCache) return _webDavCredCache;
    _webDavCredCache = requestJson("/cgi-bin/luci/filemgr/get_pool_info", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    }, true).then(function (j) {
      var w = j && j.data && j.data.webDAV;
      if (!w) throw new Error("无法获取 WebDAV 凭证");
      return w;
    }).catch(function (e) {
      _webDavCredCache = null; // 失败可重试
      throw e;
    });
    return _webDavCredCache;
  }

  var _nativeTransfers = Object.create(null);
  function nativeNoop() {}

  // The host preload retains upload listeners. Keep only a small tag in its
  // callbacks; delete the corresponding task state and timers on every exit.
  function nativeCallbacks(tag) {
    return {
      progress: function (p) { var t = _nativeTransfers[tag]; if (t) t.progress(p); },
      done: function (st) { var t = _nativeTransfers[tag]; if (t) t.finish(null, st); },
      fail: function (e) {
        var t = _nativeTransfers[tag];
        if (t) t.finish(new Error("原生上传失败：" + (e && (e.message || e.code) || e)));
      }
    };
  }

  function waitNativeUpload(bridge, task, onProgress) {
    return new Promise(function (resolve, reject) {
      var tag = task.tag, idleTimer, totalTimer, lastBytes = 0, done = false, unsubscribe;
      function finish(err, stat) {
        if (done) return;
        done = true;
        clearTimeout(idleTimer); clearTimeout(totalTimer);
        delete _nativeTransfers[tag];
        if (typeof unsubscribe === "function") { try { unsubscribe(); } catch (e) {} }
        if (err) reject(err); else resolve(stat);
      }
      function stop(err) {
        err.transportUncertain = true;
        // Settle independently of an absent/late pause or upload callback.
        finish(err);
        try {
          if (typeof bridge.pauseUpload === "function") bridge.pauseUpload(tag, true, nativeNoop);
        } catch (e) {}
      }
      function timeout() { stop(new Error("原生上传长时间无进展或已超时，可再次继续备份")); }
      function armIdle() { clearTimeout(idleTimer); idleTimer = setTimeout(timeout, NATIVE_IDLE_MS); }
      _nativeTransfers[tag] = {
        finish: finish, stop: stop,
        progress: function (p) {
          var bytes = p && p.transferred;
          if (typeof bytes === "number" && bytes > lastBytes) {
            lastBytes = bytes; armIdle();
            if (onProgress) onProgress(p);
          }
        }
      };
      if (state.cancel) { stop({ cancelled: true }); return; }
      armIdle();
      totalTimer = setTimeout(timeout, NATIVE_TOTAL_MS);
      var callbacks = nativeCallbacks(tag);
      try {
        var result = bridge.upLoadToNas(task, callbacks.progress, callbacks.done, callbacks.fail, nativeNoop);
        if (typeof result === "function") {
          if (done) result(); else unsubscribe = result;
        }
        else if (result && typeof result.then === "function") result.catch(function (e) { finish(e); });
      } catch (e) { finish(e); }
    });
  }

  function uploadViaNative(job, ent, rel, size, mtime, offset, onProgress, generation) {
    generation = generation || (state.plan && state.plan.generation);
    var bridge = getBridge();
    if (!bridge || typeof bridge.upLoadToNas !== "function") {
      return Promise.reject(new Error("桌面端缺少原生上传接口，无法传输大文件"));
    }
    var info, nativeError;
    function checkSource() {
      return verifyPcSource(bridge, ent.abs, size, mtime);
    }
    return checkSource().then(function () {
      return withRetry(function () {
        return api("POST", "api/jobs/" + job.id + "/native-upload",
          { action: "prepare", p: rel, s: size, m: mtime, source: ent.abs,
            run_id: state.resumeRunId || "", generation: generation });
      }, "准备原生上传 " + rel);
    }).then(function (prepared) {
      info = prepared;
      if (!info || !/^[0-9a-f]{32}$/.test(info.token)) throw new Error("原生上传准备响应无效，请更新插件");
      if (info.uploaded) return;
      return fetchWebDavCreds().then(function (webDAV) {
        if (state.cancel) throw { cancelled: true };
        var root = (webDAV.poolRoot || "/pool0/data").replace(/\/$/, "") + "/.temp_upload_dir/";
        return waitNativeUpload(bridge, {
            sPath: ent.abs,
            dPath: root + info.temp_name,
            realdpath: root + info.ready_name,
            offset: 0,
            isNeedHead: false,
            reUse: false,
            tag: "pcb_" + info.token,
            webParam: JSON.stringify(webDAV),
            size: size,
            mtime: mtime || 0
          }, onProgress).catch(function (e) {
            if (e.cancelled || e.transportUncertain) throw e;
            _webDavCredCache = null;
            nativeError = e; // A full PUT can still be reconciled after MOVE failed.
          });
      });
    }).then(function () {
      return withRetry(function () {
        return checkSource().then(function () {
          return api("POST", "api/jobs/" + job.id + "/native-upload",
            { action: "finalize", p: rel, token: info.token, generation: generation });
        });
      }, "确认原生文件 " + rel).then(function (result) {
        if (!result || !result.committed) throw new Error("原生上传确认响应无效，请更新插件");
        return result;
      }).catch(function (e) {
          if (e.cancelled) throw e;
          if (nativeError) e.message = nativeError.message + "；" + e.message;
          throw e;
        });
    });
  }

  function sourceDirectory(path) {
    return path.replace(/\\/g, "/").replace(/\/+$/, "");
  }

  // 保存目录会撤销旧计划。先确认完整路径，若另一选择已保存则按最新来源重新判断。
  async function rememberNativeSource(pcPath, pick) {
    var job = pick.job;
    for (var attempt = 1; currentPick(pick); attempt++) {
      var previous = job.pc_path || "";
      var changed = previous && sourceDirectory(previous) !== sourceDirectory(pcPath);
      var selected = changed || !previous ? pcPath : previous;
      var body = { pc_path: selected, expected_pc_path: previous,
        selection_session: sourceSelectionSession, selection_seq: pick.token };
      if (changed) {
        var yes = await ask("切换备份目录？",
          "从「" + previous + "」切换到「" + selected + "」？切换后将重建清单，原计划无法继续。" +
          "相同相对路径的文件可能被覆盖，其他已有文件会保留。如需完整保留原备份，请使用新的目标目录。");
        if (!currentPick(pick)) return;
        if (!yes) {
          $("npPickPath").value = previous;
          if (job.resume_available) openBackup(job);
          return;
        }
        body.reset_source_manifest = true;
      }
      try {
        await api("PATCH", "api/jobs/" + job.id, body);
        return selected;
      } catch (error) {
        if (!currentPick(pick) || !error.data || error.data.reason !== "source_changed" || attempt >= RETRY_MAX) throw error;
        job.pc_path = error.data.pc_path;
      }
    }
  }

  // 原生读取入口：整树 → 排除过滤 → 并发补 mtime → 走既有比对流水
  function nativePick(pcPath, pick) {
    var job = state.job;
    var bridge = getBridge();       // 注意：不能叫 api——会遮蔽同名 HTTP 助手（踩过）
    if (!bridge) { toast("该功能需在桌面 App 内使用（当前浏览器请点上方「选择文件夹」）", true); return; }
    if (!pcPath) { toast("先填 PC 目录绝对路径，或把文件夹拖进框里取路径", true); return; }
    pick = pick || beginPick();
    if (!currentPick(pick)) return;
    if (state.browserResumeRequested) { $("dirInput").click(); return; }
    setPickStatus("正在读取目录：" + pcPath + " …");
    nativeListDir(bridge, pcPath).then(function (data) {
      if (!currentPick(pick)) return;
      if (!data || !Array.isArray(data.files)) throw new Error("目录读取结果无效，请重新选择");
      var files = data.files;
      var rootN = sourceDirectory(pcPath);
      var entries = [], seen = {}, skippedOut = 0;
      for (var i = 0; i < files.length; i++) {
        var full = files[i].fullPath || "";
        if (!full) continue;
        var norm = full.replace(/\\/g, "/");
        if (norm.indexOf(rootN + "/") !== 0) { skippedOut++; continue; }  // junction 逃逸出根的不收
        var rel = norm.slice(rootN.length + 1);
        if (!rel || rel.slice(-1) === "/") continue;
        if (isExcluded(rel, job.exclude || [])) continue;
        if (seen[rel]) continue;
        seen[rel] = 1;
        entries.push({ rel: rel, abs: full, size: files[i].size || 0, mtime: 0 });
      }
      entries.sort(function (a, b) { return a.rel < b.rel ? -1 : 1; });
      setPickStatus("正在读取文件时间戳… 0 / " + entries.length);
      var t0 = Date.now(), done = 0, statFail = 0, failSamples = [];
      return mapLimit(entries, 64, function (e) {
        if (!currentPick(pick)) return null;
        return nativeStat(bridge, e.abs).then(function (st) {
          e.size = st.size;
          // 必须截断到毫秒（与浏览器 File.lastModified 同口径）——
          // 四舍五入会与账本差 1ms，把约 1/4 的文件误判为变更（踩过：12711 个假变更）
          e.mtime = Math.floor(st.mtimeMs);
        }, function () {
          e.mtime = 0;   // stat 失败按 0：比对会当变更重传，方向安全
          statFail++;
          if (failSamples.length < 5) failSamples.push(e.abs);
        }).then(function () {
          done++;
          if (currentPick(pick) && (done % 2000 === 0 || done === entries.length)) {
            setPickStatus("正在读取文件时间戳… " + done + " / " + entries.length +
              "（" + ((Date.now() - t0) / 1000).toFixed(0) + "s）");
          }
        });
      }).then(function () {
        if (!currentPick(pick)) return;
        setPickStatus(null);
        if (statFail) {
          log("[目录读取] ⚠ " + statFail + " 个文件取不到 mtime（会被判变更重传）：" + failSamples.join(" | "), "lg-err");
        }
        var leaf = rootN.split("/").pop() || "目录";
        return rememberNativeSource(pcPath, pick).then(function (saved) {
          if (!saved || !currentPick(pick)) return;
          job.pc_path = saved;
          state.sourcePath = saved;
          finishPick(entries, leaf, "读取目录" + (statFail ? "（mtime 取不到 " + statFail + " 个）" : ""),
            files.length - entries.length - skippedOut, pick);
        });
      });
    }).catch(function (e) {
      if (!currentPick(pick)) return;
      setPickStatus(null);
      toast("读取目录失败：" + (e && e.message), true);
    });
  }

  function rejectMultipleFolders() {
    setPickStatus(null);
    toast("一次只能选择一个文件夹，请重新选择。", true);
  }

  // 原生目录选择框。preload 真实签名（反混淆 bridge.js 确认）：
  //   openFileDialog(onResult, type, extensions)
  //   → ipcRenderer.send("openFileDialog", type, extensions)
  //   → 结果 {canceled, filePaths} 从 "openFileDialog_replay" once 回传给 onResult。
  // 主进程按 type 分支：'folder' → [openDirectory, multiSelections]。
  // 旧版把 task 对象当第 1 参传，回调位是对象（replay 调用它即抛错）、type 也不命中
  // 任何分支，结果永远收不到——30 秒兜底超时报「没有捕获到选择结果」。
  var _browseBusy = false;
  function nativeBrowse() {
    if (state.running) { toast("正在传输，先取消再重新选目录", true); return; }
    if (state.browserResumeRequested) { $("dirInput").click(); return; }
    var bridge = getBridge();
    if (!bridge) { toast("「浏览…」需在桌面 App 内使用", true); return; }
    if (typeof bridge.openFileDialog !== "function") {
      toast("当前桌面端不支持目录选择框，请直接输入路径后点「确认」", true);
      return;
    }
    if (_browseBusy) return;   // dialog 回调是一次性 once，防重复弹框串结果
    var pick = beginPick();
    _browseBusy = true;
    var armed = false;
    function done() { _browseBusy = false; }
    try {
      bridge.openFileDialog(function (v) {
        armed = true;
        done();
        if (!currentPick(pick)) return;
        if (!v || v.canceled) { setPickStatus(null); return; }
        var paths = v.filePaths || v;
        if (Array.isArray(paths) && paths.length > 1) return rejectMultipleFolders();
        var p = extractWinPath(v);
        if (p) {
          $("npPickPath").value = p;
          toast("✓ 选目录成功：" + p);
          nativePick(p, pick);
        } else {
          toast("没有捕获到选择结果", true);
        }
      }, "folder");
    } catch (e) {
      done();
      toast("openFileDialog 抛异常：" + (e && e.message), true);
      return;
    }
    toast("已打开目录选择框——选好后自动开始读取");
    // 回调从未到达（主进程异常等）：解除占用，允许重试
    setTimeout(function () { if (!armed) done(); }, 60000);
  }

  // 从各种返回形状里挖 Windows 绝对路径
  function extractWinPath(v) {
    if (typeof v === "string" && /^[a-zA-Z]:\\/.test(v)) return v;
    if (Array.isArray(v)) {
      for (var i = 0; i < v.length; i++) {
        var p = extractWinPath(v[i]);
        if (p) return p;
      }
      return "";
    }
    if (v && typeof v === "object") {
      var keys = ["filePaths", "selections", "path", "sPath", "filePath", "dirPath", "folderPath", "paths"];
      for (var j = 0; j < keys.length; j++) {
        var p2 = extractWinPath(v[keys[j]]);
        if (p2) return p2;
      }
    }
    return "";
  }

  // 拖拽取绝对路径：必须喂真数组（FileList 本体无效）
  function nativeDropPaths(e) {
    var bridge = getBridge();
    if (!bridge) return [];
    var files = e.dataTransfer && e.dataTransfer.files;
    var arr = files ? Array.prototype.slice.call(files) : [];
    try {
      var r = bridge.getDropFilePaths(arr);
      return Array.isArray(r) ? r : [];
    } catch (err) {
      return [];
    }
  }

  /* ── 目录选择（input + 拖拽） ──────────── */

  function traverseEntry(entry, onFile) {
    // 递归读取拖入的目录项，返回 Promise<[{rel, file}]>
    return new Promise(function (resolve, reject) {
      function failed() { reject(new Error("无法读取 " + (entry.fullPath || entry.name) + "，请检查后重新选择目录")); }
      if (entry.isFile) {
        entry.file(function (f) {
          f._relPath = entry.fullPath.replace(/^\//, "");
          if (onFile) onFile();
          resolve([{ rel: f._relPath, file: f }]);
        }, failed);
      } else if (entry.isDirectory) {
        var reader = entry.createReader();
        var all = [];
        function readBatch() {
          reader.readEntries(function (batch) {
            if (!batch.length) {
              Promise.all(all).then(function (xs) { resolve([].concat.apply([], xs)); }, reject);
              return;
            }
            batch.forEach(function (e) {
              var pending = traverseEntry(e, onFile);
              pending.catch(function () {}); // Observe errors before the reader delivers its final batch.
              all.push(pending);
            });
            readBatch();
          }, failed);
        }
        readBatch();
      } else {
        resolve([]);
      }
    });
  }

  function initDropzone() {
    var dz = $("dropzone");
    var input = $("dirInput");

    dz.addEventListener("click", function (e) {
      // 输入框/按钮区域的点击不触发选择框
      if (e.target.closest && e.target.closest(".np-entry")) return;
      if (state.running) { toast("正在传输，先取消再重新选目录", true); return; }
      if (getBridge() && !state.browserResumeRequested) { nativeBrowse(); return; }
      setPickStatus("正在打开文件夹选择器——选择目录后，浏览器需要时间读取文件（大目录可能几十秒），期间界面可能短暂无响应，请耐心等待，不是死机…");
      input.click();
    });
    input.addEventListener("change", function () {
      if (!input.files || !input.files.length) { setPickStatus(null); return; }
      // input.files 是活的 FileList：必须先快照成数组再清空 value，
      // 否则分块筛选从第二块起读到 undefined（TypeError 链条中断）
      var picked = Array.prototype.slice.call(input.files);
      input.value = "";
      var pick = beginPick();
      if (!pick) return;
      var root = "";
      for (var i = 0; i < picked.length; i++) {
        var rp = picked[i].webkitRelativePath || picked[i].name;
        if (rp.indexOf("/") > 0) { root = rp.split("/")[0]; break; }
      }
      setPickStatus("正在读取目录（" + picked.length + " 个文件）…");
      setTimeout(function () {
        onPicked(picked, root || "目录", pick);
      }, 30);
    });

    // 经典拖拽：读 File 对象走 webkitdirectory 同款流水
    function classicDrop(e, pick) {
      var items = e.dataTransfer && e.dataTransfer.items;
      if (!items || !items.length) return;
      var root = null;
      for (var i = 0; i < items.length; i++) {
        var entry = items[i].webkitGetAsEntry && items[i].webkitGetAsEntry();
        if (!entry) continue;
        if (root) return rejectMultipleFolders();
        root = entry;
      }
      if (!root) return;
      var found = 0, lastUpd = 0;
      var onFile = function () {
        if (!currentPick(pick)) return;
        found++;
        var now = Date.now();
        if (now - lastUpd > 200) {
          lastUpd = now;
          setPickStatus("正在读取拖入的目录…已发现 " + found + " 个文件");
        }
      };
      setPickStatus("正在读取拖入的目录…");
      traverseEntry(root, onFile).then(function (files) {
        if (!currentPick(pick)) return;
        onPicked(files.map(function (x) { return x.file; }), root.name, pick);
      }).catch(function (error) {
        if (!currentPick(pick)) return;
        setPickStatus(null);
        toast("读取目录失败：" + error.message, true);
      });
    }

    ["dragenter", "dragover"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); e.stopPropagation(); dz.classList.add("drag"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); e.stopPropagation(); dz.classList.remove("drag"); });
    });
    dz.addEventListener("drop", function (e) {
      var pick = beginPick();
      if (!pick) return;
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 1) return rejectMultipleFolders();
      // 桌面 App 内优先取绝对路径走原生读取，取不到回退经典读取。
      if (getBridge() && !state.browserResumeRequested) {
        var paths = nativeDropPaths(e);
        if (paths.length > 1) return rejectMultipleFolders();
        if (paths[0]) {
          $("npPickPath").value = paths[0];
          nativePick(paths[0], pick);
          return;
        }
      }
      classicDrop(e, pick);
    });
  }

  /* ── 绑定与启动 ────────────────────────── */

  function bind() {
    $("btnNewJob").addEventListener("click", function () { openJobModal(null); });
    $("btnResume").addEventListener("click", resumeBackup);
    $("btnResumeFresh").addEventListener("click", function () {
      invalidateSelection();
      state.resumeInfo = null;
      state.resumeRunId = null;
      state.browserResumeRequested = false;
      state.discardResumeOnRun = true;
      $("stepResume").hidden = true;
      $("stepPick").hidden = false;
    });
    $("btnJobSave").addEventListener("click", saveJobModal);
    $("btnJobCancel").addEventListener("click", function () { $("jobModal").hidden = true; });
    $("fJobSub").addEventListener("input", updateDestPreview);
    $("chkPruneExcluded").addEventListener("change", syncPruneWarn);
    $("btnBackJobs").addEventListener("click", backToJobs);
    $("btnBackFromHistory").addEventListener("click", function () { show("view-jobs"); });
    $("btnBackFromBrowse").addEventListener("click", function () { show("view-jobs"); });
    $("btnRepick").addEventListener("click", function () {
      if (state.running) { toast("正在传输，先取消再重新选目录", true); return; }
      beginPick();
      resetSteps();
    });
    $("btnCancel").addEventListener("click", function () {
      state.cancel = true;
      abortAllUploads();   // 立即断掉进行中的 PUT，不等当前文件传完
      $("btnCancel").disabled = true;
      log("正在取消传输，已完成的文件会保留…", "lg-err");
    });
    $("btnDoneBack").addEventListener("click", backToJobs);
    $("btnDoneAgain").addEventListener("click", reopenBackup);
    $("btnNativeConfirm").addEventListener("click", function () {
      nativePick($("npPickPath").value.trim());
    });
    // 「浏览…」按钮：openFileDialog 姿势实验（字符串占位回调避开 clone 限制）
    if ($("btnNativeBrowse")) {
      $("btnNativeBrowse").addEventListener("click", nativeBrowse);
    }
    if (!getBridge()) {
      $("npPickHint").textContent = "路径读取需桌面 App；当前浏览器请用上方「选择文件夹」";
    }
    initDropzone();
  }

  bind();
  api("GET", "api/config").then(function (c) { state.config = c || {}; })
    .catch(function () { state.config = {}; });
  loadJobs();

  // 调试/测试钩子（生产无影响）
  window.__pcb = { state: state, apiUrl: apiUrl, isExcluded: isExcluded, onPicked: onPicked, doScan: doScan };
})();

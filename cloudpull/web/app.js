const $ = (sel) => document.querySelector(sel);
const FILE_ICON = { true: "📁", false: "📄" };
let cfg = null;
const taskEls = new Map();

function human(n) {
  if (n === undefined || n === null) return "-";
  n = Number(n);
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function toast(msg) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

/* ------------------------------------------------------------ file browser */
function parentOf(p) {
  const clean = p.replace(/\/+$/, "");
  const idx = clean.lastIndexOf("/");
  return idx <= 0 ? "/" : clean.slice(0, idx);
}

function renderBreadcrumb(p) {
  const el = $("#breadcrumb");
  el.innerHTML = "";
  const parts = p.split("/").filter(Boolean);
  let acc = "";
  const root = document.createElement("a");
  root.textContent = "根目录";
  root.href = "#";
  root.onclick = (e) => { e.preventDefault(); loadPath("/"); };
  el.appendChild(root);
  parts.forEach((part) => {
    acc += "/" + part;
    const sep = document.createElement("span");
    sep.textContent = " / ";
    el.appendChild(sep);
    const a = document.createElement("a");
    a.textContent = part;
    a.href = "#";
    a.onclick = (e) => { e.preventDefault(); loadPath(acc); };
    el.appendChild(a);
  });
}

async function loadPath(path) {
  $("#path").value = path;
  renderBreadcrumb(path);
  const provider = $("#provider").value;
  const tbody = $("#files tbody");
  tbody.innerHTML = `<tr><td colspan="5" class="muted">加载中…</td></tr>`;
  try {
    const data = await api(`/api/files?provider=${encodeURIComponent(provider)}&path=${encodeURIComponent(path)}`);
    tbody.innerHTML = "";
    if (!data.items.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted">空目录</td></tr>`;
      return;
    }
    for (const item of data.items) {
      const tr = document.createElement("tr");
      const icon = document.createElement("td");
      icon.textContent = FILE_ICON[item.is_dir];
      const name = document.createElement("td");
      name.className = "name";
      const link = document.createElement("a");
      link.href = "#";
      link.textContent = item.name;
      link.onclick = (e) => {
        e.preventDefault();
        if (item.is_dir) loadPath(item.path);
        else download(item, false);
      };
      name.appendChild(link);
      const size = document.createElement("td");
      size.className = "num";
      size.textContent = item.is_dir ? "—" : human(item.size);
      const mod = document.createElement("td");
      mod.className = "muted";
      mod.textContent = (item.modified || "").replace("T", " ").slice(0, 19);
      const act = document.createElement("td");
      const btn = document.createElement("button");
      btn.className = "mini";
      btn.textContent = item.is_dir ? "下载整目录" : "下载";
      btn.onclick = () => download(item, item.is_dir);
      act.appendChild(btn);
      tr.append(icon, name, size, mod, act);
      tbody.appendChild(tr);
    }
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="5" class="error">${err.message}</td></tr>`;
  }
}

async function download(item, forceRecursive) {
  const recursive = forceRecursive || $("#recursive").checked;
  try {
    const res = await api("/api/download", {
      method: "POST",
      body: {
        provider: $("#provider").value,
        path: item.path,
        output: $("#outdir").value.trim(),
        recursive,
      },
    });
    toast(`已加入队列：${res.enqueued} 个文件`);
  } catch (err) {
    toast("入队失败：" + err.message);
  }
}

/* -------------------------------------------------------------------- queue */
function ensureTaskEl(task) {
  let el = taskEls.get(task.id);
  if (el) return el;
  el = document.createElement("div");
  el.className = "task";
  el.innerHTML = `
    <div class="task-head">
      <span class="tname"></span>
      <span class="tstatus"></span>
      <button class="mini danger" title="取消">✕</button>
    </div>
    <div class="bar"><div class="fill"></div></div>
    <div class="meta"></div>`;
  el.querySelector("button").onclick = async () => {
    await api(`/api/tasks/${task.id}`, { method: "DELETE" }).catch(() => {});
  };
  taskEls.set(task.id, el);
  $("#tasks").prepend(el);
  return el;
}

function updateTask(task, progress) {
  const el = ensureTaskEl(task);
  el.querySelector(".tname").textContent = task.remote_path;
  el.querySelector(".tname").title = task.remote_path;
  const status = el.querySelector(".tstatus");
  status.textContent = task.status;
  status.className = "tstatus " + task.status;
  const done = progress ? progress.downloaded : task.downloaded;
  const total = (progress && progress.total) || task.size;
  const ratio = total ? Math.min(1, done / total) : (task.status === "done" ? 1 : 0);
  el.querySelector(".fill").style.width = (ratio * 100).toFixed(1) + "%";
  el.classList.toggle("failed", task.status === "failed");
  el.classList.toggle("done", task.status === "done" || task.status === "skipped");
  const parts = [];
  if (total) parts.push(`${human(done)} / ${human(total)} (${(ratio * 100).toFixed(1)}%)`);
  if (progress && progress.speed) parts.push(`${human(progress.speed)}/s`);
  if (progress && progress.segments_total > 1) {
    parts.push(`分片 ${progress.segments_done}/${progress.segments_total}`);
  }
  if (progress && progress.eta) parts.push(`剩余 ${Math.ceil(progress.eta)}s`);
  if (task.error) parts.push(task.error);
  el.querySelector(".meta").textContent = parts.join(" · ");
}

function applySnapshot(snap) {
  $("#summary").textContent =
    `↓ ${human(snap.total_speed)}/s · 运行 ${snap.counts.running || 0} · 排队 ${snap.counts.pending || 0} · 完成 ${snap.counts.done || 0} · 失败 ${snap.counts.failed || 0}`;
  $("#btn-pause").textContent = snap.paused ? "继续" : "暂停";
  const counts = $("#counts");
  counts.innerHTML = Object.entries(snap.counts)
    .map(([k, v]) => `<span class="pill ${k}">${k} ${v}</span>`)
    .join("");
  for (const task of snap.tasks) updateTask(task, snap.progress && snap.progress[task.id]);
}

/* ------------------------------------------------------------------- events */
function connectEvents() {
  const es = new EventSource("/api/events");
  es.onmessage = (msg) => {
    let ev;
    try { ev = JSON.parse(msg.data); } catch { return; }
    if (ev.type === "task.progress") {
      const el = taskEls.get(ev.task_id);
      if (el) {
        const total = ev.total || 0;
        const ratio = total ? Math.min(1, ev.downloaded / total) : 0;
        el.querySelector(".fill").style.width = (ratio * 100).toFixed(1) + "%";
        el.querySelector(".meta").textContent =
          `${human(ev.downloaded)} / ${human(total)} (${(ratio * 100).toFixed(1)}%) · ${human(ev.speed)}/s` +
          (ev.segments_total > 1 ? ` · 分片 ${ev.segments_done}/${ev.segments_total}` : "");
      }
    } else if (ev.type === "task.added" || ev.type === "task.updated" || ev.type === "task.done") {
      updateTask(ev.task);
    } else if (ev.type === "task.retry") {
      toast(`第 ${ev.attempt} 次重试：#${ev.task_id} ${ev.message}`);
    } else if (ev.type === "auth_error") {
      toast(`登录失效（${ev.provider}）：${ev.message}`);
    }
  };
  es.onerror = () => { /* 浏览器自动重连 */ };
}

async function refresh() {
  try { applySnapshot(await api("/api/status")); } catch { /* ignore */ }
}

async function init() {
  cfg = await api("/api/config");
  const sel = $("#provider");
  sel.innerHTML = "";
  for (const p of cfg.providers) {
    const opt = document.createElement("option");
    opt.value = p;
    opt.textContent = p;
    sel.appendChild(opt);
  }
  if (!cfg.providers.length) {
    sel.innerHTML = `<option value="">（未配置网盘）</option>`;
  }
  $("#outdir").placeholder = `本地输出目录（默认 ${cfg.download_dir}）`;
  $("#btn-go").onclick = () => loadPath($("#path").value.trim() || "/");
  $("#path").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#btn-go").click(); });
  sel.onchange = () => loadPath("/");
  $("#btn-pause").onclick = async () => {
    const paused = $("#btn-pause").textContent === "暂停";
    await api("/api/control", { method: "POST", body: { action: paused ? "pause" : "resume" } });
    refresh();
  };
  $("#btn-retry").onclick = async () => {
    const res = await api("/api/control", { method: "POST", body: { action: "retry_failed" } });
    toast(`已重新排队 ${res.requeued} 个任务`);
  };
  $("#speed").onchange = async () => {
    await api("/api/control", { method: "POST", body: { action: "speed_limit", rate: Number($("#speed").value) } });
    toast("限速已更新");
  };
  $("#btn-sync").onclick = async () => {
    const path = $("#path").value.trim() || "/";
    try {
      const res = await api("/api/sync", {
        method: "POST",
        body: { provider: sel.value, path, output: $("#outdir").value.trim(), dry_run: true },
      });
      toast(`计划下载 ${res.planned} 个文件（${human(res.bytes_to_download)}），本地已最新 ${res.counts.up_to_date || 0}`);
    } catch (err) { toast("同步失败：" + err.message); }
  };
  $("#btn-url").onclick = async () => {
    try {
      await api("/api/url", { method: "POST", body: { url: $("#url").value.trim(), output: $("#url-out").value.trim() } });
      toast("已加入直链下载队列");
      $("#url").value = ""; $("#url-out").value = "";
    } catch (err) { toast("失败：" + err.message); }
  };
  if (cfg.providers.length) loadPath("/");
  else {
    $("#files tbody").innerHTML = `<tr><td colspan="5" class="muted">请先在 config.toml 中配置网盘（参考 config.example.toml）</td></tr>`;
  }
  connectEvents();
  await refresh();
  setInterval(refresh, 2000);
}

init().catch((err) => toast("初始化失败：" + err.message));

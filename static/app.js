/* ==========================================================================
   火影情报社签到面板 · 前端逻辑（Vue 3 + Element Plus，全部数据来自真实接口）
   ========================================================================== */
const { createApp, reactive, ref, computed, nextTick, onMounted, watch } = Vue;
const { ElMessage, ElMessageBox } = ElementPlus;

const API = (p) => "/api" + p;
let TOKEN = localStorage.getItem("hyrz_token") || "";
let TREND_CHART = null;

function getToken() { return TOKEN; }
function setToken(t) {
  TOKEN = t || "";
  if (t) localStorage.setItem("hyrz_token", t);
  else localStorage.removeItem("hyrz_token");
}

function errText(j, status) {
  let d = (j && (j.detail !== undefined ? j.detail : j.message)) || "";
  if (Array.isArray(d)) {
    d = d.map((x) => {
      const loc = Array.isArray(x.loc) ? x.loc.filter((p) => p !== "body").join(".") : "";
      return (loc ? loc + "：" : "") + (x.msg || JSON.stringify(x));
    }).join("；");
  } else if (d && typeof d === "object") {
    d = JSON.stringify(d);
  }
  return String(d || ("HTTP " + status));
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (TOKEN) headers["Authorization"] = "Bearer " + TOKEN;
  let body = opts.body;
  if (body && !(body instanceof Blob) && typeof body !== "string") {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const res = await fetch(API(path), { method: opts.method || "GET", headers, body });
  if (res.status === 401 && !path.startsWith("/login")) {
    setToken("");
    location.reload();
    throw new Error("登录已过期");
  }
  const ctype = res.headers.get("content-type") || "";
  if (ctype.includes("application/json")) {
    const j = await res.json();
    if (!res.ok) throw new Error(errText(j, res.status));
    return j;
  }
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res;
}

function ageText(ts) {
  if (!ts) return "—";
  const t = Date.parse(String(ts).replace(" ", "T") + "+08:00");
  if (!isFinite(t)) return "—";
  const h = Math.max(0, (Date.now() - t) / 3600000);
  if (h < 1) return Math.round(h * 60) + " 分钟";
  if (h < 48) return h.toFixed(1) + " 小时";
  return Math.floor(h / 24) + " 天 " + Math.round(h % 24) + " 小时";
}

// 各渠道 token 寿命（来自接口/小程序源码实测）
function tokenLifeText(a, cred) {
  const plat = (a && a.platform) || (cred && cred.acctype) || "";
  if (plat === "wx") return "微信 access_token 24 小时 / refresh_token 30 天；每次执行前自动续期（超 12 小时就刷新），无需重新扫码";
  if (plat === "qc") return "QQ 授权 ticket：小程序内缓存 29 天，无 refresh_token 可续；失效后需重新扫码";
  if (plat === "qqmini") return "QQ 小程序会话票据：无 expires_in / refresh_token；失效后需重新扫码";
  return "未知渠道";
}

function fmtBytes(n) {
  if (n === null || n === undefined) return "—";
  n = Number(n);
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i ? 1 : 0) + " " + u[i];
}

const KIND_NAME = { sign: "签到礼包", task: "任务奖励", tier: "活跃度", welfare: "福利包", draw: "活跃度抽奖" };

function fmtLoad(v) {
  const n = Number(v);
  return isFinite(n) ? n.toFixed(2) : "—";
}
function platformName(p) {
  return { qc: "QQ/微信渠道", qqmini: "QQ 扫码", wxmini: "微信扫码", wx: "微信" }[p] || p || "—";
}
const TASK_NAME = {
  dynamicArticle: "动态/村口", goldHelper: "金币助手", scrollRecord: "浏览记录",
  actCalendar: "活动日历", wallpaper: "壁纸", ninja: "忍者", guestInfo: "访客信息",
  sign: "今日签到", readArticle: "阅读文章", like: "点赞", duel: "决斗场",
  active: "游戏内活跃", phone: "手机绑定",
};

const app = createApp({
  setup() {
    // ---------------- 基础状态 ----------------
    const token = ref(getToken());
    const loginPwd = ref("");
    const loginErr = ref("");
    const logging = ref(false);
    const page = ref("dashboard");
    const theme = ref(localStorage.getItem("hyrz_theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
    const navCollapsed = ref(false);
    const mobileNav = ref(false);
    const busy = ref(false);

    const navs = computed(() => [
      { key: "dashboard", ico: "◈", label: "仪表盘" },
      { key: "accounts", ico: "◉", label: "账号池", badge: dash.login_invalid && dash.login_invalid.length ? dash.login_invalid.length : 0 },
      { key: "proxies", ico: "⇄", label: "代理池" },
      { key: "tasks", ico: "◷", label: "任务中心" },
      { key: "rewards", ico: "✦", label: "奖励台账" },
      { key: "cards", ico: "▣", label: "卡密管理" },
      { key: "logs", ico: "≡", label: "日志中心" },
      { key: "config", ico: "⚙", label: "配置中心" },
      { key: "system", ico: "▤", label: "系统状态" },
      { key: "security", ico: "⛨", label: "安全" },
    ]);
    const titles = {
      dashboard: "仪表盘", accounts: "账号池", proxies: "代理池", tasks: "任务中心", rewards: "奖励台账", cards: "卡密管理",
      logs: "日志中心", config: "配置中心", system: "系统状态", security: "安全与审计",
    };
    const currentTitle = computed(() => titles[page.value] || "火影签到");
    const onlyMobile = computed(() => true);

    function go(k) { page.value = k; mobileNav.value = false; if (k === "dashboard") nextTick(renderTrend); }
    function applyTheme(t) {
      document.documentElement.setAttribute("data-theme", t);
      document.documentElement.classList.toggle("dark", t === "dark");
      localStorage.setItem("hyrz_theme", t);
    }
    function toggleTheme() {
      theme.value = theme.value === "dark" ? "light" : "dark";
      applyTheme(theme.value);
      nextTick(renderTrend);
    }
    applyTheme(theme.value);

    // ---------------- 登录 ----------------
    async function doLogin() {
      if (!loginPwd.value) return;
      logging.value = true; loginErr.value = "";
      try {
        const r = await api("/login", { method: "POST", body: { password: loginPwd.value } });
        setToken(r.token); token.value = r.token;
        loginPwd.value = "";
        await initAll();
      } catch (e) {
        loginErr.value = e.message || "登录失败";
      } finally { logging.value = false; }
    }
    async function doLogout() {
      try { await api("/logout", { method: "POST" }); } catch (e) {}
      setToken(""); token.value = ""; location.reload();
    }

    // ---------------- 仪表盘 ----------------
    const dash = reactive({ accounts: [], heatmap: [], next_runs: [], login_invalid: [] });
    const loadingDash = ref(false);
    const trendEl = ref(null);
    const now = ref(Date.now());
    setInterval(() => { now.value = Date.now(); }, 1000);

    const signedToday = computed(() => (dash.accounts || []).filter(a => a.signed === true).length);
    const todayRate = computed(() => {
      const total = dash.enabled_count || 0;
      if (!total) return 0;
      return Math.min(100, Math.round(((dash.today_success || 0) * 100) / total));
    });
    const rateColor = computed(() => (todayRate.value >= 90 ? "var(--accent)" : todayRate.value >= 60 ? "var(--warn)" : "var(--danger)"));
    const failedAccounts = computed(() => (dash.accounts || []).filter(a => a.last_result && a.last_result !== "success").slice(0, 8));
    const scheduleText = computed(() => {
      const s = (dash.config && dash.config.schedule) || {};
      if (!s.enabled) return "已关闭";
      return (s.time || "23:00") + "（重试 " + ((s.retries || []).join("/") || "无") + "）";
    });
    const nextRunText = computed(() => {
      const list = dash.next_runs || [];
      if (!list.length) return "—";
      const t = new Date(list[0].next_run.replace(" ", "T")).getTime();
      if (isNaN(t)) return list[0].next_run;
      let s = Math.max(0, Math.floor((t - now.value) / 1000));
      const h = Math.floor(s / 3600); s %= 3600;
      const m = Math.floor(s / 60); const sec = s % 60;
      return (h ? h + "h " : "") + m + "m " + sec + "s";
    });
    function heatClass(d) {
      const succ = d.success || 0, fail = d.fail || 0;
      if (fail > 0 && succ === 0) return "fail";
      if (succ >= 6) return "l4";
      if (succ >= 4) return "l3";
      if (succ >= 2) return "l2";
      if (succ >= 1) return "l1";
      return "";
    }

    async function loadDash() {
      loadingDash.value = true;
      try {
        const d = await api("/dashboard");
        Object.keys(dash).forEach(k => { if (!(k in d)) delete dash[k]; });
        Object.assign(dash, d);
        nextTick(renderTrend);
      } catch (e) { ElMessage.error("仪表盘加载失败：" + e.message); }
      finally { loadingDash.value = false; }
    }

    function renderTrend() {
      if (!trendEl.value || page.value !== "dashboard") return;
      if (!TREND_CHART) TREND_CHART = echarts.init(trendEl.value);
      const rows = (dash.trend || dash.heatmap || []).slice(-30);
      const dark = theme.value === "dark";
      TREND_CHART.setOption({
        grid: { left: 34, right: 14, top: 26, bottom: 24 },
        tooltip: { trigger: "axis" },
        legend: { show: true, right: 0, top: 0, itemWidth: 9, itemHeight: 9, textStyle: { color: dark ? "#b3b8c4" : "#5d5850", fontSize: 11 } },
        xAxis: {
          type: "category",
          data: rows.map(r => (r.date || "").slice(5)),
          axisLine: { lineStyle: { color: dark ? "#2e313b" : "#e4dfd6" } },
          axisLabel: { color: dark ? "#7d838f" : "#948d82", fontSize: 10 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: dark ? "#262932" : "#eeebe4" } },
          axisLabel: { color: dark ? "#7d838f" : "#948d82", fontSize: 10 },
        },
        series: [
          { name: "成功", type: "line", smooth: true, symbol: "none", data: rows.map(r => r.success || 0),
            itemStyle: { color: "#2f9e6f" }, color: "#2f9e6f",
            lineStyle: { width: 2.2, color: "#2f9e6f" }, areaStyle: { color: "rgba(47,158,111,.14)" } },
          { name: "失败", type: "line", smooth: true, symbol: "none", data: rows.map(r => r.fail || 0),
            itemStyle: { color: "#d9463f" }, color: "#d9463f",
            lineStyle: { width: 1.6, color: "#d9463f" } },
        ],
      }, true);
    }
    window.addEventListener("resize", () => { TREND_CHART && TREND_CHART.resize(); });

    // ---------------- 账号 ----------------
    const accounts = ref([]);
    const accTotal = ref(0);
    const loadingAcc = ref(false);
    const accQ = ref("");
    const accStatus = ref("");
    const accSort = ref("id");
    const accView = ref("card");
    const selectedIds = ref([]);

    async function loadAccounts() {
      loadingAcc.value = true;
      try {
        const q = new URLSearchParams();
        if (accQ.value) q.set("keyword", accQ.value);
        if (accStatus.value) q.set("status", accStatus.value);
        q.set("sort", accSort.value);
        const r = await api("/accounts?" + q.toString());
        accounts.value = r.accounts || [];
        accTotal.value = r.total || 0;
      } catch (e) { ElMessage.error("账号加载失败：" + e.message); }
      finally { loadingAcc.value = false; }
    }
    function onSelect(id, v) { toggleSelect(id, v); }
    function onTaskToggle(idx, v) { setTaskType(idx, v); }
    function toggleSelect(id, v) {
      const s = new Set(selectedIds.value);
      v ? s.add(id) : s.delete(id);
      selectedIds.value = [...s];
    }
    async function batch(action) {
      const ids = selectedIds.value;
      if (!ids.length) return ElMessage.warning("先选择账号");
      const label = { enable: "启用", disable: "停用", run: "执行", delete: "删除" }[action];
      try {
        await ElMessageBox.confirm(`确认${label} ${ids.length} 个账号？`, "批量操作", {
          confirmButtonText: "确认" + label, cancelButtonText: "取消", type: "warning",
        });
      } catch (e) { return; }
      try {
        await api("/accounts/batch", { method: "POST", body: { action, account_ids: ids } });
        ElMessage.success("已" + label);
        selectedIds.value = [];
        await loadAccounts(); await loadDash();
      } catch (e) { ElMessage.error("失败：" + e.message); }
    }
    async function runAccount(id) {
      try {
        await api(`/accounts/${id}/run`, { method: "POST" });
        ElMessage.success("已加入执行队列");
        setTimeout(() => { loadDash(); loadQueue(); }, 1800);
      } catch (e) { ElMessage.error("执行失败：" + e.message); }
    }
    async function toggleAccount(a) {
      try {
        const r = await api(`/accounts/${a.id}/toggle`, { method: "POST" });
        a.enabled = r.enabled;
        ElMessage.success(r.enabled ? "已启用" : "已停用");
        loadDash();
      } catch (e) { ElMessage.error("操作失败：" + e.message); }
    }
    async function delAccount(a) {
      try {
        await ElMessageBox.confirm(
          `确认删除账号「${a.remark || a.roleName || a.id}」？该操作不可撤销。`, "删除账号",
          { confirmButtonText: "确认删除", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      try {
        await api(`/accounts/${a.id}`, { method: "DELETE" });
        ElMessage.success("已删除");
        await loadAccounts(); await loadDash();
      } catch (e) { ElMessage.error("删除失败：" + e.message); }
    }

    // ---------------- 新建/编辑 ----------------
    const dlgAcc = ref(false);
    const saving = ref(false);
    const probing = ref(false);
    const probeMsg = ref("");
    const roles = ref([]);
    const accForm = reactive({
      id: null, remark: "", platform: "qc", area: "", platId: "", partition: "",
      roleId: "", roleName: "", enabledBool: true, cookie: "", cred: null, proxy_id: 0,
    });

    function openCreate() {
      Object.assign(accForm, { id: null, remark: "", platform: "qc", area: "", platId: "",
        partition: "", roleId: "", roleName: "", enabledBool: true, cookie: "", cred: null, proxy_id: 0 });
      roles.value = []; probeMsg.value = ""; dlgAcc.value = true;
    }
    function openEdit(a) {
      Object.assign(accForm, {
        id: a.id, remark: a.remark || "", platform: a.platform || "qc", area: a.area || "",
        platId: a.platId || "", partition: a.partition || "", roleId: a.roleId || "",
        roleName: a.roleName || "", enabledBool: !!a.enabled, cookie: "", cred: null,
        proxy_id: Number(a.proxy_id || 0),
      });
      roles.value = []; probeMsg.value = ""; dlgAcc.value = true;
    }
    function parseCookie(text) {
      const out = {};
      String(text || "").split(/[;,]\s*/).forEach(kv => {
        const i = kv.indexOf("=");
        if (i < 0) return;
        const k = kv.slice(0, i).trim(), v = kv.slice(i + 1).trim();
        if (k) {
          try { out[k] = decodeURIComponent(v); }
          catch (e) { out[k] = v; }
        }
      });
      return out;
    }
    function credentialIssue() {
      const raw = String(accForm.cookie || "").trim();
      if (!raw) return "";
      const c = parseCookie(raw);
      const missing = [];
      if (!(c.openid || c.openId)) missing.push("openid");
      if (!(c.access_token || c.accessToken)) missing.push("access_token");
      return missing.length ? "Cookie 不完整，缺少 " + missing.join("、") + "；已取消保存，原凭证未变化" : "";
    }
    function credFromForm() {
      const c = parseCookie(accForm.cookie);
      const openid = c.openid || c.openId;
      const access_token = c.access_token || c.accessToken;
      if (!openid || !access_token) return null;
      return {
        openid, access_token,
        acctype: c.acctype || (accForm.platform === "qc" ? "qc" : accForm.platform),
        appid: c.appid || (accForm.platform === "wxmini" ? "wx82dd7436af5db835" : "1104307008"),
        g_tk: 1842395457,
        area: accForm.area, platId: accForm.platId, partition: accForm.partition,
        roleId: accForm.roleId, roleName: accForm.roleName,
      };
    }
    async function probeRoles() {
      if (probing.value) return;
      const issue = credentialIssue();
      if (issue && accForm.cookie.trim()) return ElMessage.warning(issue.replace("；已取消保存，原凭证未变化", ""));
      const c = credFromForm();
      if (!c) return ElMessage.warning("先粘贴包含 openid 与 access_token 的 Cookie");
      probing.value = true; probeMsg.value = "";
      try {
        const r = await api("/accounts/probe", { method: "POST", body: {
          openid: c.openid, access_token: c.access_token, acctype: c.acctype, appid: c.appid } });
        roles.value = r.roles || [];
        probeMsg.value = `查到 ${roles.value.length} 个角色，点击选择`;
      } catch (e) { probeMsg.value = e.message; ElMessage.error(e.message); }
      finally { probing.value = false; }
    }
    function pickRole(r) {
      if (saving.value) return;
      accForm.area = r.area; accForm.platId = r.platId; accForm.partition = r.partition;
      accForm.roleId = r.roleId; accForm.roleName = r.roleName;
      if (!accForm.remark) accForm.remark = r.roleName;
      ElMessage.success("已选择 " + r.roleName);
    }
    async function saveAccount() {
      if (saving.value) return;
      const issue = credentialIssue();
      if (issue) return ElMessage.warning(issue);
      const editingId = accForm.id || null;
      const cred = credFromForm();
      const body = {
        remark: accForm.remark, platform: accForm.platform, area: accForm.area,
        platId: accForm.platId, partition: accForm.partition, roleId: accForm.roleId,
        roleName: accForm.roleName, enabled: accForm.enabledBool ? 1 : 0,
        credential: cred || null, proxy_id: Number(accForm.proxy_id || 0),
      };
      // 从读取原账号到确认再到提交全程持有保存锁，弹窗在此期间禁止关闭。
      saving.value = true;
      try {
        if (editingId) {
          let old;
          try { old = await api(`/accounts/${editingId}`); }
          catch (e) { return ElMessage.error("读取原账号失败：" + e.message); }
          if (!old.enabled && body.enabled) {
            try {
              await ElMessageBox.confirm(
                `账号「${old.remark || old.roleName || old.id}」当前已停用，重新启用后会参与每日定时签到。确认继续？`,
                "重新启用账号", { confirmButtonText: "启用并保存", cancelButtonText: "取消", type: "warning" });
            } catch (e) { return; }
          }
          if (old.login_invalid && cred) {
            try {
              await ElMessageBox.confirm(
                `账号「${old.remark || old.roleName || old.id}」旧凭证已失效。确认用新粘贴的凭证覆换并保存？`,
                "替换失效凭证", { confirmButtonText: "保存新凭证", cancelButtonText: "取消", type: "warning" });
            } catch (e) { return; }
          }
        }
        if (editingId) await api(`/accounts/${editingId}`, { method: "PUT", body });
        else await api("/accounts", { method: "POST", body });
        ElMessage.success("已保存");
        dlgAcc.value = false;
        await loadAccounts(); await loadDash();
      } catch (e) { ElMessage.error("保存失败：" + e.message); }
      finally { saving.value = false; }
    }
    function guardAccClose(done) { if (!saving.value) done(); }

    // ---------------- 代理池 ----------------
    // 接口只返回不含密码/凭据的出站端点；密码仅在新增/编辑弹窗的内存输入框中短暂存在。
    const proxyState = reactive({
      proxies: [], total: 0, bound_accounts: 0, total_accounts: 0,
      active_leases: [], counts: {}, health_enabled: true,
    });
    const proxyAccounts = ref([]);
    const loadingProxies = ref(false);
    const dlgProxy = ref(false);
    const proxySaving = ref(false);
    const checkingProxyId = ref(null);
    const togglingProxyId = ref(null);
    const proxyForm = reactive({
      id: null, name: "", scheme: "http", host: "", port: null, username: "",
      password: "", has_password: false, enabledBool: true, max_concurrency: 1,
      clear_password: false,
    });
    const dlgBindProxy = ref(false);
    const bindTarget = ref(null);
    const bindSelected = ref([]);
    const bindSaving = ref(false);
    const bindErrors = ref([]);

    const PROXY_SCHEMES = ["http", "https", "socks5", "socks5h"];
    function proxyStatusText(s) {
      return { healthy: "健康", degraded: "降级", unhealthy: "不健康", unknown: "未检测" }[s] || s || "未检测";
    }
    function proxyStatusTag(s) {
      return { healthy: "success", degraded: "warning", unhealthy: "danger", unknown: "info" }[s] || "info";
    }
    function proxyEndpoint(p) {
      return (p && (p.endpoint || `${p.scheme || "http"}://${p.host || ""}:${p.port || ""}`)) || "—";
    }
    function proxyName(id) {
      const p = proxyState.proxies.find(x => Number(x.id) === Number(id));
      return p ? (p.name || proxyEndpoint(p)) : ("#" + id);
    }
    function boundAccounts(id) {
      return proxyAccounts.value.filter(a => Number(a.proxy_id || 0) === Number(id));
    }
    function proxyBoundText(id) {
      const rows = boundAccounts(id);
      if (!rows.length) return "—";
      const names = rows.slice(0, 2).map(a => a.remark || a.roleName || ("#" + a.id));
      return names.join("、") + (rows.length > 2 ? ` 等 ${rows.length} 个` : `（${rows.length}）`);
    }
    function proxyBoundTitle(id) {
      return boundAccounts(id).map(a => `#${a.id} ${a.remark || a.roleName || "未命名"}`).join("，") || "尚未绑定账号";
    }
    function proxyAccountLabel(a) {
      let s = `#${a.id} · ${a.remark || a.roleName || "未命名"}`;
      if (a.remark && a.roleName && a.roleName !== a.remark) s += ` · ${a.roleName}`;
      if (!a.enabled) s += " · 账号已停用";
      s += a.proxy_id ? `（当前：${proxyName(a.proxy_id)}）` : "（当前：未绑定）";
      return s;
    }
    async function loadProxyAccounts() {
      try {
        const all = [];
        for (let p = 1; p <= 100; p++) {
          const r = await api(`/accounts?page=${p}&page_size=500`);
          const batch = r.accounts || [];
          all.push(...batch);
          if (!batch.length || all.length >= Number(r.total || 0)) break;
        }
        proxyAccounts.value = all;
        return true;
      } catch (e) { ElMessage.error("账号绑定关系加载失败：" + e.message); return false; }
    }
    async function loadProxies() {
      loadingProxies.value = true;
      try {
        const r = await api("/proxies");
        Object.assign(proxyState, {
          proxies: r.proxies || [], total: Number(r.total || 0),
          bound_accounts: Number(r.bound_accounts || 0), total_accounts: Number(r.total_accounts || 0),
          active_leases: r.active_leases || [], counts: r.counts || {},
          health_enabled: r.health_enabled !== false,
        });
      } catch (e) { ElMessage.error("代理池加载失败：" + e.message); }
      finally { loadingProxies.value = false; }
    }
    function resetProxyForm() {
      Object.assign(proxyForm, {
        id: null, name: "", scheme: "http", host: "", port: null, username: "",
        password: "", has_password: false, enabledBool: true, max_concurrency: 1,
        clear_password: false, has_username: false, clear_username: false,
      });
    }
    function openProxyCreate() {
      resetProxyForm();
      dlgProxy.value = true;
    }
    function openProxyEdit(p) {
      Object.assign(proxyForm, {
        id: p.id, name: p.name || "", scheme: p.scheme || "http", host: p.host || "",
        port: Number(p.port) || null, username: "", password: "",
        has_password: !!p.has_password, enabledBool: !!p.enabled,
        max_concurrency: Number(p.max_concurrency || 1), clear_password: false,
        has_username: !!p.has_username, clear_username: false,
      });
      dlgProxy.value = true;
    }
    async function saveProxy() {
      if (proxySaving.value) return;
      const host = String(proxyForm.host || "").trim();
      const port = Number(proxyForm.port);
      if (!host) return ElMessage.warning("请填写代理主机（仅 hostname / IP，不含协议或路径）");
      if (!Number.isInteger(port) || port < 1 || port > 65535) return ElMessage.warning("端口必须是 1–65535 的整数");
      if (!PROXY_SCHEMES.includes(proxyForm.scheme)) return ElMessage.warning("请选择支持的代理协议");
      const username = String(proxyForm.username || "").trim();
      const clearing = !!(proxyForm.id && proxyForm.has_password && proxyForm.clear_password);
      const clearingUsername = !!(proxyForm.id && proxyForm.has_username && proxyForm.clear_username);
      if (!clearing && proxyForm.password && !username && !(proxyForm.id && proxyForm.has_username && !clearingUsername))
        return ElMessage.warning("填写代理密码时必须填写用户名");
      // 请求与后续提示全部使用提交瞬间的快照，弹窗保存期间禁止关闭。
      const editingId = proxyForm.id || null;
      const payload = {
        name: String(proxyForm.name || "").trim(), scheme: proxyForm.scheme, host, port,
        enabled: proxyForm.enabledBool ? 1 : 0,
        max_concurrency: Math.max(1, Math.min(64, Number(proxyForm.max_concurrency || 1))),
      };
      // 后端不回传用户名；编辑时留空表示保持原用户名，不发送该字段。
      if (!editingId || username || clearingUsername) payload.username = username;
      if (editingId) {
        payload.clear_password = clearing;
        payload.clear_username = clearingUsername;
        if (proxyForm.password && !clearing) payload.password = proxyForm.password;
      } else payload.password = proxyForm.password || null;
      proxySaving.value = true;
      try {
        if (editingId) await api(`/proxies/${editingId}`, { method: "PUT", body: payload });
        else await api("/proxies", { method: "POST", body: payload });
        ElMessage.success(editingId ? "代理已更新" : "代理已新增，建议先执行连通性检测");
        dlgProxy.value = false;
        await Promise.all([loadProxies(), loadProxyAccounts(), loadAccounts(), loadDash()]);
      } catch (e) { ElMessage.error("保存失败：" + e.message); }
      finally { proxySaving.value = false; }
    }
    function guardProxyClose(done) { if (!proxySaving.value) done(); }
    async function toggleProxy(p) {
      if (togglingProxyId.value !== null) return;
      const enable = !p.enabled;
      togglingProxyId.value = p.id;
      try {
        if (!enable) {
          const bound = boundAccounts(p.id).length;
          const leases = (proxyState.active_leases || []).filter(l => Number(l.proxy_id) === Number(p.id)).length;
          try {
            await ElMessageBox.confirm(
              `停用代理「${p.name || proxyEndpoint(p)}」会立即作废 ${leases} 个活跃租约；绑定它的 ${bound} 个账号在改绑前无法执行。确认停用？`,
              "停用代理", { confirmButtonText: "确认停用", cancelButtonText: "取消", type: "warning" });
          } catch (e) { return; }
        }
        await api(`/proxies/${p.id}`, {
          method: "PUT",
          body: {
            name: p.name || "", scheme: p.scheme, host: p.host, port: Number(p.port),
            clear_password: false, enabled: enable ? 1 : 0,
            max_concurrency: Number(p.max_concurrency || 1),
          },
        });
        ElMessage.success(enable ? "代理已启用，建议重新检测" : "代理已停用，相关旧租约已作废");
        await loadProxies();
      } catch (e) { ElMessage.error("操作失败：" + e.message); }
      finally { togglingProxyId.value = null; }
    }
    async function checkProxy(p) {
      checkingProxyId.value = p.id;
      try {
        const r = await api(`/proxies/${p.id}/check`, { method: "POST" });
        const res = r.result || {};
        if (res.ok) ElMessage.success(`检测通过${res.latency_ms != null ? "，延迟 " + res.latency_ms + " ms" : ""}`);
        else ElMessage.error("检测失败：" + (res.error || "代理不可用"));
        await loadProxies();
      } catch (e) { ElMessage.error("检测失败：" + e.message); }
      finally { checkingProxyId.value = null; }
    }
    async function delProxy(p) {
      if (boundAccounts(p.id).length) return ElMessage.warning("仍有账号绑定该代理，请先改绑或解绑");
      try {
        await ElMessageBox.confirm(
          `确认删除代理「${p.name || proxyEndpoint(p)}」？删除后不可恢复。`, "删除代理",
          { confirmButtonText: "确认删除", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      try {
        await api(`/proxies/${p.id}`, { method: "DELETE" });
        ElMessage.success("代理已删除");
        await Promise.all([loadProxies(), loadProxyAccounts()]);
      } catch (e) { ElMessage.error("删除失败：" + e.message); }
    }
    let bindOpenSeq = 0;
    async function openBindProxy(p) {
      // 每次打开都拉取全量账号，避免把账号池当前搜索/筛选结果误当成全部账号。
      // 刷新失败或多次点击乱序返回时不打开陈旧绑定关系。
      const seq = ++bindOpenSeq;
      const ok = await loadProxyAccounts();
      if (seq !== bindOpenSeq) return;
      if (!ok) { proxyAccounts.value = []; return; }
      bindTarget.value = p;
      bindSelected.value = boundAccounts(p.id).map(a => a.id);
      bindErrors.value = [];
      dlgBindProxy.value = true;
    }
    function onBindToggle(id, checked) {
      const s = new Set(bindSelected.value);
      if (checked) s.add(id); else s.delete(id);
      bindSelected.value = [...s];
    }
    async function saveBindings() {
      if (bindSaving.value) return;
      const p = bindTarget.value;
      if (!p) return;
      const wanted = new Set(bindSelected.value);
      const changes = proxyAccounts.value.filter(a =>
        wanted.has(a.id) !== (Number(a.proxy_id || 0) === Number(p.id)));
      if (!changes.length) return ElMessage.info("绑定关系未变化");
      bindSaving.value = true;
      const targetId = Number(p.id);
      const toBind = [], toRebind = [], toUnbind = [];
      const label = a => `#${a.id} ${a.remark || a.roleName || "未命名"}`;
      for (const a of changes) {
        const oldId = Number(a.proxy_id || 0);
        if (wanted.has(a.id)) {
          if (oldId && oldId !== targetId) toRebind.push(label(a) + `（${proxyName(oldId)} → ${p.name || proxyEndpoint(p)}）`);
          else if (!oldId) toBind.push(label(a));
        } else if (oldId === targetId) toUnbind.push(label(a));
      }
      const lines = [];
      if (toRebind.length) lines.push(`改绑 ${toRebind.length} 个（旧代理活跃租约作废）：\n` + toRebind.join("\n"));
      if (toUnbind.length) lines.push(`解绑 ${toUnbind.length} 个（解绑后无法执行）：\n` + toUnbind.join("\n"));
      if (toBind.length) lines.push(`新增绑定 ${toBind.length} 个：\n` + toBind.join("\n"));
      if (toRebind.length || toUnbind.length) {
        try {
          await ElMessageBox.confirm(lines.join("\n\n") + "\n\n确认应用这些绑定变更？", "确认代理绑定变更",
            { confirmButtonText: "确认变更", cancelButtonText: "取消", type: "warning" });
        } catch (e) { bindSaving.value = false; return; }
      }
      bindErrors.value = [];
      let done = 0;
      const errors = [];
      try {
        for (const a of changes) {
          const bind = wanted.has(a.id);
          try {
            await api(`/accounts/${a.id}/proxy`, { method: "POST", body: { proxy_id: bind ? targetId : 0 } });
            done++;
          } catch (e) {
            errors.push(`${label(a)}：${e.message}`);
          }
        }
        await Promise.all([loadProxies(), loadProxyAccounts(), loadAccounts(), loadDash()]);
        if (errors.length) {
          bindErrors.value = errors;
          ElMessage.warning(`已成功更新 ${done} 个，${errors.length} 个失败，请核对后重试`);
        } else {
          ElMessage.success(done ? `已更新 ${done} 个账号的代理绑定` : "绑定关系未变化");
          dlgBindProxy.value = false;
        }
      } catch (e) {
        bindErrors.value = [e.message];
        ElMessage.error("刷新绑定关系失败：" + e.message);
      } finally {
        bindSaving.value = false;
      }
    }
    function guardBindClose(done) { if (!bindSaving.value) done(); }

    // ---------------- 详情抽屉 ----------------
    const drawer = ref(false);
    const detail = reactive({ account: null, history: [], logs: [], rewards: [], scan: null });
    const loadingDetail = ref(false);
    const detailTitle = computed(() => detail.account ? ("账号详情 · " + (detail.account.remark || detail.account.id)) : "账号详情");
    let detailRequestSeq = 0;
    async function openAccount(id) {
      const seq = ++detailRequestSeq;
      // 先清空上一个账号，加载中或失败时不能显示旧账号并提供“立即执行/编辑”入口。
      Object.assign(detail, {
        account: null, history: [], logs: [], rewards: [], rewards_total: 0,
        rewards_by_kind: [], scan: null, token_issued_at: "", token_age_days: null,
      });
      drawer.value = true; loadingDetail.value = true;
      try {
        const d = await api(`/accounts/${id}/detail`);
        if (seq !== detailRequestSeq) return;
        Object.assign(detail, d);
      } catch (e) {
        if (seq === detailRequestSeq) ElMessage.error("详情加载失败：" + e.message);
      } finally {
        if (seq === detailRequestSeq) loadingDetail.value = false;
      }
    }
    watch(drawer, (open) => {
      if (!open) { detailRequestSeq++; loadingDetail.value = false; }
    });

    // ---------------- 任务中心 ----------------
    const scan = reactive({ running: false, at: null, progress: "", done: 0, total: 0, accounts: [] });
    const queue = reactive({ jobs: [], counts: {}, pending: 0, concurrency: 0 });
    const taskTypes = reactive({ auto: [], manual: [] });

    async function startScan() {
      try {
        const r = await api("/tasks/scan", { method: "POST" });
        if (r.started === false) ElMessage.info(r.reason || "扫描进行中");
        else ElMessage.success("已开始扫描");
        pollScan();
      } catch (e) { ElMessage.error("扫描失败：" + e.message); }
    }
    async function pollScan() {
      try {
        const s = await api("/tasks/scan");
        Object.assign(scan, s);
        if (s.running) setTimeout(pollScan, 1500);
        else { loadDash(); if (drawer.value && detail.account) openAccount(detail.account.id); }
      } catch (e) { /* 静默 */ }
    }
    async function loadQueue() {
      try { Object.assign(queue, await api("/tasks/queue")); } catch (e) {}
    }
    async function enqueueAll() {
      try {
        const r = await api("/tasks/queue", { method: "POST", body: { all_enabled: true } });
        ElMessage.success(`已入队 ${(r.queued || []).length} 个`);
        loadQueue();
      } catch (e) { ElMessage.error("入队失败：" + e.message); }
    }
    async function cancelJob(j) {
      if (j.state !== "queued") { ElMessage.info("任务已开始或已结束，不能取消"); return; }
      try { const r = await api(`/tasks/cancel/${j.id}`, { method: "POST" }); ElMessage.success(r.state === "cancelled" ? "已取消排队任务" : (r.reason || "取消失败")); loadQueue(); }
      catch (e) { ElMessage.error(e.message); }
    }
    async function retryJob(j) {
      try { await api(`/tasks/retry/${j.id}`, { method: "POST" }); ElMessage.success("已重新入队"); loadQueue(); }
      catch (e) { ElMessage.error(e.message); }
    }
    function jobTag(s) {
      return { success: "success", fail: "danger", login_invalid: "danger", running: "warning",
        queued: "info", cancelled: "info" }[s] || "info";
    }
    function jobText(s) {
      return { success: "成功", fail: "失败", login_invalid: "登录失效", running: "执行中",
        queued: "排队中", cancelled: "已取消" }[s] || s;
    }
    async function loadTaskTypes() {
      try { Object.assign(taskTypes, await api("/tasks/types")); } catch (e) {}
    }
    async function setTaskType(idx, v) {
      try {
        await api("/config", { method: "PUT", body: { patch: { modules: { task_types: { [idx]: v } } } } });
        await loadTaskTypes(); await loadCfg();
        ElMessage.success("已保存");
      } catch (e) { ElMessage.error("保存失败：" + e.message); }
    }

    // ---------------- 奖励 ----------------
    const rewards = reactive({ rewards: [], by_kind: [], by_account: [], total: 0 });
    const rwAccount = ref(null);
    const rwKind = ref("");
    const rwRange = ref(null);
    function kindName(k) { return KIND_NAME[k] || k; }
    async function loadRewards() {
      try {
        const q = new URLSearchParams({ limit: "100" });
        if (rwAccount.value) q.set("account_id", rwAccount.value);
        if (rwKind.value) q.set("kind", rwKind.value);
        if (rwRange.value && rwRange.value.length === 2) {
          q.set("date_from", rwRange.value[0]); q.set("date_to", rwRange.value[1]);
        }
        Object.assign(rewards, await api("/rewards?" + q.toString()));
      } catch (e) { ElMessage.error("台账加载失败：" + e.message); }
    }
    function exportRewards() {
      const q = new URLSearchParams();
      if (rwAccount.value) q.set("account_id", rwAccount.value);
      if (rwKind.value) q.set("kind", rwKind.value);
      if (rwRange.value && rwRange.value.length === 2) {
        q.set("date_from", rwRange.value[0]); q.set("date_to", rwRange.value[1]);
      }
      downloadWithAuth("/api/rewards/export?" + q.toString(), "rewards.csv");
    }

    // ---------------- 日志 ----------------
    const logs = ref([]);
    const logTotal = ref(0);
    const logPage = ref(1);
    const logSize = ref(50);
    const logChannel = ref("");
    const logAccount = ref(null);
    const logResult = ref("");
    const logKeyword = ref("");
    const logRange = ref(null);
    const logLive = ref(false);
    const loadingLogs = ref(false);
    let liveTimer = null;

    async function loadLogs() {
      loadingLogs.value = true;
      try {
        const q = new URLSearchParams({ limit: String(logSize.value), offset: String((logPage.value - 1) * logSize.value) });
        if (logChannel.value) q.set("channel", logChannel.value);
        if (logAccount.value) q.set("account_id", logAccount.value);
        if (logResult.value) q.set("result", logResult.value);
        if (logKeyword.value) q.set("keyword", logKeyword.value);
        if (logRange.value && logRange.value.length === 2) {
          q.set("date_from", logRange.value[0]); q.set("date_to", logRange.value[1]);
        }
        const r = await api("/logs?" + q.toString());
        logs.value = r.logs || [];
        logTotal.value = r.total || 0;
      } catch (e) { ElMessage.error("日志加载失败：" + e.message); }
      finally { loadingLogs.value = false; }
    }
    function toggleLive(v) {
      if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
      if (v) {
        logPage.value = 1;
        liveTimer = setInterval(async () => {
          if (page.value !== "logs") return;
          const newest = logs.value.length ? logs.value[0].id : 0;
          const q = new URLSearchParams({ limit: "30" });
          if (logChannel.value) q.set("channel", logChannel.value);
          if (logAccount.value) q.set("account_id", logAccount.value);
          if (logResult.value) q.set("result", logResult.value);
          if (newest) q.set("after_id", newest);
          try {
            const r = await api("/logs?" + q.toString());
            if ((r.logs || []).length) {
              logs.value = r.logs.concat(logs.value).slice(0, 200);
              logTotal.value += r.logs.length;
            }
          } catch (e) {}
        }, 4000);
      }
    }
    function logTag(r) {
      return { success: "success", fail: "danger", login_invalid: "danger", skip: "info", info: "" }[r] || "";
    }
    function logResultText(r) {
      return { success: "成功", fail: "失败", login_invalid: "登录失效", skip: "跳过", info: "信息" }[r] || r;
    }
    function exportLogs(fmt) {
      const q = new URLSearchParams({ fmt });
      if (logChannel.value) q.set("channel", logChannel.value);
      if (logAccount.value) q.set("account_id", logAccount.value);
      if (logResult.value) q.set("result", logResult.value);
      if (logKeyword.value) q.set("keyword", logKeyword.value);
      if (logRange.value && logRange.value.length === 2) {
        q.set("date_from", logRange.value[0]); q.set("date_to", logRange.value[1]);
      }
      downloadWithAuth("/api/logs/export?" + q.toString(), "logs." + fmt);
    }

    async function downloadWithAuth(url, filename) {
      try {
        const res = await fetch(url, { headers: { Authorization: "Bearer " + TOKEN } });
        if (!res.ok) throw new Error("HTTP " + res.status);
        const blob = await res.blob();
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = filename;
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      } catch (e) { ElMessage.error("下载失败：" + e.message); }
    }

    // ---------------- 配置 ----------------
    const cfg = reactive({
      schedule: {}, modules: { task_types: {} }, network: {}, proxy_pool: {}, notify: {}, data: {}, security: {},
    });
    const rawJson = ref("");
    const rawError = ref("");
    const rawSaving = ref(false);
    const testing = reactive({ net: false, notify: false, netResult: null, notifyResult: null });
    const SECRET_FIELDS = { network: ["ulink_proxy_key"], notify: ["webhook_url", "serverchan_key", "telegram_token"] };
    // 所有配置写操作串行执行；每次触发时抓取快照，先完成的旧请求绝不会覆盖后一次修改。
    let cfgSaveChain = Promise.resolve();
    let cfgEditSeq = 0;
    function enqueueConfigWrite(task) {
      const run = cfgSaveChain.then(task);
      cfgSaveChain = run.catch(() => undefined);
      return run;
    }

    function applyConfig(c) {
      c = c || {};
      cfg.schedule = Object.assign({}, c.schedule, { retriesText: (c.schedule && c.schedule.retries || []).join(",") });
      cfg.modules = Object.assign({ task_types: {} }, c.modules);
      cfg.network = Object.assign({}, c.network);
      cfg.proxy_pool = Object.assign({}, c.proxy_pool);
      cfg.notify = Object.assign({}, c.notify);
      cfg.data = Object.assign({}, c.data);
      cfg.security = Object.assign({}, c.security);
    }

    async function loadCfg() {
      await cfgSaveChain;
      try {
        const r = await api("/config");
        const c = r.config || {};
        applyConfig(c);
        rawJson.value = JSON.stringify(c, null, 2);
        rawError.value = "";
      } catch (e) { ElMessage.error("配置加载失败：" + e.message); }
    }
    function cleanConfigBox(box) {
      const out = {};
      Object.keys(box || {}).forEach(k => {
        // has_* / *_masked 是只读展示元数据，不能回写到配置。
        if (k.startsWith("has_") || k.endsWith("_masked")) return;
        out[k] = box[k];
      });
      return out;
    }
    function cfgPayload() {
      const s = Object.assign({}, cfg.schedule);
      delete s.retriesText;
      return {
        schedule: s,
        modules: { sign: cfg.modules.sign, tasks: cfg.modules.tasks, welfare: cfg.modules.welfare, draw: cfg.modules.draw, task_types: cfg.modules.task_types },
        network: cleanConfigBox(cfg.network),
        proxy_pool: cleanConfigBox(cfg.proxy_pool),
        notify: cleanConfigBox(cfg.notify),
        data: cleanConfigBox(cfg.data),
        security: cleanConfigBox(cfg.security),
      };
    }
    // 后端会收敛数值范围；把没有被用户再次改动的字段同步为服务端生效值。
    function syncNormalizedConfig(saved, sent) {
      if (!saved) return;
      const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
      for (const section of Object.keys(cfg)) {
        const target = cfg[section], got = saved[section], was = sent[section];
        if (!got || !was || typeof got !== "object") continue;
        const secrets = SECRET_FIELDS[section] || [];
        const sentRetriesText = section === "schedule" ? (was.retries || []).join(",") : null;
        for (const key of Object.keys(got)) {
          if (key.startsWith("has_") || key.endsWith("_masked") || secrets.includes(key)) continue;
          if (key in was && same(target[key], was[key])) target[key] = got[key];
        }
        if (section === "schedule" && target.retriesText === sentRetriesText) {
          target.retriesText = (got.retries || []).join(",");
        }
      }
    }
    function saveCfg() {
      if (rawSaving.value) return Promise.resolve();
      const payload = JSON.parse(JSON.stringify(cfgPayload()));
      const seq = ++cfgEditSeq;
      const sentSecrets = [];
      Object.keys(SECRET_FIELDS).forEach(section => SECRET_FIELDS[section].forEach(key => {
        const value = payload[section] && payload[section][key];
        if (value) sentSecrets.push({ section, key, value });
      }));
      return enqueueConfigWrite(async () => {
        try {
          const r = await api("/config", { method: "PUT", body: { patch: payload } });
          syncNormalizedConfig(r.config, payload);
          // 新输入的密钥保存成功后立刻从浏览器状态清掉，只保留后端给的掩码。
          // 若用户在本请求期间又输入了更新的值，则不能误清掉新值。
          for (const item of sentSecrets) {
            const box = cfg[item.section];
            if (box && box[item.key] === item.value) {
              box[item.key] = "";
              const saved = r.config && r.config[item.section];
              if (saved) {
                box["has_" + item.key] = saved["has_" + item.key];
                box[item.key + "_masked"] = saved[item.key + "_masked"] || "";
              }
            }
          }
          await loadDash();
          ElMessage.success("已保存并生效");
        } catch (e) { ElMessage.error("保存失败：" + e.message); }
      });
    }
    async function saveRetries() {
      const parts = String(cfg.schedule.retriesText || "").split(",").map(s => s.trim()).filter(Boolean);
      const bad = parts.filter(s => !/^([01]\d|2[0-3]):[0-5]\d$/.test(s));
      if (!parts.length || bad.length) {
        cfg.schedule.retriesText = (cfg.schedule.retries || []).join(",");
        return ElMessage.warning(!parts.length ? "补跑时间不能为空，请填写 HH:MM（例如 23:05,23:20）"
          : "时间格式不正确（需为 24 小时制 HH:MM）：" + bad.join("、"));
      }
      const arr = [...new Set(parts)].sort();
      cfg.schedule.retries = arr;
      cfg.schedule.retriesText = arr.join(",");
      await saveCfg();
    }
    async function loadRaw() {
      if (rawSaving.value) return;
      rawSaving.value = true;
      try { await cfgSaveChain; await loadCfg(); ElMessage.success("已重新载入"); }
      finally { rawSaving.value = false; }
    }
    async function saveRaw() {
      if (rawSaving.value) return;
      rawError.value = "";
      let obj;
      try { obj = JSON.parse(rawJson.value); }
      catch (e) { rawError.value = "JSON 语法错误：" + e.message; return; }
      if (!obj || typeof obj !== "object" || Array.isArray(obj) || !Object.keys(obj).length) {
        rawError.value = "配置必须是非空 JSON 对象"; return;
      }
      rawSaving.value = true;
      try {
        const r = await enqueueConfigWrite(() => api("/config/raw", { method: "PUT", body: { config: obj } }));
        if (r.unknown_keys && r.unknown_keys.length) {
          ElMessage.warning("已保存，保留了未知键：" + r.unknown_keys.join(", "));
        } else ElMessage.success("配置已保存并生效");
        await loadCfg(); await loadDash();
      } catch (e) { rawError.value = e.message; ElMessage.error("保存失败：" + e.message); }
      finally { rawSaving.value = false; }
    }
    async function resetCfg() {
      if (rawSaving.value) return;
      try {
        await ElMessageBox.confirm("恢复默认配置？当前配置会被覆盖（建议先下载备份）。", "恢复默认",
          { confirmButtonText: "恢复", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      rawSaving.value = true;
      try { await enqueueConfigWrite(() => api("/config/reset", { method: "POST" })); await loadCfg(); await loadDash(); ElMessage.success("已恢复默认"); }
      catch (e) { ElMessage.error(e.message); }
      finally { rawSaving.value = false; }
    }
    async function clearSecret(section, key, label) {
      if (rawSaving.value) return;
      try {
        await ElMessageBox.confirm(`确认清除已保存的「${label}」？使用该密钥的通知或中转会停止工作。`, "清除已保存密钥",
          { confirmButtonText: "确认清除", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      rawSaving.value = true;
      try {
        const r = await enqueueConfigWrite(() => api("/config", {
          method: "PUT", body: { patch: {}, clear_secrets: [`${section}.${key}`] },
        }));
        await loadCfg(); await loadDash();
        const still = !!(r.config && r.config[section] && r.config[section]["has_" + key]);
        if (still) ElMessage.warning(`已清除已保存的${label}；当前仍有部署环境变量在提供该值，需在服务器环境变量中移除后才会彻底停用`);
        else ElMessage.success(`已清除已保存的${label}`);
      } catch (e) { ElMessage.error("清除失败：" + e.message); }
      finally { rawSaving.value = false; }
    }
    async function downloadCfg() { await cfgSaveChain; downloadWithAuth("/api/config/backup", "config.json"); }
    async function testNet() {
      testing.net = true; testing.netResult = null;
      try { await cfgSaveChain; const r = await api("/config/test/network", { method: "POST" }); testing.netResult = r.checks; }
      catch (e) { ElMessage.error(e.message); }
      finally { testing.net = false; }
    }
    async function testNotify() {
      testing.notify = true; testing.notifyResult = null;
      try {
        await cfgSaveChain;
        const r = await api("/config/test/notify", { method: "POST" });
        testing.notifyResult = r.results;
        r.ok ? ElMessage.success("测试消息已发送") : ElMessage.warning("部分通道发送失败");
      } catch (e) { ElMessage.error(e.message); }
      finally { testing.notify = false; }
    }
    async function cleanupLogs() {
      try { const r = await api("/system/logs/cleanup", { method: "POST" }); ElMessage.success("已清理 " + r.deleted + " 条"); }
      catch (e) { ElMessage.error(e.message); }
    }
    function taskName(k) { return TASK_NAME[k] || k; }

    // ---------------- 系统 ----------------
    const sys = reactive({ app: {}, host: {}, db: {}, backups: [] });
    const health = ref([]);
    const loadingHealth = ref(false);
    const restoreInput = ref(null);

    async function loadSystem() {
      try { Object.assign(sys, await api("/system")); }
      catch (e) { ElMessage.error("系统信息加载失败：" + e.message); }
    }
    async function loadHealth() {
      loadingHealth.value = true;
      try { health.value = (await api("/health/deep")).checks || []; }
      catch (e) { ElMessage.error(e.message); }
      finally { loadingHealth.value = false; }
    }
    async function doBackup() {
      try { const r = await api("/system/backup", { method: "POST" }); ElMessage.success("已备份 " + r.backup.file); await loadSystem(); }
      catch (e) { ElMessage.error(e.message); }
    }
    function downloadBackup(name) { downloadWithAuth("/api/system/backup/" + encodeURIComponent(name), name); }
    async function restoreBackup(name) {
      try {
        await ElMessageBox.confirm(`用备份「${name}」覆盖当前数据库？恢复前会自动再备份一次。`, "恢复数据库",
          { confirmButtonText: "确认恢复", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      try {
        const r = await api("/system/restore", { method: "POST", body: { name } });
        ElMessage.success("已恢复，安全备份：" + r.safety_backup);
        await refreshAll();
      } catch (e) { ElMessage.error("恢复失败：" + e.message); }
    }
    function uploadRestore() { restoreInput.value && restoreInput.value.click(); }
    async function onRestoreFile(ev) {
      const f = ev.target.files && ev.target.files[0];
      ev.target.value = "";
      if (!f) return;
      try {
        await ElMessageBox.confirm(`用上传文件「${f.name}」覆盖当前数据库？`, "上传恢复",
          { confirmButtonText: "确认恢复", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      try {
        const buf = await f.arrayBuffer();
        const res = await fetch("/api/system/restore", {
          method: "POST",
          headers: { Authorization: "Bearer " + TOKEN, "Content-Type": "application/octet-stream" },
          body: buf,
        });
        const j = await res.json();
        if (!res.ok) throw new Error(j.detail || ("HTTP " + res.status));
        ElMessage.success("已恢复，安全备份：" + j.safety_backup);
        await refreshAll();
      } catch (e) { ElMessage.error("恢复失败：" + e.message); }
    }

    // ---------------- 安全 ----------------
    const pwd = reactive({ old: "", new1: "", new2: "", busy: false });
    const audit = ref([]);
    async function changePwd() {
      if (!pwd.old || !pwd.new1) return ElMessage.warning("请填写完整");
      if (pwd.new1 !== pwd.new2) return ElMessage.warning("两次输入的新密码不一致");
      if (pwd.new1.length < 6) return ElMessage.warning("新密码至少 6 位");
      pwd.busy = true;
      try {
        await api("/change-password", { method: "POST", body: { old_password: pwd.old, new_password: pwd.new1 } });
        ElMessage.success("密码已修改");
        pwd.old = pwd.new1 = pwd.new2 = "";
        loadAudit();
      } catch (e) { ElMessage.error("修改失败：" + e.message); }
      finally { pwd.busy = false; }
    }
    async function loadAudit() {
      try { audit.value = (await api("/security/audit?limit=100")).audit || []; }
      catch (e) { ElMessage.error(e.message); }
    }

    // ---------------- 卡密 ----------------
    const CARD_STATUS = { unused: "未使用", active: "使用中", bound: "已绑定", expired: "已过期", disabled: "已禁用" };
    const cards = ref([]);
    const cardTotal = ref(0);
    const cardStats = reactive({ total: 0, unused: 0, bound: 0, expired: 0, disabled: 0 });
    const cardFilter = reactive({ status: "", keyword: "" });
    const dlgCardGen = ref(false);
    const cardGen = reactive({ count: 10, plan_days: 30, note: "", valid_days: 0, busy: false });
    const dlgCardOut = ref(false);
    const cardOut = reactive({ codes: [], batch: "" });
    const dlgCardLink = ref(false);
    const cardLink = reactive({ url: "", days: 30, busy: false });

    function cardTagType(st) {
      if (st === "bound") return "success";
      if (st === "unused") return "";
      if (st === "expired") return "warning";
      return "info";
    }

    async function loadCards() {
      try {
        const q = [];
        if (cardFilter.status) q.push("status=" + encodeURIComponent(cardFilter.status));
        if (cardFilter.keyword) q.push("keyword=" + encodeURIComponent(cardFilter.keyword));
        const d = await api("/cards" + (q.length ? "?" + q.join("&") : ""));
        cards.value = d.cards || d.rows || [];
        cardTotal.value = d.total || 0;
        if (d.stats) Object.assign(cardStats, d.stats);
      } catch (e) { ElMessage.error("加载卡密失败：" + e.message); }
    }

    function openCardGen() {
      Object.assign(cardGen, { count: 10, plan_days: 30, note: "", valid_days: 0, busy: false });
      dlgCardGen.value = true;
    }

    function _int(v, dflt, min, max) {
      const n = Math.round(Number(v));
      if (!Number.isFinite(n)) return dflt;
      return Math.min(max, Math.max(min, n));
    }

    async function doCardGen() {
      cardGen.busy = true;
      try {
        const d = await api("/cards/batch", { method: "POST", body: {
          count: _int(cardGen.count, 10, 1, 500),
          plan_days: _int(cardGen.plan_days, 30, 1, 3650),
          note: String(cardGen.note || ""),
          channel: String(cardGen.note || ""),
          valid_days: _int(cardGen.valid_days, 0, 0, 3650),
        } });
        cardOut.codes = d.codes || [];
        cardOut.batch = d.batch || "";
        dlgCardGen.value = false;
        dlgCardOut.value = true;
        loadCards();
      } catch (e) { ElMessage.error("生成失败：" + e.message); }
      finally { cardGen.busy = false; }
    }

    function copyCodes() {
      copy(cardOut.codes.join("\n"));
    }

    function downloadCodes() {
      const blob = new Blob([cardOut.codes.join("\n") + "\n"], { type: "text/plain;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "cards-" + (cardOut.batch || "batch") + ".txt";
      a.click();
      URL.revokeObjectURL(a.href);
    }

    function exportCards() { downloadWithAuth("/cards/export?status=unused", "cards-unused.csv"); }

    async function cardDisable(row) {
      try { await api("/cards/" + row.id + "/disable", { method: "POST" }); ElMessage.success("已禁用"); loadCards(); }
      catch (e) { ElMessage.error("操作失败：" + e.message); }
    }
    async function cardEnable(row) {
      try { await api("/cards/" + row.id + "/enable", { method: "POST" }); ElMessage.success("已恢复"); loadCards(); }
      catch (e) { ElMessage.error("操作失败：" + e.message); }
    }
    async function cardUnbind(row) {
      try {
        await ElMessageBox.confirm("解绑后这张卡可以重新绑定另一个角色，确认？", "解绑卡密",
          { confirmButtonText: "确认解绑", cancelButtonText: "取消", type: "warning" });
      } catch (e) { return; }
      try { await api("/cards/" + row.id + "/unbind", { method: "POST" }); ElMessage.success("已解绑"); loadCards(); }
      catch (e) { ElMessage.error("解绑失败：" + e.message); }
    }

    function openCardLink() { cardLink.url = ""; dlgCardLink.value = true; }
    async function makeCardLink() {
      cardLink.busy = true;
      try {
        const d = await api("/cards/link?days=" + cardLink.days);
        cardLink.url = d.url || "";
      } catch (e) { ElMessage.error("生成链接失败：" + e.message); }
      finally { cardLink.busy = false; }
    }

    // ---------------- 扫码 ----------------
    /* 微信扫码走本后台 /api/qrlink* 代理（扫码服务地址由环境变量配置）。
       QQ 扫码的 NapCat 在另一台机器上，后台服务器到它不通，
       所以走 mode=direct：由浏览器直接内嵌扫码页，入库仍由扫码服务回调 /api/accounts/ingest。 */
    const dlgQr = ref(false);
    const qr = reactive({ platform: "qq", token: "", url: "", sid: "", state: "", text: "",
                          msg: "", img: "", roles: [], busy: false, expiresAt: 0, left: 0, err: "",
                          mode: "", frameUrl: "", base: "", lastSeen: "", frameLoaded: false });
    let qrTimer = null;

    const qrStateClass = computed(() => {
      const st = qr.state;
      if (st === "done") return "ok";
      if (st === "failed" || st === "expired" || st === "used") return "bad";
      if (st === "choosing") return "warn";
      return "";
    });

    function qrStop() {
      if (qrTimer) { clearInterval(qrTimer); qrTimer = null; }
    }

    function qrDraw() {
      nextTick(() => {
        const box = document.getElementById("qrbox");
        if (!box) return;
        box.innerHTML = "";
        if (qr.img) {
          const im = document.createElement("img");
          im.src = qr.img;
          im.width = 200; im.height = 200;
          im.alt = "登录二维码";
          im.style.cssText = "border-radius:10px;display:block";
          box.appendChild(im);
          return;
        }
        if (!qr.url) return;
        try {
          new QRCode(box, { text: qr.url, width: 200, height: 200,
                            correctLevel: QRCode.CorrectLevel.M });
        } catch (e) { box.textContent = "二维码渲染失败，请复制链接打开"; }
      });
    }

    function qrTick() {
      if (!qr.expiresAt) { qr.left = 0; return; }
      const n = Math.round(qr.expiresAt - Date.now() / 1000);
      qr.left = n > 0 ? n : 0;
    }

    async function qrMint() {
      qr.busy = true; qr.err = "";
      qrStop();
      Object.assign(qr, { token: "", url: "", sid: "", state: "", text: "正在获取二维码…",
                          msg: "", img: "", roles: [], expiresAt: 0, left: 0,
                          mode: "", frameUrl: "", base: "", lastSeen: "", frameLoaded: false });
      try {
        const d = await api("/qrlink/open", { method: "POST", body: { platform: qr.platform } });
        if (d.mode === "direct") {
          Object.assign(qr, {
            mode: "direct",
            frameUrl: d.url || "",
            base: d.base || "",
            state: "browser",
            text: d.state_text || "在下方框里用手机扫码",
            expiresAt: (Date.now() / 1000) + (d.ttl || 600),
          });
          qrTick();
          qrPollDirect();
          return;
        }
        if (!d.token) throw new Error(d.detail || "扫码服务未返回会话");
        Object.assign(qr, {
          token: d.token,
          url: d.url || "",
          sid: d.sid || "",
          img: d.qr || "",
          state: d.state || "waiting",
          text: d.state_text || (d.state === "waiting" ? "等待扫码" : "请用手机扫码"),
          msg: d.msg || "",
          roles: d.roles || [],
          expiresAt: (Date.now() / 1000) + (d.ttl || 600),
        });
        qrTick(); qrDraw(); qrPoll(true);
      } catch (e) {
        qr.text = "获取二维码失败";
        qr.err = e.message || String(e);
        ElMessage.error("获取登录二维码失败：" + qr.err);
      } finally {
        qr.busy = false;
      }
    }

    /* QQ 直连模式：浏览器直接问扫码服务要「最近一次会话状态」。
       先取一次基线，只有状态从别的值转成 done 才算这次扫码成功。 */
    async function qrPollDirect() {
      if (!qr.base) return;
      const lastUrl = qr.base + "/api/last";
      const probe = async () => {
        try {
          const r = await fetch(lastUrl, { cache: "no-store" });
          const d = await r.json();
          const st = d.state || "";
          if (!qr.lastSeen) { qr.lastSeen = st; return; }
          if (st && st !== qr.lastSeen) {
            qr.lastSeen = st;
            qr.state = st;
            qr.text = d.msg || st;
            if (d.nick || d.uin) qr.msg = [d.nick, d.uin].filter(Boolean).join(" / ");
          }
          if (st === "done") {
            qrStop();
            qr.state = "done";
            qr.text = "登录成功，账号已加入后台";
            ElMessage.success("登录成功，账号已加入后台");
            setTimeout(() => { loadAccounts(); loadDash(); }, 800);
          } else if (st === "failed" || st === "expired" || st === "used") {
            qrStop();
            qr.state = st;
            qr.text = d.msg || "扫码失败，请重新获取";
          }
        } catch (e) {
          qr.err = e.message || String(e);
        }
      };
      await probe();
      if (!qrTimer) {
        qrTimer = setInterval(() => {
          if (["done", "failed", "expired", "used"].includes(qr.state)) { qrStop(); return; }
          probe();
        }, 2500);
      }
    }

    async function qrPoll(once) {
      if (!qr.token) return;
      if (!once) qrStop();
      const tick = async () => {
        if (!qr.token) return;
        try {
          let u = "/qrlink/status?token=" + encodeURIComponent(qr.token) +
                  "&platform=" + encodeURIComponent(qr.platform);
          if (qr.sid) u += "&sid=" + encodeURIComponent(qr.sid);
          const d = await api(u);
          if (typeof d.ttl_left === "number") qr.expiresAt = (Date.now() / 1000) + d.ttl_left;
          else if (d.expires_at) qr.expiresAt = d.expires_at;
          qrTick();
          if (d.sid) qr.sid = d.sid;
          if (d.state) qr.state = d.state;
          if (d.state_text) qr.text = d.state_text;
          if (d.msg) qr.msg = d.msg;
          if (d.qr && d.qr !== qr.img) { qr.img = d.qr; qrDraw(); }
          qr.roles = d.roles || [];
          if (d.state === "done") {
            qrStop();
            qr.text = "登录成功，账号已加入后台";
            qr.img = "";
            ElMessage.success("登录成功，账号已加入后台");
            setTimeout(() => { loadAccounts(); loadDash(); }, 600);
          } else if (d.state === "failed" || d.state === "expired" || d.state === "used") {
            qrStop();
          }
        } catch (e) {
          qr.err = e.message || String(e);
        }
      };
      await tick();
      if (!qrTimer && qr.token) {
        qrTimer = setInterval(() => {
          if (!qr.token || ["done", "failed", "expired", "used"].includes(qr.state)) { qrStop(); return; }
          if (qr.left === 0 && qr.expiresAt) { qr.state = "expired"; qr.text = "二维码已过期，请重新获取"; qrStop(); return; }
          tick();
        }, 2500);
      }
    }

    async function qrChoose(r) {
      try {
        const d = await api("/qrlink/choose", { method: "POST",
          body: { platform: qr.platform, sid: qr.sid, roleId: r.roleId } });
        if (d && d.ok === false) throw new Error(d.detail || d.error || "选择失败");
        qr.roles = [];
        qr.text = "已选择「" + r.roleName + "」，正在入库";
        qrPoll(true);
      } catch (e) {
        ElMessage.error("选择角色失败：" + (e.message || e));
      }
    }

    function qrSwitch() {
      qrStop();
      Object.assign(qr, { token: "", url: "", sid: "", state: "", text: "", msg: "",
                          img: "", roles: [], expiresAt: 0, left: 0, err: "",
                          mode: "", frameUrl: "", base: "", lastSeen: "", frameLoaded: false });
      qrMint();
    }

    function openQr() {
      dlgQr.value = true;
      if (qr.mode === "direct") { if (!qr.frameUrl) qrMint(); else qrPollDirect(); }
      else if (!qr.token) qrMint();
      else qrPoll(true);
    }

    function qrOpen() { if (qr.url) window.open(qr.url, "_blank"); }
    function qrOpenNew() { if (qr.frameUrl) window.open(qr.frameUrl, "_blank"); }

    function qrToImport() {
      dlgQr.value = false;
      openCreate();
      accForm.platform = "wxmini";
      dlgAcc.value = true;
    }
    function copy(t) {
      navigator.clipboard ? navigator.clipboard.writeText(t).then(() => ElMessage.success("已复制")) : null;
    }

    // ---------------- 初始化 / 轮询 ----------------
    async function initAll() {
      busy.value = true;
      await Promise.all([loadDash(), loadAccounts(), loadProxies(), loadProxyAccounts(),
        loadCfg(), loadTaskTypes(), loadQueue(), loadSystem()]);
      busy.value = false;
      loadRewards(); loadLogs(); loadHealth(); loadAudit();
    }
    async function refreshAll() {
      busy.value = true;
      try { await initAll(); ElMessage.success("已刷新"); }
      finally { busy.value = false; }
    }
    setInterval(() => {
      if (!token.value) return;
      if (page.value === "dashboard") loadDash();
      if (page.value === "tasks") loadQueue();
      if (page.value === "proxies") { loadProxies(); loadProxyAccounts(); }
    }, 15000);

    onMounted(() => {
      if (token.value) initAll();
    });

    watch(page, (p) => {
      if (p === "dashboard") nextTick(renderTrend);
      if (p === "proxies") { loadProxies(); loadProxyAccounts(); }
      if (p === "rewards") loadRewards();
      if (p === "logs") loadLogs();
      if (p === "system") { loadSystem(); loadHealth(); }
      if (p === "security") loadAudit();
      if (p === "config") loadCfg();
    });

    return {
      token, loginPwd, loginErr, logging, doLogin, doLogout,
  ageText, tokenLifeText,
      page, navs, currentTitle, go, theme, toggleTheme, navCollapsed, mobileNav, busy,
      dash, loadingDash, trendEl, todayRate, rateColor, signedToday, failedAccounts,
      scheduleText, nextRunText, heatClass, loadDash,
      accounts, accTotal, loadingAcc, accQ, accStatus, accSort, accView, selectedIds,
      loadAccounts, toggleSelect, onSelect, onTaskToggle, batch, runAccount, toggleAccount, delAccount,
      dlgAcc, saving, probing, probeMsg, roles, accForm, openCreate, openEdit, probeRoles,
      pickRole, saveAccount, guardAccClose,
      proxyState, proxyAccounts, loadingProxies, dlgProxy, proxySaving, checkingProxyId, togglingProxyId,
      proxyForm, dlgBindProxy, bindTarget, bindSelected, bindSaving, bindErrors,
      loadProxies, loadProxyAccounts, proxyStatusText, proxyStatusTag, proxyEndpoint,
      proxyName, proxyBoundText, proxyBoundTitle, proxyAccountLabel, openProxyCreate,
      openProxyEdit, resetProxyForm, saveProxy, toggleProxy, checkProxy, delProxy, guardProxyClose,
      openBindProxy, onBindToggle, saveBindings, guardBindClose,
      drawer, detail, loadingDetail, detailTitle, openAccount,
      scan, queue, taskTypes, startScan, loadQueue, enqueueAll, cancelJob, retryJob,
      jobTag, jobText, setTaskType,
      rewards, rwAccount, rwKind, rwRange, loadRewards, exportRewards, kindName,
      logs, logTotal, logPage, logSize, logChannel, logAccount, logResult, logKeyword,
      logRange, logLive, loadingLogs, loadLogs, toggleLive, logTag, logResultText, exportLogs,
      cfg, rawJson, rawError, rawSaving, testing, loadCfg, saveCfg, saveRetries, loadRaw, saveRaw,
      resetCfg, clearSecret, downloadCfg, testNet, testNotify, cleanupLogs, taskName,
      sys, health, loadingHealth, loadSystem, loadHealth, doBackup, downloadBackup,
      restoreBackup, uploadRestore, onRestoreFile, restoreInput,
      pwd, audit, changePwd, loadAudit,
      CARD_STATUS, cards, cardTotal, cardStats, cardFilter, loadCards, cardTagType,
      dlgCardGen, cardGen, openCardGen, doCardGen, dlgCardOut, cardOut, copyCodes, downloadCodes,
      exportCards, cardDisable, cardEnable, cardUnbind, dlgCardLink, cardLink, openCardLink, makeCardLink,
      dlgQr, qr, qrStateClass, qrMint, qrPoll, qrPollDirect, qrStop, qrChoose, qrSwitch,
      qrOpen, qrOpenNew, qrToImport,
      openQr, copy, initAll, refreshAll, fmtBytes,
      fmtLoad, platformName,
      refreshAll,
    };
  },
});

app.use(ElementPlus, { locale: ElementPlusLocaleZhCn });
app.mount("#app");

/* 三端界面共用脚本：顶栏、身份切换、接口封装、倒计时、时间线抽屉 */
const App = (() => {
  const ROLE = {
    tenderer: "招标方",
    bidder: "投标方",
    regulator: "监管方",
    committee: "监管委员",
    other: "观察者",
  };
  /* 每个操作台只允许对应角色进入；多签台是监管委员的内部审批视图，
     2026-12 之前漏了这一项，导致投标方登录后也能点开看提案与委员名单。 */
  const PAGE_ROLE = {
    tenderer: "tenderer",
    bidder: "bidder",
    regulator: "regulator",
    multisig: "committee",
  };
  /* 角色 → 它自己的那个页面（PAGE_ROLE 的反查表，用于顶栏导航可见性） */
  const ROLE_PAGE = { tenderer: "tenderer", bidder: "bidder", regulator: "regulator", committee: "multisig" };

  const state = {
    accounts: [],
    account: null,
    session: null,
    online: false,
    dev: false,
    chainId: 0,
    chainTime: 0,
    syncAt: 0,
    offset: 0,
    active: "",
    refresh: null,
  };

  const SESSION_KEY = "tender.session";
  const HOME_PAGE = {
    tenderer: "/tenderer",
    bidder: "/bidder",
    regulator: "/regulator",
    committee: "/multisig",
  };

  function readSession() {
    try {
      return JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
    } catch (e) {
      return null;
    }
  }

  function clearSession() {
    try {
      sessionStorage.removeItem(SESSION_KEY);
    } catch (e) { /* 无痕模式忽略 */ }
  }

  /* 票据交给后端验签，过期或伪造就清理掉；服务暂时不通时先用本地票据 */
  async function checkSession() {
    const sess = readSession();
    if (!sess || !sess.token) return null;
    try {
      const res = await fetch("/api/auth/me", {
        headers: { Authorization: "Bearer " + sess.token },
      });
      if (!res.ok) {
        clearSession();
        return null;
      }
      const data = await res.json();
      return { ...sess, account: data.account };
    } catch (e) {
      return sess;
    }
  }

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const esc = (s) =>
    String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );

  /* ---------- 接口 ---------- */

  async function api(path, opts = {}) {
    const { method = "GET", body } = opts;
    /* 写操作的身份来自登录票据，不再靠 X-Account 自报；
       后端验签后以票据里的地址签名上链，页面改不动别人的身份。 */
    const headers = {};
    if (state.session && state.session.token) headers.Authorization = "Bearer " + state.session.token;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let res;
    try {
      res = await fetch(path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (e) {
      throw new Error("连不上本地服务，确认 5-启动查询接口.bat 的窗口还开着");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const d = data.detail;
      const msg =
        typeof d === "string" ? d : (d && d.error) || `请求失败（HTTP ${res.status}）`;
      const err = new Error(msg);
      err.code = d && d.code;
      err.raw = d && d.raw;
      err.status = res.status;
      if (res.status === 401) clearSession();
      throw err;
    }
    return data;
  }

  /* ---------- 承诺哈希：在浏览器本地算 ---------- */

  /* 报价与盐不能经过平台。这里自带一份 keccak256（EVM 用的不是 SHA3-256，
     填充字节是 0x01 而不是 0x06），配合定长 abi.encode 在页面里直接算承诺。
     算法只用 BigInt，短输入够快，也不引外部 CDN——断网也能投标。 */

  const MASK64 = (1n << 64n) - 1n;
  const ROT = [
    [0, 36, 3, 41, 18],
    [1, 44, 10, 45, 2],
    [62, 6, 43, 15, 61],
    [28, 55, 25, 21, 56],
    [27, 20, 39, 8, 14],
  ];
  const RC = [
    0x0000000000000001n, 0x0000000000008082n, 0x800000000000808an, 0x8000000080008000n,
    0x000000000000808bn, 0x0000000080000001n, 0x8000000080008081n, 0x8000000000008009n,
    0x000000000000008an, 0x0000000000000088n, 0x0000000080008009n, 0x000000008000000an,
    0x000000008000808bn, 0x800000000000008bn, 0x8000000000008089n, 0x8000000000008003n,
    0x8000000000008002n, 0x8000000000000080n, 0x000000000000800an, 0x800000008000000an,
    0x8000000080008081n, 0x8000000000008080n, 0x0000000080000001n, 0x8000000080008008n,
  ];

  const rotl64 = (v, n) => (n === 0 ? v : ((v << BigInt(n)) | (v >> BigInt(64 - n))) & MASK64);

  function keccakF(A) {
    const C = new Array(5);
    const D = new Array(5);
    const B = new Array(25);
    for (let round = 0; round < 24; round++) {
      for (let x = 0; x < 5; x++) C[x] = A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20];
      for (let x = 0; x < 5; x++) D[x] = C[(x + 4) % 5] ^ rotl64(C[(x + 1) % 5], 1);
      for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) A[x + 5 * y] ^= D[x];
      for (let x = 0; x < 5; x++)
        for (let y = 0; y < 5; y++) B[y + 5 * ((2 * x + 3 * y) % 5)] = rotl64(A[x + 5 * y], ROT[x][y]);
      for (let x = 0; x < 5; x++)
        for (let y = 0; y < 5; y++)
          A[x + 5 * y] = B[x + 5 * y] ^ (~B[((x + 1) % 5) + 5 * y] & MASK64 & B[((x + 2) % 5) + 5 * y]);
      A[0] ^= RC[round];
    }
  }

  function keccak256(bytes) {
    const rate = 136; // 1088 bit
    const pad = rate - (bytes.length % rate);
    const buf = new Uint8Array(bytes.length + pad);
    buf.set(bytes);
    buf[bytes.length] ^= 0x01;
    buf[buf.length - 1] ^= 0x80;
    const A = new Array(25).fill(0n);
    for (let off = 0; off < buf.length; off += rate) {
      for (let i = 0; i < rate / 8; i++) {
        let lane = 0n;
        for (let b = 0; b < 8; b++) lane |= BigInt(buf[off + i * 8 + b]) << BigInt(8 * b);
        A[i] ^= lane;
      }
      keccakF(A);
    }
    const out = new Uint8Array(32);
    for (let i = 0; i < 4; i++) {
      const lane = A[i];
      for (let b = 0; b < 8; b++) out[i * 8 + b] = Number((lane >> BigInt(8 * b)) & 0xffn);
    }
    return out;
  }

  const hexOf = (bytes) => "0x" + [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");

  function unhex(s) {
    const t = String(s || "").trim().replace(/^0x/i, "");
    if (!/^[0-9a-fA-F]*$/.test(t) || t.length % 2) throw new Error("十六进制格式不对");
    const out = new Uint8Array(t.length / 2);
    for (let i = 0; i < out.length; i++) out[i] = parseInt(t.substr(i * 2, 2), 16);
    return out;
  }

  function randomSalt() {
    const b = new Uint8Array(32);
    if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(b);
    else for (let i = 0; i < 32; i++) b[i] = Math.floor(Math.random() * 256);
    return hexOf(b);
  }

  /* 十进制 ETH 字符串 → wei，全程 BigInt，不碰浮点 */
  function toWei(eth) {
    const s = String(eth == null ? "" : eth).trim();
    if (!/^\d+(\.\d+)?$/.test(s)) throw new Error("金额格式不对，只能填数字");
    const [i, f = ""] = s.split(".");
    return BigInt(i) * 10n ** 18n + BigInt((f + "0".repeat(18)).slice(0, 18));
  }

  function addrToBytes(addr) {
    const raw = unhex(addr);
    if (raw.length !== 20) throw new Error("地址不是 20 字节");
    const out = new Uint8Array(32);
    out.set(raw, 12);
    return out;
  }

  function uintToBytes(v) {
    const out = new Uint8Array(32);
    let n = BigInt(v);
    for (let i = 31; i >= 0; i--) {
      out[i] = Number(n & 0xffn);
      n >>= 8n;
    }
    return out;
  }

  /** 与合约 commitHashOf 完全一致：keccak256(abi.encode(price, salt, bidder, chainId, tender)) */
  function commitHashOf(priceEth, saltHex, bidder, chainId, tender) {
    const data = new Uint8Array(160);
    data.set(uintToBytes(toWei(priceEth)), 0);
    const salt = unhex(saltHex);
    if (salt.length !== 32) throw new Error("盐必须是 32 字节");
    data.set(salt, 32);
    data.set(addrToBytes(bidder), 64);
    data.set(uintToBytes(chainId), 96);
    data.set(addrToBytes(tender), 128);
    return hexOf(keccak256(data));
  }

  /* ---------- 承诺凭证：只存在这台浏览器 ---------- */

  const VOUCHER_KEY = "tender.vouchers";

  const voucherKey = (tender, bidder) => `${String(tender).toLowerCase()}|${String(bidder).toLowerCase()}`;

  function allVouchers() {
    try {
      return JSON.parse(localStorage.getItem(VOUCHER_KEY) || "{}") || {};
    } catch (e) {
      return {};
    }
  }

  function putVoucher(v) {
    const all = allVouchers();
    all[voucherKey(v.tender, v.bidder)] = v;
    localStorage.setItem(VOUCHER_KEY, JSON.stringify(all));
    return v;
  }

  const getVoucher = (tender, bidder) => allVouchers()[voucherKey(tender, bidder)] || null;

  function dropVoucher(tender, bidder) {
    const all = allVouchers();
    delete all[voucherKey(tender, bidder)];
    localStorage.setItem(VOUCHER_KEY, JSON.stringify(all));
  }

  function exportVouchers(address) {
    const all = Object.values(allVouchers()).filter(
      (v) => !address || String(v.bidder).toLowerCase() === String(address).toLowerCase()
    );
    const blob = new Blob([JSON.stringify({ kind: "tender_bid_vouchers", vouchers: all }, null, 2)], {
      type: "application/json",
    });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `投标凭证-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 3000);
    return all.length;
  }

  async function importVouchers(file) {
    const text = await file.text();
    const data = JSON.parse(text);
    const list = Array.isArray(data) ? data : data.vouchers || [];
    let n = 0;
    for (const v of list) {
      if (!v || !v.tender || !v.bidder || !v.salt || !v.price_eth) continue;
      putVoucher(v);
      n += 1;
    }
    return n;
  }

  /* ---------- 展示工具 ---------- */

  const fmtEth = (v, dp = 4) => {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    if (!isFinite(n)) return esc(v);
    return n.toLocaleString("zh-CN", { maximumFractionDigits: dp });
  };

  const short = (a) => (a ? `${a.slice(0, 6)}…${a.slice(-4)}` : "—");

  function stateBadge(o) {
    const s = o.state_class || "gray";
    const l = o.state_label || "未知";
    return `<span class="badge ${s}">${esc(l)}</span>`;
  }

  function txLink(hash, full = false) {
    if (!hash) return "";
    const t = full ? hash : `${hash.slice(0, 10)}…${hash.slice(-6)}`;
    return `<a class="mono" href="/tx/${hash}" target="_blank" title="${hash}">${t}</a>`;
  }

  const pad = (n) => String(n).padStart(2, "0");
  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function fmtFull(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function chainNow() {
    if (!state.chainTime) return Math.floor(Date.now() / 1000);
    return Math.floor(state.chainTime + (Date.now() - state.syncAt) / 1000);
  }

  function left(deadline) {
    return Number(deadline || 0) - chainNow();
  }

  function fmtDur(sec) {
    const s = Math.max(0, Math.floor(sec));
    if (s <= 0) return "已截止";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const ss = s % 60;
    if (d > 0) return `${d} 天 ${h} 小时`;
    if (h > 0) return `${h} 小时 ${m} 分`;
    if (m > 0) return `${m} 分 ${pad(ss)} 秒`;
    return `${ss} 秒`;
  }

  /* ---------- 提示 ---------- */

  function toast(msg, kind = "", ms = 5000) {
    let wrap = $(".toast-wrap");
    if (!wrap) {
      wrap = document.createElement("div");
      wrap.className = "toast-wrap";
      document.body.appendChild(wrap);
    }
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity .25s";
      setTimeout(() => el.remove(), 300);
    }, ms);
  }

  async function busy(btn, fn) {
    if (!btn) return fn();
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spin">处理中…</span>`;
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.innerHTML = old;
    }
  }

  /* ---------- 文件 ---------- */

  /* 上传到 /api/document，拿到 SHA-256。哈希再上链，原文留在本地 storage。 */
  async function upload(file, kind, tender) {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("kind", kind || "other");
    if (tender) fd.append("tender", tender);
    const headers = {};
    if (state.session && state.session.token) headers.Authorization = "Bearer " + state.session.token;
    const res = await fetch("/api/document", { method: "POST", headers, body: fd });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "上传失败");
    return data;
  }

  /* 弹一个选文件的框，返回 File 或 null。补遗这种"临时选一次"的场景用它。 */
  function pickFile(title) {
    return new Promise((resolve) => {
      const input = document.createElement("input");
      input.type = "file";
      input.style.display = "none";
      document.body.appendChild(input);
      input.addEventListener("change", () => {
        const f = input.files && input.files[0] ? input.files[0] : null;
        input.remove();
        resolve(f);
      });
      input.addEventListener("cancel", () => {
        input.remove();
        resolve(null);
      });
      if (title) input.title = title;
      input.click();
    });
  }

  /* ---------- 顶栏 ---------- */

  function topbarHTML() {
    const role = state.session ? state.session.account.role : null;
    const items = [
      { href: "/tenderer", key: "tenderer", label: "招标方" },
      { href: "/bidder", key: "bidder", label: "投标方" },
      { href: "/regulator", key: "regulator", label: "监管视图" },
      { href: "/multisig", key: "multisig", label: "多签" },
      { href: "/chain", key: "chain", label: "链浏览" },
      { href: "/billing", key: "billing", label: "合规与计费" },
      { href: "/", key: "home", label: "总览" },
    ];
    /* 登录后只留自己的操作台；多签页、链浏览、合规计费与总览对所有人开放 */
    /* 顶栏的公共视图：链浏览、计费、总览。三者都是只读；
       多签不再放在这里——只有委员自己的页面能看到入口。 */
    const open = new Set(["chain", "billing", "home"]);
    const visible = role
      ? items.filter((it) => it.key === ROLE_PAGE[role] || open.has(it.key))
      : items.filter((it) => open.has(it.key));
    return `
      <div class="brand"><span class="mark">链</span><span class="full">链上招投标</span></div>
      <nav class="nav">
        ${visible.map((it) => `<a href="${it.href}" data-page="${it.key}">${it.label}</a>`).join("")}
      </nav>
      <div class="spacer"></div>
      <div class="chain-pill" id="chainPill"><span class="dot"></span><span id="chainText">连接中…</span></div>
      <button class="btn ghost sm" id="clockBtn" style="display:none">演示时钟</button>
      <div class="ident">
        <span class="role-tag" id="roleTag">—</span>
        <select id="identSelect" aria-label="切换身份"></select>
      </div>
      <div class="clock-panel" id="clockPanel">
        <div class="row"><span>链上时间</span><b id="clockChain">—</b></div>
        <div class="row"><span>真实时间</span><b id="clockReal">—</b></div>
        <div class="row"><span>偏移</span><b id="clockOffset">—</b></div>
        <div class="btn-row">
          <button class="btn sm" data-warp="60">+1 分</button>
          <button class="btn sm" data-warp="300">+5 分</button>
          <button class="btn sm" data-warp="1800">+30 分</button>
          <button class="btn sm" data-warp="86400">+1 天</button>
        </div>
        <div class="note">只在本地 anvil 生效：调用 evm_increaseTime 再挖一个块，用来跳过承诺/揭示截止时间。</div>
      </div>`;
  }

  function pickAccount(active) {
    const wantRole = PAGE_ROLE[active] || "regulator";
    const key = `tender.ident.${active || "home"}`;
    const saved = localStorage.getItem(key);
    if (saved) {
      const hit = state.accounts.find((a) => a.address.toLowerCase() === saved.toLowerCase());
      if (hit) return hit;
    }
    return state.accounts.find((a) => a.role === wantRole) || state.accounts[0];
  }

  function renderSelect() {
    const sel = $("#identSelect");
    if (!sel) return;
    const groups = { tenderer: [], bidder: [], regulator: [], committee: [], other: [] };
    state.accounts.forEach((a) => (groups[a.role] || groups.other).push(a));
    sel.innerHTML = Object.entries(groups)
      .filter(([, list]) => list.length)
      .map(
        ([role, list]) =>
          `<optgroup label="${ROLE[role] || role}">` +
          list
            .map(
              (a) =>
                `<option value="${a.address}" ${a.address === state.account.address ? "selected" : ""}>${esc(
                  a.name
                )} · ${short(a.address)}</option>`
            )
            .join("") +
          `</optgroup>`
      )
      .join("");
    $("#roleTag").textContent = ROLE[state.account.role] || "观察者";
    sel.onchange = () => {
      localStorage.setItem(`tender.ident.${state.active || "home"}`, sel.value);
      location.reload();
    };
  }

  /* 登录后顶栏不再给下拉框，身份由登录票据决定 */
  /* 未登录访客：只读页面照常看，顶栏给一个登录入口 */
  function renderGuestIdent() {
    const box = $(".ident");
    if (!box) return;
    const here = location.pathname + location.search;
    box.innerHTML = `
      <span class="role-tag">访客</span>
      <a class="btn sm" href="/login?next=${encodeURIComponent(here)}">登录</a>`;
  }

  function renderSessionIdent(sess) {
    const box = $(".ident");
    if (!box) return;
    box.innerHTML = `
      <span class="who">${esc(sess.account.name)}</span>
      <span class="role-tag">${ROLE[sess.account.role] || sess.account.role}</span>
      <button class="btn ghost sm" id="logoutBtn" type="button">退出</button>`;
    $("#logoutBtn").addEventListener("click", () => {
      clearSession();
      location.replace("/login");
    });
  }

  async function refreshChain() {
    try {
      const t = await api("/api/chain/time");
      state.online = !!t.online;
      state.dev = !!t.dev;
      if (t.online) {
        state.chainTime = t.chain_time;
        state.syncAt = Date.now();
        state.offset = t.offset;
      }
      const dot = $("#chainPill .dot");
      if (dot) dot.className = `dot ${t.online ? "ok" : "bad"}`;
      const txt = $("#chainText");
      if (txt) {
        if (!t.online) txt.textContent = "链未连接";
        else {
          const off = t.offset;
          const offTxt =
            Math.abs(off) < 5 ? "同步" : off > 0 ? `链快 ${fmtDur(off)}` : `链慢 ${fmtDur(-off)}`;
          txt.textContent = `本地链 · ${offTxt}`;
        }
      }
      const btn = $("#clockBtn");
      if (btn) btn.style.display = t.online && t.dev ? "" : "none";
    } catch (e) {
      const dot = $("#chainPill .dot");
      if (dot) dot.className = "dot bad";
      const txt = $("#chainText");
      if (txt) txt.textContent = "服务未启动";
    }
  }

  function bindClock() {
    const btn = $("#clockBtn");
    const panel = $("#clockPanel");
    if (!btn || !panel) return;
    btn.onclick = () => panel.classList.toggle("open");
    panel.querySelectorAll("[data-warp]").forEach((b) => {
      b.onclick = () =>
        busy(b, async () => {
          try {
            const r = await api("/api/dev/warp", {
              method: "POST",
              body: { seconds: Number(b.dataset.warp) },
            });
            state.chainTime = r.chain_time;
            state.syncAt = Date.now();
            updateClock();
            toast(`链上时间前进 ${fmtDur(Number(b.dataset.warp))}`, "ok", 2600);
            if (state.refresh) await state.refresh();
          } catch (e) {
            toast(e.message, "err");
          }
        });
    });
    document.addEventListener("click", (e) => {
      if (!panel.contains(e.target) && e.target !== btn && !btn.contains(e.target)) {
        panel.classList.remove("open");
      }
    });
  }

  function updateClock() {
    const c = $("#clockChain");
    if (!c) return;
    c.textContent = fmtFull(chainNow());
    const r = $("#clockReal");
    if (r) r.textContent = fmtFull(Math.floor(Date.now() / 1000));
    const o = $("#clockOffset");
    if (o) {
      const off = state.offset;
      o.textContent = Math.abs(off) < 5 ? "同步" : `${off > 0 ? "+" : ""}${fmtDur(Math.abs(off))}`;
    }
  }

  /* ---------- 倒计时 ---------- */

  function tick() {
    $$("[data-deadline]").forEach((el) => {
      const d = Number(el.dataset.deadline);
      const s = left(d);
      const prefix = el.dataset.prefix || "";
      el.textContent = s > 0 ? `${prefix}${fmtDur(s)}` : el.dataset.expired || "已截止";
      if (el.dataset.tone === "auto") {
        el.classList.toggle("amber-t", s > 0 && s < 600);
        el.classList.toggle("red-t", s <= 0);
      }
    });
    updateClock();
  }

  /* ---------- 抽屉 ---------- */

  let drawerEls = null;
  function ensureDrawer() {
    if (drawerEls) return drawerEls;
    const mask = document.createElement("div");
    mask.className = "drawer-mask";
    const drawer = document.createElement("aside");
    drawer.className = "drawer";
    drawer.innerHTML = `
      <div class="drawer-head">
        <div><h2 id="drawerTitle">—</h2><div class="small" id="drawerSub"></div></div>
        <button class="btn ghost sm" id="drawerClose">关闭</button>
      </div>
      <div class="drawer-body" id="drawerBody"></div>`;
    document.body.append(mask, drawer);
    mask.onclick = closeDrawer;
    $("#drawerClose", drawer).onclick = closeDrawer;
    drawerEls = { mask, drawer };
    return drawerEls;
  }
  function openDrawer(title, sub, html) {
    const { mask, drawer } = ensureDrawer();
    $("#drawerTitle", drawer).textContent = title;
    $("#drawerSub", drawer).innerHTML = sub || "";
    $("#drawerBody", drawer).innerHTML = html;
    mask.classList.add("open");
    drawer.classList.add("open");
  }
  function closeDrawer() {
    if (!drawerEls) return;
    drawerEls.mask.classList.remove("open");
    drawerEls.drawer.classList.remove("open");
  }

  /* ---------- 初始化 ---------- */

  async function init(active, onReady) {
    state.active = active;

    if (active !== "login") {
      const sess = await checkSession();
      const need = PAGE_ROLE[active];
      /* 三个操作台必须登录；链浏览、总览、交易详情是只读页，允许匿名 */
      if (need && !sess) {
        const here = location.pathname + location.search;
        location.replace("/login?next=" + encodeURIComponent(here));
        return;
      }
      if (need && sess && sess.account.role !== need) {
        location.replace(HOME_PAGE[sess.account.role] || "/");
        return;
      }
      state.session = sess;
    }

    const host = $("#topbar");
    if (host) {
      host.className = "topbar";
      host.innerHTML = topbarHTML();
    }
    $$(".nav a").forEach((a) => a.classList.toggle("on", a.dataset.page === active));

    try {
      const r = await api("/api/accounts");
      state.accounts = r.accounts;
      state.online = r.online;
      state.chainId = Number(r.chain_id || 0);
    } catch (e) {
      toast(e.message, "err", 8000);
    }
    if (state.session) {
      state.account = state.session.account;
      renderSessionIdent(state.session);
    } else {
      renderGuestIdent();
    }
    bindClock();
    await refreshChain();
    setInterval(refreshChain, 5000);
    setInterval(tick, 1000);
    tick();
    if (onReady) await onReady();
  }

  return {
    api, init, toast, busy, esc, $, $$, upload, pickFile,
    fmtEth, short, stateBadge, txLink, fmtTime, fmtFull, fmtDur, left, chainNow,
    openDrawer, closeDrawer,
    keccak256, commitHashOf, randomSalt, toWei, hexOf, unhex,
    vouchers: {
      all: allVouchers,
      get: getVoucher,
      put: putVoucher,
      drop: dropVoucher,
      export: exportVouchers,
      import: importVouchers,
    },
    setRefresh: (fn) => (state.refresh = fn),
    get account() { return state.account; },
    get session() { return state.session; },
    get chainId() { return state.chainId; },
  };
})();
